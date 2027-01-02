"""Key hosts: serve shared keys to guests while the owner's laptop is off.

Three kinds, one protocol (the keyd relay: POST /v1/relay with a registry-signed ticket):
  own      `lp keys host install user@host`: a cloud server, Pi or home server the OWNER controls runs the real keyd relay code
           under its own LP_HOME (~/.logicpacks-host). LogicPacks servers never see the key.
  managed  `lp keys managed on KEY`: the same keyd code on LogicPacks' managed host, one injector process per owner.
           The key reaches us only as ciphertext sealed on the owner's machine; it is decrypted in memory per call.
  cloudflare `lp keys host cloudflare KEY`: a Worker in the OWNER's Cloudflare account (lp/keyhost_worker.js).

How a key gets to a host (own and managed):
  The host has an X25519 key. The owner's lp seals each value on the owner's machine:
      blob = "LPK2" | E(32) | LPE2(dk, value),  dk = HKDF-SHA256(X25519(e, H), salt E | H, info "lp-keyhost-v2" | owner | 0 | NAME)
      (X25519, HKDF and AES-256-GCM from the `cryptography` library via lp/crypto.py)
  so a blob opens only on that host, only for that owner and key name. The host stores the blob as is (sealed/<NAME>.lpk)
  and derives dk again for each call, in memory. Own hosts keep their X25519 private key in a 0600 file on the owner's
  machine; the managed host keeps it only in the memory of a separate sealer process (lp keyhost sealer), never on disk.

What the owner pushes (POST /v1/host/push, signed with the owner's identity key, replay-protected by a timestamp):
  {owner, host_id, ts, keys: {NAME: {meta, blob}}, grants, revoked, caps (signed docs), policies (signed docs)}
  Every push is the full state: a key left out is deleted on the host (its ciphertext file removed).
The host adopts grants created while the owner is offline (a guest accepting an invite) only when the invite carries the
owner's signature, and checks revocations at the registry (GET /v1/grants/<id>/status, cached 15 s).
"""
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

from . import e2e, util
from .util import LpError

MAGIC = b"LPK2"
MANAGED_URL = os.environ.get("LP_MANAGED_URL") or "https://managed.logicpacks.io"
# The managed host's sealing key (X25519 public). lp refuses to seal to a managed host that answers with another key.
MANAGED_X_PUB = os.environ.get("LP_MANAGED_X_PUB") or "ox0UWs1BSSpTUftrJ954NSeNbaOASzpDUE8F6tvOuVA"   # managed.logicpacks.io, 2026-12-05
HOST_HOME_DEFAULT = "~/.logicpacks-host"
PUSH_SKEW = 600


