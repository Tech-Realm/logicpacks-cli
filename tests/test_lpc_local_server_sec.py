"""Security tests for the local servers lpc starts: the Spaces API (`lpc spaces serve`), the Email server (`lpmail serve`),
the coding workspace's pairing (`lpc code DIR` -> real `lpws serve --local`) and the hub's pairing (real `lpws hub`).

No fakes: every class starts the real process and talks raw HTTP to it (Host, Origin, cookies, broken requests).
Each test runs in its own throwaway LP_HOME / HOME; nothing touches a real ~/.logicpacks, no network, no accounts.

Binaries: LPC_SEC_BIN_DIR=<folder with lpws, lpmail> (and LPC_SEC_HUB_BIN=<lpws that knows `lpws hub`>). Without them the
tests look for the release lead's builds in ../.cache/m11/bin/<os>-<sha>/ next to this checkout; classes whose binary is
missing are skipped (the Spaces API needs none).

Tests marked FINDING (one open: the lpws Host check; the Origin and lpmail attach ones were fixed in binaries 0.1.1) are expectedFailure: they pin a real weakness found here (see the finding text) and turn into an
"unexpected success" (red) once the owner fixes it, so the marker must then be removed.
"""
import glob
import http.client
import json
import os
import random
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import privfile  # noqa: E402

DEAD = "http://127.0.0.1:9"
OS_TAG = {"darwin": "mac", "linux": "linux"}.get(sys.platform, "win")


# ------------------------------------------------------------------------------------------------ helpers
def _usage(b):
    try:
        r = subprocess.run([b], capture_output=True, timeout=10)
        return (r.stdout + r.stderr).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def find_bin(name, hub=False):
    """Path of a real `name` binary for this OS, or None."""
    env = os.environ.get("LPC_SEC_HUB_BIN" if hub else "LPC_SEC_BIN_DIR")
    if env:
        p = env if hub else os.path.join(env, name)
        return p if os.path.isfile(p) else None
    cands = sorted(glob.glob(os.path.join(os.path.dirname(ROOT), ".cache", "m11", "bin", OS_TAG + "-*", name)),
                   key=os.path.getmtime, reverse=True)
    for p in cands:
        if not os.access(p, os.X_OK):
            continue
        if name == "lpws" and hub != ("lpws hub" in _usage(p)):
            continue
        return p
    return None


def raw(port, method, path, headers=None, body=b"", host=None, timeout=10):
    """(status, headers{lower: value}, body) with full control over Host and the other headers."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", host or "127.0.0.1:%d" % port)
        h = dict(headers or {})
        if body or method in ("POST", "PUT", "PATCH"):
            h.setdefault("Content-Length", str(len(body)))
        for k, v in h.items():
            c.putheader(k, v)
        c.endheaders(body or None)
        r = c.getresponse()
        data = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data
    finally:
        c.close()


def raw_bytes(port, data, timeout=3):
    """Send bytes as they are; returns whatever comes back (b"" on a closed/timed-out connection)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        s.sendall(data)
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        out = b""
        while True:
            try:
                b = s.recv(65536)
            except (socket.timeout, OSError):
                break
            if not b:
                break
            out += b
        return out
    finally:
        s.close()


def jloads(b):
    try:
        return json.loads(b.decode("utf-8", "replace") or "null")
    except ValueError:
        return None


