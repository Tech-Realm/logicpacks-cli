"""lpws --local answers only to its own address, and browsers on other pages can't drive it (src/origin_guard.rs).

The real lpws binary, on a temp HOME and folder, nothing leaves 127.0.0.1:
  * DNS rebinding: Host: evil.example (and a wrong port) gets 421 on plain requests and on WebSocket upgrades;
  * CSRF / cross-site WebSocket hijacking: a write or an upgrade with a foreign Origin (another site, another localhost port,
    "null") gets 403; no Origin (curl, lpc, the hub) or the page's own origin works;
  * still working: pairing (the one-time link, GET and POST), the events WebSocket, a terminal that runs `echo`,
    the share port (its secret Host, a visitor joining with a person's link, the visitor's browser Origin being the public
    share name), and `lpws hub` opening a folder in Multiplayer Coding and Terminal (the hub talks to its child with
    Host/Origin 127.0.0.1:<port>).

    LPWS_BIN=/path/to/lpws python3 -m unittest tests.lpc_e2e.test_lpws_origin
Without LPWS_BIN it looks for deployd/m-init/t3lite/lpws/target/release/lpws (and $CARGO_TARGET_DIR/release/lpws); no binary: skipped.
Unix only (the hub part uses signals; Windows runs local_e2e.py on CI)."""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
LPWS_DIR = os.path.join(ROOT, "deployd", "m-init", "t3lite", "lpws")


def find_bin():
    c = [os.environ.get("LPWS_BIN") or ""]
    if os.environ.get("CARGO_TARGET_DIR"):
        c.append(os.path.join(os.environ["CARGO_TARGET_DIR"], "release", "lpws"))
    c.append(os.path.join(LPWS_DIR, "target", "release", "lpws"))
    for p in c:
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return os.path.abspath(p)
    return None


