"""A stand-in for lpws's owner stop, for registry.clean_stop's tests: POST /api/pair {"token": T} sets a cookie when T is
argv[2]; POST /api/stop with that cookie answers 200, writes argv[3] ("stopped cleanly") and exits. argv[4] == "refuse":
/api/stop answers 403 (an old lpws without the route). Prints its port on stdout. Stdlib only."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Srv(ThreadingHTTPServer):
    """ThreadingHTTPServer without the socket.getfqdn() reverse lookup in server_bind (slow on macOS CI)."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

TOKEN, MARK = sys.argv[2], sys.argv[3]
REFUSE = len(sys.argv) > 4 and sys.argv[4] == "refuse"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, extra=None):
        self.send_response(code)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n) if n else b""
        if self.path == "/api/pair":
            ok = json.loads(body or b"{}").get("token") == TOKEN
            return self._send(200 if ok else 401, {"Set-Cookie": "lpws1=owner-secret; Path=/; HttpOnly"} if ok else None)
        if self.path == "/api/stop":
            if REFUSE or self.headers.get("cookie") != "lpws1=owner-secret":
                return self._send(403)
            self._send(200)
            with open(MARK, "w") as f:
                f.write("stopped cleanly")
            threading.Timer(0.1, lambda: os._exit(0)).start()
            return
        self._send(404)


srv = _Srv(("127.0.0.1", 0), H)
print(srv.server_address[1], flush=True)
srv.serve_forever()
