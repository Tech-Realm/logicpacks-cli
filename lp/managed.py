"""LogicPacks managed key host (opt-in per key). Owner side: enroll(). Server side: `lp keyhost router`.

Server layout (one machine, three kinds of process, no plaintext key on disk anywhere):
  sealer   `lp keyhost sealer`  holds the managed X25519 private key in memory only (unsealed by the operator after a
           restart, over a root-only unix socket). It derives a per-key data key for a sealed blob on request and never
           hands out the private key. It has no network listener.
  tenants  one `lp keyd run` per owner (the same relay code as on the owner's laptop) in /var/lib/lp-managed/tenants/<owner>:
           sealed blobs, grants, signed caps and rules, call log (metadata only). Each call: derive the data key from the
           sealer, decrypt the value in memory, inject, send, scrub the response, drop the value.
  router   `lp keyhost router`  the only public listener (behind the Cloudflare tunnel). It reads the OWNER from the
           ticket (relay) or the signed X-LP-User header (owner calls) and forwards bytes to that owner's tenant. It
           never decrypts anything and logs method, path, owner, status and size only.
"""
import base64
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse

from . import httpio, util
from .util import LpError


# ================================================================== owner side
def enroll():
    from . import client, keyhost
    for hid, h in keyhost.my_hosts().items():
        if h.get("mode") == "managed":
            return hid, h
    if not client.have_identity():
        raise LpError("sign in first (lp login): the managed host trusts your identity key")
    url = keyhost.MANAGED_URL.rstrip("/")
    info = keyhost._signed("POST", url + "/v1/managed/enroll", {"v": 1})
    pinned = keyhost.MANAGED_X_PUB
    if pinned and info.get("x_pub") != pinned:
        raise LpError("the managed host answered with a sealing key that is not the one built into lp; refusing to seal to it")
    if not pinned and not os.environ.get("LP_MANAGED_DEV"):
        raise LpError("this lp has no pinned managed-host key; update lp (lp self-update)")
    hid = info["host_id"]
    hs = keyhost.my_hosts()
    hs[hid] = {"name": "managed", "mode": "managed", "url": url, "x_pub": info["x_pub"], "host_pub": None, "keys": [],
               "created": util.now(), "fixed_url": True}
    keyhost.save_hosts(hs)
    keyhost.register_at_registry(hid, hs[hid])
    return hid, hs[hid]


