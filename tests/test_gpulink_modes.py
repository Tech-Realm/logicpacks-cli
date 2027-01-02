"""lpc gpu modes (M17, lp/gpurent/link/modes.py + its hooks in session.py / cli.py): the menu, the no-prompt rule, sync, note,
move, bring-back, `lpc gpu sync`, and that no error path leaves a rental running silently.

Runs on tests/test_lpc_gpu.py's fake Vast + fake ssh. filesel / xfer / watch / move are mocked at their module boundary
(their own helpers test them); note is the real one (merged)."""
import builtins
import io
import json
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_lpc_gpu import Base  # noqa: E402
from lp.gpurent.link import filesel, modes, move, note, watch, xfer  # noqa: E402
from lp.util import LpError  # noqa: E402


class FakeLoop:
    made = []

    def __init__(self, remote, root, remote_dir, interval=1.0, with_secrets=()):
        self.args = (root, remote_dir, tuple(with_secrets))
        self.calls = []
        FakeLoop.made.append(self)

    def start(self):
        self.calls.append("start")

    def stop(self, final=True):
        self.calls.append("stop-final" if final else "stop")

    def status(self):
        return {"state": "running" if self.calls == ["start"] else "stopped", "last_push": 1, "last_pull": 2, "conflicts": 0}


def no_prompt(*a, **k):
    raise AssertionError("prompted: %r" % (a,))


class Modes(Base):
    def setUp(self):
        super().setUp()
        FakeLoop.made = []
        self.work = os.path.realpath(self.work)      # macOS: /var is /private/var (os.getcwd() answers the real path)
        os.chdir(self.work)                          # Windows: realpath gives the long name, the temp dir may be RUNNER~1
        self.pushed, self.pulled = [], []
        with open(os.path.join(self.work, "train.py"), "w") as f:
            f.write("print(1)\n")
        self.push_result = xfer.Result(ok=True, sent=1)
        self.pull_result = xfer.Result(ok=True, changed=["train.py"])

        def select(root, with_secrets=(), extra_ignores=()):
            return filesel.Selection(root=root, files=["train.py"], skipped_secret=[(".env", "env-file")], total_bytes=9)

        def push(remote, sel, remote_dir, delete=False):
            self.pushed.append((remote.rid, tuple(sel.files), remote_dir))
            if isinstance(self.push_result, BaseException):
                raise self.push_result
            return self.push_result

        def pull(remote, root, remote_dir, exclude_secret=True, only=None):
            self.pulled.append((remote.rid, root, remote_dir))
            return self.pull_result
        for p in (mock.patch.object(filesel, "select", select), mock.patch.object(xfer, "push", push),
                  mock.patch.object(xfer, "pull", pull), mock.patch.object(watch, "SyncLoop", FakeLoop)):
            p.start()
            self.addCleanup(p.stop)

    # ---------------------------------------------------------- helpers
    def lpc(self, argv):
        from lp.lpc import main as lpcmain
        o, e = io.StringIO(), io.StringIO()
        old = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = o, e
        try:
            rc = lpcmain.main(argv)
        finally:
            sys.stdout, sys.stderr = old
            for k in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT", "LPC_NO_BROWSER"):
                os.environ.pop(k, None)
        return rc, o.getvalue(), e.getvalue()

    def gpu(self, argv):
        from lp.gpurent import cli
        o, e = io.StringIO(), io.StringIO()
        old = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = o, e
        try:
            rc = cli.main(argv)
        finally:
            sys.stdout, sys.stderr = old
        return rc, o.getvalue(), e.getvalue()

    def interactive(self):
        return [c for c in self.ssh_calls() if c[0] == "-t"]

    def gpu_json(self):
        with open(os.path.join(self.work, ".lpc", "gpu.json")) as f:
            return json.load(f)


