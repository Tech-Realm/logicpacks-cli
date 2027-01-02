"""lp/mediaprov/openrouter_image.py against tests/fakes/fake_media_openrouter.py (real urllib, real sockets, loopback
only) plus the real command run as a subprocess, with a key canary that must never show up anywhere."""
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lp.mediaprov import contract  # noqa: E402
from lp.mediaprov import openrouter_image as ori  # noqa: E402
from tests.fakes.fake_media_openrouter import PNG, FakeOpenRouter, completion, tiny_png  # noqa: E402

KEY = "sk-or-v1-CANARY0123456789abcdefCANARY"  # gitleaks:allow (made-up test value)  # lp-scan: allow (made-up test value)


def _env(base):
    return {"LP_MEDIAPROV_OPENROUTER_BASE": base}


class FakeCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOpenRouter().start()
        self.addCleanup(self.fake.stop)
        p = mock.patch.dict(os.environ, _env(self.fake.base))
        p.start()
        self.addCleanup(p.stop)
        self.tmp = tempfile.mkdtemp(prefix="lp-ori-test-")

    def gen(self, model="google/gemini-2.5-flash-image", prompt="a red fox", opts=None, key=KEY, **kw):
        kw.setdefault("sleep", lambda s: None)
        return ori.generate(model, prompt, opts or {}, key, **kw)

    def err(self, *a, **kw):
        with self.assertRaises(ori.ProviderError) as cm:
            self.gen(*a, **kw)
        e = cm.exception
        self.assertNotIn(KEY, str(e) + repr(e) + json.dumps(e.job or {}))
        self.assertNotIn(KEY[:20], str(e))
        return e


