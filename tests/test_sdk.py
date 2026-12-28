"""The Python SDK (import logicpacks as lpc) in mock mode: no network, no key, nothing charged. Also: `import logicpacks` stays fast
and imports nothing heavy, and secrets never reach output."""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class ImportTest(unittest.TestCase):
    def test_import_is_light(self):
        code = ("import sys, time; t = time.perf_counter(); import logicpacks; ms = (time.perf_counter() - t) * 1000; "
                "heavy = [m for m in sys.modules if m.startswith(('lp.', 'logicpacks.', 'urllib.request', 'json', 'ssl'))]; print(ms, heavy)")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT)).stdout
        ms, heavy = out.split(" ", 1)
        self.assertEqual(heavy.strip(), "[]")
        self.assertLess(float(ms), 50)

    def test_lazy_names(self):
        import logicpacks as lpc
        for n in ("login", "chat", "image", "video", "models", "use_model", "credits", "billing", "keys", "gpu", "workspace", "deploy",
                  "spaces", "examples", "access", "settings", "notifications", "zones", "Chat", "achat", "aimage", "avideo", "mock", "user"):
            self.assertTrue(hasattr(lpc, n), n)
        self.assertTrue(callable(lpc.deploy))
        self.assertTrue(callable(lpc.deploy.ls))


