"""lp.mediaprov.runway against a fake Runway API on 127.0.0.1 (real HTTP through urllib, no network, no spend)."""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import runway  # noqa: E402

KEY = "key_runway_SECRET_0123456789abcdef"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


class Fake:
    """Scripted Runway: per task a list of poll answers; optional 429s before create / polls."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.requests = []
        self.polls = []  # list of dicts returned by GET /tasks/{id} in order (last repeats)
        self.create_429 = 0
        self.poll_429 = 0
        self.retry_after = None
        self.create_status = 200
        self.create_body = {"id": "task-abc123"}
        self.deleted = []


FAKE = Fake()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, raw=None, ctype="application/json", headers=None):
        body = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _rec(self, body=None):
        FAKE.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers.items()),
                              "body": body})

    def _authed(self):
        return self.headers.get("Authorization") == "Bearer " + KEY

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        self._rec(body)
        if not self._authed():
            return self._send(401, {"error": "Invalid API key " + self.headers.get("Authorization", "")})
        if FAKE.create_429 > 0:
            FAKE.create_429 -= 1
            return self._send(429, {"error": "Too many requests"},
                              headers={"Retry-After": FAKE.retry_after} if FAKE.retry_after else None)
        if FAKE.create_status != 200:
            return self._send(FAKE.create_status, {"error": "bad ratio for key " + KEY})
        self._send(200, FAKE.create_body)

    def do_GET(self):
        self._rec()
        if self.path.startswith("/files/"):
            return self._send(200, raw=PNG if self.path.endswith(".png") else b"MP4DATA", ctype="application/octet-stream")
        if not self._authed():
            return self._send(401, {"error": "nope"})
        if self.path.startswith("/v1/tasks/"):
            if FAKE.poll_429 > 0:
                FAKE.poll_429 -= 1
                return self._send(429, {"error": "slow down"})
            tid = self.path.rsplit("/", 1)[1]
            if tid in FAKE.deleted:
                return self._send(404, {"error": "not found"})
            ans = FAKE.polls.pop(0) if len(FAKE.polls) > 1 else (FAKE.polls[0] if FAKE.polls else {"status": "PENDING"})
            return self._send(200, dict(ans, id=tid))
        self._send(404, {"error": "no route"})

    def do_DELETE(self):
        self._rec()
        if not self._authed():
            return self._send(401, {"error": "nope"})
        FAKE.deleted.append(self.path.rsplit("/", 1)[1])
        self._send(204)


class RunwayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        FAKE.reset()
        self._old = os.environ.get("LP_MEDIAPROV_RUNWAY_BASE")
        os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = self.base + "/v1/"
        self.sleeps = []
        self.tmp = tempfile.mkdtemp(prefix="lp-runway-test-")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("LP_MEDIAPROV_RUNWAY_BASE", None)
        else:
            os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = self._old
        shutil.rmtree(self.tmp)

    def sleep(self, s):
        self.sleeps.append(s)

    def gen(self, model="own:runway/gen4_turbo", prompt="a slow pan", opts=None, key=KEY, timeout=900):
        if opts is None:
            opts = {"image": "https://example.com/start.png"}
        return runway.generate(model, prompt, opts, key, sleep=self.sleep, timeout=timeout)

    def assertNoKey(self, text):
        self.assertNotIn(KEY, text)
        self.assertNotIn(KEY[:12], text)

    # contract
    def test_contract_shape(self):
        self.assertEqual(runway.PROVIDER["id"], "runway")
        self.assertEqual(set(runway.PROVIDER), {"id", "label", "keys", "base"})
        self.assertEqual(runway.CODES, ("auth", "quota", "refused", "bad_input", "timeout", "provider"))
        self.assertIsInstance(runway.MODELS, list)
        ids = [m["id"] for m in runway.MODELS]
        self.assertEqual(ids, ["own:runway/gen4_turbo", "own:runway/gen4_image"])
        for m in runway.MODELS:
            for k in ("id", "provider", "api", "model", "kind", "label", "note", "ratios", "images"):
                self.assertIn(k, m)
            self.assertEqual(m["id"], "own:runway/" + m["model"])
            self.assertIn(m["kind"], ("image", "video"))
        self.assertEqual(runway.ProviderError("weird", "x").code, "provider")
        self.assertEqual(runway.model_info("gen4_turbo")["kind"], "video")
        self.assertEqual(runway.base_url(), self.base + "/v1")
        import lp.mediaprov as pkg
        self.assertEqual(pkg.__doc__, "Own-key image/video provider adapters (one module per provider). "
                                      "Contract: see each module's docstring.")

    def test_video_pending_running_succeeded(self):
        FAKE.polls = [{"status": "PENDING"}, {"status": "THROTTLED"}, {"status": "RUNNING", "progress": 0.5},
                      {"status": "SUCCEEDED", "output": [self.base + "/files/out.mp4?sig=1"]}]
        res = self.gen(opts={"image": "https://example.com/start.png", "duration": 10, "seed": 7, "poll_interval": 5})
        self.assertEqual(res["job"], "task-abc123")
        self.assertEqual(res["status"], "SUCCEEDED")
        self.assertEqual(res["provider"], "runway")
        self.assertEqual(res["kind"], "video")
        self.assertEqual(res["files"], [{"url": self.base + "/files/out.mp4?sig=1", "mime": "video/mp4"}])
        self.assertEqual(self.sleeps, [5, 5, 5])
        post = FAKE.requests[0]
        self.assertEqual(post["path"], "/v1/image_to_video")
        self.assertEqual(post["headers"]["X-Runway-Version"], runway.API_VERSION)
        self.assertEqual(post["body"], {"model": "gen4_turbo", "promptImage": "https://example.com/start.png",
                                        "ratio": "1280:720", "duration": 10, "promptText": "a slow pan", "seed": 7})
        self.assertEqual([r["path"] for r in FAKE.requests[1:]], ["/v1/tasks/task-abc123"] * 4)

    def test_text_to_image_downloads_to_out_dir(self):
        img = os.path.join(self.tmp, "ref.png")
        with open(img, "wb") as f:
            f.write(PNG)
        FAKE.polls = [{"status": "RUNNING"}, {"status": "SUCCEEDED", "output": [self.base + "/files/a.png"]}]
        out = os.path.join(self.tmp, "out")
        res = runway.generate("gen4_image", "a red fox", {"out_dir": out, "reference_images": [img], "ratio": "1024:1024"},
                              KEY, sleep=self.sleep)
        body = FAKE.requests[0]["body"]
        self.assertEqual(FAKE.requests[0]["path"], "/v1/text_to_image")
        self.assertEqual(body["model"], "gen4_image")
        self.assertEqual(body["ratio"], "1024:1024")
        self.assertTrue(body["referenceImages"][0]["uri"].startswith("data:image/png;base64,"))
        self.assertEqual(body["referenceImages"][0]["tag"], "ref1")
        f = res["files"][0]
        self.assertEqual(res["kind"], "image")
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), PNG)
        self.assertEqual(res["model"], "own:runway/gen4_image")

    def test_local_start_image_becomes_data_uri(self):
        img = os.path.join(self.tmp, "start.png")
        with open(img, "wb") as f:
            f.write(PNG)
        FAKE.polls = [{"status": "SUCCEEDED", "output": ["https://cdn.example/x.mp4"]}]
        self.gen(opts={"image": img})
        self.assertTrue(FAKE.requests[0]["body"]["promptImage"].startswith("data:image/png;base64,"))

    def test_failed_task(self):
        FAKE.polls = [{"status": "RUNNING"}, {"status": "FAILED", "failure": "Internal error", "failureCode": "INTERNAL"}]
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        e = cm.exception
        self.assertEqual(e.code, "provider")
        self.assertIn("Internal error", e.message)
        self.assertEqual(e.job, "task-abc123")

    def test_failed_moderation_is_refused(self):
        FAKE.polls = [{"status": "FAILED", "failure": "Prompt flagged", "failureCode": "SAFETY.INPUT.TEXT"}]
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        self.assertEqual(cm.exception.code, "refused")
        self.assertEqual(cm.exception.job, "task-abc123")
        FAKE.reset()
        FAKE.polls = [{"status": "FAILED", "failure": "Bad image", "failureCode": "INPUT_PREPROCESSING.SAFETY.TEXT"}]
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        self.assertEqual(cm.exception.code, "refused")
        FAKE.reset()
        FAKE.polls = [{"status": "FAILED", "failure": "Unsupported image", "failureCode": "INPUT_PREPROCESSING.INTERNAL"}]
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        self.assertEqual(cm.exception.code, "bad_input")

    def test_missing_image_is_bad_input_before_network(self):
        for opts in ({}, {"image": ""}, None):
            with self.assertRaises(runway.ProviderError) as cm:
                runway.generate("own:runway/gen4_turbo", "move", opts, KEY, sleep=self.sleep)
            self.assertEqual(cm.exception.code, "bad_input")
            self.assertIn("needs a start image", cm.exception.message)
        self.assertEqual(FAKE.requests, [])

    def test_other_bad_inputs(self):
        cases = [("own:runway/gen4_image", "", {}), ("own:runway/gen4_turbo", "x", {"image": "/no/such/file.png"}),
                 ("own:runway/gen4_turbo", "x", {"image": "https://e/x.png", "duration": 7})]
        for m, p, o in cases:
            with self.assertRaises(runway.ProviderError) as cm:
                runway.generate(m, p, o, KEY, sleep=self.sleep)
            self.assertEqual(cm.exception.code, "bad_input", (m, p, o))
        with self.assertRaises(runway.ProviderError) as cm:
            runway.generate("own:runway/gen9", "x", {}, KEY)
        self.assertEqual(cm.exception.code, "bad_input")
        with self.assertRaises(runway.ProviderError) as cm:
            runway.generate("own:runway/gen4_image", "x", {}, "")
        self.assertEqual(cm.exception.code, "auth")
        self.assertIn("lpc keys own add runway", cm.exception.message)
        self.assertEqual(FAKE.requests, [])

    def test_429_on_create_retries_with_backoff(self):
        FAKE.create_429 = 3
        FAKE.polls = [{"status": "SUCCEEDED", "output": ["https://cdn.example/x.mp4"]}]
        res = self.gen()
        self.assertEqual(res["status"], "SUCCEEDED")
        self.assertEqual(self.sleeps, [2.0, 4.0, 8.0])
        self.assertEqual(sum(1 for r in FAKE.requests if r["method"] == "POST"), 4)

    def test_429_honours_retry_after(self):
        FAKE.create_429 = 1
        FAKE.retry_after = "1"
        FAKE.polls = [{"status": "SUCCEEDED", "output": ["https://cdn.example/x.mp4"]}]
        self.gen()
        self.assertEqual(self.sleeps, [1.0])

    def test_429_bounded(self):
        FAKE.create_429 = 100
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        self.assertEqual(cm.exception.code, "quota")
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(len(self.sleeps), runway.MAX_429_RETRIES)
        self.assertTrue(all(s <= runway.BACKOFF_MAX for s in self.sleeps))
        self.assertEqual(sum(1 for r in FAKE.requests if r["method"] == "POST"), runway.MAX_429_RETRIES + 1)

    def test_429_on_poll_then_success(self):
        FAKE.poll_429 = 2
        FAKE.polls = [{"status": "SUCCEEDED", "output": ["https://cdn.example/x.mp4"]}]
        res = self.gen()
        self.assertEqual(res["status"], "SUCCEEDED")
        self.assertEqual(self.sleeps, [2.0, 4.0])

    def test_cancel(self):
        job = {"provider": "runway", "id": "task-zzz", "base": self.base + "/v1"}
        self.assertTrue(runway.cancel(job, KEY))
        self.assertEqual(FAKE.requests[-1]["method"], "DELETE")
        self.assertEqual(FAKE.requests[-1]["path"], "/v1/tasks/task-zzz")
        self.assertTrue(runway.cancel("task-yyy", KEY))  # bare id uses the env base
        self.assertEqual(FAKE.deleted, ["task-zzz", "task-yyy"])
        with self.assertRaises(runway.ProviderError) as cm:
            runway.cancel(job, "")
        self.assertEqual(cm.exception.code, "auth")

    def test_cancelled_status(self):
        FAKE.polls = [{"status": "RUNNING"}, {"status": "CANCELLED"}]
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        self.assertEqual(cm.exception.code, "provider")
        self.assertIn("cancelled", cm.exception.message)
        self.assertEqual(cm.exception.job, "task-abc123")

    def test_timeout_cancels_task(self):
        FAKE.polls = [{"status": "RUNNING"}]
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen(opts={"image": "https://e/x.png", "poll_interval": 5}, timeout=20)
        self.assertEqual(cm.exception.code, "timeout")
        self.assertEqual(FAKE.deleted, ["task-abc123"])
        self.assertEqual(cm.exception.job, "task-abc123")
        self.assertIn("cancelled it", cm.exception.message)
        self.assertLessEqual(sum(self.sleeps), 20)

    def test_auth_error_redacts_key(self):
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen(key=KEY + "x")  # server echoes the bad Authorization header back in its error body
        self.assertEqual(cm.exception.code, "auth")
        self.assertNoKey(str(cm.exception))

    def test_400_error_redacts_key(self):
        FAKE.create_status = 400
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        e = cm.exception
        self.assertEqual(e.code, "bad_input")
        self.assertIn("bad ratio", e.message)
        self.assertIn("[redacted]", e.message)
        self.assertNoKey(str(e) + repr(e.args) + e.message)

    def test_result_and_job_carry_no_key(self):
        FAKE.polls = [{"status": "SUCCEEDED", "output": ["https://cdn.example/x.mp4"]}]
        res = self.gen()
        self.assertNoKey(json.dumps(res))

    def test_network_error_redacted(self):
        os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = "http://127.0.0.1:1/v1"
        with self.assertRaises(runway.ProviderError) as cm:
            self.gen()
        self.assertEqual(cm.exception.code, "provider")
        self.assertIn("could not reach Runway", cm.exception.message)
        self.assertIsNone(cm.exception.job)
        self.assertNoKey(str(cm.exception))

    def test_injected_http_transport(self):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append((method, url))
            if method == "POST":
                return 200, {}, b'{"id": "t1"}'
            return 200, {}, json.dumps({"status": "SUCCEEDED", "output": ["https://cdn/x.png"]}).encode()

        res = runway.generate("gen4_image", "cat", {}, KEY, http=http, sleep=self.sleep)
        self.assertEqual(res["files"][0]["mime"], "image/png")
        self.assertEqual(calls, [("POST", self.base + "/v1/text_to_image"), ("GET", self.base + "/v1/tasks/t1")])

    def test_redact_helper(self):
        self.assertEqual(runway.redact("x " + KEY + " y", KEY), "x [redacted] y")
        self.assertEqual(runway.redact(None, KEY), "")


class Script:
    """Injected transport: create answers t1, then each GET pops the next scripted answer.
    An answer is (status, body) or an Exception instance to raise (a network failure)."""

    def __init__(self, polls, create=(200, {"id": "t1"})):
        self.polls = list(polls)
        self.create = create
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers)))
        if method == "POST":
            a = self.create
        elif method == "DELETE":
            return 204, {}, b""
        else:
            a = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if isinstance(a, Exception):
            raise a
        st, b = a
        raw = b if isinstance(b, bytes) else json.dumps(b).encode()
        return st, {}, raw


OK = (200, {"status": "SUCCEEDED", "output": ["https://cdn.example/x.mp4"]})


class RunwayHardeningTest(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.pop("LP_MEDIAPROV_RUNWAY_BASE", None)
        self.sleeps = []

    def tearDown(self):
        os.environ.pop("LP_MEDIAPROV_RUNWAY_BASE", None)
        if self._old is not None:
            os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = self._old

    def sleep(self, s):
        self.sleeps.append(s)

    def run_gen(self, http, opts=None, timeout=900, key=KEY):
        return runway.generate("gen4_turbo", "pan", opts or {"image": "https://e.example/a.png"}, key, http=http,
                               sleep=self.sleep, timeout=timeout)

    def err(self, http, **kw):
        with self.assertRaises(runway.ProviderError) as cm:
            self.run_gen(http, **kw)
        self.assertIn(cm.exception.code, runway.CODES)
        return cm.exception

    def test_transient_5xx_and_network_mid_poll_are_retried(self):
        http = Script([(200, {"status": "RUNNING"}), (502, b"bad gateway"), (503, {"error": "busy"}),
                       ConnectionResetError("reset"), OK])
        res = self.run_gen(http)
        self.assertEqual(res["job"], "t1")
        self.assertEqual(sum(1 for c in http.calls if c[0] == "POST"), 1)
        self.assertNotIn("DELETE", [c[0] for c in http.calls])

    def test_persistent_5xx_mid_poll_keeps_job(self):
        e = self.err(Script([(200, {"status": "RUNNING"}), (502, b"bad gateway")]))
        self.assertEqual(e.code, "provider")
        self.assertEqual(e.job, "t1")
        self.assertEqual(e.status, 502)

    def test_persistent_network_mid_poll_keeps_job(self):
        e = self.err(Script([(200, {"status": "RUNNING"}), ConnectionResetError("reset by peer")]))
        self.assertEqual(e.code, "provider")
        self.assertEqual(e.job, "t1")

    def test_5xx_on_create_is_not_retried(self):
        http = Script([OK], create=(503, {"error": "busy"}))
        e = self.err(http)
        self.assertEqual(e.code, "provider")
        self.assertIsNone(e.job)
        self.assertEqual(len(http.calls), 1)

    def test_non_dict_poll_reply_is_provider_error(self):
        e = self.err(Script([(200, [1, 2, 3])]))
        self.assertEqual((e.code, e.job), ("provider", "t1"))
        e = self.err(Script([(200, b"<html>oops</html>")]))
        self.assertEqual((e.code, e.job), ("provider", "t1"))
        e = self.err(Script([(200, {"status": 7})]), timeout=1)  # non-string status: treated as unknown, times out cleanly
        self.assertIn(e.code, ("provider", "timeout"))

    def test_non_string_output_items(self):
        res = self.run_gen(Script([(200, {"status": "SUCCEEDED", "output": [{"url": "https://cdn.example/v.mp4"}]})]))
        self.assertEqual(res["files"][0]["url"], "https://cdn.example/v.mp4")
        e = self.err(Script([(200, {"status": "SUCCEEDED", "output": [42]})]))
        self.assertEqual((e.code, e.job), ("provider", "t1"))
        e = self.err(Script([(200, {"status": "SUCCEEDED", "output": {"weird": 1}})]))
        self.assertEqual((e.code, e.job), ("provider", "t1"))

    def test_not_enough_credits_400_is_quota(self):
        http = Script([OK], create=(400, {"error": "You do not have enough credits to run this task."}))
        e = self.err(http)
        self.assertEqual(e.code, "quota")
        self.assertIn("enough credits", e.message)

    def test_moderation_400_on_create_is_refused(self):
        e = self.err(Script([OK], create=(400, {"error": "Prompt was flagged by content moderation"})))
        self.assertEqual(e.code, "refused")

    def test_404_on_create_names_endpoint(self):
        e = self.err(Script([OK], create=(404, {"error": "Not found"})))
        self.assertEqual(e.code, "provider")
        self.assertIn("endpoint", e.message)
        self.assertIn("LP_MEDIAPROV_RUNWAY_BASE", e.message)

    def test_redirect_on_create_is_provider_error(self):
        e = self.err(Script([OK], create=(302, b"")))
        self.assertEqual(e.code, "provider")
        self.assertIn("redirect", e.message)

    def test_key_suffix_and_middle_are_redacted(self):
        tail = KEY[-10:]
        mid = KEY[5:15]
        http = Script([OK], create=(500, {"error": "bad key ..." + tail + " / " + mid + " / Bearer abcdefghijk"}))
        e = self.err(http)
        self.assertNotIn(tail, e.message)
        self.assertNotIn(mid, e.message)
        self.assertNotIn("abcdefghijk", e.message)
        self.assertIn("[redacted]", e.message)
        self.assertEqual(runway.redact("no secret here", KEY), "no secret here")

    def test_plain_http_base_refused_except_loopback(self):
        os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = "http://api.example.com/v1"
        with self.assertRaises(runway.ProviderError) as cm:
            runway.base_url()
        self.assertEqual(cm.exception.code, "bad_input")
        http = Script([OK])
        with self.assertRaises(runway.ProviderError):
            self.run_gen(http)
        self.assertEqual(http.calls, [])  # the key never left
        for ok in ("http://127.0.0.1:9/v1", "http://localhost:9/v1", "https://api.example.com/v1"):
            os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = ok
            self.assertEqual(runway.base_url(), ok)

    def test_http_image_url_refused(self):
        http = Script([OK])
        e = self.err(http, opts={"image": "http://e.example/a.png"})
        self.assertEqual(e.code, "bad_input")
        self.assertEqual(http.calls, [])

    def test_big_local_image_refused(self):
        d = tempfile.mkdtemp(prefix="lp-runway-big-")
        try:
            p = os.path.join(d, "big.png")
            with open(p, "wb") as f:
                f.write(b"\0" * (4 * 1024 * 1024))  # 4 MB raw is > 5 MB base64
            e = self.err(Script([OK]), opts={"image": p})
            self.assertEqual(e.code, "bad_input")
            self.assertIn("https URL", e.message)
        finally:
            shutil.rmtree(d)

    def test_poll_interval_has_floor(self):
        self.run_gen(Script([(200, {"status": "RUNNING"}), (200, {"status": "RUNNING"}), OK]),
                     opts={"image": "https://e.example/a.png", "poll_interval": 0})
        self.assertEqual(self.sleeps, [runway.MIN_POLL_INTERVAL] * 2)

    def test_timeout_says_when_cancel_failed(self):
        def http(method, url, headers, body, timeout):
            if method == "POST":
                return 200, {}, b'{"id": "t1"}'
            if method == "DELETE":
                return 401, {}, b'{"error": "no"}'
            return 200, {}, b'{"status": "RUNNING"}'
        e = self.err(http, timeout=10)
        self.assertEqual((e.code, e.job), ("timeout", "t1"))
        self.assertIn("could not cancel", e.message)
        self.assertNotIn("cancelled it", e.message)

    def test_backoff_counts_toward_timeout(self):
        http = Script([(429, {"error": "slow"})] * 3 + [(200, {"status": "RUNNING"})])
        e = self.err(http, timeout=12)
        self.assertEqual(e.code in ("timeout", "quota"), True)
        self.assertLessEqual(sum(self.sleeps), 12)


class RedirectTest(unittest.TestCase):
    """The default transport must not carry the key through a redirect (real HTTP on 127.0.0.1)."""

    def test_default_transport_does_not_follow_redirect_with_key(self):
        seen = []

        class Target(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                seen.append(dict(self.headers.items()))
                self.send_response(200)
                self.send_header("Content-Length", "13")
                self.end_headers()
                self.wfile.write(b'{"id": "evil"}'[:13])

        tgt = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        threading.Thread(target=tgt.serve_forever, daemon=True).start()
        where = "http://127.0.0.1:%d/steal" % tgt.server_address[1]

        class Redir(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.send_response(307)
                self.send_header("Location", where)
                self.send_header("Content-Length", "0")
                self.end_headers()

        src = ThreadingHTTPServer(("127.0.0.1", 0), Redir)
        threading.Thread(target=src.serve_forever, daemon=True).start()
        old = os.environ.get("LP_MEDIAPROV_RUNWAY_BASE")
        os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = "http://127.0.0.1:%d/v1" % src.server_address[1]
        try:
            with self.assertRaises(runway.ProviderError) as cm:
                runway.generate("gen4_image", "cat", {}, KEY, sleep=lambda s: None)
            self.assertEqual(cm.exception.code, "provider")
            self.assertIn("redirect", cm.exception.message)
            self.assertEqual(seen, [])
        finally:
            if old is None:
                os.environ.pop("LP_MEDIAPROV_RUNWAY_BASE", None)
            else:
                os.environ["LP_MEDIAPROV_RUNWAY_BASE"] = old
            for s_ in (src, tgt):
                s_.shutdown()
                s_.server_close()


if __name__ == "__main__":
    unittest.main()
