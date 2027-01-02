"""lp agent --tui screens: /model, /keys, /settings (lp/tui_screens.py). No network: the AI side runs on lp/aimock.py, the
launcher's web settings / own keys (lp/webapi.py) and the registry's access keys on recorders. Screens are drawn through
tests/vt.py and compared with tests/snapshots/tui_screens/*.txt (LP_UPDATE_SNAPSHOTS=1 rewrites them)."""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lp import accesskeys, aiapi, aimock, tui, tui_screens, webapi  # noqa: E402
from vt import VT  # noqa: E402

SNAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshots", "tui_screens")
SECRET = "-".join(("sk", "THISMUSTNEVERSHOWUP0123456789"))   # joined at run time: the export's secret scan sees no key shape


class Term(tui.Term):
    def __init__(self, cols=100, rows=24):
        super().__init__()
        self.cols, self.rows = cols, rows

    def write(self, s):
        pass


class Web:
    """The launcher's /web/<name> (settings, own-key) as webapi.call sees it; records every call."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail
        self.settings = {"theme": "dark", "approval": "ask", "telemetry": False}
        self.own = {"key": {"provider": "openai", "hint": "sk-...Xy7Q", "state": "ok", "value": SECRET}, "pays": "own",
                    "providers": ["openai"], "workspaces": [{"name": "demo", "on": True}],
                    "media": {"key": None, "pays": "credits", "providers": ["replicate"]}}

    def __call__(self, name, body=None, *a, **k):
        self.calls.append((name, body))
        if self.fail:
            raise webapi.WebError(self.fail, 401)
        if name == "settings":
            self.settings.update({x: y for x, y in (body or {}).items()})
            return {"settings": dict(self.settings)}
        if name == "own-key":
            if body and body.get("act") == "test":
                self.own["key"]["state"] = "ok"
                self.own["key"]["ok"] = True
            return self.own
        raise webapi.WebError("not here", 404)


ACCESS = {"keys": [{"id": "ak_1", "name": "ci", "services": ["models"], "limits": {"day_usd": 2}, "used": {"day_usd": 0.12},
                    "secret": SECRET, "token": SECRET},
                   {"id": "ak_2", "name": "old", "services": ["gpu"], "limits": {}, "used": {}, "revoked": True}],
          "services": [{"name": "compute", "ready": False, "why": "no plan"}]}


class PriorityOpener(aimock.Opener):
    def model_rows(self):
        return super().model_rows() + [{"id": "big-priority-1", "label": "", "kind": "chat", "unit": "1M tokens", "provider": "logicpacks",
                                         "price_usd": {"in": 3.0, "out": 9.0}, "priority": True}]


class Base(unittest.TestCase):
    cols, rows = 100, 24
    opener = aimock.Opener

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.cwd = tempfile.mkdtemp(dir=self.home)     # folder settings are looked up the tree to HOME: nothing above leaks in
        self.env = mock.patch.dict(os.environ, {"HOME": self.home, "LP_HOME": self.home, "LP_NO_UPDATE_CHECK": "1"})
        self.env.start()
        for k in ("LP_MODEL", "LP_AGENT_MODEL"):
            os.environ.pop(k, None)
        aiapi.use_opener(self.opener())
        self.web = Web()
        self.p1 = mock.patch.object(webapi, "call", side_effect=self.web)
        self.p2 = mock.patch.object(accesskeys, "call", side_effect=lambda act, body=None: ACCESS)
        self.p1.start()
        self.p2.start()
        self.app = tui.App({"cwd": self.cwd, "session": {"id": "t", "messages": [], "model": "gpt-oss-20b"}},
                           term=Term(self.cols, self.rows))

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()
        aiapi.use_opener(None)
        self.env.stop()
        shutil.rmtree(self.home, True)
        shutil.rmtree(self.cwd, True)

    def pump(self, until=None, t=None, what=None):
        """Run posted events in this (the UI) thread until `until()` is true, or for t seconds (3 s without `until`).
        With `until`: waits up to 15 s and fails loudly with the state it saw (a silent give-up hid the real cause)."""
        if t is None:
            t = 3.0 if until is None else 15.0
        end = time.time() + t
        while time.time() < end:
            with self.app.lock:
                evs, self.app.events = self.app.events, []
            for e in evs:
                self.app.handle(e)
            if until is not None and until():
                return
            time.sleep(0.01)
        if until is not None:
            sc = getattr(self.app, "screen", None)
            self.fail("waited %.0f s for %s; screen busy=%r msg=%r; fake web settings=%r\n%s" % (
                t, what or "the condition", getattr(sc, "busy", None), getattr(sc, "msg", None),
                getattr(getattr(self, "web", None), "settings", None), self.screen()))

    def keys(self, *ks):
        for k in ks:
            self.app.on_key(k)
            self.pump(t=0.15)

    def screen(self):
        rows, cur = self.app.frame()
        self.assertEqual(len(rows), self.rows)
        v = VT(self.app.term.cols, self.app.term.rows)
        v.feed("".join("\033[%d;1H%s" % (i + 1, r) for i, r in enumerate(rows)))
        return v.screen(history=False)

    def body(self):
        return "\n".join(self.screen().split("\n")[:-1])     # without the status line (it holds the temp folder)

    def wait_text(self, s, t=15.0):
        self.pump(until=lambda: s in self.screen(), t=t, what="%r on the screen" % s)
        self.assertIn(s, self.screen())

    def snap(self, name):
        got = "\n".join(l.rstrip() for l in self.body().split("\n")).rstrip() + "\n"
        p = os.path.join(SNAP, name + ".txt")
        if os.environ.get("LP_UPDATE_SNAPSHOTS") or not os.path.exists(p):
            os.makedirs(SNAP, exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(got)
        with open(p, encoding="utf-8") as f:     # snapshots are UTF-8 (a Windows checkout may give them \r\n: read as \n)
            self.assertEqual(got, f.read(), "screen %s changed (LP_UPDATE_SNAPSHOTS=1 rewrites it)" % name)


class ModelScreen(Base):
    def test_loading_first_then_the_list(self):
        gate = threading.Event()
        from lp import models
        real = models.listing
        with mock.patch.object(models, "listing", side_effect=lambda k=None: (gate.wait(5), real(k))[1]):
            t0 = time.time()
            self.app.slash("/model")
            self.assertLess(time.time() - t0, 0.2, "the UI thread must not wait for the network")
            self.assertIn("loading…", self.screen())
            gate.set()
            self.wait_text("mistral-5-nano")
        s = self.screen()
        self.assertIn("[Default]", s)
        self.assertIn("[Smarter]", s)
        self.assertIn("17 / 36 credits per 1M", s)
        self.assertIn("10.5 / 30 credits per 1M", s)
        self.assertNotIn("Priority", s)
        self.snap("model")

    def test_models_this_account_cannot_use_are_left_out(self):
        from lp import aiapi
        with mock.patch.object(type(aiapi.gateway()), "usable", lambda self: ["gpt-oss-20b"]):
            self.app.slash("/model")
            self.wait_text("not usable on this account now")
        s = self.screen()
        self.assertIn("gpt-oss-20b", s)
        self.assertNotIn("[Smarter]", s)
        self.assertIn("not usable on this account now: Smarter", s)

    def test_enter_picks_it_for_this_session(self):
        self.app.slash("/model")
        self.wait_text("mistral-5-nano")
        self.keys("down", "enter")
        self.assertIsNone(self.app.screen)
        self.assertEqual(self.app.o["session"]["model"], "mistral-5-nano")
        self.assertIs(self.app.o["session"].get("model_auto"), False)
        self.assertEqual(self.app.model_label, "Smarter")
        self.assertIn("model: Smarter (this session)", self.screen())
        self.assertEqual(self.web.calls, [], "a pick for this session changes no setting")

    def test_d_sets_the_account_default(self):
        self.app.slash("/model")
        self.wait_text("mistral-5-nano")
        self.keys("down", ("text", "d"))
        self.wait_text("saved: Smarter is the default for your account")
        self.assertIn(("settings", {"model": "mistral-5-nano"}), self.web.calls)
        self.assertIn("[your default]", self.screen())

    def test_f_sets_the_folder_default(self):
        self.app.slash("/model")
        self.wait_text("mistral-5-nano")
        self.keys("down", ("text", "f"))
        self.wait_text("saved: Smarter is the default in")
        from lp import settings
        self.assertEqual(settings.folder(self.cwd).get("model"), "mistral-5-nano")
        self.assertEqual(self.web.calls, [])
        self.assertIn("[your default here]", self.screen())

    def test_account_error_is_plain(self):
        self.web.fail = "sign in first: lp login"
        self.app.slash("/model")
        self.wait_text("mistral-5-nano")
        self.keys(("text", "d"))
        self.wait_text("sign in first: lp login")
        self.assertNotIn("Traceback", self.screen())

    def test_esc_closes(self):
        self.app.slash("/model")
        self.keys("esc")
        self.assertIsNone(self.app.screen)
        self.assertIn("Ask anything", self.screen())

    def test_narrow(self):
        self.app.term.cols = 40
        self.app.slash("/model")
        self.wait_text("Smarter")
        for l in self.screen().split("\n"):
            self.assertLessEqual(len(l), 40)


class PriorityModels(Base):
    opener = PriorityOpener

    def test_priority_shows_when_the_gateway_lists_it(self):
        self.app.slash("/model")
        self.wait_text("big-priority-1")
        self.assertIn("[Priority]", self.screen())
        self.assertIn("300 / 900 credits per 1M", self.screen())


class KeysScreen(Base):
    def test_masked_and_never_the_value(self):
        self.app.slash("/keys")
        self.wait_text("ak_1")
        self.wait_text("sk-...Xy7Q")
        s = self.screen()
        self.assertNotIn(SECRET, s)
        self.assertNotIn(SECRET[:12], s)
        self.assertIn("pays: your key", s)
        self.assertIn("day 12/200 cr", s)
        self.assertIn("revoked", s)
        self.assertIn("not on your account: compute (no plan)", s)
        self.snap("keys")
        for b in self.app.blocks:
            self.assertNotIn(SECRET, "".join(b.rows(100, self.app)))

    def test_long_hint_falls_back_to_last4(self):
        self.web.own["key"] = {"provider": "openai", "hint": SECRET, "last4": "6789"}
        self.app.slash("/keys")
        self.wait_text("...6789")
        self.assertNotIn(SECRET, self.screen())

    def test_test_action_calls_the_parity_function(self):
        self.web.own["key"]["state"] = None
        self.app.slash("/keys")
        self.wait_text("sk-...Xy7Q")
        self.keys(("text", "t"))
        self.wait_text("test passed")
        self.assertIn(("own-key", {"act": "test", "kind": "coding"}), self.web.calls)

    def test_errors_are_plain_per_part(self):
        self.web.fail = "sign in first: lp login"
        self.app.slash("/keys")
        self.wait_text("could not read them: sign in first: lp login")
        self.assertIn("ak_1", self.screen())        # the other part still shows


class SettingsScreen(Base):
    def test_shows_and_syncs(self):
        self.app.slash("/settings")
        self.wait_text("in sync with your account")
        s = self.screen()
        self.assertIn("Theme                     dark", s)
        self.assertIn("your account", s)
        self.snap("settings")

    def test_a_late_local_read_does_not_replace_the_account(self):
        """The copy here and the account are read at once; when the account answers first, the slower local read is dropped."""
        from lp import settings
        real = settings.effective

        def slow_local(cwd, remote=False):
            if not remote:
                time.sleep(0.4)
            return real(cwd, remote=remote)
        with mock.patch.object(settings, "effective", side_effect=slow_local):
            self.app.slash("/settings")
            self.wait_text("in sync with your account")
            self.pump(t=0.8)                                # the local answer arrives now
        self.assertIn("Theme                     dark", self.screen())

    def test_cycle_toggle_and_saved(self):
        self.app.slash("/settings")
        self.wait_text("in sync")
        self.keys("down", "enter")                       # approval: ask -> auto
        self.wait_text("saved")
        self.assertEqual(self.web.settings["approval"], "auto")
        self.assertEqual(self.app.mode, "auto")
        self.keys("down", "down", "down", ("text", " "))   # telemetry off -> on
        # the screen takes keys again only once its save is done (busy cleared): the account getting the value first is
        # not enough (py3.9 CI pressed "x" while the screen was still busy, and the key was rightly ignored)
        self.pump(until=lambda: self.web.settings.get("telemetry") is True and not self.app.screen.busy,
                  what="telemetry on, saved")
        self.assertTrue(self.web.settings["telemetry"])
        self.keys(("text", "x"))                         # back to default
        self.pump(until=lambda: self.web.settings.get("telemetry") is None, what="telemetry back to default")
        self.assertIsNone(self.web.settings["telemetry"])

    def test_day_credits_typed(self):
        self.app.slash("/settings")
        self.wait_text("in sync")
        self.keys("end", "enter", ("text", "2"), ("text", "x"), ("text", "5"))
        self.assertIn("25", self.screen())
        self.assertIsNotNone(self.app.frame()[1], "the cursor sits in the number")
        self.keys("enter")
        self.wait_text("25 credits")
        self.assertEqual(self.web.settings["day_credits"], 25)
        self.keys("enter", ("text", "7"), "enter")       # typing replaces the old number
        self.wait_text("7 credits")
        self.assertEqual(self.web.settings["day_credits"], 7)

    def test_tab_saves_to_this_folder(self):
        self.app.slash("/settings")
        self.wait_text("in sync")
        self.keys("tab", "down", "down", "enter")        # theme dark -> light, in this folder
        self.wait_text("saved to this folder")
        from lp import settings
        self.assertEqual(settings.folder(self.cwd), {"theme": "light"})
        self.assertFalse([b for n, b in self.web.calls if n == "settings" and b], "nothing went to the account")
        self.assertIn("this folder", self.screen())

    def test_model_sub_list(self):
        self.app.slash("/settings")
        self.wait_text("in sync")
        self.keys("enter")
        self.wait_text("mistral-5-nano")
        self.keys("down", "enter")
        self.wait_text("saved")
        self.assertEqual(self.web.settings["model"], "mistral-5-nano")

    def test_offline_shows_the_copy_here_and_a_plain_error(self):
        self.web.fail = "sign in first: lp login"
        self.app.slash("/settings")
        self.wait_text("could not be read")
        self.assertIn("sign in first: lp login", self.screen())
        self.keys("down", "enter")
        self.wait_text("sign in first: lp login")
        self.assertNotIn("Traceback", self.screen())

    def test_start_mode(self):
        from lp import settings
        self.assertEqual(tui_screens.start_mode(self.cwd), "ask")
        settings.put({"approval": "never-ask"}, here=True, cwd=self.cwd)
        self.assertEqual(tui_screens.start_mode(self.cwd), "auto")
        settings.put({"approval": "ask"}, here=True, cwd=self.cwd)
        self.assertEqual(tui_screens.start_mode(self.cwd), "ask")


if __name__ == "__main__":
    unittest.main()
