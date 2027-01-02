"""lp/mediaprov/ark.py (BytePlus ModelArk: Seedream images, Seedance video) against tests/fakes/fake_media_ark.py on
127.0.0.1. No network, no real key, no paid call. Includes an end-to-end run of the real `python -m lp.mediaprov.ark`."""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import ark, contract  # noqa: E402
from tests.fakes.fake_media_ark import FakeArk, KEY, PNG, MP4  # noqa: E402

IMG = "own:ark/seedream-4-0-250828"
VID = "own:ark/seedance-1-0-pro-250528"


class _Base(unittest.TestCase):
    def setUp(self):
        self.fa = FakeArk().__enter__()
        self.tmp = tempfile.mkdtemp(prefix="lp-ark-test-")
        self._env = {k: os.environ.get(k) for k in ("LP_MEDIAPROV_ARK_BASE", "ARK_API_KEY")}
        os.environ["LP_MEDIAPROV_ARK_BASE"] = self.fa.base
        os.environ.pop("ARK_API_KEY", None)
        self.sleeps = []

    def tearDown(self):
        self.fa.__exit__()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def gen(self, model, prompt, opts=None, key=KEY, **kw):
        kw.setdefault("sleep", self.sleeps.append)
        return ark.generate(model, prompt, opts or {}, key=key, **kw)

    def err(self, model, prompt, opts=None, key=KEY, **kw):
        with self.assertRaises(ark.ProviderError) as cm:
            self.gen(model, prompt, opts, key=key, **kw)
        e = cm.exception
        self.assertIn(e.code, contract.CODES)
        self.assertNotIn(KEY, json.dumps(e.to_dict()))
        self.assertNotIn(KEY, str(e))
        return e


class Catalog(unittest.TestCase):
    def test_provider_and_models(self):
        self.assertEqual(ark.PROVIDER["id"], "ark")
        self.assertEqual(ark.PROVIDER["keys"], ("ARK_API_KEY",))
        self.assertTrue(ark.PROVIDER["base"].startswith("https://"))
        kinds = {m["kind"] for m in ark.MODELS.values()}
        self.assertEqual(kinds, {"image", "video"})
        for mid, m in ark.MODELS.items():
            self.assertTrue(mid.startswith("own:ark/"))
            self.assertEqual(mid.split("/", 1)[1], m["name"])
            json.dumps(m)

    def test_resolve_short_names(self):
        self.assertEqual(ark.resolve_model("seedream-4-0-250828"), IMG)
        self.assertEqual(ark.resolve_model("ark/seedream-4-0-250828"), IMG)
        with self.assertRaises(ark.ProviderError) as cm:
            ark.resolve_model("own:ark/nope")
        self.assertEqual(cm.exception.code, "not_found")
        self.assertEqual(cm.exception.exit_code, 6)


