"""The local Spaces API and page: what the hub's Spaces tile shows (it proxies this) and what `lpc spaces open` opens.

  lpc spaces serve [--port N] [--token T] [--idle-min M] [--state FILE] [--json]

Listens on 127.0.0.1 only. GET / is the page (no data in it); every /api/ call needs the token in the X-LPC-Token header
(or Authorization: Bearer). No CORS headers are sent, and a custom header can not be sent cross-site without them, so another
web page can neither read nor write notes. The page gets the token from its URL fragment (#token=..., never sent to a server)
or, behind the hub's proxy, the hub adds the header itself.

  GET  /health                                  {"ok": true, "service": "lpc-spaces"}            (no token)
  GET  /api/spaces[?refresh=1]                  lpc spaces ls --json
  GET  /api/space?space=S[&category=C]          lpc spaces open S --json --no-open
  GET  /api/notes?space=S[&category=C&limit=N]  lpc note ls --json
  GET  /api/note?ref=space:note | ?space=S&note=N   lpc note read --json
  GET  /api/search?q=WORDS[&space=S&limit=N]    lpc note search --json
  POST /api/spaces  {"name", "title"?}          lpc spaces new
  POST /api/notes   {"space"?, "title", "body"?, "category"?, "tags"?}
  PUT  /api/note    {"ref" | "space"+"note", "body"? | "append"?, "title"?, "category"?}
  POST /api/comment {"ref" | "space"+"note", "body", "kind"?}
Errors: {"ok": false, "error", "kind"} with 400 usage / 403 refused / 404 not found / 500.
Writes from the page are signed as the person (@handle); send X-LPC-Agent: <name> to sign as an agent.
"""
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

_WRITE_LOCK = threading.Lock()


def _page():
    import pkgutil
    data = pkgutil.get_data("lp.lpc", "spaces_page.html")
    return data or b"<!doctype html><title>Spaces</title>page missing"


def state_path():
    from lp import util
    return util.path("run", "spaces-api.json")


def _limit(q, default):
    """?limit=N as 1..1000 (a 40-digit N made sqlite overflow: a 500)."""
    try:
        n = int(q.get("limit") or default)
    except ValueError:
        raise ValueError("limit: a whole number")
    return max(1, min(n, 1000))


