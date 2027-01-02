"""A stand-in lpws for `lpc share` in tests (stdlib only): just the calls lp/lpc/share.py makes on the folder's workspace server.

  serve --port N --root DIR --state DIR [--host H] [--local]   GET /healthz; GET /api/pair?token=T (Set-Cookie when T is a
                                                                pairing `pair` wrote); with that cookie: POST /api/share/start
                                                                ({port, host}: this same port), /api/share/url, /api/share/stop,
                                                                POST|GET /__lpm/people/shares (one-time invite links on the url)
  pair --state DIR [--label L] [--ttl S]                        writes a pairing to DIR/share-pairings.json, prints the token
Anything without the owner cookie gets 401. Used by tests/lpc_e2e/test_api_failure_modes.py (the LogicPacks API failure matrix):
the API side is what is under test there, not lpws (the real lpws share port has its own e2e in tests/e2e_lpc_share.py).
"""
import hashlib
import json
import os
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def arg(name, default=None):
    a = sys.argv
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default


def _pairings(state):
    try:
        with open(os.path.join(state, "share-pairings.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


class _Srv(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):            # no reverse DNS lookup (slow on macOS)
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def serve():
    port, state = int(arg("--port")), arg("--state")
    os.makedirs(state, exist_ok=True)
    box = {"cookie": None, "url": None, "invites": []}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send(self, code, obj, headers=None):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def owner(self):
            c = self.headers.get("Cookie") or ""
            return box["cookie"] is not None and ("lpws_owner=" + box["cookie"]) in c

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(n).decode() or "{}") if n else {}
            except ValueError:
                return {}

        def do_GET(self):
            u = urlsplit(self.path)
            if u.path == "/healthz":
                return self.send(200, {"ok": True, "server": "share_lpws"})
            if u.path == "/api/pair":
                tok = (parse_qs(u.query).get("token") or [""])[0]
                h = hashlib.sha256(tok.encode()).hexdigest()
                if not any(p["hash"] == h and p["expires"] > time.time() for p in _pairings(state)):
                    return self.send(403, {"error": "pairing not valid"})
                box["cookie"] = secrets.token_hex(16)
                return self.send(200, {"ok": True}, {"Set-Cookie": "lpws_owner=%s; Path=/; HttpOnly" % box["cookie"]})
            if not self.owner():
                return self.send(401, {"error": "owner sign-in needed"})
            if u.path == "/__lpm/people/shares":
                return self.send(200, {"invites": box["invites"]})
            return self.send(404, {"error": "no such route"})

        def do_POST(self):
            u = urlsplit(self.path)
            b = self.body()
            if not self.owner():
                return self.send(401, {"error": "owner sign-in needed"})
            if u.path == "/api/share/start":
                return self.send(200, {"ok": True, "port": port, "host": "127.0.0.1:%d" % port})
            if u.path == "/api/share/url":
                box["url"] = b.get("url")
                return self.send(200, {"ok": True})
            if u.path == "/api/share/stop":
                box["url"] = None
                return self.send(200, {"ok": True})
            if u.path == "/__lpm/people/shares":
                if not box["url"]:
                    return self.send(409, {"error": "set the share url first"})
                pid = "p_" + secrets.token_hex(4)
                link = "%s/join?i=%s" % (box["url"].rstrip("/"), secrets.token_urlsafe(12))
                box["invites"].append({"id": pid, "name": b.get("guest"), "level": b.get("role"), "state": "invited", "waiting": False})
                return self.send(200, {"invite": {"id": pid, "link": link}})
            return self.send(404, {"error": "no such route"})

    _Srv(("127.0.0.1", port), H).serve_forever()


def pair():
    state = arg("--state")
    os.makedirs(state, exist_ok=True)
    tok = secrets.token_urlsafe(24)
    rows = [p for p in _pairings(state) if p["expires"] > time.time()]
    rows.append({"hash": hashlib.sha256(tok.encode()).hexdigest(), "expires": time.time() + int(arg("--ttl", "60"))})
    with open(os.path.join(state, "share-pairings.json"), "w") as f:
        json.dump(rows, f)
    print(tok)


def main():
    sub = sys.argv[1] if len(sys.argv) > 1 else ""
    if sub == "serve":
        return serve()
    if sub == "pair":
        return pair()
    if sub == "version":
        print("lpws share stand-in")
        return 0
    sys.stderr.write("usage: share_lpws.py serve ... | pair ...\n")
    return 2


if __name__ == "__main__":
    sys.exit(main() or 0)