class OptionChecks(_Base):
    """Every bad option is refused before any request reaches ModelArk."""

    def assert_refused(self, model, prompt, opts, code="bad_input"):
        e = self.err(model, prompt, opts)
        self.assertEqual(e.code, code, e.message)
        self.assertEqual(self.fa.requests, [], "a request went out for a bad option")
        return e

    def test_image_sizes(self):
        self.assert_refused(IMG, "cat", {"size": "100x100"})
        self.assert_refused(IMG, "cat", {"size": "5000x5000"})
        self.assert_refused(IMG, "cat", {"size": "8K"})
        self.assert_refused(IMG, "cat", {"size": "4096x200"})          # aspect past 16:1
        self.assert_refused("own:ark/seedream-3-0-t2i-250415", "cat", {"size": "2560x1440"})
        self.assert_refused("own:ark/seededit-3-0-i2i-250628", "cat", {"size": "1024x1024", "image": "https://x.y/a.png"})
        self.assert_refused(IMG, "cat", {"size": "2K", "ratio": "16:9"})
        self.assert_refused(IMG, "cat", {"ratio": "7:5"})

    def test_image_counts_and_misc(self):
        self.assert_refused(IMG, "cat", {"n": 16})
        self.assert_refused(IMG, "cat", {"n": 0})
        self.assert_refused(IMG, "cat", {"n": 2.5})
        self.assert_refused("own:ark/seedream-3-0-t2i-250415", "cat", {"n": 2})
        self.assert_refused(IMG, "cat", {"image": ["https://x.y/%d.png" % i for i in range(11)]})
        self.assert_refused(IMG, "cat", {"image": ["https://x.y/%d.png" % i for i in range(10)], "n": 6})
        self.assert_refused(IMG, "cat", {"guidance_scale": 5})       # seedream 4 has none
        self.assert_refused("own:ark/seedream-3-0-t2i-250415", "cat", {"guidance_scale": 11})
        self.assert_refused(IMG, "cat", {"seed": 2 ** 31})
        self.assert_refused(IMG, "cat", {"seed": True})
        self.assert_refused(IMG, "", {})
        self.assert_refused(IMG, "x" * 4001, {})
        self.assert_refused("own:ark/seedream-3-0-t2i-250415", "cat", {"image": "https://x.y/a.png"})
        self.assert_refused("own:ark/seededit-3-0-i2i-250628", "make it blue", {})
        self.assert_refused(IMG, "cat", {"response_format": "png"})
        self.assert_refused(VID, "cat", {"n": 2, "duration": 99})

    def test_images_must_be_https_or_files(self):
        self.assert_refused(IMG, "cat", {"image": "http://example.com/a.png"})
        self.assert_refused(IMG, "cat", {"image": os.path.join(self.tmp, "missing.png")})
        txt = os.path.join(self.tmp, "a.txt")
        with open(txt, "w") as f:
            f.write("not an image")
        self.assert_refused(IMG, "cat", {"image": txt})
        self.assert_refused(IMG, "cat", {"image": "data:image/png,rawbytes"})

    def test_video_options(self):
        self.assert_refused(VID, "waves", {"duration": 1})
        self.assert_refused(VID, "waves", {"duration": 13})
        self.assert_refused(VID, "waves", {"resolution": "4k"})
        self.assert_refused(VID, "waves", {"ratio": "5:4"})
        self.assert_refused(VID, "waves", {"ratio": "adaptive"})       # adaptive only with an image
        self.assert_refused(VID, "waves", {"camera_fixed": "maybe"})
        self.assert_refused(VID, "waves", {"last_image": "https://x.y/l.png"})
        self.assert_refused("own:ark/seedance-1-0-lite-t2v-250428", "waves", {"image": "https://x.y/a.png"})
        self.assert_refused("own:ark/seedance-1-0-lite-i2v-250428", "waves", {})
        self.assert_refused("own:ark/seedance-1-0-pro-fast-251015", "waves",
                            {"image": "https://x.y/a.png", "last_image": "https://x.y/b.png"})
        self.assert_refused("own:ark/seedance-1-0-lite-i2v-250428", "waves",
                            {"reference_images": ["https://x.y/%d.png" % i for i in range(5)]})
        self.assert_refused(VID, "waves", {"reference_images": ["https://x.y/a.png"]})
        self.assert_refused(VID, "", {})

    def test_prompt_commands_cannot_bypass_checks(self):
        self.assert_refused(VID, "waves --duration 60", {})
        self.assert_refused(VID, "waves --rs 4k", {})

    def test_image_prompt_may_mention_flags(self):
        self.gen(IMG, "a poster that reads --seed and --ratio", {})
        self.assertEqual(self.fa.requests[0]["body"]["prompt"], "a poster that reads --seed and --ratio")

    def test_seedream45_limits(self):
        m45 = "own:ark/seedream-4-5-251128"
        self.assert_refused(m45, "cat", {"size": "1K"})
        self.assert_refused(m45, "cat", {"size": "1280x720"})
        self.assert_refused(m45, "cat", {"size": "2048x1152"})
        self.gen(m45, "cat", {"size": "2560x1440"})
        self.gen(m45, "cat", {"size": "4k"})
        self.gen(m45, "cat", {"ratio": "21:9"})
        self.assertEqual([r["body"]["size"] for r in self.fa.requests], ["2560x1440", "4K", "3024x1296"])

    def test_lite_reference_mode_limits_and_single_first_frame(self):
        lite = "own:ark/seedance-1-0-lite-i2v-250428"
        refs = ["https://x.y/a.png", "https://x.y/b.png"]
        self.assert_refused(lite, "a dancer", {"reference_images": refs, "resolution": "1080p"})
        self.assert_refused(lite, "a dancer", {"reference_images": refs, "ratio": "adaptive"})
        e = self.assert_refused(VID, "waves", {"image": ["https://x.y/a.png", "https://x.y/b.png"]})
        self.assertIn("one first-frame image", e.message)
        self.gen(VID, "waves", {"image": ["https://x.y/a.png"]})
        self.assertEqual(self.fa.requests[0]["body"]["content"][1]["role"], "first_frame")

    def test_kind_mismatch_and_numbers(self):
        self.assert_refused(IMG, "cat", {"duration": 5, "request_timeout": 0})
        self.assert_refused(IMG, "cat", {"poll_every": "nan"})
        e = self.err(VID, "cat", {}, timeout="soon")
        self.assertEqual(e.code, "bad_input")
        self.assertEqual(self.fa.requests, [])

    def test_out_dir_checked_before_paid_call(self):
        blocker = os.path.join(self.tmp, "file")
        with open(blocker, "w") as f:
            f.write("x")
        self.assert_refused(VID, "waves", {"out_dir": os.path.join(blocker, "sub")})
        self.assert_refused(IMG, "cat", {"out_dir": os.path.join(blocker, "sub")})

    def test_no_key(self):
        e = self.err(IMG, "cat", {}, key=None)
        self.assertEqual(e.code, "no_key")
        self.assertEqual(e.exit_code, 9)
        self.assertIn("ARK_API_KEY", e.hint)
        self.assertEqual(self.fa.requests, [])

    def test_base_must_be_https(self):
        for bad in ("http://ark.example.com/api/v3", "ftp://x/api", "https://user:pw@ark.example.com/api/v3"):
            os.environ["LP_MEDIAPROV_ARK_BASE"] = bad
            e = self.err(IMG, "cat", {})
            self.assertEqual(e.code, "bad_input")
        os.environ["LP_MEDIAPROV_ARK_BASE"] = "https://ark.example.com/api/v3/"
        self.assertEqual(ark.base_url(), "https://ark.example.com/api/v3")
        os.environ.pop("LP_MEDIAPROV_ARK_BASE")
        self.assertEqual(ark.base_url(), ark.PROVIDER["base"])
        self.assertEqual(self.fa.requests, [])