def b64e(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ================================================================== crypto
def _dk(shared, E, H, owner, name):
    from . import crypto
    return crypto.hkdf(shared, b"lp-keyhost-v2" + owner.lstrip("@").lower().encode() + b"\0" + name.encode(), salt=E + H)


def seal(h_pub, owner, name, value):
    """On the owner's machine: seal one value to a host. Returns the blob (bytes)."""
    from . import crypto
    e, E = crypto.x25519_keypair()
    s = crypto.x25519(e, h_pub)
    v = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return MAGIC + E + e2e.encrypt(_dk(s, E, h_pub, owner, name), v)


def blob_parts(blob):
    if blob[:4] != MAGIC or len(blob) < 4 + 32 + 32:
        raise ValueError("not an LPK2 blob")
    return blob[4:36], blob[36:]


def derive(x_priv, h_pub, owner, name, E):
    from . import crypto
    return _dk(crypto.x25519(x_priv, E), E, h_pub, owner, name)


def open_blob(dk, ct):
    """LPE2 decrypt into a bytearray (so the caller can overwrite it after use)."""
    out = bytearray(e2e.decrypt(dk, ct))
    return out


def new_x25519():
    from . import crypto
    return crypto.x25519_keypair()


# ================================================================== host side
def info_file():
    return util.path("keyhost.json")


def active():
    """True when this LP_HOME is a key host (not an owner's laptop)."""
    return os.path.exists(os.path.join(util.home(), "keyhost.json"))


def host_info():
    return util.load_json(info_file()) or {}


def pinned_owner_pubs():
    if not active():
        return None
    return [b64d(p) for p in host_info().get("owner_pubs") or []]


def pinned_owner_pub():
    """Used by caps/overlay verification: on a key host, the owner's key(s); elsewhere None (use this machine's identity)."""
    p = pinned_owner_pubs()
    return p if p else None


def verify_owner(payload, sig):
    from . import ed25519
    for pub in pinned_owner_pubs() or []:
        try:
            if ed25519.verify(pub, payload, b64d(sig)):
                return True
        except Exception:
            pass
    return False


CALL = threading.local()     # the registry ticket of the relay call being served (the managed sealer requires it)


class Unwrapper:
    """Gives the per-key data key for a blob. File mode: X25519 private key in a 0600 file (own hosts).
    Socket mode: asks the sealer process, which holds the private key only in memory (managed host)."""

    def __init__(self):
        i = host_info()
        self.h_pub = b64d(i["x_pub"])
        self.owner = i["owner"]
        self.sock = i.get("sealer_socket")

    def dk(self, name, E):
        if self.sock:
            return sealer_ask(self.sock, {"op": "dk", "owner": self.owner, "name": name, "E": b64e(E),
                                          "ticket": getattr(CALL, "ticket", None)})
        with open(util.path("hostkey.bin"), "rb") as f:
            k = json.loads(f.read().decode())
        priv = b64d(k["x_priv"])
        try:
            return derive(priv, self.h_pub, self.owner, name, E)
        finally:
            del priv


class LazyValues:
    """keyd's `values` mapping on a key host: holds NO plaintext. Each lookup reads the sealed blob, derives its key and
    decrypts in memory for that one call; nothing is cached."""

    def __init__(self, names):
        self.names = set(names)
        self.unwrap = Unwrapper()

    def __contains__(self, name):
        return name in self.names and os.path.exists(util.path("sealed", "%s.lpk" % name))

    def get(self, name, default=None):
        if name not in self:
            return default
        with open(util.path("sealed", "%s.lpk" % name), "rb") as f:
            E, ct = blob_parts(f.read())
        dk = self.unwrap.dk(name, E)
        buf = open_blob(dk, ct)
        try:
            return buf.decode("utf-8")
        finally:
            for i in range(len(buf)):       # the str above is a copy Python manages; the buffer we own is overwritten
                buf[i] = 0

    def __getitem__(self, name):
        v = self.get(name)
        if v is None:
            raise KeyError(name)
        return v

    def __iter__(self):
        return iter(sorted(n for n in self.names if n in self))

    def keys(self):
        return list(iter(self))

    def items(self):
        return [(n, self[n]) for n in self]

    def __len__(self):
        return len(self.keys())


class HostVault:
    """Stand-in for vault.Vault inside keyd on a key host: metadata in keys.json, values sealed per key."""
    store = None

    def __init__(self):
        self.file = util.path("sealed", "index.json")
        self.meta_file = util.path("keys.json")

    def meta(self):
        return util.load_json(self.meta_file, {}) or {}

    def all_values(self):
        return LazyValues(self.meta().keys())

    def master(self):
        raise LpError("a key host has no vault master key")


def host_init(owner, owner_pubs, registry, name=None, mode="own", sealer_socket=None, x_pub=None, registry_pub=None):
    """Make THIS LP_HOME a key host for `owner`. Returns the public info the owner pins."""
    from . import ed25519
    owner = owner.lstrip("@").lower()
    if active() and host_info().get("owner") != owner:
        raise LpError("this home already hosts keys for @%s" % host_info().get("owner"))
    keyf = util.path("hostkey.bin")
    if mode == "own":
        k = util.load_json(keyf)
        if not k:
            xp, xP = new_x25519()
            hs, _ = ed25519.generate()
            k = {"x_priv": b64e(xp), "x_pub": b64e(xP), "ed_seed": b64e(hs)}
            util.write_private(keyf, json.dumps(k))
        x_pub = k["x_pub"]
        host_pub = b64e(ed25519.public_key(b64d(k["ed_seed"])))
    else:
        if not x_pub:
            raise LpError("managed tenant needs the sealer's x_pub")
        host_pub = None
    hid = host_info().get("host_id") or ("m_" if mode == "managed" else "h_") + hashlib.sha256(os.urandom(16)).hexdigest()[:16]
    info = {"v": 1, "owner": owner, "owner_pubs": list(owner_pubs), "host_id": hid, "name": name or socket.gethostname(),
            "mode": mode, "x_pub": x_pub, "host_pub": host_pub, "created": host_info().get("created") or util.now(),
            "last_push_ts": host_info().get("last_push_ts", 0)}
    if sealer_socket:
        info["sealer_socket"] = sealer_socket
    util.save_json(info_file(), info)
    c = util.config()
    c["handle"] = owner
    c["registry"] = registry
    c["master_backend"] = "file"
    if registry_pub:
        pins = c.get("registry_pub") or {}
        pins[registry.rstrip("/")] = registry_pub
        c["registry_pub"] = pins
    util.save_config(c)
    os.makedirs(os.path.join(util.home(), "sealed"), exist_ok=True)
    return public_info()


def public_info():
    i = host_info()
    from . import __version__
    return {"ok": True, "service": "lp-keyhost", "owner": i.get("owner"), "host_id": i.get("host_id"), "mode": i.get("mode"),
            "x_pub": i.get("x_pub"), "host_pub": i.get("host_pub"), "version": __version__}


def _check_owner_sig(method, target, headers, body):
    from . import client
    h = {k.lower(): v for k, v in headers}
    who, ts, sig = h.get("x-lp-user", ""), h.get("x-lp-time", ""), h.get("x-lp-sig", "")
    if who.lstrip("@").lower() != host_info().get("owner"):
        return "not the owner of this host"
    try:
        if abs(time.time() - int(ts)) > 300:
            return "signature time outside the allowed window"
    except ValueError:
        return "bad X-LP-Time"
    if not verify_owner(client.signing_payload(method, target, ts, body), sig):
        return "bad owner signature"
    return None


def apply_push(doc):
    """Verify and apply a full-state push. Returns a summary (names only)."""
    m, sig = doc.get("manifest") or {}, doc.get("sig") or ""
    raw = json.dumps(m, sort_keys=True, separators=(",", ":")).encode()
    if not verify_owner(raw, sig):
        raise PermissionError("push is not signed by the owner")
    info = host_info()
    if m.get("owner") != info.get("owner") or m.get("host_id") != info.get("host_id"):
        raise PermissionError("push is for another owner or host")
    ts = float(m.get("ts") or 0)
    if abs(time.time() - ts) > PUSH_SKEW or ts <= float(info.get("last_push_ts") or 0):
        raise PermissionError("stale or replayed push")
    keys = m.get("keys") or {}
    meta, kept = {}, []
    sd = os.path.dirname(util.path("sealed", "x"))
    for name, k in keys.items():
        if not re.match(r"^[A-Z][A-Z0-9_]{1,63}$", name):
            raise ValueError("bad key name")
        blob = b64d(k["blob"])
        blob_parts(blob)
        util.write_private(os.path.join(sd, "%s.lpk" % name), blob)
        mm = {x: k.get("meta", {}).get(x) for x in ("placeholder", "hosts", "packs", "rate", "provider", "hint")}
        mm["hint"] = "…***"
        meta[name] = mm
        kept.append(name)
    deleted = []
    for f in os.listdir(sd):
        if f.endswith(".lpk") and f[:-4] not in keys:
            os.remove(os.path.join(sd, f))
            deleted.append(f[:-4])
    util.write_private(os.path.join(sd, "index.json"), json.dumps({"keys": sorted(kept), "ts": ts}))
    # grants: only for hosted keys; a grant the owner revoked stays revoked even if a later push forgets it
    old = util.load_json(util.path("grants.json"), {}) or {}
    grants = {}
    for gid, g in (m.get("grants") or {}).items():
        if g.get("key") in keys:
            grants[gid] = g
    for gid, g in old.items():
        if g.get("key") in keys and gid not in grants and g.get("adopted"):
            grants[gid] = g                     # adopted here from an owner-signed invite while the owner was offline
        if g.get("revoked") and gid in grants:
            grants[gid]["revoked"] = g["revoked"]
    for gid in m.get("revoked") or []:
        if gid in grants and not grants[gid].get("revoked"):
            grants[gid]["revoked"] = util.now()
    util.save_json(util.path("grants.json"), grants)
    # caps + overlay policies: stored as the owner signed them; keyd verifies them against the pinned owner key
    from . import caps
    for f in os.listdir(caps.cdir()):
        if f.endswith(".json") and f != "usage.json" and f[:-5] not in (m.get("caps") or {}):
            os.remove(os.path.join(caps.cdir(), f))
    for name, cdoc in (m.get("caps") or {}).items():
        if name in keys:
            util.save_json(caps.cpath(name), cdoc)
    pdir = os.path.join(util.home(), "overlay")
    os.makedirs(pdir, exist_ok=True)
    for f in os.listdir(pdir):
        if f.endswith(".json") and not f.startswith("usage-") and f[:-5] not in (m.get("policies") or {}):
            os.remove(os.path.join(pdir, f))
    for name, pdoc in (m.get("policies") or {}).items():
        if name in keys:
            util.save_json(os.path.join(pdir, "%s.json" % name), pdoc)
    if m.get("channels") is not None:
        util.save_json(util.path("channels.json"), m.get("channels") or {})
    util.save_json(util.path("keys.json"), meta)           # mtime change makes keyd reload
    info["last_push_ts"] = ts
    info["last_push"] = util.now()
    util.save_json(info_file(), info)
    util.log("keyhost push keys=%s deleted=%s grants=%d" % (",".join(sorted(kept)) or "-", ",".join(deleted) or "-", len(grants)))
    return {"ok": True, "keys": sorted(kept), "deleted": sorted(deleted), "grants": len(grants)}


def host_status():
    from . import caps
    i = host_info()
    grants = util.load_json(util.path("grants.json"), {}) or {}
    now = util.now()
    return {"owner": i.get("owner"), "host_id": i.get("host_id"), "mode": i.get("mode"), "name": i.get("name"),
            "keys": sorted((util.load_json(util.path("keys.json"), {}) or {}).keys()),
            "grants": [{"id": gid, "key": g["key"], "grantee": g.get("grantee"),
                        "state": "revoked" if g.get("revoked") else ("expired" if g.get("exp", 0) <= now else "active")}
                       for gid, g in sorted(grants.items())],
            "caps": caps.status(), "last_push": i.get("last_push"), "sealed": sealer_state(i.get("sealer_socket"))}


def host_log(since=0.0, limit=5000):
    from . import caps
    rows = []
    d = os.path.join(util.home(), "calls")
    if os.path.isdir(d):
        for f in sorted(os.listdir(d)):
            if not f.endswith(".jsonl") or f[:10] < time.strftime("%Y-%m-%d", time.gmtime(since or 0)):
                continue
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("ts", 0) > since:
                        rows.append(r)
    return {"calls": rows[-limit:], "cap_events": caps.events(since)}


def handle_control(method, target, headers, body):
    """/v1/host/* on a key host's relay listener. Returns (code, dict)."""
    path = target.split("?")[0]
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
    if path == "/v1/host/info":
        return 200, public_info()
    err = _check_owner_sig(method, target, headers, body)
    if err:
        return 403, {"error": err}
    try:
        if path == "/v1/host/push" and method == "POST":
            return 200, apply_push(json.loads(body.decode()))
        if path == "/v1/host/status":
            return 200, host_status()
        if path == "/v1/host/log":
            return 200, host_log(float((qs.get("since") or ["0"])[0]))
    except PermissionError as e:
        return 403, {"error": str(e)}
    except (ValueError, KeyError) as e:
        return 400, {"error": "bad push: %s" % e}
    return 404, {"error": "not found"}


# ------------------------------------------------------------------ grants on a host (owner offline)
_STATUS_CACHE = {}


def registry_grant(gid):
    """Public grant status at the registry (anyone holding the random grant id may read it). Cached 15 s."""
    from . import client
    hit = _STATUS_CACHE.get(gid)
    if hit and time.time() - hit[0] < 15:
        return hit[1]
    try:
        g = client.Registry(timeout=5).get("/v1/grants/%s/status" % urllib.parse.quote(gid))
    except LpError as e:
        g = {"_error": str(e)}
    _STATUS_CACHE[gid] = (time.time(), g)
    return g


def host_revoked(gid):
    g = registry_grant(gid)
    if g.get("_error"):
        return "404" in g["_error"]          # a grant the registry does not know is not valid
    return bool(g.get("revoked"))


def host_adopt(gid):
    """A guest accepted an invite while the owner was offline: adopt the grant only if the invite carries the OWNER's
    signature (same rule as keyd.adopt_grant on the laptop)."""
    from . import simple
    g = registry_grant(gid)
    if not g or g.get("_error") or g.get("revoked"):
        return None
    hosted = set((util.load_json(util.path("keys.json"), {}) or {}).keys())
    if g.get("key") not in hosted or g.get("owner") != host_info().get("owner"):
        return None
    if g.get("link") and g.get("link_sig"):      # redeemed key link: needs the owner's pre-signature on the link
        from .identity import link_canon
        if not verify_owner(link_canon(g["link"], g["key"], g["link_ttl"], g.get("overlay_profile")), g["link_sig"]):
            util.log("keyhost refused unsigned link grant %s" % gid)
            return None
        if g["exp"] > g["created"] + int(g["link_ttl"]) + 120:
            return None
        rec = {"key": g["key"], "grantee": g["grantee"], "exp": g["exp"], "space": g.get("space"), "pack": g.get("pack"),
               "created": g["created"], "link": g["link"], "adopted": util.now()}
        if g.get("overlay_profile"):
            rec["overlay"] = {"profile": g["overlay_profile"]}
        gp = util.path("grants.json")
        grants = util.load_json(gp, {}) or {}
        grants.setdefault(gid, rec)
        util.save_json(gp, grants)
        util.log("keyhost grant adopted %s key=%s grantee=%s (owner-signed link)" % (gid, g["key"], g["grantee"]))
        return grants[gid]
    if not g.get("invite") or not g.get("owner_sig"):
        return None
    if not verify_owner(simple.invite_canon(g["invite"], g["key"], g["grantee"], g["invite_ttl"]), g["owner_sig"]):
        util.log("keyhost refused unsigned grant %s" % gid)
        return None
    if g["exp"] > g["created"] + int(g["invite_ttl"]) + 120:
        return None
    rec = {"key": g["key"], "grantee": g["grantee"], "exp": g["exp"], "space": g.get("space"), "pack": g.get("pack"),
           "created": g["created"], "invite": g["invite"], "adopted": util.now()}
    gp = util.path("grants.json")
    grants = util.load_json(gp, {}) or {}
    grants.setdefault(gid, rec)
    util.save_json(gp, grants)
    util.log("keyhost grant adopted %s key=%s grantee=%s (owner-signed invite)" % (gid, g["key"], g["grantee"]))
    return grants[gid]


# ------------------------------------------------------------------ sealer (managed host): the private key lives only here
def sealer_ask(sock_path, req):
    # lpc-posix-ok: the sealer runs on a managed Linux key host (lp managed), never on a laptop
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    try:
        s.connect(sock_path)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            c = s.recv(65536)
            if not c:
                break
            buf += c
    finally:
        s.close()
    r = json.loads(buf.decode() or "{}")
    if r.get("error"):
        raise LpError("sealer: %s" % r["error"])
    if req.get("op") == "dk":
        return b64d(r["dk"])
    return r


def sealer_state(sock_path):
    if not sock_path:
        return "file"
    try:
        return "unsealed" if sealer_ask(sock_path, {"op": "status"}).get("unsealed") else "sealed"
    except Exception:
        return "down"


def ticket_allows(ticket, registry_pub, owner, name, now=None):
    """The sealer's own check before it derives a key: a registry-signed, unexpired ticket for THIS owner's key NAME.
    So an injector (or anything else on the box) can only get a data key for a call a guest of that owner is making."""
    from . import client
    if not ticket or not registry_pub:
        return "a registry ticket for this call is required"
    c = client.verify_ticket(ticket, registry_pub)
    if not c:
        return "bad ticket signature"
    if str(c.get("owner", "")).lstrip("@").lower() != str(owner).lstrip("@").lower():
        return "ticket is for another owner"
    if c.get("key") != name:
        return "ticket is for another key"
    if float(c.get("exp", 0)) <= (now or time.time()):
        return "ticket expired"
    return None


def run_sealer(sock_path, unseal_path, registry_pub=None):
    """lp keyhost sealer: holds the managed host's X25519 private key in memory only. Two unix sockets:
    `sock_path` (tenant injectors: derive a per-key data key; never returns the private key) and `unseal_path`
    (root only: the operator pipes the key in after a restart)."""
    state = {"priv": None, "pub": None}

    def serve(path, mode, handler):
        if os.path.exists(path):
            os.remove(path)
        # lpc-posix-ok: the sealer runs on a managed Linux key host (lp managed), never on a laptop
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        os.chmod(path, mode)
        srv.listen(64)
        while True:
            c, _ = srv.accept()
            threading.Thread(target=handler, args=(c,), daemon=True).start()

    def read(c):
        buf = b""
        while not buf.endswith(b"\n") and len(buf) < 65536:
            x = c.recv(65536)
            if not x:
                break
            buf += x
        return json.loads(buf.decode() or "{}")

    def tenant(c):
        try:
            r = read(c)
            if r.get("op") == "status":
                out = {"unsealed": state["priv"] is not None, "x_pub": b64e(state["pub"]) if state["pub"] else None}
            elif r.get("op") == "dk":
                why = ticket_allows(r.get("ticket"), registry_pub, r.get("owner"), r.get("name"))
                if why:
                    out = {"error": "refused: %s" % why}
                    sys.stderr.write("%s sealer refused dk owner=%s key=%s: %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"),
                                     r.get("owner"), r.get("name"), why))
                    sys.stderr.flush()
                elif state["priv"] is None:
                    out = {"error": "sealed: the managed host is waiting for its operator key (calls get 503)"}
                else:
                    out = {"dk": b64e(derive(state["priv"], state["pub"], r["owner"], r["name"], b64d(r["E"])))}
            else:
                out = {"error": "bad op"}
        except Exception as e:
            out = {"error": type(e).__name__}
        try:
            c.sendall(json.dumps(out).encode() + b"\n")
        finally:
            c.close()

    def unseal(c):
        try:
            r = read(c)
            if r.get("op") == "status":
                out = {"unsealed": state["priv"] is not None}
            elif r.get("op") == "unseal":
                k = b64d(r["x_priv"])
                from . import crypto
                pub = crypto.x25519_public(k)
                want = r.get("expect_pub")
                if want and b64e(pub) != want:
                    out = {"error": "key does not match the published managed key"}
                else:
                    state["priv"], state["pub"] = k, pub
                    out = {"unsealed": True, "x_pub": b64e(pub)}
            elif r.get("op") == "seal":
                state["priv"] = None
                out = {"unsealed": False}
            else:
                out = {"error": "bad op"}
        except Exception as e:
            out = {"error": type(e).__name__}
        try:
            c.sendall(json.dumps(out).encode() + b"\n")
        finally:
            c.close()

    threading.Thread(target=serve, args=(unseal_path, 0o600, unseal), daemon=True).start()
    serve(sock_path, 0o660, tenant)


