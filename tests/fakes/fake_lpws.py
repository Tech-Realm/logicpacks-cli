"""A stand-in for the lpws binary in the lpc e2e tests (tests/lpc_e2e/), with one-time pairing like the real one.

  serve --port N --root DIR --state DIR [--local] [--host H] [--title T]
        GET  /healthz         {"ok": true, "kind": "serve", "root", "pid"}
        GET  /, /pair         200 html
        POST /api/pair {"token"} (or GET ?token=)   200 + Set-Cookie the first time, 401 after (used or expired)
        POST /api/stop        (signed in) stops the server and says so (lp.lpc.registry.clean_stop)
  pair --state DIR [--label L] [--ttl S]   prints a token; its sha256 + expiry go to DIR/auth.json
  hub --open DIR [--kind K] [--no-browser] [--port N]
        like M3's `lpws hub`: one per user in $LP_HOME/hub (else $HOME/.logicpacks/hub). A live hub (hub.json: pid, port,
        /healthz says "hub": true) gets a fresh one-time token and this process prints its link and exits 0; with none,
        this process becomes the hub (hub.json + url written, removed again on SIGTERM/SIGINT). Either way it prints
        "LogicPacks is open: http://127.0.0.1:P/pair#token=T&open=DIR[&kind=K&go=1]". Its /api/pair needs X-LP-Hub: 1.
  version

Tokens live in <state>/auth.json in lpws's own format ({"pairings": [{"hash", "label", "created", "expires"}],
"clients": []}), so the tokens lpc writes itself (lp.lpc.fast.pair_into, POSIX) work here as on the real binary. The
file is read and written under a flock on <state>/auth.lock, the lock pair_into takes (a lock file on Windows).

Stdlib only. LPWS_FAKE_EXIT=<code> makes serve/hub exit at once with that code (a binary that dies before ready);
LPWS_FAKE_NO_HUB=1 makes it an lpws without `hub` (usage, exit 2), like the live lpws before M3.
"""
import hashlib
import json
import os
import secrets
import signal
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

KINDS = ("code", "creative", "terminal", "jupyter", "python")
LINE = "LogicPacks is open: "


