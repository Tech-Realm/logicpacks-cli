"""End-to-end: `lpc gen image|video` and `lpc creative` as a person (or a coding agent) runs them, against fake providers.

Every case starts the real command in a child process (lpc_cmd(): LPC_UNDER_TEST, else python -m lp.lpc.main) with a clean
HOME, no real keys and the LogicPacks API pointed at a closed port. The fake below speaks the OpenAI image/video and the
Replicate prediction APIs on 127.0.0.1 (LP_OWN_BASE_<PROVIDER> points lpc at it), hands out a tiny PNG / MP4 and records
every request, so the tests can check what was sent where (the key only to the provider, never to a file host, never printed).

    python3.12 -m unittest tests.lpc_e2e.test_e2e_gen -v
    PYTHONPATH=/path/to/other/worktree python3.12 -m unittest tests.lpc_e2e.test_e2e_gen -v     # another tree's lp
    LPC_UNDER_TEST=lpc ...                                                                      # an installed lpc

Creative Studio needs the m70 binary: LPC_TEST_M70, else ~/.logicpacks/bin/m70, m70 on PATH, or a cached build under
<repo>/../.cache/*/bin/*/m70[.exe], keeping only builds for this OS and CPU (by file header); without one that case is
skipped (with the reason). The no-m70 error path runs everywhere.
"""
import glob
import http.cookiejar
import json
import re
import os
import secrets
import shutil
import signal
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from . import run as R
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import run as R


def tiny_png():
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))


def tiny_mp4():
    ftyp = b"ftypisom" + struct.pack(">I", 0x200) + b"isomiso2avc1mp41"
    mdat = b"mdat" + b"\x00" * 16
    return struct.pack(">I", len(ftyp) + 4) + ftyp + struct.pack(">I", len(mdat) + 4) + mdat


PNG, MP4 = tiny_png(), tiny_mp4()


# ------------------------------------------------------------------ the fake providers
class Fake:
    """OpenAI (/openai/v1/...) and Replicate (/replicate/v1/...) on one 127.0.0.1 server, plus /files/* (a file host that wants
    no key). `polls` = how many "still making" answers a job gives before it is done."""

    def __init__(self, polls=2):
        self.polls = polls
        self.log = []                  # [(method, path, authorization header or None, body dict or None)]
        self.jobs = {}                 # job id -> times asked
        self.lock = threading.Lock()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json"):
                raw = json.dumps(body).encode() if ctype == "application/json" else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    return json.loads(raw) if raw else None
                except ValueError:
                    return {"_raw": len(raw)}

            def _go(self, method):
                body = self._body() if method == "POST" else None
                auth = self.headers.get("Authorization")
                with fake.lock:
                    fake.log.append((method, self.path, auth, body))
                code, out, ctype = fake.answer(method, self.path, auth, body)
                self._send(code, out, ctype)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.key = {"openai": "sk-e2e-" + secrets.token_hex(20), "replicate": "r8_e2e" + secrets.token_hex(18)}
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def env(self):
        return {"LP_OWN_BASE_OPENAI": self.base + "/openai/v1", "LP_OWN_BASE_REPLICATE": self.base + "/replicate/v1",
                "LP_OWN_BASE_GOOGLE": self.base + "/google/v1beta", "LP_OWN_BASE_FAL": self.base + "/fal", "LP_OWN_TICK": "0.05"}

    def _ask(self, jid):
        with self.lock:
            self.jobs[jid] = self.jobs.get(jid, 0) + 1
            return self.jobs[jid]

    def answer(self, method, path, auth, body):
        j = "application/json"
        if path.startswith("/files/"):                          # a file host: no key wanted (and none must come)
            if path.endswith(".png"):
                return 200, PNG, "image/png"
            if path.endswith(".mp4"):
                return 200, MP4, "video/mp4"
            return 404, {"error": "no such file"}, j
        if path.startswith("/openai/v1/"):
            if auth != "Bearer " + self.key["openai"]:
                return 401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error"}}, j
            p = path[len("/openai/v1"):]
            if method == "POST" and p == "/images/generations":
                import base64
                return 200, {"created": 1, "data": [{"b64_json": base64.b64encode(PNG).decode()}]}, j
            if method == "POST" and p == "/videos":
                return 200, {"id": "video_e2e1", "object": "video", "status": "queued", "progress": 0}, j
            if method == "GET" and p == "/videos/video_e2e1":
                n = self._ask("video_e2e1")
                if n <= self.polls:
                    return 200, {"id": "video_e2e1", "status": "in_progress", "progress": 30 * n}, j
                return 200, {"id": "video_e2e1", "status": "completed", "progress": 100}, j
            if method == "GET" and p == "/videos/video_e2e1/content":
                return 200, MP4, "video/mp4"
            return 404, {"error": {"message": "unknown path " + p}}, j
        if path.startswith("/replicate/v1/"):
            if auth != "Bearer " + self.key["replicate"]:
                return 401, {"detail": "Invalid token.", "status": 401}, j
            p = path[len("/replicate/v1"):]
            if method == "POST" and p.startswith("/models/") and p.endswith("/predictions"):
                kind = "vid" if "seedance" in p else "img"
                jid = "e2e%s%s" % (kind, secrets.token_hex(4))
                return 201, {"id": jid, "status": "starting", "output": None}, j
            if method == "GET" and p.startswith("/predictions/"):
                jid = p.rsplit("/", 1)[1]
                n = self._ask(jid)
                if n <= self.polls:
                    return 200, {"id": jid, "status": "processing", "output": None}, j
                out = self.base + ("/files/clip.mp4" if "vid" in jid else "/files/cat.png")
                return 200, {"id": jid, "status": "succeeded", "output": [out] if "img" in jid else out}, j
            return 404, {"detail": "unknown path " + p}, j
        return 404, {"error": "not a fake provider path"}, j

    def calls(self, prefix, method=None):
        with self.lock:
            return [x for x in self.log if x[1].startswith(prefix) and method in (None, x[0])]


