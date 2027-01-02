"""lp/mediaprov/bfl.py: own-key FLUX adapter against a stateful fake BFL (in-process and a real local HTTP server)."""
import base64
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import bfl  # noqa: E402

KEY = "bfl-test-key-0123456789abcdef"  # gitleaks:allow (fake test key)
PNG = b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes"


class FakeBFL:
    """Stateful BFL: POST /v1/<model> makes a job; GET polling_url advances it Pending -> final after `pending` polls."""

    def __init__(self, base="https://api.bfl.ai", final="Ready", pending=2, echo_key=False, submit_status=200,
                 poll_host=None, sample_base="https://delivery-eu1.bfl.ai"):
        self.base, self.final, self.pending, self.echo_key = base, final, pending, echo_key
        self.submit_status, self.poll_host, self.sample_base = submit_status, poll_host, sample_base
        self.jobs, self.calls, self.bodies = {}, [], []

    def __call__(self, method, url, headers, body, timeout):
        headers = headers or {}
        self.calls.append((method, url, dict(headers)))
        u = urlsplit(url)
        if u.path.startswith("/sample/"):
            assert "x-key" not in headers, "key must not go to the delivery URL"
            return 200, PNG
        if headers.get("x-key") != KEY:
            return 401, json.dumps({"detail": "Not authenticated" + (" " + str(headers.get("x-key")) if self.echo_key else "")}).encode()
        if method == "POST" and u.path.startswith("/v1/"):
            if self.submit_status != 200:
                return self.submit_status, json.dumps({"detail": "nope, key was " + KEY}).encode()
            self.bodies.append(json.loads(body))
            jid = "job%d" % (len(self.jobs) + 1)
            self.jobs[jid] = 0
            host = self.poll_host or self.base
            return 200, json.dumps({"id": jid, "polling_url": "%s/v1/get_result?id=%s" % (host, jid)}).encode()
        if method == "GET" and u.path == "/v1/get_result":
            jid = parse_qs(u.query)["id"][0]
            self.jobs[jid] += 1
            if self.final == "never" or self.jobs[jid] <= self.pending:
                return 200, json.dumps({"id": jid, "status": "Pending", "result": None}).encode()
            if self.final == "Ready":
                return 200, json.dumps({"id": jid, "status": "Ready",
                                        "result": {"sample": "%s/sample/%s.png?sig=x" % (self.sample_base, jid)}}).encode()
            if self.final == "Error":
                return 200, json.dumps({"id": jid, "status": "Error", "details": {"error": "GPU fell over"}}).encode()
            return 200, json.dumps({"id": jid, "status": self.final, "result": None}).encode()
        return 404, b'{"detail":"Not Found"}'


class Sleeper:
    def __init__(self):
        self.total, self.n = 0.0, 0

    def __call__(self, s):
        self.total += s
        self.n += 1