class _Srv(ThreadingHTTPServer):
    """ThreadingHTTPServer without the socket.getfqdn() reverse lookup in server_bind (slow on some Macs)."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def arg(name, default=None):
    a = sys.argv
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default


# ---------------------------------------------------------------- auth.json, lpws's format
class _Locked:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        p = os.path.join(self.state, "auth.lock")
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl:
            self.fd = os.open(p, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
            self.file = None
            return self
        self.fd, self.file = None, p + ".x"
        t0 = time.time()
        while True:
            try:
                os.close(os.open(self.file, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except FileExistsError:
                if time.time() - t0 > 5:
                    os.remove(self.file)
                time.sleep(0.005)

    def __exit__(self, *a):
        if self.fd is not None:
            os.close(self.fd)
        if self.file:
            os.remove(self.file)


def _load(state):
    try:
        with open(os.path.join(state, "auth.json"), "rb") as f:
            v = json.loads(f.read() or b"{}")
    except (OSError, ValueError):
        v = {}
    if not isinstance(v, dict):
        v = {}
    for k in ("pairings", "clients"):
        if not isinstance(v.get(k), list):
            v[k] = []
    return v


def _save(state, v):
    p = os.path.join(state, "auth.json")
    tmp = p + ".%d.tmp" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(v, f, indent=1)
    os.replace(tmp, p)


def pair_create(state, label="owner", ttl=300):
    os.makedirs(state, exist_ok=True)
    tok = secrets.token_urlsafe(24)
    with _Locked(state):
        t = int(time.time())
        v = _load(state)
        v["pairings"] = [p for p in v["pairings"] if isinstance(p, dict) and int(p.get("expires") or 0) > t]
        v["pairings"].append({"hash": hashlib.sha256(tok.encode()).hexdigest(), "label": label, "created": t,
                              "expires": t + int(ttl)})
        _save(state, v)
    return tok


def pair_consume(state, tok):
    """The label of the unexpired pairing `tok` names (and it is used up), or None."""
    h = hashlib.sha256((tok or "").encode()).hexdigest()
    with _Locked(state):
        t = time.time()
        v = _load(state)
        live = [p for p in v["pairings"] if isinstance(p, dict) and int(p.get("expires") or 0) > t]
        hit = [p for p in live if p.get("hash") == h]
        if hit:
            live.remove(hit[0])
            v["clients"].append({"label": hit[0].get("label"), "created": int(t)})
        v["pairings"] = live
        _save(state, v)
    return hit[0].get("label") if hit else None


# ---------------------------------------------------------------- the HTTP side
def _handler(kind, root, state, on_stop, hub=False):
    cookies = set()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", headers=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _pair(self, tok):
            label = pair_consume(state, tok)
            if label is None:
                return self._send(401, json.dumps({"error": "This sign-in link was used already or has expired."}).encode())
            c = secrets.token_urlsafe(16)
            cookies.add(c)
            name = "lphub" if hub else "lpws_fake"
            return self._send(200, json.dumps({"ok": True, "label": label}).encode(),
                              headers=[("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Strict" % (name, c))])

        def _signed_in(self):
            for part in (self.headers.get("Cookie") or "").split(";"):
                if part.strip().partition("=")[2] in cookies:
                    return True
            return False

        def do_GET(self):
            u = urlsplit(self.path)
            if u.path == "/healthz":
                d = {"ok": True, "kind": kind, "pid": os.getpid()}
                d.update({"hub": True} if hub else {"root": root})
                return self._send(200, json.dumps(d).encode())
            if u.path == "/api/pair" and not hub:
                return self._pair((parse_qs(u.query).get("token") or [""])[0])
            if u.path in ("/", "/pair"):
                return self._send(200, b"<!doctype html><title>lpws fake %s</title>" % kind.encode(), "text/html")
            return self._send(404, b"{}")

        def do_POST(self):
            p = urlsplit(self.path).path
            if hub and self.headers.get("X-LP-Hub") != "1":       # the real hub refuses a POST without it (CSRF)
                return self._send(403, b'{"error": "refused"}')
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            if p == "/api/pair":
                try:
                    tok = json.loads(raw or b"{}").get("token", "")
                except (ValueError, AttributeError):
                    tok = ""
                return self._pair(tok)
            if p == "/api/stop":
                if not self._signed_in():
                    return self._send(401, b'{"error": "sign in first"}')
                self._send(200, b'{"ok": true}')
                on_stop()
                return None
            return self._send(404, b"{}")
    return H


def _serve_forever(srv, on_exit=None):
    def bye(*a):
        try:
            if on_exit:
                on_exit()
        finally:
            os._exit(0)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, bye)
    srv.stop = bye
    srv.serve_forever()


def serve():
    port, root, state = int(arg("--port")), arg("--root"), arg("--state")
    os.makedirs(state, exist_ok=True)
    holder = {}
    srv = _Srv((arg("--host", "127.0.0.1"), port), _handler("serve", root, state, lambda: holder["srv"].stop()))
    holder["srv"] = srv
    _serve_forever(srv)


def _hub_dir():
    lh = os.environ.get("LP_HOME")
    if lh:
        return os.path.join(lh, "hub")
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, ".logicpacks", "hub")


def _alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):           # os.kill(pid, 0) is no probe there (signal 0 is CTRL_C_EVENT)
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)    # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def hub():
    kind = arg("--kind")
    if kind and kind not in KINDS:
        sys.stderr.write("lpws hub: --kind is one of %s\n" % ", ".join(KINDS))
        return 2
    o = arg("--open")
    if o is not None:
        if not os.path.isdir(o):
            sys.stderr.write("lpws hub: no such folder: %s\n" % o)
            return 2
        o = os.path.realpath(o)
    d = _hub_dir()
    os.makedirs(d, exist_ok=True)

    def link(port, tok):
        u = "http://127.0.0.1:%d/pair#token=%s" % (port, tok)
        if o:
            u += "&open=" + quote(o, safe="")
            if kind:
                u += "&kind=%s&go=1" % kind
        return u

    try:
        with open(os.path.join(d, "hub.json")) as f:
            v = json.load(f)
        pid, port = int(v["pid"]), int(v["port"])
    except (OSError, ValueError, KeyError, TypeError):
        pid = port = 0
    if port and _alive(pid):
        import urllib.request
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open("http://127.0.0.1:%d/healthz" % port, timeout=1) as r:
                live = bool(json.load(r).get("hub"))
        except (OSError, ValueError):
            live = False
        if live:
            print(LINE + link(port, pair_create(d, "owner", 120)), flush=True)
            return 0

    holder = {}
    srv = _Srv(("127.0.0.1", int(arg("--port") or 0)), _handler("hub", None, d, lambda: holder["srv"].stop(), hub=True))
    holder["srv"] = srv
    port = srv.server_address[1]
    hj = os.path.join(d, "hub.json")
    with open(hj, "w") as f:
        json.dump({"pid": os.getpid(), "port": port, "version": "fake"}, f)
    with open(os.path.join(d, "url"), "w") as f:
        f.write("http://127.0.0.1:%d/\n" % port)

    def gone():
        for n in ("hub.json", "url"):
            try:
                p = os.path.join(d, n)
                if n != "hub.json" or json.load(open(p)).get("pid") == os.getpid():
                    os.remove(p)
            except (OSError, ValueError):
                pass
    print(LINE + link(port, pair_create(d, "owner", 120)), flush=True)
    _serve_forever(srv, gone)
    return 0


def main():
    sub = sys.argv[1] if len(sys.argv) > 1 else ""
    if sub == "pair":
        print(pair_create(arg("--state"), arg("--label", "owner"), int(arg("--ttl", "300"))))
        return 0
    if sub == "version":
        print("lpws fake-pair")
        return 0
    if sub == "hub" and os.environ.get("LPWS_FAKE_NO_HUB"):
        sub = ""
    if sub not in ("serve", "hub"):
        sys.stderr.write("usage: lpws serve|pair|version ...\n")
        return 2
    if os.environ.get("LPWS_FAKE_EXIT"):
        sys.stderr.write("fake lpws: exiting before ready\n")
        return int(os.environ["LPWS_FAKE_EXIT"])
    if sub == "hub":
        return hub()
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