class TestChoose(unittest.TestCase):
    def test_menu_text_and_answers(self):
        self.assertEqual(modes.MENU.rstrip(), "What do you want on the GPU? [t]erminal [s]ync [n]ote [m]ove")
        asked = []

        def ask(q):
            asked.append(q)
            return seq.pop(0)
        for answers, want in (([""], "terminal"), (["t"], "terminal"), (["S"], "sync"), (["n"], "note"), (["move"], "move"),
                              (["x", "zz", "m"], "move")):
            seq = list(answers)
            self.assertEqual(modes.choose(None, tty=True, ask=ask, out=io.StringIO()), want)
        self.assertEqual(asked[0], modes.MENU)

    def test_flags_json_and_no_tty_never_ask(self):
        for m in modes.MODES:
            self.assertEqual(modes.choose(m, tty=True, ask=no_prompt), m)
        self.assertEqual(modes.choose(None, tty=True, json_out=True, ask=no_prompt), "note")
        self.assertEqual(modes.choose(None, tty=False, ask=no_prompt), "note")
        with mock.patch.object(builtins, "input", no_prompt):
            self.assertEqual(modes.choose(None, tty=False), "note")
        with self.assertRaises(LpError):
            modes.choose("shell")

    def test_sync_in_the_home_folder_asks_again(self):
        seq = ["s", "t"]
        err = io.StringIO()
        m = modes.choose(None, tty=True, ask=lambda q: seq.pop(0), root=os.path.expanduser("~"), out=err)
        self.assertEqual(m, "terminal")
        self.assertIn("home folder", err.getvalue())

    def test_remote_dir_and_secret_paths(self):
        self.assertEqual(modes.remote_dir_for("/x/my proj"), "~/my_proj")
        self.assertEqual(modes.remote_dir_for("/x/.hidden"), "~/hidden")
        self.assertIsNotNone(modes.check_root("sync", "/"))
        home = os.path.realpath(os.path.expanduser("~"))
        self.assertIn("holds your home folder", modes.check_root("sync", os.path.dirname(home)))
        self.assertIn("home folder", modes.check_root("move", home))
        self.assertIsNone(modes.check_root("note", os.path.expanduser("~")))
        with self.assertRaises(LpError) as e:
            modes.secret_relpaths("/tmp", ["../etc/passwd"])
        self.assertEqual(e.exception.code, 2)

    def test_session_cmd_starts_in_the_folder(self):
        from lp.gpurent import keys
        rec = {"link": {"mode": "sync", "remote_dir": "~/proj"}}
        self.assertIn('cd "$HOME"/proj 2>/dev/null || cd ~', modes.session_cmd(keys.SESSION_CMD, rec))
        self.assertEqual(modes.session_cmd(keys.SESSION_CMD, {"link": {"mode": "note"}}), keys.SESSION_CMD)
        self.assertEqual(modes.session_cmd(keys.SESSION_CMD, {"link": {"mode": "sync", "remote_dir": "~/a;rm"}}), keys.SESSION_CMD)