class TestGenerate(FakeCase):
    def test_request_shape_and_png_out(self):
        raw = self.gen(opts={"ratio": "16:9", "seed": 7})
        self.assertEqual(len(raw["files"]), 1)
        self.assertEqual(raw["files"][0]["bytes"], PNG)
        self.assertEqual(raw["files"][0]["mime"], "image/png")
        self.assertEqual(raw["job"]["cost"], 0.0039)
        self.assertEqual(raw["job"]["model"], "own:openrouter/google/gemini-2.5-flash-image")
        r = self.fake.requests()
        self.assertEqual(len(r), 1)
        b = r[0]["body"]
        self.assertEqual(r[0]["path"], "/api/v1/chat/completions")
        self.assertTrue(r[0]["has_auth"])
        self.assertEqual(b["model"], "google/gemini-2.5-flash-image")
        self.assertEqual(b["modalities"], ["image", "text"])
        self.assertEqual(b["messages"], [{"role": "user", "content": "a red fox"}])
        self.assertEqual(b["image_config"], {"aspect_ratio": "16:9"})
        self.assertEqual(b["seed"], 7)
        self.assertFalse(b["stream"])
        self.assertEqual(r[0]["headers"].get("X-Title"), "LogicPacks lpc")

    def test_image_only_model_sends_image_modality(self):
        self.gen("black-forest-labs/flux.2-pro")
        self.assertEqual(self.fake.requests()[0]["body"]["modalities"], ["image"])

    def test_model_name_forms(self):
        for m in ("own:openrouter/google/gemini-2.5-flash-image", "openrouter/google/gemini-2.5-flash-image"):
            self.assertEqual(ori.find_model(m)["model"], "google/gemini-2.5-flash-image")

    def test_passthrough_id(self):
        raw = self.gen("somelab/new-image-model:free")
        self.assertTrue(raw["job"]["passthrough"])
        self.assertEqual(self.fake.requests()[0]["body"]["model"], "somelab/new-image-model:free")

    def test_bad_model_ids_refused_before_any_call(self):
        for m in ("", "no-slash", "a/b/c", "UPPER/Case", "../../etc", "x/y z", "vendor/" + "m" * 200, "a/b:c:d"):
            e = self.err(m)
            self.assertEqual(e.code, "not_found", m)
        self.assertEqual(self.fake.requests(), [])

    def test_two_images_and_content_parts(self):
        self.assertEqual(len(self.gen("test/two-images")["files"]), 2)
        self.assertEqual(self.gen("test/content-part")["files"][0]["bytes"], PNG)

    def test_https_link_returned_as_url(self):
        f = self.gen("test/https-link")["files"][0]
        self.assertEqual(f["url"], "https://img.example.invalid/a.png")

    def test_n_makes_calls(self):
        raw = self.gen(opts={"n": 3})
        self.assertEqual(len(raw["files"]), 3)
        self.assertEqual(len(self.fake.requests()), 3)
        self.assertAlmostEqual(raw["job"]["cost"], 0.0117)

    def test_later_call_failure_keeps_first_images(self):
        self.fake.script(200, completion("m"))
        self.fake.script(402, {"error": {"code": 402, "message": "Insufficient credits"}})
        raw = self.gen(opts={"n": 2})
        self.assertEqual(len(raw["files"]), 1)
        self.assertEqual(raw["job"]["calls"][-1], {"error": "quota"})

    def test_input_images(self):
        p = os.path.join(self.tmp, "in.png")
        with open(p, "wb") as f:
            f.write(tiny_png(1, 2, 3))
        self.gen(opts={"images": [p, "https://x.example/ref.jpg"]})
        content = self.fake.requests()[0]["body"]["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "a red fox"})
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(content[1]["image_url"]["url"].split(",", 1)[1]), tiny_png(1, 2, 3))
        self.assertEqual(content[2]["image_url"]["url"], "https://x.example/ref.jpg")

    def test_bad_inputs_before_any_call(self):
        cases = [({"ratio": "7:5"}, "bad_input"), ({"n": 0}, "bad_input"), ({"n": 5}, "bad_input"),
                 ({"n": True}, "bad_input"), ({"n": 1.5}, "bad_input"), ({"images": ["/no/such/file.png"]}, "bad_input"),
                 ({"images": ["http://plain.example/a.png"]}, "bad_input"), ({"images": [b"notanimage"]}, "bad_input"),
                 ({"images": [PNG] * 5}, "bad_input"), ({"modalities": "text"}, "bad_input"),
                 ({"seed": -1}, "bad_input")]
        for opts, code in cases:
            self.assertEqual(self.err(opts=opts).code, code, opts)
        self.assertEqual(self.err(prompt="  ").code, "bad_input")
        self.assertEqual(self.err("openai/gpt-5-image", opts={"ratio": "16:9"}).code, "bad_input")
        self.assertEqual(self.fake.requests(), [])

    def test_bad_keys_before_any_call(self):
        for k in (None, "", "   ", "short", "sk-or has space", "sk-or-\u00e9\u00e9\u00e9\u00e9\u00e9\u00e9", b"\xff\xfe-bytes-key"):
            with self.assertRaises(ori.ProviderError) as cm:
                self.gen(key=k)
            self.assertEqual(cm.exception.code, "auth")
        self.assertEqual(self.fake.requests(), [])