class MockTest(unittest.TestCase):
    def setUp(self):
        import logicpacks as lpc
        self.lpc = lpc
        self.home = tempfile.mkdtemp(prefix="lpc-home-")
        os.environ["LP_HOME"] = self.home
        lpc.mock(True)
        self.cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="lpc-work-")
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self.cwd)
        self.lpc.mock(False)

    def q(self, fn, *a, **kw):
        with redirect_stdout(io.StringIO()):
            return fn(*a, **kw)

    def test_chat_default_is_smarter(self):
        r = self.q(self.lpc.chat, "hi")
        self.assertEqual(r.model, "mistral-5-nano")      # the mock's id behind the label "Smarter"
        self.assertIn("hi", r)

    def no_plan(self, **kw):
        from lp import aiapi, aimock
        from logicpacks._base import STATE
        STATE["mock_ai"] = aimock.Opener(**kw)
        aiapi.use_opener(STATE["mock_ai"])

    def test_chat_default_is_a_model_the_account_can_use(self):
        # r2 follow-up: an account without the $1 plan (/models lists Smarter, a call on it is 403 no_plan)
        self.no_plan(no_plan=True)
        r = self.q(self.lpc.chat, "hi")
        self.assertEqual(r.model, "mock-credit-chat")
        c = self.lpc.Chat()
        self.assertEqual(self.q(c.send, "hi").model, "mock-credit-chat")
        self.assertEqual(__import__("logicpacks._auth", fromlist=["x"]).default_model(), "auto")
        self.assertEqual(self.lpc.chat("hi", dry_run=True)["model"], "mock-credit-chat")

    def test_chat_refused_default_moves_on_and_says_so(self):
        self.no_plan(refuse={"mistral-5-nano": "priority_model"})
        out = io.StringIO()
        with redirect_stdout(out):
            r = self.lpc.chat("hi")
        self.assertEqual(r.model, "gpt-oss-20b")
        self.assertIn("Using gpt-oss-20b.", out.getvalue())

    def test_chat_named_model_refusal_is_an_error(self):
        self.no_plan(no_plan=True)
        with self.assertRaises(self.lpc.Error) as e:
            self.q(self.lpc.chat, "hi", model="smarter")
        self.assertIn("Models you can use: mock-credit-chat", str(e.exception))
        self.lpc.use_model(chat="default")
        try:
            with self.assertRaises(self.lpc.Error):
                self.q(self.lpc.chat, "hi")
        finally:
            self.lpc.use_model(chat="auto")
        self.assertEqual(__import__("logicpacks._auth", fromlist=["x"]).default_model(), "auto")

    def test_dry_runs_spend_nothing(self):
        op = self.lpc._base.STATE["mock_ai"] if hasattr(self.lpc, "_base") else None
        from logicpacks._base import STATE
        before = STATE["mock_ai"].balance
        self.assertIn("usd_max", self.lpc.chat("hi", dry_run=True))
        self.assertIn("usd", self.lpc.image("x", dry_run=True))
        self.assertEqual(self.lpc.images(["a", "b"], dry_run=True)["n"], 2)
        self.assertIn("usd", self.lpc.video("x", seconds=2, dry_run=True))
        self.assertIn("max_credits", self.q(self.lpc.gpu.launch, "RTX 3060", minutes=5))
        self.assertIsNone(self.lpc.gpu.current())
        self.assertEqual(STATE["mock_ai"].balance, before)
        del op

    def test_multimodal_and_files(self):
        from lp import aimock
        open("a.png", "wb").write(aimock.png(4, 4))
        open("notes.txt", "w").write("the total is 42")
        r = self.q(self.lpc.chat, "what?", images=["a.png", aimock.png(4, 4)], files=["notes.txt"], stream=False)
        self.assertIn("2 pictures", r)
        self.assertIn("notes.txt", r)

    def test_image_video(self):
        im = self.q(self.lpc.image, "a boat", size="smallest")
        self.assertTrue(im._repr_png_())
        self.assertTrue(os.path.exists(im.save("b.png")))
        v = self.q(self.lpc.video, "waves", seconds=2)
        self.assertIn("<video", v._repr_html_())

    def test_tools(self):
        def add(a: float, b: float) -> float:
            """Add two numbers."""
            return a + b
        r = self.q(self.lpc.chat, "add 2 and 40", tools=[add])
        self.assertEqual(r.tool_calls[0]["result"], "42.0")

    def test_own_keys_open_models_and_never_echo(self):
        import getpass
        asked = []
        old = getpass.getpass
        getpass.getpass = lambda p="": asked.append(p) or "x"
        try:
            row = self.q(self.lpc.keys.add_own, "openai")
        finally:
            getpass.getpass = old
        self.assertEqual(asked, [])                    # mock mode never asks
        self.assertNotIn("value", row)
        self.assertTrue(any(m["pays"] == "own key: openai" for m in self.lpc.models("chat")))
        self.assertTrue(all(str(r["last4"]).startswith("…") for r in self.lpc.keys.ls()))
        self.lpc.keys.rm("openai")
        self.assertFalse(any(m["pays"].startswith("own key") for m in self.lpc.models()))

    def test_gpu_flow(self):
        g = self.q(self.lpc.gpu.launch, "RTX 3060", minutes=5, max_credits=2, confirm=True)
        self.assertIsNotNone(g)
        self.assertEqual(self.q(self.lpc.gpu.exec, "nvidia-smi"), 0)
        self.q(self.lpc.gpu.stop)
        self.assertIsNone(self.lpc.gpu.current())
        j = self.q(self.lpc.gpu.job, "bash x.sh", tools="blender", expect=["frames/*.png"], max_credits=5, confirm=True)
        st = self.q(j.wait)
        self.assertEqual(st["stage"], "done")
        self.assertTrue(j.files())

    def test_confirm_needs_max_credits(self):
        with self.assertRaises(self.lpc.Error):
            self.lpc.gpu.launch("RTX 3060", minutes=5, confirm=True)
        with self.assertRaises(self.lpc.Error):
            self.lpc.gpu.job("x", confirm=True)

    def test_deploy_flow(self):
        os.makedirs("app/api")
        open("app/api/main.py", "w").write("from fastapi import FastAPI\napp = FastAPI()\n")
        open("app/api/requirements.txt", "w").write("fastapi\nuvicorn\n")
        plan = self.lpc.deploy("app", dry_run=True)
        self.assertEqual(plan["credits_per_hour_awake"], 1)
        d = self.q(self.lpc.deploy, "app", app="demo")
        self.assertEqual(d.status, "live")
        self.lpc.deploy.env.set("demo", GREETING="hello-from-the-mock")
        env = self.lpc.deploy.env.ls("demo")
        self.assertNotIn("hello-from-the-mock", repr(env))
        with self.assertRaises(self.lpc.Error):
            self.lpc.deploy.delete("demo")
        self.lpc.deploy.delete("demo", yes=True)
        self.assertEqual(list(self.lpc.deploy.ls()), [])

    def test_workspace(self):
        r = self.lpc.workspace.exec("echo hi")
        self.assertEqual((r.stdout.strip(), r.code), ("hi", 0))

    def test_credits_and_examples(self):
        c = self.lpc.credits()
        self.assertIn("ai_usd", c)
        names = [x["name"] for x in self.lpc.examples.ls()]
        self.assertIn("01_quickstart", names)
        self.assertTrue(self.lpc.examples.copy(self.tmp + "/ex"))