class Images(_Base):
    def test_text_to_image_saves_files(self):
        r = self.gen(IMG, "a red fox", {"ratio": "16:9", "seed": 7, "out_dir": self.tmp})
        post = [q for q in self.fa.requests if q["method"] == "POST"][0]
        self.assertEqual(post["path"], "/api/v3/images/generations")
        self.assertTrue(post["auth_ok"])
        b = post["body"]
        self.assertEqual(b["model"], "seedream-4-0-250828")
        self.assertEqual(b["size"], "2560x1440")
        self.assertEqual(b["seed"], 7)
        self.assertIs(b["watermark"], False)
        self.assertEqual(b["sequential_image_generation"], "disabled")
        self.assertEqual(len(r["files"]), 1)
        f = r["files"][0]
        self.assertTrue(f["path"].startswith(self.tmp) and f["path"].endswith(".png"))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), PNG)
        self.assertEqual(f["mime"], "image/png")
        gets = [q for q in self.fa.requests if q["path"].startswith("/files/")]
        self.assertTrue(gets and not any(q["auth"] for q in gets), "the key went to the file download")
        self.assertEqual(r["job"]["usage"]["generated_images"], 1)

    def test_sequential_n_and_refs(self):
        png = os.path.join(self.tmp, "ref.png")
        with open(png, "wb") as fh:
            fh.write(PNG)
        r = self.gen(IMG, "a comic strip", {"n": 3, "size": "1k", "image": [png, "https://x.y/b.jpg"],
                                            "out_dir": self.tmp})
        b = self.fa.requests[0]["body"]
        self.assertEqual(b["size"], "1K")
        self.assertEqual(b["sequential_image_generation"], "auto")
        self.assertEqual(b["sequential_image_generation_options"], {"max_images": 3})
        self.assertEqual(b["image"][0], "data:image/png;base64," + base64.b64encode(PNG).decode())
        self.assertEqual(b["image"][1], "https://x.y/b.jpg")
        self.assertEqual(len(r["files"]), 3)
        self.assertEqual(len({f["path"] for f in r["files"]}), 3)

    def test_seedream3_and_seededit(self):
        self.gen("own:ark/seedream-3-0-t2i-250415", "a cat", {"size": "1024x768", "guidance_scale": 3})
        b = self.fa.requests[-1]["body"]
        self.assertEqual((b["size"], b["guidance_scale"]), ("1024x768", 3.0))
        self.assertNotIn("sequential_image_generation", b)
        self.gen("own:ark/seededit-3-0-i2i-250628", "make it blue", {"image": "https://x.y/a.png"})
        b = self.fa.requests[-1]["body"]
        self.assertEqual((b["size"], b["image"]), ("adaptive", "https://x.y/a.png"))

    def test_b64_answer_without_out_dir(self):
        r = self.gen(IMG, "a cat", {"response_format": "b64_json"})
        self.assertEqual(r["files"][0]["bytes"], PNG)
        res = contract.result_from(r, "ark", IMG, "image", self.tmp)
        self.assertTrue(os.path.isfile(res["files"][0]["path"]))

    def test_url_only_without_out_dir(self):
        r = self.gen(IMG, "a cat", {})
        self.assertTrue(r["files"][0]["url"].startswith(self.fa.root + "/files/"))
        self.assertNotIn("path", r["files"][0])

    def test_item_errors(self):
        self.fa.item_error = {"code": "OutputImageSensitiveContentDetected", "message": "unsafe"}
        e = self.err(IMG, "a cat", {})
        self.assertEqual(e.code, "refused")
        r = self.gen(IMG, "a cat", {"n": 2, "out_dir": self.tmp})
        self.assertEqual(len(r["files"]), 1)
        self.assertEqual(r["job"]["partial_errors"], ["refused"])

    def test_non_https_result_link_refused(self):
        self.fa.file_host = "http://evil.example"
        e = self.err(IMG, "a cat", {"out_dir": self.tmp})
        self.assertEqual(e.code, "provider")
        self.assertIn("https", e.message)

    def test_contract_result(self):
        r = ark.generate_result(IMG, "a cat", {"n": 2}, key=KEY, out_dir=self.tmp, sleep=self.sleeps.append)
        self.assertTrue(r["ok"])
        self.assertEqual((r["provider"], r["model"], r["kind"], r["route"], r["credits"]), ("ark", IMG, "image", "own", 0))
        self.assertEqual(len(r["files"]), 2)
        for f in r["files"]:
            self.assertTrue(os.path.isfile(f["path"]))
            self.assertEqual(f["bytes"], len(PNG))
        self.assertNotIn(KEY, json.dumps(r))