class BlackHole:
    """A 127.0.0.1 port that accepts connections and never says a word (closed after the test)."""

    def __init__(self):
        import socket
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.base = "http://127.0.0.1:%d" % self.sock.getsockname()[1]
        self.held, self.stop = [], False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.held.append(c)

    def close(self):
        self.stop = True
        for c in self.held + [self.sock]:
            try:
                c.close()
            except OSError:
                pass


# ------------------------------------------------------------------ base
class E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-e2e-gen-")
        self.home = os.path.join(self.tmp, "home")
        self.work = os.path.join(self.tmp, "project")
        os.makedirs(self.home)
        os.makedirs(self.work)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def lpc(self, *argv, timeout=90, **env):
        r = R.run_lpc(argv, R.lpc_env(self.home, **env), self.work, timeout=timeout)
        return r

    def json_of(self, r):
        lines = [x for x in r.stdout.strip().splitlines() if x.strip()]
        self.assertTrue(lines, "no stdout (rc %s); stderr: %s" % (r.returncode, r.stderr[-800:]))
        try:
            return json.loads(r.stdout)
        except ValueError:
            self.fail("stdout is not one JSON object:\n%s\nstderr: %s" % (r.stdout[-800:], r.stderr[-800:]))

    def no_secret(self, r, *keys):
        for k in keys:
            for name, text in (("stdout", r.stdout), ("stderr", r.stderr)):
                self.assertNotIn(k, text, "the key was printed on " + name)
                self.assertNotIn(k[6:22], text, "a piece of the key was printed on " + name)


