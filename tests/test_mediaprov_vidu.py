"""lp.mediaprov.vidu against a fake Vidu API on 127.0.0.1 (real HTTP through urllib; no network, no spend).

Covers every shared contract code (auth, quota, refused, bad_input, timeout, network, provider, no_key, not_found),
timeouts that keep the job, result downloads that never carry the key, the registry wiring, and an end-to-end run of
`python -m lp.mediaprov.vidu` as a real subprocess.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract, registry, vidu  # noqa: E402
from tests.fakes.fake_media_vidu import MP4, FakeVidu  # noqa: E402

KEY = "vk_vidu_TEST_SECRET_abcdef0123456789"  # gitleaks:allow (made-up test value)
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def nosleep(_s):
    pass


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fv = FakeVidu(key=KEY).__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.fv.__exit__()

    def setUp(self):
        self.fv.reset()
        self.tmp = tempfile.mkdtemp(prefix="vidu-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = mock.patch.dict(os.environ, {vidu.BASE_ENV: self.fv.base, "LP_MEDIAPROV_NO_VAULT": "1"})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop(vidu.KEY_ENV, None)

    def gen(self, model="viduq1", prompt="a red fox running in snow", opts=None, key=KEY, timeout=900, **kw):
        o = {"out_dir": self.tmp}
        o.update(opts or {})
        return vidu.generate(model, prompt, o, key, sleep=nosleep, timeout=timeout, **kw)

    def err(self, code, *a, **kw):
        with self.assertRaises(vidu.ProviderError) as cm:
            self.gen(*a, **kw)
        e = cm.exception
        self.assertEqual(e.code, code, e.message)
        self.assertNotIn(KEY, e.message)
        self.assertNotIn(KEY[:12], json.dumps(e.to_dict()))
        me = contract.error_from(e, "vidu", "own:vidu/viduq1", contract.secrets_of(KEY), label="Vidu",
                                 keys=["VIDU_API_KEY"])
        self.assertEqual(me.code, code, "contract keeps the adapter's code")
        self.assertEqual(me.exit_code, contract.EXIT_FOR[code][1])
        return e

    def png(self, name="start.png"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(PNG)
        return p


class TestSuccess(Base):
    def test_text_to_video_downloads_without_key(self):
        r = self.gen(opts={"ratio": "9:16", "seed": 7, "style": "anime", "movement": "small", "bgm": True})
        self.assertEqual(r["provider"], "vidu")
        self.assertEqual(r["model"], "own:vidu/viduq1")
        self.assertEqual(r["mode"], "text")
        self.assertEqual(r["status"], "success")
        self.assertEqual(r["provider_credits"], 4)
        f = r["files"][0]
        self.assertTrue(os.path.isfile(f["path"]))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)
        self.assertEqual(f["bytes"], len(MP4))
        create = self.fv.calls("POST", "/ent/v2/text2video")[0]
        self.assertTrue(create["auth_ok"], "Authorization: Token <key>")
        self.assertEqual(create["body"], {"model": "viduq1", "prompt": "a red fox running in snow", "duration": 5,
                                          "aspect_ratio": "9:16", "movement_amplitude": "small", "style": "anime",
                                          "seed": 7, "bgm": True})
        dl = self.fv.calls("GET", "/files/")
        self.assertEqual(len(dl), 1)
        self.assertIsNone(dl[0]["auth"], "the result download carries no key")
        self.assertNotIn(KEY, json.dumps(r))

    def test_shared_result_shape(self):
        started = 0.0
        raw = self.gen()
        res = contract.result_from(raw, "vidu", raw["model"], "video", self.tmp, contract.secrets_of(KEY),
                                   started=started, label="Vidu")
        self.assertTrue(res["ok"])
        self.assertEqual(res["route"], "own")
        self.assertEqual(res["job"], raw["job"])
        self.assertEqual(res["files"][0]["kind"], "video")
        self.assertEqual(res["files"][0]["mime"], "video/mp4")
        self.assertEqual(res["files"][0]["bytes"], len(MP4))

    def test_no_out_dir_gives_urls_only(self):
        r = vidu.generate("vidu1.5", "a cat", {}, KEY, sleep=nosleep)
        self.assertNotIn("path", r["files"][0])
        self.assertTrue(r["files"][0]["url"].endswith(".mp4"))
        self.assertEqual(self.fv.calls("GET", "/files/"), [])

    def test_image_to_video_local_file_is_data_uri(self):
        r = self.gen("vidu2.0", "", {"image": self.png(), "duration": 8, "resolution": "720"})
        self.assertEqual(r["mode"], "image")
        c = self.fv.calls("POST", "/ent/v2/img2video")[0]["full_body"]
        self.assertEqual(c["model"], "vidu2.0")
        self.assertTrue(c["images"][0].startswith("data:image/png;base64,"))
        self.assertEqual(c["duration"], 8)
        self.assertEqual(c["resolution"], "720p")
        self.assertNotIn("prompt", c)

    def test_reference_and_start_end(self):
        refs = ["https://img.example/a.png", "https://img.example/b.png", self.png("c.png")]
        r = self.gen("viduq1", "two friends at a cafe", {"reference_images": refs, "ratio": "1:1"})
        self.assertEqual(r["mode"], "reference")
        body = self.fv.calls("POST", "/ent/v2/reference2video")[0]["full_body"]
        self.assertEqual(len(body["images"]), 3)
        self.assertEqual(body["aspect_ratio"], "1:1")
        r = self.gen("vidu1.5", "", {"image": "https://img.example/s.png", "end_image": self.png("e.png")})
        self.assertEqual(r["mode"], "start_end")
        body = self.fv.calls("POST", "/ent/v2/start-end2video")[0]["full_body"]
        self.assertEqual(body["images"][0], "https://img.example/s.png")
        self.assertTrue(body["images"][1].startswith("data:image/png;base64,"))

    def test_polls_until_done_and_retries_transient(self):
        self.fv.polls = [{"state": "created"}, {"state": "queueing"}, {"state": "processing"}, {"state": "success"}]
        self.fv.poll_fail = [503, 502]
        slept = []
        r = vidu.generate("viduq1", "x", {"out_dir": self.tmp, "poll_interval": 3}, KEY, sleep=slept.append)
        self.assertTrue(os.path.isfile(r["files"][0]["path"]))
        self.assertEqual(len(self.fv.calls("POST")), 1)
        self.assertIn(3.0, slept)

    def test_create_429_backs_off_then_works(self):
        self.fv.create_429 = 2
        r = self.gen()
        self.assertEqual(len(self.fv.calls("POST", "/ent/v2/text2video")), 3)
        self.assertEqual(r["status"], "success")

    def test_download_retries_a_busy_file_host(self):
        self.fv.download_fail = 1
        r = self.gen()
        self.assertTrue(os.path.isfile(r["files"][0]["path"]))
        self.assertEqual(len(self.fv.calls("GET", "/files/")), 2)

    def test_resume_and_cancel(self):
        with self.assertRaises(vidu.ProviderError) as cm:
            self.fv.polls = [{"state": "processing"}]
            self.gen(timeout=1)
        job = cm.exception.job
        self.fv.polls = [{"state": "success"}]
        self.fv.tasks[job]["n"] = 0
        r = vidu.resume(job, KEY, {"model": "viduq1", "out_dir": self.tmp}, sleep=nosleep)
        self.assertEqual(r["job"], job)
        self.assertTrue(os.path.isfile(r["files"][0]["path"]))
        self.assertEqual(len(self.fv.calls("POST", "/ent/v2/text2video")), 1, "resume never makes a new task")
        self.assertTrue(vidu.cancel(job, KEY, sleep=nosleep))
        self.assertEqual(self.fv.cancelled, [job])
        self.fv.cancel_status = 400
        self.assertFalse(vidu.cancel(job, KEY, sleep=nosleep))


class TestContractCodes(Base):
    def test_no_key(self):
        self.err("no_key", key="")
        self.err("no_key", key=None)
        self.assertEqual(self.fv.requests, [])

    def test_not_found(self):
        self.err("not_found", "vidu9.9")
        self.assertEqual(self.fv.requests, [])

    def test_auth(self):
        e = self.err("auth", key="vk_wrong_key_but_long_enough_123")
        self.assertEqual(e.status, 401)
        self.assertNotIn("vk_wrong_key_but_long", e.message)

    def test_quota_credits_on_create(self):
        self.fv.create = (400, {"code": 400, "reason": "CreditInsufficient", "message": "not enough credits"})
        self.assertEqual(self.err("quota").status, 400)

    def test_quota_rate_limit_exhausted(self):
        self.fv.create_429 = 99
        self.err("quota")
        self.assertEqual(len(self.fv.calls("POST")), vidu.MAX_429_RETRIES + 1)

    def test_quota_task_failed_for_credits(self):
        self.fv.polls = [{"state": "failed", "err_code": "CreditInsufficient"}]
        e = self.err("quota")
        self.assertTrue(e.job)

    def test_refused(self):
        self.fv.create = (400, {"reason": "TaskPromptPolicyViolation", "message": "prompt not allowed"})
        self.err("refused")
        self.fv.polls = [{"state": "failed", "err_code": "AuditSubmitIllegal"}]
        self.assertTrue(self.err("refused").job)

    def test_bad_input_before_any_call(self):
        cases = [("viduq1", "x", {"duration": 8}), ("vidu2.0", "x", {}), ("vidu1.5", "x", {"resolution": "4k"}),
                 ("viduq1", "", {}), ("viduq1", "x", {"ratio": "4:3"}), ("viduq1", "x", {"seed": "abc"}),
                 ("viduq1", "x", {"image": "http://plain.example/a.png"}), ("viduq1", "x", {"image": "/no/such.png"}),
                 ("vidu2.0", "x", {"reference_images": ["https://a/1.png"] * 4}), ("viduq1", "x", {"mode": "dance"}),
                 ("vidu2.0", "x", {"image": "https://a/1.png", "resolution": "1080p", "duration": 8}),
                 ("viduq1", "x", {"image": "https://a/1.png", "ratio": "16:9"}), ("viduq1", "x", {"bgm": "yes"}),
                 ("viduq1", "x", {"poll_interval": "soon"}), ("viduq1", "x", {"mode": "start_end", "image": "https://a/1.png"})]
        for model, prompt, opts in cases:
            with self.subTest(model=model, opts=opts):
                self.err("bad_input", model, prompt, opts)
        self.err("bad_input", timeout=0)
        self.assertEqual(self.fv.requests, [], "nothing reached Vidu")

    def test_bad_input_out_dir_checked_before_paid_call(self):
        f = os.path.join(self.tmp, "a-file")
        with open(f, "w") as fh:
            fh.write("x")
        self.err("bad_input", opts={"out_dir": os.path.join(f, "sub")})
        self.assertEqual(self.fv.requests, [])

    def test_bad_input_from_vidu(self):
        self.fv.create = (400, {"reason": "ImageFormatInvalid"})
        self.err("bad_input")

    def test_bad_input_base_not_https(self):
        with mock.patch.dict(os.environ, {vidu.BASE_ENV: "http://api.vidu.example/ent/v2"}):
            self.err("bad_input")

    def test_timeout_keeps_job(self):
        self.fv.polls = [{"state": "processing"}]
        e = self.err("timeout", timeout=30)
        self.assertTrue(e.job)
        self.assertIn(e.job, e.hint)
        self.assertIn("fetch", e.hint)
        self.assertEqual(self.fv.cancelled, [], "a timeout never cancels the paid task")
        me = contract.error_from(e, "vidu", "own:vidu/viduq1", contract.secrets_of(KEY))
        self.assertEqual(me.job, e.job)
        self.assertEqual(me.exit_code, 11)

    def test_network(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        with mock.patch.dict(os.environ, {vidu.BASE_ENV: "http://127.0.0.1:%d/ent/v2" % port}):
            self.err("network")

    def test_provider_create_5xx_not_retried(self):
        self.fv.create = (500, {"reason": "InternalServiceFailure"})
        self.err("provider")
        self.assertEqual(len(self.fv.calls("POST")), 1, "one request never makes two paid tasks")

    def test_provider_odd_answers_keep_job(self):
        for polls in ([{"state": "teleporting"}], [{"state": "success", "creations": []}],
                      [{"state": "failed", "err_code": "InternalServiceFailure"}], [{"state": "cancelled"}]):
            with self.subTest(polls=polls):
                self.fv.polls = polls
                self.assertTrue(self.err("provider").job)
        self.fv.create = (200, {"state": "created"})
        self.err("provider")

    def test_provider_download_never_sends_key_and_refuses_http_redirect(self):
        self.fv.download_redirect = "http://cdn.example.com/x.mp4"
        e = self.err("network")
        self.assertTrue(e.job, "download failures keep the job")
        self.fv.reset()
        self.fv.download_status = 404
        e = self.err("provider")
        self.assertTrue(e.job)
        self.assertEqual(len(self.fv.calls("GET", "/files/")), 1, "an expired link is not retried")
        self.fv.reset()
        self.fv.creations = [{"url": "ftp://x.example/v.mp4"}]
        self.assertTrue(self.err("provider").job)
        for r in self.fv.calls("GET", "/files/"):
            self.assertIsNone(r["auth"])

    def test_every_code_has_an_lpc_exit(self):
        from lp.lpc import out
        for code in ("auth", "quota", "refused", "bad_input", "timeout", "network", "provider", "no_key", "not_found"):
            e = vidu.ProviderError(code, "m")
            self.assertEqual(e.code, code)
            self.assertEqual(e.exit_code, out.CODE[contract.EXIT_FOR[code][0]])
        self.assertEqual(vidu.ProviderError("weird", "m").code, "provider")

    def test_redact(self):
        s = vidu.redact("bad Token %s and %s and Bearer abcdefghijk" % (KEY, KEY[:14]), KEY)
        self.assertNotIn(KEY[:10], s)
        self.assertNotIn("abcdefghijk", s)


class TestRegistryWiring(Base):
    """What the WIRING note asks the lead to add, applied in-test: registry.generate then runs Vidu end to end."""

    def test_registry_generate_with_vidu(self):
        adapters = registry.ADAPTERS + ("vidu",)
        with mock.patch.object(registry, "ADAPTERS", adapters), \
                mock.patch.dict(registry._SAVE, {"vidu": "out_dir"}), \
                mock.patch.object(registry, "_CAT", None):
            cat = registry.build_catalog()
            with mock.patch.object(registry, "_CAT", cat):
                self.assertEqual(cat["providers"]["vidu"]["keys"], ["VIDU_API_KEY"])
                self.assertEqual(cat["providers"]["vidu"]["base_env"], vidu.BASE_ENV)
                ids = [m["id"] for m in registry.models(provider="vidu")]
                self.assertEqual(ids, ["own:vidu/viduq1", "own:vidu/vidu2.0", "own:vidu/vidu1.5"])
                self.assertTrue(registry.find("vidu2.0").get("needs_image"))
                with mock.patch.dict(os.environ, {"VIDU_API_KEY": KEY}):
                    res = registry.generate("own:vidu/viduq1", "a fox", {"seconds": 5, "ratio": "16:9"},
                                            out_dir=self.tmp, sleep=nosleep)
                self.assertTrue(res["ok"])
                self.assertEqual(res["route"], "own")
                self.assertTrue(os.path.isfile(res["files"][0]["path"]))
                self.fv.create = (400, {"reason": "CreditInsufficient"})
                with mock.patch.dict(os.environ, {"VIDU_API_KEY": KEY}):
                    with self.assertRaises(contract.MediaError) as cm:
                        registry.generate("own:vidu/viduq1", "a fox", out_dir=self.tmp, sleep=nosleep)
                self.assertEqual((cm.exception.code, cm.exception.exit_code), ("quota", 7))
                with self.assertRaises(contract.MediaError) as cm:
                    registry.generate("own:vidu/viduq1", "a fox", out_dir=self.tmp, sleep=nosleep)
                self.assertEqual(cm.exception.code, "no_key")


class TestCliEndToEnd(Base):
    """python -m lp.mediaprov.vidu as a real subprocess against the fake API."""

    def run_cli(self, *args, key=KEY):
        env = dict(os.environ, PYTHONPATH=ROOT, LP_MEDIAPROV_NO_VAULT="1")
        env[vidu.BASE_ENV] = self.fv.base
        env.pop(vidu.KEY_ENV, None)
        if key:
            env[vidu.KEY_ENV] = key
        p = subprocess.run([sys.executable, "-m", "lp.mediaprov.vidu"] + list(args) + ["--json"], cwd=self.tmp,
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertNotIn(KEY, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, p.stdout + p.stderr)
        return p.returncode, json.loads(lines[0])

    def test_gen_ok(self):
        code, out = self.run_cli("gen", "own:vidu/viduq1", "a fox in snow", "--seconds", "5", "--ratio", "16:9")
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertTrue(os.path.isfile(out["files"][0]["path"]))
        # the same folder, whatever the spelling (macOS /var -> /private/var, Windows 8.3 RUNNER~1 -> runneradmin)
        self.assertEqual(os.path.realpath(os.path.dirname(out["files"][0]["path"])), os.path.realpath(self.tmp))

    def test_models(self):
        code, out = self.run_cli("models", key=None)
        self.assertEqual(code, 0)
        self.assertEqual(len(out["models"]), 3)

    def test_error_exits(self):
        self.fv.create = (400, {"reason": "CreditInsufficient"})
        code, out = self.run_cli("gen", "viduq1", "a fox")
        self.assertEqual((code, out["provider_code"], out["error"]["code"]), (7, "quota", "limit"))
        code, out = self.run_cli("gen", "viduq1", "a fox", key=None)
        self.assertEqual((code, out["provider_code"]), (9, "no_key"))
        code, out = self.run_cli("gen", "nope", "a fox")
        self.assertEqual((code, out["provider_code"]), (6, "not_found"))
        code, out = self.run_cli("gen", "viduq1", "a fox", "--seconds", "99")
        self.assertEqual((code, out["provider_code"]), (2, "bad_input"))
        code, out = self.run_cli("gen", "viduq1", "a fox", key="vk_wrong_key_but_long_enough_123")
        self.assertEqual((code, out["provider_code"]), (13, "auth"))
        code, out = self.run_cli("frobnicate")
        self.assertEqual(code, 2)

    def test_timeout_then_fetch(self):
        self.fv.polls = [{"state": "processing"}]
        code, out = self.run_cli("gen", "viduq1", "a fox", "--timeout", "1")
        self.assertEqual((code, out["provider_code"]), (11, "timeout"))
        job = out["job"]
        self.assertTrue(job)
        self.assertIn("fetch %s" % job, out["error"]["hint"])
        self.assertEqual(self.fv.cancelled, [])
        self.fv.polls = [{"state": "success"}]
        self.fv.tasks[job]["n"] = 0
        code, out = self.run_cli("fetch", job, "--model", "viduq1")
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isfile(out["files"][0]["path"]))
        code, out = self.run_cli("cancel", job)
        self.assertEqual((code, out["cancelled"]), (0, True))


if __name__ == "__main__":
    unittest.main()