# ================================================================== server side
class Router:
    def __init__(self, data, sealer_sock, registry, registry_pub, lp_cmd, base_port=18000):
        self.data = data
        self.sealer = sealer_sock
        self.registry = registry.rstrip("/")
        self.registry_pub = registry_pub
        self.lp_cmd = lp_cmd
        self.base_port = base_port
        self.tfile = os.path.join(data, "tenants.json")
        self.tenants = util.load_json(self.tfile, {}) or {}
        self.procs = {}
        self.lock = threading.Lock()
        self.afile = os.path.join(data, "allowed.json")
        os.makedirs(os.path.join(data, "tenants"), mode=0o700, exist_ok=True)

    def log(self, msg):
        sys.stdout.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg))
        sys.stdout.flush()

    def home(self, owner):
        return os.path.join(self.data, "tenants", owner)

    def env(self, owner):
        t = self.tenants[owner]
        e = {k: v for k, v in os.environ.items() if k in ("PATH", "PYTHONPATH", "LANG")}
        e.update({"LP_HOME": self.home(owner), "LP_MASTER_BACKEND": "file", "LP_NO_UPDATE_CHECK": "1",
                  "LP_KEYD_PORT": str(t["port"] - 1), "LP_RELAY_PORT": str(t["port"]), "LP_REGISTRY": self.registry,
                  "LP_NO_DESKTOP_NOTIFY": "1", "LP_NO_NOTICES": "1",
                  "LP_KEYD_IDLE": os.environ.get("LP_MANAGED_IDLE") or "600"})   # an idle owner costs no memory
        return e

    def allowed(self, owner):
        """Per-owner 'managed: on' flag, set by hand by the operator for now (lp keyhost allow @owner). No billing here."""
        if os.environ.get("LP_MANAGED_OPEN") == "1":
            return True
        return bool((util.load_json(self.afile, {}) or {}).get(owner, {}).get("on"))

    def x_pub(self):
        from . import keyhost
        r = keyhost.sealer_ask(self.sealer, {"op": "status"})
        if not r.get("x_pub"):
            raise LpError("sealed")
        return r["x_pub"]

    def create(self, owner, pubs):
        with self.lock:
            if owner not in self.tenants:
                used = {t["port"] for t in self.tenants.values()}
                port = self.base_port + 1
                while port in used:
                    port += 2
                self.tenants[owner] = {"port": port, "created": util.now()}
                util.save_json(self.tfile, self.tenants)
        os.makedirs(self.home(owner), mode=0o700, exist_ok=True)
        r = subprocess.run(self.lp_cmd + ["keys", "host", "init", "--owner", owner, "--owner-pubs=" + ",".join(pubs),   # key=value: a base64url key may start with "-"
                                          "--registry", self.registry, "--registry-pub=" + self.registry_pub, "--name", "managed",
                                          "--mode", "managed", "--x-pub=" + self.x_pub(), "--sealer-socket", self.sealer, "--json"],
                           env=self.env(owner), capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise LpError("tenant init failed: %s" % (r.stderr or r.stdout)[-300:])
        self.start(owner)                     # answer only when the injector is listening (the owner pushes next)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def start(self, owner, wait=15):
        """Start the owner's injector on demand (it stops itself after LP_MANAGED_IDLE seconds without calls), and
        return once it listens. Idle owners cost a few KB of disk and nothing else."""
        port = self.tenants[owner]["port"]
        with self.lock:
            p = self.procs.get(owner)
            if not (p and p.poll() is None):
                out = open(os.path.join(self.home(owner), "keyd.out"), "ab")
                self.procs[owner] = subprocess.Popen(self.lp_cmd + ["keyd", "run"], env=self.env(owner), stdout=out,
                                                     stderr=out, stdin=subprocess.DEVNULL)
                out.close()
        t0 = time.time()
        while time.time() - t0 < wait:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.1)
        return False

    def supervise(self):
        while True:      # reap exited injectors (idle stop) so they do not linger as zombies
            for owner, p in list(self.procs.items()):
                if p.poll() is not None:
                    self.procs.pop(owner, None)
            time.sleep(10)

    def leave(self, owner):
        import shutil
        with self.lock:
            p = self.procs.pop(owner, None)
            if p:
                p.terminate()
                try:
                    p.wait(10)
                except Exception:
                    p.kill()
            shutil.rmtree(self.home(owner), ignore_errors=True)
            self.tenants.pop(owner, None)
            util.save_json(self.tfile, self.tenants)

    def owner_pubs(self, owner):
        from . import client
        u = client.Registry(base=self.registry, timeout=10).get("/v1/users/%s" % owner)
        return [p for p in (u.get("pubkeys") or [u.get("pubkey")]) if p]

    def check_owner(self, method, target, headers, body):
        from . import client, ed25519
        who = (httpio.hget(headers, "X-LP-User") or "").lstrip("@").lower()
        ts, sig = httpio.hget(headers, "X-LP-Time") or "", httpio.hget(headers, "X-LP-Sig") or ""
        if not who or not ts or not sig:
            return None, "owner signature required"
        try:
            if abs(time.time() - int(ts)) > 300:
                return None, "signature time outside the allowed window"
        except ValueError:
            return None, "bad X-LP-Time"
        try:
            pubs = self.owner_pubs(who)
        except LpError:
            return None, "unknown user"
        payload = client.signing_payload(method, target, ts, body)
        for p in pubs:
            try:
                if ed25519.verify(client.b64d(p), payload, client.b64d(sig)):
                    return who, None
            except Exception:
                pass
        return None, "bad signature"


def ticket_owner(body):
    try:
        t = json.loads(body.decode()).get("ticket", "")
        payload = t.split(".", 1)[0]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()).get("owner")
    except Exception:
        return None


class RouterHandler(socketserver.StreamRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(300)

    def reply(self, code, obj):
        httpio.write_response(self.wfile, code, "OK" if code == 200 else "Error", [("Content-Type", "application/json")],
                              json.dumps(obj).encode())

    def forward(self, owner, method, target, headers, body):
        r = self.server.router
        t = r.tenants.get(owner)
        if not t:
            return self.reply(404, {"error": "no managed keys for @%s" % owner, "rule": "managed-unknown-owner", "retry": False})
        if not r.allowed(owner):
            return self.reply(503, {"error": "managed hosting is off for @%s; their keys are back on their own machine" % owner,
                                    "rule": "managed-off", "retry": False, "next_step": "ask @%s to check lp keys status" % owner})
        r.start(owner)
        try:
            up = socket.create_connection(("127.0.0.1", t["port"]), timeout=30)
        except OSError:
            return self.reply(503, {"error": "the managed injector for @%s is restarting; retry in a few seconds" % owner,
                                    "retry": True})
        hdrs = [(k, v) for k, v in headers if k.lower() not in httpio.HOP and k.lower() not in ("content-length", "host")]
        head = "%s %s HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\nContent-Length: %d\r\n" % (method, target, len(body or b""))
        head += "".join("%s: %s\r\n" % (k, v) for k, v in hdrs) + "\r\n"
        up.sendall(head.encode("latin-1") + (body or b""))
        n = 0
        status = "?"
        try:
            while True:
                c = up.recv(65536)
                if not c:
                    break
                if n == 0:
                    status = c[9:12].decode("latin-1", "replace")
                n += len(c)
                self.wfile.write(c)
                self.wfile.flush()
        finally:
            up.close()
        r.log("%s %s owner=%s status=%s bytes=%d" % (method, target.split("?")[0], owner, status, n))

    def handle(self):
        r = self.server.router
        try:
            req = httpio.read_request(self.rfile)
            if not req:
                return
            method, target, _, headers = req
            body = httpio.read_body(self.rfile, headers)
            path = target.split("?")[0]
            if path in ("/", "/v1/health"):
                from . import keyhost
                return self.reply(200, {"ok": True, "service": "lp-managed-keyhost", "sealed": keyhost.sealer_state(r.sealer),
                                        "transparency": "https://logicpacks.io/managed"})
            if path == "/v1/host/info" and not httpio.hget(headers, "X-LP-User"):
                try:
                    xp = r.x_pub()
                except Exception:
                    xp = None
                return self.reply(200, {"ok": True, "service": "lp-keyhost", "mode": "managed", "x_pub": xp,
                                        "owner": None, "host_id": None})
            if path.startswith("/v1/relay") and method == "POST":
                owner = ticket_owner(body)
                if not owner:
                    return self.reply(400, {"error": "relay needs a ticket"})
                return self.forward(owner, method, target, headers, body)
            if path in ("/v1/managed/enroll", "/v1/managed/leave") or path.startswith("/v1/host/"):
                owner, err = r.check_owner(method, target, headers, body)
                if err:
                    return self.reply(403, {"error": err})
                if path == "/v1/managed/enroll":
                    if not r.allowed(owner):
                        r.log("enroll owner=%s refused: managed not on" % owner)
                        return self.reply(402, {"error": "managed hosting is not switched on for @%s yet. Self-hosting is free: "
                                                         "lp keys host install user@host" % owner, "rule": "managed-not-enabled",
                                                "retry": False})
                    try:
                        return self.reply(200, r.create(owner, r.owner_pubs(owner)))
                    except LpError as e:
                        code = 503 if "sealed" in str(e) else 500
                        r.log("enroll owner=%s failed: %s" % (owner, str(e)[:120]))
                        return self.reply(code, {"error": "managed host is %s" % ("sealed (waiting for its operator)" if code == 503
                                                                                   else "unable to enroll right now")})
                if path == "/v1/managed/leave":
                    r.leave(owner)
                    r.log("leave owner=%s (tenant directory deleted)" % owner)
                    return self.reply(200, {"ok": True, "deleted": True})
                return self.forward(owner, method, target, headers, body)
            return self.reply(404, {"error": "not found"})
        except (httpio.BadRequest, OSError, socket.timeout):
            pass


class TServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


def run_router(port, data, sealer_sock, registry, registry_pub):
    from . import keyd
    r = Router(data, sealer_sock, registry, registry_pub, keyd.lp_command())
    threading.Thread(target=r.supervise, daemon=True).start()
    srv = TServer(("127.0.0.1", int(port)), RouterHandler)
    srv.router = r
    r.log("managed router on 127.0.0.1:%d, %d tenant(s)" % (int(port), len(r.tenants)))
    srv.serve_forever()


def cmd_keyhost(argv):
    """`lp keyhost sealer|unseal|seal|status|router` (server side of the managed host; not for owners)."""
    import argparse
    from . import keyhost
    p = argparse.ArgumentParser(prog="lp keyhost")
    sub = p.add_subparsers(dest="c")
    x = sub.add_parser("sealer")
    x.add_argument("--registry-pub", help="the registry's ticket-signing key (b64): data keys only for calls it signed a ticket for")
    x.add_argument("--socket", default="/run/lp-managed/sealer.sock")
    x.add_argument("--unseal-socket", default="/run/lp-managed-unseal/unseal.sock")
    x = sub.add_parser("unseal", help="read the X25519 private key (b64) from stdin and give it to the sealer")
    x.add_argument("--unseal-socket", default="/run/lp-managed-unseal/unseal.sock")
    x.add_argument("--expect-pub", default=keyhost.MANAGED_X_PUB or None)
    x = sub.add_parser("seal", help="drop the key from the sealer's memory (managed calls get 503 until unsealed)")
    x.add_argument("--unseal-socket", default="/run/lp-managed-unseal/unseal.sock")
    x = sub.add_parser("status")
    x.add_argument("--unseal-socket", default="/run/lp-managed-unseal/unseal.sock")
    x = sub.add_parser("router")
    x.add_argument("--port", type=int, default=19670)
    x.add_argument("--data", default="/var/lib/lp-managed")
    x.add_argument("--socket", default="/run/lp-managed/sealer.sock")
    x.add_argument("--registry", default="http://127.0.0.1:19650")
    x.add_argument("--registry-pub", required=True)
    x = sub.add_parser("genkey", help="(operator, once) a new managed X25519 key pair: private to stdout as JSON")
    for c in ("allow", "deny"):
        x = sub.add_parser(c, help="(operator) switch managed hosting on/off for an owner (manual until billing exists)")
        x.add_argument("owner")
        x.add_argument("--note", default="")
        x.add_argument("--data", default="/var/lib/lp-managed")
    x = sub.add_parser("owners")
    x.add_argument("--data", default="/var/lib/lp-managed")
    x = sub.add_parser("purge", help="(operator) delete an owner's tenant completely; stop the router first")
    x.add_argument("owner")
    x.add_argument("--data", default="/var/lib/lp-managed")
    x.add_argument("--port", type=int, default=19670)
    a = p.parse_args(argv)
    if a.c in ("allow", "deny", "owners"):
        f = os.path.join(a.data, "allowed.json")
        d = util.load_json(f, {}) or {}
        if a.c != "owners":
            o = a.owner.lstrip("@").lower()
            d[o] = {"on": a.c == "allow", "note": a.note, "at": util.now()}
            util.save_json(f, d)
        print(json.dumps(d, indent=2))
        return 0
    if a.c == "purge":    # operator: delete an owner's tenant completely (router must be stopped: it holds tenants in memory)
        import shutil
        try:
            socket.create_connection(("127.0.0.1", a.port), timeout=1).close()
            raise LpError("stop the router first (systemctl stop lp-managed-router), then purge, then start it")
        except OSError:
            pass
        o = a.owner.lstrip("@").lower()
        for name in ("tenants.json", "allowed.json"):
            f = os.path.join(a.data, name)
            d = util.load_json(f, {}) or {}
            d.pop(o, None)
            util.save_json(f, d)
        shutil.rmtree(os.path.join(a.data, "tenants", o), ignore_errors=True)
        print(json.dumps({"purged": o}))
        return 0
    if a.c == "sealer":
        for s in (a.socket, a.unseal_socket):
            os.makedirs(os.path.dirname(s), exist_ok=True)
        if not a.registry_pub:
            raise LpError("the sealer needs --registry-pub: it unseals only for calls with a registry-signed ticket")
        keyhost.run_sealer(a.socket, a.unseal_socket, keyhost.b64d(a.registry_pub))
        return 0
    if a.c == "unseal":
        k = sys.stdin.readline().strip()
        out = keyhost.sealer_ask(a.unseal_socket, {"op": "unseal", "x_priv": k, "expect_pub": a.expect_pub})
        del k
        print(json.dumps({"unsealed": out.get("unsealed"), "x_pub": out.get("x_pub")}))
        return 0 if out.get("unsealed") else 1
    if a.c in ("seal", "status"):
        print(json.dumps(keyhost.sealer_ask(a.unseal_socket, {"op": a.c})))
        return 0
    if a.c == "router":
        run_router(a.port, a.data, a.socket, a.registry, a.registry_pub)
        return 0
    if a.c == "genkey":
        k, pub = keyhost.new_x25519()
        print(json.dumps({"x_priv": keyhost.b64e(k), "x_pub": keyhost.b64e(pub)}))
        return 0
    p.print_help()
    return 2