# ------------------------------------------------------------------ the host's own service loop (own hosts)
def _host_sign(method, path, body):
    from . import client, ed25519
    k = util.load_json(util.path("hostkey.bin"))
    ts = str(int(time.time()))
    sig = ed25519.sign(b64d(k["ed_seed"]), client.signing_payload(method, path, ts, body))
    return {"X-LP-Host": host_info()["host_id"], "X-LP-Time": ts, "X-LP-Sig": client.b64e(sig)}


def register_url(url):
    """The host tells the registry where it can be reached (signed with the host key the owner registered)."""
    import urllib.request
    from . import __version__
    i = host_info()
    path = "/v1/keyhosts/%s/%s/url" % (i["owner"], i["host_id"])
    body = json.dumps({"url": url}).encode()
    h = {"Content-Type": "application/json", "User-Agent": "lp/%s" % __version__}
    h.update(_host_sign("PUT", path, body))
    req = urllib.request.Request(util.registry_url() + path, data=body, method="PUT", headers=h)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode() or "{}")


def serve_forever(url=None, beat=600):
    """`lp keys host serve`: keyd (relay) + a Cloudflare quick tunnel (unless --url) + URL heartbeat to the registry.
    The quick tunnel's URL changes when it restarts; the host reports the new one (signed with its host key) and the
    registry hands it to guests, so nobody has to touch the owner's laptop."""
    from . import keyd, tunnel
    if not active():
        raise LpError("this home is not a key host (lp keys host init)")
    proxy, relay, kinfo = keyd.serve(block=False)
    rp = kinfo["relay_port"]
    pid, cur, last, fails, checked = None, url, 0.0, 0, time.time()
    while True:
        try:
            if not url:
                if time.time() - checked > 300:
                    checked = time.time()
                    fails = 0 if tunnel._health(cur) else fails + 1
                if pid is None or not _alive(pid) or fails >= 2:
                    if pid:
                        tunnel._kill(pid)
                    pid, cur = tunnel.start_quick_tunnel(rp)
                    fails, last = 0, 0.0
                    util.save_json(util.path("host.json"), {"pid": pid, "url": cur, "relay_port": rp, "started": util.now()})
                    t0 = time.time()
                    while not tunnel._health(cur) and time.time() - t0 < 90:
                        time.sleep(2)
            elif not os.path.exists(util.path("host.json")):
                util.save_json(util.path("host.json"), {"pid": None, "url": url, "relay_port": rp, "started": util.now()})
            if time.time() - last > beat:
                register_url(cur)
                last = time.time()
                util.log("keyhost url registered %s" % cur)
        except Exception as e:
            util.log("keyhost serve: %s" % e)
            last = 0.0
        time.sleep(20)


