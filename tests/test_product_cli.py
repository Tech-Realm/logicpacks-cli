"""lp image / video / ask / models / settings / billing / notifications / zones / keys own / invite codes: no network.
The AI side runs on lp/aimock.py; the launcher door (lp/webapi.py) on a local HTTP server or a recorder."""
import contextlib
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp import (accesscodes, aiapi, aimock, billing, chatcmd, cli, models, notifs, ownkeys, plan, settings, studio, webapi,  # noqa: E402
                wsweb, zones)
from lp.util import LpError  # noqa: E402


class Env(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.cwd = tempfile.mkdtemp()
        self.old_cwd = os.getcwd()
        os.chdir(self.cwd)
        self.env = mock.patch.dict(os.environ, {"LP_HOME": self.home, "LP_NO_UPDATE_CHECK": "1", "LP_NO_NOTICES": "1",
                                                "LP_MASTER_BACKEND": "file"})
        self.env.start()
        for k in ("LP_MODEL", "LP_AGENT_MODEL", "LPD_TOKEN", "LOGICPACKS_API_KEY", "LP_MACHINE"):
            os.environ.pop(k, None)
        self.mock = aimock.Opener()
        aiapi.use_opener(self.mock)

    def tearDown(self):
        aiapi.use_opener(None)
        self.env.stop()
        os.chdir(self.old_cwd)
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.cwd, ignore_errors=True)

    def run_cli(self, argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin or "")):
            try:
                rc = cli.main(argv)
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue(), err.getvalue()


class StudioTest(Env):
    def test_models_cheapest_first_in_credits(self):
        ms = studio.media_models("image")
        self.assertEqual(ms[0]["id"], "mock-image-fast")
        self.assertEqual(ms[0]["credits"], {"1K": 2.0, "2K": 4.0})      # 1 credit = 0.01, as Studio shows it

    def test_dry_run_spends_nothing(self):
        n = len(self.mock.calls)
        d = studio.image("a fox", dry_run=True)
        self.assertEqual((d["credits"], d["dry_run"], d["charged"]), (2.0, True, False))
        v = studio.video("waves", seconds=4, dry_run=True)
        self.assertEqual((v["model"], v["seconds"], v["credits"]), ("mock-video-lite", 4, 12.0))
        posts = [c for c in self.mock.calls[n:] if "POST" in str(c)]
        self.assertEqual(posts, [])

    def test_image_saves_a_file(self):
        rc, out, _ = self.run_cli(["image", "a", "red", "fox", "-o", "fox.png"])
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.cwd, "fox.png"), "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        self.assertIn("credits", out)

    def test_video_waits_and_saves(self):
        with mock.patch("time.sleep"):
            d = studio.video("waves at dusk", seconds=4, out="w.mp4")
        self.assertEqual(d["status"], "completed")
        self.assertTrue(os.path.getsize(d["file"]) > 0)

    def test_bad_size_and_day_limit(self):
        with self.assertRaises(LpError):
            studio.estimate("image", size="8K")
        settings.put({"day_credits": 1}, here=True)
        with self.assertRaises(LpError) as e:
            studio.image("x")
        self.assertIn("a day are left", str(e.exception))