class _Handler(BaseHTTPRequestHandler):
    server_version = "lpc-spaces"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ---------------------------------------------------------------------------------------------- plumbing
    def _send(self, code, obj=None, body=None, ctype="application/json"):
        data = body if body is not None else json.dumps(obj, default=str, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "charset" not in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                                        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'self' http://127.0.0.1:* http://localhost:*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _authed(self):
        from . import localguard
        return localguard.token_ok(localguard.token_from(self.headers), self.server.token)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2 * 1024 * 1024:
            raise ValueError("body too large (2 MB at most)")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        d = json.loads(raw.decode("utf-8"))
        if not isinstance(d, dict):
            raise ValueError("send a JSON object")
        return d

    def _via(self):
        ag = (self.headers.get("X-LPC-Agent") or "").strip()
        return ("agent:" + ag) if ag else "person"

    def _route(self, method):
        from . import localguard     # loopback Host (no DNS rebinding), same or no Origin on writes (lpws policy)
        bad = localguard.check(self, method=method)
        if bad:
            return self._send(bad[0], {"ok": False, "error": bad[1], "kind": "refused"})
        self.server.last = time.time()
        u = urlparse(self.path)
        path = u.path
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        if method in ("GET", "HEAD") and path in ("/", "/index.html"):
            return self._send(200, body=_page(), ctype="text/html; charset=utf-8")
        if path == "/health":
            return self._send(200, {"ok": True, "service": "lpc-spaces", "pid": os.getpid()})
        if not path.startswith("/api/"):
            return self._send(404, {"ok": False, "error": "not found", "kind": "not_found"})
        if not self._authed():
            return self._send(401, {"ok": False, "error": "token needed (X-LPC-Token)", "kind": "auth"})
        from lp.util import LpError
        from . import spaces
        try:
            if method == "GET":
                res = self._get(path, q)
            else:
                body = self._json_body()
                with _WRITE_LOCK:
                    res = self._write(method, path, body)
            if res is None:
                return self._send(404, {"ok": False, "error": "no such endpoint", "kind": "not_found"})
            return self._send(200, res)
        except spaces.NotFound as e:
            return self._send(404, {"ok": False, "error": str(e), "kind": "not_found"})
        except spaces.Refused as e:
            return self._send(403, {"ok": False, "error": str(e), "kind": "refused"})
        except (LpError, ValueError, KeyError) as e:
            refused = str(e).startswith("refused")
            return self._send(403 if refused else 400, {"ok": False, "error": str(e).strip("'\""), "kind": "refused" if refused else "usage"})
        except Exception as e:  # noqa: BLE001 (the page shows the error; the server keeps running)
            return self._send(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "kind": "error"})

    def _get(self, path, q):
        from . import spaces
        lim = _limit(q, 50)
        if path == "/api/spaces":
            return dict(spaces.list_spaces(refresh=q.get("refresh") == "1"), ok=True)
        if path == "/api/space":
            return spaces.open_space(q.get("space"), category=q.get("category"), limit=lim, sync=q.get("sync") != "0")
        if path == "/api/notes":
            return spaces.list_notes(q.get("space"), category=q.get("category"), limit=lim, runs=q.get("runs") == "1",
                                     sync=q.get("sync") == "1")
        if path == "/api/note":
            return spaces.read_note(q.get("ref") or q.get("note") or "", space=q.get("space"), sync=q.get("sync") != "0")
        if path == "/api/search":
            return spaces.search(q.get("q") or "", space=q.get("space"), limit=_limit(q, 20), category=q.get("category"))
        return None

    def _write(self, method, path, b):
        from . import spaces
        via = self._via()
        target = b.get("ref") or b.get("note") or ""
        if method == "POST" and path == "/api/spaces":
            return spaces.new_space(b.get("name") or "", title=b.get("title"))
        if method == "POST" and path == "/api/notes":
            return spaces.new_note(b.get("title") or "", b.get("body") or "", space=b.get("space"), category=b.get("category"),
                                   tags=b.get("tags"), via=via)
        if method in ("PUT", "PATCH") and path == "/api/note":
            return spaces.edit_note(target, space=b.get("space"), body=b.get("body"), append=b.get("append"), title=b.get("title"),
                                    category=b.get("category"), tags=b.get("tags"), via=via)
        if method == "POST" and path == "/api/comment":
            return spaces.add_comment(target, b.get("body") or "", space=b.get("space"), kind=b.get("kind") or "comment", via=via)
        return None

    def do_GET(self):
        self._route("GET")

    def do_HEAD(self):
        self._route("HEAD")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_PATCH(self):
        self._route("PATCH")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind asks socket.getfqdn() for the host name: a reverse DNS lookup that can take many seconds on
        # some Macs (and macOS CI), long past lpc's ready wait. The name is never used here.
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(self, addr, token):
        super().__init__(addr, _Handler)
        self.token = token
        self.last = time.time()


def make_server(host="127.0.0.1", port=0, token=None):
    if host not in ("127.0.0.1", "localhost", "::1") and os.environ.get("LPC_SPACES_ANY_HOST") != "1":
        raise ValueError("the Spaces API listens on this computer only (127.0.0.1)")
    tok = token or os.environ.get("LPC_SPACES_TOKEN") or secrets.token_urlsafe(24)
    return Server((host, port), tok)