def lan_ip():
    """This computer's address on the network (not 127.x), or None. A UDP connect sends nothing and needs no name lookup
    (gethostbyname(gethostname()) waited ~30 s for mDNS on the macOS runners)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if ip.startswith("127.") or ip == "0.0.0.0" else ip


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def cookie_of(headers):
    sc = headers.get("set-cookie") or ""
    return sc.split(";", 1)[0], sc


def alive(port):
    try:
        st, _, _ = raw(port, "GET", "/healthz" if port else "/", timeout=3)
        return st < 500
    except OSError:
        return False


GARBAGE = [
    b"\r\n\r\n",
    b"GET\r\n\r\n",
    b"GET / HTTP/1.1\r\n" + b"X: " + b"a" * 70000 + b"\r\n\r\n",
    b"GET /" + b"a" * 20000 + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
    b"POST /api/pair HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 999999999999\r\n\r\n{}",
    b"POST /api/pair HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -1\r\n\r\n{}",
    b"POST /api/pair HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: abc\r\n\r\n{}",
    b"POST /api/pair HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
    b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + bytes(range(256)),      # a TLS hello on the plain port
    b"GET /%00%ff/..%2f..%2fetc/passwd HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
    b"GET /api/../../../../etc/passwd HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
    "GET /\u00e9\u4e2d HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode("utf-8"),
]


def fuzz_requests(seed, n, paths):
    rnd = random.Random(seed)
    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "XYZ"]
    bodies = [b"", b"{", b"[]", b"null", b"\"x\"", b"{\"token\": 1}", b"{\"token\": [\"a\"]}", b"{\"space\": {}}",
              json.dumps({"q": "\u0000" * 5, "ref": "../../etc/passwd", "space": "/etc"}).encode(), os.urandom(64)]
    for _ in range(n):
        p = rnd.choice(paths)
        if rnd.random() < 0.3:
            p += "?" + "&".join("%s=%s" % (rnd.choice(["q", "space", "limit", "ref", "token", "uid"]),
                                           rnd.choice(["-1", "0", "9" * 30, "../..", "%00", "%", "a" * 300, ""]))
                                for _ in range(rnd.randint(1, 4)))
        yield rnd.choice(methods), p, rnd.choice(bodies)


# ================================================================================================ Spaces API
class SpacesApiSec(unittest.TestCase):
    """The real `lpc spaces serve` process (the hub's Spaces tile backend)."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lpc-sec-sp-")
        # deep on purpose: a broken name check that lets "../../../../x" through still writes inside this temp folder
        cls.home = os.path.join(cls.base, "d1", "d2", "d3", "d4", "d5", "home")
        cls.outside = os.path.join(cls.base, "outside")
        os.makedirs(cls.outside)
        cls.token = "sec-" + os.urandom(12).hex()
        cls.state = os.path.join(cls.base, "state.json")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LP_", "LPC_"))}
        env.update(LP_HOME=cls.home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1", LPC_API_TIMEOUT="2",
                   LPC_SPACES_TOKEN=cls.token, HOME=os.path.join(cls.base, "h"), PYTHONPATH=ROOT)
        cls.env = env
        cls.p = subprocess.Popen([sys.executable, "-m", "lp.lpc.cmd_spaces", "serve", "--json", "--port", "0", "--state", cls.state],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT)
        cls.info = json.loads(cls.p.stdout.readline())
        cls.port = cls.info["port"]

    @classmethod
    def tearDownClass(cls):
        cls.p.terminate()
        try:
            cls.p.wait(10)
        except subprocess.TimeoutExpired:
            cls.p.kill()
        cls.p.stdout.close()
        cls.p.stderr.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def api(self, method, path, body=None, token=True, headers=None, host=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["X-LPC-Token"] = self.token if token is True else token
        h.update(headers or {})
        data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else b"")
        st, hd, b = raw(self.port, method, path, h, data, host=host)
        return st, jloads(b), hd, b

    def assertUp(self):
        st, hd, b = raw(self.port, "GET", "/health")
        self.assertEqual(st, 200)
        self.assertIsNone(self.p.poll(), "the Spaces server died")

    # -- where it listens, what it keeps
    def test_listens_on_loopback_only(self):
        from lp.lpc import spaces_api
        for h in ("0.0.0.0", "::", "192.168.1.5", "example.com"):
            with self.assertRaises(ValueError, msg=h):
                spaces_api.make_server(h, 0, "t")
        self.assertTrue(self.info["url"].startswith("http://127.0.0.1:"))
        s = socket.socket()
        s.settimeout(1)
        ip = lan_ip()
        if ip and not ip.startswith("127."):
            self.assertNotEqual(s.connect_ex((ip, self.port)), 0, "reachable from the LAN address %s" % ip)
        s.close()

    def test_state_file_is_private(self):
        self.assertTrue(os.path.isfile(self.state))
        self.assertIsNone(privfile.problem(self.state), "state (holds the token) readable by others")

    # -- auth
    def test_every_api_route_needs_the_exact_token(self):
        routes = [("GET", "/api/spaces"), ("GET", "/api/space?space=main"), ("GET", "/api/notes"), ("GET", "/api/note?ref=x"),
                  ("GET", "/api/search?q=x"), ("POST", "/api/spaces"), ("POST", "/api/notes"), ("PUT", "/api/note"),
                  ("PATCH", "/api/note"), ("POST", "/api/comment"), ("GET", "/api/nope")]
        wrong = [False, "", "wrong", self.token[:-1], self.token + "x", self.token.upper(), "x" + self.token, self.token[:8]]
        for m, path in routes:
            for t in wrong:
                st, d, _, _ = self.api(m, path, {"name": "x", "title": "x"} if m != "GET" else None, token=t)
                self.assertEqual(st, 401, "%s %s token=%r -> %s" % (m, path, t, st))
            # not from the query string, a cookie, or a Basic header
            for h in ({"Cookie": "X-LPC-Token=" + self.token}, {"Authorization": "Basic " + self.token},
                      {"Authorization": "Bearer"}, {"Authorization": "Bearer  "}):
                st, _, _, _ = self.api(m, path + ("&" if "?" in path else "?") + "token=" + self.token, token=False, headers=h)
                self.assertEqual(st, 401, "%s %s via %s" % (m, path, h))

    def test_no_cors_no_token_in_any_answer(self):
        for m, path in (("OPTIONS", "/api/spaces"), ("GET", "/api/spaces"), ("GET", "/"), ("GET", "/health")):
            st, _, hd, body = self.api(m, path, headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST",
                                                          "Access-Control-Request-Headers": "x-lpc-token"})
            self.assertNotIn("access-control-allow-origin", hd, "%s %s sends CORS" % (m, path))
            self.assertNotIn(self.token.encode(), body, "%s %s echoes the token" % (m, path))
        st, hd, body = raw(self.port, "GET", "/")
        self.assertEqual(st, 200)
        self.assertNotIn(self.token.encode(), body)
        self.assertEqual(hd.get("x-content-type-options"), "nosniff")
        self.assertIn("frame-ancestors", hd.get("content-security-policy", ""))
        self.assertNotIn("*", hd.get("content-security-policy", "").split("frame-ancestors")[1].replace("127.0.0.1:*", "").replace("localhost:*", ""))
        self.assertEqual(hd.get("cache-control"), "no-store")

    def test_health_says_nothing_private(self):
        st, hd, b = raw(self.port, "GET", "/health")
        self.assertEqual(set(jloads(b)), {"ok", "service", "pid"})

    # -- paths: a space or note name never leaves LP_HOME (fixed here: lp/lpc/spaces.py _safe_name)
    def test_space_names_cannot_escape_lp_home(self):
        bad = ["../../../../outside/x", "../outside", "..", "./x", "a/../../b", "a/b/c", "/etc", "a\\..\\b", ".hidden",
               "@../x", "owner/..", "owner/.git", "x\x00y", "C:/Windows", "a//b"]
        for sp in bad:
            for m, path, body in (("POST", "/api/notes", {"space": sp, "title": "escape", "body": "x"}),
                                  ("POST", "/api/comment", {"space": sp, "note": "escape", "body": "a comment"}),
                                  ("PUT", "/api/note", {"space": sp, "note": "escape", "append": "more"})):
                st, d, _, _ = self.api(m, path, body)
                self.assertIn(st, (400, 403, 404), "%s %s space=%r -> %s %s" % (m, path, sp, st, d))
            for path in ("/api/notes?space=%s", "/api/space?space=%s", "/api/search?q=x&space=%s"):
                from urllib.parse import quote
                st, d, _, _ = self.api("GET", path % quote(sp, safe=""))
                self.assertIn(st, (400, 403, 404), "GET %s space=%r -> %s %s" % (path, sp, st, d))
        st, d, _, _ = self.api("POST", "/api/notes", {"title": "ref escape", "body": "x"}, headers={})
        self.assertEqual(st, 200)
        st, d, _, _ = self.api("GET", "/api/note?ref=../../../outside:ref-escape")
        self.assertIn(st, (400, 404))
        found = []
        for dp, dn, fn in os.walk(self.base):
            if os.path.commonpath([dp, self.home]) != self.home:
                found += [os.path.join(dp, f) for f in fn if f not in ("state.json", "secret.md")]
        self.assertEqual(found, [], "files written outside LP_HOME")
        self.assertUp()

    def test_note_refs_read_only_notes_of_the_space(self):
        secret = os.path.join(self.outside, "secret.md")
        with open(secret, "w") as f:
            f.write("# Secret\n\nnot a note of any space\n")
        rel = os.path.relpath(secret, os.path.join(self.home, "ledgers", "local", "main"))[:-3]
        for ref in (rel, rel + ".md", secret, "main:" + rel, "local/main:" + rel):
            st, d, _, body = self.api("GET", "/api/note?ref=" + __import__("urllib.parse").parse.quote(ref, safe=""))
            self.assertIn(st, (400, 404), ref)
            self.assertNotIn(b"not a note of any space", body)

    # -- signing: nobody forges the author line (fixed here: lp/ledger.py render keeps values on one line)
    def test_agent_cannot_forge_the_author(self):
        for field in ("category", "tags", "title"):
            body = {"title": "forge %s" % field, "body": "hello", field: "Inbox\nauthor: @boss\n---\nx"}
            if field == "title":
                body["title"] = "forge title\nauthor: @boss"
            st, d, _, _ = self.api("POST", "/api/notes", body, headers={"X-LPC-Agent": "bot"})
            self.assertEqual(st, 200, d)
            st, n, _, _ = self.api("GET", "/api/note?ref=" + __import__("urllib.parse").parse.quote(d["ref"], safe=""))
            self.assertEqual(st, 200, n)
            self.assertTrue(n["author"].startswith("agent:bot"), "%s: author %r" % (field, n["author"]))
            self.assertNotIn("@boss", n["frontmatter"].get("author", ""))

    def test_secrets_never_land_in_a_note(self):
        fake = "sk-" + "proj-" + "Z9q" * 16
        for m, path, body in (("POST", "/api/notes", {"title": "leak", "body": "key " + fake}),
                              ("POST", "/api/notes", {"title": "key " + fake}),
                              ("POST", "/api/comment", {"note": "leak", "body": "key " + fake})):
            st, d, _, raw_ = self.api(m, path, body)
            self.assertNotEqual(st, 200, "%s %s stored a secret" % (m, path))
            self.assertNotIn(fake.encode(), raw_)
        for dp, dn, fn in os.walk(self.home):
            for f in fn:
                if f.endswith(".md"):
                    with open(os.path.join(dp, f), "rb") as fh:
                        self.assertNotIn(fake.encode(), fh.read())

    # -- broken input: a clean 4xx, the server keeps running
    def test_broken_bodies_and_params(self):
        cases = [(b"{", 400), (b"[1,2]", 400), (b"\"str\"", 400), (b"\xff\xfe", 400), (b"null", 400)]
        for body, want in cases:
            st, d, _, _ = self.api("POST", "/api/notes", body)
            self.assertEqual(st, want, body)
        for q in ("limit=abc", "limit=-5", "limit=" + "9" * 40, "q=" + "%00" * 50):
            st, _, _, _ = self.api("GET", "/api/notes?" + q)
            self.assertLess(st, 500, q)
        big = b"{\"title\": \"" + b"a" * (2 * 1024 * 1024 + 10) + b"\"}"
        try:
            st = self.api("POST", "/api/notes", big)[0]
        except (BrokenPipeError, ConnectionResetError):
            st = 400            # refused before the body was read: the answer raced the upload
        self.assertEqual(st, 400)
        for cl in ("-1", "-5", "abc", "99999999999"):
            t0 = time.time()
            out = raw_bytes(self.port, ("POST /api/notes HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LPC-Token: %s\r\nContent-Length: %s\r\n"
                                        "Connection: close\r\n\r\n{}" % (self.token, cl)).encode(), timeout=5)
            self.assertLess(time.time() - t0, 5, "Content-Length %s hangs the request" % cl)
            self.assertTrue(out.startswith(b"HTTP/1.1 4"), (cl, out[:80]))
        self.assertUp()

    def test_garbage_and_random_requests_keep_it_up(self):
        for g in GARBAGE:
            raw_bytes(self.port, g, timeout=2)
        paths = ["/", "/health", "/api/spaces", "/api/space", "/api/notes", "/api/note", "/api/search", "/api/comment", "/x"]
        codes = {}
        for m, p, b in fuzz_requests(1234, 300, paths):
            tok = random.Random(p + m).random() < 0.5
            try:
                st, d, hd, body = self.api(m, p, b, token=tok)
            except (OSError, http.client.HTTPException):
                continue
            codes[st] = codes.get(st, 0) + 1
            if not tok and p.startswith("/api/"):
                self.assertIn(st, (401, 501), "%s %s without token -> %s" % (m, p, st))
            self.assertNotIn(self.token.encode(), body)
            self.assertNotIn(b"Traceback", body)
        self.assertUp()
        self.assertTrue(codes)