class TestErrors(FakeCase):
    def test_status_contract(self):
        table = [
            (401, {"error": {"code": 401, "message": "User not found. " + KEY}}, "auth"),
            (403, {"error": {"code": 403, "message": "Key disabled"}}, "auth"),
            (402, {"error": {"code": 402, "message": "Insufficient credits"}}, "quota"),
            (403, {"error": {"code": 403, "message": "Your chosen model requires moderation and your input was flagged",
                             "metadata": {"reasons": ["violence"], "flagged_input": "..."}}}, "refused"),
            (400, {"error": {"code": 400, "message": "Invalid parameter"}}, "bad_input"),
            (404, {"error": {"code": 404, "message": "No endpoints found that support image output"}}, "not_found"),
            (408, {"error": {"code": 408, "message": "timeout"}}, "timeout"),
            (500, {"error": {"code": 500, "message": "boom"}}, "provider"),
            (302, b"", "provider"),
        ]
        for st, body, code in table:
            self.fake.reset()
            for _ in range(3):
                self.fake.script(st, body, {"Location": "https://evil.example/"} if st == 302 else None)
            e = self.err(opts={"retries": 0})
            self.assertEqual((e.code, e.status), (code, st), body)

    def test_429_retries_then_quota(self):
        self.fake.script(429, {"error": {"code": 429, "message": "slow down"}}, {"Retry-After": "1"})
        raw = self.gen()
        self.assertEqual(raw["job"]["calls"][0]["attempts"], 2)
        self.fake.reset()
        for _ in range(3):
            self.fake.script(429, {"error": {"code": 429, "message": "slow down"}})
        self.assertEqual(self.err().code, "quota")

    def test_errors_inside_a_200(self):
        self.fake.script(200, {"error": {"code": 402, "message": "Insufficient credits"}})
        self.assertEqual(self.err().code, "quota")
        self.fake.script(200, {"choices": [{"error": {"code": 400, "message": "SAFETY: blocked"},
                                            "message": {"role": "assistant", "content": ""}}]})
        self.assertEqual(self.err().code, "refused")

    def test_filtered_text_only_and_broken_answers(self):
        self.assertEqual(self.err("test/filtered").code, "refused")
        e = self.err("test/text-only")
        self.assertEqual(e.code, "provider")
        self.assertIn("may not draw images", str(e))
        broken = [b"not json", b"[]", {"choices": []}, {"choices": ["x"]},
                  {"choices": [{"message": {"images": [{"image_url": {"url": "data:image/png;base64,@@@"}}]}}]},
                  {"choices": [{"message": {"images": [{"image_url": {"url": "data:image/png,rawnotb64"}}]}}]},
                  {"choices": [{"message": {"images": [{"image_url": {"url": "http://plain.example/a.png"}}]}}]},
                  {"choices": [{"message": {"images": [{"image_url": {"url": "data:;base64,AAAA"}}]}}]}]
        for b in broken:
            self.fake.script(200, b)
            self.assertEqual(self.err().code, "provider", b)

    def test_unreachable_is_network_and_slow_is_timeout(self):
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_OPENROUTER_BASE": "http://127.0.0.1:1/api/v1"}):
            self.assertEqual(self.err().code, "network")
        self.assertEqual(self.err("test/slow", timeout=0.5 + 0.5).code, "timeout")

    def test_base_url_rules(self):
        for b, ok in (("https://openrouter.ai/api/v1", True), ("http://127.0.0.1:9/api/v1", True),
                      ("http://localhost:9/api/v1", True), ("http://openrouter.ai/api/v1", False),
                      ("ftp://x/api", False), ("nonsense", False)):
            env = {"LP_MEDIAPROV_OPENROUTER_BASE": b}
            if ok:
                self.assertEqual(ori.base(env), b)
            else:
                with self.assertRaises(ori.ProviderError) as cm:
                    ori.base(env)
                self.assertEqual(cm.exception.code, "bad_input")
        self.assertEqual(ori.base({"OPENROUTER_BASE_URL": "http://127.0.0.1:5/api/v1/"}), "http://127.0.0.1:5/api/v1")
        self.assertEqual(ori.base({}), "https://openrouter.ai/api/v1")

    def test_keyed_call_never_follows_redirects(self):
        for _ in range(2):
            self.fake.script(307, b"", {"Location": self.fake.base + "/chat/completions"})
        self.assertEqual(self.err(opts={"retries": 0}).code, "provider")
        self.assertEqual(len(self.fake.requests()), 1)


class TestContract(FakeCase):
    def test_result_through_the_shared_contract(self):
        raw = self.gen(opts={"n": 2})
        res = contract.result_from(raw, "openrouter", raw["job"]["model"], "image", self.tmp, contract.secrets_of(KEY))
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["files"]), 2)
        for f in res["files"]:
            self.assertTrue(f["path"].endswith(".png"))
            with open(f["path"], "rb") as fh:
                self.assertEqual(fh.read(), PNG)
        self.assertNotIn(KEY, json.dumps(res))

    def test_errors_map_to_lpc_exit_codes(self):
        want = {402: ("quota", 7), 401: ("auth", 13), 404: ("not_found", 6), 400: ("bad_input", 2)}
        for st, (code, exitc) in want.items():
            self.fake.reset()
            self.fake.script(st, {"error": {"code": st, "message": "x " + KEY}})
            try:
                self.gen(opts={"retries": 0})
            except ori.ProviderError as e:
                me = contract.error_from(e, "openrouter", "own:openrouter/x", contract.secrets_of(KEY))
            self.assertEqual((me.code, me.exit_code), (code, exitc))
            self.assertNotIn(KEY, json.dumps(me.to_dict()))

    def test_surface_like_the_siblings(self):
        self.assertEqual(ori.PROVIDER["keys"], ["OPENROUTER_API_KEY"])
        for m in ori.MODELS:
            self.assertTrue(m["id"].startswith("own:openrouter/"))
            self.assertEqual(m["kind"], "image")
            self.assertTrue(ori.PASSTHROUGH.match(m["model"]))
        self.assertTrue(set(ori.CODES) <= set(contract.CODES))