# ------------------------------------------------------------------ lpc gen
@R.skip_unless_lpc("cmd_gen", "generate")
class GenImage(E2E):
    def setUp(self):
        super().setUp()
        self.fake = Fake(polls=2)
        self.addCleanup(self.fake.close)

    def test_own_openai_key_writes_the_file_and_json_names_path_and_provider(self):
        k = self.fake.key["openai"]
        r = self.lpc("gen", "image", "a cat", "--json", OPENAI_API_KEY=k, **self.fake.env())
        self.no_secret(r, k)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        d = self.json_of(r)
        self.assertIs(d.get("ok"), True)
        self.assertEqual(d["provider"], "openai")
        self.assertIs(d["own_key"], True)
        self.assertEqual(d["credits"], 0)
        self.assertTrue(d["model"].startswith("own:openai/"), d["model"])
        f = d["file"]
        self.assertTrue(os.path.isabs(f))
        self.assertEqual(os.path.realpath(os.path.dirname(f)), os.path.realpath(os.path.join(self.work, "creative", "images")))
        self.assertTrue(os.path.basename(f).endswith("-a-cat.png"), f)
        with open(f, "rb") as fh:
            self.assertEqual(fh.read(), PNG)
        self.assertEqual(d["bytes"], len(PNG))
        sent = self.fake.calls("/openai/v1/images/generations", "POST")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][3]["prompt"], "a cat")
        self.assertEqual(sent[0][2], "Bearer " + k)
        self.assertEqual(os.listdir(os.path.dirname(f)), [os.path.basename(f)], "a .part file was left behind")

    def test_output_flag_and_human_text(self):
        k = self.fake.key["openai"]
        out = os.path.join(self.work, "cat.png")
        r = self.lpc("gen", "image", "a cat", "-o", "cat.png", OPENAI_API_KEY=k, **self.fake.env())
        self.no_secret(r, k)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        first = r.stdout.strip().splitlines()[0]
        self.assertTrue(first.startswith("saved "), first)
        self.assertEqual(os.path.realpath(first[6:].split(" (", 1)[0]), os.path.realpath(out))
        self.assertIn("your own openai key", r.stdout.lower())
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), PNG)

    def test_replicate_job_is_polled_and_the_file_host_never_gets_the_key(self):
        k = self.fake.key["replicate"]
        r = self.lpc("gen", "image", "a cat", "--json", REPLICATE_API_TOKEN=k, **self.fake.env())
        self.no_secret(r, k)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        d = self.json_of(r)
        self.assertEqual(d["provider"], "replicate")
        with open(d["file"], "rb") as fh:
            self.assertEqual(fh.read(), PNG)
        self.assertEqual(len(self.fake.calls("/replicate/v1/models/", "POST")), 1)
        self.assertGreaterEqual(len(self.fake.calls("/replicate/v1/predictions/", "GET")), 3, "the job was not asked again")
        files = self.fake.calls("/files/")
        self.assertEqual(len(files), 1)
        self.assertIsNone(files[0][2], "the key went to the file host")

    def test_a_wrong_key_fails_plainly_without_printing_it(self):
        bad = "sk-e2e-wrong" + secrets.token_hex(16)
        r = self.lpc("gen", "image", "a cat", "--json", OPENAI_API_KEY=bad, **self.fake.env())
        self.no_secret(r, bad)
        self.assertNotEqual(r.returncode, 0)
        d = self.json_of(r)
        self.assertIs(d.get("ok"), False)
        self.assertIn(r.returncode, (1, 13), d)          # error / forbidden (lp/lpc/out.py EXIT)
        self.assertNotIn("Traceback", r.stderr)

    def test_no_keys_and_the_api_down_says_so_with_the_documented_exit(self):
        # nothing to pay with: no own key, never signed in, the LogicPacks API (a closed port) does not answer
        t0 = time.time()
        r = self.lpc("gen", "image", "a cat", "--json", **self.fake.env())
        took = time.time() - t0
        # lp/lpc/out.py EXIT: 3 = not_signed_in (the only honest answer: there is no key and no account to pay with)
        self.assertEqual(r.returncode, 3, "exit %s; stdout %s stderr %s" % (r.returncode, r.stdout[-400:], r.stderr[-400:]))
        d = self.json_of(r)
        self.assertIs(d.get("ok"), False)
        err = d["error"]
        self.assertEqual(err["code"], "not_signed_in")
        msg = (err.get("message") or "") + " " + (err.get("hint") or d.get("hint") or "")
        self.assertRegex(msg.lower(), r"lpc login|lp login|sign in|own key|keys add")
        self.assertNotIn("Traceback", r.stderr)
        self.assertLess(took, 30, "a dead API was waited on too long")
        self.assertEqual(self.fake.log, [], "a provider was called without a key")
        self.assertFalse(os.path.exists(os.path.join(self.work, "creative")), "a folder was made for nothing")
        # without --json: the same exit, a plain sentence on stderr, nothing on stdout
        r2 = self.lpc("gen", "image", "a cat", **self.fake.env())
        self.assertEqual(r2.returncode, r.returncode)
        self.assertEqual(r2.stdout.strip(), "")
        self.assertRegex(r2.stderr.lower(), r"lpc login|lp login|sign in|own key|keys add")
        self.assertNotIn("Traceback", r2.stderr)

    def test_a_black_hole_api_does_not_hang_it(self):
        # the LogicPacks API takes the connection and never answers (a dead server behind a live proxy): still a quick, plain exit 3
        hole = BlackHole()
        self.addCleanup(hole.close)
        api = {"LPC_API_BASE": hole.base, "LP_REGISTRY": hole.base, "LP_AI_URL": hole.base + "/ai/v1", "LP_GATEWAY": hole.base}
        t0 = time.time()
        r = self.lpc("gen", "image", "a cat", "--json", timeout=120, **api, **self.fake.env())
        took = time.time() - t0
        self.assertEqual(r.returncode, 3, "exit %s; stdout %s stderr %s" % (r.returncode, r.stdout[-400:], r.stderr[-400:]))
        self.assertEqual(self.json_of(r)["error"]["code"], "not_signed_in")
        self.assertLess(took, 30, "a black-hole API was waited on %.1fs" % took)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.fake.log, [], "a provider was called without a key")

    def test_no_prompt_is_a_usage_error(self):
        r = self.lpc("gen", "image", "--json", OPENAI_API_KEY=self.fake.key["openai"], **self.fake.env())
        self.assertNotEqual(r.returncode, 0)
        d = self.json_of(r)
        self.assertIs(d.get("ok"), False)
        self.assertIn("prompt", d["error"]["message"].lower())


