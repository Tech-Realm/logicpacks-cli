"""config.json is written by many lp/lpc parts (login, keys, identity, vault, spaces ...). util.save_config takes the
config lock and writes a three-way merge, so an unlocked-looking `c = config(); c[k] = v; save_config(c)` in one process
never drops what another process wrote meanwhile. Also: a busy lock is exit 8 (conflict) for agents, a bad
LPC_LOCK_TIMEOUT never breaks a command, and the owner-file fallback never removes a fresh owner file."""
import json
import multiprocessing as mp
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from lp import util  # noqa: E402
from lp.lpc import filelock, out  # noqa: E402
from lp.util import LpError  # noqa: E402

DEAD = "http://127.0.0.1:9"


def _env(home, **extra):
    e = dict(os.environ, LP_HOME=home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1", PYTHONPATH=ROOT,
             LPC_OFFLINE="1", LPC_API_TIMEOUT="2", LP_NO_REBUILD="1")
    for k in ("LPC_JSON", "LPC_LOCK_TIMEOUT", "LP_AGENT"):
        e.pop(k, None)
    e.update(extra)
    return e


class Home(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lp-cfg-")
        self.addCleanup(shutil.rmtree, self.home, True)
        p = mock.patch.dict(os.environ, {"LP_HOME": self.home, "LP_REGISTRY": DEAD, "LPC_OFFLINE": "1"})
        p.start()
        self.addCleanup(p.stop)

    def disk(self):
        with open(os.path.join(self.home, "config.json")) as f:
            return json.load(f)


class TempSweep(Home):
    def test_old_leftover_temp_removed_fresh_kept(self):
        old = os.path.join(self.home, ".config.json.dead1.tmp")
        fresh = os.path.join(self.home, ".config.json.busy2.tmp")
        for q in (old, fresh):
            with open(q, "w") as f:
                f.write("{}")
        t = time.time() - 7200
        os.utime(old, (t, t))
        util.save_config({"a": 1})
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))
        self.assertEqual(self.disk(), {"a": 1})


class Merge3(unittest.TestCase):
    def test_only_my_changes_go_over_theirs(self):
        base = {"a": 1, "ledgers": {"x": {"local": True}}, "gone": 1}
        mine = {"a": 2, "ledgers": {"x": {"local": True}}, "gone": 1, "token": "t"}
        theirs = {"a": 1, "ledgers": {"x": {"local": True}, "y": {"local": True}}}
        self.assertEqual(util.merge3(base, mine, theirs),
                         {"a": 2, "token": "t", "ledgers": {"x": {"local": True}, "y": {"local": True}}})

    def test_nested_add_both_sides_and_my_delete(self):
        base = {"ledgers": {"x": {}}, "login": {"h": "a"}}
        mine = {"ledgers": {"x": {}, "m": {"local": True}}}          # I added m and removed login
        theirs = {"ledgers": {"x": {}, "t": {"local": True}}, "login": {"h": "a"}}
        self.assertEqual(util.merge3(base, mine, theirs), {"ledgers": {"x": {}, "m": {"local": True}, "t": {"local": True}}})

    def test_scalar_conflict_mine_wins_and_inputs_untouched(self):
        base, mine, theirs = {"k": 1}, {"k": 2}, {"k": 3}
        self.assertEqual(util.merge3(base, mine, theirs), {"k": 2})
        self.assertEqual((base, mine, theirs), ({"k": 1}, {"k": 2}, {"k": 3}))


class SaveConfig(Home):
    def test_stale_copy_does_not_drop_a_newer_write(self):
        a = util.config()
        b = util.config()
        b["ledgers"] = {"local/s": {"local": True}}
        util.save_config(b)
        a["login"] = {"handle": "qa"}
        util.save_config(a)
        self.assertEqual(self.disk(), {"ledgers": {"local/s": {"local": True}}, "login": {"handle": "qa"}})
        self.assertEqual(a, self.disk())        # the caller's dict now shows what was written

    def test_delete_is_kept(self):
        util.save_config({"token": "x", "other": 1})
        c = util.config()
        del c["token"]
        util.save_config(c)
        self.assertEqual(self.disk(), {"other": 1})

    def test_plain_dict_is_written_as_is(self):
        util.save_config({"a": 1})
        util.save_config({"b": 2})
        self.assertEqual(self.disk(), {"b": 2})

    def test_update_config(self):
        util.save_config({"a": 1})
        util.update_config(lambda c: c.__setitem__("b", 2))
        self.assertEqual(self.disk(), {"a": 1, "b": 2})


def _keys_writer(home, n):
    os.environ.update(LP_HOME=home, LP_REGISTRY=DEAD, LPC_OFFLINE="1")
    from lp import util as u
    for i in range(n):
        c = u.config()          # what lp login / keycmds / identity do: no lock of their own
        c["k%d" % i] = 1
        u.save_config(c)


def _spaces_writer(home, n):
    os.environ.update(LP_HOME=home, LP_REGISTRY=DEAD, LPC_OFFLINE="1")
    from lp.lpc import spaces as S
    for i in range(n):
        S.new_space("s%d" % i)


class CrossProcess(Home):
    def test_login_style_writer_and_spaces_new_lose_nothing(self):
        ctx = mp.get_context("spawn")
        a = ctx.Process(target=_keys_writer, args=(self.home, 120))
        b = ctx.Process(target=_spaces_writer, args=(self.home, 30))
        a.start()
        b.start()
        a.join(120)
        b.join(120)
        self.assertEqual((a.exitcode, b.exitcode), (0, 0))
        c = self.disk()
        self.assertEqual([i for i in range(120) if "k%d" % i not in c], [])
        led = c.get("ledgers") or {}
        self.assertEqual([i for i in range(30) if "local/s%d" % i not in led], [])