class TestCommand(unittest.TestCase):
    """The real command, a real process, the fake over loopback; the key canary must not appear in any output."""

    @classmethod
    def setUpClass(cls):
        cls.fake = FakeOpenRouter().start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def run_cmd(self, *args, key=KEY):
        env = dict(os.environ, LP_MEDIAPROV_OPENROUTER_BASE=self.fake.base, LP_MEDIAPROV_NO_VAULT="1",
                   PYTHONPATH=ROOT + os.pathsep + os.environ.get("PYTHONPATH", ""))
        env.pop("OPENROUTER_API_KEY", None)
        if key is not None:
            env["OPENROUTER_API_KEY"] = key
        p = subprocess.run([sys.executable, "-m", "lp.mediaprov.openrouter_image"] + list(args), env=env, cwd=ROOT,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        out, err = p.stdout.decode(), p.stderr.decode()
        for s in (out, err):
            self.assertNotIn(KEY, s)
            self.assertNotIn(KEY[6:22], s)
            self.assertNotIn("Traceback", s)
        return p.returncode, out, err

    def test_gen_json_writes_a_real_png(self):
        d = tempfile.mkdtemp(prefix="lp-ori-e2e-")
        rc, out, _ = self.run_cmd("gen", "a red fox", "--ratio", "1:1", "--out-dir", d, "--json")
        self.assertEqual(rc, 0, out)
        res = json.loads(out)
        self.assertEqual(res["provider"], "openrouter")
        self.assertEqual(res["route"], "own")
        with open(res["files"][0]["path"], "rb") as f:
            self.assertEqual(f.read(), PNG)
        self.assertTrue(os.path.dirname(res["files"][0]["path"]) == d)

    def test_gen_plain_prints_paths(self):
        d = tempfile.mkdtemp(prefix="lp-ori-e2e-")
        rc, out, _ = self.run_cmd("gen", "two foxes", "--model", "test/two-images", "--out-dir", d)
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.split()), 2)

    def test_exit_codes(self):
        rc, out, _ = self.run_cmd("gen", "x", "--json", key=None)
        self.assertEqual((rc, json.loads(out)["provider_code"]), (9, "no_key"))
        self.fake.script(402, {"error": {"code": 402, "message": "Insufficient credits for " + KEY}})
        rc, out, _ = self.run_cmd("gen", "x", "--json")
        self.assertEqual((rc, json.loads(out)["error"]["code"]), (7, "limit"))
        self.fake.script(401, {"error": {"code": 401, "message": "bad key " + KEY}})
        rc, out, err = self.run_cmd("gen", "x")
        self.assertEqual(rc, 13)
        self.assertIn("error:", err)
        rc, out, _ = self.run_cmd("gen", "x", "--model", "not an id", "--json")
        self.assertEqual(rc, 6)
        rc, out, _ = self.run_cmd("gen", "x", "--n", "9", "--json")
        self.assertEqual(rc, 2)
        rc, out, _ = self.run_cmd("gen", "x", "--model", "test/filtered", "--json")
        self.assertEqual((rc, json.loads(out)["provider_code"]), (1, "refused"))

    def test_list(self):
        rc, out, _ = self.run_cmd("list", "--json")
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(json.loads(out)["models"]), 4)
        self.assertTrue(all(r["has_auth"] is True for r in self.fake.requests()))


if __name__ == "__main__":
    unittest.main()