class AccountMockTest(MockTest):
    def test_billing_plan_and_pool(self):
        self.assertIn("pools", self.lpc.billing())
        st = self.lpc.billing.status()
        for k in ("hours", "build_minutes", "balance", "deploy_credits", "apps"):
            self.assertIn(k, st)
        self.assertIn("up_to", st["balance"]["parts"][0])
        units = lambda: {x["key"]: x["units"] for x in self.lpc.billing.status()["balance"]["parts"]}
        u0 = units()
        plan = self.lpc.billing.move(to="gpu", amount=30, dry_run=True)
        self.assertNotIn("done", plan)
        self.assertEqual(units(), u0)
        done = self.lpc.billing.move(to="gpu", amount=30)
        self.assertTrue(done["done"])
        self.assertEqual(units()["gpu"], u0["gpu"] + done["units"])
        self.assertEqual(units()["coding"], u0["coding"] - done["units"])
        with self.assertRaises(self.lpc.Error):
            self.lpc.billing.move(to="gpu", units=10 ** 6)
        with self.assertRaises(self.lpc.Error):
            self.lpc.billing.move(to="cash", amount=1)

    def test_always_on_included(self):
        os.makedirs("w")
        open("w/index.html", "w").write("<h1>x</h1>")
        self.q(self.lpc.deploy, "w", app="site")
        self.q(self.lpc.deploy, "w", app="site2")
        self.assertEqual(self.lpc.deploy.always_on("site")["app"], "site")
        self.assertEqual(self.lpc.billing.status()["apps"]["always_on_included"], "site")
        self.assertEqual(self.lpc.billing.always_on("site2")["was"], "site")
        with self.assertRaises(self.lpc.Error):
            self.lpc.billing.always_on("nope")
        with self.assertRaises(self.lpc.Error):
            self.lpc.billing.always_on("site", included=False)

    def test_redeem_settings_notifications(self):
        coding = lambda: [x for x in self.lpc.billing.status()["balance"]["parts"] if x["key"] == "coding"][0]["units"]
        before = coding()
        self.assertTrue(self.lpc.access.redeem("LP-TEST-CODE")["ok"])
        self.assertEqual(coding(), before + 10)
        self.assertEqual(self.lpc.settings.set(theme="dark")["theme"], "dark")
        self.assertEqual(self.lpc.notifications.mark_read()["unread"], 0)


