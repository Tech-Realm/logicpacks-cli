"""lp ssh: the WebSocket transport (handshake, masked frames, ping/pong, close, large data), the race for the fastest
connection, the fallback to the direct route, the ProxyCommand end to end against a local server, ~/.ssh/config entries."""
import base64
import hashlib
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import sshcmd, sshws  # noqa: E402


def read_exact(c, n):
    b = b""
    while len(b) < n:
        d = c.recv(n - len(b))
        if not d:
            raise EOFError
        b += d
    return b


def server_frame(op, data=b""):
    n = len(data)
    if n < 126:
        return bytes([0x80 | op, n]) + data
    if n < 65536:
        return bytes([0x80 | op, 126]) + struct.pack(">H", n) + data
    return bytes([0x80 | op, 127]) + struct.pack(">Q", n) + data


def hang_up(s):
    """Wake the thread that waits in accept() before the socket goes. Otherwise it can go on with this file number when the system call
    is restarted (seen under x86 emulation): the next stand-in gets the same number, and the old thread takes its connections."""
    try:
        s.shutdown(socket.SHUT_RDWR)
    except OSError:          # macOS and Windows: not for a listening socket; there close() wakes accept()
        pass
    s.close()


class WSServer:
    """A tiny RFC 6455 server: echoes binary data (prefix `e:`; mode "plain": unchanged), pings first, checks that client
    frames are masked, and hashes the bytes it received."""

    def __init__(self, mode="echo", delay=0.0, cut_at=1024 * 1024, expect=1):
        self.mode, self.delay, self.cut_at = mode, delay, cut_at
        self.expect = expect      # answer no data before this many connections are open
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(16)
        self.port = self.s.getsockname()[1]
        self.url = "ws://127.0.0.1:%d/" % self.port
        self.seen = []            # per connection: {"masked": bool, "pong": bytes, "data": int, "close": bool}
        self.upgrades = 0
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        rec = {"masked": True, "pong": None, "data": 0, "close": False, "sha": hashlib.sha256()}
        mark = b"" if self.mode == "plain" else b"e:"
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                head += c.recv(4096)
            if self.mode == "refuse":
                c.sendall(b"HTTP/1.1 429 Too Many Requests\r\nContent-Length: 5\r\n\r\nbusy\n")
                return
            if self.mode == "http":
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nok\n")
                return
            key = [ln.split(":", 1)[1].strip() for ln in head.decode().split("\r\n") if ln.lower().startswith("sec-websocket-key")][0]
            acc = base64.b64encode(hashlib.sha1((key + sshws._GUID).encode()).digest()).decode()
            if self.delay:
                threading.Event().wait(self.delay)
            self.upgrades += 1
            self.seen.append(rec)
            c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       "Sec-WebSocket-Accept: %s\r\n\r\n" % acc).encode())
            c.sendall(server_frame(9, b"are-you-there"))
            while True:
                h = read_exact(c, 2)
                op, n = h[0] & 0x0f, h[1] & 0x7f
                if not h[1] & 0x80:
                    rec["masked"] = False
                if n == 126:
                    n = struct.unpack(">H", read_exact(c, 2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", read_exact(c, 8))[0]
                mask = read_exact(c, 4)
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(read_exact(c, n)))
                if op == 2:
                    rec["data"] += len(data)
                    if self.mode.startswith("cut") and rec["data"] >= self.cut_at:
                        if self.mode == "cut-close":      # a proxy in front says goodbye for the dead server
                            c.sendall(server_frame(8, b"\x03\xe9"))
                        elif self.mode == "cut-busy":
                            c.sendall(server_frame(8, b"\x03\xf5"))
                            while c.recv(1 << 20):        # read on until the client closes: closing with unread bytes is a
                                pass                      # reset, and a reset can drop the goodbye before it is read
                        else:                             # the process is gone: a reset
                            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
                        return
                    rec["sha"].update(data)
                    end = time.time() + 10
                    while self.upgrades < self.expect and time.time() < end:
                        time.sleep(0.01)
                    c.sendall(server_frame(2, mark + data))
                elif op == 10:
                    rec["pong"] = data
                elif op == 8:
                    rec["close"] = True
                    c.sendall(server_frame(8, data[:2]))
                    return
        except (EOFError, OSError, IndexError):
            pass
        finally:
            c.close()

    def close(self):
        hang_up(self.s)


class TCPEcho:
    def __init__(self):
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(4)
        self.addr = "127.0.0.1:%d" % self.s.getsockname()[1]
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        try:
            while True:
                d = c.recv(65536)
                if not d:
                    return
                c.sendall(b"d:" + d)
        except OSError:
            pass
        finally:
            c.close()


def run_proxy(env, data, route=None, timeout=30):
    """The helper exactly as ssh starts it: a process with pipes. Returns (exit code, stdout, stderr)."""
    e = dict(os.environ, **env)
    p = subprocess.Popen([sys.executable, sshws.__file__] + ([route] if route else []), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e)
    out, err = p.communicate(data, timeout=timeout)
    return p.returncode, out, err.decode().replace(os.linesep, "\n")   # stderr is text: \r\n on Windows


class Frames(unittest.TestCase):
    def test_frame_is_masked_and_parses_back(self):
        for n in (0, 1, 125, 126, 65535, 65536, 100000):
            data = os.urandom(n)
            f = sshws.frame(2, data)
            self.assertTrue(f[1] & 0x80, "client frames are masked")
            if n > 8:
                self.assertNotIn(data[:8], f, "payload is not on the wire in clear")
            self.assertEqual(sshws.Parser().feed(f), [(2, data)])

    def test_parser_takes_any_split(self):
        frames = server_frame(2, b"abc") + server_frame(9, b"p") + server_frame(2, b"x" * 70000) + server_frame(8, b"\x03\xe8")
        p, got = sshws.Parser(), []
        for i in range(0, len(frames), 7):
            got += p.feed(frames[i:i + 7])
        self.assertEqual([(op, len(d)) for op, d in got], [(2, 3), (9, 1), (2, 70000), (8, 2)])


class Proxy(unittest.TestCase):
    def test_bytes_round_trip_ping_and_clean_close(self):
        srv = WSServer()
        self.addCleanup(srv.close)
        code, out, err = run_proxy({"LP_SSH_URL": srv.url, "LP_SSH_RACE": "1"}, b"SSH-2.0-test\r\n")
        self.assertEqual((code, out, err), (0, b"e:SSH-2.0-test\r\n", ""))
        rec = srv.seen[0]
        self.assertTrue(rec["masked"])
        self.assertEqual(rec["pong"], b"are-you-there", "a ping is answered with the same payload")
        self.assertTrue(rec["close"], "stdin EOF ends with a close frame")

    def test_large_upload_is_complete(self):
        # The echo is unmarked and compared as it is. (It used to carry `e:` per frame, removed from both sides before the
        # comparison: random data with `e` at the end of one frame and `:` at the start of the next then looked damaged.)
        for name, data in (("random", os.urandom(3 * 1024 * 1024)), ("e: across frames", b"\xa5" + b"e:" * (512 * 1024))):
            with self.subTest(name):
                srv = WSServer(mode="plain")
                self.addCleanup(srv.close)
                code, out, err = run_proxy({"LP_SSH_URL": srv.url, "LP_SSH_RACE": "1"}, data, timeout=120)
                self.assertEqual(code, 0, err)
                self.assertEqual(srv.seen[0]["data"], len(data))
                self.assertEqual(srv.seen[0]["sha"].hexdigest(), hashlib.sha256(data).hexdigest(), "upload: every byte, in order")
                self.assertTrue(out == data, "download: every byte, in order (%d of %d bytes)" % (len(out), len(data)))

    def upload_open(self, srv, data, close_stdout=False):
        """Like ssh in the middle of an upload: stdin stays open after the data. Returns (exit code, stderr)."""
        p = subprocess.Popen([sys.executable, sshws.__file__], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=dict(os.environ, LP_SSH_URL=srv.url, LP_SSH_RACE="1"))
        errs = []
        readers = [threading.Thread(target=lambda: errs.append(p.stderr.read()))]
        if close_stdout:
            p.stdout.close()
        else:
            readers.append(threading.Thread(target=p.stdout.read))
        [t.start() for t in readers]
        try:
            p.stdin.write(data)
            p.stdin.flush()
        except OSError:
            pass
        code = p.wait(timeout=30)
        [t.join(10) for t in readers]
        for f in (p.stdin, p.stdout, p.stderr):
            try:
                f.close()
            except OSError:
                pass
        return code, errs[0].decode()

    CUT = "lp ssh: The connection was cut. Run the same command again."

    def test_a_cut_transfer_is_said_in_one_line(self):
        for mode in ("cut-close", "cut-reset"):
            with self.subTest(mode):
                srv = WSServer(mode=mode)
                self.addCleanup(srv.close)
                self.assertEqual(self.upload_open(srv, os.urandom(2 * 1024 * 1024))[1].splitlines(), [self.CUT])

    def test_no_cut_line_when_it_would_be_wrong(self):
        small = WSServer(mode="cut-close", cut_at=100)      # the server ends a sign-in (key refused): ssh explains that itself
        busy = WSServer(mode="cut-busy")                    # the reason is said already
        echo = WSServer(mode="plain")                       # ssh ended (Ctrl+C): nobody reads our output any more
        for s in (small, busy, echo):
            self.addCleanup(s.close)
        self.assertEqual(self.upload_open(small, b"x" * 200)[1], "")
        err = self.upload_open(busy, os.urandom(2 * 1024 * 1024))[1]
        self.assertIn("busy", err)
        self.assertNotIn("was cut", err)
        self.assertNotIn("was cut", self.upload_open(echo, os.urandom(2 * 1024 * 1024), close_stdout=True)[1])

    def test_race_keeps_one_connection_and_closes_the_rest(self):
        srv = WSServer(expect=3)   # else the helper can be done and gone before the slowest handshake is counted
        self.addCleanup(srv.close)
        code, out, err = run_proxy({"LP_SSH_URL": srv.url, "LP_SSH_RACE": "3"}, b"hello")
        self.assertEqual((code, out), (0, b"e:hello"), err)
        self.assertEqual(srv.upgrades, 3)
        self.assertEqual(sorted(r["data"] for r in srv.seen), [0, 0, 5], "ssh bytes go to one connection only")

    def test_unreachable_falls_back_to_direct_with_one_line(self):
        tcp = TCPEcho()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = "ws://127.0.0.1:%d/" % s.getsockname()[1]
        s.close()
        code, out, err = run_proxy({"LP_SSH_URL": dead, "LP_SSH_DIRECT": tcp.addr}, b"SSH-2.0-x\r\n")
        self.assertEqual((code, out), (0, b"d:SSH-2.0-x\r\n"))
        self.assertEqual(err, "lp ssh: fast route unavailable, using the direct route\n")

    def test_not_a_websocket_falls_back_too(self):
        srv, tcp = WSServer(mode="http"), TCPEcho()
        self.addCleanup(srv.close)
        code, out, err = run_proxy({"LP_SSH_URL": srv.url, "LP_SSH_DIRECT": tcp.addr}, b"x")
        self.assertEqual((code, out), (0, b"d:x"))
        self.assertIn("using the direct route", err)

    def test_refused_is_not_routed_around(self):
        srv, tcp = WSServer(mode="refuse"), TCPEcho()
        self.addCleanup(srv.close)
        code, out, err = run_proxy({"LP_SSH_URL": srv.url, "LP_SSH_DIRECT": tcp.addr}, b"x")
        self.assertEqual((code, out), (1, b""))
        self.assertIn("busy", err)

    def test_forced_routes(self):
        tcp = TCPEcho()
        code, out, err = run_proxy({"LP_SSH_URL": "ws://127.0.0.1:1/", "LP_SSH_DIRECT": tcp.addr}, b"x", route="direct")
        self.assertEqual((code, out, err), (0, b"d:x", ""))
        code, out, err = run_proxy({"LP_SSH_URL": "ws://127.0.0.1:1/", "LP_SSH_DIRECT": tcp.addr}, b"x", route="fast")
        self.assertEqual((code, out), (1, b""))


class Command(unittest.TestCase):
    def test_target_words(self):
        self.assertEqual(sshcmd.split_target([]), (None, []))
        self.assertEqual(sshcmd.split_target(["work"]), ("work", []))
        self.assertEqual(sshcmd.split_target(["work", "ls", "-la"]), ("work", ["ls", "-la"]))
        self.assertEqual(sshcmd.split_target(["ls"]), (None, ["ls"]))
        self.assertEqual(sshcmd.split_target(["new", "python"]), (None, ["new", "python"]))
        self.assertEqual(sshcmd.split_target(["--", "htop"]), (None, ["htop"]))

    def test_ls_parse(self):
        text = ("MACHINE              IMAGE      SIZE    STATE     SSH\n"
                "dark-shark           python     small   stopped   ssh -p 2200 dark-shark@m.logicpacks.io\n"
                "work                 python     large   running   ssh -p 2200 work@m.logicpacks.io\n"
                "credits 99817 (burning 5/h), storage 0.1 GB, tier operator\n")
        self.assertEqual(sshcmd.parse_ls(text), ["dark-shark", "work"])

    def test_config_block_is_put_first_replaced_and_removed(self):
        block = sshcmd.config_block(["work"], "/x/lp ssh --proxy")
        self.assertIn("Host lp *.lp\n  HostName m.logicpacks.io\n  Port 2200\n  ProxyCommand /x/lp ssh --proxy\n", block)
        self.assertIn("Host work.lp\n  User work\n", block)
        mine = "Host *\n  ServerAliveInterval 60\n"
        one = sshcmd.merge_config(mine, block)
        self.assertTrue(one.startswith(sshcmd.BEGIN) and one.endswith(mine), "our hosts first, the user's file untouched after")
        two = sshcmd.merge_config(one, sshcmd.config_block(["work", "lab"], "/x/lp ssh --proxy"))
        self.assertEqual(two.count(sshcmd.BEGIN), 1)
        self.assertIn("Host lab.lp", two)
        self.assertTrue(two.endswith(mine))
        self.assertEqual(sshcmd.merge_config(two, "").strip(), mine.strip())

    def test_argv_and_real_ssh_parses_it(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".ssh"))
            open(os.path.join(home, ".ssh", "id_ed25519"), "w").close()
            with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):   # USERPROFILE: ~ on Windows
                argv = sshcmd.ssh_argv("work", ["uptime"])
        self.assertEqual(argv[:3], ["ssh", "-p", "2200"])
        self.assertEqual(argv[-2:], ["work@m.logicpacks.io", "uptime"])
        proxy = [x for x in argv if x.startswith("ProxyCommand=")][0]
        self.assertIn("sshws.py", proxy)
        self.assertNotIn("ProxyCommand", " ".join(sshcmd.ssh_argv(None, [], "direct")))

    def test_proxy_entry_through_the_cli(self):
        srv = WSServer()
        self.addCleanup(srv.close)
        p = subprocess.run([sys.executable, "-m", "lp", "ssh", "--proxy"], input=b"abc", capture_output=True, cwd=ROOT,
                           env=dict(os.environ, LP_SSH_URL=srv.url, LP_SSH_RACE="1"), timeout=30)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"e:abc", b""), "nothing but ssh bytes on stdout")


if __name__ == "__main__":
    unittest.main()