class Errors(_Base):
    def check(self, status, code, want, exit_code):
        self.fa.fail_next("POST", status, code, "message with key " + KEY)
        e = self.err(IMG, "a cat", {})
        self.assertEqual(e.code, want, (status, code, e.message))
        self.assertEqual(e.exit_code, exit_code)
        self.assertEqual(e.status, status)
        self.assertIn("***", e.message)
        return e

    def test_mapping(self):
        self.check(401, "AuthenticationError", "auth", 13)
        self.check(403, "AccountOverdueError", "quota", 7)
        e = self.check(403, "ModelNotOpen", "auth", 13)
        self.assertIn("activate", e.message)
        self.check(429, "RateLimitExceeded.EndpointRPMExceeded", "quota", 7)
        self.check(429, "QuotaExceeded", "quota", 7)
        self.check(400, "InputTextSensitiveContentDetected", "refused", 1)
        self.check(400, "InvalidParameter", "bad_input", 2)
        self.check(404, "InvalidEndpointOrModel.NotFound", "not_found", 6)
        self.check(500, "InternalServiceError", "provider", 1)

    def test_wrong_key(self):
        e = self.err(IMG, "a cat", {}, key="ark-wrong-key-000000000")
        self.assertEqual(e.code, "auth")
        self.assertNotIn("ark-wrong-key-000000000", str(e))

    def test_submit_never_retried(self):
        self.fa.fail_next("POST", 503, "ServiceUnavailable")
        e = self.err(VID, "waves", {})
        self.assertEqual(e.code, "provider")
        self.assertEqual(len(self.fa.paths("POST")), 1)

    def test_redirect_not_followed(self):
        self.fa.redirect_submit = True
        e = self.err(IMG, "a cat", {})
        self.assertEqual(e.code, "provider")
        self.assertIn("redirect", e.message)
        self.assertEqual(len(self.fa.requests), 1)

    def test_not_json(self):
        self.fa.bad_json = True
        self.assertEqual(self.err(IMG, "a cat", {}).code, "provider")

    def test_network_down(self):
        os.environ["LP_MEDIAPROV_ARK_BASE"] = "http://127.0.0.1:9/api/v3"
        e = self.err(IMG, "a cat", {"request_timeout": 2})
        self.assertEqual((e.code, e.exit_code), ("network", 12))

    def test_transport_exception_scrubbed(self):
        def http(method, url, headers, body, timeout):
            raise OSError("boom " + headers["Authorization"])
        e = self.err(IMG, "a cat", {}, http=http)
        self.assertEqual(e.code, "network")


