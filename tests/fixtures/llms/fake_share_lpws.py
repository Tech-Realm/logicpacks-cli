"""A stand-in for lpws as `lpc share` uses it (tests/test_llms_full.py): `serve --local --port N --host H --root DIR --state DIR`
answers /healthz, the owner pairing (/api/pair?token=T sets a cookie when T came from `pair`), the share port
(/api/share/start|url|stop) and the people store (/__lpm/people/shares: invite, list, approve, remove). `pair --state DIR`
prints a one-time token. Stdlib only; state in DIR/fake-share.json so `pair` and `serve` agree."""
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def arg(name, default=None):
    a = sys.argv
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default


def load(st):
    try:
        with open(os.path.join(st, "fake-share.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"pairs": [], "people": [], "url": None, "shared": False}


def save(st, v):
    with open(os.path.join(st, "fake-share.json"), "w") as f:
        json.dump(v, f)


class _Srv(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):          # no reverse DNS lookup (slow on some Macs)
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def main():
    sub = sys.argv[1] if len(sys.argv) > 1 else ""
    st = arg("--state")
    if sub == "pair":
        os.makedirs(st, exist_ok=True)
        v = load(st)
        tok = secrets.token_urlsafe(18)
        v["pairs"].append(tok)
        save(st, v)
        print(tok)
        return 0
    if sub != "serve":
        sys.stderr.write("usage: lpws serve ... | pair ...\n")
        return 2
    port = int(arg("--port"))
    os.makedirs(st, exist_ok=True)
    cookie = "lpws_owner=" + secrets.token_hex(8)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj, extra=None):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            for k, val in (extra or {}).items():
                self.send_header(k, val)
            self.end_headers()
            self.wfile.write(b)

        def _owner(self):
            return cookie in (self.headers.get("Cookie") or "")

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def do_GET(self):
            if self.path == "/healthz":
                return self._send(200, {"ok": True, "version": "fake-share"})
            if self.path.startswith("/api/pair?token="):
                tok = self.path.split("=", 1)[1]
                v = load(st)
                if tok not in v["pairs"]:
                    return self._send(403, {"error": "bad token"})
                v["pairs"].remove(tok)
                save(st, v)
                return self._send(200, {"ok": True}, {"Set-Cookie": cookie + "; Path=/; HttpOnly"})
            if not self._owner():
                return self._send(401, {"error": "owner only"})
            if self.path == "/__lpm/people/shares":
                return self._send(200, {"invites": load(st)["people"]})
            self._send(404, {"error": "no route"})

        def do_POST(self):
            b = self._body()
            if not self._owner():
                return self._send(401, {"error": "owner only"})
            v = load(st)
            if self.path == "/api/share/start":
                v["shared"] = True
                save(st, v)
                return self._send(200, {"port": port, "host": "share.lpws.local"})
            if self.path == "/api/share/url":
                v["url"] = b.get("url")
                save(st, v)
                return self._send(200, {"ok": True})
            if self.path == "/api/share/stop":
                v["shared"], v["url"] = False, None
                save(st, v)
                return self._send(200, {"ok": True})
            if self.path == "/__lpm/people/shares":
                pid = "p%d" % (len(v["people"]) + 1)
                person = {"id": pid, "name": b.get("guest"), "level": b.get("role"), "state": "invited", "waiting": False}
                v["people"].append(person)
                save(st, v)
                link = "%s/pair#token=%s" % ((v.get("url") or "http://127.0.0.1:%d" % port).rstrip("/"), secrets.token_urlsafe(18))
                return self._send(200, {"invite": dict(person, link=link)})
            if self.path.startswith("/__lpm/people/shares/") and self.path.endswith("/approve"):
                pid = self.path.split("/")[4]
                for p in v["people"]:
                    if p["id"] == pid:
                        p.update(state="active", waiting=False)
                        save(st, v)
                        return self._send(200, {"ok": True})
                return self._send(404, {"error": "no such person"})
            self._send(404, {"error": "no route"})

        def do_DELETE(self):
            if not self._owner():
                return self._send(401, {"error": "owner only"})
            v = load(st)
            pid = self.path.rstrip("/").split("/")[-1]
            v["people"] = [p for p in v["people"] if p["id"] != pid]
            save(st, v)
            self._send(200, {"ok": True})

    _Srv((arg("--host", "127.0.0.1"), port), H).serve_forever()


if __name__ == "__main__":
    sys.exit(main())
