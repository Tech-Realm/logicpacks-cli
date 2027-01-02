"""lp/lpc/localguard.py: the shared Host/Origin guard of lpc's Python servers on 127.0.0.1 (the lpws policy).

Unit: check() on fake handlers, token_ok, loopback_url, jupyter_args.
Fixture: a tiny ThreadingHTTPServer wired like a launcher (the Jupyter launcher of lpc/wf-uv-jupyter-bundle is not on
release/lpc-1.1.0: this stands in for its wiring) answers real HTTP, so the guard is checked over a socket too.
E2E: the real `lpc spaces serve --json --port 0` (python -m lp.lpc.main): rebinding Hosts and foreign Origins are refused,
the hub's real proxy requests (hub.rs spaces_proxy: Host 127.0.0.1:<port>, X-LPC-Token, no Origin) and the page's own
same-origin requests pass; hubmail hands the hub only loopback links.
Every test runs in its own throwaway LP_HOME; nothing touches a real notes folder or the network."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from lp.lpc import localguard  # noqa: E402

DEAD = "http://127.0.0.1:9"


class _Headers(dict):
    """Case-insensitive get(), like http.client.HTTPMessage."""

    def get(self, k, d=None):
        for kk, v in self.items():
            if kk.lower() == k.lower():
                return v
        return d


class _Srv:
    def __init__(self, addr):
        self.server_address = addr


class _H:
    def __init__(self, method, headers, port=5123, bound="127.0.0.1"):
        self.command = method
        self.headers = _Headers(headers)
        self.server = _Srv((bound, port))


def chk(method, headers, **kw):
    return localguard.check(_H(method, headers, **kw))


# ------------------------------------------------------------------------------------------------ unit
class HostUnit(unittest.TestCase):
    def test_loopback_hosts_with_own_port_pass(self):
        for h in ("127.0.0.1:5123", "localhost:5123", "[::1]:5123", "LOCALHOST:5123", " 127.0.0.1:5123 "):
            self.assertIsNone(chk("GET", {"Host": h}), h)

    def test_rebinding_and_wrong_port_hosts_refused(self):
        for h in ("evil.example:5123", "evil.example", "127.0.0.1", "127.0.0.1:5124", "localhost", "localhost.evil.com:5123",
                  "127.0.0.1.nip.io:5123", "0.0.0.0:5123", "127.0.0.2:5123", "", "127.0.0.1:5123@evil"):
            r = chk("GET", {"Host": h})
            self.assertEqual(r, (403, localguard.BAD_HOST), repr(h))
        self.assertEqual(chk("GET", {}), (403, localguard.BAD_HOST))              # no Host at all (HTTP/1.0 style)

    def test_host_checked_on_every_method(self):
        for m in ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(chk(m, {"Host": "evil.example:5123"})[0], 403, m)

    def test_explicit_bound_host_allowed_but_wildcard_is_not_a_name(self):
        self.assertIsNone(chk("GET", {"Host": "10.0.0.5:5123"}, bound="10.0.0.5"))
        self.assertIsNotNone(chk("GET", {"Host": "10.0.0.6:5123"}, bound="10.0.0.5"))
        self.assertIsNotNone(chk("GET", {"Host": "0.0.0.0:5123"}, bound="0.0.0.0"))
        self.assertIsNotNone(chk("GET", {"Host": "evil.example:5123"}, bound="0.0.0.0"))

    def test_port_override(self):
        self.assertIsNone(localguard.check(_H("GET", {"Host": "127.0.0.1:7470"}), port=7470))
        self.assertIsNotNone(localguard.check(_H("GET", {"Host": "127.0.0.1:5123"}), port=7470))

    def test_never_raises(self):
        class Broken:
            command = "GET"

            @property
            def headers(self):
                raise RuntimeError("boom")
        self.assertEqual(localguard.check(Broken()), (400, "bad request"))
        h = _H("GET", {"Host": "127.0.0.1:5123"})
        h.server = object()                                                          # no server_address: port unknown
        self.assertEqual(localguard.check(h)[0], 403)


class OriginUnit(unittest.TestCase):
    H = {"Host": "127.0.0.1:5123"}

    def test_writes_without_origin_pass(self):                                       # curl, agents, the hub's proxy
        for m in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertIsNone(chk(m, self.H), m)

    def test_writes_same_origin_pass(self):
        self.assertIsNone(chk("POST", dict(self.H, Origin="http://127.0.0.1:5123")))
        self.assertIsNone(chk("PUT", {"Host": "localhost:5123", "Origin": "http://localhost:5123"}))

    def test_writes_foreign_origin_refused(self):
        for o in ("https://evil.example", "http://evil.example:5123", "null", "http://localhost:5123", "https://127.0.0.1:5123",
                  "http://127.0.0.1:5124", "http://127.0.0.1", "file://"):
            self.assertEqual(chk("POST", dict(self.H, Origin=o)), (403, localguard.BAD_ORIGIN), o)

    def test_reads_ignore_origin(self):                                              # no CORS headers: a foreign page can't read
        self.assertIsNone(chk("GET", dict(self.H, Origin="https://evil.example")))
        self.assertIsNone(chk("HEAD", dict(self.H, Origin="https://evil.example")))

    def test_websocket_upgrade_needs_same_or_no_origin(self):
        ws = dict(self.H, Upgrade="websocket", Connection="Upgrade")
        self.assertIsNone(chk("GET", ws))
        self.assertIsNone(chk("GET", dict(ws, Origin="http://127.0.0.1:5123")))
        self.assertEqual(chk("GET", dict(ws, Origin="https://evil.example")), (403, localguard.BAD_ORIGIN))
        self.assertEqual(chk("GET", dict(ws, Upgrade="WebSocket", Connection="keep-alive, Upgrade", Origin="null"))[0], 403)
        self.assertTrue(localguard.is_upgrade(_Headers({"Upgrade": "websocket"})))
        self.assertFalse(localguard.is_upgrade(_Headers({"Connection": "keep-alive"})))


class TokenUnit(unittest.TestCase):
    def test_token_ok(self):
        self.assertTrue(localguard.token_ok("abc", "abc"))
        self.assertFalse(localguard.token_ok("abd", "abc"))
        self.assertFalse(localguard.token_ok("", "abc"))
        self.assertFalse(localguard.token_ok("abc", ""))
        self.assertFalse(localguard.token_ok("", ""))
        self.assertFalse(localguard.token_ok(None, "abc"))
        self.assertTrue(localguard.token_ok("ümlaut", "ümlaut"))
        self.assertFalse(localguard.token_ok("abc", "abcd"))

    def test_token_ok_is_constant_time(self):
        with mock.patch.object(localguard.hmac, "compare_digest", return_value=True) as cd:
            self.assertTrue(localguard.token_ok("x", "y"))
        cd.assert_called_once_with(b"x", b"y")

    def test_token_from(self):
        self.assertEqual(localguard.token_from(_Headers({"X-LPC-Token": "t1"})), "t1")
        self.assertEqual(localguard.token_from(_Headers({"Authorization": "Bearer t2"})), "t2")
        self.assertEqual(localguard.token_from(_Headers({"authorization": "bearer  t3 "})), "t3")
        self.assertEqual(localguard.token_from(_Headers({"Authorization": "Basic xx"})), "")
        self.assertEqual(localguard.token_from(_Headers({"X-Other": "t"}), header="X-Other"), "t")


class LinkUnit(unittest.TestCase):
    def test_loopback_url(self):
        ok = ("http://127.0.0.1:4100/pair#token=x", "http://localhost:4100/", "http://[::1]:4100/x")
        for u in ok:
            self.assertTrue(localguard.loopback_url(u), u)
            self.assertTrue(localguard.loopback_url(u, 4100), u)
        bad = ("https://127.0.0.1:4100/", "http://evil.example:4100/", "http://127.0.0.1/", "http://u:p@127.0.0.1:4100/",
               "http://127.0.0.1.evil.com:4100/", "javascript:alert(1)", "", None, "http://127.0.0.1:99999/", "//127.0.0.1:4100/")
        for u in bad:
            self.assertFalse(localguard.loopback_url(u), u)
        self.assertFalse(localguard.loopback_url("http://127.0.0.1:4100/", 4101))

    def test_jupyter_args(self):
        a = localguard.jupyter_args()
        self.assertIn("--ServerApp.allow_remote_access=False", a)
        self.assertTrue(any(x.startswith("--ServerApp.local_hostnames=") for x in a))
        self.assertFalse(any("allow_origin" in x or "disable_check_xsrf" in x for x in a))


# ------------------------------------------------------------------------------------------------ fixture: a launcher-style server
class _LauncherHandler(BaseHTTPRequestHandler):
    """What a Python launcher (the Jupyter tile's) wires: guard first, then the token, then the work."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _go(self):
        bad = localguard.check(self)
        if bad:
            return self._reply(bad[0], {"ok": False, "error": bad[1], "kind": "refused"})
        if not localguard.token_ok(localguard.token_from(self.headers), self.server.token):
            return self._reply(401, {"ok": False, "kind": "auth"})
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        return self._reply(200, {"ok": True, "method": self.command})

    do_GET = do_POST = do_PUT = _go


def raw(port, method, path, headers, body=b""):
    """One HTTP request with exactly these headers (urllib would fix up Host): -> (status, json). Reads one response by its
    Content-Length, so a server that keeps the connection open (Connection: Upgrade) does not hang the test."""
    lines = ["%s %s HTTP/1.1" % (method, path)] + ["%s: %s" % kv for kv in headers.items()]
    lines.append("Content-Length: %d" % len(body))
    if not any(k.lower() == "connection" for k in headers):
        lines.append("Connection: close")
    lines += ["", ""]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall("\r\n".join(lines).encode() + body)
        out = b""
        need = None
        while need is None or len(out) < need:
            c = s.recv(65536)
            if not c:
                break
            out += c
            if need is None and b"\r\n\r\n" in out:
                head = out.split(b"\r\n\r\n", 1)[0]
                for ln in head.split(b"\r\n")[1:]:
                    k, _, v = ln.partition(b":")
                    if k.strip().lower() == b"content-length":
                        need = len(head) + 4 + int(v.strip())
    head, _, data = out.partition(b"\r\n\r\n")
    status = int(head.split(b" ")[1])
    try:
        return status, json.loads(data.decode() or "null")
    except ValueError:
        return status, data


class LauncherFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _LauncherHandler)
        cls.srv.token = "fx-" + os.urandom(6).hex()
        cls.port = cls.srv.server_address[1]
        cls.t = threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_fixture_over_http(self):
        p, tok = self.port, self.srv.token
        own = {"Host": "127.0.0.1:%d" % p, "X-LPC-Token": tok}
        self.assertEqual(raw(p, "GET", "/", own)[0], 200)
        self.assertEqual(raw(p, "POST", "/", own, b"{}")[0], 200)
        self.assertEqual(raw(p, "POST", "/", dict(own, Origin="http://127.0.0.1:%d" % p), b"{}")[0], 200)
        self.assertEqual(raw(p, "GET", "/", dict(own, Host="evil.example:%d" % p))[0], 403)
        self.assertEqual(raw(p, "POST", "/", dict(own, Origin="https://evil.example"), b"{}")[0], 403)
        self.assertEqual(raw(p, "GET", "/", dict(own, Upgrade="websocket", Connection="Upgrade", Origin="https://evil.example"))[0], 403)
        self.assertEqual(raw(p, "GET", "/", {"Host": "127.0.0.1:%d" % p, "X-LPC-Token": "wrong"})[0], 401)


