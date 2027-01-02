"""lp/mediaprov/xai.py: own-key xAI (Grok Imagine) images and videos on the shared mediaprov contract.

Against tests/fakes/fake_media_xai.py on 127.0.0.1 over real urllib: b64 / url / video answers, every HTTP code
(401 403 429 400 404 500 3xx), malformed answers, option checks before any call, the key never leaving the fake host
or any output, and the real command (python -m lp.mediaprov.xai --json) end to end, including no_key -> exit 9.
No real provider, no LogicPacks API, no paid call. Stdlib unittest (pytest runs it too).
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract, xai  # noqa: E402
from tests.fakes.fake_media_xai import FakeXai, MP4, PNG, JPEG  # noqa: E402

KEY = "xai-TESTKEY0123456789abcdefghijklmnopqrstuv"  # gitleaks:allow (made-up test value)
IMG = "own:xai/grok-imagine-image-2.0"
VID = "own:xai/grok-imagine-video-1.5"


def _nosleep(_s):
    pass


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = FakeXai(KEY).__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.fx.__exit__(None, None, None)

    def setUp(self):
        self.fx.log.clear()
        self.fx.other_log.clear()
        self.fx.mode = "b64"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = os.path.join(self.tmp.name, "out")
        p = mock.patch.dict(os.environ, {"LP_MEDIAPROV_XAI_BASE": self.fx.base, "LP_MEDIAPROV_NO_VAULT": "1"})
        p.start()
        self.addCleanup(p.stop)

    def run_(self, model=IMG, prompt="a red fox in snow", opts=None, key=KEY, **kw):
        kw.setdefault("sleep", _nosleep)
        kw.setdefault("timeout", 30)
        return xai.run(model, prompt, opts or {}, key=key, out_dir=self.out, **kw)

    def err(self, code, mode=None, model=IMG, opts=None, key=KEY, **kw):
        if mode:
            self.fx.mode = mode
        with self.assertRaises(contract.MediaError) as c:
            self.run_(model, opts=opts, key=key, **kw)
        e = c.exception
        self.assertEqual(e.code, code, e.message)
        self.assertEqual(e.provider, "xai")
        blob = json.dumps(e.to_dict())
        self.assertNotIn(KEY, blob)
        self.assertNotIn(KEY[:12], blob)
        self.assertNotIn("Traceback", blob)
        return e


# ------------------------------------------------------------------ surface
class SurfaceTest(unittest.TestCase):
    def test_shared_surface(self):
        for name in ("PROVIDER", "MODELS", "ProviderError", "generate", "find_model", "run", "main"):
            self.assertTrue(hasattr(xai, name), name)
        self.assertEqual(xai.PROVIDER["keys"], ["XAI_API_KEY"])
        self.assertTrue(xai.PROVIDER["base"].startswith("https://"))
        ids = [m["id"] for m in xai.MODELS]
        self.assertEqual(len(ids), len(set(ids)))
        for m in xai.MODELS:
            self.assertTrue(m["id"].startswith("own:xai/"))
            self.assertIn(m["kind"], ("image", "video"))
            self.assertTrue(m["label"])
        self.assertEqual({m["kind"] for m in xai.MODELS}, {"image", "video"})
        self.assertTrue(issubclass(xai.ProviderError, Exception))
        self.assertEqual(set(xai.CODES), set(contract.CODES))

    def test_find_model(self):
        self.assertEqual(xai.find_model("own:xai/grok-imagine-video")["kind"], "video")
        self.assertEqual(xai.find_model("xai/grok-2-image")["id"], "own:xai/grok-2-image")
        self.assertEqual(xai.find_model("grok-imagine-image-2.0")["id"], IMG)
        self.assertIsNone(xai.find_model("grok-nope"))

    def test_wiring_note_in_docstring(self):
        self.assertIn("WIRING", xai.__doc__)
        self.assertIn("ADAPTERS", xai.__doc__)

    def test_provider_codes_map_through_contract(self):
        for code in contract.CODES:
            e = contract.error_from(xai.ProviderError(code, "x said " + KEY), "xai", IMG, contract.secrets_of(KEY),
                                    label="xAI", keys=["XAI_API_KEY"])
            self.assertEqual(e.code, code)
            self.assertNotIn(KEY, e.message)


# ------------------------------------------------------------------ answers
class AnswerTest(_Base):
    def test_b64_image(self):
        r = self.run_(opts={"n": 2, "aspect_ratio": "16:9"})
        self.assertTrue(r["ok"])
        self.assertEqual((r["provider"], r["model"], r["kind"], r["route"], r["credits"]), ("xai", IMG, "image", "own", 0))
        self.assertEqual(len(r["files"]), 2)
        for f in r["files"]:
            self.assertTrue(os.path.isfile(f["path"]))
            self.assertTrue(f["path"].startswith(os.path.abspath(self.out)))
            self.assertEqual(f["mime"], "image/png")
            with open(f["path"], "rb") as fh:
                self.assertEqual(fh.read(), PNG)
        self.assertEqual(r["revised_prompt"], "a red fox, snowy forest")
        req = self.fx.log[0]
        self.assertEqual(req["path"], "/v1/images/generations")
        self.assertTrue(req["auth_ok"])
        self.assertEqual(req["body"], {"model": "grok-imagine-image-2.0", "prompt": "a red fox in snow", "n": 2,
                                       "response_format": "b64_json", "aspect_ratio": "16:9"})

    def test_url_image_downloaded_without_key(self):
        r = self.run_(opts={"response_format": "url"})
        self.assertEqual(r["files"][0]["mime"], "image/jpeg")
        self.assertTrue(r["files"][0]["url"].endswith("/files/img-0.jpg"))
        with open(r["files"][0]["path"], "rb") as fh:
            self.assertEqual(fh.read(), JPEG)
        gets = [x for x in self.fx.log if x["path"].startswith("/files/")]
        self.assertEqual(len(gets), 1)
        self.assertFalse(gets[0]["auth"], "a download must never carry the key")

    def test_url_mode_answer(self):
        self.fx.mode = "url"
        r = self.run_()
        self.assertEqual(len(r["files"]), 1)

    def test_video_polls_then_downloads(self):
        r = self.run_(VID, opts={"duration": "6s", "aspect_ratio": "9:16", "resolution": "720p", "poll_every": 0})
        self.assertEqual((r["kind"], r["job"]), ("video", "vid-123"))
        f = r["files"][0]
        self.assertEqual((f["kind"], f["mime"]), ("video", "video/mp4"))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)
        paths = [(x["method"], x["path"]) for x in self.fx.log]
        self.assertEqual(paths[0], ("POST", "/v1/videos/generations"))
        self.assertEqual(paths.count(("GET", "/v1/videos/vid-123")), 2)
        self.assertEqual(self.fx.log[0]["body"], {"model": "grok-imagine-video-1.5", "prompt": "a red fox in snow",
                                                  "duration": 6, "aspect_ratio": "9:16", "resolution": "720p"})
        self.assertFalse([x for x in self.fx.log if x["path"].startswith("/files/")][0]["auth"])

    def test_video_start_image_local_file_as_data_uri(self):
        img = os.path.join(self.tmp.name, "start.png")
        with open(img, "wb") as f:
            f.write(PNG)
        self.run_(VID, opts={"image": img, "poll_every": 0})
        self.assertTrue(self.fx.log[0]["body"]["image"]["url"].startswith("data:image/png;base64,"))

    def test_500_once_is_retried_for_images(self):
        slept = []
        self.fx.mode = "500once"
        r = self.run_(sleep=slept.append)
        self.assertTrue(r["ok"])
        self.assertEqual(slept, [2])

    def test_raw_generate_shape(self):
        raw = xai.generate(xai.find_model(IMG), "x", {}, KEY, sleep=_nosleep, timeout=30)
        self.assertEqual(raw["files"][0]["mime"], "image/png")
        self.assertIsInstance(raw["files"][0]["bytes"], bytes)


# ------------------------------------------------------------------ errors
class ErrorTest(_Base):
    def test_401_auth(self):
        e = self.err("auth", "401")
        self.assertEqual((e.status, e.exit_code, e.lpc_code), (401, 13, "forbidden"))

    def test_wrong_key_is_auth(self):
        self.err("auth", key="xai-WRONGKEY0123456789abcdef")  # gitleaks:allow (made-up test value)

    def test_403_auth_credit_quota(self):
        self.assertEqual(self.err("auth", "403").status, 403)
        e = self.err("quota", "403credit")
        self.assertEqual(e.exit_code, 7)

    def test_429_quota(self):
        e = self.err("quota", "429")
        self.assertEqual((e.status, e.exit_code), (429, 7))

    def test_400_bad_input_and_moderation(self):
        e = self.err("bad_input", "400")
        self.assertEqual(e.exit_code, 2)
        self.assertIn("quality", e.message)
        e = self.err("refused", "400moderation")
        self.assertEqual(e.exit_code, 1)

    def test_404_not_found(self):
        self.assertEqual(self.err("not_found", "404").exit_code, 6)

    def test_500_provider_after_retries(self):
        slept = []
        e = self.err("provider", "500", sleep=slept.append)
        self.assertEqual((e.status, len(slept)), (500, 2))
        self.assertEqual(len(self.fx.log), 3)

    def test_malformed_and_broken_answers(self):
        for mode in ("malformed", "notjson", "empty", "badb64", "notimage", "httpurl"):
            with self.subTest(mode=mode):
                self.err("provider", mode)

    def test_redirect_never_followed(self):
        e = self.err("provider", "redirect")
        self.assertIn("redirect", e.message)
        self.assertEqual(self.fx.other_log, [], "the key must never reach another host")

    def test_server_text_is_scrubbed(self):
        e = self.err("bad_input", "echo_key")
        self.assertIn("***", e.message)

    def test_video_errors(self):
        o = {"poll_every": 0}
        self.assertEqual(self.err("provider", "video_failed", VID, o).job, "vid-123")
        self.err("refused", "video_moderated", VID, o)
        self.assertEqual(self.err("provider", "video_expired", VID, o).job, "vid-123")
        self.err("provider", "video_noid", VID, o)
        self.err("provider", "video_nourl", VID, o)

    def test_video_create_500_is_not_retried(self):
        slept = []
        self.err("provider", "video_500", VID, {"poll_every": 0}, sleep=slept.append)
        self.assertEqual((slept, len(self.fx.log)), ([], 1))

    def test_video_timeout_keeps_job(self):
        e = self.err("timeout", "video_pending", VID, {"poll_every": 1}, timeout=1.5, sleep=time.sleep)
        self.assertEqual((e.job, e.exit_code), ("vid-123", 11))

    def test_unreachable_is_network(self):
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_XAI_BASE": "http://127.0.0.1:9"}):
            self.assertEqual(self.err("network").exit_code, 12)

    def test_no_key(self):
        with mock.patch.dict(os.environ, {"XAI_API_KEY": ""}):
            e = self.err("no_key", key=None)
        self.assertEqual((e.exit_code, e.lpc_code), (9, "missing_dependency"))
        self.assertIn("lpc keys add xai", e.hint)
        self.assertIn("XAI_API_KEY", e.hint)
        self.assertEqual(self.fx.log, [])
        self.assertEqual(self.err("no_key", key="").exit_code, 9)

    def test_bad_key_shape_refused_before_call(self):
        self.err("auth", key="short")
        self.err("auth", key="xai-has a space in it 0123456789")
        self.assertEqual(self.fx.log, [])

    def test_unknown_model(self):
        self.assertEqual(self.err("not_found", model="own:xai/grok-nope").exit_code, 6)


class OptionTest(_Base):
    def test_bad_options_before_any_call(self):
        cases = [
            (IMG, {"n": 0}), (IMG, {"n": 11}), (IMG, {"n": True}), (IMG, {"n": 1.5}), (IMG, {"n": "x"}),
            (IMG, {"n": float("nan")}), (IMG, {"aspect_ratio": "7:5"}), (IMG, {"response_format": "png"}),
            (IMG, {"resolution": "8k"}), (IMG, {"duration": 5}), ("own:xai/grok-2-image", {"aspect_ratio": "16:9"}),
            (VID, {"duration": 0}), (VID, {"duration": 16}), (VID, {"duration": float("inf")}),
            (VID, {"duration": "six"}), (VID, {"resolution": "4k"}), (VID, {"n": 2}),
            (VID, {"image": "/no/such/file.png"}), (VID, {"image": "http://example.com/a.png"}),
            (VID, {"poll_every": -1}),
        ]
        for model, opts in cases:
            with self.subTest(model=model, opts=opts):
                self.err("bad_input", model=model, opts=opts)
        self.assertEqual(self.fx.log, [])

    def test_bad_timeout_and_prompt(self):
        with self.assertRaises(contract.MediaError) as c:
            self.run_(timeout=float("nan"))
        self.assertEqual(c.exception.code, "bad_input")
        with self.assertRaises(contract.MediaError) as c:
            self.run_(prompt="   ")
        self.assertEqual(c.exception.code, "bad_input")
        with self.assertRaises(contract.MediaError) as c:
            self.run_(prompt="x" * (xai.MAX_PROMPT + 1))
        self.assertEqual(c.exception.code, "bad_input")
        self.assertEqual(self.fx.log, [])

    def test_out_dir_checked_before_the_paid_call(self):
        f = os.path.join(self.tmp.name, "afile")
        with open(f, "w") as fh:
            fh.write("x")
        with self.assertRaises(contract.MediaError) as c:
            xai.run(IMG, "x", {}, key=KEY, out_dir=f, sleep=_nosleep)
        self.assertEqual(c.exception.code, "bad_input")
        with self.assertRaises(xai.ProviderError) as c2:
            xai.generate(IMG, "x", {"out_dir": f}, KEY, sleep=_nosleep)
        self.assertEqual(c2.exception.code, "bad_input")
        self.assertEqual(self.fx.log, [])

    def test_base_must_be_https(self):
        for b in ("http://example.com", "ftp://api.x.ai", "https://user:pw@api.x.ai", "https://api.x.ai?x=1"):
            with self.subTest(base=b), mock.patch.dict(os.environ, {"LP_MEDIAPROV_XAI_BASE": b}):
                self.err("bad_input")
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_XAI_BASE": ""}):
            self.assertEqual(xai._base(), "https://api.x.ai")

    def test_poll_url_comes_from_base_not_answer(self):
        self.assertTrue(xai._same_host(self.fx.base + "/v1/videos/x", self.fx.base))
        self.assertFalse(xai._same_host("https://evil.example/v1/videos/x", "https://api.x.ai"))


# ------------------------------------------------------------------ the real command
class CommandTest(_Base):
    def cmd(self, *args, key=KEY, extra=None):
        env = {k: v for k, v in os.environ.items()
               if not (k.endswith(("_API_KEY", "_KEY", "_TOKEN", "_SECRET")) or k.startswith("LPC_"))}
        env.update({"PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1", "LP_MEDIAPROV_NO_VAULT": "1",
                    "LP_MEDIAPROV_XAI_BASE": self.fx.base, "HOME": self.tmp.name, "LP_HOME": self.tmp.name})
        if key:
            env["XAI_API_KEY"] = key
        env.update(extra or {})
        r = subprocess.run([sys.executable, "-m", "lp.mediaprov.xai"] + list(args), capture_output=True, text=True,
                           env=env, cwd=self.tmp.name, timeout=60)
        self.assertNotIn(KEY, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        return r

    def one(self, r):
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, (r.stdout, r.stderr))
        return json.loads(lines[0])

    def test_image_json(self):
        r = self.cmd("--prompt", "a red fox", "--ratio", "1:1", "--out-dir", self.out, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = self.one(r)
        self.assertTrue(d["ok"])
        self.assertTrue(os.path.isfile(d["files"][0]["path"]))

    def test_video_human(self):
        t = time.monotonic()
        r = self.cmd("--model", "grok-imagine-video", "--prompt", "waves", "--seconds", "5", "--out-dir", self.out,
                     extra={"LPC_JSON": "0"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip().endswith(".mp4"))
        self.assertLess(time.monotonic() - t, 30)

    def test_no_key_exit_9_with_hint(self):
        r = self.cmd("--prompt", "a red fox", "--out-dir", self.out, "--json", key=None)
        self.assertEqual(r.returncode, 9)
        d = self.one(r)
        self.assertEqual((d["ok"], d["exit_code"], d["error"]["code"], d["provider_code"]),
                         (False, 9, "missing_dependency", "no_key"))
        self.assertIn("lpc keys add xai", d["error"]["hint"])
        self.assertEqual(self.fx.log, [])
        r = self.cmd("--prompt", "a red fox", "--out-dir", self.out, key=None)
        self.assertEqual(r.returncode, 9)
        self.assertIn("hint:", r.stderr)

    def test_error_exit_codes(self):
        for mode, rc in (("401", 13), ("429", 7), ("400", 2), ("404", 6), ("400moderation", 1), ("malformed", 1)):
            with self.subTest(mode=mode):
                self.fx.mode = mode
                d = self.one(self.cmd("--prompt", "x", "--out-dir", self.out, "--json"))
                self.assertEqual(d["exit_code"], rc)

    def test_usage_errors(self):
        for args in (["--prompt", "x"], ["--prompt", "x", "--out-dir", self.out, "--timeout", "nan"],
                     ["--bogus"], ["--prompt", "x", "--out-dir", self.out, "--n", "99"]):
            with self.subTest(args=args):
                r = self.cmd(*(args + ["--json"]))
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertEqual(self.one(r)["error"]["code"], "usage")
        self.assertEqual(self.fx.log, [])

    def test_list(self):
        r = self.cmd("--list", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(self.one(r)["models"]), len(xai.MODELS))


if __name__ == "__main__":
    unittest.main()
