"""A stand-in for the m70 binary (Creative Studio) in the lpc e2e tests, speaking what lp/lpc/cmd_creative.py uses of
`m70 serve --local` (deployd/m-init/m70/src/main.rs serve_local):

  serve --local --root DIR --run RUN [--port N] [--assets A]
        writes RUN/token (0600, kept across starts) and RUN/server.json {pid, port, url, root, version, started},
        prints one JSON line {m70, url, pair, pid, root, dir, run} and serves 127.0.0.1:N:
        GET  /api/health           {"ok": true, "version": "fake", "pid": <pid>}
        POST /api/pair             Authorization: Bearer <RUN/token> -> {"url": "<url>pair?c=<one-time code>"}
        GET  /pair?c=CODE          200 html the first time, 403 "used already" after
  version

Like the real m70 it has no SIGTERM handler (the default action ends it) and leaves server.json behind on a kill.
FAKE_M70_CHILD=1: it also starts one helper child (what m70's ffmpeg trim is) in m70's process group and writes its pid
to RUN/child.pid; that child is not ended when m70 is. Stdlib only.
"""
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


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


def token(run):
    p = os.path.join(run, "token")
    try:
        with open(p) as f:
            t = f.read().strip()
        if len(t) >= 32 and t.isalnum():
            return t
    except OSError:
        pass
    t = secrets.token_hex(24)
    fd = os.open(p, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(t)
    return t


def serve():
    root = os.path.realpath(arg("--root", "."))
    if not os.path.isdir(root):
        sys.stderr.write("m70: no such folder: %s\n" % root)
        sys.exit(2)
    run = arg("--run")
    os.makedirs(run, exist_ok=True)
    tok = token(run)
    codes, lock = {}, threading.Lock()

    def new_code():
        c = secrets.token_hex(8)
        with lock:
            codes[c] = time.time() + 120
        return c

    srv = _Srv(("127.0.0.1", int(arg("--port", "0") or 0)), None)
    port = srv.server_address[1]
    url = "http://127.0.0.1:%d/" % port

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            b = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urlsplit(self.path)
            if u.path == "/api/health":
                return self._send(200, {"ok": True, "version": "fake", "pid": os.getpid()})
            if u.path == "/pair":
                c = (parse_qs(u.query).get("c") or [""])[0]
                with lock:
                    ok = codes.pop(c, 0) > time.time()
                if ok:
                    return self._send(200, b"<html>paired</html>", "text/html")
                return self._send(403, b"used already", "text/plain")
            return self._send(401, {"error": "pair first"})

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            if n:
                self.rfile.read(n)
            if urlsplit(self.path).path == "/api/pair" and self.headers.get("authorization") == "Bearer " + tok:
                return self._send(200, {"url": "%spair?c=%s" % (url, new_code())})
            return self._send(401, {"error": "no"})

    srv.RequestHandlerClass = H
    if os.environ.get("FAKE_M70_CHILD") == "1":
        c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        with open(os.path.join(run, "child.pid"), "w") as f:
            f.write(str(c.pid))
    with open(os.path.join(run, "server.json"), "w") as f:
        json.dump({"pid": os.getpid(), "port": port, "url": url, "root": root, "version": "fake", "started": int(time.time())}, f)
    print(json.dumps({"m70": "fake", "url": url, "pair": "%spair?c=%s" % (url, new_code()), "pid": os.getpid(), "root": root,
                      "dir": os.path.join(root, "creative"), "run": run}), flush=True)
    sys.stderr.write("m70 fake on 127.0.0.1:%d\n" % port)
    srv.serve_forever()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "serve":
        serve()
    elif cmd == "version":
        print("m70 fake")
    else:
        sys.stderr.write("usage: m70 serve --local --root DIR --run RUN [--port N]\n")
        sys.exit(2)