# ------------------------------------------------------------------------------------------------ e2e: the real `lpc spaces serve`
def _env(home, **kw):
    e = dict(os.environ, LP_HOME=home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1", PYTHONPATH=ROOT, LPC_API_TIMEOUT="2")
    for k in ("LPC_OFFLINE", "LP_AGENT", "LPC_HUB_URL", "LPC_SPACES_TOKEN", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
              "ALL_PROXY", "all_proxy"):
        e.pop(k, None)
    e.update(kw)
    return e


class SpacesServeE2E(unittest.TestCase):
    """`lpc spaces serve --json --port 0`, started the way lpws hub starts it (hub.rs spaces_port)."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lpc-guard-")
        cls.token = "guard-" + os.urandom(8).hex()
        cls.env = _env(os.path.join(cls.base, "home"), LPC_SPACES_TOKEN=cls.token, LPC_HUB_URL="http://127.0.0.1:7470/")
        cls.cwd = os.path.join(cls.base, "folder")           # never the repo: a first run in a folder may pack-init it
        os.makedirs(cls.cwd)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "spaces", "new", "team", "--json"], env=cls.env, cwd=cls.cwd,
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        cls.p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "spaces", "serve", "--json", "--port", "0"], env=cls.env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cls.cwd)
        line = cls.p.stdout.readline()
        assert line.strip(), cls.p.stderr.read()
        cls.info = json.loads(line)
        cls.port = cls.info["port"]

    @classmethod
    def tearDownClass(cls):
        cls.p.terminate()
        try:
            cls.p.wait(10)
        except subprocess.TimeoutExpired:
            cls.p.kill()
            cls.p.wait(10)
        cls.p.stdout.close()
        cls.p.stderr.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def hub(self, method, path, body=None, **extra):
        """Exactly the request hub.rs spaces_proxy sends: Host 127.0.0.1:<port>, Connection: close, X-LPC-Token, length,
        then content-type / x-lpc-agent / accept when the browser gave them. No Origin."""
        h = {"Host": "127.0.0.1:%d" % self.port, "X-LPC-Token": self.token}
        if body is not None:
            h["content-type"] = "application/json"
        h["accept"] = "*/*"
        h.update(extra)
        return raw(self.port, method, path, h, json.dumps(body).encode() if body is not None else b"")

    def test_1_started_on_loopback(self):
        self.assertTrue(self.info["ok"])
        self.assertTrue(localguard.loopback_url(self.info["url"], self.port))

    def test_2_hub_real_requests_pass(self):
        self.assertEqual(self.hub("GET", "/")[0], 200)                               # the page (GET /spaces/ in the hub)
        st, r = self.hub("GET", "/api/spaces")
        self.assertEqual(st, 200, r)
        self.assertIn("local/team", [s["id"] for s in r["spaces"]])
        st, r = self.hub("POST", "/api/notes", {"space": "team", "title": "Guarded", "body": "kiwi"})
        self.assertEqual(st, 200, r)
        st, r = self.hub("PUT", "/api/note", {"ref": "local/team:guarded", "append": "more"}, **{"x-lpc-agent": "tester"})
        self.assertEqual(st, 200, r)
        st, r = self.hub("GET", "/api/search?q=kiwi&space=team")
        self.assertEqual((st, [h["ref"] for h in r["results"]]), (200, ["local/team:guarded"]))
        self.assertEqual(self.hub("GET", "/health")[0], 200)

    def test_3_page_opened_directly_same_origin_passes(self):                       # lpc spaces open: the page on its own port
        for name in ("127.0.0.1", "localhost"):
            host = "%s:%d" % (name, self.port)
            st, r = self.hub("POST", "/api/comment", {"ref": "local/team:guarded", "body": "ok from " + name},
                             Host=host, Origin="http://" + host)
            self.assertIn(st, (200, 404), r)                                         # 404 only if test_2 didn't make the note
            self.assertNotEqual(r.get("kind"), "refused")

    def test_4_rebinding_hosts_refused(self):
        for host in ("evil.example:%d" % self.port, "attacker.127.0.0.1.nip.io:%d" % self.port, "127.0.0.1:%d" % (self.port + 1),
                     "evil.example", "localhost"):
            for method, path, body in (("GET", "/", None), ("GET", "/api/spaces", None), ("GET", "/health", None),
                                       ("POST", "/api/spaces", {"name": "pwned"})):
                st, r = self.hub(method, path, body, Host=host)
                self.assertEqual(st, 403, (host, method, path, r))
                if isinstance(r, dict):
                    self.assertEqual(r.get("kind"), "refused")
        st, r = self.hub("GET", "/api/spaces")
        self.assertNotIn("local/pwned", [s["id"] for s in r["spaces"]])

    def test_5_foreign_origins_refused_on_writes(self):
        for origin in ("https://evil.example", "null", "http://evil.example:%d" % self.port, "http://localhost:%d" % self.port):
            st, r = self.hub("POST", "/api/spaces", {"name": "pwned2"}, Origin=origin)
            self.assertEqual((st, r.get("kind")), (403, "refused"), origin)
            st, r = self.hub("PUT", "/api/note", {"ref": "local/team:guarded", "body": "pwned"}, Origin=origin)
            self.assertEqual(st, 403, origin)
        st, r = self.hub("GET", "/api/spaces")
        self.assertNotIn("local/pwned2", [s["id"] for s in r["spaces"]])
        st, r = self.hub("GET", "/api/note?ref=local/team:guarded")
        if st == 200:
            self.assertNotIn("pwned", json.dumps(r))

    def test_6_websocket_upgrade_with_foreign_origin_refused(self):
        st, _ = self.hub("GET", "/api/spaces", Upgrade="websocket", Connection="Upgrade", Origin="https://evil.example")
        self.assertEqual(st, 403)

    def test_7_token_still_needed_behind_the_guard(self):
        own = {"Host": "127.0.0.1:%d" % self.port}
        self.assertEqual(raw(self.port, "GET", "/api/spaces", own)[0], 401)
        self.assertEqual(raw(self.port, "GET", "/api/spaces", dict(own, **{"X-LPC-Token": self.token + "x"}))[0], 401)
        self.assertEqual(raw(self.port, "GET", "/api/spaces", dict(own, Authorization="Bearer " + self.token))[0], 200)


# ------------------------------------------------------------------------------------------------ hubmail: only loopback links
class HubMailGuard(unittest.TestCase):
    def _run(self, entry, link):
        from lp.lpc import cmd_mail, hubmail, servers
        with mock.patch.object(cmd_mail, "_env", return_value={}), mock.patch.object(cmd_mail, "register"), \
                mock.patch.object(servers, "ensure", return_value=(entry, True)), \
                mock.patch.object(servers, "pair_link", return_value=link):
            return hubmail.open_mail()

    def test_loopback_link_passes(self):
        e = {"port": 4100, "pid": 1}
        r = self._run(e, "http://127.0.0.1:4100/pair#token=t")
        self.assertTrue(r["ok"])
        self.assertEqual(r["url"], "http://127.0.0.1:4100/pair#token=t")

    def test_foreign_link_refused(self):
        e = {"port": 4100, "pid": 1}
        for link in ("http://evil.example:4100/pair#token=t", "http://127.0.0.1:4101/pair#token=t", "https://127.0.0.1:4100/"):
            with self.assertRaises(Exception) as cm:
                self._run(e, link)
            self.assertNotIn("token=t", str(cm.exception))                           # the refusal never echoes the link

    def test_main_prints_plain_error_for_foreign_link(self):
        from lp.lpc import hubmail
        import io
        from contextlib import redirect_stdout
        with mock.patch.object(hubmail, "open_mail", side_effect=lambda: self._run({"port": 4100, "pid": 1}, "http://evil.example:4100/")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = hubmail.main()
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(buf.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