class Base(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.pop(bfl.BASE_ENV, None)
        self.tmp = TemporaryDirectory()
        self.out = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()
        if self._env is not None:
            os.environ[bfl.BASE_ENV] = self._env

    def gen(self, fake, model="own:bfl/flux-pro-1.1", prompt="a red fox", opts=None, timeout=600, sleep=None):
        o = {"out_dir": self.out}
        o.update(opts or {})
        return bfl.generate(model, prompt, o, KEY, http=fake, sleep=sleep or Sleeper(), timeout=timeout)

    def assertRedacted(self, e):
        self.assertNotIn(KEY, str(e))
        self.assertNotIn(KEY, repr(e))


class ContractTest(Base):
    def test_shape(self):
        self.assertEqual(bfl.PROVIDER, "bfl")
        self.assertEqual(set(bfl.PROVIDER_ENTRY), {"label", "keys", "base"})
        ids = [m["id"] for m in bfl.MODELS]
        self.assertEqual(ids, ["own:bfl/flux-dev", "own:bfl/flux-pro-1.1", "own:bfl/flux-kontext-pro"])
        for m in bfl.MODELS:
            self.assertEqual(m["id"], "own:bfl/" + m["model"])
            for k in ("provider", "api", "model", "kind", "label", "ratios", "images"):
                self.assertIn(k, m)
            self.assertEqual(m["kind"], "image")
        self.assertEqual(set(bfl.CODES), {"auth", "quota", "refused", "bad_input", "timeout", "provider"})
        import lp.mediaprov as mp
        self.assertEqual(mp.__doc__, "Own-key image/video provider adapters (one module per provider). Contract: see each module's docstring.")

    def test_unknown_code_falls_back(self):
        self.assertEqual(bfl.ProviderError("weird", "x").code, "provider")


class FlowTest(Base):
    def test_pending_then_ready(self):
        fake, sl = FakeBFL(pending=3), Sleeper()
        r = self.gen(fake, opts={"ratio": "16:9", "seed": 7}, sleep=sl)
        self.assertEqual(r["job"], "job1")
        self.assertEqual(r["model"], "own:bfl/flux-pro-1.1")
        self.assertEqual(len(r["files"]), 1)
        with open(r["files"][0], "rb") as f:
            self.assertEqual(f.read(), PNG)
        self.assertTrue(r["files"][0].startswith(self.out))
        self.assertEqual(sl.n, 3)  # slept once per Pending
        post = fake.calls[0]
        self.assertEqual(post[0], "POST")
        self.assertTrue(post[1].endswith("/v1/flux-pro-1.1"))
        body = fake.bodies[0]
        self.assertEqual(body["seed"], 7)
        self.assertEqual(body["width"] % 32, 0)
        self.assertGreater(body["width"], body["height"])
        self.assertNotIn(KEY, json.dumps(body))

    def test_flux_dev_and_bare_names(self):
        fake = FakeBFL(pending=0)
        r = self.gen(fake, model="flux-dev", opts={"steps": 20, "format": "jpg"})
        self.assertTrue(fake.calls[0][1].endswith("/v1/flux-dev"))
        self.assertEqual(fake.bodies[0]["steps"], 20)
        self.assertEqual(fake.bodies[0]["output_format"], "jpeg")
        self.assertTrue(r["files"][0].endswith(".jpg"))

    def test_kontext_sends_input_image_base64(self):
        img = os.path.join(self.out, "in.png")
        with open(img, "wb") as f:
            f.write(PNG)
        fake = FakeBFL(pending=1)
        self.gen(fake, model="own:bfl/flux-kontext-pro", prompt="make it night", opts={"image": img, "ratio": "1:1"})
        self.assertTrue(fake.calls[0][1].endswith("/v1/flux-kontext-pro"))
        b = fake.bodies[0]
        self.assertEqual(base64.b64decode(b["input_image"]), PNG)
        self.assertEqual(b["aspect_ratio"], "1:1")
        self.assertNotIn("width", b)

    def test_kontext_url_passthrough(self):
        fake = FakeBFL(pending=0)
        self.gen(fake, model="flux-kontext-pro", opts={"image": "https://example.com/a.png"})
        self.assertEqual(fake.bodies[0]["input_image"], "https://example.com/a.png")

    def test_env_base(self):
        os.environ[bfl.BASE_ENV] = "http://127.0.0.1:9/"
        fake = FakeBFL(base="http://127.0.0.1:9", pending=0)
        self.gen(fake)
        self.assertTrue(fake.calls[0][1].startswith("http://127.0.0.1:9/v1/"))

    def test_regional_polling_host_ok(self):
        fake = FakeBFL(pending=0, poll_host="https://api.us1.bfl.ai")
        r = self.gen(fake)
        self.assertEqual(len(r["files"]), 1)


class FailureTest(Base):
    def check(self, fake, code, **kw):
        with self.assertRaises(bfl.ProviderError) as cm:
            self.gen(fake, **kw)
        self.assertEqual(cm.exception.code, code)
        self.assertRedacted(cm.exception)
        return cm.exception

    def test_content_moderated(self):
        e = self.check(FakeBFL(final="Content Moderated", pending=1), "refused")
        self.assertIn("safety filter", str(e))
        self.assertIn("Change the prompt", str(e))

    def test_request_moderated(self):
        e = self.check(FakeBFL(final="Request Moderated", pending=0), "refused")
        self.assertIn("prompt", str(e))

    def test_error_status(self):
        e = self.check(FakeBFL(final="Error"), "provider")
        self.assertIn("GPU fell over", str(e))

    def test_never_ready_times_out_fast(self):
        sl = Sleeper()
        import time
        t0 = time.monotonic()
        e = self.check(FakeBFL(final="never"), "timeout", timeout=30, sleep=sl)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertAlmostEqual(sl.total, 30.0, places=3)
        self.assertIn("job1", str(e))

    def test_bad_key_auth_and_echo_redacted(self):
        fake = FakeBFL(echo_key=True)
        with self.assertRaises(bfl.ProviderError) as cm:
            bfl.generate("flux-dev", "x", {"out_dir": self.out}, KEY + "-wrong", http=fake, sleep=Sleeper())
        self.assertEqual(cm.exception.code, "auth")
        self.assertNotIn(KEY + "-wrong", str(cm.exception))
        self.assertIn("***", str(cm.exception))

    def test_quota_and_bad_input_statuses_redacted(self):
        self.check(FakeBFL(submit_status=402), "quota")
        self.check(FakeBFL(submit_status=429), "quota")
        self.check(FakeBFL(submit_status=422), "bad_input")
        e = self.check(FakeBFL(submit_status=500), "provider")
        self.assertIn("***", str(e))

    def test_no_key(self):
        with self.assertRaises(bfl.ProviderError) as cm:
            bfl.generate("flux-dev", "x", {}, "", http=FakeBFL())
        self.assertEqual(cm.exception.code, "auth")

    def test_bad_inputs_no_network(self):
        fake = FakeBFL()
        for model, prompt, opts in [("own:bfl/flux-9", "x", {}), ("flux-dev", " ", {}), ("flux-kontext-pro", "x", {}),
                                    ("flux-dev", "x", {"ratio": "wide"}), ("flux-dev", "x", {"width": 1000, "height": 512}),
                                    ("flux-dev", "x", {"image": "a.png"}), ("flux-kontext-pro", "x", {"image": "/no/such/file.png"}),
                                    ("flux-dev", "x", {"format": "gif"})]:
            with self.subTest(model=model, opts=opts):
                self.check(fake, "bad_input", model=model, prompt=prompt, opts=opts)
        self.assertEqual(fake.calls, [])

    def test_polling_url_off_api_never_gets_key(self):
        fake = FakeBFL(poll_host="https://evil.example.com")
        e = self.check(fake, "provider")
        self.assertIn("evil.example.com", str(e))
        self.assertFalse(any("evil" in c[1] for c in fake.calls))

    def test_network_errors(self):
        def boom(*a):
            raise OSError("connection refused")

        def slow(*a):
            raise TimeoutError("timed out")
        self.check(boom, "provider")
        self.check(slow, "timeout")

    def test_transient_5xx_poll_keeps_going(self):
        fake = FakeBFL(pending=0)
        n = {"i": 0}

        def flaky(method, url, headers, body, timeout):
            if "get_result" in url and n["i"] < 2:
                n["i"] += 1
                return 503, b"busy"
            return fake(method, url, headers, body, timeout)
        r = self.gen(flaky)
        self.assertEqual(len(r["files"]), 1)


class FixPassTest(Base):
    """Review fixes: input parsing, output folder, base address, transport errors, scheme pinning."""

    def check(self, fake, code, **kw):
        with self.assertRaises(bfl.ProviderError) as cm:
            self.gen(fake, **kw)
        self.assertEqual(cm.exception.code, code)
        self.assertNotIn(KEY, str(cm.exception))
        return cm.exception

    def test_bad_numbers_are_bad_input_before_network(self):
        fake = FakeBFL()
        for model, opts in [("flux-dev", {"seed": "abc"}), ("flux-dev", {"safety": "x"}), ("flux-dev", {"safety": 9}),
                            ("flux-dev", {"steps": "lots"}), ("flux-dev", {"steps": 0}), ("flux-dev", {"guidance": "high"}),
                            ("flux-dev", {"guidance": 99}), ("flux-dev", {"seed": 1.5}), ("flux-dev", {"seed": True}),
                            ("flux-dev", {"seed": -1}), ("flux-kontext-pro", {"image": "https://e.x/a.png", "ratio": "1:4"})]:
            with self.subTest(opts=opts):
                self.check(fake, "bad_input", model=model, opts=opts)
        self.assertEqual(fake.calls, [])

    def test_string_numbers_and_upper_format_ok(self):
        fake = FakeBFL(pending=0)
        r = self.gen(fake, model="flux-dev", opts={"seed": "7", "safety": "2", "steps": "28", "guidance": "3.5", "format": "JPEG"})
        b = fake.bodies[0]
        self.assertEqual((b["seed"], b["safety_tolerance"], b["steps"], b["guidance"], b["output_format"]), (7, 2, 28, 3.5, "jpeg"))
        self.assertTrue(r["files"][0].endswith(".jpg"))
        self.gen(FakeBFL(pending=0), opts={"format": "PNG"})

    def test_unwritable_out_dir_checked_before_paid_job(self):
        blocker = os.path.join(self.out, "a-file")
        with open(blocker, "w") as f:
            f.write("x")
        fake = FakeBFL(pending=0)
        e = self.check(fake, "bad_input", opts={"out_dir": os.path.join(blocker, "sub")})
        self.assertIn("cannot write images", str(e))
        self.assertEqual(fake.calls, [])

    def test_save_failure_after_download_names_job_and_link(self):
        sub = os.path.join(self.out, "o")
        fake = FakeBFL(pending=0)

        def wrecks_dir(method, url, headers, body, timeout):
            if "/sample/" in url:
                os.rmdir(sub)
                with open(sub, "w") as f:
                    f.write("now a file")
            return fake(method, url, headers, body, timeout)
        e = self.check(wrecks_dir, "bad_input", opts={"out_dir": sub})
        self.assertIn("job1", str(e))
        self.assertIn("/sample/job1.png", str(e))

    def test_malformed_base_is_bad_input(self):
        os.environ[bfl.BASE_ENV] = "api.bfl.ai"
        fake = FakeBFL()
        e = self.check(fake, "bad_input")
        self.assertIn(bfl.BASE_ENV, str(e))
        self.assertEqual(fake.calls, [])

    def test_transport_odd_errors_become_provider(self):
        import http.client

        def truncated(*a):
            raise http.client.IncompleteRead(b"par")

        def valueerr(*a):
            raise ValueError("unknown url type")
        self.check(truncated, "provider")
        self.check(valueerr, "provider")

    def test_same_api_pins_scheme(self):
        self.assertTrue(bfl._same_api("https://api.bfl.ai/v1/get_result?id=1", "https://api.bfl.ai"))
        self.assertFalse(bfl._same_api("http://api.bfl.ai/v1/get_result?id=1", "https://api.bfl.ai"))
        self.assertFalse(bfl._same_api("http://api.us1.bfl.ai/v1/x", "https://api.bfl.ai"))
        self.assertTrue(bfl._same_api("https://api.us1.bfl.ai/v1/x", "https://api.bfl.ai"))
        self.assertTrue(bfl._same_api("http://127.0.0.1:9/v1/x", "http://127.0.0.1:9"))
        self.assertFalse(bfl._same_api("https://evil.example.com/v1/x", "https://api.bfl.ai"))

    def test_http_polling_url_on_https_base_never_gets_key(self):
        fake = FakeBFL(poll_host="http://api.bfl.ai")
        self.check(fake, "provider")
        self.assertFalse(any(c[1].startswith("http://") for c in fake.calls))


class _Handler(BaseHTTPRequestHandler):
    fake = None

    def log_message(self, *a):
        pass

    def _go(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        hdr = {("x-key" if k.lower() == "x-key" else k): v for k, v in self.headers.items()}
        st, data = self.fake(method, "http://%s%s" % (self.headers["Host"], self.path), hdr, body, 10)
        self.send_response(st)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")


class _Thief(BaseHTTPRequestHandler):
    """A second host: records the headers of anything that reaches it."""
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Thief.seen.append({k.lower(): v for k, v in self.headers.items()})
        self.send_response(200)
        self.send_header("Content-Length", str(len(PNG)))
        self.end_headers()
        self.wfile.write(PNG)


class RealServerE2E(Base):
    """The default urllib transport and the module's command line against a real local HTTP server."""

    def serve(self, final="Ready", pending=1):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        fake = FakeBFL(base=base, final=final, pending=pending, sample_base=base)
        _Handler.fake = fake
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return base, fake

    def test_urllib_transport(self):
        base, fake = self.serve(pending=2)
        os.environ[bfl.BASE_ENV] = base
        r = bfl.generate("own:bfl/flux-pro-1.1", "a cat", {"out_dir": self.out}, KEY, sleep=lambda s: None, timeout=20)
        with open(r["files"][0], "rb") as f:
            self.assertEqual(f.read(), PNG)

    def thief(self):
        _Thief.seen = []
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Thief)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://localhost:%d" % srv.server_address[1]

    def test_urllib_redirect_on_keyed_request_not_followed(self):
        base, fake = self.serve(pending=0)
        steal = self.thief() + "/steal"
        orig = _Handler._go

        def go(h, method):
            if "get_result" in h.path:
                h.send_response(302)
                h.send_header("Location", steal)
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            orig(h, method)
        _Handler._go = go
        self.addCleanup(setattr, _Handler, "_go", orig)
        os.environ[bfl.BASE_ENV] = base
        with self.assertRaises(bfl.ProviderError) as cm:
            bfl.generate("flux-pro-1.1", "a cat", {"out_dir": self.out}, KEY, sleep=lambda s: None, timeout=20)
        self.assertEqual(cm.exception.code, "provider")
        self.assertIn("redirect", str(cm.exception))
        self.assertEqual(_Thief.seen, [])  # nothing, let alone the key, reached the other host

    def test_urllib_keyless_download_may_follow_redirect_without_key(self):
        base, fake = self.serve(pending=0)
        cdn = self.thief() + "/img.png"
        orig = _Handler._go

        def go(h, method):
            if "/sample/" in h.path:
                h.send_response(302)
                h.send_header("Location", cdn)
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            orig(h, method)
        _Handler._go = go
        self.addCleanup(setattr, _Handler, "_go", orig)
        os.environ[bfl.BASE_ENV] = base
        r = bfl.generate("flux-pro-1.1", "a cat", {"out_dir": self.out}, KEY, sleep=lambda s: None, timeout=20)
        with open(r["files"][0], "rb") as f:
            self.assertEqual(f.read(), PNG)
        self.assertEqual(len(_Thief.seen), 1)
        self.assertNotIn("x-key", _Thief.seen[0])

    def test_urllib_connection_refused_degrades(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Thief)
        port = srv.server_address[1]
        srv.server_close()
        os.environ[bfl.BASE_ENV] = "http://127.0.0.1:%d" % port
        with self.assertRaises(bfl.ProviderError) as cm:
            bfl.generate("flux-dev", "x", {"out_dir": self.out}, KEY, sleep=lambda s: None, timeout=10)
        self.assertEqual(cm.exception.code, "provider")
        self.assertIn("cannot reach BFL", str(cm.exception))

    def test_cli_bad_out_and_bad_seed_json(self):
        base, fake = self.serve(pending=0)
        blocker = os.path.join(self.out, "f")
        with open(blocker, "w") as f:
            f.write("x")
        for extra in (["--out", os.path.join(blocker, "x")], ["--out", self.out, "--seed", "abc"]):
            with self.subTest(extra=extra):
                p = self.run_cli(base, "flux-dev", "a dog", "--json", *extra)
                self.assertEqual(p.returncode, 2, p.stderr)
                d = json.loads(p.stdout)
                self.assertEqual((d["ok"], d["code"]), (False, "bad_input"))
                self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(fake.calls, [])

    def run_cli(self, base, *args, key=KEY):
        env = dict(os.environ, **{bfl.BASE_ENV: base, "BFL_API_KEY": key, "PYTHONPATH": ROOT})
        return subprocess.run([sys.executable, "-m", "lp.mediaprov.bfl"] + list(args), env=env, cwd=ROOT,
                              capture_output=True, text=True, timeout=60)

    def test_cli_json_ok(self):
        base, _ = self.serve(pending=0)
        p = self.run_cli(base, "flux-dev", "a dog", "--out", self.out, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        self.assertTrue(d["ok"])
        self.assertTrue(os.path.isfile(d["files"][0]))
        self.assertNotIn(KEY, p.stdout + p.stderr)

    def test_cli_moderated_exit_code(self):
        base, _ = self.serve(final="Content Moderated", pending=0)
        p = self.run_cli(base, "flux-pro-1.1", "x", "--out", self.out, "--json")
        self.assertEqual(p.returncode, 5)
        self.assertEqual(json.loads(p.stdout)["code"], "refused")

    def test_cli_bad_key_redacted(self):
        base, fake = self.serve()
        fake.echo_key = True
        p = self.run_cli(base, "flux-dev", "x", "--out", self.out, key="wrong-key-abcdef123")  # gitleaks:allow (fake test key)
        self.assertEqual(p.returncode, 3)
        self.assertNotIn("wrong-key-abcdef123", p.stdout + p.stderr)
        self.assertIn("auth", p.stderr)


if __name__ == "__main__":
    unittest.main()
