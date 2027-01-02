"""A stand-in `lpc` for tests/test_perf_lpc_tools.py: --version, --help, `code DIR --json --no-open` (starts or reuses a
local HTTP server for DIR, prints {"ok", "url", "port", "pid", "reused", "ms"}), `stop DIR --json`, `DIR --json --no-open`
(the hub: one server per user, whatever the folder) and `stop --all` (every server, the hub too). State: $LP_HOME/fake/.
The server answers /pair (200), "/" (a page that names /a.js) and /a.js, gzipped only when the client asks for it.
`_serve PORT` is the server itself. FAKE_LPC_FAIL=code|stop makes `code` / `stop DIR` exit 1 (error-path tests);
FAKE_LPC_FAIL=ready starts the server but prints a URL that answers 404; FAKE_LPC_FAIL=code_after starts the server,
prints its URL and then exits 1 (both: a server is left for the caller to stop). Stdlib only."""
import gzip
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def state(folder):
    d = os.path.join(os.environ["LP_HOME"], "fake")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, hashlib.sha256(os.path.realpath(folder).encode()).hexdigest()[:16] + ".json")


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def up(port):
    s = socket.socket()
    s.settimeout(0.2)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def code(folder, key=None):
    t0 = time.perf_counter()
    if os.environ.get("FAKE_LPC_FAIL") == "code":
        sys.stderr.write("fake failure\n")
        return 1
    p = state(key or folder)
    reused = False
    e = json.load(open(p)) if os.path.exists(p) else None
    if e and alive(e["pid"]) and up(e["port"]):
        reused = True
    else:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "_serve", str(port)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        while not up(port):
            time.sleep(0.005)
        e = {"pid": proc.pid, "port": port}
        json.dump(e, open(p, "w"))
    path = "/nope" if os.environ.get("FAKE_LPC_FAIL") == "ready" else "/pair"
    url = "http://127.0.0.1:%d%s#token=secret%d" % (e["port"], path, int(time.time() * 1000))
    print(json.dumps({"ok": True, "url": url, "port": e["port"], "pid": e["pid"], "reused": reused,
                      "ms": int((time.perf_counter() - t0) * 1000)}), flush=True)
    return 1 if os.environ.get("FAKE_LPC_FAIL") == "code_after" else 0


def stop(folder):
    if os.environ.get("FAKE_LPC_FAIL") == "stop" and folder != "--all":
        sys.stderr.write("fake stop failure\n")
        return 1
    done = []
    if os.environ.get("FAKE_LPC_FAIL") == "stop":      # --all: says ok, stops nothing (the caller must end the pid)
        pass
    elif folder == "--all":
        d = os.path.dirname(state(HUB))
        for f in sorted(os.listdir(d)):
            done += stop_file(os.path.join(d, f))
    else:
        done += stop_file(state(folder))
    print(json.dumps({"ok": True, "stopped": done}))
    return 0


HUB = "<hub>"


def stop_file(p):
    done = []
    if os.path.exists(p):
        e = json.load(open(p))
        if alive(e["pid"]):
            os.kill(e["pid"], signal.SIGTERM)
            for _ in range(200):
                if not up(e["port"]):
                    break
                time.sleep(0.01)
        os.remove(p)
        done.append(e)
    return done


class _Srv(ThreadingHTTPServer):
    """ThreadingHTTPServer without the socket.getfqdn() reverse lookup in server_bind: on macOS CI runners that lookup
    takes ~30 s, and `code` waits for the port to listen, so every cold start cost half a minute."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def serve(port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            pages = {"/": (b'<!doctype html><title>fake</title><script src="/a.js"></script>' + b" " * 400, "text/html"),
                     "/a.js": (b"console.log('fake');" * 50, "text/javascript")}
            body, ctype = pages.get(self.path, (b"ok", "text/plain"))
            ok = self.path.startswith("/pair") or self.path in pages
            gz = self.path in pages and "gzip" in (self.headers.get("Accept-Encoding") or "")
            if gz:
                body = gzip.compress(body)
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", ctype)
            if self.path in pages:
                self.send_header("Vary", "Accept-Encoding")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    _Srv(("127.0.0.1", port), H).serve_forever()


def main(a):
    if a[:1] == ["--version"]:
        print("lpc fake 0.0.0")
        return 0
    if a[:1] == ["--help"]:
        print(__doc__)
        return 0
    if a[:1] == ["_serve"]:
        return serve(int(a[1]))
    if a[:1] == ["code"] and len(a) > 1:
        return code(a[1])
    if a[:1] == ["stop"] and len(a) > 1:
        return stop(a[1])
    if a and os.path.isdir(a[0]):
        return code(a[0], key=HUB)
    sys.stderr.write("fake lpc: unknown %r\n" % a)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