def _alive(pid):
    try:
        return util.pid_alive(pid)   # not os.kill(pid, 0): on Windows signal 0 is CTRL_C_EVENT
    except Exception:
        return False


# ================================================================== owner side
def hosts_file():
    return util.path("keyhosts.json")


def my_hosts():
    return util.load_json(hosts_file(), {}) or {}


def save_hosts(h):
    util.save_json(hosts_file(), h)


def find_host(ref):
    hs = my_hosts()
    if ref in hs:
        return ref, hs[ref]
    for hid, h in hs.items():
        if h.get("name") == ref:
            return hid, h
    raise LpError("no key host %r (lp keys host ls)" % ref)


def host_of_key(name):
    for hid, h in my_hosts().items():
        if name in (h.get("keys") or []):
            return hid, h
    return None, None


def _signed(method, url, body=None, timeout=30):
    """A request to a key host, signed like a registry request with the owner's identity."""
    from . import client, ed25519, httpio
    handle, sk, _ = client.identity()
    u = urllib.parse.urlsplit(url)
    target = (u.path or "/") + ("?" + u.query if u.query else "")
    data = json.dumps(body).encode() if body is not None else b""
    ts = str(int(time.time()))
    h = [("Content-Type", "application/json"), ("User-Agent", "lp-keyhost/1"), ("X-LP-User", handle), ("X-LP-Time", ts),
         ("X-LP-Sig", client.b64e(ed25519.sign(sk, client.signing_payload(method, target, ts, data))))]
    st, _, _, b = httpio.upstream(method, u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80), target, h, data,
                                  timeout=timeout)
    try:
        out = json.loads(b.decode() or "{}")
    except ValueError:
        out = {"error": b[:200].decode("utf-8", "replace")}
    if st != 200:
        raise LpError("key host %s: %s %s" % (u.hostname, st, out.get("error")))
    return out


