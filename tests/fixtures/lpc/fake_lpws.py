"""A stand-in for the lpws binary in lpc's tests: `serve --port N --root DIR --state DIR [--host H]` answers /healthz (with its
argv and whether LPC_TOOL_CMD was set) and /pair on 127.0.0.1; /pair?check=TOKEN is 200 only when sha256(TOKEN) is an
unexpired pairing in DIR/auth.json (the file lpws reads; lpc writes it). `pair --state DIR` adds one there like lpws and
prints the token. Stdlib only."""
import hashlib
import json
import os
import secrets
import sys
import time
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Srv(ThreadingHTTPServer):
    """ThreadingHTTPServer without the socket.getfqdn() reverse lookup in server_bind (slow on macOS CI)."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def arg(name, default=None):
    a = sys.argv
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default


def main():
    sub = sys.argv[1] if len(sys.argv) > 1 else ""
    if sub == "pair":
        st = arg("--state")
        os.makedirs(st, exist_ok=True)
        tok = secrets.token_urlsafe(24)
        f = os.path.join(st, "auth.json")
        v = json.load(open(f)) if os.path.exists(f) else {"pairings": [], "clients": []}
        t = int(time.time())
        v["pairings"].append({"hash": hashlib.sha256(tok.encode()).hexdigest(), "label": "owner", "created": t, "expires": t + 120})
        with open(f, "w") as out:
            json.dump(v, out)
        print(tok)
        return 0
    if sub == "hub" and not os.environ.get("FAKE_LPWS_NO_HUB"):
        return hub()
    if sub == "version":
        print("lpws fake")
        return 0
    if sub != "serve":
        sys.stderr.write("usage: lpws serve ... | pair ... | version\n")
        return 2
    port, root, state = int(arg("--port")), arg("--root"), arg("--state")
    os.makedirs(state, exist_ok=True)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/healthz":
                body = json.dumps({"ok": True, "version": "fake", "root": root, "pid": os.getpid(), "args": sys.argv[1:],
                                   "tool_cmd": os.environ.get("LPC_TOOL_CMD")}).encode()
                ctype = "application/json"
            elif self.path.startswith("/pair?check="):
                tok = parse_qs(urlsplit(self.path).query).get("check", [""])[0]
                try:
                    with open(os.path.join(state, "auth.json")) as f:
                        v = json.load(f)
                except (OSError, ValueError):
                    v = {}
                h = hashlib.sha256(tok.encode()).hexdigest()
                ok = any(p.get("hash") == h and p.get("expires", 0) > time.time() and p.get("label") == "owner"
                         for p in v.get("pairings", []))
                self.send_response(200 if ok else 403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif self.path.startswith("/pair"):
                body, ctype = b"<!doctype html><title>pair</title>", "text/html"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    _Srv((arg("--host", "127.0.0.1"), port), H).serve_forever()


def _alive(pid):
    """os.kill(pid, 0) is a probe on POSIX only: on Windows signal 0 is CTRL_C_EVENT (or a SystemError)."""
    if sys.platform.startswith("win"):
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def hub():
    """Like M3's `lpws hub --open DIR [--kind K] [--no-browser]`: one per user in $LP_HOME/hub (else $HOME/.logicpacks/hub,
    as hub.rs hub_dir); a live one only prints a new link; else this process is the hub. Every call's argv goes to opens.log.
    FAKE_LPWS_HUB_FAIL=1: exit 1 with an error before listening (a hub that cannot start)."""
    import signal
    import urllib.request
    d = os.path.join(os.environ["LP_HOME"], "hub") if os.environ.get("LP_HOME") else os.path.join(os.environ["HOME"], ".logicpacks", "hub")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "opens.log"), "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    o = arg("--open")

    def link(port):
        return "http://127.0.0.1:%d/pair#token=%s%s" % (port, secrets.token_urlsafe(24), "&open=" + o if o else "")
    try:
        v = json.load(open(os.path.join(d, "hub.json")))
        if not _alive(v["pid"]):
            raise OSError("hub gone")
        with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % v["port"], timeout=1) as r:
            if json.load(r).get("hub"):
                print("LogicPacks is open: " + link(v["port"]), flush=True)
                return 0
    except (OSError, ValueError, KeyError):
        pass
    if os.environ.get("FAKE_LPWS_HUB_FAIL"):
        sys.stderr.write("lpws hub: cannot listen on 127.0.0.1:7777: fake failure\n")
        return 1

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"ok": True, "hub": True, "args": sys.argv[1:], "tool_cmd": os.environ.get("LPC_TOOL_CMD")}).encode()
            self.send_response(200 if self.path == "/healthz" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    srv = _Srv(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    with open(os.path.join(d, "hub.json"), "w") as f:
        json.dump({"pid": os.getpid(), "port": port}, f)

    def bye(*a):
        try:
            os.remove(os.path.join(d, "hub.json"))
        finally:
            os._exit(0)
    signal.signal(signal.SIGTERM, bye)
    print("LogicPacks is open: " + link(port), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