class ChatModelsSettingsTest(Env):
    def test_ask_uses_default_not_deepseek(self):
        d = chatcmd.ask("hello?")
        self.assertEqual(d["model"], "gpt-oss-20b")
        self.assertTrue(d["answer"])

    def test_models_badges_and_use_here(self):
        rows = models.listing("chat")
        self.assertEqual(rows[0]["badges"][:1], ["Default"])
        self.assertTrue(rows[0]["default"])
        d = models.use("smarter", here=True)
        self.assertEqual(d["model"], "mistral-5-nano")
        self.assertEqual(settings.default_model(), "mistral-5-nano")
        self.assertEqual(chatcmd.model_for(None), "mistral-5-nano")

    def test_own_key_default_stays_on_this_computer(self):
        r = Recorder({"settings": lambda b: {"settings": b}})
        with mock.patch.object(webapi, "call", r):
            d = settings.put({"model": "own:openai/gpt-5-mini"})
            self.assertEqual(d["saved"], "computer")
            self.assertEqual(r.calls, [])                 # never sent to the account
            self.assertEqual(settings.default_model(), "own:openai/gpt-5-mini")
            settings.put({"model": "smarter"})
        self.assertEqual(r.calls[-1][1], {"model": "smarter"})
        self.assertIsNone(settings.computer().get("model"))

    def test_agent_takes_the_chosen_model(self):
        from lp import agent
        self.assertIsNone(agent._chosen_model())          # nothing chosen: the account's Smarter, else Default
        settings.put({"model": "mistral-5-nano"}, here=True)
        self.assertEqual(agent._chosen_model(), "mistral-5-nano")

    def test_settings_validation(self):
        self.assertEqual(settings.clean({"theme": "DARK", "telemetry": "on", "day_credits": "50"}),
                         {"theme": "dark", "telemetry": True, "day_credits": 50})
        for bad in ({"theme": "pink"}, {"approval": "maybe"}, {"day_credits": -1}, {"model": "a b"}, {"nope": 1}):
            with self.assertRaises(LpError):
                settings.clean(bad)

    def test_settings_precedence(self):
        with mock.patch.object(webapi, "call", return_value={"settings": {"model": "acct-model", "theme": "light"}}):
            e = settings.effective()
        self.assertEqual((e["settings"]["model"], e["from"]["model"]), ("acct-model", "account"))
        settings.put({"model": "folder-model"}, here=True)
        e = settings.effective(remote=False)          # the account as last seen here
        self.assertEqual((e["settings"]["model"], e["from"]["model"]), ("folder-model", "folder"))
        self.assertEqual((e["settings"]["theme"], e["from"]["theme"]), ("light", "cached"))
        os.environ["LP_MODEL"] = "env-model"
        self.assertEqual(settings.default_model(), "env-model")

    def test_settings_set_goes_to_the_account(self):
        seen = {}

        def call(name, body=None, query=None, method=None, timeout=60):
            seen.setdefault(name, []).append(body)
            return {"settings": dict(body or {}, theme="system")}
        with mock.patch.object(webapi, "call", side_effect=call):
            rc, out, _ = self.run_cli(["settings", "set", "approval=auto", "notifications=off"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen["settings"][0], {"approval": "auto", "notifications": False})


class Door(http.server.BaseHTTPRequestHandler):
    seen = []
    answers = {}

    def log_message(self, *a):
        pass

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"null") if n else None
        Door.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        name = self.path.split("/v1/machines/web/", 1)[-1].split("?")[0]
        code, d = Door.answers.get(name, (404, {"error": "not here"}))
        b = json.dumps(d).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)
    do_GET = do_POST = _go


class DoorTest(Env):
    def setUp(self):
        super().setUp()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Door)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        os.environ["LPM_API"] = "http://127.0.0.1:%d" % self.srv.server_address[1]
        os.environ["LPD_TOKEN"] = "tok_test_person"
        Door.seen, Door.answers = [], {}

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def test_not_there_yet_says_so(self):
        with self.assertRaises(LpError) as e:
            notifs.items()
        self.assertIn("next LogicPacks update", str(e.exception))

    def test_notifications_and_auth(self):
        Door.answers = {"notif": (200, {"items": [{"id": 3, "kind": "invite", "text": "@ana accepted", "at": 1.0e9, "read": False}], "unread": 1}),
                        "notif-read": (200, {"unread": 0})}
        rc, out, _ = self.run_cli(["notifications"])
        self.assertEqual(rc, 0)
        self.assertIn("@ana accepted", out)
        self.assertEqual(notifs.mark_read(3), {"unread": 0})
        self.assertEqual(Door.seen[0][2], "Bearer tok_test_person")
        self.assertEqual(Door.seen[-1][3], {"upto": 3})

    def test_key_without_account_scope_says_login_again(self):
        Door.answers = {"settings": (403, {"error": "needs the account permission", "kind": "account_scope"})}
        with self.assertRaises(LpError) as e:
            webapi.call("settings")
        self.assertIn("lp login", str(e.exception))
        Door.answers = {"own-key": (403, {"error": "Adding people to your key is done on the page.", "kind": "launcher_only"})}
        with self.assertRaises(LpError) as e:
            webapi.call("own-key", {"act": "person"})
        self.assertIn("done on the web", str(e.exception))

    def test_server_error_text_is_shown(self):
        Door.answers = {"invites": (409, {"error": "You have no invite left."})}
        rc, out, err = self.run_cli(["invite", "codes"])
        self.assertEqual(rc, 2)
        self.assertIn("You have no invite left.", err)

    def test_billing_merges_both_sides(self):
        Door.answers = {"billing": (200, {"handle": "qa", "tier": "invite", "pools": [{"pool": "deploy", "name": "Compute", "left": 12, "received": 20, "used": 8}]})}
        d = billing.summary()
        self.assertEqual(d["account"]["handle"], "qa")
        self.assertIn("balance_credits", d["ai"])
        self.assertEqual(billing.topup(open_browser=False)["url"], billing.BILLING_URL)