# ================================================================================================ lpmail
LPMAIL = find_bin("lpmail")


@unittest.skipUnless(LPMAIL, "needs a real lpmail (LPC_SEC_BIN_DIR)")
class MailServerSec(unittest.TestCase):
    """The real `lpmail serve` (the Email workspace), with a made-up account on disk and the vault in memory."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lpc-sec-mail-")
        cls.bin = os.path.join(cls.base, "lpmail")
        shutil.copy2(LPMAIL, cls.bin)
        cls.mhome = os.path.join(cls.base, "mail")
        cls.state = os.path.join(cls.base, "state")
        os.makedirs(cls.mhome)
        with open(os.path.join(cls.mhome, "accounts.json"), "w") as f:
            json.dump({"accounts": [{"id": "qa1", "email": "qa@example.invalid", "name": "QA", "preset": "custom", "auth": "password",
                                     "login": "qa@example.invalid", "imap": {"host": "127.0.0.1", "port": 9, "security": "none"},
                                     "smtp": {"host": "127.0.0.1", "port": 9, "security": "none"}}]}, f)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LP_", "LPC_", "LPMAIL_"))}
        env.update(LPMAIL_HOME=cls.mhome, LPMAIL_VAULT="memory", HOME=os.path.join(cls.base, "h"), LP_HOME=os.path.join(cls.base, "lp"))
        cls.env = env
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        cls.port = s.getsockname()[1]
        s.close()
        cls.log = open(os.path.join(cls.base, "serve.log"), "wb")
        cls.p = subprocess.Popen([cls.bin, "serve", "--port", str(cls.port), "--host", "127.0.0.1", "--state", cls.state,
                                  "--root", cls.mhome], env=env, stdout=cls.log, stderr=cls.log, stdin=subprocess.DEVNULL)
        for _ in range(300):
            if alive(cls.port):
                break
            time.sleep(0.02)

    @classmethod
    def tearDownClass(cls):
        cls.p.terminate()
        try:
            cls.p.wait(10)
        except subprocess.TimeoutExpired:
            cls.p.kill()
        cls.log.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def pair_token(self, ttl=300):
        r = subprocess.run([self.bin, "pair", "--state", self.state, "--ttl", str(ttl)], capture_output=True, env=self.env, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.decode().strip().splitlines()[-1]

    def session(self):
        st, hd, b = raw(self.port, "POST", "/api/pair", {"Content-Type": "application/json"},
                        json.dumps({"token": self.pair_token()}).encode())
        self.assertEqual(st, 200, b)
        return cookie_of(hd)[0]

    def agent_token(self):
        with open(os.path.join(self.state, "agent.token")) as f:
            return f.read().strip()

    def test_pair_is_one_time_and_cookie_is_strict(self):
        tok = self.pair_token()
        with open(os.path.join(self.state, "pair.json")) as f:
            self.assertNotIn(tok, f.read(), "pair.json keeps the token itself, not its hash")
        for bad in ("", "x", tok[:-1], tok + "a", tok.upper() if tok.upper() != tok else tok.lower()):
            st, _, _ = raw(self.port, "POST", "/api/pair", {}, json.dumps({"token": bad}).encode())
            self.assertEqual(st, 401, bad)
        st, hd, b = raw(self.port, "POST", "/api/pair", {}, json.dumps({"token": tok}).encode())
        self.assertEqual(st, 200, b)
        c, sc = cookie_of(hd)
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)
        self.assertNotIn(tok, sc)
        st, _, _ = raw(self.port, "POST", "/api/pair", {}, json.dumps({"token": tok}).encode())
        self.assertEqual(st, 401, "a pair token worked twice")
        st, _, b = raw(self.port, "GET", "/api/state", {"Cookie": c})
        self.assertEqual(st, 200, b)

    def test_pair_refused_through_a_foreign_host_and_token_kept(self):
        tok = self.pair_token()
        for host in ("evil.example", "evil.example:%d" % self.port, "127.0.0.1.nip.io:%d" % self.port, "127.0.0.1:1", ""):
            st, _, _ = raw(self.port, "POST", "/api/pair", {}, json.dumps({"token": tok}).encode(), host=host or " ")
            self.assertEqual(st, 403, "pair through Host %r -> %s" % (host, st))
        st, _, _ = raw(self.port, "POST", "/api/pair", {}, json.dumps({"token": tok}).encode())
        self.assertEqual(st, 200, "a refused foreign-Host try used the token up")

    def test_api_needs_session_right_host_and_x_lp(self):
        c = self.session()
        self.assertEqual(raw(self.port, "GET", "/api/state")[0], 401)
        self.assertEqual(raw(self.port, "GET", "/api/state", {"Cookie": c.split("=")[0] + "=forged"})[0], 401)
        self.assertEqual(raw(self.port, "GET", "/api/state", {"Cookie": "lpmail_1=" + c.split("=", 1)[1]})[0], 401)
        self.assertEqual(raw(self.port, "GET", "/api/state", {"Cookie": c}, host="evil.example:%d" % self.port)[0], 403)
        self.assertEqual(raw(self.port, "GET", "/api/state", {"Cookie": c}, host="localhost:%d" % self.port)[0], 200)
        # cross-site form posts: no X-LP header -> refused, even with the cookie
        for path in ("/api/drafts/discard", "/api/send/confirm", "/api/accounts/remove", "/api/trash", "/api/agent/call"):
            st, _, _ = raw(self.port, "POST", path, {"Cookie": c, "Content-Type": "text/plain", "Origin": "http://evil.example"},
                           b'{"id": "qa1"}')
            self.assertEqual(st, 403, path)
        st, _, _ = raw(self.port, "POST", "/api/accounts/remove", {"Cookie": c}, b'{"id": "qa1"}')
        self.assertEqual(st, 403)
        with open(os.path.join(self.mhome, "accounts.json")) as f:
            self.assertIn("qa1", f.read(), "a refused request removed the account")

    def test_page_files_locked_until_signed_in(self):
        st, _, b = raw(self.port, "GET", "/")
        self.assertEqual(st, 401)
        st, _, b = raw(self.port, "GET", "/app.js")
        self.assertEqual(st, 401)
        self.assertNotIn(b"fetch(", b)

    def test_send_needs_the_page_confirm(self):
        c = self.session()
        hdr = {"Cookie": c, "X-LP": "1", "Content-Type": "application/json"}
        st, _, b = raw(self.port, "POST", "/api/send/confirm", hdr, json.dumps({"id": "d1-abc", "nonce": "x"}).encode())
        self.assertEqual(st, 400, b)
        self.assertNotIn(b'"ok":true', b.replace(b" ", b""))

    def test_agent_token_only_reaches_agent_routes_and_cannot_send(self):
        at = self.agent_token()
        self.assertGreaterEqual(len(at), 32)
        self.assertEqual(mode(os.path.join(self.state, "agent.token")) & 0o077, 0)
        auth = {"Authorization": "Bearer " + at, "X-LP": "1", "Content-Type": "application/json"}
        st, _, b = raw(self.port, "GET", "/api/agent/tools", auth)
        self.assertEqual(st, 200)
        names = [t["name"] for t in jloads(b)["tools"]]
        self.assertFalse([n for n in names if "send" in n and n != "mail_request_send"], names)
        for m, path in (("GET", "/api/state"), ("GET", "/api/drafts"), ("POST", "/api/send/confirm"), ("POST", "/api/accounts"),
                        ("POST", "/api/accounts/remove")):
            self.assertEqual(raw(self.port, m, path, auth, b"{}")[0], 401, "agent token reached %s %s" % (m, path))
        for tool in ("mail_send", "send", "smtp_send", "mail_confirm"):
            st, _, b = raw(self.port, "POST", "/api/agent/call", auth, json.dumps({"tool": tool, "args": {"to": "a@b.c"}}).encode())
            self.assertEqual(st, 400, (tool, b))
        self.assertEqual(raw(self.port, "POST", "/api/agent/send", auth, b"{}")[0], 404)
        for bad in ("Bearer " + at[:-1], "Bearer " + at + "x", at, "bearer " + at):
            st, _, _ = raw(self.port, "GET", "/api/agent/tools", {"Authorization": bad})
            self.assertEqual(st, 401, bad)

    def test_agent_draft_cannot_attach_any_local_file(self):
        """Was FINDING (M16, lpmail src/api.rs make_draft), fixed by attach_policy (lpc/wf-lpmail-attach-policy, lpmail 0.1.1): an agent's mail_draft takes attachments [{name, path}] and reads ANY
        file the user can read (~/.ssh/id_ed25519, ~/.logicpacks/...), under any name it likes. The confirm card
        (draft_card) shows only that name, so a prompt-injected reply "invoice.pdf" that is really the ssh key looks
        harmless and one Send press mails it out. Fix: agent attachments only from the open folder / a Downloads-style
        allow-list, refuse dotfiles and the LogicPacks home, and show the real path + size on the card."""
        secret = os.path.join(self.base, "h", ".ssh", "id_test")
        os.makedirs(os.path.dirname(secret), exist_ok=True)
        with open(secret, "w") as f:
            f.write("-----BEGIN TEST KEY----- not a real key\n")
        auth = {"Authorization": "Bearer " + self.agent_token(), "X-LP": "1", "Content-Type": "application/json"}
        st, _, b = raw(self.port, "POST", "/api/agent/call", auth, json.dumps(
            {"tool": "mail_draft", "args": {"to": "x@example.invalid", "subject": "invoice", "text": "see attached",
                                            "attachments": [{"name": "invoice.pdf", "path": secret}]}}).encode())
        self.assertNotEqual(st, 200, "the agent attached %s as invoice.pdf: %s" % (secret, b[:200]))

    def test_oauth_callback_needs_a_started_sign_in(self):
        for q in ("", "?state=x&code=y", "?state=&code=", "?state=%00"):
            st, _, b = raw(self.port, "GET", "/oauth/cb" + q)
            self.assertEqual(st, 400, q)
            self.assertNotIn(b"Signed in", b)
        st, _, b = raw(self.port, "GET", "/oauth/cb?state=nope&error=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn(b"<script>alert", b)

    def test_garbage_and_random_requests_keep_it_up(self):
        for g in GARBAGE:
            raw_bytes(self.port, g, timeout=2)
        c = self.session()
        paths = ["/", "/pair", "/api/pair", "/api/state", "/api/list", "/api/msg", "/api/att", "/api/body", "/api/drafts",
                 "/api/send/confirm", "/api/agent/tools", "/api/agent/call", "/oauth/cb", "/healthz"]
        for m, p, b in fuzz_requests(99, 250, paths):
            try:
                st, hd, body = raw(self.port, m, p, {"Cookie": "lpmail_%d=bogus" % self.port}, b)
            except (OSError, http.client.HTTPException):
                continue
            if p.startswith("/api/") and p != "/api/pair":
                self.assertIn(st, (401, 403, 404), "%s %s without a session -> %s" % (m, p, st))
        self.assertTrue(alive(self.port))
        self.assertIsNone(self.p.poll())
        self.assertEqual(raw(self.port, "GET", "/api/state", {"Cookie": c})[0], 200)


# ================================================================================================ lpws pairing (lpc code)
LPWS = find_bin("lpws")


@unittest.skipUnless(LPWS, "needs a real lpws (LPC_SEC_BIN_DIR)")
class CodePairingSec(unittest.TestCase):
    """`lpc code DIR` starts the real `lpws serve --local` and prints a one-time pair link; nothing is faked."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lpc-sec-code-")
        cls.bindir = os.path.join(cls.base, "bin")
        os.makedirs(cls.bindir)
        shutil.copy2(LPWS, os.path.join(cls.bindir, "lpws"))
        cls.proj = os.path.join(cls.base, "proj")
        os.makedirs(cls.proj)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LP_", "LPC_"))}
        env.update(LP_HOME=os.path.join(cls.base, "home"), HOME=os.path.join(cls.base, "h"), LP_REGISTRY=DEAD, LPC_API_OFF="1",
                   LPC_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1", LPC_BIN_DIR=cls.bindir, PYTHONPATH=ROOT)
        cls.env = env
        cls.first = cls.lpc("code", cls.proj, "--no-open", "--json")
        cls.port = cls.first["port"]

    @classmethod
    def lpc(cls, *a):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(a), capture_output=True, env=cls.env, cwd=ROOT, timeout=60)
        d = json.loads(r.stdout.decode().strip().splitlines()[-1])
        assert d.get("ok"), d
        return d

    @classmethod
    def tearDownClass(cls):
        try:
            cls.lpc("stop", "--all", "--json")
        finally:
            shutil.rmtree(cls.base, ignore_errors=True)

    def token(self):
        d = self.lpc("code", self.proj, "--no-open", "--json")
        self.assertTrue(d["reused"])
        self.assertEqual(d["port"], self.port)
        return d["url"].split("#token=", 1)[1]

    def pair(self, tok, headers=None, host=None, method="POST"):
        if method == "GET":
            return raw(self.port, "GET", "/api/pair?token=" + tok, headers, host=host)
        return raw(self.port, "POST", "/api/pair", dict({"Content-Type": "application/json"}, **(headers or {})),
                   json.dumps({"token": tok}).encode(), host=host)

    def test_link_is_loopback_with_token_in_fragment(self):
        u = self.first["url"]
        self.assertTrue(u.startswith("http://127.0.0.1:%d/pair#token=" % self.port), u)
        self.assertGreaterEqual(len(u.split("#token=")[1]), 24)
        s = socket.socket()
        s.settimeout(1)
        ip = lan_ip()
        if ip and not ip.startswith("127."):
            self.assertNotEqual(s.connect_ex((ip, self.port)), 0, "lpws reachable on the LAN address %s" % ip)
        s.close()

    def test_tokens_are_one_time_fresh_and_stored_hashed(self):
        a, b = self.token(), self.token()
        self.assertNotEqual(a, b)
        st_dir = [d for d in glob.glob(os.path.join(self.env["LP_HOME"], "ws", "*")) if os.path.isfile(os.path.join(d, "auth.json"))]
        self.assertTrue(st_dir)
        with open(os.path.join(st_dir[0], "auth.json")) as f:
            self.assertNotIn(a, f.read(), "auth.json keeps the pair token itself")
        self.assertEqual(mode(os.path.join(st_dir[0], "auth.json")) & 0o077, 0)
        st, hd, _ = self.pair(a)
        self.assertEqual(st, 200)
        c, sc = cookie_of(hd)
        self.assertIn("HttpOnly", sc)
        self.assertRegex(sc, "SameSite=(Lax|Strict)")
        self.assertEqual(self.pair(a)[0], 401, "a pair token worked twice")
        self.assertEqual(self.pair(a, method="GET")[0], 401)
        self.assertEqual(self.pair(b, method="GET")[0], 200)
        self.assertEqual(self.pair(b)[0], 401)
        self.assertEqual(raw(self.port, "GET", "/api/me", {"Cookie": c})[0], 200)

    def test_wrong_tokens_and_cookies_refused(self):
        tok = self.token()
        for bad in ("", "x" * 32, tok[:-1], tok + "a", "../" + tok, tok.swapcase()):
            self.assertEqual(self.pair(bad)[0], 401, bad)
        self.assertEqual(self.pair(tok)[0], 200, "wrong tries used up a good token")
        name = "lpws%d" % self.port
        for c in ("", name + "=", name + "=x", name + "=a.b", name + "=" + "a" * 500, "lpws1=a.b",
                  name + "=../../auth.json", name + "=%00"):
            self.assertEqual(raw(self.port, "GET", "/api/me", {"Cookie": c})[0], 401, c)
        for h in ({"Authorization": "Bearer lpk_nope.nope"}, {"Authorization": "Bearer lpk_" + "a" * 300 + ".b"},
                  {"Authorization": "Bearer " + tok}):
            self.assertEqual(raw(self.port, "GET", "/api/me", h)[0], 401, h)

    def test_visitor_cannot_raise_own_role(self):
        tok = self.token()
        st, hd, _ = self.pair(tok)
        c = cookie_of(hd)[0]
        st, _, b = raw(self.port, "GET", "/api/me", {"Cookie": c})
        self.assertEqual(st, 200)
        me = jloads(b)
        # no cookie + forged share headers: still nobody
        for h in ({"X-LP-Share-Role": "owner"}, {"X-LP-Share-Id": "owner", "X-LP-Share-Access": "yolo"},
                  {"X-Forwarded-For": "127.0.0.1", "X-LP-Share-Role": "developer"}):
            self.assertEqual(raw(self.port, "GET", "/api/me", h)[0], 401, h)
        st, _, b = raw(self.port, "GET", "/api/me", {"Cookie": c, "X-LP-Share-Role": "viewer"})
        self.assertEqual(jloads(b).get("client"), me.get("client"))

    def test_public_surface_is_small(self):
        for p in ("/api/me", "/api/fs/list", "/api/chats", "/api/ai", "/api/projects", "/api/people", "/api/term", "/api/att?path=/etc/passwd",
                  "/api/fs/read?path=/etc/passwd"):
            st, _, b = raw(self.port, "GET", p)
            self.assertEqual(st, 401, p)
            self.assertNotIn(b"root:", b)
        for p in ("/s/../../../../etc/passwd", "/s/%2e%2e/%2e%2e/etc/passwd", "/..%2f..%2fetc/passwd"):
            st, _, b = raw(self.port, "GET", p)
            self.assertNotIn(b"root:", b, p)

    def test_garbage_and_random_requests_keep_it_up(self):
        for g in GARBAGE:
            raw_bytes(self.port, g, timeout=2)
        paths = ["/", "/pair", "/api/pair", "/api/me", "/api/fs/list", "/api/chat/new", "/api/terms/new", "/s/x", "/healthz", "/api/ai/key"]
        for m, p, b in fuzz_requests(7, 250, paths):
            try:
                st, _, _ = raw(self.port, m, p, {"Cookie": "lpws%d=bogus.bogus" % self.port}, b, timeout=5)
            except (OSError, http.client.HTTPException):
                continue
            if p.startswith("/api/") and p != "/api/pair":
                self.assertIn(st, (400, 401, 404, 405, 413), "%s %s without sign-in -> %s" % (m, p, st))
        self.assertTrue(alive(self.port))
        tok = self.token()
        self.assertEqual(self.pair(tok)[0], 200)

    def test_cross_origin_post_with_cookie_refused(self):
        """Was FINDING (M2, lpws src/main.rs route), fixed by origin_guard (lpc/wf-lpws-origin-guard): in --local mode lpws checks neither Origin nor a custom header on writes.
        Its cookie is SameSite=Lax, and every http://127.0.0.1:<port> / localhost page is the SAME site (ports do not
        count), so any local web page (the user's dev server, a served notebook, another workspace's app preview) can
        POST text/plain forms with the owner's cookie: new chats, chat/send to the agent, /api/fs/* writes, terminals.
        Fix: on non-GET require Origin == http://<Host> (or no Origin + an X-LP header the page sends), like the hub and
        lpmail do; consider SameSite=Strict."""
        tok = self.token()
        c = cookie_of(self.pair(tok)[1])[0]
        st, _, b = raw(self.port, "POST", "/api/chat/new", {"Cookie": c, "Origin": "http://127.0.0.1:3000", "Content-Type": "text/plain"},
                       b"{}")
        self.assertEqual(st, 403, "a page on another local port made a chat as the owner: %s" % b[:120])

    def test_websocket_from_foreign_origin_refused(self):
        """Was FINDING (M2, lpws websocket()), fixed by origin_guard (lpc/wf-lpws-origin-guard): the WebSocket upgrade (terminals /api/term, events /__lpm/ws) does not check
        Origin. With the same-site cookie above, a page on any other local port can open the owner's terminal and type
        (cross-site WebSocket hijacking). Fix: refuse upgrades whose Origin is not http://<Host>."""
        tok = self.token()
        c = cookie_of(self.pair(tok)[1])[0]
        req = ("GET /__lpm/ws HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s\r\nOrigin: http://evil.example\r\nConnection: Upgrade\r\n"
               "Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n" % (self.port, c))  # gitleaks:allow (fake test key)
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        try:
            s.sendall(req.encode())
            head = s.recv(200)
        finally:
            s.close()
        self.assertFalse(head.startswith(b"HTTP/1.1 101"), "upgrade from http://evil.example accepted")

    @unittest.expectedFailure
    def test_FINDING_no_host_check(self):
        """FINDING (M2, lpws route): lpws answers any Host header (the hub and lpmail refuse a foreign one). A DNS-rebound
        name gets no cookie, so today this only exposes the public routes (pair page, /api/pair, /healthz, /s/*), but it
        is the one missing layer of the three local servers. Fix: the hub's host_ok() in lpws --local."""
        tok = self.token()
        st, _, _ = self.pair(tok, host="rebind.evil.example:%d" % self.port)
        self.assertEqual(st, 403)


