"""lp/lpc/netfetch.py: the one download helper (manifest, binaries, cloudflared). Real sockets on 127.0.0.1 only:
a normal server, a blackhole (accepts, never answers), a closed port, a 503, a trickle, a server that breaks off halfway
(then resume with Range), a tampered body, a proxy that refuses CONNECT. Nothing leaves this computer."""
import hashlib
import http.server
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp.lpc import netfetch  # noqa: E402

RAW_ERR_RE = re.compile(r"<urlopen error|\[Errno -?\d+\]|HTTP Error \d{3}|ConnectionRefusedError|socket\.timeout|"
                        r"URLError\(|RemoteDisconnected|http\.client\.|IncompleteRead|Traceback")
DATA = os.urandom(300_000)
SHA = hashlib.sha256(DATA).hexdigest()


class _Srv(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log = []

    def log_message(self, *a):
        pass

    def _body(self, data, status=200, extra=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        return data

    def do_GET(self):
        H.log.append((self.path, self.headers.get("Range")))
        p = self.path
        if p == "/file":
            rng = self.headers.get("Range")
            if rng:
                a = int(rng.split("=")[1].split("-")[0])
                data = self._body(DATA[a:], 206, {"Content-Range": "bytes %d-%d/%d" % (a, len(DATA) - 1, len(DATA))})
            else:
                data = self._body(DATA)
            self.wfile.write(data)
        elif p == "/norange":                      # ignores Range: always the whole file with 200
            self.wfile.write(self._body(DATA))
        elif p == "/breaks":                       # the Range follow-up (Breaks below sends the broken first answer)
            a = int(self.headers["Range"].split("=")[1].split("-")[0])
            self.wfile.write(self._body(DATA[a:], 206, {"Content-Range": "bytes %d-%d/%d" % (a, len(DATA) - 1, len(DATA))}))
        elif p == "/tampered":
            self.wfile.write(self._body(DATA[:-1] + b"X"))
        elif p == "/503":
            self.wfile.write(self._body(b'{"error":"maintenance"}', 503))
        elif p == "/404":
            self.wfile.write(self._body(b"nope", 404))
        elif p == "/redirect":
            self.wfile.write(self._body(b"", 302, {"Location": "/file"}))
        elif p == "/trickle":                      # 20 bytes every 0.3 s: always moving, never idle
            n = 20 * 40
            self.send_response(200)
            self.send_header("Content-Length", str(n))
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b"x" * 20)
                    self.wfile.flush()
                    time.sleep(0.3)
            except OSError:
                pass
        elif p == "/stall":                        # headers and a little body, then silence
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 10)
            self.wfile.flush()
            time.sleep(8)