class BusyLockIsConflict(Home):
    def test_lpc_spaces_new_exit_8_json_and_human(self):
        env = _env(self.home, LPC_LOCK_TIMEOUT="1")
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import sys,time\nfrom lp import util\nwith util.config_lock():\n"
                                   " sys.stdout.write('held\\n'); sys.stdout.flush(); time.sleep(8)"],
                                  env=env, cwd=ROOT, stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "spaces", "new", "b", "--json"], env=env, cwd=ROOT,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        o = json.loads(r.stdout)
        self.assertEqual((o["ok"], o["error"]["code"], o["exit_code"]), (False, "conflict", 8))
        self.assertIn("again", o["error"]["hint"])
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "note", "new", "hi", "--space", "main"], env=env, cwd=ROOT,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)

    def test_out_run_maps_lock_timeout_raw_wrapped_and_as_fail(self):
        def raw(argv):
            raise filelock.LockTimeout("x is locked")

        def wrapped(argv):          # what commands do: except LpError as e: raise out.Fail("error", str(e))
            try:
                raise filelock.LockTimeout("x is locked")
            except LpError as e:
                raise out.Fail("error", str(e))

        def other(argv):
            raise out.Fail("error", "plain failure")

        devnull = open(os.devnull, "w")
        self.addCleanup(devnull.close)
        with mock.patch.dict(os.environ, {"LPC_JSON": ""}), mock.patch("sys.stderr", new=devnull):
            self.assertEqual(out.run("t", raw, []), 8)
            self.assertEqual(out.run("t", wrapped, []), 8)
            self.assertEqual(out.run("t", other, []), 1)
        self.assertIsNone(out.lock_busy(LpError("nope")))


class EnvTimeout(unittest.TestCase):
    def test_bad_values_fall_back(self):
        for v in ("abc", "-3", "nan", "inf", ""):
            with mock.patch.dict(os.environ, {"LPC_LOCK_TIMEOUT": v}):
                self.assertEqual(filelock._env_timeout(), 30.0, v)
                self.assertEqual(filelock.FileLock("/tmp/x.lock").timeout, 30.0)
        with mock.patch.dict(os.environ, {"LPC_LOCK_TIMEOUT": "2.5"}):
            self.assertEqual(filelock.FileLock("/tmp/x.lock").timeout, 2.5)

    def test_bad_value_does_not_break_a_command(self):
        home = tempfile.mkdtemp(prefix="lp-cfg-")
        self.addCleanup(shutil.rmtree, home, True)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "spaces", "new", "d", "--json"],
                           env=_env(home, LPC_LOCK_TIMEOUT="abc"), cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout)["ok"])


class OwnerFileBreak(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-brk-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.lock = os.path.join(self.d, "c.lock")
        self.owner = self.lock + ".owner"
        self.brk = self.lock + ".breaking"

    def dead_pid(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.communicate()
        return p.pid

    def write(self, p, text, age=0):
        with open(p, "w") as f:
            f.write(text)
        if age:
            t = time.time() - age
            os.utime(p, (t, t))

    def test_dead_owner_removed_without_link_or_rename(self):
        self.write(self.owner, "%d %s %f\n" % (self.dead_pid(), socket.gethostname(), time.time()))
        with mock.patch("os.link", side_effect=OSError("no links here")), \
                mock.patch("os.replace", side_effect=AssertionError("must not rename")):
            self.assertTrue(filelock.FileLock(self.lock)._break_if_stale())
        self.assertFalse(os.path.exists(self.owner))
        self.assertFalse(os.path.exists(self.brk))

    def test_owner_replaced_between_checks_is_kept(self):
        self.write(self.owner, "%d %s %f\n" % (self.dead_pid(), socket.gethostname(), time.time()))
        lk = filelock.FileLock(self.lock)
        real = lk._judge_stale
        calls = [0]

        def judge(p):
            calls[0] += 1
            if calls[0] == 2:       # a fresh holder took over after our first look
                os.remove(self.owner)
                self.write(self.owner, "%d %s %f\n" % (os.getpid(), socket.gethostname(), time.time()))
            return real(p)
        lk._judge_stale = judge
        self.assertFalse(lk._break_if_stale())
        with open(self.owner) as f:
            self.assertEqual(int(f.read().split()[0]), os.getpid())

    def test_another_breaker_at_work_means_wait(self):
        self.write(self.owner, "%d %s %f\n" % (self.dead_pid(), socket.gethostname(), time.time()))
        self.write(self.brk, "")
        self.assertFalse(filelock.FileLock(self.lock)._break_if_stale())
        self.assertTrue(os.path.exists(self.owner))

    def test_left_behind_breaker_file_is_cleared(self):
        self.write(self.owner, "%d %s %f\n" % (self.dead_pid(), socket.gethostname(), time.time()))
        self.write(self.brk, "", age=120)
        lk = filelock.FileLock(self.lock)
        self.assertFalse(lk._break_if_stale())      # clears the old breaker file, then the next look breaks it
        self.assertTrue(lk._break_if_stale())
        self.assertFalse(os.path.exists(self.owner))


if __name__ == "__main__":
    unittest.main()