class Video(_Base):
    def test_text_to_video_poll_and_download(self):
        r = self.gen(VID, "waves at dusk", {"duration": 6, "resolution": "1080p", "ratio": "9:16", "seed": 3,
                                            "camera_fixed": True, "out_dir": self.tmp, "poll_every": 2})
        post = [q for q in self.fa.requests if q["method"] == "POST"][0]
        self.assertEqual(post["path"], "/api/v3/contents/generations/tasks")
        c = post["body"]["content"]
        self.assertEqual(post["body"]["model"], "seedance-1-0-pro-250528")
        self.assertEqual(c[0]["type"], "text")
        self.assertEqual(c[0]["text"], "waves at dusk --resolution 1080p --ratio 9:16 --duration 6 --seed 3 "
                                       "--camerafixed true --watermark false")
        self.assertEqual(self.fa.polls, 3)
        self.assertEqual(self.sleeps, [2.0, 2.0, 2.0])
        f = r["files"][0]
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)
        self.assertEqual((f["kind"], f["mime"]), ("video", "video/mp4"))
        j = r["job"]
        self.assertEqual((j["id"], j["status"], j["duration"], j["resolution"]), ("cgt-fake-0001", "succeeded", 6, "1080p"))
        self.assertFalse([q for q in self.fa.requests if q["path"].startswith("/files/") and q["auth"]])
        self.assertTrue(all(q["auth_ok"] for q in self.fa.requests if q["path"].startswith("/api/")))

    def test_image_to_video_frames(self):
        png = os.path.join(self.tmp, "f.png")
        with open(png, "wb") as fh:
            fh.write(PNG)
        self.gen(VID, "", {"image": png, "last_image": "https://x.y/last.png"})
        c = self.fa.requests[0]["body"]["content"]
        self.assertIn("--ratio adaptive", c[0]["text"])
        self.assertEqual(c[1]["role"], "first_frame")
        self.assertTrue(c[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(c[2], {"type": "image_url", "image_url": {"url": "https://x.y/last.png"}, "role": "last_frame"})

    def test_lite_reference_images(self):
        self.gen("own:ark/seedance-1-0-lite-i2v-250428", "a dancer", {"reference_images": ["https://x.y/a.png",
                                                                                            "https://x.y/b.png"]})
        c = self.fa.requests[0]["body"]["content"]
        self.assertEqual([x.get("role") for x in c], [None, "reference_image", "reference_image"])

    def test_failed_task_keeps_job(self):
        self.fa.statuses = ["running", "failed"]
        e = self.err(VID, "waves", {})
        self.assertEqual(e.code, "refused")                # OutputVideoSensitiveContentDetected
        self.assertEqual(e.job, "cgt-fake-0001")
        self.assertEqual(e.job_detail["status"], "failed")
        self.assertEqual(e.to_dict()["job"], "cgt-fake-0001")
        self.fa.fail_error = {"code": "InternalError", "message": "worker crashed"}
        self.fa.polls = 0
        e = self.err(VID, "waves", {})
        self.assertEqual(e.code, "provider")
        self.fa.statuses = ["cancelled"]
        self.fa.polls = 0
        self.assertEqual(self.err(VID, "waves", {}).code, "provider")

    def test_timeout_keeps_job(self):
        self.fa.statuses = ["running"]
        clock = [0.0]

        def sleep(s):
            clock[0] += s
        e = self.err(VID, "waves", {"poll_every": 10}, timeout=35, sleep=sleep, now=lambda: clock[0])
        self.assertEqual((e.code, e.exit_code), ("timeout", 11))
        self.assertEqual(e.job, "cgt-fake-0001")
        self.assertIn("cgt-fake-0001", e.message)
        self.assertEqual(self.fa.polls, 4)

    def test_poll_blips_are_retried(self):
        self.fa.fail_next("GET", 502, "BadGateway", times=2)
        r = self.gen(VID, "waves", {"out_dir": self.tmp})
        self.assertEqual(r["job"]["status"], "succeeded")

    def test_poll_rate_limit_is_retried(self):
        self.fa.fail_next("GET", 429, "RateLimitExceeded.EndpointRPMExceeded", times=3)
        r = self.gen(VID, "waves", {"out_dir": self.tmp})
        self.assertEqual(r["job"]["status"], "succeeded")
        self.assertIn(5.0, self.sleeps)
        self.assertIn(20.0, self.sleeps)

    def test_poll_rate_limit_gives_up_with_job(self):
        self.fa.fail_next("GET", 429, "RateLimitExceeded", times=50)
        e = self.err(VID, "waves", {})
        self.assertEqual((e.code, e.job), ("quota", "cgt-fake-0001"))

    def test_submit_rate_limit_not_retried(self):
        self.fa.fail_next("POST", 429, "RateLimitExceeded")
        self.assertEqual(self.err(VID, "waves", {}).code, "quota")
        self.assertEqual(len([r for r in self.fa.requests if r["method"] == "POST"]), 1)

    def test_poll_auth_failure_keeps_job(self):
        self.fa.fail_next("GET", 401, "AuthenticationError")
        e = self.err(VID, "waves", {})
        self.assertEqual((e.code, e.job), ("auth", "cgt-fake-0001"))

    def test_unknown_status_and_missing_video(self):
        self.fa.statuses = ["weird"]
        self.assertEqual(self.err(VID, "waves", {}).code, "provider")
        self.fa.statuses, self.fa.polls, self.fa.no_video = ["succeeded"], 0, True
        e = self.err(VID, "waves", {})
        self.assertEqual(e.code, "provider")
        self.assertTrue(e.job)

    def test_download_failure_keeps_job(self):
        self.fa.video_url = "http://evil.example/v.mp4"
        e = self.err(VID, "waves", {"out_dir": self.tmp})
        self.assertEqual(e.code, "provider")
        self.assertEqual(e.job, "cgt-fake-0001")
        self.assertEqual(e.job_detail["urls"], ["http://evil.example/v.mp4"])

    def test_contract_result_video(self):
        r = ark.generate_result(VID, "waves", {"duration": 5}, key=KEY, out_dir=self.tmp, sleep=self.sleeps.append)
        self.assertEqual((r["kind"], r["job"], r["files"][0]["kind"]), ("video", "cgt-fake-0001", "video"))
        self.assertEqual(r["job_detail"]["status"], "succeeded")
        self.assertTrue(os.path.isfile(r["files"][0]["path"]))


class Timing(unittest.TestCase):
    """Timeouts and poll pacing, with an injected transport against a non-loopback base (nothing leaves the box)."""

    def setUp(self):
        self._env = os.environ.get("LP_MEDIAPROV_ARK_BASE")
        os.environ["LP_MEDIAPROV_ARK_BASE"] = "https://ark.example.invalid/api/v3"
        self.calls = []

    def tearDown(self):
        if self._env is None:
            os.environ.pop("LP_MEDIAPROV_ARK_BASE", None)
        else:
            os.environ["LP_MEDIAPROV_ARK_BASE"] = self._env

    def http(self, method, url, headers, body, timeout):
        self.calls.append((method, url, timeout))
        if url.endswith("/images/generations"):
            n = json.loads(body).get("sequential_image_generation_options", {}).get("max_images", 1)
            return 200, json.dumps({"created": 1, "data": [{"url": "https://cdn.example.invalid/%d.png" % i}
                                                           for i in range(n)]}).encode()
        if method == "POST":
            return 200, b'{"id": "cgt-t-1"}'
        polls = len([c for c in self.calls if c[0] == "GET"])
        return 200, json.dumps({"id": "cgt-t-1", "status": "succeeded" if polls >= 2 else "running",
                                "content": {"video_url": "https://cdn.example.invalid/v.mp4"}}).encode()

    def test_image_timeout_scales_with_n_and_size(self):
        ark.generate(IMG, "cat", {}, key=KEY, http=self.http)
        ark.generate(IMG, "cat", {"n": 15, "size": "4K"}, key=KEY, http=self.http)
        ark.generate(IMG, "cat", {"n": 15, "size": "4K"}, key=KEY, http=self.http, timeout=300)
        ark.generate(IMG, "cat", {"n": 15, "request_timeout": 42}, key=KEY, http=self.http)
        t = [c[2] for c in self.calls]
        self.assertEqual(t[0], 135.0)
        self.assertEqual(t[1], 900.0)                      # (90 + 45*15) * 1.5 = 1147 -> capped at the overall 900
        self.assertEqual(t[2], 300.0)
        self.assertEqual(t[3], 42.0)

    def test_video_calls_keep_60s_and_poll_floor(self):
        sleeps = []
        r = ark.generate(VID, "waves", {"poll_every": 0}, key=KEY, http=self.http, sleep=sleeps.append)
        self.assertEqual(r["job"]["status"], "succeeded")
        self.assertEqual(sleeps, [ark.MIN_POLL_REMOTE] * 2)
        self.assertEqual({c[2] for c in self.calls}, {60.0})


class EndToEndCLI(_Base):
    """Runs the real `python -m lp.mediaprov.ark` against the fake, with the default (urllib) transport."""

    def run_cli(self, *args, key=KEY):
        env = dict(os.environ, LP_MEDIAPROV_ARK_BASE=self.fa.base, PYTHONPATH=ROOT)
        env.pop("ARK_API_KEY", None)
        if key:
            env["ARK_API_KEY"] = key
        p = subprocess.run([sys.executable, "-m", "lp.mediaprov.ark"] + list(args), cwd=self.tmp, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertNotIn(KEY, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return p.returncode, json.loads(p.stdout)

    def test_image(self):
        rc, out = self.run_cli("a red fox", "--model", IMG, "--n", "2", "--ratio", "1:1", "--out-dir", self.tmp, "--json")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(out["files"]), 2)
        for f in out["files"]:
            with open(f["path"], "rb") as fh:
                self.assertEqual(fh.read(), PNG)

    def test_video(self):
        rc, out = self.run_cli("waves", "--model", VID, "--duration", "5", "--poll-every", "0",
                               "--out-dir", self.tmp)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["kind"], "video")
        with open(out["files"][0]["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)

    def test_exit_codes(self):
        rc, out = self.run_cli("cat", key=None)
        self.assertEqual((rc, out["error"]["code"]), (9, "no_key"))
        rc, out = self.run_cli("cat", key="ark-wrong-key-000000000")
        self.assertEqual((rc, out["error"]["code"]), (13, "auth"))
        rc, out = self.run_cli("waves", "--model", VID, "--duration", "60")
        self.assertEqual((rc, out["error"]["code"]), (2, "bad_input"))
        rc, out = self.run_cli("cat", "--model", "own:ark/nope")
        self.assertEqual((rc, out["error"]["code"]), (6, "not_found"))
        rc, out = self.run_cli("--bogus-flag")
        self.assertEqual(rc, 2)
        self.assertEqual([r for r in self.fa.requests if r["auth_ok"]], [])

    def test_cli_new_flags(self):
        rc, out = self.run_cli("a cat", "--model", "own:ark/seedream-3-0-t2i-250415", "--guidance-scale", "4",
                               "--request-timeout", "30", "--out-dir", self.tmp)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.fa.requests[0]["body"]["guidance_scale"], 4.0)
        rc, out = self.run_cli("waves", "--model", VID, "--image", "https://x.y/a.png", "--image", "https://x.y/b.png")
        self.assertEqual((rc, out["error"]["code"]), (2, "bad_input"))
        self.assertIn("one first-frame image", out["error"]["message"])

    def test_list_models(self):
        rc, out = self.run_cli("--list-models", key=None)
        self.assertEqual(rc, 0)
        self.assertIn(VID, out["models"])
        self.assertEqual(out["keys"], ["ARK_API_KEY"])


if __name__ == "__main__":
    unittest.main()
