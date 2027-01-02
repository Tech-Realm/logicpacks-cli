"""lpc gen and own-key media (lp/ownmedia.py, lp/lpc/cmd_gen.py, lp/studio.py's own path) against stand-in providers
(tests/fake_media_providers.py): OpenAI, Google, Replicate and fal, pictures and video. Nothing is paid, no network.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from fake_media_providers import KEYS, MP4, Fake, png  # noqa: E402
from lp import ownmedia, studio  # noqa: E402
from lp.util import LpError  # noqa: E402

PROVIDER_ENV = ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "REPLICATE_API_TOKEN", "REPLICATE_API_KEY", "FAL_KEY", "FAL_API_KEY",
                "LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL", "LP_OWN_MODELS")


def _closed_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = Fake().start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-gen-")
        env = {k: v for k, v in os.environ.items() if k not in PROVIDER_ENV}
        env.update(self.fake.env(), LP_HOME=os.path.join(self.tmp, "lphome"), LP_OWN_TICK="0.01")
        # lpc's background API probe (lp/lpc/api.py --probe) goes to a closed 127.0.0.1 port, never api.logicpacks.io
        dead = "http://127.0.0.1:%d" % _closed_port()
        env.setdefault("LPC_API_BASE", dead)
        env.setdefault("LP_REGISTRY", dead)
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, self.cwd)
        del self.fake.seen[:]

    def last(self, path_part, method=None):
        return [r for r in self.fake.seen if path_part in r["path"] and method in (None, r["method"])][-1]

    def magic(self, path):
        with open(path, "rb") as f:
            return f.read(12)


class Catalog(Base):
    def test_lp_and_m70_have_the_same_models(self):
        p = os.path.join(ROOT, "deployd/m-init/m70/web/own_models.json")
        if not os.path.exists(p):
            self.skipTest("Creative Studio source not in this tree (the public export)")
        with open(p, encoding="utf-8") as f:
            m70 = json.load(f)
        with open(os.path.join(ROOT, "lp/own_media_models.json"), encoding="utf-8") as f:
            lp = json.load(f)
        self.assertEqual(lp, m70, "copy deployd/m-init/m70/web/own_models.json to lp/own_media_models.json")

    def test_only_providers_with_a_key_are_listed(self):
        os.environ.pop("FAL_KEY")
        os.environ.pop("OPENAI_API_KEY")
        provs = {m["provider"] for m in ownmedia.models()}
        self.assertEqual(provs, {"google", "replicate"})
        self.assertTrue(all(m["own"] and m["local_own"] and m["credits"] == {} for m in ownmedia.models()))
        os.environ["GOOGLE_API_KEY"] = os.environ.pop("GEMINI_API_KEY")          # either name works
        self.assertIn("google", {m["provider"] for m in ownmedia.models("image")})

    def test_keys_come_from_the_vault_too(self):
        os.environ.pop("FAL_KEY")

        class V:
            def meta(self):
                return {"FAL_KEY": {"hint": "fal...cdef"}}

            def get(self, n):
                return KEYS["fal"] if n == "FAL_KEY" else None
        with mock.patch("lp.keycmds._vault", return_value=V()):
            self.assertEqual(ownmedia.keys()["fal"], KEYS["fal"])
        self.assertNotIn("fal", ownmedia.keys())


class Images(Base):
    def test_openai_picture_with_its_size_and_quality(self):
        d = ownmedia.image("a red fox", "own:openai/gpt-image-1-mini", "3:2")
        self.assertTrue(os.path.realpath(d["file"]).startswith(os.path.join(os.path.realpath(self.tmp), "creative", "images")) or "creative/images" in d["file"], d)
        self.assertTrue(d["file"].endswith("-a-red-fox.png"))
        self.assertEqual(self.magic(d["file"])[:8], b"\x89PNG\r\n\x1a\n")
        b = self.last("/images/generations")["body"]
        self.assertEqual((b["model"], b["size"], b["quality"], b["n"]), ("gpt-image-1-mini", "1536x1024", "low", 1))
        self.assertEqual((d["own_key"], d["credits"], d["provider"]), (True, 0, "openai"))

    def test_openai_references_go_to_edits(self):
        ref = os.path.join(self.tmp, "r.png")
        with open(ref, "wb") as f:
            f.write(png())
        out = os.path.join(self.tmp, "o.png")
        ownmedia.image("same style", "own:openai/gpt-image-2", None, out, [ownmedia.ref_of(ref)])
        r = self.last("/images/edits")
        self.assertTrue(r["ctype"].startswith("multipart/form-data; boundary="))
        self.assertIn('name="image[]"; filename="ref0.png"', r["raw_head"])
        self.assertIn('name="model"\r\n\r\ngpt-image-2', r["raw_head"])
        self.assertTrue(os.path.isfile(out))

    def test_gemini_and_imagen(self):
        d = ownmedia.image("a boat", "own:google/gemini-2.5-flash-image", "16:9")
        b = self.last(":generateContent")["body"]
        self.assertEqual(b["generationConfig"], {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "16:9"}})
        self.assertEqual(self.magic(d["file"])[:4], b"\x89PNG")
        d = ownmedia.image("a boat", "own:google/imagen-4.0-fast-generate-001", "9:16")
        self.assertEqual(self.last(":predict")["body"]["parameters"], {"sampleCount": 1, "aspectRatio": "9:16"})
        self.assertTrue(os.path.getsize(d["file"]) > 20)

    def test_gemini_says_why_it_made_none(self):
        with self.assertRaises(LpError) as c:
            ownmedia.image("BLOCK this", "own:google/gemini-2.5-flash-image")
        self.assertIn("Google made no picture (prohibited content)", str(c.exception))

    def test_replicate_waits_then_fetches_without_the_key(self):
        d = ownmedia.image("a cat", "own:replicate/black-forest-labs/flux-schnell", "1:1")
        r = self.last("/predictions")
        self.assertEqual((r["prefer"], r["body"]["input"]["aspect_ratio"], r["body"]["input"]["output_format"]), ("wait=55", "1:1", "png"))
        f = self.last("/files/")
        self.assertFalse(f["auth"], "the key went to a public file address")
        self.assertEqual(self.magic(d["file"])[:4], b"\x89PNG")

    def test_replicate_slow_job_is_asked_again(self):
        d = ownmedia.image("SLOW cat", "own:replicate/google/nano-banana-2-lite")
        looks = [r for r in self.fake.seen if r["path"].startswith("/replicate/v1/predictions/")]
        self.assertGreaterEqual(len(looks), 2)
        self.assertTrue(os.path.isfile(d["file"]))

    def test_replicate_refs_inline_and_big_ones_uploaded(self):
        small = os.path.join(self.tmp, "s.png")
        with open(small, "wb") as f:
            f.write(png())
        big = os.path.join(self.tmp, "b.png")
        with open(big, "wb") as f:
            f.write(png() + b"\x00" * (300 * 1024))
        ownmedia.image("mix", "own:replicate/google/nano-banana-2", None, None, [ownmedia.ref_of(small), ownmedia.ref_of(big)])
        inp = self.last("/models/google/nano-banana-2/predictions")["body"]["input"]
        self.assertTrue(inp["image_input"][0].startswith("data:image/png;base64,"))
        self.assertTrue(inp["image_input"][1].endswith("/replicate/v1/files/file1"))
        self.assertEqual(self.last("/replicate/v1/files")["method"], "POST")

    def test_fal_picture_comes_back_as_jpeg(self):
        d = ownmedia.image("a dog", "own:fal/fal-ai/flux/schnell", "16:9")
        self.assertEqual(self.last("/fal/fal-ai/flux/schnell")["body"]["image_size"], "landscape_16_9")
        self.assertTrue(d["file"].endswith(".jpg"), d["file"])
        self.assertEqual(self.magic(d["file"])[:3], b"\xff\xd8\xff")

    def test_fal_job_address_elsewhere_never_gets_the_key(self):
        with self.assertRaises(LpError) as c:
            ownmedia.image("EVIL dog", "own:fal/fal-ai/flux/schnell")
        self.assertIn("usual job addresses", str(c.exception))
        self.assertFalse(any("evil" in r["path"] for r in self.fake.seen))

    def test_a_bad_key_is_said_without_the_key(self):
        os.environ["OPENAI_API_KEY"] = "sk-wrong-key-0123456789zyxwvu"  # lp-scan: allow (made-up test value)
        with self.assertRaises(ownmedia.ProviderError) as c:
            ownmedia.image("x", "own:openai/gpt-image-1-mini")
        e = str(c.exception)
        self.assertIn("OpenAI refused your key", e)
        self.assertNotIn("0123456789zyx", e)
        self.assertNotIn("sk-wrong", e)
        self.assertEqual(c.exception.code, "byok_key")

    def test_refused_and_failed(self):
        with self.assertRaises(ownmedia.ProviderError) as c:
            ownmedia.image("REFUSE this", "own:openai/gpt-image-1-mini")
        self.assertIn("refused this request (OpenAI said: Your request was rejected by the safety system.)", str(c.exception))
        with self.assertRaises(ownmedia.ProviderError) as c:
            ownmedia.image("FAIL this", "own:replicate/black-forest-labs/flux-schnell")
        self.assertIn("Replicate could not make this: E005", str(c.exception))
        with self.assertRaises(ownmedia.ProviderError) as c:
            ownmedia.image("FAIL this", "own:fal/fal-ai/nano-banana")
        self.assertIn("the model could not make this", str(c.exception))

    def test_no_key_says_how_to_add_one(self):
        os.environ.pop("FAL_KEY")
        with self.assertRaises(LpError) as c:
            ownmedia.image("x", "own:fal/fal-ai/flux/schnell")
        self.assertIn("lp keys add FAL_KEY", str(c.exception))

    def test_unknown_model_and_shape(self):
        with self.assertRaises(LpError):
            ownmedia.image("x", "own:openai/nope")
        with self.assertRaises(LpError) as c:
            ownmedia.image("x", "own:openai/gpt-image-1-mini", "21:9")
        self.assertIn("takes the shapes", str(c.exception))


class Videos(Base):
    def go(self, model, prompt="waves", **kw):
        return ownmedia.video(prompt, model, out=os.path.join(self.tmp, "v-%s.mp4" % model.replace("/", "_").replace(":", "_")), **kw)

    def test_each_provider_makes_a_video(self):
        for model in ("own:openai/sora-2", "own:google/veo-3.1-fast-generate-preview", "own:replicate/bytedance/seedance-2.0-mini",
                      "own:fal/fal-ai/bytedance/seedance/v1/lite/text-to-video"):
            d = self.go(model, "SLOW waves", seconds=5, ratio="16:9")
            self.assertEqual(d["status"], "completed", model)
            with open(d["file"], "rb") as f:
                self.assertEqual(f.read(), MP4, model)
        self.assertEqual(self.last("/openai/v1/videos", "POST")["body"], {"model": "sora-2", "prompt": "SLOW waves", "seconds": "4", "size": "1280x720"})
        self.assertEqual(self.last(":predictLongRunning")["body"]["parameters"], {"durationSeconds": 4, "aspectRatio": "16:9"})
        self.assertEqual(self.last("/bytedance/seedance-2.0-mini/predictions")["body"]["input"]["duration"], 5)
        fal = self.last("/fal/fal-ai/bytedance/seedance/v1/lite/text-to-video", "POST")["body"]
        self.assertEqual((fal["duration"], fal["resolution"], fal["aspect_ratio"]), ("5", "480p", "16:9"))

    def test_start_frame_goes_where_the_model_wants_it(self):
        fr = os.path.join(self.tmp, "f.png")
        with open(fr, "wb") as f:
            f.write(png())
        self.go("own:replicate/bytedance/seedance-2.0-fast", refs=[ownmedia.ref_of(fr, "start")])
        self.assertTrue(self.last("/seedance-2.0-fast/predictions")["body"]["input"]["image"].startswith("data:image/png;base64,"))
        self.go("own:google/veo-3.1-fast-generate-preview", refs=[ownmedia.ref_of(fr, "start")])
        self.assertEqual(self.last(":predictLongRunning")["body"]["instances"][0]["image"]["mimeType"], "image/png")

    def test_failed_videos_say_so(self):
        for model, words in (("own:openai/sora-2", "OpenAI could not make this: the video could not be made."),
                             ("own:google/veo-3.1-fast-generate-preview", "Google could not make this: video generation failed."),
                             ("own:replicate/bytedance/seedance-2.0-mini", "Replicate could not make this: E005")):
            with self.assertRaises(ownmedia.ProviderError) as c:
                self.go(model, "FAIL")
            self.assertIn(words, str(c.exception))

    def test_no_wait_gives_the_job(self):
        d = self.go("own:openai/sora-2", wait=False)
        self.assertEqual((d["status"], d["job"]["api"]), ("making", "openai-video"))
        self.assertEqual(ownmedia.video_poll(ownmedia.find("own:openai/sora-2"), d["job"])[0], "done")


class Gen(Base):
    def run_main(self, *argv):
        from lp.lpc import cmd_gen
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cmd_gen.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_gen_image_without_sign_in_uses_an_own_key_and_saves_in_creative(self):
        rc, out, err = self.run_main("image", "a", "red", "fox")
        self.assertEqual(rc, 0, err)
        self.assertIn("saved ", out)
        self.assertIn("your own replicate key, no LogicPacks credits", out)
        files = os.listdir(os.path.join(self.tmp, "creative", "images"))
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith("-a-red-fox.png"))

    def test_gen_image_with_a_model_and_output(self):
        rc, out, err = self.run_main("image", "logo", "-m", "own:openai/gpt-image-1-mini", "--ratio", "1:1", "-o", "logo.png", "--json")
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual((os.path.basename(d["file"]), d["model"], d["own_key"]), ("logo.png", "own:openai/gpt-image-1-mini", True))

    def test_gen_video_own(self):
        rc, out, err = self.run_main("video", "waves", "-m", "own:fal/fal-ai/kling-video/v2.1/master/text-to-video", "-s", "7", "-o", "w.mp4")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.last("/kling-video", "POST")["body"]["duration"], "5")
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "w.mp4")))

    def test_gen_models_lists_only_what_you_can_use(self):
        for n in ("OPENAI_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY"):
            os.environ.pop(n)
        rc, out, _ = self.run_main("image", "--models")
        self.assertEqual(rc, 0)
        self.assertIn("own:google/imagen-4.0-fast-generate-001", out)
        self.assertNotIn("own:openai", out)

    def test_gen_with_nothing_says_what_to_do(self):
        for n in ("OPENAI_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY"):
            os.environ.pop(n)
        rc, _, err = self.run_main("image", "x")
        self.assertEqual(rc, 3, err)          # not signed in and no own key (lpc's exit 3)
        with mock.patch("lp.lpc.cmd_gen._credentials", return_value=None):
            rc, _, err = self.run_main("image", "x")
        self.assertEqual(rc, 1)
        self.assertIn("lpc keys add openai", err)
        self.assertNotIn("lp keys add", err)
        rc, _, err = self.run_main("image", "x", "--credits")
        self.assertEqual(rc, 3, err)          # signed out is exit 3 everywhere, a forced --credits too (1.1.1)
        self.assertIn("lpc login", err)
        with mock.patch("lp.lpc.cmd_gen._signed_in", return_value=True):     # signed in, credits not there: plain exit 1
            rc, _, err = self.run_main("image", "x", "--credits")
        self.assertEqual(rc, 1, err)
        self.assertIn("not available right now", err)

    def test_credits_come_first_when_signed_in_and_the_api_answers(self):
        from lp.lpc import cmd_gen
        gw = [{"id": "gpt-image-2-MF", "kind": "image", "available": True, "own": False, "label": "GPT Image 2", "credits": {"1K": 5.6}, "resolutions": ["1K"]}]
        # without lpc's account module: credits first when they answer, then own keys
        with mock.patch.object(cmd_gen, "_credentials", return_value=None):
            with mock.patch.object(cmd_gen, "gateway_models", return_value=gw):
                self.assertEqual(cmd_gen.pick("image"), ("credits", "gpt-image-2-MF"))
                self.assertEqual(cmd_gen.pick("image", prefer="own")[0], "own")
            with mock.patch.object(cmd_gen, "gateway_models", return_value=[]):
                self.assertEqual(cmd_gen.pick("image"), ("own", "own:replicate/black-forest-labs/flux-schnell"))
        # with it: its route (credits when it says so), and --credits always asks the gateway
        self.fake_account("credits")
        with mock.patch.object(cmd_gen, "gateway_models", return_value=gw):
            self.assertEqual(cmd_gen.pick("image"), ("credits", "gpt-image-2-MF"))
            self.assertEqual(cmd_gen.pick("image", prefer="credits"), ("credits", "gpt-image-2-MF"))

    def test_a_dead_api_is_not_waited_on_long(self):
        import time
        from lp.lpc import cmd_gen

        class G:
            key, base = "lpk_x", "http://127.0.0.1:9/ai/v1"

            def resolve(self):
                pass

        def slow(*a, **k):
            time.sleep(5)
            return []
        with mock.patch("lp.agent.Gateway", G), mock.patch.object(studio, "_ai") as ai:
            ai.return_value.models.side_effect = slow
            t = time.time()
            self.assertEqual(cmd_gen.gateway_models("image", wait=0.3), [])
            # the reach check of 127.0.0.1:9: Windows retries a refused connect for about 2 s, posix answers at once
            self.assertLess(time.time() - t, 4 if os.name == "nt" else 2)

    def test_through_the_lpc_router(self):
        from lp.lpc import main as lpcmain
        out_, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out_), redirect_stderr(err):
            rc = lpcmain.main(["gen", "image", "a lamp", "-m", "own:google/imagen-4.0-fast-generate-001", "-o", "lamp.png", "--json"])
        self.assertEqual(rc, 0, err.getvalue())
        d = json.loads(out_.getvalue())
        self.assertEqual((d["ok"], os.path.basename(d["file"]), d["own_key"]), (True, "lamp.png", True))
        os.environ["OPENAI_API_KEY"] = "sk-wrong-key-0123456789zyxwvu"  # lp-scan: allow (made-up test value)
        out_, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out_), redirect_stderr(err):
            rc = lpcmain.main(["gen", "image", "x", "-m", "own:openai/gpt-image-1-mini", "--json"])
        self.assertEqual(rc, 13)                         # forbidden: the provider refused the key
        self.assertNotIn("0123456789zyx", out_.getvalue() + err.getvalue())

    def fake_account(self, route, why=None):
        import types
        acc = types.ModuleType("lp.lpc.account")

        class C:
            def __init__(self):
                self.route, self.why = route, why
        acc.credentials = lambda feature, prefer=None: C()
        p = mock.patch.dict(sys.modules, {"lp.lpc.account": acc})
        p.start()
        self.addCleanup(p.stop)
        import lp.lpc
        q = mock.patch.object(lp.lpc, "account", acc, create=True)
        q.start()
        self.addCleanup(q.stop)

    def test_the_account_route_decides_when_lpc_login_is_here(self):
        from lp.lpc import cmd_gen
        self.fake_account("own")
        with mock.patch.object(cmd_gen, "gateway_models", side_effect=AssertionError("own route: the gateway is not asked")):
            self.assertEqual(cmd_gen.pick("image")[0], "own")

    def test_no_route_exits_3_with_the_accounts_words(self):
        for n in ("OPENAI_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY"):
            os.environ.pop(n)
        self.fake_account("none", "Sign in first: lpc login")
        rc, _, err = self.run_main("image", "x")
        self.assertEqual(rc, 3)
        self.assertIn("Sign in first: lpc login", err)

    # ---- signed in with the LogicPacks API down (OFF-09..OFF-12): exit 4 api_unavailable, an own-key hint, no long waits
    def no_own_keys(self):
        for n in ("OPENAI_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY"):
            os.environ.pop(n, None)

    def signed_in_gateway(self):
        class G:
            key, base = "lpk_x", "http://127.0.0.1:9/ai/v1"

            def resolve(self):
                pass
        p = mock.patch("lp.agent.Gateway", G)
        p.start()
        self.addCleanup(p.stop)

    def api_down(self):
        """lpc's probe and the gateway's own short try both say down (no sockets)."""
        from lp.lpc import cmd_gen
        for name in ("_probe", "_reach"):
            p = mock.patch.object(cmd_gen, name, return_value=False)
            p.start()
            self.addCleanup(p.stop)

    def test_a_probe_that_says_down_skips_the_gateway_listing(self):
        import time
        from lp.lpc import cmd_gen
        self.signed_in_gateway()
        self.api_down()
        with mock.patch.object(studio, "_ai") as ai:
            ai.return_value.models.side_effect = AssertionError("the gateway is not listed when it does not answer")
            t = time.time()
            self.assertEqual(cmd_gen.gateway_models("video"), [])
            self.assertLess(time.time() - t, 1)
        self.assertEqual(cmd_gen._GW["state"], "down")

    def test_a_fresh_run_probes_the_gateways_host_in_this_process(self):
        from lp.lpc import api, cmd_gen
        self.signed_in_gateway()
        os.environ["LPC_API_BASE"] = "http://127.0.0.1:9"
        seen = []
        with mock.patch.object(api, "_read", return_value={}), mock.patch.object(api, "_kick", side_effect=AssertionError("no background probe")), \
                mock.patch.object(api, "probe", side_effect=lambda timeout: seen.append(timeout) or False), \
                mock.patch.object(cmd_gen, "_reach", return_value=False), mock.patch.object(studio, "_ai") as ai:
            self.assertEqual(cmd_gen.gateway_models("image"), [])
            ai.return_value.models.assert_not_called()
        self.assertEqual(seen, [cmd_gen.PROBE_WAIT])
        self.assertGreaterEqual(cmd_gen.PROBE_WAIT, 1.5)         # a slow link (cold DNS + TLS) still says up
        # the probe says up: the gateway is asked; a network error or a 5xx there counts as down, a refusal does not
        with mock.patch.object(cmd_gen, "_probe", return_value=True), mock.patch.object(studio, "_ai") as ai:
            for err, state in ((OSError("refused"), "down"), (LpError("gateway: Internal Server Error (500)"), "down"),
                               (LpError("the AI gateway answered something that is not JSON"), "down"), (LpError("key refused"), "up")):
                ai.return_value.models.side_effect = err
                cmd_gen.gateway_models("image")
                self.assertEqual(cmd_gen._GW["state"], state, err)

    def test_a_stale_down_cache_is_probed_again(self):
        import time
        from lp.lpc import api, cmd_gen
        os.environ["LPC_API_BASE"] = "http://127.0.0.1:9"
        stale = {"ok": False, "checked": time.time() - 3600, "base": "http://127.0.0.1:9"}
        with mock.patch.object(api, "_read", return_value=stale), mock.patch.object(api, "probe", return_value=True) as pr:
            self.assertIs(cmd_gen._probe("http://127.0.0.1:9/ai/v1"), True)
            pr.assert_called_once_with(timeout=cmd_gen.PROBE_WAIT)
        fresh = dict(stale, checked=time.time())
        with mock.patch.object(api, "_read", return_value=fresh), mock.patch.object(api, "probe", side_effect=AssertionError("fresh")):
            self.assertIs(cmd_gen._probe("http://127.0.0.1:9/ai/v1"), False)

    def test_a_down_probe_is_checked_with_the_gateway_and_healed(self):
        from lp.lpc import api, cmd_gen
        self.signed_in_gateway()
        with mock.patch.object(cmd_gen, "_probe", return_value=False), mock.patch.object(cmd_gen, "_reach", return_value=True), \
                mock.patch.object(api, "_write") as w, mock.patch.object(studio, "_ai") as ai:
            ai.return_value.models.return_value = [{"id": "g-img", "kind": "image", "price_usd": {"1K": 0.05}, "default_resolution": "1K"}]
            ms = cmd_gen.gateway_models("image")
        self.assertEqual(cmd_gen._GW["state"], "up")
        self.assertEqual([m["id"] for m in ms], ["g-img"])
        w.assert_called_once_with(True)

    def test_a_gateway_on_another_host_is_not_judged_by_the_probe(self):
        from lp.lpc import api, cmd_gen
        os.environ["LPC_API_BASE"] = "https://api.logicpacks.io"
        with mock.patch.object(api, "probe", side_effect=AssertionError("another host")):
            self.assertIsNone(cmd_gen._probe("https://staging.example.test/ai/v1"))
        self.signed_in_gateway()
        with mock.patch.object(cmd_gen, "_probe", return_value=None), mock.patch.object(cmd_gen, "_reach", return_value=True) as r:
            self.assertTrue(cmd_gen._credits_up(cmd_gen._signed_in_gateway()))
            r.assert_called_once()

    def test_reach_is_one_short_try(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from lp.lpc import cmd_gen
        hits = []

        class H(BaseHTTPRequestHandler):
            code = 503

            def do_GET(self):
                hits.append(self.path)
                self.send_response(H.code)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        class G:
            key, base = "lpk_x", "http://127.0.0.1:%d/ai/v1" % srv.server_port
        self.assertFalse(cmd_gen._reach(G()))
        self.assertEqual(hits, ["/ai/v1/models"])              # no retries on a 503
        for code, up in ((500, False), (401, True), (200, True)):
            H.code = code
            self.assertIs(cmd_gen._reach(G()), up, code)

    def test_gw_state_is_per_thread(self):
        import threading
        from lp.lpc import cmd_gen
        cmd_gen._GW["state"] = "down"
        box = []
        t = threading.Thread(target=lambda: box.append(cmd_gen._GW["state"]))
        t.start()
        t.join()
        self.assertEqual((box, cmd_gen._GW["state"]), ([None], "down"))

    def test_an_explicit_credits_model_with_the_api_down_is_api_unavailable(self):
        from lp.lpc import cmd_gen
        self.no_own_keys()
        self.signed_in_gateway()
        self.api_down()
        with mock.patch.object(studio, "image", side_effect=AssertionError("not sent to the gateway")):
            with self.assertRaises(cmd_gen.ApiDown) as c:
                cmd_gen.pick("image", "fal-ai/flux/schnell")
            self.assertIn("not answering", str(c.exception))
            self.assertIn("lpc keys add", c.exception.hint)
            rc, out, err = self.run_main("image", "a red cube", "-m", "fal-ai/flux/schnell", "--json")
        self.assertEqual(rc, 4, err)
        self.assertEqual(json.loads(out)["code"], "api_unavailable")
        # an own-key model is never checked against the API
        with mock.patch.object(cmd_gen, "_credits_up", side_effect=AssertionError("own key")):
            self.assertEqual(cmd_gen.pick("image", "own:openai/gpt-image-1-mini")[0], "own")

    def test_an_explicit_credits_model_with_the_api_up_goes_ahead(self):
        from lp.lpc import cmd_gen
        self.signed_in_gateway()
        with mock.patch.object(cmd_gen, "_probe", return_value=True):
            self.assertEqual(cmd_gen.pick("image", "fal-ai/flux/schnell"), ("credits", "fal-ai/flux/schnell"))

    def test_signed_in_api_down_no_own_key_is_api_unavailable(self):
        from lp.lpc import api, cmd_gen
        self.no_own_keys()
        self.signed_in_gateway()
        self.api_down()
        with mock.patch.object(cmd_gen, "_credentials", return_value=None):
            for kind in ("image", "video"):
                with self.assertRaises(cmd_gen.ApiDown) as c:
                    cmd_gen.pick(kind)
                self.assertIn("not answering", str(c.exception))
                self.assertIn("lpc keys add <provider>", c.exception.hint)
                self.assertEqual(cmd_gen.fail_code(c.exception), "api_unavailable")
            rc, out, err = self.run_main("video", "waves", "--json")
        self.assertEqual(rc, 4, err)
        d = json.loads(out)
        self.assertEqual(d["code"], "api_unavailable")
        self.assertIn("lpc keys add", d["hint"])
        self.assertIn("api_unavailable", cmd_gen.SPEC["exits"])

    def test_an_own_key_still_works_with_the_api_down(self):
        from lp.lpc import api, cmd_gen
        self.signed_in_gateway()
        self.api_down()
        with mock.patch.object(cmd_gen, "_credentials", return_value=None):
            self.assertEqual(cmd_gen.pick("image")[0], "own")

    def test_warm_no_route_for_the_api_is_exit_4_not_3(self):
        from lp.lpc import cmd_gen
        self.no_own_keys()
        self.fake_account("none", "The LogicPacks API is not answering right now, so credits are off.")
        import lp.lpc
        C = type(lp.lpc.account.credentials("studio"))
        C.signed_in, C.api = True, False
        self.signed_in_gateway()
        with mock.patch.object(cmd_gen, "_probe", return_value=False), mock.patch.object(cmd_gen, "_reach", return_value=False):
            with self.assertRaises(cmd_gen.ApiDown):
                cmd_gen.pick("video")
        # the account's 'down' came from a stale cache and the API is back: the gateway's own try finds it, credits are used
        with mock.patch.object(cmd_gen, "_probe", return_value=False), mock.patch.object(cmd_gen, "_reach", return_value=True), \
                mock.patch.object(cmd_gen, "gateway_models", return_value=[{"id": "g-vid", "kind": "video", "available": True}]):
            self.assertEqual(cmd_gen.pick("video"), ("credits", "g-vid"))
        C.signed_in = False                  # signed out: still exit 3, with the account's words
        rc, _, err = self.run_main("video", "x")
        self.assertEqual(rc, 3, err)

    def test_models_say_the_api_is_down(self):
        from lp.lpc import api, cmd_gen
        self.no_own_keys()
        rc, out, _ = self.run_main("image", "--models", "--json")       # signed out: no API words (nothing was asked)
        self.assertNotIn("api", json.loads(out))
        self.signed_in_gateway()
        self.api_down()
        with mock.patch.object(cmd_gen, "_credentials", return_value=None):
            rc, out, _ = self.run_main("image", "--models", "--json")
            self.assertEqual(rc, 0)
            d = json.loads(out)
            self.assertEqual((d["models"], d["api"]), ([], False))
            self.assertIn("not answering", d["note"])
            rc, out, _ = self.run_main("video", "--models")
            self.assertEqual(rc, 0)
            self.assertIn("not answering", out)
            self.assertIn("lpc keys add", out)

    def test_refs_on_credits_are_refused_plainly(self):
        from lp.lpc import cmd_gen
        with mock.patch.object(cmd_gen, "gateway_models", return_value=[{"id": "g", "kind": "image", "available": True, "own": False}]):
            with self.assertRaises(LpError) as c:
                cmd_gen.generate("image", "x", refs=["a.png"], prefer="credits")
        self.assertIn("own-key models", str(c.exception))


class Studio(Base):
    def test_lp_image_lists_and_makes_own_models_when_the_gateway_is_out(self):
        with mock.patch.object(studio, "_ai") as ai:
            ai.return_value.models.side_effect = LpError("not signed in")
            ms = studio.media_models("image")
            self.assertTrue(ms and all(m["local_own"] for m in ms))
            est = studio.estimate("image", "own:google/imagen-4.0-fast-generate-001")
            self.assertEqual((est["credits"], est["own_key"]), (0, True))
            d = studio.image("a lamp", "own:google/imagen-4.0-fast-generate-001", out=os.path.join(self.tmp, "l.png"))
            self.assertTrue(os.path.isfile(d["file"]))
            d = studio.video("a lamp", "own:openai/sora-2", out=os.path.join(self.tmp, "l.mp4"))
            self.assertEqual(d["status"], "completed")

    def test_lp_image_still_says_sign_in_when_there_is_nothing(self):
        for n in ("OPENAI_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY"):
            os.environ.pop(n)
        with mock.patch.object(studio, "_ai") as ai:
            ai.return_value.models.side_effect = LpError("sign in first: lp login")
            with self.assertRaises(LpError) as c:
                studio.media_models("image")
        self.assertIn("sign in", str(c.exception))

    def test_gateway_models_come_first(self):
        rows = [{"id": "gpt-image-2-MF", "kind": "image", "price_usd": {"1K": 0.05}, "default_resolution": "1K"}]
        with mock.patch.object(studio, "_ai") as ai:
            ai.return_value.models.return_value = rows
            ms = studio.media_models("image")
        self.assertEqual(ms[0]["id"], "gpt-image-2-MF")
        self.assertTrue(ms[-1]["local_own"])


class MediaBin(Base):
    def tarball(self, extra=()):
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in [("samples/samples.json", b'{"samples": []}'), ("packs/default/manifest.json", b"{}")] + list(extra):
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        return buf.getvalue()

    def opener_for(self, raw):
        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return lambda req, timeout=None: R(raw)

    def test_assets_fetched_once_checked_and_unpacked_safely(self):
        import hashlib
        from lp.lpc import media_bin
        raw = self.tarball([("../escape.txt", b"x"), ("/abs.txt", b"y")])
        with mock.patch.dict(media_bin.ASSETS, {"sha256": hashlib.sha256(raw).hexdigest()}):
            d = media_bin.assets(opener=self.opener_for(raw))
            self.assertTrue(d and os.path.isfile(os.path.join(d, "samples", "samples.json")))
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(d), "escape.txt")))
            self.assertEqual(media_bin.assets(opener=lambda *a, **k: 1 / 0), d)        # second time: no fetch
        self.assertIn("m70-assets", d)

    def test_assets_with_a_wrong_sum_are_not_used(self):
        from lp.lpc import media_bin
        with mock.patch.dict(media_bin.ASSETS, {"sha256": "0" * 64}):
            self.assertIsNone(media_bin.assets(opener=self.opener_for(self.tarball())))
        with mock.patch.dict(media_bin.ASSETS, {"sha256": "0" * 64}):
            self.assertIsNone(media_bin.assets(opener=lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))))

    def test_m70_and_ffmpeg_are_looked_for(self):
        from lp.lpc import media_bin
        os.environ["PATH"] = self.tmp
        os.environ["LPC_NO_FETCH"] = "1"
        with self.assertRaises(LpError) as c:
            media_bin.m70()
        self.assertIn("lpc update", str(c.exception))
        b = os.path.join(media_bin.bin_dir(), "m70" + (".exe" if os.name == "nt" else ""))
        os.makedirs(os.path.dirname(b), exist_ok=True)
        open(b, "w").close()
        self.assertEqual(media_bin.m70(), b)
        self.assertIsNone(media_bin.ffmpeg())
        ff = os.path.join(self.tmp, "ffmpeg" + (".exe" if os.name == "nt" else ""))
        open(ff, "w").close()
        os.chmod(ff, 0o755)
        self.assertEqual(os.path.realpath(media_bin.ffmpeg()), os.path.realpath(ff))

    def test_the_pinned_assets_file_matches_when_it_is_here(self):
        import hashlib
        from lp.lpc import media_bin
        p = os.path.join(ROOT, "..", ".cache", "m4", media_bin.ASSETS["name"] + ".tar.gz")
        if not os.path.isfile(p):
            self.skipTest("the assets file is not on this computer")
        with open(p, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), media_bin.ASSETS["sha256"])

    def test_folder_id_is_m70s(self):
        from lp.lpc import cmd_creative
        self.assertEqual(cmd_creative.folder_id("/tmp/x"), "%016x" % self._fnv(b"/tmp/x"))

    @staticmethod
    def _fnv(b):
        h = 0xcbf29ce484222325
        for c in b:
            h = ((h ^ c) * 0x100000001b3) & 0xffffffffffffffff
        return h


class VerbatimRoot(unittest.TestCase):
    """lpc creative \\\\?\\C:\\proj on Windows: ntpath.realpath keeps the prefix when the input had it, so lpc strips it
    (the same rule as m70's winpath::display) and both spellings share one run folder, one server and a plain "dir"."""

    def test_plain_path(self):
        from lp.lpc.cmd_creative import plain_path
        for given, want in ((r"\\?\C:\proj", r"C:\proj"), (r"\\?\c:/proj", "c:/proj"), (r"\\?\C:", "C:\\"),
                            (r"\??\C:\proj", r"C:\proj"), (r"\\?\UNC\srv\share\p", r"\\srv\share\p"),
                            (r"\\?\unc\srv\share", r"\\srv\share"), (r"C:\proj", r"C:\proj"), (r"\\srv\share", r"\\srv\share"),
                            (r"\\?\Volume{1234}\x", r"\\?\Volume{1234}\x"), (r"\\?\GLOBALROOT\Device\x", r"\\?\GLOBALROOT\Device\x"),
                            (r"\\?\\xe9:\x", r"\\?\\xe9:\x"), ("/home/agent/p", "/home/agent/p"), ("", "")):
            self.assertEqual(plain_path(given), want, given)

    def test_both_spellings_share_the_run_folder_dir_and_stop(self):
        import ntpath
        from lp.lpc import cmd_creative as cc

        def nt_realpath(p):                      # what ntpath.realpath does with an existing folder: keeps a given \\?\
            return p if p.startswith("\\\\?\\") else ntpath.normpath(p)

        killed = []
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"LP_HOME": home}), \
                mock.patch.object(cc, "_NT", True), mock.patch.object(cc.os.path, "realpath", nt_realpath), \
                mock.patch.object(cc, "_health", lambda port: {"ok": True, "pid": 4242} if not killed else None), \
                mock.patch.object(cc.os, "kill", lambda pid, sig: killed.append(pid)), \
                mock.patch.object(cc.subprocess, "run", lambda argv, *a, **k: killed.append(int(argv[3]))):   # Windows: taskkill /T /PID n /F (never a real one)
            plain, verb = r"C:\proj", r"\\?\C:\proj"
            self.assertEqual(cc.resolve(verb), plain)
            self.assertEqual(cc.resolve(r"\\?\UNC\srv\share\p"), r"\\srv\share\p")
            run = os.path.join(home, "creative", cc.folder_id(plain))
            os.makedirs(run)
            with open(os.path.join(run, "server.json"), "w") as f:      # the server started from the verbatim spelling
                json.dump({"port": 5, "pid": 4242, "url": "http://127.0.0.1:5/"}, f)
            st = cc.status(verb)                                          # reuse / --status with the verbatim root
            self.assertTrue(st["running"])
            self.assertEqual(st["dir"], os.path.join(plain, "creative"))
            self.assertFalse(st["dir"].startswith("\\\\?\\"))
            out = cc.stop(plain)                                          # --stop with the plain spelling
            self.assertTrue(out["stopped"])
            self.assertEqual(killed, [4242])
            self.assertFalse(os.path.exists(os.path.join(run, "server.json")))


class Scrub(unittest.TestCase):
    def test_no_piece_of_a_key(self):
        k = "sk-proj-ABCDEFGHIJKLMNOP1234"  # lp-scan: allow (made-up test value)
        t = ownmedia.scrub("bad key sk-proj-ABCDEFGHIJKLMNOP1234, again ABCDEFGHIJ, and r8_abcdefghijklmnop", k)  # lp-scan: allow (made-up test value)
        self.assertNotIn("ABCDEFGH", t)
        self.assertNotIn("r8_abcdefgh", t)


if __name__ == "__main__":
    unittest.main()
