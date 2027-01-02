"""A stand-in for any local server lpc stops (lpws, m70, lpmail, the Spaces page, the hub, jupyter): 127.0.0.1 on a free
port, prints the port on its first stdout line, answers every GET with 200 and {"ok": true, "pid": <pid>, "hub": <bool>}.

    python fake_server.py [--hub] [--child PIDFILE]
    python fake_server.py --detach [--hub] [--child PIDFILE]

--detach   start the server as its own session and exit, printing "<pid> <port>": the server is then nobody's child
           (like one lpc started and left), so whoever stops it sees it gone at once (no zombie to reap)

--hub      /healthz says "hub": true (what cmd_hub.live_hub checks)
--child F  start a child process first (like m70's ffmpeg or uv's jupyter) and write its pid to F: a tree stop must end it
"""
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer


def main():
    args = sys.argv[1:]
    if args[:1] == ["sleep"]:
        time.sleep(600)
        return 0
    if args[:1] == ["--detach"]:
        kw = {"creationflags": 0x00000008 | 0x00000200} if sys.platform.startswith("win") else {"start_new_session": True}
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__)] + args[1:], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kw)
        port = p.stdout.readline().strip().decode()
        sys.stdout.write("%d %s\n" % (p.pid, port))
        sys.stdout.flush()
        os._exit(0)
    hub = "--hub" in args
    if "--child" in args:
        f = args[args.index("--child") + 1]
        c = subprocess.Popen([sys.executable, os.path.abspath(__file__), "sleep"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(f + ".tmp", "w") as fh:
            fh.write(str(c.pid))
        os.replace(f + ".tmp", f)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"ok": True, "pid": os.getpid(), "hub": hub}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Srv(HTTPServer):
        def server_bind(self):   # no socket.getfqdn(): a reverse lookup that stalls for many seconds on macOS CI
            import socketserver
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

    srv = Srv(("127.0.0.1", 0), H)
    sys.stdout.write("%d\n" % srv.server_address[1])
    sys.stdout.flush()
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)                      # nobody reads on: do not hold the launcher's pipe open
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