class ZonesOwnKeysMockTest(MockTest):
    def test_share_and_zones(self):
        z = self.lpc.zones
        inv = z.share("@ana", preset="sandboxed", project=8140)["invite"]
        self.assertEqual((inv["role"], inv["preset"]), ("developer", "sandboxed"))
        self.assertEqual(z.share("ana@example.com")["invite"]["role"], "viewer")
        with self.assertRaises(self.lpc.Error):
            z.share("@bo", preset="yolo")
        self.assertEqual(z.set(inv["id"], zones={"deploy": "none"})["preset"], "custom")
        z.preset_save("mine", {"terminal": "none"})
        self.assertIn("mine", z.presets()["presets"])
        z.unshare(inv["id"])
        self.assertEqual(len(z.ls()["shares"]), 1)

    def test_own_key_settings(self):
        k = self.lpc.keys
        self.assertTrue(k.test()["ok"])
        self.assertEqual(k.pays("own")["pays"], "own")
        with self.assertRaises(self.lpc.Error):
            k.pays("someone")
        self.assertEqual(k.model("gpt-5.1")["model"], "gpt-5.1")
        self.assertEqual(k.per_model("ws1", ["a", "b"])["models"], ["a", "b"])
        self.assertFalse(k.workspace("ws1", False)["on"])
        self.assertIn("link", self.lpc.access.new_invite())


class LiveShapesTest(unittest.TestCase):
    """The SDK's live paths read what lp's own modules return (no network: their one call is replaced)."""

    def setUp(self):
        import logicpacks as lpc
        from logicpacks import _base
        self.lpc, self._base = lpc, _base
        _base.STATE["mock"] = False

    def tearDown(self):
        self._base.STATE["mock"] = None

    def test_own_keys(self):
        from unittest import mock
        try:
            from lp import ownkeys
        except ImportError:
            self.skipTest("lp.ownkeys is not in this lp")
        key = {"provider": "openai", "last4": "abcd", "state": "ok", "model": "gpt-5.1", "value": "sk-never-shown-0000"}
        sent = []
        with mock.patch.object(ownkeys, "_call", lambda body=None, *a, **k: sent.append(body) or {"key": key, "pays": "own"}):
            rows = self.lpc.keys.ls()
            self.lpc.keys.rm("openai")
        self.assertEqual([(r["provider"], r["kind"], r["last4"], r["pays"]) for r in rows], [("openai", "coding", "…abcd", "own")])
        self.assertNotIn("sk-never", repr(rows) + rows._repr_html_())
        self.assertIn("openai", [p["provider"] for p in self.lpc.keys.providers()])

    def test_plan(self):
        from unittest import mock
        try:
            from lp import plan
        except ImportError:
            self.skipTest("lp.plan is not in this lp")
        with mock.patch.object(plan, "status", lambda: {"hours": {"used": 1, "of": 40}}):
            self.assertEqual(self.lpc.billing.status()["hours"]["of"], 40)
        with mock.patch.object(plan, "plan_move", lambda to, amount=None, units=None: {"to": to, "units": 3}), \
                mock.patch.object(plan, "move", lambda *a, **k: self.fail("dry_run must not move")):
            self.assertEqual(self.lpc.billing.move(to="gpu", amount=10, dry_run=True)["units"], 3)


class NeedsLpTest(unittest.TestCase):
    def test_missing_parts_say_needs_lp(self):
        import logicpacks as lpc
        from logicpacks import _base
        _base.STATE["mock"] = False
        try:
            import importlib.util
            if importlib.util.find_spec("lp.plan") is None:
                with self.assertRaises(lpc.NeedsLp):
                    lpc.billing.status()
            if importlib.util.find_spec("lp.ownkeys") is None:
                with self.assertRaises(lpc.NeedsLp):
                    lpc.keys.ls()
        finally:
            _base.STATE["mock"] = None


class LoginTest(unittest.TestCase):
    def test_env_key_never_printed(self):
        import logicpacks as lpc
        from logicpacks import _base
        _base.STATE["mock"] = False
        os.environ["LOGICPACKS_API_KEY"] = "lpk_testsecretvalue123456"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                h = lpc.login()
                print(repr(h))
            self.assertNotIn("testsecret", buf.getvalue())
            self.assertTrue(h.done)
        finally:
            os.environ.pop("LOGICPACKS_API_KEY", None)
            _base.STATE["mock"] = None


if __name__ == "__main__":
    unittest.main()