class Recorder:
    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    def __call__(self, name, body=None, query=None, method=None, timeout=60):
        self.calls.append((name, body, query))
        a = self.answers.get(name, {})
        return a(body) if callable(a) else json.loads(json.dumps(a))


class SharingZonesKeysTest(Env):
    def test_share_with_preset(self):
        r = Recorder({"share": {"invite": {"id": "s1", "link": "https://x/i", "role": "developer"}}})
        with mock.patch.object(webapi, "call", r), mock.patch.object(zones, "_project", return_value="t3:abc"):
            rc, out, _ = self.run_cli(["workspace", "share", "@ana", "--preset", "sandboxed", "--machine", "neat-whale"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(r.calls[0][1], {"handle": "ana", "m": "neat-whale", "role": "developer", "target": "t3:abc", "preset": "sandboxed"})
        self.assertIn("https://x/i", out)

    def test_old_share_form_still_works(self):
        with mock.patch("lp.machine.t3.cmd_share", return_value=0) as old:
            rc, _, _ = self.run_cli(["workspace", "share", "8140", "ana@example.com", "--machine", "m1"])
        self.assertEqual(rc, 0)
        self.assertEqual((old.call_args[0][0].target, old.call_args[0][0].who, old.call_args[0][0].role), ("8140", "ana@example.com", "viewer"))

    def test_zones_set_flags(self):
        r = Recorder({"zones": {"invites": [{"id": "s1", "z2": {"preset": "developer", "terminal": "none"}}]}, "share-zones2": {}})
        with mock.patch.object(webapi, "call", r):
            rc, out, _ = self.run_cli(["zones", "set", "s1", "--terminal", "sandboxed", "--studio", "off", "--machine", "m1"])
        self.assertEqual(rc, 0, out)
        body = r.calls[-1][1]
        self.assertEqual((body["zones"]["terminal"], body["zones"]["studio"], body["id"]), ("sandboxed", {"on": False}, "s1"))

    def test_yolo_needs_yes(self):
        def refuse(b):
            raise webapi.WebError("Full access gives them your own shell.", 400, {"confirm": "yolo"})
        with mock.patch.object(webapi, "call", side_effect=lambda n, b=None, q=None, *x, **k: refuse(b)), \
                mock.patch.object(zones, "_project", return_value="8140"):
            with self.assertRaises(LpError) as e:
                zones.share("@ana", "yolo", machine="m1")
        self.assertIn("--yes", str(e.exception))

    def test_own_key_value_never_printed_or_on_argv(self):
        secret = "-".join(["sk", "test", "0123456789abcdefghij"])     # built here: no key-shaped literal in the tree
        page = {"key": {"provider": "openai", "hint": "sk-...ghij"}, "pays": "own", "providers": ["openai"], "workspaces": [], "people": []}
        r = Recorder({"own-key": page})
        with mock.patch.object(webapi, "call", r):
            rc, out, err = self.run_cli(["keys", "own", "add", "openai", "--stdin"], stdin=secret + "\n")
            self.assertEqual(rc, 0, err)
            self.assertNotIn(secret, out + err)
            self.assertEqual(r.calls[0][1], {"act": "ring-save", "provider": "openai", "key": secret})     # your keys (the ring)
            rc, out, _ = self.run_cli(["keys", "own", "ls", "--json"])
            self.assertNotIn(secret, out)
        from lp.vault import Vault
        self.assertEqual(Vault().get("OPENAI_API_KEY"), secret)          # the local copy
        self.assertEqual(ownkeys.kind_of("replicate"), "media")

    def test_invite_codes_and_redeem(self):
        r = Recorder({"invites": {"invites": [{"code": "LP-AAAA-BBBB", "uses_left": 1, "used": 0}]}, "plan": {"state": "active"}})
        with mock.patch.object(webapi, "call", r):
            rc, out, _ = self.run_cli(["invite", "codes"])
            self.assertIn("LP-AAAA-BBBB", out)
            accesscodes.redeem("LP-CCCC-DDDD")
        self.assertEqual(r.calls[-1], ("plan", {"action": "code", "code": "LP-CCCC-DDDD"}, None))

    def test_workspace_extras(self):
        r = Recorder({"schedules": {"schedules": [{"id": 1, "every_min": 60, "cmd": "date", "next": 2e9}]}, "schedule": {"ok": True},
                      "checkin": {"ok": True}, "share-accept": {"url": "https://x"}})
        with mock.patch.object(webapi, "call", r):
            rc, out, _ = self.run_cli(["workspace", "schedules", "--machine", "m1"])
            self.assertIn("date", out)
            wsweb.schedule("date", 60, "m1")
            wsweb.accept("https://logicpacks.io/m?invite=1&s=abc")
        self.assertEqual(r.calls[1][1], {"m": "m1", "cmd": "date", "every_min": 60})
        self.assertEqual(r.calls[2][1], {"s": "abc"})



POOL = {"paid": True, "shared": True, "left_pct": 80, "total_units": 1000,
        "about": {"gpu_credits_per_hour": 50, "gpu_name": "RTX 4090", "tokens_per_day": 150000},
        "buckets": [{"key": "coding", "name": "AI", "units": 600, "left": 600000, "per_unit": 1000, "unit": "tokens", "reachable": True},
                    {"key": "creative", "name": "Images & video", "units": 0, "left": 0, "per_unit": 1, "unit": "credits", "reachable": True},
                    {"key": "gpu", "name": "GPU", "units": 100, "left": 100, "per_unit": 1, "unit": "GPU credits", "reachable": True},
                    {"key": "compute", "name": "Workspaces", "units": 300, "left": 300, "per_unit": 1, "unit": "hours", "reachable": True}]}


class PlanTest(Env):
    def test_move_split_like_the_web(self):
        m = plan.plan_move("gpu", 30, p=POOL)            # 30 GPU minutes at 50 credits an hour = 25 units
        self.assertEqual((m["units"], m["split"]), (25, {"coding": 575, "gpu": 125, "compute": 300}))
        self.assertNotIn("creative", m["split"])         # a shared pool moves AI <-> GPU / hours only
        m = plan.plan_move("hours", 10, p=POOL)
        self.assertEqual(m["split"], {"coding": 590, "gpu": 100, "compute": 310})
        with self.assertRaises(LpError):
            plan.plan_move("gpu", units=601, p=POOL)
        with self.assertRaises(LpError):
            plan.plan_move("images", 1, p=POOL)

    def test_billing_move_asks_first_and_sends_the_split(self):
        r = Recorder({"plan": lambda b: POOL if b.get("action") == "pool" else {"ok": True}})
        with mock.patch.object(webapi, "call", r):
            rc, out, err = self.run_cli(["billing", "move", "30", "--to", "gpu"])
            self.assertNotEqual(rc, 0)
            self.assertIn("--yes", err)                   # no terminal to ask in: nothing moved
            self.assertEqual([c for c in r.calls if c[1].get("action") == "rebalance"], [])
            rc, out, _ = self.run_cli(["billing", "move", "30", "--to", "gpu", "--yes"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(r.calls[-1][1], {"action": "rebalance", "split": {"coding": 575, "gpu": 125, "compute": 300}})
        self.assertIn("min on an RTX 4090", out)

    def test_status_and_always_on(self):
        apps = {"used": 2, "max": 3, "always_on_included": {"of": 1, "left": 0},
                "apps": [{"name": "site", "always_on_included": True}, {"name": "api", "always_on_included": False}]}
        posts = []

        def lpd(method, path, body=None, **k):
            if method == "POST":
                posts.append((path, body))
                return {"always_on_included": body.get("always_on")}
            return apps if path == "/v1/apps" else {"balance": 42}
        r = Recorder({"billing": {"handle": "qa", "monthly": {"active_h": 12.5, "active_limit_h": 200, "build_min": 7, "build_limit_min": 600}},
                      "plan": POOL})
        with mock.patch.object(webapi, "call", r), mock.patch("lp.deploy.lpd", side_effect=lpd):
            s = plan.status()
            rc, out, _ = self.run_cli(["plan"])
            d = plan.always_on("api")
        self.assertEqual(s["hours"]["of"], 200)
        self.assertEqual(s["apps"], {"used": 2, "of": 3, "always_on_included": "site", "included_left": {"of": 1, "left": 0}})
        self.assertEqual(s["deploy_credits"], {"balance": 42})
        self.assertIn("about 2 h on an RTX 4090", json.dumps(s))
        self.assertIn("12.5 of 200 h", out)
        self.assertIn("2 of 3 slots; included always-on: site", out)
        self.assertEqual(posts, [("/v1/apps/site/settings", {"always_on": False}), ("/v1/apps/api/settings", {"always_on": True})])
        self.assertEqual(d["was"], "site")

    def test_access_redeem(self):
        r = Recorder({"plan": {"redeemed": {"plan": "founder"}}})
        with mock.patch.object(webapi, "call", r):
            rc, out, _ = self.run_cli(["access", "redeem", "LP-AAAA-BBBB"])
        self.assertEqual(rc, 0)
        self.assertEqual(r.calls[-1][1], {"action": "code", "code": "LP-AAAA-BBBB"})
        self.assertIn("founder", out)


class AskChatUsableModelTest(Env):
    """r2 follow-up: lp ask / lp chat pick a model the account can use and move on from a refused one (no $1 plan, Priority);
    a model named with -m or LP_MODEL stays and its refusal names the usable ones."""

    def no_plan(self):
        self.mock = aimock.Opener(no_plan=True)
        aiapi.use_opener(self.mock)

    def test_ask_default_is_usable_without_the_plan(self):
        self.no_plan()
        d = chatcmd.ask("hello?")
        self.assertEqual(d["model"], "mock-credit-chat")
        self.assertIsNone(d["note"])

    def test_ask_saved_setting_the_account_cant_use_moves_on(self):
        self.no_plan()
        settings.put({"model": "mistral-5-nano"}, here=True)
        d = chatcmd.ask("hello?")
        self.assertEqual(d["model"], "mock-credit-chat")
        self.assertIn("mistral-5-nano isn't available to this account", d["note"])
        self.assertIn("Using mock-credit-chat.", d["note"])
        self.assertNotIn("Get it at", d["note"])

    def test_ask_named_model_gives_a_plain_error(self):
        self.no_plan()
        with self.assertRaises(LpError) as e:
            chatcmd.ask("hello?", "smarter")
        self.assertIn("Models you can use: mock-credit-chat", str(e.exception))
        with mock.patch.dict(os.environ, {"LP_MODEL": "smarter"}):
            with self.assertRaises(LpError):
                chatcmd.ask("hello?")

    def test_ask_priority_refusal_moves_on(self):
        self.mock = aimock.Opener(refuse={"gpt-oss-20b": "priority_model"})
        aiapi.use_opener(self.mock)
        d = chatcmd.ask("hello?")          # Default first for lp ask; refused here, so Smarter answers
        self.assertEqual(d["model"], "mistral-5-nano")
        self.assertIn("gpt-oss-20b can't be used on this account", d["note"])

    def test_cli_ask_says_the_switch(self):
        self.no_plan()
        settings.put({"model": "gpt-oss-20b"}, here=True)
        rc, out, err = self.run_cli(["ask", "hi", "there"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("mock answer from mock-credit-chat", out)
        self.assertIn("Using mock-credit-chat.", err)

    def test_models_star_the_model_that_would_be_used(self):
        self.no_plan()
        settings.put({"model": "smarter"}, here=True)
        stars = [r["id"] for r in models.listing("chat") if r["default"]]
        self.assertEqual(stars, ["mock-credit-chat"])      # Smarter is saved, but this account can't use it: ask moves on to this one
        self.mock = aimock.Opener()
        aiapi.use_opener(self.mock)
        self.assertEqual([r["id"] for r in models.listing("chat") if r["default"]], ["mistral-5-nano"])

    def test_chat_conversation_keeps_the_model_that_answered(self):
        self.no_plan()
        settings.put({"model": "mistral-5-nano"}, here=True)
        c = chatcmd.Conversation()
        r = c.send("one")
        self.assertIn("Using mock-credit-chat.", r["note"])
        self.assertEqual(c.model, "mock-credit-chat")
        r = c.send("two")
        self.assertIsNone(r["note"])
        self.assertEqual([m["role"] for m in c.messages], ["system", "user", "assistant", "user", "assistant"])
        self.assertEqual(chatcmd.Conversation().model, "mistral-5-nano")     # the saved one is tried first, every new conversation


if __name__ == "__main__":
    unittest.main()