class Breaks(H):
    """/breaks: the first plain request sends headers for the whole file and half of it, then drops the connection."""

    def do_GET(self):
        if self.path == "/breaks" and not self.headers.get("Range"):
            H.log.append((self.path, None))
            self.send_response(200)
            self.send_header("Content-Length", str(len(DATA)))
            self.end_headers()
            self.wfile.write(DATA[:len(DATA) // 2])
            self.wfile.flush()
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        return H.do_GET(self)


class ProxyRefuses(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_CONNECT(self):
        self.send_response(503)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Blackhole:
    def __init__(self):
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(50)
        self.port = self.s.getsockname()[1]
        self.conns, self.stop = [], False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stop:
            try:
                c, _ = self.s.accept()
                self.conns.append(c)
            except OSError:
                return

    def close(self):
        self.stop = True
        for c in self.conns:
            c.close()
        self.s.close()


def _serve(handler):
    s = _Srv(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _readf(p):
    with open(p, "rb") as f:
        return f.read()


def _writef(p, data):
    with open(p, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


FAST = {"LPC_NET_CONNECT_S": "1", "LPC_NET_FIRST_S": "1", "LPC_NET_IDLE_S": "1"}


class NetFetchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = _serve(Breaks)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        cls.hole = Blackhole()
        cls.proxy = _serve(ProxyRefuses)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.proxy.shutdown()
        cls.proxy.server_close()
        cls.hole.close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-netfetch-test-")
        self.dest = os.path.join(self.tmp, "bin", "thing")
        H.log.clear()
        clean = {k: "" for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")}
        self.env = mock.patch.dict(os.environ, dict(clean, no_proxy="127.0.0.1,localhost", NO_PROXY="127.0.0.1,localhost"))
        self.env.start()
        for k in list(clean) + ["LPC_NET_CONNECT_S", "LPC_NET_FIRST_S", "LPC_NET_IDLE_S", "LPC_NET_TOTAL_S"]:
            os.environ.pop(k, None)

    def tearDown(self):
        self.env.stop()

    def plain(self, e):
        self.assertIsNone(RAW_ERR_RE.search(str(e)), str(e))

    def left(self):
        return sorted(os.listdir(os.path.dirname(self.dest))) if os.path.isdir(os.path.dirname(self.dest)) else []

    # ---- happy paths
    def test_download_ok_and_redirect(self):
        self.assertEqual(netfetch.download(self.base + "/file", self.dest, SHA, len(DATA), mode=0o755), self.dest)
        self.assertEqual(_readf(self.dest), DATA)
        self.assertEqual(self.left(), ["thing"], "no .part / .lock left")
        if os.name != "nt":
            self.assertTrue(os.stat(self.dest).st_mode & 0o100)
        os.remove(self.dest)
        netfetch.download(self.base + "/redirect", self.dest, SHA)
        self.assertEqual(_readf(self.dest), DATA)

    def test_read_and_local_paths(self):
        self.assertEqual(netfetch.read(self.base + "/file"), DATA)
        p = os.path.join(self.tmp, "m.json")
        _writef(p, b"{}")
        self.assertEqual(netfetch.read(p), b"{}")
        self.assertEqual(netfetch.read("file://" + p), b"{}")
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.read(os.path.join(self.tmp, "missing.json"))
        self.assertEqual(c.exception.kind, "local")
        self.assertFalse(c.exception.network)
        netfetch.download(p, self.dest, hashlib.sha256(b"{}").hexdigest(), 2)
        self.assertEqual(_readf(self.dest), b"{}")

    # ---- refusals: never installed, nothing left behind
    def test_tampered_download_refused(self):
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.download(self.base + "/tampered", self.dest, SHA, len(DATA))
        self.assertEqual(c.exception.kind, "sha256")
        self.assertFalse(c.exception.network)
        self.assertIn("sha256 does not match", str(c.exception))
        self.assertEqual(self.left(), [], "the tampered bytes are deleted, nothing at dest")

    def test_size_refused(self):
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.download(self.base + "/file", self.dest, SHA, len(DATA) - 1)
        self.assertEqual(c.exception.kind, "size")
        self.assertIn("larger than the manifest says", str(c.exception))
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.download(self.base + "/file", self.dest, SHA, len(DATA) + 1)
        self.assertIn("the manifest says", str(c.exception))
        self.assertEqual(self.left(), [])

    def test_read_max_bytes(self):
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.read(self.base + "/file", max_bytes=1000)
        self.assertEqual(c.exception.kind, "size")

    # ---- network errors in plain words
    def test_closed_port(self):
        url = "http://127.0.0.1:%d/m.json" % _closed_port()
        t0 = time.monotonic()
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.read(url)
        # Windows retries a refused connect for about 2 s before it reports it (posix answers at once)
        self.assertLess(time.monotonic() - t0, 4 if os.name == "nt" else 2)
        self.assertEqual(c.exception.kind, "offline")
        self.assertTrue(c.exception.network)
        self.assertIn("not answering", str(c.exception))
        self.plain(c.exception)

    def test_503_and_404(self):
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.read(self.base + "/503")
        self.assertEqual((c.exception.kind, c.exception.status), ("http", 503))
        self.assertIn("not available right now", str(c.exception))
        self.assertNotIn("maintenance", str(c.exception), "the server's body never reaches the person")
        self.plain(c.exception)
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.download(self.base + "/404", self.dest, SHA)
        self.assertEqual(c.exception.status, 404)
        self.plain(c.exception)

    def test_dns_failure_plain(self):
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.read("http://nosuchhost.invalid/m.json")
        self.assertEqual(c.exception.kind, "offline")
        self.plain(c.exception)

    def test_proxy_refuses_connect(self):
        px = "http://127.0.0.1:%d" % self.proxy.server_address[1]
        with mock.patch.dict(os.environ, {"https_proxy": px, "HTTPS_PROXY": px, "no_proxy": "", "NO_PROXY": ""}):
            with self.assertRaises(netfetch.NetError) as c:
                netfetch.download("https://github.com/x/y/releases/download/1/z", self.dest, SHA)
        self.assertEqual(c.exception.kind, "proxy")
        self.assertTrue(c.exception.network)
        self.assertIn("cannot reach github.com", str(c.exception))
        self.assertIn("503", str(c.exception))
        self.plain(c.exception)

    def test_proxy_blackhole_gives_up_on_connect_timeout(self):
        px = "http://127.0.0.1:%d" % self.hole.port
        with mock.patch.dict(os.environ, dict(FAST, https_proxy=px, HTTPS_PROXY=px, no_proxy="", NO_PROXY="")):
            t0 = time.monotonic()
            with self.assertRaises(netfetch.NetError) as c:
                netfetch.download("https://github.com/x/y/releases/download/1/z", self.dest, SHA)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(c.exception.kind, "timeout")
        self.plain(c.exception)

    # ---- timeouts
    def test_blackhole_default_timeouts_under_12s(self):
        """ACCEPT: with the real defaults (connect 3, first byte 5, idle 10) a server that accepts and never answers
        is given up on in under 12 s, for the manifest read and for a download."""
        url = "http://127.0.0.1:%d/manifest.json" % self.hole.port
        for fn in (lambda: netfetch.read(url), lambda: netfetch.download(url, self.dest, SHA)):
            t0 = time.monotonic()
            with self.assertRaises(netfetch.NetError) as c:
                fn()
            s = time.monotonic() - t0
            self.assertLess(s, 12)
            self.assertLess(s, 8, "inside the offline suite's 8 s budget")
            self.assertEqual(c.exception.kind, "timeout")
            self.assertIn("did not answer", str(c.exception))
            self.plain(c.exception)

    def test_stall_mid_body_is_idle_timeout_and_keeps_part(self):
        with mock.patch.dict(os.environ, FAST):
            t0 = time.monotonic()
            with self.assertRaises(netfetch.NetError) as c:
                netfetch.download(self.base + "/stall", self.dest, SHA, 1000, tries=1)
        self.assertLess(time.monotonic() - t0, 4)
        self.assertEqual(c.exception.kind, "timeout")
        self.assertIn("stalled", str(c.exception))
        self.assertEqual(self.left(), ["thing.part"], "the partial file stays for a resume; the lock is released")

    def test_trickle_is_not_idle_but_total_cap_stops_it(self):
        with mock.patch.dict(os.environ, FAST):
            self.assertEqual(len(netfetch.read(self.base + "/trickle", total=30)), 800, "slow but moving: not cut")
            t0 = time.monotonic()
            with self.assertRaises(netfetch.NetError) as c:
                netfetch.read(self.base + "/trickle", total=2)
        self.assertLess(time.monotonic() - t0, 3.5)
        self.assertEqual(c.exception.kind, "cap")
        self.assertTrue(c.exception.network)
        self.plain(c.exception)

    # ---- resume
    def test_break_halfway_resumes_with_range_in_the_same_call(self):
        self.assertEqual(netfetch.download(self.base + "/breaks", self.dest, SHA, len(DATA)), self.dest)
        self.assertEqual(_readf(self.dest), DATA)
        self.assertEqual(H.log[0], ("/breaks", None))
        self.assertEqual(H.log[1], ("/breaks", "bytes=%d-" % (len(DATA) // 2)))
        self.assertEqual(self.left(), ["thing"])

    def test_part_from_an_earlier_run_is_resumed(self):
        os.makedirs(os.path.dirname(self.dest))
        _writef(self.dest + ".part", DATA[:1234])
        netfetch.download(self.base + "/file", self.dest, SHA, len(DATA))
        self.assertEqual(_readf(self.dest), DATA)
        self.assertEqual(H.log, [("/file", "bytes=1234-")])

    def test_resume_against_a_server_without_range_starts_over(self):
        os.makedirs(os.path.dirname(self.dest))
        _writef(self.dest + ".part", b"garbage that is not the file")
        netfetch.download(self.base + "/norange", self.dest, SHA, len(DATA))
        self.assertEqual(_readf(self.dest), DATA)

    def test_bad_part_is_never_installed(self):
        """A kept .part with wrong bytes: the resumed whole does not hash right, so it is refused and deleted."""
        os.makedirs(os.path.dirname(self.dest))
        _writef(self.dest + ".part", b"\0" * 1000)
        with self.assertRaises(netfetch.NetError) as c:
            netfetch.download(self.base + "/file", self.dest, SHA, len(DATA))
        self.assertEqual(c.exception.kind, "sha256")
        self.assertEqual(self.left(), [])
        netfetch.download(self.base + "/file", self.dest, SHA, len(DATA))      # and the next try is clean
        self.assertEqual(_readf(self.dest), DATA)

    def test_another_lpc_holds_the_part(self):
        os.makedirs(os.path.dirname(self.dest))
        _writef(self.dest + ".part.lock", str(os.getppid()))          # a running process holds it
        netfetch.download(self.base + "/file", self.dest, SHA, len(DATA))
        self.assertEqual(_readf(self.dest), DATA)
        self.assertEqual(self.left(), ["thing", "thing.part.lock"], "someone else's lock is left alone")

    @unittest.skipIf(os.name == "nt", "pid liveness check is posix-only; Windows uses the age rule")
    def test_lock_of_a_killed_lpc_is_taken_and_its_part_resumed(self):
        """An lpc killed mid-download (Ctrl-C, SIGTERM) leaves .part + .part.lock: the next run resumes at once."""
        import subprocess
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        os.makedirs(os.path.dirname(self.dest))
        _writef(self.dest + ".part.lock", str(p.pid))
        _writef(self.dest + ".part", DATA[:5000])
        netfetch.download(self.base + "/file", self.dest, SHA, len(DATA))
        self.assertEqual(_readf(self.dest), DATA)
        self.assertEqual(H.log, [("/file", "bytes=5000-")])
        self.assertEqual(self.left(), ["thing"])

    def test_progress_lines_while_a_slow_download_moves(self):
        seen = []
        data = b"x" * 800
        with mock.patch.object(netfetch, "PROGRESS_S", 0.5), mock.patch.dict(os.environ, FAST):
            netfetch.download(self.base + "/trickle", self.dest, hashlib.sha256(data).hexdigest(),
                              progress=lambda have, end: seen.append((have, end)))
        self.assertEqual(_readf(self.dest), data)
        self.assertGreaterEqual(len(seen), 3, seen)
        self.assertEqual({e for _, e in seen}, {800}, "end comes from Content-Length when no size is given")
        self.assertEqual([h for h, _ in seen], sorted(h for h, _ in seen))

        def boom(have, end):
            raise RuntimeError("a broken progress printer")
        os.remove(self.dest)
        with mock.patch.object(netfetch, "PROGRESS_S", 0.0):
            netfetch.download(self.base + "/file", self.dest, SHA, len(DATA), progress=boom)
        self.assertEqual(_readf(self.dest), DATA, "progress never breaks the download")

    def test_needs_a_sha(self):
        with self.assertRaises(netfetch.NetError):
            netfetch.download(self.base + "/file", self.dest, "")


if __name__ == "__main__":
    unittest.main()
