"""A stand-in for `cloudflared tunnel` in the lpc e2e tests (no network, no Cloudflare account).

lpc share starts it exactly like the real one (lp/lpc/share.py start_cloudflared): TUNNEL_URL (the lpws share port) and
TUNNEL_HTTP_HOST_HEADER (the secret Host lpws made) in the environment, TUNNEL_TOKEN for a named tunnel, nothing secret on the
command line. It then does what cloudflared does for a visitor: a listener that forwards every HTTP request to TUNNEL_URL with the
Host header replaced and Cloudflare's own headers added (cf-ray, cf-connecting-ip, cdn-loop, x-forwarded-for), and it prints
the quick-tunnel address and "Registered tunnel connection" on stderr.

The test finds the listener through $HSZ_FAKE_CF_DIR/cf.json: {"port", "url", "argv", "pid", "host_in_argv", "token",
"host"} (the Host secret itself: the test looks for it in every output and the process list). "url" is
https://<name>.trycloudflare.com (it does not resolve; the test maps it to 127.0.0.1:<port>). host_in_argv is true when the Host
secret was put on the command line (it must never be).
"""
import http.client
import http.server
import json
import os
import secrets
import signal
import socketserver
import sys

HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade", "te", "trailer", "host", "content-length"}


def main():
    target = os.environ.get("TUNNEL_URL", "")
    host = os.environ.get("TUNNEL_HTTP_HOST_HEADER", "")
    token = os.environ.get("TUNNEL_TOKEN")
    if "tunnel" not in sys.argv[1:2] or not target.startswith("http://127.0.0.1:") or not host:
        sys.stderr.write("fake cloudflared: not started the way lpc share starts cloudflared: %r\n" % sys.argv[1:])
        return 2
    tport = int(target.rsplit(":", 1)[1].strip("/"))

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _fwd(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            h = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
            h.update({"Host": host, "Cf-Ray": secrets.token_hex(8) + "-LHR", "Cf-Connecting-Ip": "203.0.113.7",
                      "Cdn-Loop": "cloudflare", "X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"})
            c = http.client.HTTPConnection("127.0.0.1", tport, timeout=30)
            try:
                c.request(self.command, self.path, body=body, headers=h)
                r = c.getresponse()
                data = r.read()
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError as e:
                msg = ("origin unreachable: %s" % e).encode()
                self.send_response(502)
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
            finally:
                c.close()

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = _fwd

    class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def server_bind(self):                  # no reverse DNS lookup (HTTPServer.server_bind calls getfqdn)
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    srv = S(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    url = "https://hsz-%s.trycloudflare.com" % secrets.token_hex(5)
    d = os.environ.get("HSZ_FAKE_CF_DIR")
    if d:
        rec = {"port": port, "url": None if token else url, "argv": sys.argv[1:], "pid": os.getpid(),
               "host_in_argv": any(host in a for a in sys.argv), "token": bool(token), "target": target,
               "host": host}
        tmp = os.path.join(d, "cf.json.tmp")
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, os.path.join(d, "cf.json"))
    signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
    if not token:
        sys.stderr.write("INF |  Your quick Tunnel has been created! Visit it at:\nINF |  %s\n" % url)
    sys.stderr.write("INF Registered tunnel connection connIndex=0 location=test protocol=http\n")
    sys.stderr.flush()
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
