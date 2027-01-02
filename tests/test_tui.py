"""lp agent --tui (lp/tui.py) against a fake terminal and the fake gateway of test_agent.py.

The App runs its real main loop (keys from a pipe, Keys parsing, the Esc wait, paint throttling, the background agent load) and
draws into a Term that feeds tests/vt.py. Golden screens live in tests/snapshots/tui/*.txt; after a deliberate change to the look:
    LP_UPDATE_SNAPSHOTS=1 python3 -m unittest tests.test_tui
Spinner frames, elapsed seconds and step durations are normalised in the snapshots (they depend on the clock).
A pty end-to-end test runs a real `python -m lp agent --tui` (type, Enter, the answer, resize, Ctrl-D: exit 0, terminal restored).
POSIX only (termios, pty); skipped on Windows, where `lp agent --tui` falls back to the classic agent."""
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
from lp import tui, mdterm  # noqa: E402
from vt import VT  # noqa: E402
from test_agent import Fake  # noqa: E402

SNAP = os.path.join(HERE, "snapshots", "tui")
POSIX = os.name == "posix"
WAIT = float(os.environ.get("LP_TUI_WAIT", "20"))      # seconds any one condition may take (a loaded CI box is slow, never flaky)
SPIN = "[" + tui.SPIN + "]"
TMP = os.environ.get("LP_TUI_TMP") or ("/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir())


def calls(*items):
    """One assistant message with several tool calls: calls(("read_file", {...}), ("bash", {...}))."""
    return {"tool_calls": [{"id": "c%d" % i, "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                           for i, (n, a) in enumerate(items)]}


class GateFake(Fake):
    """test_agent.Fake plus streamed answers we hold in the middle: {"chunks": ["text", <threading.Event>, "more"]}.
    The server stops at each Event until it is set (self.held is set while it waits), so a test sees the answer mid-stream."""

    def __init__(self):
        super().__init__()
        base = self.srv.RequestHandlerClass
        fake = self
        self.held = threading.Event()
        self.gates = []

        class H(base):
            def do_POST(self):
                item = fake.script[0] if fake.script else None
                if not (isinstance(item, dict) and "chunks" in item):
                    return base.do_POST(self)
                fake.script.pop(0)
                fake.requests.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("X-LP-Balance-USD", fake.balance)
                self.end_headers()
                try:
                    for c in item["chunks"]:
                        if isinstance(c, threading.Event):
                            fake.gates.append(c)
                            fake.held.set()
                            c.wait(WAIT * 2)
                            fake.held.clear()
                            continue
                        self.wfile.write(("data: %s\n\n" % json.dumps({"choices": [{"delta": {"content": c}}]})).encode())
                        self.wfile.flush()
                    self.wfile.write(("data: %s\n\n" % json.dumps({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 50}})).encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                except OSError:
                    pass          # the client closed the stream (Esc)

        self.srv.RequestHandlerClass = H

    def release(self):
        for g in self.gates:
            g.set()


class BufTerm(tui.Term):
    """tui.Term that draws into tests/vt.py instead of a terminal; keys come from a pipe the test writes to."""

    def __init__(self, cols, rows):
        self.kr, self.kw = os.pipe()
        super().__init__(fd_in=self.kr, fd_out=-1, mouse=False)
        self.cols, self.rows = cols, rows
        self.vt = VT(cols, rows, scrollback=False)
        self.vlock = threading.Lock()
        self.raw = []

    def size(self):
        return self.cols, self.rows

    def open(self):
        self.saved = True
        self.write("\033[?1049h\033[?2004h\033[?25l\033[H\033[2J")

    def close(self):
        if self.saved:
            self.write("\033[?2004l\033[0m\033[?25h\033[?1049l")
            self.saved = None

    def set_mouse(self, on):
        self.mouse = on

    def write(self, s):
        with self.vlock:
            self.raw.append(s)
            self.vt.feed(s)

    def resize(self, cols, rows):
        with self.vlock:
            self.cols, self.rows = cols, rows
            self.vt = VT(cols, rows, scrollback=False)
            self.vt.feed("\033[?1049h")


def normalise(text):
    """Clock-dependent bits: spinner frames, elapsed seconds, step durations."""
    text = re.sub(SPIN, "⠿", text)
    text = re.sub(r"(LogicPacks agent(?:<[^>]*>)?  lp )\d+\.\d+\.\d+(?:\.\d+)?", r"\g<1>1.0.NN", text)   # the welcome header names this lp's version
    text = re.sub(r"lptui-home-[A-Za-z0-9_]{8}", "lptui-home-XXXXXXXX", text)
    text = re.sub(r"⠿ (\d+m )?\d+s", "⠿ Ns", text)
    text = re.sub(r" · (\d+m )?\d+(\.\d)?s(?= ▸|<|$)", "", text, flags=re.M)
    return text


class Harness:
    """The App in its own thread, drawing into BufTerm. Keys go in through the pipe; wait() polls a condition."""

    def __init__(self, cols, rows, cwd, mode=None, session=None, preload=False):
        self.term = BufTerm(cols, rows)
        s = session or {"id": "tui-test-%s" % os.urandom(3).hex(), "cwd": cwd, "created": time.time(), "messages": [],
                        "usage": {"in": 0, "out": 0, "calls": 0}}
        self.app = tui.App({"cwd": cwd, "mode": mode, "session": s, "mouse": False}, term=self.term)
        if preload:              # work around the --continue crash (App.A used before the agent core loads); see test_continue_*
            from lp import agent
            self.app.A = agent
        self.sent = self.done = 0
        on_key = self.app.on_key

        def counted(k):          # the loop calls app.on_key per key event: type() waits until its keys were handled
            try:
                return on_key(k)
            finally:
                self.done += 1
        self.app.on_key = counted
        self.rc, self.error = "running", None
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    def _run(self):
        try:
            self.rc = self.app.run()
        except BaseException as e:      # noqa: BLE001  (the test reports it)
            self.error = e
            self.rc = "crashed"
        finally:
            self.term.close()

    def type(self, data):
        """Send keys and wait until the app handled every key event in them (and drew the frame after them)."""
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.sent += len(tui.Keys().feed(data, final=True))
        os.write(self.term.kw, data)
        self.wait(lambda: self.done >= self.sent, "the keys %r to be handled" % data)

    def screen(self, styled=False):
        with self.term.vlock:
            v = self.term.vt
            rows = v.lines
            if styled:
                out = v.styled(history=False).split("\n")
            else:
                out = ["".join(c for c, _ in r).rstrip() for r in rows]
        out += [""] * (self.term.rows - len(out))
        return "\n".join(out[:self.term.rows])

    def wait(self, cond, what="", timeout=WAIT):
        end = time.time() + timeout
        while time.time() < end:
            if self.error:
                raise AssertionError("the TUI crashed: %r" % self.error)
            if cond():
                return True
            time.sleep(0.01)
        raise AssertionError("timed out waiting for %s\n--- screen ---\n%s" % (what or cond, self.screen()))

    def wait_text(self, text, timeout=WAIT):
        return self.wait(lambda: text in self.screen(), repr(text), timeout)

    def idle(self):
        """Ready, not working, nothing queued, the last frame drawn and the screen unchanged for a moment."""
        a = self.app
        self.wait(lambda: a.ready and not a.busy and not a.queue and not a.events and not a.dirty, "idle")
        self.settle()

    def settle(self):
        last, same = None, 0
        end = time.time() + WAIT
        while same < 3 and time.time() < end:
            s = normalise(self.screen(styled=True))
            same = same + 1 if s == last else 0
            last = s
            time.sleep(0.03)

    def ready(self):
        a = self.app
        self.wait(lambda: a.ready and a.agent.gw.balance_usd is not None and not a.events and not a.dirty, "the agent to load")
        self.settle()

    def quit(self):
        if self.th.is_alive():
            self.app.quit = True
            try:
                os.write(self.app.wake_w, b"q")
            except OSError:
                pass
            self.th.join(WAIT)
        for fd in (self.term.kr, self.term.kw, self.app.wake_r, self.app.wake_w):
            try:
                os.close(fd)
            except OSError:
                pass


@unittest.skipUnless(POSIX, "the full-screen agent needs termios (POSIX)")
class TuiTest(unittest.TestCase):
    ENV = ("HOME", "LP_HOME", "LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL", "LP_MACHINE_AI", "NO_COLOR", "LP_SANDBOXED", "LP_AGENT_MODEL",
           "LP_NO_UPDATE_CHECK", "TERM", "COLORTERM", "COLORFGBG", "LP_THEME")

    def setUp(self):
        self.fake = GateFake()
        # /tmp, not $TMPDIR: the same path length on every machine, so notes that show a full path wrap the same way in the
        # snapshots (the random part is normalised). HOME is this folder: the status line shows ~/proj everywhere.
        self.home = tempfile.mkdtemp(prefix="lptui-home-", dir=TMP)
        self.work = os.path.join(self.home, "proj")
        os.makedirs(self.work)
        self.old = {k: os.environ.get(k) for k in self.ENV}
        for k in ("NO_COLOR", "LP_SANDBOXED", "LP_AGENT_MODEL", "LP_MACHINE_AI", "COLORTERM", "COLORFGBG", "LP_THEME"):
            os.environ.pop(k, None)             # the same 256-colour dark theme on every machine (a truecolor terminal changes the tints)
        os.environ.update({"HOME": self.home, "LP_HOME": os.path.join(self.home, ".logicpacks"), "LOGICPACKS_API_KEY": "lpk_test",
                           "LOGICPACKS_BASE_URL": self.fake.url, "LP_NO_UPDATE_CHECK": "1", "TERM": "xterm-256color"})
        from lp import aiapi, tui
        tui.set_theme(*tui.guess_theme())     # lp.tui guessed its theme at import, from this process's own terminal
        aiapi._gw = None
        aiapi._models.update(at=0, rows=None, key=None)
        self.h = None

    def tearDown(self):
        self.fake.release()
        if self.h:
            self.h.quit()
        self.fake.srv.shutdown()
        self.fake.srv.server_close()
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.home, ignore_errors=True)

    # -- helpers
    def start(self, cols=100, rows=30, mode=None, session=None, ready=True, preload=False):
        self.h = Harness(cols, rows, self.work, mode=mode, session=session, preload=preload)
        if ready:
            self.h.ready()
        return self.h

    def snap(self, name, got):
        got = normalise(got).rstrip("\n") + "\n"
        f = os.path.join(SNAP, name + ".txt")
        if os.environ.get("LP_UPDATE_SNAPSHOTS") or not os.path.exists(f):
            os.makedirs(SNAP, exist_ok=True)
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(got)
        with open(f, encoding="utf-8") as fh:
            self.assertEqual(got, fh.read(), "snapshot %s changed (LP_UPDATE_SNAPSHOTS=1 to accept)" % name)

    def assert_fits(self):
        """No row of the frame is wider than the terminal (a wider one wraps and breaks every row under it)."""
        rows, _ = self.h.app.frame()
        for r in rows:
            self.assertLessEqual(mdterm.dw(mdterm.ANSI_RX.sub("", r)), self.h.term.cols, repr(r))
        self.assertEqual(len(rows), self.h.term.rows)

    def send(self, text):
        self.h.type(text)
        self.h.type("\r")

    def session(self):
        return self.h.app.agent.s

    def write(self, rel, text):
        p = os.path.join(self.work, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def read(self, rel):
        with open(os.path.join(self.work, rel)) as f:
            return f.read()

    def assert_history_whole(self, msgs):
        """Every tool call has its answer right after it (else the gateway refuses the next request)."""
        for i, m in enumerate(msgs):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                ids = [tc["id"] for tc in m["tool_calls"]]
                got = [x.get("tool_call_id") for x in msgs[i + 1:i + 1 + len(ids)] if x.get("role") == "tool"]
                self.assertEqual(sorted(got), sorted(ids), msgs)

    # -- start
    def test_start_screens(self):
        for cols, rows in ((100, 30), (80, 24), (40, 20)):
            with self.subTest(size="%dx%d" % (cols, rows)):
                self.start(cols, rows)
                self.assert_fits()
                self.snap("start-%dx%d" % (cols, rows), self.h.screen())
                if cols == 100:
                    self.snap("start-100x30-styled", self.h.screen(styled=True))
                    # the cursor waits in the input box, after the prompt
                    self.assertEqual((self.h.term.vt.y, self.h.term.vt.x), (rows - 2, 3))
                    self.assertTrue(self.h.term.vt.cursor_visible)
                self.h.quit()

    def test_narrow_status_line_shortens_whole_parts(self):
        h = self.start(40, 20)
        h.app.model_label = "a-really-long-model-name-here-and-even-longer"
        last = mdterm.ANSI_RX.sub("", h.app.status_line(40))
        self.assertLessEqual(mdterm.dw(last), 40, last)
        self.assertIn("a-really-long-", last)
        self.assertIn("…", last)
        self.assertFalse("tok" in last and "tokens" not in last, last)     # whole parts drop, nothing cut mid-word

    def test_first_frame_before_the_agent_loads(self):
        h = self.start(ready=False)
        h.wait(lambda: len(h.term.raw) >= 2, "the first frame")
        v = VT(100, 30, scrollback=False)
        v.feed("".join(h.term.raw[:2]))           # open + the first frame: drawn before lp.agent was imported
        self.snap("first-frame-100x30", v.screen(history=False))
        self.assertIn("connecting…", v.screen().splitlines()[-1])
        h.ready()

    # -- answers
    def test_streaming_markdown_answer(self):
        h = self.start()
        gate = threading.Event()
        self.fake.script = [{"chunks": ["## Plan\n\nUse **lp pack find** and `lp deploy`.\n\n", "- first item\n- second ", gate,
                                        "item\n\n```py\nprint('hi')\n```\nDone.\n"]}]
        self.send("plan it")
        h.wait(lambda: self.fake.held.is_set() and "second" in h.screen(), "the answer mid-stream")
        h.settle()
        self.assert_fits()
        self.snap("stream-mid-100x30", h.screen())
        scr = h.screen()
        self.assertNotIn("**", scr)
        self.assertIn("lp pack find", scr)
        gate.set()
        h.idle()
        self.snap("stream-done-100x30", h.screen())
        self.snap("stream-done-100x30-styled", h.screen(styled=True))
        self.assertIn("print('hi')", h.screen())
        self.assertIn("1.1k tokens", h.screen().splitlines()[-1])

    # -- steps
    def test_tool_round_folds_to_one_line_and_ctrl_o_opens_it(self):
        self.write("notes.txt", "alpha\nbeta\n")
        h = self.start(mode="auto")
        self.fake.script = [calls(("read_file", {"path": "notes.txt"}), ("bash", {"command": "echo hello-from-shell"}),
                                  ("grep", {"pattern": "beta"})),
                            {"content": "Read it and ran one command."}]
        self.send("look around")
        h.idle()
        scr = h.screen()
        folded = [l for l in scr.splitlines() if "◇" in l]
        self.assertEqual(len(folded), 1, scr)
        self.assertIn("Read notes.txt · ran 1 shell command · searched 1 pattern", folded[0])
        self.assertNotIn("hello-from-shell", scr)
        self.snap("steps-folded-100x30", scr)
        h.type("\x0f")                              # Ctrl-O
        h.wait_text("hello-from-shell")
        h.settle()
        self.assert_fits()
        self.snap("steps-open-100x30", h.screen())
        self.assertIn("$ echo hello-from-shell", h.screen())
        h.type("\x0f")
        h.wait(lambda: "hello-from-shell" not in h.screen(), "the steps to fold again")

    # -- approvals
    def test_edit_approval_card_with_diff_then_yes_and_no(self):
        self.write("app.py", "def f():\n    return 1\n\n\ndef g():\n    return 'g'\n")
        h = self.start()
        self.fake.script = [calls(("edit_file", {"path": "app.py", "old_string": "    return 1\n", "new_string": "    # two now\n    return 2\n"})),
                            {"content": "Changed f to return 2."}]
        self.send("make f return 2")
        h.wait(lambda: h.app.pending is not None and "Allow this step?" in h.screen(), "the approval card")
        h.settle()
        self.assert_fits()
        self.snap("approval-card-100x30", h.screen())
        styled = h.screen(styled=True)
        self.snap("approval-card-100x30-styled", styled)
        self.assertIn("<38;5;217;48;5;52>−      return 1", styled)         # removed line: red on dark red
        self.assertIn("<38;5;114;48;5;22>+      return 2", styled)         # added line: green on dark green
        self.assertEqual(self.read("app.py").count("return 1"), 1)              # nothing written before the answer
        h.type("y")
        h.idle()
        self.assertIn("return 2", self.read("app.py"))
        self.assertNotIn("Allow this step?", h.screen())
        self.assertIn("Changed f to return 2.", h.screen())
        self.snap("approval-yes-100x30", h.screen())
        # and no: the file stays as it is, the model hears "denied"
        self.fake.script = [calls(("edit_file", {"path": "app.py", "old_string": "return 2", "new_string": "return 3"})),
                            {"content": "Left it alone."}]
        self.send("now 3")
        h.wait(lambda: h.app.pending is not None, "the second approval card")
        h.type("n")
        h.idle()
        self.assertNotIn("return 3", self.read("app.py"))
        tool = [m for m in self.fake.requests[-1]["messages"] if m["role"] == "tool"][-1]
        self.assertTrue(tool["content"].startswith("denied"), tool)
        self.assertIn("1 denied", h.screen())
        self.snap("approval-no-100x30", h.screen())

    def test_shell_approval_card_and_esc_on_it(self):
        h = self.start()
        self.fake.script = [calls(("bash", {"command": "touch made-by-shell"})), {"content": "never asked"}]
        self.send("run it")
        h.wait(lambda: h.app.pending is not None, "the approval card")
        h.settle()
        self.assertIn("$ touch made-by-shell", h.screen())
        self.assertIn("y allow", h.screen())
        h.type("\x1b")                              # Esc on the card: deny and stop the turn
        h.idle()
        self.assertFalse(os.path.exists(os.path.join(self.work, "made-by-shell")))
        self.assertEqual(len(self.fake.requests), 1)    # stopped: no follow-up request
        self.assert_history_whole(self.session()["messages"])

    def test_plan_mode_refuses_a_write(self):
        h = self.start(mode="plan")
        self.assertIn("PLAN", h.screen().splitlines()[-1])
        self.fake.script = [calls(("write_file", {"path": "new.txt", "content": "x\n"})),
                            {"content": "Plan: 1. write new.txt with x. Switch to ask or auto to run it."}]
        self.send("make new.txt")
        h.idle()
        self.assertFalse(os.path.exists(os.path.join(self.work, "new.txt")))
        tool = [m for m in self.fake.requests[-1]["messages"] if m["role"] == "tool"][-1]
        self.assertTrue(tool["content"].startswith("not run: plan mode"), tool)
        self.assertIn("PLAN MODE is on", self.fake.requests[0]["messages"][0]["content"])
        self.assertIn("1 skipped (plan mode)", h.screen())
        self.assertIsNone(h.app.pending)
        self.snap("plan-refuses-write-100x30", h.screen())
        h.type("\x1b[Z")                            # Shift-Tab: plan -> ask
        h.wait(lambda: " ASK " in h.screen().splitlines()[-1], "ask mode")

    def test_folded_line_does_not_claim_a_skipped_write(self):
        h = self.start(mode="plan")
        self.fake.script = [calls(("write_file", {"path": "new.txt", "content": "x\n"})), {"content": "Plan."}]
        self.send("make new.txt")
        h.idle()
        self.assertNotIn("Wrote new.txt", h.screen())

    def test_full_width_rows_keep_their_last_cell(self):
        h = self.start(80, 24)
        sep = h.screen().splitlines()[-3]
        self.assertEqual(sep, "─" * 80)

    # -- popups
    def test_slash_popup(self):
        h = self.start(80, 24)
        h.type("/")
        h.wait(lambda: h.app.popup and h.app.popup["kind"] == "slash", "the / popup")
        h.settle()
        self.assert_fits()
        self.snap("slash-popup-80x24", h.screen())
        h.type("mo")
        h.wait(lambda: [i[0] for i in h.app.popup["items"]] == ["/model", "/mode", "/mouse"], "/mo to filter")
        h.type("\x1b[B")                            # down: /mode
        h.wait(lambda: h.app.popup["sel"] == 1, "the selection")
        h.type("\t")                                # Tab puts it in the input
        h.wait(lambda: h.app.ed.text == "/mode ", "the command in the input")
        h.type("plan\r")
        h.wait(lambda: h.app.mode == "plan", "/mode plan")
        h.type("/he")
        h.wait(lambda: h.app.popup is not None, "the popup")
        h.type("\x1b")                              # Esc closes the popup, keeps the text
        h.wait(lambda: h.app.popup is None, "the popup to close")
        self.assertEqual(h.app.ed.text, "/he")

    def test_at_file_finder(self):
        for rel in ("src/main.py", "src/util.py", "README.md", "docs/guide.md", "tests/test_main.py"):
            self.write(rel, "x = 1\n")
        h = self.start(80, 24)
        h.type("look at @")
        h.wait(lambda: h.app.files.ready, "the file index")
        h.type("mai")
        h.wait(lambda: h.app.popup and h.app.popup["items"] and h.app.popup["items"][0][0] == "src/main.py", "the fuzzy match")
        h.settle()
        self.assert_fits()
        self.snap("at-finder-80x24", h.screen())
        h.type("\t")
        h.wait(lambda: h.app.ed.text == "look at @src/main.py ", "the path in the input")
        self.fake.script = [{"content": "It sets x."}]
        h.type("\r")
        h.idle()
        user = [m for m in self.fake.requests[-1]["messages"] if m["role"] == "user"][-1]["content"]
        self.assertIn("[file src/main.py]\nx = 1", user)

    def test_at_popup_refreshes_when_the_index_is_ready(self):
        for i in range(3):
            self.write("f%d.txt" % i, "")
        h = self.start(80, 24)
        h.type("@")
        h.wait(lambda: h.app.files.ready, "the file index")
        h.wait(lambda: "f0.txt" in h.screen(), "the popup to show files", timeout=2)

    # -- undo
    def test_undo_restores_the_file(self):
        self.write("f.txt", "one\n")
        h = self.start()        # ask mode: each diff is drawn before the step runs (auto mode races, see test_auto_mode_diff_*)
        self.fake.script = [calls(("edit_file", {"path": "f.txt", "old_string": "one", "new_string": "two"})),
                            calls(("write_file", {"path": "new.txt", "content": "fresh\n"})),
                            {"content": "Edited f.txt and wrote new.txt."}]
        self.send("edit")
        for _ in range(2):
            h.wait(lambda: h.app.pending is not None, "the approval card")
            h.type("y")
        h.idle()
        self.assertEqual(self.read("f.txt"), "two\n")
        self.assertEqual(self.read("new.txt"), "fresh\n")
        self.send("/undo")
        h.wait_text("undid writing")
        self.assertFalse(os.path.exists(os.path.join(self.work, "new.txt")))
        self.send("/undo")
        h.wait_text("undid the edit")
        self.assertEqual(self.read("f.txt"), "one\n")
        self.assertNotIn(self.work + os.sep, h.screen(), "paths in this folder are shown relative to it")
        h.idle()
        self.snap("undo-100x30", h.screen())
        self.send("/undo")
        h.wait_text("nothing to undo")
        notes = [m["content"] for m in self.session()["messages"] if m["role"] == "user" and m["content"].startswith("[note from lp")]
        self.assertEqual(len(notes), 2)

    def test_undo_refuses_when_the_file_changed_after(self):
        self.write("f.txt", "one\n")
        h = self.start(mode="auto")
        self.fake.script = [calls(("edit_file", {"path": "f.txt", "old_string": "one", "new_string": "two"})), {"content": "ok"}]
        self.send("edit")
        h.idle()
        self.write("f.txt", "someone else\n")
        self.send("/undo")
        h.wait_text("/undo force puts it back")
        self.assertEqual(self.read("f.txt"), "someone else\n")

    def test_auto_mode_diff_is_made_before_the_write(self):
        h = self.start(mode="auto")
        handle = h.app.handle

        def slow(ev):                 # a busy UI thread: the worker writes the file before the step event is drawn
            if ev[0] == "step":
                time.sleep(0.5)
            return handle(ev)
        h.app.handle = slow
        self.fake.script = [calls(("write_file", {"path": "new.txt", "content": "fresh\n"})), {"content": "Wrote it."}]
        self.send("write")
        h.idle()
        self.assertIn("wrote new.txt (+1 −0)", h.screen().lower())

    # -- Esc
    def test_esc_stops_a_stream_and_the_next_turn_works(self):
        h = self.start()
        gate = threading.Event()
        self.fake.script = [{"chunks": ["Partial answer that ", gate, "never arrives"]}]
        self.send("go")
        h.wait(lambda: self.fake.held.is_set() and "Partial answer" in h.screen(), "the answer mid-stream")
        t = time.time()
        h.type("\x1b")
        h.wait(lambda: not h.app.busy, "the turn to stop")
        self.assertLess(time.time() - t, 5)
        h.idle()
        self.assertIn("stopped", h.screen())
        self.snap("esc-stream-100x30", h.screen())
        msgs = self.session()["messages"]
        self.assertEqual(msgs[-1]["role"], "assistant")
        self.assertTrue(msgs[-1]["content"].endswith("[stopped by the person]"), msgs[-1])
        self.assertNotIn("never arrives", msgs[-1]["content"])
        self.fake.script = [{"content": "Back again."}]
        self.send("go on")
        h.idle()
        self.assertIn("Back again.", h.screen())
        self.assert_history_whole(self.fake.requests[-1]["messages"])

    def test_esc_kills_a_running_shell_command(self):
        h = self.start(mode="auto")
        marker = "lptui-esc-marker"
        self.fake.script = [calls(("bash", {"command": "sleep 41 & sleep 42; echo %s" % marker}), ("read_file", {"path": "."})),
                            {"content": "should not be asked"}]
        self.send("wait a bit")
        h.wait(lambda: h.app.agent and h.app.agent.tools.proc is not None, "the shell command to start")
        pgid = h.app.agent.tools.proc.pid
        h.wait(lambda: "sleep 41" in h.screen(), "the running step on screen")
        h.settle()
        self.snap("shell-running-100x30", h.screen())
        h.type("\x1b")
        h.wait(lambda: not h.app.busy, "the turn to stop")
        h.idle()
        with self.assertRaises(ProcessLookupError):     # the whole process group is gone (both sleeps)
            os.killpg(pgid, 0)
        self.assertIn("1 stopped", h.screen())
        self.assertEqual(len(self.fake.requests), 1)
        msgs = self.session()["messages"]
        self.assert_history_whole(msgs)
        tools = [m["content"] for m in msgs if m["role"] == "tool"]
        self.assertEqual(tools, ["stopped by the person (Ctrl-C)", "not run: the person stopped the previous step"])
        self.snap("esc-shell-100x30", h.screen())
        self.fake.script = [{"content": "ok, stopped."}]
        self.send("fine")
        h.idle()
        self.assert_history_whole(self.fake.requests[-1]["messages"])
        self.assertIn("ok, stopped.", h.screen())

    # -- typing while it works
    def test_message_typed_while_busy_is_queued(self):
        h = self.start()
        gate = threading.Event()
        self.fake.script = [{"chunks": ["Working on the first ", gate, "one.\n"]}, {"content": "Second answer."}]
        self.send("first")
        h.wait(lambda: self.fake.held.is_set() and "Working on the first" in h.screen(), "the first answer to be held")
        self.send("second")
        h.wait_text("queued second")                          # shown above the input until it goes out
        h.settle()
        self.snap("queued-100x30", h.screen())
        self.assertEqual(len(self.fake.requests), 1)
        gate.set()
        h.idle()
        self.assertEqual(len(self.fake.requests), 2)
        self.assertEqual([m["content"] for m in self.fake.requests[1]["messages"] if m["role"] == "user"], ["first", "second"])
        self.assertNotIn("queued", h.screen())
        self.assertIn("Second answer.", h.screen())

    # -- resize
    def test_resize_redraws_at_the_new_size(self):
        h = self.start()
        self.fake.script = [{"content": "A long answer line that will need to wrap once the terminal gets narrower than it is now, "
                                        "which is the point of this test.\n\n- a list item\n"}]
        self.send("hello there")
        h.idle()
        for cols, rows in ((60, 20), (40, 20), (120, 35)):
            h.term.resize(cols, rows)
            h.type("\x0c")                          # the app reads the new size on SIGWINCH (pty test); here Ctrl-L redraws
            h.wait(lambda: h.screen().splitlines()[-1].strip() != "", "the redraw")
            h.idle()
            self.assert_fits()
            self.snap("resize-%dx%d" % (cols, rows), h.screen())

    # -- NO_COLOR
    def test_no_color(self):
        os.environ["NO_COLOR"] = "1"
        h = self.start(80, 24)
        self.fake.script = [{"content": "Some **bold** and `code`.\n"}]
        self.send("hi")
        h.idle()
        styled = h.screen(styled=True)
        colours = set(re.findall(r"<([0-9;]+)>", styled))
        bad = [c for c in colours if re.search(r"(^|;)(3[0-8]|4[0-8]|9[0-7]|10[0-7])(;|$)", c)]
        self.assertEqual(bad, [], "colours under NO_COLOR")
        self.snap("no-color-80x24-styled", styled)

    def test_no_color_layout(self):
        """Until the NO_COLOR bug is fixed: at least the same layout as with colour."""
        os.environ["NO_COLOR"] = "1"
        h = self.start(80, 24)
        self.fake.script = [{"content": "Some **bold** and `code`.\n"}]
        self.send("hi")
        h.idle()
        self.assert_fits()
        self.snap("no-color-80x24", h.screen())

    # -- --continue / --resume
    def test_continue_rebuilds_the_transcript(self):
        from lp import agent
        s = {"id": "20261228-101010-abcd", "cwd": self.work, "created": time.time(), "model": "deepseek-flash",
             "usage": {"in": 12000, "out": 800, "calls": 3}, "messages": [
                 {"role": "user", "content": "what is in notes.txt?\n[file notes.txt]\nalpha"},
                 dict({"role": "assistant", "content": None}, **calls(("read_file", {"path": "notes.txt"}), ("bash", {"command": "wc -l notes.txt"}))),
                 {"role": "tool", "tool_call_id": "c0", "content": "     1\talpha"},
                 {"role": "tool", "tool_call_id": "c1", "content": "1 notes.txt"},
                 {"role": "assistant", "content": "It holds **one** line: `alpha`."},
                 {"role": "user", "content": "[note from lp: the person used /undo: x. Re-read the file before you edit it again.]"},
                 {"role": "user", "content": "delete it"},
                 dict({"role": "assistant", "content": "Asking first."}, **calls(("bash", {"command": "rm notes.txt"}))),
                 {"role": "tool", "tool_call_id": "c0", "content": "denied: the person said no"},
                 {"role": "assistant", "content": "Left notes.txt as it is."}]}
        agent.save_session(s)
        loaded = agent.load_session(s["id"][-4:])           # what --resume abcd / --continue hand to the App
        h = self.start(session=loaded, preload=True)
        h.wait_text("continuing 20261228-101010-abcd · 10 messages")
        h.idle()
        scr = h.screen()
        self.assertIn("❯ what is in notes.txt?", scr)
        self.assertNotIn("[file notes.txt]", scr)
        self.assertNotIn("note from lp", scr)
        self.assertIn("Read notes.txt · ran 1 shell command", scr)
        self.assertIn("1 denied", scr)
        self.assertIn("It holds one line: alpha.", scr)
        self.snap("continue-100x30", scr)
        self.assertIn("12.8k tokens", scr.splitlines()[-1])
        h.type("\x0f")
        h.wait_text("$ wc -l notes.txt")
        self.fake.script = [{"content": "Still here."}]
        self.send("and now?")
        h.idle()
        msgs = self.fake.requests[-1]["messages"]
        self.assertEqual([m["content"] for m in msgs if m["role"] == "user"][-1], "and now?")
        self.assertEqual(len(msgs), 1 + 10 + 1)

    def test_continue_with_tool_calls_does_not_crash(self):
        from lp import agent
        s = {"id": "20261228-121212-cafe", "cwd": self.work, "created": time.time(), "messages": [
            {"role": "user", "content": "list"}, dict({"role": "assistant", "content": None}, **calls(("list_dir", {"path": "."}))),
            {"role": "tool", "tool_call_id": "c0", "content": "(empty)"}, {"role": "assistant", "content": "Empty."}]}
        agent.save_session(s)
        self.start(session=agent.load_session(s["id"]))

    def test_queued_message_stays_below_the_running_answer(self):
        h = self.start()
        gate = threading.Event()
        self.fake.script = [{"chunks": [gate, "Answer to the first.\n"]}, {"content": "Second answer."}]
        self.send("first")
        h.wait(lambda: self.fake.held.is_set(), "the first request (nothing streamed yet: thinking)")
        self.send("second")
        gate.set()
        h.wait(lambda: "Answer to the first." in h.screen() and "❯ second" in h.screen(), "the answer and the queued line")
        scr = h.screen()
        self.assertLess(scr.index("Answer to the first."), scr.index("❯ second"), scr)

    # -- quitting
    def test_ctrl_d_quits_and_leaves_the_alt_screen(self):
        h = self.start(80, 24)
        h.type("\x04")
        h.th.join(WAIT)
        self.assertFalse(h.th.is_alive())
        self.assertIsNone(h.error)
        self.assertIsNone(h.term.vt.alt)
        self.assertTrue(h.term.vt.cursor_visible)

    def test_keys_parser(self):
        k = tui.Keys()
        self.assertEqual(k.feed(b"ab\r\x1b[A\x1b[Z\x0f\x1b\r"), [("text", "ab"), "enter", "up", "shift-tab", "toggle", "newline"])
        self.assertEqual(k.feed(b"\x1b"), [])
        self.assertEqual(k.feed(b"", final=True), ["esc"])
        self.assertEqual(k.feed(b"\x1b[200~line1\r\nline2\x1b[201~"), [("paste", "line1\nline2")])
        self.assertEqual(k.feed("é漢".encode()[:3]), [("text", "é")])
        self.assertEqual(k.feed("漢".encode()[1:]), [("text", "漢")])
        self.assertEqual(k.feed(b"\x1b[<64;10;5M\x1b[<65;10;5M"), ["wheel-up", "wheel-down"])


# ------------------------------------------------------------------ a real `python -m lp agent --tui` in a pty
@unittest.skipUnless(POSIX, "pty")
class TuiPtyTest(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="lptui-pty-"))
        self.work = os.path.join(self.home, "proj")
        os.makedirs(self.work)
        self.env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "LP_SANDBOXED", "LP_AGENT_MODEL", "LP_MACHINE_AI",
                                                                     "COLORTERM", "COLORFGBG", "LP_THEME")}
        self.env.update({"HOME": self.home, "LP_HOME": os.path.join(self.home, ".logicpacks"), "LOGICPACKS_API_KEY": "lpk_test",
                         "LOGICPACKS_BASE_URL": self.fake.url, "LP_NO_UPDATE_CHECK": "1", "TERM": "xterm-256color",
                         "PYTHONPATH": ROOT, "LANG": "en_US.UTF-8"})
        self.p = None

    def tearDown(self):
        if self.p and self.p.poll() is None:
            self.p.kill()
            self.p.wait()
        self.fake.srv.shutdown()
        self.fake.srv.server_close()
        shutil.rmtree(self.home, ignore_errors=True)

    def spawn(self, args, cols=100, rows=30):
        import fcntl
        import pty
        import struct
        import termios
        self.m, self.s = pty.openpty()
        fcntl.ioctl(self.s, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.before = termios.tcgetattr(self.s)
        self.vt = VT(cols, rows)
        self.p = subprocess.Popen([sys.executable, "-m", "lp", "agent", "--tui"] + args, stdin=self.s, stdout=self.s, stderr=self.s,
                                  cwd=self.work, env=self.env, start_new_session=True, close_fds=True)
        self.out = b""

    def pump(self, until, what, timeout=WAIT):
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([self.m], [], [], 0.05)
            if r:
                try:
                    d = os.read(self.m, 65536)
                except OSError:
                    d = b""
                self.out += d
                self.vt.feed(d.decode("utf-8", "replace"))
            if until():
                return
        raise AssertionError("timed out waiting for %s\n--- screen ---\n%s" % (what, self.vt.screen(history=False)))

    def resize(self, cols, rows):
        import fcntl
        import struct
        import termios
        fcntl.ioctl(self.s, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.kill(self.p.pid, signal.SIGWINCH)

    def test_type_enter_answer_resize_ctrl_d(self):
        import termios
        self.fake.script = [{"content": "Hello from the **fake** gateway."}]
        self.spawn([])
        self.pump(lambda: "left" in self.vt.screen(history=False).splitlines()[-1:][0] if self.vt.screen(history=False) else False,
                  "the agent to load")
        self.assertIsNotNone(self.vt.alt)                       # alternate screen
        os.write(self.m, b"say hi")
        self.pump(lambda: "say hi" in self.vt.screen(history=False), "the typed text")
        os.write(self.m, b"\r")
        self.pump(lambda: "Hello from the fake gateway." in self.vt.screen(history=False), "the answer")
        self.assertEqual(self.fake.requests[-1]["messages"][-1], {"role": "user", "content": "say hi"})
        # resize: the app reads the new size on SIGWINCH and redraws every row at the new width
        self.resize(60, 20)
        self.vt = VT(60, 20)
        self.vt.feed("\033[?1049h")
        self.pump(lambda: "Hello from the fake gateway." in self.vt.screen(history=False) and
                  len(self.vt.screen(history=False).splitlines()) == 20, "the redraw at 60x20")
        os.write(self.m, b"\x04")                               # Ctrl-D on an empty input quits
        self.pump(lambda: self.p.poll() is not None, "lp to exit")
        self.assertEqual(self.p.wait(WAIT), 0)
        try:
            while select.select([self.m], [], [], 0.2)[0]:
                d = os.read(self.m, 65536)
                if not d:
                    break
                self.out += d
                self.vt.feed(d.decode("utf-8", "replace"))
        except OSError:
            pass
        tail = self.out.decode("utf-8", "replace")
        self.assertIn("\033[?1049l", tail)                      # left the alternate screen
        self.assertIsNone(self.vt.alt)
        self.assertGreater(tail.rfind("\033[?25h"), tail.rfind("\033[?25l"))     # cursor shown again
        self.assertGreater(tail.rfind("\033[?2004l"), tail.rfind("\033[?2004h"))  # bracketed paste off
        after = termios.tcgetattr(self.s)
        pendin = getattr(termios, "PENDIN", 0)                  # the kernel's own "retype pending input" flag, not ours
        after[3] &= ~pendin
        self.before[3] &= ~pendin
        self.assertEqual(after, self.before)                    # the terminal modes are back as they were (echo, canonical, signals)
        self.assertIn("session saved: lp agent --tui --resume", self.vt.screen())

    def test_continue_in_a_pty(self):
        sys.path.insert(0, ROOT)
        old = {k: os.environ.get(k) for k in ("LP_HOME",)}
        os.environ["LP_HOME"] = self.env["LP_HOME"]
        try:
            from lp import agent
            agent.save_session({"id": "20261228-111111-beef", "cwd": self.work, "created": time.time(), "model": "deepseek-flash",
                                "usage": {"in": 0, "out": 0, "calls": 0},
                                "messages": [{"role": "user", "content": "remember kiwi"}, {"role": "assistant", "content": "Kiwi noted."}]})
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.spawn(["--continue"], 80, 24)
        self.pump(lambda: "Kiwi noted." in self.vt.screen(history=False) and "continuing 20261228-111111-beef" in self.vt.screen(history=False),
                  "the rebuilt transcript")
        self.assertIn("❯ remember kiwi", self.vt.screen(history=False))
        os.write(self.m, b"\x04")
        self.pump(lambda: self.p.poll() is not None, "lp to exit")
        self.assertEqual(self.p.wait(WAIT), 0)


if __name__ == "__main__":
    unittest.main()