@R.skip_unless_lpc("cmd_gen", "generate")
class GenVideo(E2E):
    def setUp(self):
        super().setUp()
        self.fake = Fake(polls=3)
        self.addCleanup(self.fake.close)

    def test_openai_video_job_is_polled_until_done_and_saved(self):
        k = self.fake.key["openai"]
        r = self.lpc("gen", "video", "waves at dusk", "--json", OPENAI_API_KEY=k, **self.fake.env())
        self.no_secret(r, k)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        d = self.json_of(r)
        self.assertEqual(d["provider"], "openai")
        self.assertEqual(d["status"], "completed")
        self.assertNotIn("job", d)
        self.assertEqual(os.path.realpath(os.path.dirname(d["file"])), os.path.realpath(os.path.join(self.work, "creative", "videos")))
        self.assertTrue(d["file"].endswith("-waves-at-dusk.mp4"), d["file"])
        with open(d["file"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)
        self.assertEqual(len(self.fake.calls("/openai/v1/videos", "POST")), 1)
        polls = [x for x in self.fake.calls("/openai/v1/videos/video_e2e1", "GET") if not x[1].endswith("/content")]
        self.assertEqual(len(polls), 4, "3 'in_progress' answers then 'completed'")
        content = self.fake.calls("/openai/v1/videos/video_e2e1/content")
        self.assertEqual(len(content), 1)
        self.assertEqual(content[0][2], "Bearer " + k, "the content download is keyed on the provider's own host")

    def test_replicate_video_is_polled_and_fetched_without_the_key(self):
        k = self.fake.key["replicate"]
        out = os.path.join(self.work, "clip.mp4")
        r = self.lpc("gen", "video", "she waves", "-s", "5", "-o", out, "--json", REPLICATE_API_TOKEN=k, **self.fake.env())
        self.no_secret(r, k)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        d = self.json_of(r)
        self.assertEqual(os.path.realpath(d["file"]), os.path.realpath(out))
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), MP4)
        self.assertGreaterEqual(len(self.fake.calls("/replicate/v1/predictions/", "GET")), 4)
        self.assertIsNone(self.fake.calls("/files/clip.mp4")[0][2])

    def test_no_wait_returns_the_running_job(self):
        k = self.fake.key["openai"]
        r = self.lpc("gen", "video", "waves", "--no-wait", "--json", OPENAI_API_KEY=k, **self.fake.env())
        self.no_secret(r, k)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        d = self.json_of(r)
        self.assertEqual(d["status"], "making")
        self.assertNotIn("file", d)
        self.assertEqual(self.fake.calls("/openai/v1/videos/"), [], "--no-wait polled anyway")


# ------------------------------------------------------------------ lpc creative
def _speaks_local(p):
    """True when this m70 build has `serve --local` (lpc creative's mode; older hosted builds don't)."""
    try:
        with open(p, "rb") as f:
            return b"--local" in f.read()
    except OSError:
        return False


_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}