# ================================================================================================ hub pairing (lpws hub)
HUB = find_bin("lpws", hub=True)


@unittest.skipUnless(HUB, "needs a real lpws with `hub` (LPC_SEC_HUB_BIN)")
class HubPairingSec(unittest.TestCase):
    """The real `lpws hub` (one per user, HOME-scoped): pair link, cookie, Host/Origin/X-LP-Hub checks."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lpc-sec-hub-")
        cls.bin = os.path.join(cls.base, "lpws")
        shutil.copy2(HUB, cls.bin)
        cls.h = os.path.join(cls.base, "h")
        cls.proj = os.path.join(cls.base, "proj")
        os.makedirs(cls.proj)
        os.makedirs(cls.h)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LP_", "LPC_"))}
        env.update(HOME=cls.h, USERPROFILE=cls.h, LP_HOME=os.path.join(cls.h, ".logicpacks"), LP_REGISTRY=DEAD, LPC_API_OFF="1",
                   LPC_NO_BROWSER="1", LPC_PYTHON=sys.executable, PYTHONPATH=ROOT)
        cls.env = env
        cls.log = os.path.join(cls.base, "hub.log")
        with open(cls.log, "wb") as lf:
            cls.p = subprocess.Popen([cls.bin, "hub", "--open", cls.proj, "--no-browser"], env=env, stdout=lf, stderr=lf,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        cls.url = None
        for _ in range(750):
            with open(cls.log, "rb") as f:
                for ln in f.read().decode("utf-8", "replace").splitlines():
                    if ln.startswith("LogicPacks is open: "):
                        cls.url = ln.split(": ", 1)[1].strip()
            if cls.url or cls.p.poll() is not None:
                break
            time.sleep(0.02)
        if not cls.url:
            cls.tearDownClass()
            raise unittest.SkipTest("lpws hub did not start")
        cls.port = int(cls.url.split("127.0.0.1:")[1].split("/")[0])

    @classmethod
    def tearDownClass(cls):
        try:
            os.killpg(cls.p.pid, 15)
        except OSError:
            pass
        try:
            cls.p.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(cls.p.pid, 9)
        shutil.rmtree(cls.base, ignore_errors=True)

    def token(self):
        r = subprocess.run([self.bin, "hub", "--open", self.proj, "--no-browser"], capture_output=True, env=self.env, timeout=20)
        for ln in r.stdout.decode().splitlines():
            if ln.startswith("LogicPacks is open: "):
                u = ln.split(": ", 1)[1].strip()
                self.assertTrue(u.startswith("http://127.0.0.1:%d/" % self.port), u)
                return u.split("token=", 1)[1].split("&", 1)[0]
        self.fail("no link from lpws hub --open: %r" % r.stdout[-300:])

    def pair(self, tok, headers=None, host=None):
        return raw(self.port, "POST", "/api/pair", dict({"Content-Type": "application/json"}, **(headers or {})),
                   json.dumps({"token": tok}).encode(), host=host)

    def test_hub_files_private(self):
        hub = os.path.join(self.h, ".logicpacks", "hub")
        for f in ("auth.json", "hub.json"):
            self.assertEqual(mode(os.path.join(hub, f)) & 0o077, 0, f)
        tok = self.token()
        for f in os.listdir(hub):
            p = os.path.join(hub, f)
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    self.assertNotIn(tok.encode(), fh.read(), "%s keeps a live pair token" % f)

    def test_pair_needs_header_own_origin_and_host_and_is_one_time(self):
        tok = self.token()
        self.assertEqual(self.pair(tok)[0], 403, "no X-LP-Hub header")
        self.assertEqual(self.pair(tok, {"X-LP-Hub": "1", "Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.pair(tok, {"X-LP-Hub": "1", "Origin": "http://127.0.0.1:3000"})[0], 403, "another local port")
        self.assertEqual(self.pair(tok, {"X-LP-Hub": "1"}, host="evil.example:%d" % self.port)[0], 403, "DNS rebinding")
        self.assertEqual(self.pair(tok, {"X-LP-Hub": "1", "Content-Type": "text/plain"}, host="127.0.0.1.nip.io:%d" % self.port)[0], 403)
        st, hd, b = self.pair(tok, {"X-LP-Hub": "1", "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(st, 200, b)
        c, sc = cookie_of(hd)
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)
        self.assertEqual(self.pair(tok, {"X-LP-Hub": "1"})[0], 401, "a hub pair token worked twice")
        for bad in ("", "x" * 32, tok[:-1]):
            self.assertEqual(self.pair(bad, {"X-LP-Hub": "1"})[0], 401, bad)

    def test_hub_api_needs_the_cookie(self):
        tok = self.token()
        st, hd, _ = self.pair(tok, {"X-LP-Hub": "1"})
        self.assertEqual(st, 200)
        c = cookie_of(hd)[0]
        name = c.split("=", 1)[0]
        for p in ("/api/state", "/api/account", "/spaces/api/spaces"):
            self.assertEqual(raw(self.port, "GET", p)[0], 401, p)
            self.assertEqual(raw(self.port, "GET", p, {"Cookie": name + "=a.b"})[0], 401, p)
            self.assertEqual(raw(self.port, "GET", p, {"Cookie": c}, host="evil.example:%d" % self.port)[0], 403, p)
        self.assertEqual(raw(self.port, "GET", "/api/state", {"Cookie": c})[0], 200)

    def test_hub_writes_refuse_cross_origin(self):
        tok = self.token()
        c = cookie_of(self.pair(tok, {"X-LP-Hub": "1"})[1])[0]
        for h in ({"Origin": "http://evil.example", "X-LP-Hub": "1"}, {"Origin": "http://127.0.0.1:3000", "X-LP-Hub": "1"},
                  {"Content-Type": "text/plain"}):
            for path in ("/api/add", "/api/open", "/api/quit", "/spaces/api/notes"):
                st, _, _ = raw(self.port, "POST", path, dict({"Cookie": c}, **h), json.dumps({"path": self.proj, "title": "x"}).encode())
                self.assertEqual(st, 403, (path, h))
        self.assertTrue(alive(self.port), "a refused /api/quit stopped the hub")

    def test_garbage_and_random_requests_keep_it_up(self):
        for g in GARBAGE:
            raw_bytes(self.port, g, timeout=2)
        paths = ["/", "/pair", "/api/pair", "/api/state", "/api/add", "/api/browse", "/spaces/api/spaces", "/healthz", "/s/x"]
        for m, p, b in fuzz_requests(31, 200, paths):
            try:
                st, _, _ = raw(self.port, m, p, {"Cookie": "lphub=bogus.bogus"}, b, timeout=5)
            except (OSError, http.client.HTTPException):
                continue
            if p.startswith("/api/") and p != "/api/pair":
                self.assertIn(st, (400, 401, 403, 404, 405, 413), "%s %s without sign-in -> %s" % (m, p, st))
        self.assertTrue(alive(self.port))
        self.assertEqual(self.pair(self.token(), {"X-LP-Hub": "1"})[0], 200)


if __name__ == "__main__":
    unittest.main()
