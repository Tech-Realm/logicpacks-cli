"""lp/mediaprov/leonardo.py (Leonardo.ai own-key image + motion video) against tests/fakes/fake_media_leonardo.py.

  - success: image (1 and several), Motion 2.0 video, SVD motion; URL-only results downloaded WITHOUT the key
  - every contract code the adapter can give, each with its lpc exit code from contract.EXIT_FOR
  - the paid create call is made once and never retried; polls retry a bounded number of times
  - bad options, unknown model, no key, unwritable out dir: refused before any call
  - the key (a canary) never shows up in a message, hint, error dict, result or command output
  - the real command end to end: python -m lp.mediaprov.leonardo ... --json
No real provider, no LogicPacks API, no paid call. Stdlib unittest (pytest runs it too).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract, leonardo  # noqa: E402
from tests.fakes.fake_media_leonardo import FakeLeonardo, MP4, PNG  # noqa: E402

KEY = "lp-canary-LEO-7f3a9c1e5b2d4086-SECRET"  # gitleaks:allow (made-up test value)
NOSLEEP = lambda s: None  # noqa: E731


def _no_canary(testcase, text):
    text = text if isinstance(text, str) else json.dumps(text, default=str)
    testcase.assertNotIn(KEY, text)
    for i in range(0, len(KEY) - 11, 4):                       # no 12-char piece of it either
        testcase.assertNotIn(KEY[i:i + 12], text)


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeLeonardo(KEY).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def setUp(self):
        self.fake.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = os.path.join(self.tmp.name, "out")
        p = mock.patch.dict(os.environ, {leonardo.BASE_ENV: self.fake.base})
        p.start()
        self.addCleanup(p.stop)
        self.seen = []                                          # every text the user or an agent could see

    def run_ok(self, model, prompt="a red fox in snow", opts=None, **kw):
        kw.setdefault("sleep", NOSLEEP)
        kw.setdefault("timeout", 60)
        r = leonardo.run(model, prompt, opts or {}, KEY, self.out, **kw)
        self.seen.append(json.dumps(r))
        self.check_result(r)
        return r

    def run_err(self, model="own:leonardo/phoenix", prompt="a red fox in snow", opts=None, key=KEY, out=None, **kw):
        kw.setdefault("sleep", NOSLEEP)
        kw.setdefault("timeout", 60)
        with self.assertRaises(contract.MediaError) as cm:
            leonardo.run(model, prompt, opts or {}, key, out or self.out, **kw)
        e = cm.exception
        self.seen += [str(e), e.message, e.hint, json.dumps(e.to_dict())]
        self.assertIn(e.code, contract.CODES)
        self.assertEqual(e.exit_code, contract.EXIT_FOR[e.code][1])
        self.assertEqual(e.lpc_code, contract.EXIT_FOR[e.code][0])
        self.assertEqual(e.provider, "leonardo")
        return e

    def check_result(self, r):
        self.assertEqual(set(r) - {"job_detail", "elapsed_s"},
                         {"ok", "provider", "model", "kind", "route", "files", "job", "credits"})
        self.assertIs(r["ok"], True)
        self.assertEqual((r["provider"], r["route"], r["credits"]), ("leonardo", "own", 0))
        self.assertIsInstance(r["job"], str)
        self.assertTrue(r["files"])
        for f in r["files"]:
            self.assertTrue(os.path.isabs(f["path"]) and os.path.isfile(f["path"]), f)
            self.assertEqual(f["bytes"], os.path.getsize(f["path"]))
            self.assertTrue(f["mime"].startswith(f["kind"] + "/"), f)
            self.assertTrue(f["path"].startswith(os.path.abspath(self.out)), f)
        json.dumps(r)

    def tearDown(self):
        for t in self.seen:
            _no_canary(self, t)
        for rec in self.fake.downloads():                       # a result download never carries the key
            self.assertFalse(rec["auth_header"], rec)


# ------------------------------------------------------------------ success
class SuccessTest(_Base):
    def test_image_phoenix(self):
        r = self.run_ok("own:leonardo/phoenix", opts={"ratio": "16:9", "negative": "blurry", "seed": 42})
        self.assertEqual((r["kind"], r["model"], len(r["files"])), ("image", "own:leonardo/phoenix", 1))
        with open(r["files"][0]["path"], "rb") as f:
            self.assertEqual(f.read(), PNG)
        (c,) = self.fake.creates()
        self.assertEqual(c["path"], "/api/rest/v1/generations")
        self.assertTrue(c["auth"])
        self.assertEqual(c["body"]["modelId"], leonardo.model_info("phoenix")["model_id"])
        self.assertEqual((c["body"]["width"], c["body"]["height"]), (1472, 832))
        self.assertEqual((c["body"]["negative_prompt"], c["body"]["seed"], c["body"]["num_images"]), ("blurry", 42, 1))
        self.assertEqual(len(self.fake.downloads()), 1)

    def test_several_images_and_bare_model_name(self):
        r = self.run_ok("lightning-xl", opts={"n": 3})
        self.assertEqual(len(r["files"]), 3)
        self.assertEqual(len({f["path"] for f in r["files"]}), 3)
        self.assertEqual(self.fake.creates()[0]["body"]["num_images"], 3)

    def test_motion2_video(self):
        r = self.run_ok("own:leonardo/motion2", opts={"ratio": "9:16", "resolution": 720})
        self.assertEqual(r["kind"], "video")
        f = r["files"][0]
        self.assertEqual((f["kind"], f["mime"]), ("video", "video/mp4"))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)
        c = self.fake.creates()[0]
        self.assertEqual(c["path"], "/api/rest/v1/generations-text-to-video")
        self.assertEqual((c["body"]["model"], c["body"]["resolution"], c["body"]["width"], c["body"]["height"]),
                         ("MOTION2", "RESOLUTION_720", 720, 1280))

    def test_motion_svd_video(self):
        r = self.run_ok("own:leonardo/motion-svd", prompt="move", opts={"image_id": "img-0000-1111-2222", "motion": 7})
        self.assertEqual(r["files"][0]["kind"], "video")
        c = self.fake.creates()[0]
        self.assertEqual(c["path"], "/api/rest/v1/generations-motion-svd")
        self.assertEqual((c["body"]["imageId"], c["body"]["motionStrength"]), ("img-0000-1111-2222", 7))

    def test_url_only_results_follow_a_cdn_redirect_without_the_key(self):
        self.fake.reset("url_only")
        r = self.run_ok("own:leonardo/kino-xl", opts={"n": 2})
        self.assertEqual(len(r["files"]), 2)
        self.assertTrue(all("/cdn/" in f["url"] for f in r["files"]))
        self.fake.reset("url_only")
        r = self.run_ok("own:leonardo/motion2")
        self.assertEqual(r["files"][0]["mime"], "video/mp4")

    def test_generate_raw_then_contract_result_from(self):
        raw = leonardo.generate("own:leonardo/flux-dev", "fox", {}, KEY, sleep=NOSLEEP, timeout=60)
        self.assertEqual((raw["provider"], raw["kind"], raw["status"], raw["credits_used"]),
                         ("leonardo", "image", "COMPLETE", 7))
        self.assertTrue(raw["files"][0]["url"].startswith(self.fake.root))
        self.assertNotIn("path", raw["files"][0])               # no out_dir: the contract downloads it
        r = contract.result_from(raw, "leonardo", raw["model"], raw["kind"], self.out, contract.secrets_of(KEY))
        self.check_result(r)

    def test_normalize_accepts_the_result(self):
        r = self.run_ok("own:leonardo/phoenix")
        try:
            from lp.mediaprov import result as mresult
        except ImportError:
            mresult = None
        if mresult is not None and hasattr(mresult, "normalize"):
            m = mresult.normalize("leonardo", {}, r, secrets=contract.secrets_of(KEY), label=leonardo.LABEL)
            d = m.to_dict() if hasattr(m, "to_dict") else m
            self.seen.append(json.dumps(d, default=str))
        # contract.result_from is idempotent on a finished result: the files are already on disk
        again = contract.result_from(r, "leonardo", r["model"], r["kind"], self.out, contract.secrets_of(KEY))
        self.assertEqual([f["path"] for f in again["files"]], [f["path"] for f in r["files"]])
        e = contract.error_from(leonardo.ProviderError("auth", "x", provider="leonardo"), "leonardo")
        self.assertEqual(e.exit_code, 13)

    def test_poll_retries_transient_answers_but_create_runs_once(self):
        self.fake.reset("poll_flaky")
        self.run_ok("own:leonardo/phoenix")
        self.assertEqual(len(self.fake.creates()), 1)
        polls = [q for q in self.fake.requests if q["method"] == "GET" and "/generations/" in q["path"]]
        self.assertGreaterEqual(len(polls), 3)

    def test_slow_poll_that_finishes_in_time(self):
        self.fake.reset("ok", pending_polls=5)
        self.run_ok("own:leonardo/phoenix", timeout=600)


# ------------------------------------------------------------------ every contract code
class ErrorCodeTest(_Base):
    def test_auth_401(self):
        self.fake.reset("auth")
        e = self.run_err()
        self.assertEqual((e.code, e.exit_code, e.status), ("auth", 13, 401))

    def test_quota_402_429_and_no_tokens(self):
        for mode in ("quota402", "quota429", "quota400"):
            with self.subTest(mode=mode):
                self.fake.reset(mode)
                e = self.run_err()
                self.assertEqual((e.code, e.exit_code), ("quota", 7))
                self.assertEqual(len(self.fake.creates()), 1, "the paid create call is never retried")

    def test_refused_by_the_safety_filter(self):
        for mode in ("refused", "refused_nsfw", "refused_failed"):
            with self.subTest(mode=mode):
                self.fake.reset(mode)
                e = self.run_err()
                self.assertEqual((e.code, e.exit_code), ("refused", 1))
                if mode != "refused":
                    self.assertTrue(e.job and e.job.startswith("gen-"), e.job)

    def test_malformed_200_answers(self):
        for mode in ("malformed", "malformed_nojob", "malformed_poll", "malformed_nogen", "empty_result", "failed",
                     "server_error", "redirect", "http_result"):
            with self.subTest(mode=mode):
                self.fake.reset(mode)
                e = self.run_err()
                self.assertEqual((e.code, e.exit_code), ("provider", 1))
                self.assertEqual(len(self.fake.creates()), 1)
                if mode in ("malformed_poll", "malformed_nogen", "empty_result", "failed", "http_result"):
                    self.assertTrue(e.job and e.job.startswith("gen-"), (mode, e.job))
        self.assertEqual(self.fake.downloads(), [])

    def test_slow_poll_times_out_with_the_job_and_bounded_polls(self):
        self.fake.reset("slow")
        e = self.run_err(timeout=30)
        self.assertEqual((e.code, e.exit_code), ("timeout", 11))
        self.assertTrue(e.job.startswith("gen-"))
        self.assertIn(e.job, e.message)
        polls = [q for q in self.fake.requests if q["method"] == "GET"]
        self.assertLessEqual(len(polls), 10)
        self.assertEqual(len(self.fake.creates()), 1)

    def test_network_unreachable_create_is_not_retried(self):
        calls = []

        def down(method, url, headers, body, timeout):
            calls.append(method)
            raise OSError("connection refused")
        e = self.run_err(http=down)
        self.assertEqual((e.code, e.exit_code), ("network", 12))
        self.assertEqual(calls, ["POST"])

    def test_poll_network_loss_is_bounded(self):
        calls = []

        def flaky(method, url, headers, body, timeout):
            calls.append(method)
            if method == "POST":
                return 200, {}, json.dumps({"sdGenerationJob": {"generationId": "gen-net-1234"}}).encode()
            raise OSError("reset")
        e = self.run_err(http=flaky, timeout=600)
        self.assertEqual((e.code, e.job), ("network", "gen-net-1234"))
        self.assertEqual(calls.count("POST"), 1)
        self.assertEqual(calls.count("GET"), leonardo.POLL_RETRIES + 1)

    def test_bad_input_before_any_call(self):
        cases = [("own:leonardo/phoenix", "fox", {"ratio": "5:1"}), ("own:leonardo/phoenix", "", {}),
                 ("own:leonardo/phoenix", "fox", {"n": 9}), ("own:leonardo/phoenix", "fox", {"n": 1.5}),
                 ("own:leonardo/phoenix", "fox", {"width": 1000, "height": 1001}),
                 ("own:leonardo/phoenix", "fox", {"seed": "abc"}), ("own:leonardo/phoenix", "fox", {"poll_interval": "x"}),
                 ("own:leonardo/motion-svd", "move", {}), ("own:leonardo/motion-svd", "m", {"image_id": "../../x"}),
                 ("own:leonardo/motion2", "fox", {"resolution": 600}), ("own:leonardo/motion2", "fox", {"ratio": "4:3"})]
        for model, prompt, opts in cases:
            with self.subTest(model=model, opts=opts):
                e = self.run_err(model, prompt, opts)
                self.assertEqual((e.code, e.exit_code), ("bad_input", 2))
        self.assertEqual(self.fake.requests, [])

    def test_unwritable_out_dir_is_checked_before_the_paid_call(self):
        blocker = os.path.join(self.tmp.name, "a-file")
        with open(blocker, "w") as f:
            f.write("x")
        e = self.run_err(out=os.path.join(blocker, "sub"))
        self.assertEqual((e.code, e.exit_code), ("bad_input", 2))
        self.assertEqual(self.fake.requests, [])

    def test_plain_http_base_off_this_computer_is_refused(self):
        with mock.patch.dict(os.environ, {leonardo.BASE_ENV: "http://api.example.test/v1"}):
            e = self.run_err()
        self.assertEqual(e.code, "bad_input")
        self.assertEqual(self.fake.requests, [])

    def test_no_key_and_not_found(self):
        for key in (None, "", "   "):
            e = self.run_err(key=key)
            self.assertEqual((e.code, e.exit_code), ("no_key", 9))
            self.assertIn("LEONARDO_API_KEY", e.message + e.hint)
        e = self.run_err(model="own:leonardo/nope")
        self.assertEqual((e.code, e.exit_code), ("not_found", 6))
        self.assertEqual(self.fake.requests, [])

    def test_every_contract_code_has_its_exit_code(self):
        produced = {"auth", "quota", "refused", "bad_input", "timeout", "network", "provider", "no_key", "not_found"}
        # no_server is for local servers (ComfyUI / A1111); a hosted API never gives it
        self.assertEqual(set(contract.CODES) - produced, {"no_server"})
        want = {"auth": 13, "quota": 7, "refused": 1, "bad_input": 2, "timeout": 11, "network": 12, "provider": 1,
                "no_key": 9, "not_found": 6, "no_server": 9}
        for code in contract.CODES:
            e = leonardo.ProviderError(code, "m", provider="leonardo")
            self.assertEqual(e.exit_code, contract.EXIT_FOR[code][1])
            self.assertEqual(e.exit_code, want[code])


# ------------------------------------------------------------------ key safety + surface
class SafetyTest(_Base):
    def test_keyed_opener_never_follows_a_redirect(self):
        self.fake.reset("redirect")
        status, headers, _ = leonardo._urllib_http("POST", self.fake.base + "/generations",
                                                   leonardo._headers(KEY, True), b"{}", 10)
        self.assertEqual(status, 302)
        self.assertEqual(len(self.fake.requests), 1)

    def test_key_echoed_by_the_server_is_scrubbed(self):
        for mode in ("auth", "quota402", "refused"):
            self.fake.reset(mode)
            self.run_err()                                      # tearDown checks every text for the canary

    def test_key_goes_only_to_the_api_base(self):
        self.run_ok("own:leonardo/phoenix")
        for rec in self.fake.requests:
            self.assertEqual(rec["auth_header"], rec["path"].startswith("/api/rest/v1/"), rec)

    def test_surface_for_the_registry(self):
        self.assertEqual(leonardo.VAULT_KEY, "LEONARDO_API_KEY")
        self.assertEqual(leonardo.PROVIDER["keys"], ["LEONARDO_API_KEY"])
        self.assertTrue(leonardo.DEFAULT_BASE.startswith("https://"))
        ids = [m["id"] for m in leonardo.MODELS]
        self.assertEqual(len(ids), len(set(ids)))
        for m in leonardo.MODELS:
            self.assertTrue(m["id"].startswith("own:leonardo/"))
            self.assertIn(m["kind"], ("image", "video"))
            self.assertEqual(m["provider"], "leonardo")
        self.assertEqual({m["kind"] for m in leonardo.MODELS}, {"image", "video"})
        from lp.mediaprov import registry                      # the wiring in the docstring works as is
        rows = registry._models_of("leonardo", leonardo)
        self.assertEqual(len(rows), len(leonardo.MODELS))
        self.assertTrue([r for r in rows if r["id"] == "own:leonardo/motion-svd"][0].get("needs_image"))
        p = registry._provider_entry("leonardo", leonardo)
        self.assertEqual((p["label"], p["keys"], p["kinds"], p["base_env"]),
                         ("Leonardo.ai", ["LEONARDO_API_KEY"], ["image", "video"], leonardo.BASE_ENV))
        self.assertIn("WIRING", leonardo.__doc__)


# ------------------------------------------------------------------ the real command
class CommandTest(_Base):
    def cmd(self, *args, key=KEY):
        env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_KEY", "_TOKEN", "_SECRET"))}
        env.update({leonardo.BASE_ENV: self.fake.base, "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1"})
        if key:
            env["LEONARDO_API_KEY"] = key
        r = subprocess.run([sys.executable, "-m", "lp.mediaprov.leonardo"] + list(args), cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=60)
        self.seen += [r.stdout, r.stderr]
        return r

    def test_json_success(self):
        self.fake.reset("ok", pending_polls=0)
        r = self.cmd("own:leonardo/phoenix", "a fox", "--out", self.out, "--json", "--poll-interval", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.check_result(d)

    def test_human_success_prints_paths(self):
        self.fake.reset("ok", pending_polls=0)
        r = self.cmd("own:leonardo/motion2", "waves", "--out", self.out, "--poll-interval", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip().endswith(".mp4") and os.path.isfile(r.stdout.strip()))

    def test_exit_codes(self):
        self.fake.reset("auth")
        r = self.cmd("own:leonardo/phoenix", "a fox", "--out", self.out, "--json")
        self.assertEqual(r.returncode, 13)
        d = json.loads(r.stdout)
        self.assertEqual((d["ok"], d["error"]["code"], d["error"]["exit"]), (False, "auth", 13))
        r = self.cmd("own:leonardo/phoenix", "a fox", "--out", self.out, key=None)
        self.assertEqual(r.returncode, 9)
        self.assertIn("LEONARDO_API_KEY", r.stderr)
        r = self.cmd("own:leonardo/zzz", "a fox", "--json")
        self.assertEqual(r.returncode, 6)
        r = self.cmd("--list", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(json.loads(r.stdout)), len(leonardo.MODELS))


if __name__ == "__main__":
    unittest.main()