def runs_here(p):
    """True when the file is an executable for this OS and CPU (by its header: Mach-O on macOS, ELF on Linux, PE on Windows).
    Other helpers leave builds for other machines in the shared .cache; exec'ing one is an Exec format error, not a test result."""
    import platform
    import sys
    arch = _ARCH.get(platform.machine().lower())
    try:
        with open(p, "rb") as f:
            head = f.read(4096)
    except OSError:
        return False
    if len(head) < 64:
        return False
    if sys.platform == "darwin":
        if head[:4] in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):       # universal binary
            return True
        if head[:4] != b"\xcf\xfa\xed\xfe":                               # 64-bit little-endian Mach-O
            return False
        cpu = struct.unpack("<I", head[4:8])[0]
        return {0x01000007: "x86_64", 0x0100000c: "arm64"}.get(cpu) == arch
    if sys.platform.startswith("linux"):
        if head[:4] != b"\x7fELF" or head[5] != 1:                           # little-endian ELF
            return False
        mach = struct.unpack("<H", head[18:20])[0]
        return {62: "x86_64", 183: "arm64"}.get(mach) == arch
    if os.name == "nt":
        if head[:2] != b"MZ":
            return False
        off = struct.unpack("<I", head[0x3c:0x40])[0]
        if off + 6 > len(head) or head[off:off + 4] != b"PE\0\0":
            return False
        mach = struct.unpack("<H", head[off + 4:off + 6])[0]
        return {0x8664: "x86_64", 0xaa64: "arm64"}.get(mach) == arch
    return False


def _executable(p):
    if not (p and os.path.isfile(p)) or p.endswith((".gz", ".tar", ".zip", ".sha256", ".txt")):
        return False
    return os.name == "nt" or os.access(p, os.X_OK)


def find_m70():
    """(path, where) of an m70 binary with --local that runs on this OS and CPU, or (None, why)."""
    c = os.environ.get("LPC_TEST_M70")
    if c:
        if not os.path.isfile(c):
            return None, "LPC_TEST_M70=%s is not a file" % c
        if not runs_here(c):
            return None, "LPC_TEST_M70=%s is not built for this OS/CPU" % c
        return c, "LPC_TEST_M70"
    exe = ".exe" if os.name == "nt" else ""
    real_home = os.path.expanduser("~")
    cands = [os.path.join(real_home, ".logicpacks", "bin", "m70" + exe), shutil.which("m70") or ""]
    cache = os.path.join(os.path.dirname(R.REPO), ".cache")
    cached = (glob.glob(os.path.join(cache, "*", "m70-*")) + glob.glob(os.path.join(cache, "*", "bin", "*", "m70"))
              + glob.glob(os.path.join(cache, "*", "bin", "*", "m70.exe")))
    cands += sorted(set(cached), key=os.path.getmtime, reverse=True)
    seen = [p for p in cands if _executable(p)]
    native = [p for p in seen if runs_here(p)]
    for p in native:
        if _speaks_local(p):
            return p, p
    if native:
        return None, "the m70 builds found for this OS/CPU (%s) have no serve --local; set LPC_TEST_M70 to a newer one" % ", ".join(native[:3])
    if seen:
        return None, "the m70 builds found (%s) are for another OS/CPU; set LPC_TEST_M70" % ", ".join(seen[:3])
    return None, "no m70 binary (set LPC_TEST_M70, or put one in ~/.logicpacks/bin or %s/<dir>/m70-<os>-<arch>)" % cache


def _get(url, opener=None, timeout=5):
    o = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with o.open(urllib.request.Request(url, headers={"User-Agent": "lpc-e2e"}), timeout=timeout) as r:
            return r.status, r.read(), r.headers.get("Content-Type") or ""
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type") or ""