def fetch_info(url):
    from . import httpio
    u = urllib.parse.urlsplit(url)
    st, _, _, b = httpio.upstream("GET", u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                  "/v1/host/info", [("User-Agent", "lp-keyhost/1")], b"", timeout=20)
    if st != 200:
        raise LpError("no key host at %s (%s)" % (url, st))
    return json.loads(b.decode())


def build_manifest(hid, h):
    """Full state for one host: sealed values, grants and signed caps/policies for its keys."""
    from . import caps, client, vault
    handle, sk, _ = client.identity()
    v = vault.Vault()
    meta = v.meta()
    values = v.all_values()
    hpub = b64d(h["x_pub"])
    keys = {}
    for name in h.get("keys") or []:
        if name not in meta or name not in values:
            continue
        m = meta[name]
        keys[name] = {"meta": {x: m.get(x) for x in ("placeholder", "hosts", "packs", "rate", "provider")},
                      "blob": b64e(seal(hpub, handle, name, values[name]))}
    del values
    grants = {gid: g for gid, g in (util.load_json(util.path("grants.json"), {}) or {}).items() if g.get("key") in keys}
    capdocs = {}
    for name in keys:
        d = caps.load(name)
        if d:
            capdocs[name] = d
    pols = {}
    pdir = os.path.join(util.home(), "overlay")
    for name in keys:
        p = util.load_json(os.path.join(pdir, "%s.json" % name))
        if p:
            pols[name] = p
    chans = {}
    try:
        from . import notify
        allc = notify.channels()
        for name, d in capdocs.items():
            ch = d.get("notify") or (list(allc)[0] if len(allc) == 1 else None)
            if ch in allc and allc[ch].get("key") in keys:
                chans[ch] = allc[ch]
    except Exception:
        pass
    man = {"v": 1, "owner": handle, "host_id": hid, "ts": time.time(), "keys": keys, "grants": grants,
           "revoked": [gid for gid, g in grants.items() if g.get("revoked")], "caps": capdocs, "policies": pols,
           "channels": chans}
    from . import ed25519
    raw = json.dumps(man, sort_keys=True, separators=(",", ":")).encode()
    return {"manifest": man, "sig": client.b64e(ed25519.sign(sk, raw))}


