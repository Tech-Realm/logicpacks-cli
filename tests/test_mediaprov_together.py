"""lp/mediaprov/together.py (Together AI FLUX images, own key) against tests/fakes/fake_media_together.py.

Real urllib, real sockets on 127.0.0.1, no network, nothing paid. Covers: success (b64_json and url answers; the url
download carries no key), auth, quota (402, 429 with and without a retry), refused (422 NSFW, 200 flagged), bad_input
(steps / size / n / seed / format / image checked BEFORE any request), timeout, network, malformed answers, the key
never in any output, no keyed redirect, the shared contract (error_from / result_from / exit codes), and the real
command end to end (python -m lp.mediaprov.together gen --json in a subprocess against the fake in another process).
Stdlib unittest (pytest runs it too).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract  # noqa: E402
from lp.mediaprov import together as tg  # noqa: E402
from tests.fakes.fake_media_together import KEY, PNG, FakeTogether  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = FakeTogether().start()
        self.addCleanup(self.fake.stop)
        p = mock.patch.dict(os.environ, {"LP_MEDIAPROV_TOGETHER_BASE": self.fake.base})
        p.start()
        self.addCleanup(p.stop)
        self.tmp = tempfile.mkdtemp(prefix="lpc-together-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def gen(self, prompt="a red fox", opts=None, model="flux-schnell", key=KEY, **kw):
        kw.setdefault("sleep", lambda s: None)
        return tg.generate(model, prompt, opts or {}, key, **kw)

    def err(self, code, *a, **kw):
        with self.assertRaises(tg.ProviderError) as c:
            self.gen(*a, **kw)
        self.assertEqual(c.exception.code, code, str(c.exception))
        self.assertNotIn(KEY, str(c.exception))
        self.assertNotIn(KEY, repr(c.exception))
        return c.exception


# ------------------------------------------------------------------ success
class SuccessTest(Base):
    def test_b64_answer_gives_bytes_and_the_request_is_right(self):
        r = self.gen(opts={"steps": 6, "size": "1344x768", "seed": 7, "negative": "blur"})
        self.assertEqual(len(r["files"]), 1)
        self.assertEqual(r["files"][0]["bytes"], PNG)
        self.assertEqual(r["files"][0]["mime"], "image/png")
        req = self.fake.seen[-1]
        self.assertEqual(req["headers"]["authorization"], "Bearer " + KEY)
        b = req["body"]
        self.assertEqual(b["model"], "black-forest-labs/FLUX.1-schnell")
        self.assertEqual((b["width"], b["height"], b["steps"], b["seed"], b["n"]), (1344, 768, 6, 7, 1))
        self.assertEqual(b["negative_prompt"], "blur")
        self.assertEqual(b["response_format"], "base64")
        self.assertEqual(r["job"]["id"], "tgr-0001")
        self.assertEqual(r["job"]["model"], "own:together/flux-schnell")
        self.assertNotIn(KEY, json.dumps(r["job"]))

    def test_defaults(self):
        self.gen(model="own:together/flux-dev")
        b = self.fake.seen[-1]["body"]
        self.assertEqual((b["width"], b["height"], b["steps"], b["n"]), (1024, 1024, 28, 1))
        self.gen(model="black-forest-labs/FLUX.1.1-pro", opts={"ratio": "16:9"})
        b = self.fake.seen[-1]["body"]
        self.assertNotIn("steps", b)
        self.assertEqual((b["width"], b["height"]), (1344, 768))

    def test_n_images(self):
        r = self.gen(opts={"n": 3})
        self.assertEqual(len(r["files"]), 3)
        self.assertEqual(self.fake.seen[-1]["body"]["n"], 3)

    def test_url_answer_is_downloaded_by_the_contract_without_the_key(self):
        r = self.gen(opts={"response_format": "url", "n": 2})
        self.assertEqual(self.fake.seen[-1]["body"]["response_format"], "url")
        self.assertTrue(all("url" in f and "bytes" not in f for f in r["files"]))
        self.assertEqual(self.fake.downloads, [], "the adapter alone downloads nothing")
        res = contract.result_from(r, "together", "own:together/flux-schnell", "image", self.tmp,
                                   contract.secrets_of(KEY), started=time.monotonic(), label="Together AI")
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["files"]), 2)
        for f in res["files"]:
            with open(f["path"], "rb") as fh:
                self.assertEqual(fh.read(), PNG)
            self.assertEqual(f["mime"], "image/png")
        self.assertEqual(len(self.fake.downloads), 2)
        for d in self.fake.downloads:
            self.assertNotIn("authorization", d["headers"])
            self.assertNotIn(KEY, json.dumps(d["headers"]))

    def test_url_answer_with_download_fetches_without_the_key(self):
        r = self.gen(opts={"response_format": "url", "download": True})
        self.assertEqual(r["files"][0]["bytes"], PNG)
        self.assertTrue(r["files"][0]["url"].startswith(self.fake.base))
        self.assertEqual(len(self.fake.downloads), 1)
        self.assertNotIn("authorization", self.fake.downloads[0]["headers"])

    def test_b64_answer_through_the_contract(self):
        r = self.gen()
        res = contract.result_from(r, "together", "own:together/flux-schnell", "image", self.tmp,
                                   contract.secrets_of(KEY), label="Together AI")
        self.assertEqual(res["job"], "tgr-0001")
        self.assertEqual(res["route"], "own")
        self.assertEqual(res["files"][0]["bytes"], len(PNG))
        self.assertTrue(res["files"][0]["path"].endswith(".png"))

    def test_kontext_takes_an_image_url(self):
        self.gen(model="flux-kontext-pro", opts={"image_url": "https://example.com/in.png"})
        b = self.fake.seen[-1]["body"]
        self.assertEqual(b["image_url"], "https://example.com/in.png")
        self.assertEqual(b["model"], "black-forest-labs/FLUX.1-kontext-pro")

    def test_one_flagged_image_is_dropped(self):
        r = self.gen("a fox FLAGONE", opts={"n": 2})
        self.assertEqual(len(r["files"]), 1)
        self.assertEqual(r["job"]["held_unsafe"], 1)

    def test_rate_limit_is_retried_once(self):
        slept = []
        r = self.gen("a fox RATE", sleep=slept.append)
        self.assertEqual(len(r["files"]), 1)
        self.assertEqual(r["job"]["attempts"], 2)
        self.assertEqual(slept, [0.0])


# ------------------------------------------------------------------ errors
class ErrorTest(Base):
    def test_auth(self):
        e = self.err("auth", key="tgp_v1_WRONGKEY-abcdefghijklmnop")  # gitleaks:allow (made-up test value)
        self.assertEqual(e.status, 401)
        self.assertNotIn("WRONGKEY-abcdefghijklmnop", str(e), "the fake echoes the key; it must be scrubbed")

    def test_key_checked_before_any_call(self):
        for bad in (None, "", "   ", "short", "has space inside-0123456789", "line\nbreak-0123456789", "kéy-0123456789",
                    b"\xff\xfe-0123456789"):
            self.err("auth", key=bad)
        self.assertEqual(self.fake.seen, [])
        m = contract.error_from(self.err("auth", key=None), "together", secrets=())
        self.assertEqual(m.code, "no_key")

    def test_quota(self):
        self.assertEqual(self.err("quota", "x NOCREDIT").status, 402)
        self.assertEqual(self.err("quota", "x RATEALL").status, 429)
        n = len(self.fake.seen)
        self.err("quota", "x RATEALL", opts={"retries": 0})
        self.assertEqual(len(self.fake.seen), n + 1)

    def test_refused_422_nsfw(self):
        e = self.err("refused", "x REFUSE")
        self.assertEqual(e.status, 422)

    def test_refused_all_flagged(self):
        e = self.err("refused", "x FLAGALL", opts={"n": 2})
        self.assertEqual(e.job, "tgr-0001")

    def test_bad_input_before_the_paid_call(self):
        cases = [
            {"steps": 13}, {"steps": 0}, {"steps": "many"}, {"steps": 2.5}, {"steps": True},
            {"size": "1000x1000"}, {"size": "100x100"}, {"size": "4096x1024"}, {"size": "big"}, {"size": "1024x768",
                                                                                                 "width": 512},
            {"width": 1024}, {"ratio": "7:5"}, {"n": 0}, {"n": 5}, {"n": "two"}, {"seed": -1}, {"seed": 2 ** 33},
            {"response_format": "png"}, {"image_url": "https://example.com/a.png"}, {"retries": -1},
            {"negative": 5},
        ]
        for opts in cases:
            with self.subTest(opts=opts):
                self.err("bad_input", opts=opts)
        self.err("bad_input", model="flux-1.1-pro", opts={"steps": 4})
        self.err("bad_input", model="flux-1.1-pro", opts={"size": "1792x1024"})
        self.err("bad_input", model="flux-kontext-pro", opts={"image_url": "http://example.com/a.png"})
        self.err("bad_input", model="nope")
        self.err("bad_input", prompt="   ")
        self.err("bad_input", prompt="x" * 5000)
        self.err("bad_input", timeout=0)
        self.err("bad_input", timeout="soon")
        self.assertEqual(self.fake.seen, [], "nothing was sent for a bad option")
        e = self.err("bad_input", opts={"steps": 99}, key=None)
        self.assertIn("steps", str(e), "a bad option shows before the missing key")

    def test_bad_request_from_the_server(self):
        self.assertEqual(self.err("bad_input", "x BADREQ").status, 400)

    def test_bad_base_url(self):
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_TOGETHER_BASE": "http://example.com"}):
            self.err("bad_input")
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_TOGETHER_BASE": "ftp://x"}):
            self.err("bad_input")
        self.assertEqual(self.fake.seen, [])

    def test_timeout(self):
        t0 = time.monotonic()
        self.err("timeout", "x SLOW", timeout=0.3)
        self.assertLess(time.monotonic() - t0, 1.9)

    def test_network(self):
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_TOGETHER_BASE": "http://127.0.0.1:%d" % _free_port()}):
            e = self.err("network")
        self.assertEqual(contract.error_from(e, "together").exit_code, 12)

    def test_malformed(self):
        self.err("provider", "x MALFORMED")
        self.err("provider", "x NODATA")
        self.err("provider", "x BADB64")
        self.err("provider", "x HTTPURL", opts={"response_format": "url"})
        self.assertEqual(self.err("provider", "x BOOM").status, 500)

    def test_malformed_via_injected_http(self):
        for body in (b"[]", b'{"data": "x"}', b'{"data": [1]}', b'{"data": [{"index": 0}]}',
                     b'{"data": [{"b64_json": ""}]}'):
            with self.subTest(body=body):
                self.err("provider", http=lambda *a, b=body: (200, {}, b))

    def test_redirect_is_not_followed_with_the_key(self):
        e = self.err("provider", "x REDIRECT")
        self.assertEqual(e.status, 302)
        self.assertEqual(len(self.fake.seen), 1)

    def test_injected_transport_errors(self):
        def raiser(exc):
            def h(*a):
                raise exc
            return h
        self.err("timeout", http=raiser(socket.timeout("t")))
        self.err("network", http=raiser(ConnectionRefusedError(61, "refused")))
        import urllib.error
        self.err("network", http=raiser(urllib.error.URLError("no route " + KEY)))
        self.err("provider", http=raiser(ValueError("Invalid header value b'Bearer %s'" % KEY)))


# ------------------------------------------------------------------ the shared contract
class ContractTest(Base):
    def test_every_error_maps_to_the_shared_error(self):
        want = {"x REFUSE": ("refused", 1), "x NOCREDIT": ("quota", 7), "x BADREQ": ("bad_input", 2),
                "x MALFORMED": ("provider", 1)}
        for prompt, (code, ex) in want.items():
            with self.subTest(prompt=prompt):
                with self.assertRaises(tg.ProviderError) as c:
                    self.gen(prompt)
                m = contract.error_from(c.exception, "together", "own:together/flux-schnell",
                                        contract.secrets_of(KEY), label="Together AI", keys=tg.PROVIDER["keys"])
                self.assertEqual((m.code, m.exit_code), (code, ex))
                self.assertEqual(set(m.to_dict()), {"code", "message", "hint", "provider", "model", "status", "job"})
        with self.assertRaises(tg.ProviderError) as c:
            self.gen(key="tgp_v1_WRONGKEY-abcdefghijklmnop")  # gitleaks:allow (made-up test value)
        self.assertEqual(contract.error_from(c.exception, "together").exit_code, 13)

    def test_surface(self):
        self.assertEqual(tg.PROVIDER["id"], "together")
        self.assertEqual(tg.PROVIDER["keys"], ["TOGETHER_API_KEY"])
        self.assertTrue(set(tg.CODES) <= set(contract.CODES))
        ids = [m["id"] for m in tg.MODELS]
        self.assertEqual(len(ids), len(set(ids)))
        for m in tg.MODELS:
            self.assertTrue(m["id"].startswith("own:together/"))
            self.assertEqual((m["provider"], m["kind"]), ("together", "image"))
            self.assertTrue(m["together"].startswith("black-forest-labs/FLUX"))
            self.assertIs(tg.find_model(m["id"]), m)
            for r in m["ratios"]:
                w, h = tg._SIZES[r]
                self.assertTrue(w <= m["max_side"] and h <= m["max_side"] and not w % 16 and not h % 16, (m["id"], r))
        self.assertIn("WIRING", tg.__doc__)


# ------------------------------------------------------------------ the real command, end to end
class CommandE2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        port = _free_port()
        cls.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "fakes", "fake_media_together.py"),
                                     str(port)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        line = cls.proc.stdout.readline()
        assert line.startswith("ready "), line
        cls.base = line.split()[1]

    @classmethod
    def tearDownClass(cls):
        cls.proc.kill()
        cls.proc.wait(10)
        cls.proc.stdout.close()

    def run_cmd(self, *args, key=KEY):
        env = {k: v for k, v in os.environ.items()
               if not (k.endswith(("_API_KEY", "_KEY", "_TOKEN", "_SECRET")) or k.startswith("LP_MEDIAPROV_"))}
        env.update({"LP_MEDIAPROV_TOGETHER_BASE": self.base, "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1"})
        if key is not None:
            env["TOGETHER_API_KEY"] = key
        p = subprocess.run([sys.executable, "-m", "lp.mediaprov.together", "gen"] + list(args), env=env, cwd=ROOT,
                           capture_output=True, text=True, timeout=60)
        self.assertNotIn(KEY, p.stdout + p.stderr)
        return p

    def test_gen_b64_json(self):
        out = tempfile.mkdtemp(prefix="lpc-together-e2e-")
        self.addCleanup(shutil.rmtree, out, True)
        p = self.run_cmd("--model", "flux-schnell", "--prompt", "a red fox", "--out", out, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout)
        self.assertTrue(r["ok"])
        self.assertEqual(r["provider"], "together")
        f = r["files"][0]
        self.assertTrue(f["path"].startswith(out))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), PNG)

    def test_gen_url_human(self):
        out = tempfile.mkdtemp(prefix="lpc-together-e2e-")
        self.addCleanup(shutil.rmtree, out, True)
        p = self.run_cmd("--model", "flux-dev", "--prompt", "a fox", "--format", "url", "--out", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        path = p.stdout.strip()
        self.assertTrue(path.startswith(out) and os.path.getsize(path) == len(PNG))

    def test_errors_carry_exit_codes(self):
        cases = [(("--prompt", "x REFUSE"), KEY, "refused", 1), (("--prompt", "x NOCREDIT"), KEY, "quota", 7),
                 (("--prompt", "x", "--steps", "40"), KEY, "bad_input", 2),
                 (("--prompt", "x"), "tgp_v1_WRONGKEY-abcdefghijklmnop", "auth", 13),
                 (("--prompt", "x"), None, "no_key", 9)]
        for args, key, code, ex in cases:
            with self.subTest(code=code):
                p = self.run_cmd("--model", "flux-schnell", "--json", *args, key=key)
                self.assertEqual(p.returncode, ex, p.stdout + p.stderr)
                d = json.loads(p.stdout)
                self.assertEqual((d["ok"], d["code"], d["exit"]), (False, code, ex))
                self.assertNotIn("WRONGKEY-abcdefghijklmnop", p.stdout)


if __name__ == "__main__":
    unittest.main()