@R.skip_unless_lpc("cmd_creative", "start")
class Creative(E2E):
    def setUp(self):
        super().setUp()
        self.m70, where = find_m70()
        if not self.m70:
            self.skipTest(where)
        self.pids = []
        self.addCleanup(self._kill)

    def _kill(self):
        for pid in self.pids:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except (OSError, ValueError, TypeError):
                pass

    def test_starts_answers_200_on_loopback_is_reused_and_stops(self):
        env = {"LPC_M70": self.m70}
        r = self.lpc("creative", ".", "--no-open", "--json", timeout=60, **env)
        if r.returncode != 0 and re.search(r"exec format error|bad cpu type|not a valid win32|cannot execute binary", (r.stdout + r.stderr).lower()):
            self.skipTest("%s does not run on this computer: %s" % (self.m70, r.stderr.strip()[-200:]))
        self.assertEqual(r.returncode, 0, "stdout %s\nstderr %s" % (r.stdout[-600:], r.stderr[-800:]))
        d = self.json_of(r)
        if d.get("pid"):
            self.pids.append(d["pid"])
        self.assertIs(d.get("ok"), True)
        self.assertIs(d["reused"], False)
        self.assertIs(d["opened"], False, "--no-open opened a browser")
        self.assertTrue(d["url"].startswith("http://127.0.0.1:"), d["url"])
        self.assertTrue(d["pair"].startswith("http://127.0.0.1:"), d["pair"])
        self.assertEqual(d["port"], int(d["url"].rstrip("/").rsplit(":", 1)[1]))
        self.assertLess(d["ms"], 15000)

        code, body, _ = _get(d["url"].rstrip("/") + "/api/health")
        self.assertEqual(code, 200, body[:200])
        h = json.loads(body)
        self.assertTrue(h.get("ok"))
        self.assertEqual(h.get("pid"), d["pid"])

        jar = http.cookiejar.CookieJar()
        browser = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        code, body, ctype = _get(d["pair"], browser)
        self.assertEqual(code, 200, "the pair link answered %s: %s" % (code, body[:200]))
        self.assertIn("text/html", ctype)
        self.assertIn(b"<", body[:2000])
        self.assertTrue(any(c.name for c in jar), "the pair link set no cookie")
        code2, page, _ = _get(d["url"], browser)
        self.assertEqual(code2, 200, "the paired browser could not load the page")
        # a stranger without the pairing cookie gets neither the page nor the studio's API (the paired browser gets the page)
        code3, _b, _c = _get(d["url"])
        self.assertEqual(code3, 401, "a browser without the pairing cookie got the page")
        code4, _b, _c = _get(d["url"].rstrip("/") + "/api/samples")
        self.assertEqual(code4, 401, "a browser without the pairing cookie got the API")
        # the pair link is one-time: opened again (a fresh browser) it is refused
        code5, body5, _c = _get(d["pair"], urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                                         urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())))
        self.assertEqual(code5, 403, "a used pair link answered %s" % code5)
        self.assertIn(b"used already", body5)

        st = self.json_of(self.lpc("creative", ".", "--status", "--json", **env))
        self.assertIs(st["running"], True)
        self.assertEqual(st["port"], d["port"])

        again = self.lpc("creative", ".", "--no-open", "--json", **env)
        self.assertEqual(again.returncode, 0, again.stderr[-600:])
        a = self.json_of(again)
        self.assertIs(a["reused"], True)
        self.assertEqual(a["pid"], d["pid"])
        self.assertNotEqual(a["pair"], d["pair"], "a pair link must be one-time")
        fresh = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.assertEqual(_get(a["pair"], fresh)[0], 200, "the reused studio's new pair link did not pair")

        s = self.lpc("creative", ".", "--stop", "--json", **env)
        self.assertEqual(s.returncode, 0, s.stderr[-600:])
        self.assertIs(self.json_of(s)["stopped"], True)
        for _ in range(40):
            if _get_or_none(d["url"].rstrip("/") + "/api/health") is None:
                break
            time.sleep(0.05)
        self.assertIsNone(_get_or_none(d["url"].rstrip("/") + "/api/health"), "still answering after --stop")
        self.assertIs(self.json_of(self.lpc("creative", ".", "--status", "--json", **env))["running"], False)


@R.skip_unless_lpc("cmd_creative", "start")
class CreativeNoM70(E2E):
    """The error path needs no m70 binary, so it runs everywhere (CI, Linux, Windows)."""

    def test_without_m70_says_what_to_do(self):
        r = self.lpc("creative", ".", "--no-open", "--json", LPC_M70=os.path.join(self.home, "nope", "m70"))
        self.assertNotEqual(r.returncode, 0)
        d = self.json_of(r)
        self.assertIs(d.get("ok"), False)
        self.assertNotIn("Traceback", r.stderr)


def _get_or_none(url):
    try:
        return _get(url, timeout=1)
    except (urllib.error.URLError, OSError):
        return None


if __name__ == "__main__":
    unittest.main()