def push(hid, h=None):
    if h is None:
        hid, h = find_host(hid)
    if h.get("mode") == "cloudflare":
        from . import keyhost_cf
        return keyhost_cf.push(hid, h)
    out = _signed("POST", h["url"].rstrip("/") + "/v1/host/push", build_manifest(hid, h))
    hs = my_hosts()
    if hid in hs:
        hs[hid]["last_push"] = util.now()
        save_hosts(hs)
    return out


def sync_all(quiet=True):
    """After any change that matters to hosts (caps, revoke, kill, policy): push every host. Never raises when quiet."""
    res = {}
    for hid, h in my_hosts().items():
        try:
            res[hid] = push(hid, h)
        except Exception as e:
            res[hid] = {"error": str(e)}
            if not quiet:
                raise
    return res


def register_at_registry(hid, h):
    from . import client
    return client.Registry().put("/v1/keyhosts/%s" % hid, {"name": h.get("name"), "mode": h.get("mode"),
                                                          "host_pub": h.get("host_pub"), "keys": h.get("keys") or [],
                                                          "url": h.get("url") if h.get("mode") != "own" or h.get("fixed_url") else None})


def add_host(url, name=None, mode="own", expect_x_pub=None, fixed_url=False):
    from . import client
    info = fetch_info(url)
    handle = util.config().get("handle")
    if mode == "own" and info.get("owner") != handle:
        raise LpError("that host is set up for @%s, not you (@%s)" % (info.get("owner"), handle))
    if expect_x_pub and info.get("x_pub") != expect_x_pub:
        raise LpError("the host's sealing key does not match the one pinned (expected %s..., got %s...)" % (
            expect_x_pub[:10], (info.get("x_pub") or "")[:10]))
    hid = info["host_id"]
    hs = my_hosts()
    h = hs.get(hid) or {"keys": [], "created": util.now()}
    h.update({"name": name or info.get("host_id"), "mode": mode, "url": url.rstrip("/"), "x_pub": info["x_pub"],
              "host_pub": info.get("host_pub"), "fixed_url": bool(fixed_url)})
    hs[hid] = h
    save_hosts(hs)
    if client.have_identity():
        register_at_registry(hid, h)
    return hid, h


def set_keys(hid, names, on=True):
    """Move keys to (on) or off a host. Off: the next push deletes their ciphertext there and guests go back to the
    owner's laptop (self-hosted)."""
    from . import vault
    meta = vault.Vault().meta()
    hs = my_hosts()
    h = hs[hid]
    cur = set(h.get("keys") or [])
    for n in names:
        if on:
            if n not in meta:
                raise LpError("no key %s in your vault" % n)
            other, _ = host_of_key(n)
            if other and other != hid:
                raise LpError("%s is already served by host %s; take it off there first" % (n, hs[other].get("name")))
            cur.add(n)
        else:
            cur.discard(n)
    h["keys"] = sorted(cur)
    save_hosts(hs)
    out = push(hid, h)
    from . import client
    if client.have_identity():
        register_at_registry(hid, h)
    return out


def remove_host(hid):
    hs = my_hosts()
    h = hs.get(hid)
    if not h:
        raise LpError("no such host")
    h["keys"] = []
    res = None
    try:
        res = push(hid, h)
    except LpError as e:
        res = {"error": str(e)}
    from . import client
    try:
        if client.have_identity():
            client.Registry().delete("/v1/keyhosts/%s" % hid)
    except LpError:
        pass
    hs.pop(hid, None)
    save_hosts(hs)
    return res


