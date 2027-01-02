"""A stand-in for the lpws binary with the calls `lpc share` makes (lp/lpc/share.py), for tests/lpc_e2e/test_e2e_share_named.py.
The real lpws (Rust) needs a cargo build; this keeps the e2e on the Python side while lpc share, lpd, mtunnel and the Cloudflare
API shapes are real. Pure stdlib, works on Windows (no signals, no fork).

  fake_lpws.py serve --local --port P --host 127.0.0.1 --root DIR --state DIR
  fake_lpws.py pair --state DIR --label L --ttl N         prints a one-time pairing token

serve: GET /healthz; GET /api/pair?token= (sets the owner cookie); with that cookie: POST /api/share/start|url|stop and
/__lpm/people/shares (invite, list, approve, kick). /api/share/start opens a second listener (the share port) that answers
only when the Host header is the secret it handed out, like share.rs. Every owner call is appended to <state>/calls.jsonl.
"""
import http.server
import json
import os
import secrets
import sys
import threading
import time


def _pairs(state):
    return os.path.join(state, "fake-pairs.json")


def _load(p, d):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def _save(p, v):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(v, f)
    os.replace(tmp, p)


def pair(state, label):
    tok = secrets.token_urlsafe(18)
    d = _load(_pairs(state), {})
    d[tok] = {"label": label, "t": time.time()}
    _save(_pairs(state), d)
    print(tok, flush=True)
    return 0


class World:
    def __init__(self, state):
        self.state, self.sessions, self.people, self.url = state, set(), [], None
        self.share_srv, self.host = None, None
        self.lock = threading.Lock()

    def log(self, what, body=None):
        with self.lock, open(os.path.join(self.state, "calls.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"call": what, "body": body}) + "\n")


def share_handler(world):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            ok = self.headers.get("Host") == world.host
            b = json.dumps({"visitor": True} if ok else {"error": "not a share host"}).encode()
            self.send_response(200 if ok else 421)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
    return H


def owner_handler(world):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send(self, code, obj, cookie=None):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(b)

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(n) or b"{}") if n else {}
            except ValueError:
                return {}

        def owner(self):
            c = self.headers.get("Cookie") or ""
            return any(part.strip() == "lpws=" + s for s in world.sessions for part in c.split(";"))

        def route(self):
            path, _, q = self.path.partition("?")
            m = self.command
            if path == "/healthz":
                return self.send(200, {"ok": True})
            if path == "/api/pair" and m == "GET":
                tok = dict(x.split("=", 1) for x in q.split("&") if "=" in x).get("token", "")
                d = _load(_pairs(world.state), {})
                if tok not in d:
                    return self.send(403, {"error": "pairing refused"})
                d.pop(tok)
                _save(_pairs(world.state), d)
                sid = secrets.token_hex(16)
                world.sessions.add(sid)
                return self.send(200, {"ok": True}, cookie="lpws=%s; Path=/; HttpOnly; SameSite=Strict" % sid)
            b = self.body() if m in ("POST", "DELETE") else None
            if not self.owner():
                return self.send(401, {"error": "sign in first"})
            world.log("%s %s" % (m, path), b)
            if path == "/api/share/start" and m == "POST":
                if world.share_srv is None:
                    world.host = "lpws-share-" + secrets.token_hex(8)
                    world.share_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), share_handler(world))
                    world.share_srv.daemon_threads = True
                    threading.Thread(target=world.share_srv.serve_forever, daemon=True).start()
                return self.send(200, {"port": world.share_srv.server_address[1], "host": world.host})
            if path == "/api/share/url" and m == "POST":
                world.url = b.get("url")
                return self.send(200, {"ok": True, "url": world.url})
            if path == "/api/share/stop" and m == "POST":
                if world.share_srv is not None:
                    world.share_srv.shutdown()
                    world.share_srv.server_close()
                    world.share_srv, world.url = None, None
                return self.send(200, {"ok": True})
            if path == "/__lpm/people/shares" and m == "POST":
                if not world.url:
                    return self.send(409, {"error": "no share address yet"})
                pid = "p" + secrets.token_hex(4)
                world.people.append({"id": pid, "name": b.get("guest"), "level": b.get("role"), "state": "invited", "waiting": False})
                return self.send(200, {"invite": {"id": pid, "link": "%s/#t=%s" % (world.url, secrets.token_urlsafe(16))}})
            if path == "/__lpm/people/shares" and m == "GET":
                return self.send(200, {"invites": world.people})
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[4] == "approve" and m == "POST":
                return self.send(200, {"ok": True})
            if len(parts) == 4 and m == "DELETE":
                world.people = [p for p in world.people if p["id"] != parts[3]]
                return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})

        do_GET = do_POST = do_DELETE = route
    return H


def serve(a):
    state, port = a["--state"], int(a["--port"])
    os.makedirs(state, exist_ok=True)
    with open(os.path.join(state, "fake-lpws.pid"), "w") as f:
        f.write(str(os.getpid()))
    world = World(state)
    srv = http.server.ThreadingHTTPServer((a.get("--host") or "127.0.0.1", port), owner_handler(world))
    srv.daemon_threads = True
    srv.serve_forever()


def _opts(argv):
    a, i = {}, 0
    while i < len(argv):
        if argv[i].startswith("--"):
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                a[argv[i]] = argv[i + 1]
                i += 2
                continue
            a[argv[i]] = True
        i += 1
    return a


if __name__ == "__main__":
    cmd, rest = (sys.argv[1] if len(sys.argv) > 1 else ""), _opts(sys.argv[2:])
    if cmd == "serve":
        serve(rest)
    elif cmd == "pair":
        sys.exit(pair(rest["--state"], rest.get("--label", "")))
    else:
        sys.stderr.write("fake lpws: serve | pair\n")
        sys.exit(2)