class TestNoPrompt(Modes):
    """the matrix: --json, or no TTY, without a mode flag is note; nothing ever asks"""

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(builtins, "input", no_prompt), mock.patch.object(modes, "_prompt", no_prompt)):
            p.start()
            self.addCleanup(p.stop)
        from lp.lpc import out as lpcout
        for name in ("ask", "confirm"):
            real = getattr(lpcout, name)

            def guarded(q, *a, _real=real, **k):     # confirm under --yes is fine (answers without reading); reading is not
                if not lpcout.yes() or name == "ask":
                    raise AssertionError("prompted: %s" % q)
                return _real(q, *a, **k)
            p = mock.patch.object(lpcout, name, guarded)
            p.start()
            self.addCleanup(p.stop)

    def test_json_without_a_flag_is_note(self):
        rc, o, e = self.lpc(["gpu", "RTX4090", "--yes", "--json"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual(d["mode"], "note")
        self.assertEqual(d["state"], "running")
        self.assertEqual(d["note_path"], os.path.join(self.work, "GPU-ACCESS.md"))
        self.assertEqual(self.interactive(), [])
        g = self.gpu_json()
        self.assertEqual((g["id"], g["state"], g["mode"]), (d["id"], "running", "note"))
        rc, o, _ = self.lpc(["gpu", "stop", d["id"], "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.gpu_json()["state"], "stopped")
        self.assertIsNotNone(self.gpu_json()["cost_usd"])
        self.assertEqual(self.fake.instances, {})
        self.no_secret_anywhere()

    def test_no_tty_without_json_is_note_too(self):
        rc, o, e = self.lpc(["gpu", "RTX4090", "--yes"])      # test stdin is no TTY
        self.assertEqual(rc, 0, e)
        self.assertEqual(self.interactive(), [])
        self.assertEqual(self.gpu_json()["mode"], "note")
        self.assertIn("Still running", o + e)
        self.lpc(["gpu", "stop", "--all", "--json"])

    def test_json_sync_pushes_and_brings_back_on_stop_without_asking(self):
        rc, o, e = self.lpc(["gpu", "RTX4090", "--yes", "--json", "--sync"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual(d["mode"], "sync")
        self.assertEqual(self.pushed, [(d["id"], ("train.py",), "~/work")])
        self.assertEqual(d["sync"]["kept_secret"], 1)
        self.assertEqual(d["sync"]["kept_back"], [{"path": ".env", "reason": "env-file"}])
        self.assertEqual(set(d["sync"]) >= {"state", "last_push", "last_pull", "conflicts"}, True)
        self.assertFalse(d["sync"]["live"])
        self.assertEqual(FakeLoop.made, [])          # no live loop without a terminal here
        rc, o, e = self.lpc(["gpu", "stop", d["id"], "--json"])
        self.assertEqual(rc, 0, e)
        self.assertEqual(self.pulled, [(d["id"], self.work, "~/work")])    # bring back: yes without a terminal
        self.assertEqual(self.gpu_json()["state"], "stopped")

    def test_runpod_proxy_ssh_falls_back_to_terminal_with_a_warning(self):
        with mock.patch.object(modes, "proxy_only", lambda rec: modes.PROXY_SSH):
            rc, o, e = self.lpc(["gpu", "RTX4090", "--yes", "--json", "--sync"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual((d["mode"], d["warning"]), ("terminal", modes.PROXY_SSH))
        self.assertEqual(self.pushed, [])
        self.assertFalse(os.path.exists(os.path.join(self.work, "GPU-ACCESS.md")))
        self.lpc(["gpu", "stop", d["id"], "--json"])

    def test_no_bring_back(self):
        rc, o, _ = self.lpc(["gpu", "RTX4090", "--yes", "--json", "--sync"])
        rid = json.loads(o)["id"]
        rc, o, e = self.lpc(["gpu", "stop", rid, "--json", "--no-bring-back"])
        self.assertEqual(rc, 0, e)
        self.assertEqual(self.pulled, [])
        self.assertEqual(self.fake.instances, {})

    def test_command_with_sync_runs_in_the_folder_and_brings_back(self):
        rc, o, e = self.lpc(["gpu", "any", "--yes", "--json", "--sync", "--", "python", "train.py"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual(d["state"], "destroyed")
        self.assertIn('ran:cd "$HOME"/work && python train.py', d["output"])
        self.assertEqual(len(self.pulled), 1)
        self.assertEqual(self.gpu_json()["state"], "stopped")
        self.assertIn("cost", e)

    def test_a_one_off_command_writes_no_note(self):
        rc, o, e = self.lpc(["gpu", "any", "--yes", "--json", "--", "nvidia-smi"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual((d["mode"], d["state"], d["note_path"]), ("terminal", "destroyed", None))
        self.assertEqual(os.listdir(self.work), ["train.py"])


class TestInteractive(Modes):
    def start(self, gpu="RTX4090", ask=None, **kw):
        kw.setdefault("mode", None)
        kw.setdefault("root", self.work)
        return super().start(gpu, ask=ask, **kw)

    def test_terminal_is_todays_flow(self):
        from lp.gpurent import keys
        ask = self.answers("", "", "")
        r = self.start(ask=ask)
        self.assertEqual(len(ask.asked), 3)
        self.assertTrue(ask.asked[0].startswith("Rent it?"))
        self.assertEqual(ask.asked[1], modes.MENU)
        self.assertRegex(ask.asked[2], r"^Stop the GPU\? \(cost so far \$\d\.\d{3}\) \[Y/n\] $")
        self.assertEqual(self.interactive()[0][-1], keys.SESSION_CMD)     # byte-for-byte the same shell
        self.assertEqual(r["state"], "destroyed")
        self.assertFalse(os.path.exists(os.path.join(self.work, "GPU-ACCESS.md")))
        self.assertEqual(self.pushed, [])

    def test_sync_flow(self):
        ask = self.answers("", "s", "", "")
        r = self.start(ask=ask)
        self.assertEqual([q.split("?")[0] for q in ask.asked], ["Rent it", "What do you want on the GPU", "Stop the GPU", "Bring changes back"])
        self.assertEqual(self.pushed, [(r["id"], ("train.py",), "~/work")])
        self.assertIn('cd "$HOME"/work', self.interactive()[0][-1])
        self.assertEqual(FakeLoop.made[0].calls, ["start", "stop"])
        self.assertEqual(self.pulled, [(r["id"], self.work, "~/work")])
        self.assertEqual(r["state"], "destroyed")
        out = self.out.getvalue()
        self.assertIn("kept here (secret): .env (env-file)", out)
        self.assertLess(out.index("Brought back 1 changed file"), out.index("Stopped %s" % r["id"]))
        self.assertRegex(out, r"cost \$\d\.\d{3}")
        self.assertEqual(self.gpu_json()["state"], "stopped")

    def test_sync_keep_running_ends_the_loop_after_a_last_round(self):
        r = self.start(ask=self.answers("", "s", "n"))
        self.assertEqual(r["state"], "running")
        self.assertEqual(FakeLoop.made[0].calls, ["start", "stop-final"])
        self.assertIn("lpc gpu sync %s" % r["id"], self.out.getvalue())
        self.assertEqual(self.pulled, [])
        rc, o, e = self.gpu(["sync", r["id"], "--pull", "--json"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual(set(d), {"id", "sync"})
        d = d["sync"]
        self.assertEqual((d["mode"], d["root"], d["remote_dir"], d["pulled"]), ("sync", self.work, "~/work", 1))
        self.assertIsNotNone(d["last_pull"])
        rc, o, e = self.gpu(["sync", r["id"], "--push"])
        self.assertEqual(rc, 0, e)
        self.assertEqual(len(self.pushed), 2)
        self.gpu(["stop", r["id"], "--no-bring-back"])

    def test_sync_no_to_bring_back(self):
        r = self.start(ask=self.answers("", "s", "", "n"))
        self.assertEqual(self.pulled, [])
        self.assertEqual(r["state"], "destroyed")
        self.assertIn("Not bringing changes back.", self.out.getvalue())

    def test_runpod_proxy_menu_choice_opens_the_terminal(self):
        from lp.gpurent import keys
        with mock.patch.object(modes, "proxy_only", lambda rec: modes.PROXY_SSH):
            r = self.start(ask=self.answers("", "s", ""))
        self.assertIn("need RunPod's direct TCP ssh", self.out.getvalue())
        self.assertEqual(self.interactive()[0][-1], keys.SESSION_CMD)
        self.assertEqual(self.pushed, [])
        self.assertEqual(r["state"], "destroyed")

    def test_note_leaves_it_running(self):
        r = self.start(ask=self.answers("", "n"))
        self.assertEqual(r["state"], "running")
        self.assertEqual(self.interactive(), [])
        self.assertIn("Wrote %s" % os.path.join(self.work, "GPU-ACCESS.md"), self.out.getvalue())
        self.assertIn("Still running", self.out.getvalue())
        self.gpu(["stop", r["id"]])
        self.assertEqual(self.gpu_json()["state"], "stopped")
        self.no_secret_anywhere()

    def test_failed_push_keeps_it_running_and_says_how_to_stop(self):
        self.push_result = xfer.Result(ok=False, error="rsync: connection closed")
        with self.assertRaises(modes.SyncError) as e:
            self.start(ask=self.answers("", "s"))
        self.assertEqual(e.exception.code, 1)
        msg = str(e.exception)
        self.assertIn("rsync: connection closed", msg)
        self.assertRegex(msg, r"stop: lpc gpu stop gpu-")
        self.assertEqual(len(self.fake.instances), 1)         # still running, on purpose, and said so
        self.gpu(["stop", "--all", "--no-bring-back"])

    def test_a_bug_in_the_mode_stops_the_rental(self):
        self.push_result = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.start(ask=self.answers("", "s"))
        self.assertEqual(self.fake.instances, {})
        self.assertIn("Stopping it (boom)", self.out.getvalue())
        self.assertEqual(self.pulled, [])               # no bring-back on the error path

    def test_ctrl_c_during_push_stops_the_rental(self):
        self.push_result = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.start(ask=self.answers("", "s"))
        self.assertEqual(self.fake.instances, {})
        self.assertIn("Stopping it (Ctrl-C)", self.out.getvalue())
        self.assertRegex(self.out.getvalue(), r"Stopped gpu-\w+: .* cost \$")

    def test_keep_leaves_it_running_after_a_bug(self):
        self.push_result = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.start(ask=self.answers("", "s"), link_opts=modes.Opts(keep=True))
        self.assertEqual(len(self.fake.instances), 1)
        self.assertIn("--keep: the GPU keeps running", self.out.getvalue())
        self.assertIn("lpc gpu stop", self.out.getvalue())
        self.gpu(["stop", "--all", "--no-bring-back"])

    def test_failed_bring_back_does_not_stop(self):
        self.pull_result = xfer.Result(ok=False, error="disk full")
        with self.assertRaises(modes.SyncError) as e:
            self.start(ask=self.answers("", "s", "", ""))
        self.assertIn("nothing was stopped", str(e.exception))
        self.assertIn("lpc gpu stop", str(e.exception))
        self.assertEqual(len(self.fake.instances), 1)
        self.pull_result = xfer.Result(ok=True)
        rc, _, e2 = self.gpu(["stop", "--all", "--bring-back"])
        self.assertEqual(rc, 0, e2)
        self.assertEqual(self.fake.instances, {})

    def move_world(self, calls, connect_error=None, pull_state_error=None):
        """move.* mocked at the module boundary, every call recorded in `calls`"""
        class Fwd:
            url = "http://127.0.0.1:45555/"
            local_port = 45555

            def close(self):
                calls.append(("close",))

        def connect(remote, remote_dir, ws_id, rec, sync=None, chat=None, env=None):
            calls.append(("connect", remote_dir, ws_id, chat, env))
            if connect_error:
                calls.append(("close",))            # what move.connect does on a failure: forward closed, hub stopped
                calls.append(("stop_hub",))
                raise connect_error
            return types.SimpleNamespace(port=8765, pid=4242, key="k"), Fwd()

        def teardown(ws_id, remote, forward, hub, pull_back=None):
            calls.append(("teardown", ws_id, forward is not None, getattr(hub, "pid", None)))
            res = {"handed_back": True, "hub_stopped": True, "pulled": None, "errors": []}
            if forward is not None:
                forward.close()
            if pull_back:
                try:
                    res["pulled"] = pull_back()
                except Exception as e:
                    res["errors"].append(str(e))
            return res

        def pull_state(remote, ws_root, remote_dir=None):
            calls.append(("pull_state", ws_root))
            if pull_state_error:
                raise pull_state_error
        return {"hub_refusal": lambda: None,          # a local hub with remote_ws (test_gpulink_move_forward covers the refusal)
                "install_lpc": lambda remote, version, wheel_sha256=None: calls.append(("install", version)),
                "push_state": lambda remote, ws_root, remote_dir=None, rental=None: (
                    calls.append(("push_state", ws_root, remote_dir, rental)), {"chat": "c1", "providers": ["openai"]})[1],
                "pull_state": pull_state, "ai_env": lambda folder=None, only=None: (calls.append(("ai_env", only)), {"X": "1"})[1],
                "connect": connect, "teardown": teardown, "unfreeze": lambda root: calls.append(("unfreeze", root)),
                "stop_local_code": lambda root: calls.append(("stop_local", root)),
                "start_local_code": lambda root: (calls.append(("start_local", root)), {"port": 57541, "pid": 1})[1]}

    def test_move_goes_there_and_comes_back(self):
        calls = []
        with mock.patch.multiple(move, **self.move_world(calls)), \
                mock.patch("webbrowser.open", return_value=False) as wb:
            r = self.start(ask=self.answers("", "m", ""))
        names = [c[0] for c in calls]
        self.assertEqual(names, ["stop_local", "install", "push_state", "ai_env", "connect", "teardown", "close", "pull_state"])
        self.assertEqual(calls[2][1:], (self.work, "~/work", r["id"]))
        self.assertEqual(calls[3], ("ai_env", {"openai"}))
        self.assertEqual(calls[4][1:], ("~/work", os.path.realpath(self.work), "c1", {"X": "1"}))
        self.assertEqual(calls[5][1:], (os.path.realpath(self.work), True, 4242))
        self.assertEqual(wb.call_args[0][0], "http://127.0.0.1:45555/#chat=c1")
        self.assertIn("Your AI keys are passed to the GPU session (not stored there)", self.out.getvalue())
        self.assertEqual((len(self.pushed), len(self.pulled)), (1, 1))
        self.assertIn('cd "$HOME"/work', self.interactive()[0][-1])
        self.assertEqual(r["state"], "destroyed")
        self.assertEqual(r["link_result"]["move"]["state"], "running")
        self.assertEqual(modes._KEEPERS, {})

    def test_move_restarts_a_standalone_code_server_after_the_bring_back(self):
        # e2e: `lpc code .` ran before --move; after the stop nothing restarted it (only a hub child comes back)
        calls = []
        world = self.move_world(calls)
        world["stop_local_code"] = lambda root: (calls.append(("stop_local", root)), True)[1]
        with mock.patch.multiple(move, **world), mock.patch("webbrowser.open", return_value=False):
            r = self.start(ask=self.answers("", "m", ""))
        names = [c[0] for c in calls]
        self.assertEqual(names[-2:], ["pull_state", "start_local"])      # after the unfreeze, never before
        self.assertEqual(calls[-1][1], self.work)
        self.assertEqual(r["state"], "destroyed")

    def test_move_switch_that_fails_keeps_the_rental_and_the_local_workspace(self):
        calls = []
        with mock.patch.multiple(move, **self.move_world(calls, connect_error=move.MoveError("lpc did not start"))), \
                mock.patch("webbrowser.open", return_value=False):
            with self.assertRaises(modes.SyncError) as e:
                self.start(ask=self.answers("", "m"))
        self.assertEqual(e.exception.code, 1)
        self.assertIn("lpc did not start", str(e.exception))
        self.assertRegex(str(e.exception), r"stop: lpc gpu stop gpu-")
        names = [c[0] for c in calls]
        self.assertEqual(names[-3:], ["close", "stop_hub", "unfreeze"])
        self.assertEqual(len(self.fake.instances), 1)              # kept, with the stop hint
        self.assertEqual(self.interactive(), [])
        with mock.patch.multiple(move, **self.move_world(calls)):
            self.gpu(["stop", "--all"])
        self.assertEqual(self.fake.instances, {})

    def test_move_state_that_does_not_come_back_keeps_it_running(self):
        calls = []
        world = self.move_world(calls, pull_state_error=RuntimeError("tar: broken pipe"))
        with mock.patch.multiple(move, **world), mock.patch("webbrowser.open", return_value=False):
            with self.assertRaises(modes.SyncError) as e:
                self.start(ask=self.answers("", "m", ""))
        msg = str(e.exception)
        self.assertIn("lpc gpu sync", msg)
        self.assertIn("--no-bring-back", msg)
        self.assertEqual(len(self.fake.instances), 1)
        calls.clear()
        with mock.patch.multiple(move, **world):
            rc, _, err = self.gpu(["stop", "--all", "--no-bring-back"])
        self.assertEqual(rc, 0, err)
        self.assertIn(("unfreeze", self.work), calls)
        self.assertEqual(self.fake.instances, {})


class TestMoveJson(Modes):
    def test_json_move_leaves_a_keeper_and_stop_ends_it(self):
        calls = []
        world = TestInteractive.move_world(self, calls)
        spawned, stopped = [], []

        def spawn(rec, link):
            spawned.append(rec["id"])
            link["keeper"] = {"pid": 99999999}
            modes._save_link(rec, link)
        real_stop = modes.stop_keeper
        with mock.patch.multiple(move, **world), mock.patch.object(modes, "spawn_keeper", spawn), \
                mock.patch("webbrowser.open", no_prompt):
            rc, o, e = self.lpc(["gpu", "RTX4090", "--yes", "--json", "--move"])
            self.assertEqual(rc, 0, e)
            d = json.loads(o)
            self.assertEqual((d["mode"], d["move"]["state"], d["move"]["url"]), ("move", "running", "http://127.0.0.1:45555/#chat=c1"))
            self.assertEqual(spawned, [d["id"]])
            self.assertEqual(self.gpu_json()["keeper"], {"pid": 99999999,       # forward_pid comes from the keeper
                                                         "log": "~/.logicpacks/gpu/keep-%s.log" % d["id"]})
            self.assertIn(("close",), calls)                     # this process let go of the forward; the keeper holds it
            with mock.patch.object(modes, "stop_keeper", lambda rec, link=None: (stopped.append(rec["id"]), real_stop(rec, link))[1]):
                rc, o, e = self.lpc(["gpu", "stop", d["id"], "--json"])
        self.assertEqual(rc, 0, e)
        self.assertEqual(stopped[0], d["id"])
        self.assertIn(("teardown", os.path.realpath(self.work), False, 4242), calls)    # hub found again from the rental's record
        self.assertEqual(len(self.pulled), 1)
        self.assertEqual(self.fake.instances, {})

    def test_move_raises_a_short_hours_to_the_minimum(self):
        # e2e: a Vast pytorch host took 5:48 to start; --move then installs lpc; a 15 min deadline was half gone
        from lp.gpurent import records, session
        calls = []
        world = TestInteractive.move_world(self, calls)

        def spawn(rec, link):
            link["keeper"] = {"pid": 99999999}
            modes._save_link(rec, link)
        with mock.patch.multiple(move, **world), mock.patch.object(modes, "spawn_keeper", spawn), \
                mock.patch("webbrowser.open", no_prompt):
            rc, o, e = self.lpc(["gpu", "RTX4090", "--yes", "--json", "--move", "--hours", "0.25"])
        self.assertEqual(rc, 0, e)
        rec = records.load(json.loads(o)["id"])
        self.assertEqual(rec["max_hours"], session.MOVE_MIN_HOURS)
        self.assertGreaterEqual(rec["deadline"] - rec["created"], 1800)
        self.assertIn("--move needs at least 0.5 h", e)

    def test_keeper_pulls_before_the_idle_stop(self):
        from lp.gpurent import records
        from tests import gpulink_fakes as gf
        rec = gf.make_rec()
        rec["link"] = {"mode": "move", "moved": True, "root": self.work, "remote_dir": "~/work"}
        records.save(rec)
        left = [600, 90, 80, 900, 60]                  # active, idle countdown (one pull), still idle, active again, idle again
        with mock.patch.object(modes, "KEEP_POLL_S", 0.01), mock.patch.object(modes, "GUARD_POLL_S", 0), \
                mock.patch.object(modes, "CHECKPOINT_S", 3600), mock.patch.object(modes, "idle_left", lambda r: left.pop(0) if left else 900), \
                mock.patch.object(move, "checkpoint_state", lambda remote, root, remote_dir=None: None):
            k = modes.Keeper(rec["id"])
            # deterministic: run() in this thread, one loop turn per wait(), no wall-clock sleeps; it ends once every
            # idle_left answer has been used (the turn that used the last one has already checkpointed)
            k.stop_ev = types.SimpleNamespace(wait=lambda t: not left, set=lambda: None)
            k.run()
        self.assertIsNone(k.last_error)
        self.assertEqual(k.checkpoints, 2)

    def test_idle_left_reads_the_guard(self):
        p = types.SimpleNamespace(stdout=b'{"idle_activity_s": 1700, "deadline": 0}')
        with mock.patch.object(modes.Remote, "run", lambda self, cmd, timeout=120, input=None: p):
            self.assertEqual(modes.idle_left({"id": "gpu-a", "conn": {"host": "h"}, "idle_stop_minutes": 30}), 100)

    @unittest.skipUnless(os.name == "posix", "ps")
    def test_stop_ends_an_orphaned_forward_by_its_pid_only(self):
        import subprocess
        import time as _t
        sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
        fwd = subprocess.Popen(sleeper + ["ssh", "-N", "-L", "127.0.0.1:1:127.0.0.1:2", "root@203.0.113.9"])
        other = subprocess.Popen(sleeper + ["ssh", "root@203.0.113.9"])          # an ssh to the box, but no -N: not ours
        self.addCleanup(lambda: [p.kill() for p in (fwd, other) if p.poll() is None])
        rec = {"id": "gpu-abc", "conn": {"host": "203.0.113.9"}}
        self.assertFalse(modes.stop_keeper(rec, {"keeper": {"pid": 99999999, "forward_pid": other.pid}}))
        self.assertTrue(modes.stop_keeper(rec, {"keeper": {"pid": 99999999, "forward_pid": fwd.pid}}))
        for _ in range(100):
            if fwd.poll() is not None:
                break
            _t.sleep(0.05)
        self.assertIsNotNone(fwd.poll())
        self.assertIsNone(other.poll())
        self.assertFalse(modes.kill_forward({"id": "gpu-abc", "conn": {"host": "198.51.100.1"}}, {"keeper": {"forward_pid": other.pid}}))

    def test_keeper_process_records_its_forward_and_hands_back_on_the_way_out(self):
        from lp.gpurent import records
        from tests import gpulink_fakes as gf
        rec = gf.make_rec()
        rec["link"] = {"mode": "move", "moved": True, "root": self.work, "remote_dir": "~/work",
                       "remote_hub": {"port": 8765, "pid": 1}, "forward_port": 45555, "keeper": {"pid": os.getpid()}}
        records.save(rec)
        calls = []

        class Fwd:
            pid = 31337

            def __init__(self, remote, remote_port, local_port=0):
                calls.append(("forward", remote_port, local_port))

            def close(self):
                calls.append(("close",))
        with mock.patch.multiple(move, Forward=Fwd, hand_back=lambda ws: calls.append(("hand_back", ws))), \
                mock.patch.object(modes.Keeper, "run", lambda self: calls.append(("run",))), \
                mock.patch("signal.signal"):
            self.assertEqual(modes.keep_main(rec["id"]), 0)
        self.assertEqual(calls, [("forward", 8765, 45555), ("run",), ("close",), ("hand_back", os.path.realpath(self.work))])
        self.assertEqual(records.load(rec["id"])["link"]["keeper"]["forward_pid"], 31337)

    def test_keeper_checks_the_pid_is_its_own(self):
        self.assertFalse(modes._is_keeper(os.getpid(), "gpu-abc"))
        self.assertFalse(modes.stop_keeper({"id": "gpu-abc"}, {"keeper": {"pid": os.getpid()}}))

    def test_keeper_checkpoints_and_pulls_once_more_before_the_deadline(self):
        from lp.gpurent import records
        from tests import gpulink_fakes as gf
        rec = gf.make_rec()
        rec["link"] = {"mode": "move", "moved": True, "root": self.work, "remote_dir": "~/work"}
        rec["deadline"] = int(__import__("time").time()) + 60          # inside the last-call window
        records.save(rec)
        states = []
        with mock.patch.object(modes, "KEEP_POLL_S", 0.01), mock.patch.object(modes, "CHECKPOINT_S", 3600), \
                mock.patch.object(move, "checkpoint_state", lambda remote, root, remote_dir=None: states.append(root)):
            k = modes.Keeper(rec["id"])
            k.start()
            for _ in range(300):
                if k.checkpoints:
                    break
                __import__("time").sleep(0.01)
            __import__("time").sleep(0.1)
            k.stop()
        self.assertEqual(k.checkpoints, 1)                       # once (last call), not every poll
        self.assertEqual(len(self.pulled), 1)
        self.assertEqual(states, [self.work])
        self.assertIsNotNone(records.load(rec["id"])["link"]["last_checkpoint"])


class TestProxy(unittest.TestCase):
    def test_runpod_proxy_is_detected(self):
        self.assertIsNotNone(modes.proxy_only({"provider": "runpod", "conn": {"host": "ssh.runpod.io", "user": "abc-64411f"}}))
        self.assertIsNotNone(modes.proxy_only({"provider": "runpod", "conn": {"host": "203.0.113.5"}}))
        self.assertIsNone(modes.proxy_only({"provider": "runpod", "conn": {"host": "203.0.113.5", "port": 22101}}))
        self.assertIsNone(modes.proxy_only({"provider": "vast", "conn": {"host": "ssh.runpod.io"}}))


class TestCliFlags(Modes):
    def test_refused_before_renting(self):
        os.environ["HOME"] = os.environ["USERPROFILE"] = self.work     # Windows expanduser reads USERPROFILE
        for argv, word in ((["RTX4090", "--yes", "--sync"], "home folder"),
                           (["RTX4090", "--yes", "--open", "--note"], "--open"),
                           (["RTX4090", "--yes", "--move", "--", "ls"], "--move"),
                           (["RTX4090", "--yes", "--note", "--with-secrets", "/etc/hosts"], "--with-secrets")):
            rc, o, e = self.gpu(argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn(word, e)
        self.assertEqual(self.fake.puts(), [])
        with self.assertRaises(SystemExit) as e:        # argparse (the lpc router turns it into usage, exit 2)
            self.gpu(["RTX4090", "--sync", "--note"])
        self.assertEqual(e.exception.code, 2)

    def test_help_and_spec_name_the_modes(self):
        from lp.gpurent import cli
        from lp.lpc import cmd_gpu
        for w in ("--sync", "--note", "--move", "--with-secrets", "--no-bring-back", "lpc gpu sync"):
            self.assertIn(w, cli.__doc__)
        for k in ("mode", "note_path", "sync", "move"):
            self.assertIn(k, cmd_gpu.SPEC["json"])
        self.assertIn("sync", cmd_gpu.SPEC["subcommands"])
        self.assertIn("[t]erminal [s]ync [n]ote [m]ove", cmd_gpu.SPEC["prompts"])

    def test_router_usage_and_not_found(self):
        for argv, code in ((["gpu", "RTX4090", "--sync", "--note", "--yes", "--json"], (2, "usage")),
                           (["gpu", "sync", "--json"], (2, "usage")),
                           (["gpu", "sync", "gpu-nope", "--push", "--pull", "--json"], (2, "usage")),
                           (["gpu", "sync", "gpu-nope", "--json"], (6, "not_found"))):
            rc, o, e = self.lpc(argv)
            self.assertEqual((rc, json.loads(o)["error"]["code"]), code, argv)
        self.assertEqual(self.fake.puts(), [])

    def test_help_texts(self):
        with self.assertRaises(SystemExit) as e:
            self.gpu(["sync", "--help"])
        self.assertEqual(e.exception.code, 0)
        rc, o, _ = self.gpu(["help"])
        self.assertIn("lpc gpu sync", o)
        from lp.gpurent import cli
        h = cli._p_start().format_help()
        for w in ("--terminal", "--sync", "--note", "--move", "--with-secrets", "--bring-back", "--no-bring-back"):
            self.assertIn(w, h)

    def test_sync_a_terminal_rental_from_its_folder(self):
        from lp.gpurent import session
        r = session.start("RTX4090", out=self.out, ask=self.answers(""), attach=False)
        rc, o, e = self.gpu(["sync", r["id"], "--json"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)["sync"]
        self.assertEqual((d["mode"], d["root"], d["pushed"], d["pulled"]), ("terminal", self.work, 1, 1))
        self.assertIsNone(d["note_path"])
        self.gpu(["stop", r["id"]])



class TestWithTheRealParts(unittest.TestCase):
    """modes over the merged filesel / xfer / note with the testkit's fake ssh + rsync (a local "remote root"):
    real copies, the secret stays here, the note follows the rental"""

    def setUp(self):
        from tests import gpulink_fakes as gf
        self.gf = gf
        self.kit = gf.Kit(rsync="emulate")
        self.addCleanup(self.kit.close)
        self.rec = self.kit.rec()
        self.root = os.path.realpath(self.kit.tmp("proj"))
        gf.make_tree(self.root, {"train.py": "print(1)", "data": {"a.txt": "x"}, ".env": "OPENAI_API_KEY=sk-" + "a" * 40})

    def test_sync_push_pull_and_stop(self):
        from lp.gpurent import records
        o = modes.Opts(live=False, json=True, out=io.StringIO())
        res = modes.start("sync", self.rec, self.root, o)
        self.assertEqual(self.gf.read_remote("proj/train.py"), "print(1)")
        self.assertNotIn(".env", self.gf.remote_files("proj"))
        self.assertIn({"path": ".env", "reason": res["sync"]["kept_back"][0]["reason"]}, res["sync"]["kept_back"])
        self.assertEqual(note.read(self.root)["mode"], "sync")
        self.gf.write_remote("proj/out.txt", "result")
        d = modes.sync_now(records.load(self.rec["id"]), "pull", opts=modes.Opts(json=True, out=io.StringIO()))
        self.assertEqual(d["pulled"], 1)
        with open(os.path.join(self.root, "out.txt")) as f:
            self.assertEqual(f.read(), "result")
        self.gf.write_remote("proj/more.txt", "2")
        rec = records.load(self.rec["id"])
        modes.on_stop("sync", rec, self.root, modes.Opts(out=io.StringIO()))      # no TTY: bring back = yes
        self.assertTrue(os.path.exists(os.path.join(self.root, "more.txt")))
        rec = records.load(self.rec["id"])
        rec.update(state="destroyed", ended=rec["created"] + 60)
        records.save(rec)
        modes.after_stop(rec)
        self.assertEqual(note.read(self.root)["state"], "stopped")
        self.kit.recorder.assert_never(self, "sk-" + "a" * 40)


if __name__ == "__main__":
    unittest.main()