def serve(host="127.0.0.1", port=0, token=None, idle_min=0, state=None, as_json=False):
    from lp import util
    srv = make_server(host, port, token)
    url = "http://%s:%d/" % ("127.0.0.1" if host in ("127.0.0.1", "localhost") else host, srv.server_address[1])
    info = {"ok": True, "pid": os.getpid(), "port": srv.server_address[1], "url": url, "token": srv.token}
    if state:
        util.write_private(state, json.dumps(info))
    # the token goes only to whoever started us (a pipe); the hub passes its own with LPC_SPACES_TOKEN / --token
    from . import out                # under `lpc ... --json` stdout is buffered until exit: this line must go out now
    if not (as_json and out.emit_now(info)):
        sys.stdout.write((json.dumps(info) if as_json else "Spaces API on %s (token in X-LPC-Token)" % url) + "\n")
        sys.stdout.flush()
    if idle_min and idle_min > 0:
        def watch():
            while True:
                time.sleep(min(30, idle_min * 60 / 4))
                if time.time() - srv.last > idle_min * 60:
                    srv.shutdown()
                    return
        threading.Thread(target=watch, daemon=True).start()
    if threading.current_thread() is threading.main_thread() and os.name != "nt":
        import signal

        def _term(*_a):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, _term)
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if state:
            try:
                cur = util.load_json(state, {}) or {}
                if cur.get("pid") == os.getpid():
                    os.remove(state)
            except OSError:
                pass
    return 0


# ------------------------------------------------------------------------------------------------ background server for `lpc spaces open`
def _health(port, timeout=0.5):
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/health" % port, timeout=timeout) as r:
            return json.loads(r.read().decode()).get("service") == "lpc-spaces"
    except (OSError, ValueError):
        return False


def running():
    from lp import util
    st = util.load_json(state_path(), {}) or {}
    if st.get("port") and _health(st["port"]):
        return st
    return None


def ensure_background(idle_min=60, wait=20.0):
    """A Spaces server for this LP_HOME, reused when one runs. -> {port, token, url}"""
    st = running()
    if st:
        return st
    sp = state_path()
    try:
        os.remove(sp)
    except OSError:
        pass
    from lp import util
    log = open(util.path("run", "spaces-api.log"), "ab")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200      # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    env = dict(os.environ)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen([sys.executable, "-m", "lp.lpc.cmd_spaces", "serve", "--idle-min", str(idle_min), "--state", sp,
                             "--json"], stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env, close_fds=True, **kw)
    log.close()
    t0 = time.time()
    while time.time() - t0 < wait:
        st = util.load_json(sp, {}) or {}
        if st.get("port") and _health(st["port"], 0.3):
            return st
        if proc.poll() is not None:         # it exited: no use waiting (a slow, busy machine only makes a live one late)
            break
        time.sleep(0.05)
    raise OSError("the Spaces page server did not start (log: %s)" % util.path("run", "spaces-api.log"))


def stop_background():
    st = running()
    if not st:
        return {"ok": True, "stopped": False}
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(st["pid"]), "/F"], capture_output=True)
        else:
            import signal
            os.kill(int(st["pid"]), signal.SIGTERM)
    except OSError:
        pass
    for _ in range(40):
        if not _health(st["port"], 0.2):
            break
        time.sleep(0.05)
    # The server drops its state file (port + page token) as it exits; taskkill /F on Windows gives it no chance, and
    # the token stayed on disk. Once that pid is gone, drop the file when it still names it (never a newer server's).
    from lp import util
    t0 = time.time()
    while util.pid_alive(st["pid"]) and time.time() - t0 < 3.0:
        time.sleep(0.02)
    try:
        cur = util.load_json(state_path(), {}) or {}
        if cur.get("pid") == st["pid"] and not util.pid_alive(st["pid"]):
            os.remove(state_path())
    except OSError:
        pass
    return {"ok": True, "stopped": True, "pid": st["pid"]}


def page_url(space, start=True):
    """The link that opens this space: in the running hub when it says where it is (LPC_HUB_URL), else on the background
    Spaces server (started when needed; start=False: only one already running). The token travels in the fragment only."""
    hub = os.environ.get("LPC_HUB_URL")
    if hub:
        return hub.rstrip("/") + "/#spaces=" + quote(space, safe="/")
    st = ensure_background() if start else running()
    if not st:
        return None
    return "%s#token=%s&space=%s" % (st["url"], quote(st["token"]), quote(space, safe="/"))


def open_browser(url):
    if any((os.environ.get(k) or "").strip().lower() not in ("", "0", "false", "no", "off") for k in ("LPC_NO_BROWSER", "LP_NO_BROWSER")):
        return                  # headless / tests: the link is printed, nothing is opened
    import webbrowser
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass
