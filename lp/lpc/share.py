"""`lpc share [dir]`: a link to this folder's workspace for a friend, served from this computer through a Cloudflare tunnel.

  lpc share [dir]                      start (or reuse) the folder's lpws, open its share port, start cloudflared, print the links
  lpc share --domain app.example.com   the tunnel + DNS record in YOUR Cloudflare account (lpc connect cloudflare)
  lpc share --stop [dir]               end the link (also: Ctrl+C in the lpc share window, the laptop sleeping, lpc stopping)
  lpc share --people | --approve PID | --kick PID | --invite viewer|developer   [dir]

Where the link comes from, in order:
  1. --domain: their own Cloudflare account (a named tunnel + a proxied CNAME, made here with their token, removed on stop).
  2. the LogicPacks API (POST /v1/share/tunnels): a named tunnel on our domain, <name>-lpc.<our share domain>. Tried with a short
     timeout; it may not answer (the API is moving).
  3. otherwise a Cloudflare quick tunnel (*.trycloudflare.com), and we say so plainly (TEMP_NOTE).
cloudflared runs on this computer (lp/lpc/cloudflared.py: pinned, sha256-checked) and points ONLY at lpws's share port, with the
Host header set to a secret lpws made (share.rs): requests there are visitors, never the owner. Secrets (the tunnel token, the
Host secret) go to cloudflared in its environment, never on its command line.

Links carry a one-time invite in the URL fragment (#t=..., never sent to Cloudflare or kept in logs): a viewer link (read only)
and a developer link (a terminal and edits, after the owner lets them in: the card in the owner's page, or --approve).
"""
import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

from . import cloudflared

TEMP_NOTE = "temporary link (trycloudflare), our own links come back when LogicPacks API is online"
API_DOWN = "The LogicPacks API is not answering right now, so there is no link on our domain."
API_NO_LINK = "The LogicPacks API did not hand out a link on our domain."
QUICK_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
IS_WIN = sys.platform.startswith("win")
API_TIMEOUT = 4


class ShareError(Exception):
    pass


def _say(*a):
    print(*a, flush=True)


def home():
    h = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    os.makedirs(h, exist_ok=True)
    return h


def folder_of(p):
    return os.path.realpath(os.path.abspath(os.path.expanduser(p or ".")))


def key(folder):
    return hashlib.sha256(folder.encode("utf-8")).hexdigest()[:16]


def state_file(folder):
    d = os.path.join(home(), "share")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, key(folder) + ".json")


def _read(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write(p, v):
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(v, f, indent=1)
    os.replace(tmp, p)


def _rm(p):
    try:
        os.remove(p)
    except OSError:
        pass


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if IS_WIN:      # OpenProcess + GetExitCodeProcess (no tasklist run, whose output matched pid 12 inside 1234)
        from lp.util import pid_alive as _w
        return _w(pid)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _reap(pid):
    """A child of this process that ended stays a zombie (and 'alive' to os.kill(pid, 0)) until it is waited for."""
    if IS_WIN:
        return
    try:
        os.waitpid(int(pid), os.WNOHANG)
    except (ChildProcessError, OSError, ValueError):
        pass


def kill(pid, wait=5.0):
    _reap(pid)
    if not pid_alive(pid):
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        else:
            os.kill(int(pid), signal.SIGTERM)
    except OSError:
        return
    t0 = time.time()
    while time.time() - t0 < wait:
        _reap(pid)
        if not pid_alive(pid):
            break
        time.sleep(0.1)
    _reap(pid)
    if pid_alive(pid) and not IS_WIN:
        try:
            os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass


# ------------------------------------------------------------------ lpws (the folder's workspace server)
def _http(port, method, path, body=None, cookie=None, timeout=10):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    data = json.dumps(body).encode() if body is not None else None
    h = {"Host": "127.0.0.1:%d" % port, "Origin": "http://127.0.0.1:%d" % port, "X-Lpws": "1", "User-Agent": "lpc-share"}
    if data is not None:
        h["Content-Type"] = "application/json"
    if cookie:
        h["Cookie"] = cookie
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            j = json.loads(raw.decode() or "{}")
        except ValueError:
            j = {}
        return r.status, j, r.getheader("Set-Cookie") or ""
    finally:
        c.close()


def lpws_bin():
    b = os.environ.get("LPC_LPWS")
    if b:
        return b
    try:
        from . import binaries      # the lpc launcher's resolver (manifest, sha256), when this build has it
        return binaries.resolve("lpws")
    except Exception:
        pass
    for p in (os.path.join(home(), "bin", "lpws.exe" if IS_WIN else "lpws"), shutil.which("lpws")):
        if p and os.path.isfile(p):
            return p
    raise ShareError("lpws (the workspace server) is not on this computer: run `lpc code .` once, or set LPC_LPWS")


def _free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def ensure_lpws(folder):
    """{port, bin, state, ours}: the folder's running lpws (the one `lpc code .` uses), else one started here."""
    if not os.environ.get("LPC_LPWS"):
        try:
            from . import servers   # lpc's own registry: one server per folder, shared with `lpc code .`
        except ImportError:
            servers = None
        if servers is not None:
            try:
                e, _reused = servers.ensure(folder, "code")
            except Exception as x:   # StartError, a binary that could not be fetched
                raise ShareError("could not start the workspace server: %s" % x)
            return {"port": e["port"], "bin": e["bin"], "state": e["state"], "ours": False}
    b = lpws_bin()
    st = os.path.join(home(), "ws", "share-" + key(folder))
    os.makedirs(st, exist_ok=True)
    rec = _read(os.path.join(st, "lpc-share-server.json")) or {}
    if rec.get("port") and pid_alive(rec.get("pid")):
        try:
            if _http(rec["port"], "GET", "/healthz", timeout=1)[0] == 200:
                return {"port": rec["port"], "bin": b, "state": st, "ours": True, "pid": rec["pid"]}
        except OSError:
            pass
    port = _free_port()
    log = open(os.path.join(st, "lpws.log"), "ab")
    kw = {"creationflags": 0x00000008 | 0x00000200} if IS_WIN else {"start_new_session": True}
    p = subprocess.Popen([b, "serve", "--local", "--port", str(port), "--host", "127.0.0.1", "--root", folder, "--state", st],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kw)
    log.close()
    t0 = time.time()
    while time.time() - t0 < 20:
        if p.poll() is not None:
            raise ShareError("lpws exited (code %s); log: %s" % (p.returncode, os.path.join(st, "lpws.log")))
        try:
            if _http(port, "GET", "/healthz", timeout=0.5)[0] == 200:
                _write(os.path.join(st, "lpc-share-server.json"), {"pid": p.pid, "port": port})
                return {"port": port, "bin": b, "state": st, "ours": True, "pid": p.pid}
        except OSError:
            pass
        time.sleep(0.05)
    p.kill()
    raise ShareError("lpws did not answer within 20 s")


def owner_cookie(ent):
    """A sign-in as the owner on this lpws, made the way the laptop's own browser gets one (a one-time pairing)."""
    r = subprocess.run([ent["bin"], "pair", "--state", ent["state"], "--label", "owner lpc-share", "--ttl", "60"],
                       capture_output=True, text=True, timeout=10)
    tok = (r.stdout.strip().splitlines() or [""])[-1].strip()
    if r.returncode or not tok:
        raise ShareError("could not sign in to lpws (lpws pair exited %d)" % r.returncode)
    st, _, sc = _http(ent["port"], "GET", "/api/pair?token=" + tok)
    m = re.match(r"\s*([^=;\s]+=[^;]+)", sc)
    if st != 200 or not m:
        raise ShareError("lpws refused the pairing (%d)" % st)
    return m.group(1)


class Owner:
    """The owner's calls on the folder's lpws: the share port (share.rs) and people (people_local.rs, M13: the one store of invites)."""

    def __init__(self, ent, cookie=None):
        self.port = ent["port"]
        self.cookie = cookie or owner_cookie(ent)

    def call(self, method, path, body=None):
        st, j, _ = _http(self.port, method, path, body if body is not None else ({} if method in ("POST", "DELETE") else None), self.cookie)
        if st != 200:
            raise ShareError(j.get("error") or "lpws said %d to %s" % (st, path))
        return j

    def start(self):
        return self.call("POST", "/api/share/start")

    def set_url(self, url):
        return self.call("POST", "/api/share/url", {"url": url})

    def stop(self):
        return self.call("POST", "/api/share/stop")

    def invite(self, role, name):
        """A one-time link (people_local: a pairing bound to a new person), on the share address once set_url ran."""
        j = self.call("POST", "/__lpm/people/shares", {"guest": name, "role": role, "days": 1})
        return j["invite"]

    def people(self):
        return self.call("GET", "/__lpm/people/shares").get("invites", [])

    def approve(self, pid):
        return self.call("POST", "/__lpm/people/shares/%s/approve" % pid)

    def kick(self, pid):
        return self.call("DELETE", "/__lpm/people/shares/%s" % pid)


# ------------------------------------------------------------------ where the tunnel comes from
WHY = {"text": None}     # why the last share had no link of ours (the account's plain sentence), shown under TEMP_NOTE


class _AccountApi:
    """The LogicPacks API with lpc's account credentials (lp.lpc.account, release-window/lpc-account.md): Bearer header, its api_base."""

    def __init__(self, c):
        self.base, self.h = c.api_base.rstrip("/"), c.headers()

    def _do(self, method, path, body=None):
        import urllib.request
        data = json.dumps(body).encode() if body is not None else None
        h = dict(self.h, **{"User-Agent": "lpc-share", "Content-Type": "application/json"})
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        with urllib.request.urlopen(r, timeout=API_TIMEOUT) as resp:
            return json.loads(resp.read().decode() or "{}")

    def post(self, path, body):
        return self._do("POST", path, body)

    def delete(self, path):
        return self._do("DELETE", path)


def _registry():
    """Something with post(path, body) / delete(path) on the LogicPacks API, or None when we should not try (and WHY says why)."""
    import importlib
    try:
        account = importlib.import_module("lp.lpc.account")
    except ImportError:
        account = None
    if account is not None:
        c = account.credentials("share")
        if c.route != "credits":
            WHY["text"] = c.why
            return None
        return _AccountApi(c)
    from lp import client        # builds without lpc's account module: lp's own signed identity
    if not client.have_identity():
        return None
    base = os.environ.get("LPC_SHARE_API")
    if not base:
        from lp import util
        base = util.registry_url()
    return client.Registry(base=base.rstrip("/"), timeout=API_TIMEOUT)


def _api_why(e):
    """The plain sentence for why the API gave no link: its own answer (lpd says e.g. "Share links on our domain are switched
    off right now ..."), else that it did not answer. Never the request or its headers (they carry the key)."""
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        try:
            j = json.loads(e.read(1 << 14).decode("utf-8", "replace") or "{}")
        except (OSError, ValueError):
            j = {}
        msg = j.get("error") if isinstance(j, dict) else None
        if isinstance(msg, dict):
            msg = msg.get("message")
        if isinstance(msg, str) and msg.strip():
            return re.sub(r"[\x00-\x1f\x7f]", " ", msg.strip())[:300]
        return "The LogicPacks API said %d to the share link request." % e.code
    return API_DOWN


def api_tunnel(label):
    """A named tunnel on our domain from the LogicPacks API, or None when it does not answer / says no (we never wait long)."""
    WHY["text"] = None
    if os.environ.get("LPC_SHARE_NO_API"):
        return None
    try:
        reg = _registry()
        if reg is None:
            return None
        t = reg.post("/v1/share/tunnels", {"label": label[:60]})
    except Exception as e:
        # signed in, but the API gave no link: its own sentence, else that it did not answer (--json never shows why: null)
        WHY["text"] = _api_why(e) or WHY["text"] or API_DOWN
        return None
    if not isinstance(t, dict) or not (t.get("token") and t.get("hostname") and t.get("id")):
        WHY["text"] = WHY["text"] or API_NO_LINK
        return None
    t.setdefault("url", "https://" + t["hostname"])
    return t


def api_beat(tid):
    try:
        reg = _registry()
        if reg:
            reg.post("/v1/share/tunnels/%s/beat" % tid, {})
    except Exception:
        pass


def api_delete(tid):
    try:
        reg = _registry()
        if reg:
            reg.delete("/v1/share/tunnels/%s" % tid)
    except Exception:
        pass


def _conn():
    try:
        from . import conn      # `lpc connect cloudflare` (M6, lp/lpc/conn.py): the person's own Cloudflare token, from the local key store
    except ImportError:
        try:
            from lp import conn  # before M6's modules moved under lp/lpc/
        except ImportError:
            raise ShareError("--domain needs `lpc connect cloudflare` (not in this build yet)")
    return conn


def zone_for(domain, zones):
    """The longest zone name that domain is in (app.shop.example.co.uk -> example.co.uk), or None."""
    best = None
    for z in zones:
        n = z.get("name", "")
        if (domain == n or domain.endswith("." + n)) and (best is None or len(n) > len(best["name"])):
            best = z
    return best


def domain_tunnel(domain, cf=None, account=None):
    """A named tunnel + proxied CNAME for `domain` in the person's own Cloudflare account. cf(method, path, body=None,
    query=None) -> result (lp.conn.cf); account = their account id."""
    if not re.match(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", domain or ""):
        raise ShareError("--domain wants a host name like app.example.com")
    if cf is None:
        c = _conn()
        cf = c.cf
        a = account or c.cf_account()
        account = a.get("id") if isinstance(a, dict) else a
    if not account:
        raise ShareError("no Cloudflare account found for this connection (lpc connect cloudflare)")
    zones = cf("GET", "/zones", query={"per_page": 50, "name": ".".join(domain.split(".")[-2:])}) or []
    z = zone_for(domain, zones) or zone_for(domain, cf("GET", "/zones", query={"per_page": 50}) or [])
    if not z:
        raise ShareError("%s is not in a zone of your Cloudflare account" % domain)
    existing = cf("GET", "/zones/%s/dns_records" % z["id"], query={"name": domain}) or []
    if existing:
        raise ShareError("%s already has a DNS record in your account; pick a new name or remove it first" % domain)
    import secrets
    t = cf("POST", "/accounts/%s/cfd_tunnel" % account,
           {"name": "lpc-%s-%s" % (re.sub(r"[^a-z0-9-]", "-", domain)[:40], secrets.token_hex(3)), "config_src": "local"})
    tid = t["id"]
    try:
        rec = cf("POST", "/zones/%s/dns_records" % z["id"], {"type": "CNAME", "name": domain, "content": "%s.cfargotunnel.com" % tid,
                                                             "proxied": True, "comment": "lpc share (removed when the share stops)"})
        tok = cf("GET", "/accounts/%s/cfd_tunnel/%s/token" % (account, tid))
    except Exception:
        try:
            cf("DELETE", "/accounts/%s/cfd_tunnel/%s" % (account, tid))
        except Exception:
            pass
        raise
    return {"id": tid, "token": tok if isinstance(tok, str) else (tok or {}).get("token", ""), "hostname": domain, "url": "https://" + domain,
            "account": account, "zone": z["id"], "dns": rec["id"]}


def domain_cleanup(t, cf=None):
    cf = cf or _conn().cf
    for m, p in (("DELETE", "/zones/%s/dns_records/%s" % (t["zone"], t["dns"])),
                 ("DELETE", "/accounts/%s/cfd_tunnel/%s/connections" % (t["account"], t["id"])),
                 ("DELETE", "/accounts/%s/cfd_tunnel/%s" % (t["account"], t["id"]))):
        for _ in range(5):    # the tunnel can only go once its connector is gone: a few tries
            try:
                cf(m, p)
                break
            except Exception as e:
                if getattr(e, "http", None) == 404:      # gone already (the share process cleaned up before --stop did)
                    break
                time.sleep(1)


# ------------------------------------------------------------------ cloudflared
def start_cloudflared(cf_bin, port, host, token=None, logp=None, wait=60):
    """(Popen, public url or None). Quick tunnel when no token. Secrets go in the environment."""
    logp = logp or os.path.join(home(), "share", "cloudflared.log")
    empty = os.path.join(home(), "share", "cloudflared-empty.yml")   # a person's ~/.cloudflared/config.yml would hijack a quick tunnel
    if not os.path.isfile(empty):
        open(empty, "w").close()
    env = dict(os.environ, TUNNEL_URL="http://127.0.0.1:%d" % port, TUNNEL_HTTP_HOST_HEADER=host, NO_AUTOUPDATE="true")
    env.pop("TUNNEL_TOKEN", None)
    argv = [cf_bin, "tunnel", "--no-autoupdate", "--config", empty]
    if token:
        env["TUNNEL_TOKEN"] = token
        argv += ["run"]
    log = open(logp, "wb")
    kw = {"creationflags": 0x00000200} if IS_WIN else {"start_new_session": True}
    p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kw)
    log.close()
    url, t0 = None, time.time()
    while time.time() - t0 < wait:
        txt = open(logp, "rb").read().decode("utf-8", "replace")
        if not token and not url:
            m = QUICK_RE.search(txt)
            url = m.group(0) if m else None
        if "Registered tunnel connection" in txt and (token or url):
            break
        if p.poll() is not None:
            raise ShareError("cloudflared exited (code %s); log: %s" % (p.returncode, logp))
        time.sleep(0.25)
    else:
        kill(p.pid)
        raise ShareError("cloudflared did not connect within %d s; log: %s" % (wait, logp))
    return p, url


# ------------------------------------------------------------------ a share
ROLES = ("viewer", "developer", "full")


class Share:
    """A running share (lp.lpc.share.share returns one): url, mode named|quick|domain, note, links {role: link}, stop()."""

    def __init__(self, folder, url, mode, note, owner, proc, ent, tunnel=None, cf=None):
        self.folder, self.url, self.mode, self.note, self.links = folder, url, mode, note, {}
        self.owner, self.proc, self.ent, self.tunnel, self._cf = owner, proc, ent, tunnel, cf
        self.why = WHY["text"] if mode == "quick" else None
        self.stopped = False

    def __getitem__(self, k):      # the SDK's dict-style access: s["url"]
        return getattr(self, k)

    def get(self, k, d=None):
        return getattr(self, k, d)

    def invite(self, role="viewer", name=None):
        return self.owner.invite(role, name or ("Viewer" if role == "viewer" else "Developer"))["link"]

    def people(self):
        return self.owner.people()

    def to_dict(self):
        return {"url": self.url, "mode": self.mode, "note": self.note or None, "why": self.why, "links": self.links, "folder": self.folder}

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        if self.proc is not None and hasattr(self.proc, "wait"):
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except Exception:
                kill(self.proc.pid)
        try:
            self.owner.stop()
        except Exception:
            pass
        if self.mode == "named" and self.tunnel:
            api_delete(self.tunnel["id"])
        if self.mode == "domain" and self.tunnel:
            domain_cleanup(self.tunnel, self._cf)
        if self.ent.get("ours") and self.ent.get("pid"):
            kill(self.ent["pid"])
            _rm(os.path.join(self.ent["state"], "lpc-share-server.json"))
        rec = _read(state_file(self.folder)) or {}
        if rec.get("pid") in (os.getpid(), None):
            _rm(state_file(self.folder))


def share(path=".", role="viewer", domain=None, say=None, cf=None, account=None, roles=None, name=None):
    """Start sharing `path`. Returns a Share (url, mode, note, links {role: one-time link}, stop()). roles: which links to make
    (default: viewer and developer when role is viewer, else just that role)."""
    say = say or (lambda *a: None)
    role = {"dev": "developer"}.get(role, role)   # the SDK says "dev"
    if role not in ROLES + (None,):
        raise ShareError("role is viewer, developer or full")
    folder = folder_of(path)
    if not os.path.isdir(folder):
        raise ShareError("no such folder %s" % folder)
    old = _read(state_file(folder))
    if old and pid_alive(old.get("pid")) and old.get("pid") != os.getpid():
        raise ShareError("this folder is shared already: %s  (lpc share --stop to end it)" % old.get("url"))
    ent = ensure_lpws(folder)          # first: no workspace server = a quick, plain failure before any download
    cf_bin = cloudflared.ensure(say=say)
    owner = Owner(ent)
    sp = owner.start()
    tunnel, mode, note = None, "quick", TEMP_NOTE
    proc = None
    try:
        if domain:
            tunnel, mode, note = domain_tunnel(domain.lower().strip("."), cf, account), "domain", ""
        else:
            tunnel = api_tunnel(os.path.basename(folder) or "workspace")
            if tunnel:
                mode, note = "named", ""
        proc, qurl = start_cloudflared(cf_bin, sp["port"], sp["host"], token=tunnel and tunnel["token"])
        url = tunnel["url"] if tunnel else qurl
        owner.set_url(url)
        s = Share(folder, url, mode, note, owner, proc, ent, tunnel, cf)
        for r in roles or (["viewer", "developer"] if role in ("viewer", None) else [role]):
            s.links[r] = s.invite(r, name)
    except BaseException:
        if proc is not None:
            kill(proc.pid)
        try:
            owner.stop()
        except Exception:
            pass
        if mode == "domain" and tunnel:
            domain_cleanup(tunnel, cf)
        if mode == "named" and tunnel:
            api_delete(tunnel["id"])
        if ent.get("ours") and ent.get("pid"):       # an lpws started only for this share goes with it
            kill(ent["pid"])
            _rm(os.path.join(ent["state"], "lpc-share-server.json"))
        raise
    _write(state_file(folder), {"pid": os.getpid(), "cf_pid": proc.pid, "url": url, "mode": mode, "port": ent["port"],
                                "bin": ent["bin"], "state": ent["state"], "started": int(time.time()),
                                "tunnel": {k: tunnel.get(k) for k in ("id", "hostname", "account", "zone", "dns")} if tunnel else None})
    return s


def _attach(folder):
    rec = _read(state_file(folder))
    if not rec or not pid_alive(rec.get("cf_pid")):
        raise ShareError("this folder is not shared right now (lpc share)")
    return rec, Owner({"port": rec["port"], "bin": rec["bin"], "state": rec["state"]})


def stop_folder(folder):
    """--stop from another terminal: ask the lpc share process to end (it cleans up), else end it here."""
    rec = _read(state_file(folder))
    if not rec:
        return False
    pid = rec.get("pid")
    if pid and pid != os.getpid() and pid_alive(pid):
        kill(pid, wait=15)
    if pid_alive(rec.get("cf_pid")):
        kill(rec["cf_pid"])
    try:
        Owner({"port": rec["port"], "bin": rec["bin"], "state": rec["state"]}).stop()
    except Exception:
        pass
    t = rec.get("tunnel") or {}
    if rec.get("mode") == "named" and t.get("id"):
        api_delete(t["id"])
    if rec.get("mode") == "domain" and t.get("dns"):
        try:
            domain_cleanup(t)
        except ShareError:
            pass
    _rm(state_file(folder))
    return True


# ------------------------------------------------------------------ the command
def _parser():
    p = argparse.ArgumentParser(prog="lpc share", description="A link to this folder's workspace for a friend (served from this computer).")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--domain")
    p.add_argument("--role", choices=list(ROLES))
    p.add_argument("--name")
    p.add_argument("--stop", action="store_true")
    p.add_argument("--people", action="store_true")
    p.add_argument("--approve", metavar="ID")
    p.add_argument("--kick", metavar="ID")
    p.add_argument("--invite", choices=list(ROLES))
    p.add_argument("--json", action="store_true")
    p.add_argument("--yes", action="store_true")
    return p


def _out():
    try:
        from . import out
        return out
    except ImportError:
        return None


_LP_CODES = {9: "missing_dependency", 12: "network", 13: "forbidden", 6: "not_found", 8: "conflict", 7: "limit", 11: "timeout"}


def _fail(e):
    """A ShareError / CfError / lp's LpError (lp/lpc/conn.py: Cloudflare refused or did not answer) as lpc's documented error
    (lp/lpc/out.py) when this build has it. Messages from conn are scrubbed of tokens there already."""
    o = _out()
    msg = str(e)
    lp_code = getattr(e, "code", None) if not isinstance(e, (ShareError, cloudflared.CfError)) else None
    if o is not None and isinstance(lp_code, int):
        raise o.Fail(_LP_CODES.get(lp_code, "error"), msg)
    if o is None:
        sys.stderr.write("lpc share: %s\n" % msg)
        return 1
    code = ("conflict" if ("shared already" in msg or "already has a DNS record" in msg) else "not_found" if ("not shared right now" in msg or "no such" in msg.lower()) else
            "missing_dependency" if ("not on this computer" in msg or "cloudflared build" in msg) else
            "network" if "download" in msg else "timeout" if "did not connect" in msg or "did not answer" in msg else "error")
    raise o.Fail(code, msg)


def run(argv):
    try:
        a = _parser().parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    o = _out()
    js = a.json or (o is not None and o.json_mode())

    def emit(obj, human):
        if js:
            if o is None or not o.emit_now(obj):     # out.emit_now: out right away, even while the share keeps running
                print(json.dumps(dict({"ok": True}, **obj)), flush=True)
        else:
            human(obj)
    folder = folder_of(a.dir)
    try:
        if a.stop:
            emit({"stopped": stop_folder(folder)}, lambda v: _say("Share ended." if v["stopped"] else "This folder was not shared."))
            return 0
        if a.people or a.approve or a.kick or a.invite:
            rec, ow = _attach(folder)
            if a.approve:
                ow.approve(a.approve)
                emit({"approved": a.approve}, lambda v: _say("Let in."))
            elif a.kick:
                ow.kick(a.kick)
                emit({"removed": a.kick}, lambda v: _say("Removed."))
            elif a.invite:
                link = ow.invite(a.invite, a.name or a.invite.capitalize())["link"]
                emit({"links": {a.invite: link}}, lambda v: _say(link))
            else:
                ppl = [{k: p.get(k) for k in ("id", "name", "level", "state", "waiting")} for p in ow.people()]

                def show(v):
                    for p in v["people"]:
                        _say("%-14s %-10s %-8s %s%s" % (p["id"], p["level"], p["state"], p["name"], "  (waiting: lpc share --approve %s)" % p["id"] if p["waiting"] else ""))
                    if not v["people"]:
                        _say("Nobody yet.")
                emit({"people": ppl}, show)
            return 0
        s = share(folder, role=a.role or "viewer", domain=a.domain, say=(lambda *x: sys.stderr.write(" ".join(map(str, x)) + "\n")) if js else _say,
                  roles=[a.role] if a.role else None, name=a.name)
    except (ShareError, cloudflared.CfError) as e:
        return _fail(e)
    except Exception as e:
        from lp.util import LpError
        if not isinstance(e, LpError):
            raise
        return _fail(e)
    return serve_forever(s, emit if js else None)


def serve_forever(s, emit=None):
    stop = {"now": False}

    def _end(*_):
        stop["now"] = True
    for sg in (signal.SIGINT, signal.SIGTERM) + ((signal.SIGHUP,) if hasattr(signal, "SIGHUP") else ()):
        try:
            signal.signal(sg, _end)
        except (ValueError, OSError):
            pass
    say = (lambda *a: sys.stderr.write(" ".join(map(str, a)) + "\n")) if emit else _say
    if emit:
        emit(s.to_dict(), None)
    else:
        if s.note:
            _say(s.note + (" (%s)" % s.why.rstrip(".") if s.why else ""))
        _say("Sharing %s at %s" % (s.folder, s.url))
        for r, l in s.links.items():
            _say("  %-9s %s" % (r, l))
        _say("Each link works once. More: lpc share --invite viewer|developer. Developers wait until you let them in (People in your page, or lpc share --approve <id>).")
        _say("The link lives while this runs and the computer is awake. Ctrl+C ends it.")
    seen, last_beat = {}, time.time()
    try:
        while not stop["now"]:
            time.sleep(0.5)
            if s.proc.poll() is not None:
                say("cloudflared stopped; the link is down.")
                break
            if s.mode == "named" and time.time() - last_beat > 300:
                api_beat(s.tunnel["id"])
                last_beat = time.time()
            try:
                for p in s.people():
                    st = "waiting" if p.get("waiting") else p.get("state")
                    if seen.get(p["id"]) != st:
                        seen[p["id"]] = st
                        if st == "waiting":
                            say("%s wants in as %s: lpc share --approve %s   (or --kick %s)" % (p["name"], p.get("level"), p["id"], p["id"]))
                        elif st == "active":
                            say("%s is in (%s)." % (p["name"], p.get("level")))
            except (ShareError, OSError):
                pass
            time.sleep(1.5)
    finally:
        s.stop()
        say("Share ended.")
    return 0


def main(argv=None):
    return run(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    sys.exit(main())