def pull_logs(hid, h):
    """Bring a host's call log and cap events into the owner's own log (calls/<day>.jsonl, via=host:<name>)."""
    if h.get("mode") == "cloudflare":
        from . import keyhost_cf
        return keyhost_cf.pull_logs(hid, h)
    since = float(h.get("log_since") or 0)
    out = _signed("GET", h["url"].rstrip("/") + "/v1/host/log?since=%s" % since)
    rows = out.get("calls") or []
    d = os.path.join(util.home(), "calls")
    os.makedirs(d, exist_ok=True)
    for r in rows:
        r["via"] = "host:%s" % (h.get("name") or hid)
        day = time.strftime("%Y-%m-%d", time.gmtime(r.get("ts", 0)))
        fd = os.open(os.path.join(d, day + ".jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    evs = out.get("cap_events") or []
    if evs:
        from . import caps
        fd = os.open(os.path.join(caps.cdir(), "events.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            for e in evs:
                e["via"] = "host:%s" % (h.get("name") or hid)
                f.write(json.dumps(e, sort_keys=True) + "\n")
    hs = my_hosts()
    newest = max([since] + [float(r.get("ts", 0)) for r in rows] + [float(e.get("ts", 0)) for e in evs])
    if hid in hs:
        hs[hid]["log_since"] = newest
        save_hosts(hs)
    return {"calls": len(rows), "cap_events": len(evs)}


# ------------------------------------------------------------------ install over ssh
def build_pyz(dest):
    """A zipapp of THIS lp (same version as the owner's), for the host."""
    import zipapp
    from . import keyd
    cmd = keyd.lp_command()
    if cmd[-1].endswith(".pyz") and os.path.exists(cmd[-1]):
        shutil.copy(cmd[-1], dest)
        return dest
    root = os.path.dirname(os.path.abspath(__file__))
    import tempfile
    tmp = tempfile.mkdtemp(prefix="lp-pyz-")
    shutil.copytree(root, os.path.join(tmp, "lp"), ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    with open(os.path.join(tmp, "__main__.py"), "w") as f:
        f.write("import sys\nfrom lp.cli import main\nsys.exit(main())\n")
    # lpc-posix-ok: zipapp shebang; Windows runs the .pyz through py/python and ignores it
    zipapp.create_archive(tmp, dest, interpreter="/usr/bin/env python3")
    shutil.rmtree(tmp, ignore_errors=True)
    return dest


UNIT = """[Unit]
Description=LogicPacks key host for @{owner}
After=network-online.target
Wants=network-online.target

[Service]
Environment=LP_HOME={home}
Environment=LP_MASTER_BACKEND=file
Environment=LP_KEYD_PORT={pp}
Environment=LP_RELAY_PORT={rp}
Environment=LP_NO_UPDATE_CHECK=1
Environment=PATH={home}/bin:/usr/local/bin:/usr/bin:/bin
ExecStart={py} {home}/lp.pyz keys host serve{urlarg}
Restart=always
RestartSec=5

[Install]
WantedBy={wanted}
"""


def install_over_ssh(target, name=None, keys=(), url=None, port=None, ssh_opts=None, relay_port=17481):
    """`lp keys host install user@host`: one command. Copies this lp, makes the host's own identity, starts a service
    (systemd, restarts itself) and a Cloudflare quick tunnel, pins the host's key on this machine, pushes the keys."""
    from . import client
    if not client.have_identity():
        raise LpError("sign in first (lp login): the host trusts your identity key")
    handle, _, pub = client.identity()
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"] + list(ssh_opts or [])
    if port:
        ssh += ["-p", str(port)]
    scp = ["scp", "-q", "-o", "BatchMode=yes"] + list(ssh_opts or []) + (["-P", str(port)] if port else [])

    def run(cmd, inp=None):
        r = subprocess.run(ssh + [target, cmd], input=inp, capture_output=True, text=True, timeout=600)
        if r.returncode:
            raise LpError("on %s: %s\n%s" % (target, cmd.split()[0], (r.stderr or r.stdout).strip()[-800:]))
        return r.stdout

    facts = run("set -e; command -v python3 >/dev/null || { echo NOPY; exit 0; }; python3 -c 'import sys;print(sys.version_info[:2]>=(3,9))'; "
                "id -u; uname -m; command -v systemctl || true; command -v cloudflared || true; echo $HOME")
    if "NOPY" in facts:
        raise LpError("%s has no python3 (install it: apt install python3 / brew install python)" % target)
    lines = facts.strip().splitlines()
    if lines[0] != "True":
        raise LpError("%s has Python older than 3.9" % target)
    uid, arch, homedir = lines[1], lines[2], lines[-1]
    has_systemctl = any(l.endswith("systemctl") for l in lines)
    has_cf = any(l.endswith("cloudflared") for l in lines)
    home = homedir.rstrip("/") + "/.logicpacks-host"
    import tempfile
    tmpd = tempfile.mkdtemp(prefix="lp-host-")
    pyz = build_pyz(os.path.join(tmpd, "lp.pyz"))
    run("mkdir -p %s/bin && chmod 700 %s" % (shlex.quote(home), shlex.quote(home)))
    r = subprocess.run(scp + [pyz, "%s:%s/lp.pyz" % (target, home)], capture_output=True, text=True, timeout=600)
    shutil.rmtree(tmpd, ignore_errors=True)
    if r.returncode:
        raise LpError("copy failed: %s" % r.stderr.strip())
    try:      # the vetted crypto library (pyca/cryptography), once per Python on that machine, like install/lp.sh
        run("PYTHONPATH=%s/lp.pyz python3 -m lp.deps" % shlex.quote(home))
    except LpError as e:
        raise LpError("the host needs the 'cryptography' Python library and could not install it (%s). On the host: "
                      "python3 -m pip install --user 'cryptography>=41' (or apt install python3-cryptography), then run "
                      "this again" % str(e)[-300:])
    if not url and not has_cf:
        cfa = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64", "armv7l": "arm"}.get(arch)
        if not cfa:
            raise LpError("no cloudflared on %s and no build for %s; install it or pass --url" % (target, arch))
        run("curl -fsSL -o %s/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/"
            "cloudflared-linux-%s && chmod +x %s/bin/cloudflared" % (shlex.quote(home), cfa, shlex.quote(home)))
    # the host pins every device key the registry has for the owner, plus this one
    pubs = [client.b64e(pub)]
    try:
        u = client.Registry().get("/v1/users/%s" % handle)
        for p in u.get("pubkeys") or [u.get("pubkey")]:
            if p and p not in pubs:
                pubs.append(p)
    except LpError:
        pass
    regpub = client.b64e(client.registry_pub())
    env = "LP_HOME=%s LP_MASTER_BACKEND=file LP_NO_UPDATE_CHECK=1" % shlex.quote(home)
    out = run("%s python3 %s/lp.pyz keys host init --owner %s --owner-pubs=%s --registry %s --registry-pub=%s --name %s --json"
              % (env, shlex.quote(home), handle, shlex.quote(",".join(pubs)),
                 shlex.quote(os.environ.get("LP_PUBLIC_REGISTRY_URL") or util.registry_url()), shlex.quote(regpub),
                 shlex.quote(name or target.split("@")[-1])))
    hinfo = json.loads(out.strip().splitlines()[-1])
    hid = hinfo["host_id"]
    hs = my_hosts()
    hs[hid] = {"name": name or target.split("@")[-1], "mode": "own", "url": url, "x_pub": hinfo["x_pub"],
               "host_pub": hinfo["host_pub"], "keys": sorted(set(keys)), "ssh": target, "home": home,
               "created": util.now(), "fixed_url": bool(url)}
    save_hosts(hs)
    register_at_registry(hid, hs[hid])        # registers host_pub so the host may report its tunnel URL
    # lpc-posix-ok: systemd unit for the remote Linux key host reached over ssh
    unit = UNIT.format(owner=handle, home=home, pp=relay_port - 1, rp=relay_port, py="/usr/bin/env python3",
                       urlarg=(" --url %s" % shlex.quote(url)) if url else "",
                       wanted="multi-user.target" if uid == "0" else "default.target")
    svc = "lp-keyhost-%s" % handle
    if has_systemctl and uid == "0":
        run("cat > /etc/systemd/system/%s.service && systemctl daemon-reload && systemctl enable --now %s && sleep 1 && "
            "systemctl restart %s" % (svc, svc, svc), inp=unit)
        how = "systemd (system)"
    else:
        how = None
        if has_systemctl:
            try:
                run("mkdir -p ~/.config/systemd/user && cat > ~/.config/systemd/user/%s.service && (loginctl enable-linger "
                    "$(id -un) 2>/dev/null || true) && systemctl --user daemon-reload && systemctl --user enable --now %s && "
                    "systemctl --user restart %s && loginctl show-user $(id -un) -p Linger | grep -q yes" % (svc, svc, svc), inp=unit)
                how = "systemd (user, lingering)"
            except LpError:
                run("systemctl --user disable --now %s 2>/dev/null; true" % svc)
        if not how:
            run("cd %s && (%s LP_KEYD_PORT=%d LP_RELAY_PORT=%d PATH=%s/bin:$PATH nohup python3 lp.pyz keys host serve%s "
                "> keyhost.out 2>&1 &) && (crontab -l 2>/dev/null | grep -v lp-keyhost-%s; echo '@reboot cd %s && %s "
                "LP_KEYD_PORT=%d LP_RELAY_PORT=%d PATH=%s/bin:$PATH python3 lp.pyz keys host serve%s > keyhost.out 2>&1 "
                "# lp-keyhost-%s') | crontab - 2>/dev/null; true" % (
                    shlex.quote(home), env, relay_port - 1, relay_port, shlex.quote(home), (" --url %s" % shlex.quote(url)) if url else "",
                    handle, shlex.quote(home), env, relay_port - 1, relay_port, shlex.quote(home),
                    (" --url %s" % shlex.quote(url)) if url else "", handle))
            how = "background process (+ @reboot cron entry; no user systemd here)"
    hs = my_hosts()
    hs[hid]["service"] = how
    save_hosts(hs)
    # wait for the host to report its URL to the registry, then push
    t0 = time.time()
    cur = url
    while not cur and time.time() - t0 < 150:
        time.sleep(3)
        try:
            for x in client.Registry().get("/v1/keyhosts", auth=True).get("hosts", []):
                if x["host_id"] == hid and x.get("url"):
                    cur = x["url"]
        except LpError:
            pass
    if not cur:
        raise LpError("the host did not come online within 150 s; check it: ssh %s journalctl -u %s (or %s/keyhost.out)"
                      % (target, svc, home))
    hs = my_hosts()
    hs[hid]["url"] = cur
    save_hosts(hs)
    pushed = push(hid, hs[hid]) if hs[hid]["keys"] else {"keys": []}
    return hid, hs[hid], how, pushed


def refresh_urls():
    """The registry knows each own host's current tunnel URL (the host reports it); keep the local copy in step."""
    from . import client
    try:
        reg = {x["host_id"]: x for x in client.Registry(timeout=10).get("/v1/keyhosts", auth=True).get("hosts", [])}
    except Exception:
        return
    hs = my_hosts()
    for hid, h in hs.items():
        if hid in reg and reg[hid].get("url") and reg[hid]["url"] != h.get("url"):
            h["url"] = reg[hid]["url"]
        if hid in reg:
            h["seen"] = reg[hid].get("seen")
    save_hosts(hs)


def reachable(h):
    if not h.get("url"):
        return False
    try:
        return bool(fetch_info(h["url"]).get("ok"))
    except Exception:
        return False