BIN = find_bin()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def raw(port, method, path, host=None, headers=None, body=b"", timeout=10):
    """One request over a plain socket (so Host and Origin are exactly what we say): (status, {header: value}, body)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    h = "%s %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\nContent-Length: %d\r\n" % (method, path, host or "127.0.0.1:%d" % port, len(body))
    for k, v in (headers or {}).items():
        h += "%s: %s\r\n" % (k, v)
    s.sendall(h.encode() + b"\r\n" + body)
    out = b""
    while True:
        try:
            c = s.recv(65536)
        except socket.timeout:
            break
        if not c:
            break
        out += c
    s.close()
    head, _, rest = out.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    st = int(lines[0].split(" ")[1]) if lines and lines[0].startswith("HTTP/") else 0
    hs = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        hs.setdefault(k.strip().lower(), v.strip())
    return st, hs, rest


def js(port, method, path, obj=None, host=None, headers=None):
    hs = dict(headers or {})
    b = b""
    if obj is not None:
        b = json.dumps(obj).encode()
        hs["Content-Type"] = "application/json"
    st, h, body = raw(port, method, path, host, hs, b)
    try:
        return st, h, json.loads(body or b"null")
    except ValueError:
        return st, h, body


def ws_open(port, path, host=None, origin=None, cookie=None):
    """A WebSocket handshake: (status, socket or None, leftover bytes)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=8)
    key = base64.b64encode(os.urandom(16)).decode()
    h = "GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n" % (
        path, host or "127.0.0.1:%d" % port, key)
    if origin:
        h += "Origin: %s\r\n" % origin
    if cookie:
        h += "Cookie: %s\r\n" % cookie
    s.sendall((h + "\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:
        c = s.recv(4096)
        if not c:
            break
        head += c
    first = head.split(b"\r\n", 1)[0].decode("latin-1")
    st = int(first.split(" ")[1]) if first.startswith("HTTP/") else 0
    if st != 101:
        s.close()
        return st, None, b""
    return st, s, head.split(b"\r\n\r\n", 1)[1]


def ws_frame(op, data):
    m = os.urandom(4)
    n = len(data)
    hd = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + n.to_bytes(2, "big"))
    return hd + m + bytes(x ^ m[i % 4] for i, x in enumerate(data))


def term_echo(port, cookie, tid, word, origin=None):
    st, s, got = ws_open(port, "/api/term?id=%s" % tid, origin=origin, cookie=cookie)
    if st != 101:
        return False
    time.sleep(0.4)
    s.sendall(ws_frame(2, ("echo %s-$((40+2))\n" % word).encode()))
    end = time.time() + 8
    while time.time() < end:
        if (word + "-42").encode() in got:
            s.close()
            return True
        try:
            c = s.recv(65536)
        except socket.timeout:
            break
        if not c:
            break
        got += c
    s.close()
    return (word + "-42").encode() in got


def cookie_of(h):
    return (h.get("set-cookie") or "").split(";")[0]


@unittest.skipIf(BIN is None, "no lpws binary (set LPWS_BIN)")
@unittest.skipIf(os.name == "nt", "Unix only")
class LpwsOriginGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpws-origin-")
        for d in ("home", "proj", "hubproj"):
            os.makedirs(os.path.join(cls.tmp, d))
        with open(os.path.join(cls.tmp, "proj", "notes.txt"), "w") as f:
            f.write("hello\n")
        cls.env = dict(os.environ, HOME=os.path.join(cls.tmp, "home"), LP_HOME=os.path.join(cls.tmp, "home", ".logicpacks"),
                       LOGICPACKS_BASE_URL="http://127.0.0.1:9", LPD_API="http://127.0.0.1:9", SHELL="/bin/sh", LPC_NO_BROWSER="1")
        for k in ("LPWS_LOCAL", "LOGICPACKS_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            cls.env.pop(k, None)
        cls.port = free_port()
        cls.state = os.path.join(cls.tmp, "state")
        cls.srv = subprocess.Popen([BIN, "serve", "--local", "--port", str(cls.port), "--root", os.path.join(cls.tmp, "proj"),
                                    "--state", cls.state, "--idle-min", "0"], env=cls.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        end = time.time() + 15
        while time.time() < end:
            try:
                if raw(cls.port, "GET", "/healthz", timeout=1)[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.05)
        else:
            raise RuntimeError("lpws did not start")
        # the owner signs in with the one-time link (POST, the page's own Origin)
        tok = subprocess.check_output([BIN, "pair", "--state", cls.state, "--label", "owner"], env=cls.env, text=True).strip()
        st, h, _ = js(cls.port, "POST", "/api/pair", {"token": tok}, headers={"Origin": "http://127.0.0.1:%d" % cls.port, "X-Lpws": "1"})
        assert st == 200, st
        cls.cookie = cookie_of(h)

    @classmethod
    def tearDownClass(cls):
        cls.srv.terminate()
        try:
            cls.srv.wait(10)
        except subprocess.TimeoutExpired:
            cls.srv.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def own(self):
        return "http://127.0.0.1:%d" % self.port

    # ---- DNS rebinding
    def test_foreign_host_421(self):
        p = self.port
        self.assertEqual(raw(p, "GET", "/healthz")[0], 200)
        self.assertEqual(raw(p, "GET", "/healthz", host="localhost:%d" % p)[0], 200)
        self.assertEqual(raw(p, "GET", "/healthz", host="[::1]:%d" % p)[0], 200)
        for bad in ("evil.example", "evil.example:%d" % p, "127.0.0.1:%d" % (p + 1), "localhost.evil.example:%d" % p, "192.0.2.5:%d" % p):
            st, _, body = raw(p, "GET", "/", host=bad)
            self.assertEqual(st, 421, bad)
            self.assertIn(b"own local address", body)
        self.assertEqual(raw(p, "GET", "/api/me", host="evil.example", headers={"Cookie": self.cookie})[0], 421, "a signed-in cookie changes nothing")
        self.assertEqual(raw(p, "POST", "/api/fs/write?path=x.txt", host="evil.example", headers={"Cookie": self.cookie}, body=b"x")[0], 421)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "proj", "x.txt")))
        self.assertEqual(ws_open(p, "/ws", host="evil.example", cookie=self.cookie)[0], 421, "WS upgrade with a foreign Host")

    # ---- CSRF / cross-site WebSocket hijacking
    def test_foreign_origin_ws_403(self):
        p = self.port
        for bad in ("http://evil.example", "http://127.0.0.1:%d" % (p + 1), "http://localhost:5173", "null"):
            st, s, _ = ws_open(p, "/ws", origin=bad, cookie=self.cookie)
            self.assertEqual(st, 403, bad)
        st, s, _ = ws_open(p, "/ws", origin=self.own(), cookie=self.cookie)
        self.assertEqual(st, 101, "the page's own origin")
        s.close()
        st, s, _ = ws_open(p, "/ws", cookie=self.cookie)
        self.assertEqual(st, 101, "no Origin (lpc, scripts)")
        s.close()

    def test_foreign_origin_write_403(self):
        p = self.port
        path = os.path.join(self.tmp, "proj", "notes.txt")
        st, _, _ = raw(p, "POST", "/api/fs/write?path=notes.txt", headers={"Cookie": self.cookie, "Origin": "http://evil.example"}, body=b"pwned\n")
        self.assertEqual(st, 403)
        with open(path) as f:
            self.assertEqual(f.read(), "hello\n")
        st, _, _ = raw(p, "POST", "/api/fs/write?path=notes.txt", headers={"Cookie": self.cookie, "Origin": self.own()}, body=b"mine\n")
        self.assertEqual(st, 200)
        with open(path) as f:
            self.assertEqual(f.read(), "mine\n")
        # a read from another page is answered as before (it can't read it without CORS, and it changes nothing)
        self.assertEqual(raw(p, "GET", "/api/me", headers={"Cookie": self.cookie, "Origin": "http://evil.example"})[0], 200)

    # ---- still working
    def test_pairing_and_terminal(self):
        p = self.port
        tok = subprocess.check_output([BIN, "pair", "--state", self.state, "--label", "owner second browser"], env=self.env, text=True).strip()
        self.assertEqual(raw(p, "GET", "/pair")[0], 200, "the pair page")
        st, h, _ = raw(p, "GET", "/api/pair?token=" + tok, host="localhost:%d" % p)
        self.assertEqual(st, 200, "the link opened as localhost signs in")
        ck = cookie_of(h)
        tok2 = subprocess.check_output([BIN, "pair", "--state", self.state, "--label", "x"], env=self.env, text=True).strip()
        self.assertEqual(js(p, "POST", "/api/pair", {"token": tok2}, headers={"Origin": "http://evil.example"})[0], 403, "pairing from another page")
        self.assertEqual(js(p, "POST", "/api/pair", {"token": tok2}, headers={"Origin": self.own()})[0], 200, "the token was not used up by the refused try")
        st, _, t = js(p, "POST", "/api/terms/new", {"cols": 80, "rows": 24}, headers={"Cookie": ck, "Origin": "http://localhost:%d" % p},
                      host="localhost:%d" % p)
        self.assertEqual(st, 200, t)
        self.assertFalse(term_echo(p, ck, t["id"], "nope", origin="http://evil.example"))
        self.assertTrue(term_echo(p, ck, t["id"], "originok", origin=self.own()))

    def test_share_port_unchanged(self):
        p = self.port
        st, _, sh = js(p, "POST", "/api/share/start", {}, headers={"Cookie": self.cookie, "Origin": self.own()})
        self.assertEqual(st, 200, sh)
        sp, secret = sh["port"], sh["host"]
        try:
            self.assertEqual(raw(sp, "GET", "/healthz", host=secret)[0], 200, "the secret Host is served")
            self.assertEqual(raw(sp, "GET", "/", host=secret)[0], 200)
            self.assertEqual(raw(sp, "GET", "/healthz")[0], 421, "the share port still wants only its secret Host")
            st, _, d = js(p, "POST", "/__lpm/people/shares", {"guest": "Vera", "role": "viewer", "port": p, "days": 1},
                          headers={"Cookie": self.cookie, "Origin": self.own()})
            self.assertEqual(st, 200, d)
            tok = d["invite"]["link"].split("#token=")[1]
            public = "https://vera-lpc.example.test"   # the visitor's page: the public share name, not the secret Host
            st, h, _ = js(sp, "POST", "/api/pair", {"token": tok}, host=secret, headers={"Origin": public})
            self.assertEqual(st, 200, "a person joins through the share port")
            vck = cookie_of(h)
            st, _, me = js(sp, "GET", "/api/me", host=secret, headers={"Cookie": vck, "Origin": public})
            self.assertEqual((st, me.get("role")), (200, "viewer"), me)
            st, s, _ = ws_open(sp, "/ws", host=secret, origin=public, cookie=vck)
            self.assertEqual(st, 101, "the visitor's events WebSocket")
            s.close()
        finally:
            js(p, "POST", "/api/share/stop", {}, headers={"Cookie": self.cookie, "Origin": self.own()})

    def test_hub_opens_code_and_terminal(self):
        home = os.path.join(self.tmp, "hubhome")
        os.makedirs(os.path.join(home, "cwd"))
        env = dict(self.env, HOME=home, LP_HOME=os.path.join(home, ".logicpacks"), PYTHONPATH=ROOT, LPC_PYTHON=sys.executable,
                   LPC_BIN_DIR=os.path.join(home, "bin"))
        os.makedirs(env["LPC_BIN_DIR"])
        hub = subprocess.Popen([BIN, "hub", "--port", "0", "--no-browser", "--idle-min", "0"], env=env, cwd=os.path.join(home, "cwd"),
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        try:
            line = hub.stdout.readline().strip()
            self.assertTrue(line.startswith("LogicPacks is open: "), line)
            url = line.split(": ", 1)[1]
            hp = int(url.split("127.0.0.1:")[1].split("/")[0])
            tok = url.split("token=")[1].split("&")[0]
            self.assertIn(raw(hp, "GET", "/", host="evil.example")[0], (403, 421), "the hub's own Host check (hub.rs host_ok)")
            st, h, _ = js(hp, "POST", "/api/pair", {"token": tok}, headers={"X-LP-Hub": "1"})
            self.assertEqual(st, 200)
            hk = {"Cookie": cookie_of(h), "X-LP-Hub": "1"}

            def settle(v):
                end = time.time() + 60
                while isinstance(v, dict) and v.get("job") and not v.get("url") and not v.get("error") and time.time() < end:
                    v = js(hp, "GET", "/api/job?id=" + v["job"], headers=hk)[2]
                return v

            st, _, v = js(hp, "POST", "/api/open", {"path": os.path.join(self.tmp, "hubproj"), "kind": "code"}, headers=hk)
            v = settle(v)
            self.assertIn("url", v, v)
            cp = int(v["url"].split("127.0.0.1:")[1].split("/")[0])
            self.assertEqual(raw(cp, "GET", "/healthz")[0], 200, "the code child answers")
            self.assertEqual(raw(cp, "GET", "/healthz", host="evil.example")[0], 421, "the child is guarded too")
            ctok = v["url"].split("token=")[1].split("&")[0]
            st, h, _ = raw(cp, "GET", "/api/pair?token=" + ctok)
            self.assertEqual(st, 200, "the hub's link signs the browser into the child")
            self.assertEqual(ws_open(cp, "/ws", origin="http://127.0.0.1:%d" % hp, cookie=cookie_of(h))[0], 403,
                             "the hub page's origin is another port: not the child's page")
            # Terminal: the hub makes the terminal in the child (POST) and types into it over the child's WebSocket
            st, _, v = js(hp, "POST", "/api/open", {"path": os.path.join(self.tmp, "hubproj"), "kind": "terminal"}, headers=hk)
            v = settle(v)
            self.assertTrue(v.get("url") and not v.get("error"), v)
            # Python: the hub also types `python3` into that terminal over the child's WebSocket (Origin: the child's own)
            if shutil.which("python3") or shutil.which("uv"):
                st, _, v = js(hp, "POST", "/api/open", {"path": os.path.join(self.tmp, "hubproj"), "kind": "python"}, headers=hk)
                v = settle(v)
                self.assertTrue(v.get("url") and v.get("term") and not v.get("error"), v)
        finally:
            hub.terminate()
            hub.stdout.close()
            try:
                hub.wait(15)
            except subprocess.TimeoutExpired:
                hub.kill()


if __name__ == "__main__":
    unittest.main()
