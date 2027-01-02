"""lp gpu run / job: price first, results come back, a host that dies, always stopped. The server is a fake and the "GPU machine" is a
local folder; no network, no ssh, no money."""
import argparse
import contextlib
import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lp import gpu, gpurun  # noqa: E402
from lp.util import LpError  # noqa: E402


class FakeServer:
    def __init__(self, balance=100):
        self.limit, self.previews, self.minutes, self.trouble, self.jobs = 100, True, None, None, {}
        self.balance, self.calls, self.n, self.state, self.reason, self.store, self.exit = balance, [], 0, {}, {}, None, {}

    def __call__(self, method, path, body=None, auth=True):
        self.calls.append((method, path, body))
        if path == "/prices":
            return {"models": [{"gpu": "RTX 4090", "median_usd_h": 0.48}, {"gpu": "RTX 3060", "median_usd_h": 0.08}]}    # 3060: the default card
        if path == "/credits":
            raise LpError("A LogicPacks key can't do this.")            # as the server answers a key from lp login
        if path.startswith("/files?job="):
            return {"keep_days": 7, "files": [{"name": os.path.relpath(os.path.join(d, n), self.store), "size": os.path.getsize(os.path.join(d, n)),
                                               "view": "https://x/v/" + n, "download": "file://" + os.path.join(d, n)}
                                              for d, _, ns in os.walk(self.store) for n in ns if n != ".rc"]}
        if path == "/config":
            return {"previews": True} if self.previews else {}
        if path == "/launch" and method == "GET":
            return {"launches": [{"id": k, "job": self.jobs.get(k), "state": v, "ssh": "ssh -p 41000 root@198.51.100.7"} for k, v in self.state.items()]}
        if path == "/launch" and body.get("preview") and self.previews:        # an older server does not know the word and rents
            # as the server prices it: 48 credits an hour, what the balance (and an agreed limit) pays for, rounded up to whole credits
            have = min(self.balance, body.get("max_credits") or self.balance)
            mins = self.minutes or min(body["minutes"], int(have / 0.8 + 1e-6))
            return dict({"preview": True, "balance": self.balance, "minutes": mins, "max_credits": max(1, int(0.8 * mins + 0.999))},
                        **({"limit_gb": self.limit} if self.limit else {}))
        if path == "/launch":
            if self.limit and body.get("shown_limit_gb") != self.limit:
                raise LpError("this launch needs shown_limit_gb")
            trouble, self.trouble = self.trouble, None
            if trouble == "never arrived":
                raise LpError("cannot reach deploy.logicpacks.io")
            if "running" in self.state.values():
                e = LpError("you already have a GPU running")
                e.http = 409
                raise e
            self.n += 1
            lid = "gl_%06d" % self.n
            self.state[lid], self.jobs[lid] = "running", body.get("job")
            if trouble:
                e = LpError("the answer was lost")
                e.http = trouble if isinstance(trouble, int) else None
                raise e
            return {"id": lid, "state": "creating"}
        lid = path.split("/")[2]
        if path.endswith("/stop"):
            self.state[lid] = "destroyed"
        rc = os.path.join(self.store, ".rc") if self.store else ""
        if os.path.exists(rc) and self.state[lid] == "running":          # the machine said "all saved" and ended itself
            with open(rc) as f:
                self.exit[lid] = int(f.read())
            self.state[lid] = "destroyed"
        return {"file_store": bool(self.store), "exit_code": self.exit.get(lid), "id": lid, "state": self.state[lid], "billed": 3, "traffic": {"note": "used 81% of its 100 GB"}, "ssh": "ssh -p 41000 root@198.51.100.7", "end_reason": self.reason.get(lid)}

    def launches(self):
        return [c for c in self.calls if c[:2] == ("POST", "/launch") and not c[2].get("preview")]

    def running(self):
        return [k for k, v in self.state.items() if v == "running"]


class Clock:
    """Stands in for the `time` module inside lp.gpurun: sleep() moves the clock at once (and calls on_sleep once, the first
    time: something that happens while the code waits); the rest is the real module."""

    def __init__(self, on_sleep=None, start=1_800_000_000.0):
        self.now, self.slept, self.on_sleep = start, 0.0, on_sleep

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s
        self.slept += s
        f, self.on_sleep = self.on_sleep, None
        if f:
            f()

    def __getattr__(self, name):
        return getattr(time, name)


JOBS = unittest.skipIf(os.name == "nt", "gpu run and gpu job are not offered on Windows: Windows.test_refused_before_anything_is_asked")


class T(unittest.TestCase):
    def setUp(self):
        p = mock.patch("webbrowser.open", return_value=False)      # never a real page, also when the tests run in a terminal
        p.start()
        self.addCleanup(p.stop)
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="lpgr-"))
        self.old = {k: os.environ.get(k) for k in ("LP_HOME", "LP_MONEY")}
        os.environ["LP_HOME"] = self.d + "/home"
        self.api, self.box, self.dies_after, self.stop_at = FakeServer(), None, None, None
        self.saved = {k: getattr(gpurun, k) for k in ("Box", "POLL_S", "SYNC_S", "LOOK_S", "ssh_key", "START_WAIT_S")}
        gpurun.POLL_S, gpurun.SYNC_S, gpurun.LOOK_S, gpurun.START_WAIT_S, gpurun.ssh_key = 0.05, 0.0, 0.01, 0.2, lambda: ("k", "ssh-ed25519 AAAA")
        t = self

        class Box:
            """Runs what would go over ssh in a folder of its own: /root is <d>/boxN."""
            def __init__(self, view, folder):
                t.n = getattr(t, "n", 0) + 1
                self.root, self.polls, self.gated = "%s/box%d" % (t.d, t.n), 0, 0
                os.makedirs(self.root)

            def sh(self, cmd, src=None, out=None, timeout=60):
                lid = "gl_%06d" % t.n
                if "@rc@" in cmd:
                    self.polls += 1
                    # polls are counted from the moment the job stands at its gate (T.gate), not from the start: on a loaded
                    # machine the job may not have written anything yet after N polls, or may have ended already
                    self.gated += os.path.exists(self.root + "/at-gate")
                    if t.stop_at and self.gated == t.stop_at:      # the person, from another terminal
                        t.stopper = threading.Thread(target=gpurun.cmd_job, args=(t.args("job", "gr_0a1b2c3d", "--stop"), t.api))
                        t.stopper.start()
                        while t.api.state[lid] == "running":
                            time.sleep(0.01)
                    if t.dies_after and t.n in t.dies_after and self.gated > t.dies_after[t.n]:
                        t.api.state[lid] = "destroyed"
                if t.api.state[lid] != "running":
                    raise gpurun.Lost("gone")
                cmd = cmd.replace("setsid ", "").replace("touch -d '-5 seconds'", "touch").replace("/root", self.root)     # GNU only
                return subprocess.run(["bash", "-c", cmd], stdin=src or subprocess.DEVNULL, stdout=out or subprocess.PIPE,
                                      stderr=subprocess.PIPE, timeout=30,
                                      env=dict(os.environ, COPYFILE_DISABLE="1", BOXROOT=self.root, PATH=t.d + "/bin:" + os.environ["PATH"]))     # macOS tar adds ._ files; the real box is Linux
        gpurun.Box = Box
        self.up = self.d + "/job.sh"

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(gpurun, k, v)
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.d, ignore_errors=True)

    def job(self, script, **kw):
        with open(self.up, "w") as f:
            f.write(script)
        st = dict({"id": "gr_0a1b2c3d", "stage": "starting", "created": 1, "gpu": "RTX 4090", "image": "cuda", "minutes": 10, "max_credits": 20, "shown_gb": self.api.limit,
                   "cmd": "bash job.sh", "up": [self.up], "tries": 0, "billed": 0, "out": self.d + "/res"}, **kw)
        gpurun.save(st)
        gpurun.work(st["id"], self.api)
        return gpurun.load(st["id"])

    def gate(self, name="never"):
        """Shell for the job: say "I am at the gate" (the box's at-gate file), then wait until the test creates <d>/<name>.
        Replaces `sleep N` in jobs that must still run when the test acts (a dead host, a stop, a killed worker): a fixed
        sleep is a race with the poll count on a loaded machine. "never" is never created; the loop also ends when the
        test's folder is gone (tearDown) or after 120 s, so no job is left behind."""
        f = os.path.join(self.d, name)
        return ('touch "$BOXROOT/at-gate"; i=0; while [ ! -e %s ] && [ -d %s ] && [ $i -lt 2400 ]; do sleep 0.05; i=$((i+1)); done'
                % (shlex.quote(f), shlex.quote(self.d)))

    def args(self, *a):
        p = argparse.ArgumentParser()
        gpu.add_job_parsers(p.add_subparsers(), argparse.ArgumentParser(add_help=False))
        return p.parse_args(list(a))

    def say(self, fn, *a):
        o = io.StringIO()
        with contextlib.redirect_stdout(o):
            fn(*a)
        return o.getvalue()

    def use_store(self, full=False):
        """A stand-in for lp-save: puts back, runs, copies to the "store", then either says finish or keeps the machine (exit 3)."""
        self.api.store = self.d + "/store"
        os.makedirs(self.api.store)
        os.makedirs(self.d + "/bin")
        with open(self.d + "/bin/lp-save", "w") as f:
            f.write('#!/bin/bash\no=$2; shift 3; cp -R %s/. $o/\n"$@" > $o/job.log 2>&1; c=$?\n%s\n'
                    % (self.api.store, "exit 3" if full else "cp -R $o/. %s/; echo $c > %s/.rc; exit $c" % (self.api.store, self.api.store)))
        os.chmod(self.d + "/bin/lp-save", 0o755)

    @JOBS
    def test_results_stay_in_the_store_and_come_as_links(self):
        self.use_store()
        st = self.job("mkdir -p out/f; echo a > out/f/1.png; echo film > out/film.mp4; echo hello; exit 4")
        self.assertEqual((st["stage"], st["code"], self.api.running(), st.get("files"), os.path.exists(st["out"])), ("failed", 4, [], None, False))
        t = self.say(gpurun.cmd_job, self.args("job", st["id"]), self.api)
        self.assertIn("hello", t)
        self.assertIn("2 files", t)
        self.assertLess(t.index("film.mp4"), t.index("1.png"))
        self.assertIn("open: https://x/v/film.mp4", t)
        self.say(gpurun.cmd_job, self.args("job", st["id"], "--fetch", "film.mp4"), self.api)
        self.assertEqual(os.listdir(st["out"]), ["film.mp4"])          # only what was named
        self.say(gpurun.cmd_job, self.args("job", st["id"], "--fetch"), self.api)
        self.assertTrue(os.path.exists(st["out"] + "/f/1.png"))
        with open(st["out"] + "/film.mp4") as f:
            self.assertEqual(f.read(), "film\n")
        self.assertEqual([c[2]["job"] for c in self.api.launches()], [st["id"]])

    @JOBS
    def test_a_look_at_a_running_job_has_the_credits_of_now(self):
        self.use_store()
        st = self.job("echo film > out/film.mp4")
        self.assertNotIn("still running", self.say(gpurun.cmd_job, self.args("job", st["id"]), self.api))
        self.api.state["gl_000001"] = "running"
        os.remove(os.path.join(self.api.store, ".rc"))
        st.update(stage="running", billed=0, billed_before=2, launch="gl_000001")
        gpurun.save(st)
        revive, gpurun.revive = gpurun.revive, lambda st: False
        try:
            t = self.say(gpurun.cmd_job, self.args("job", st["id"]), self.api)
        finally:
            gpurun.revive = revive
        self.assertIn("5 GPU credits used", t)
        self.assertIn("used 81% of its 100 GB", t)
        self.assertIn("not complete yet", t)

    @JOBS
    def test_what_the_store_does_not_take_comes_here(self):
        self.use_store(full=True)
        st = self.job("echo film > out/film.mp4")
        self.assertEqual((st["code"], self.api.running(), os.path.exists(st["out"] + "/film.mp4")), (3, [], True))

    @JOBS
    def test_price_first_and_nothing_rented(self):
        t = self.say(gpurun.cmd_run, self.args("run", "--gpu", "4090", "--minutes", "30", "--", "true"), self.api, gpu.NAMES)
        self.assertIn("RTX 4090 for up to 30 minutes: at most 24 GPU credits. You have 100 GPU credits.", t)
        self.assertIn("After a yes to at most 24 credits", t)
        self.assertIn("100 GB of downloads and uploads are included", t)
        self.assertIn("Nothing is rented yet", t)
        self.assertNotIn("$", t)
        self.assertEqual([c[2]["preview"] for c in self.api.calls if c[0] == "POST"], [True])
        self.assertEqual(self.api.n, 0)

    def started(self):
        """The whole way: the command with --yes, then its worker. (the price question, the launch)"""
        a = self.args("run", "--gpu", "4090", "--minutes", "30", "--tools", "ml", "--max-credits", "40", "--yes", "--out", self.d + "/res", "--", "true")
        with mock.patch.object(gpurun, "spawn", side_effect=lambda j: gpurun.work(j, self.api)):
            t = self.say(gpurun.cmd_run, a, self.api, gpu.NAMES)
        self.assertEqual(self.api.running(), [])
        return t, [c[2] for c in self.api.calls if c[:2] == ("POST", "/launch")]

    @JOBS
    def test_the_limit_that_was_shown_goes_with_the_launch(self):
        t, (asked, sent) = self.started()
        self.assertIn("100 GB of downloads and uploads are included", t)
        self.assertEqual((sent["shown_limit_gb"], sent["max_credits"]), (100, 40))       # what was agreed, not the 32 of the price today
        self.assertEqual(asked, dict({k: v for k, v in sent.items() if k not in ("job", "shown_limit_gb", "can_wait")}, preview=True))

    @JOBS
    def test_a_start_that_is_refused_at_once_is_said_at_once(self):
        no = "Starting a GPU from a workspace needs the owner's yes, which isn't available yet. Nothing was rented or charged."
        a = self.args("run", "--gpu", "4090", "--minutes", "30", "--max-credits", "40", "--yes", "--out", self.d + "/res", "--", "true")
        with mock.patch.object(gpurun, "spawn", side_effect=lambda j: gpurun.save(gpurun.load(j), stage="failed", say=no)):
            with self.assertRaises(LpError) as e:
                self.say(gpurun.cmd_run, a, self.api, gpu.NAMES)
        self.assertIn(no + " Job gr_", str(e.exception))
        self.assertEqual(e.exception.code, 1)
        for fields, words, never in ((dict(stage="renting", note="Click yes here: https://logicpacks.io/m/gpu-yes"), "Click yes here", "started in the background"),
                                     (dict(stage="renting", launch="gl_000001"), "started in the background", "goes on by itself after the yes"), ({}, "started in the background", "after the yes")):
            with mock.patch.object(gpurun, "spawn", side_effect=lambda j: gpurun.save(gpurun.load(j), **fields)):
                t = self.say(gpurun.cmd_run, a, self.api, gpu.NAMES)
            self.assertIn(words, t)
            self.assertNotIn(never, t)

    @JOBS
    def test_following_a_job_that_waits_for_the_owner(self):
        """gpu job --wait: still no answer, then a yes, then a no. It always says what comes next."""
        ask, no = "The owner is asked here: https://logicpacks.io/m/gpu-yes", "The owner said no. Nothing was started."
        for later, words, never, code in ((None, ["renting", ask, "Not finished yet: the owner has not answered. Run it again: logicpacks gpu job gr_0a1b2c3d --wait 1"], "said no", 0),
                                          (dict(stage="running", launch="gl_000001"), ["running", "Not finished yet. Run it again: "], "has not answered", 0),
                                          (dict(stage="failed", say=no), ["failed", no], "Not finished", 1)):
            gpurun.save({"id": "gr_0a1b2c3d", "stage": "renting", "note": ask, "created": 1, "gpu": "RTX 4090", "max_credits": 20, "cmd": "true", "out": self.d + "/res"})
            # an injected clock, not a 0.5 s threading.Timer racing --wait's own look: the answer comes during the first wait
            # (the owner clicks while gpu job sleeps); time moves only when gpu job sleeps
            clock = Clock(on_sleep=later and (lambda: gpurun.save(gpurun.load("gr_0a1b2c3d"), **later)))
            got = []
            with mock.patch.object(gpurun, "revive", return_value=False), mock.patch.object(gpurun, "time", clock):
                t = self.say(lambda *a: got.append(gpurun.cmd_job(*a)), self.args("job", "gr_0a1b2c3d", "--wait", "1" if not later else "30"), self.api)
            self.assertLessEqual(clock.slept, 30)
            for x in words:
                self.assertIn(x, t)
            self.assertNotIn(never, t)
            self.assertEqual(got, [code])

    @JOBS
    def test_without_a_limit_nothing_is_said_or_sent(self):
        self.api.limit = None
        t, (_, sent) = self.started()
        self.assertNotIn("GB", t)
        self.assertNotIn("shown_limit_gb", sent)

    @JOBS
    def test_a_server_without_previews_is_never_asked(self):
        self.api.previews = None
        for a in ([], ["--max-credits", "40", "--yes"]):
            with self.assertRaises(LpError) as e:
                gpurun.cmd_run(self.args("run", "--gpu", "4090", *a, "--", "true"), self.api, gpu.NAMES)
            self.assertEqual((str(e.exception), e.exception.code), ("Starting GPUs is briefly unavailable. Nothing was started or charged. Please try again later.", 2))
        self.assertEqual((self.api.n, [c for c in self.api.calls if c[0] == "POST"]), (0, []))

    @JOBS
    def test_yes_carries_the_agreed_credits(self):
        import shlex
        with open(self.up, "w") as f:
            f.write("true")
        t = self.say(gpurun.cmd_run, self.args("run", "--gpu", "4090", "--minutes", "30", "--tools", "ml", "--up", self.up, "--out", "my res", "--", "bash job.sh | tail"), self.api, gpu.NAMES)
        v = shlex.split(t.splitlines()[-1])
        self.assertEqual(v[:3], ["logicpacks", "gpu", "run"])
        a = self.args(*v[2:])                                       # the printed command, typed as it stands
        self.assertEqual((a.max_credits, a.yes, a.gpu, a.minutes, a.tools, a.up, a.out, a.cmd[-1]), (24, True, "4090", 30, "ml", [self.up], "my res", "bash job.sh | tail"))
        with mock.patch.object(gpurun, "spawn") as sp:
            self.say(gpurun.cmd_run, a, self.api, gpu.NAMES)
        self.assertEqual(gpurun.load(sp.call_args.args[0])["max_credits"], 24)
        with mock.patch.object(gpurun, "spawn") as sp:
            for extra, minutes, why in ((["--yes"], None, "--max-credits"), (["--yes", "--max-credits", "32"], 20, "pay for only 20 of the 30 minutes"), (["--max-credits", "0"], None, "1 or more")):
                self.api.minutes = minutes
                with self.assertRaises(LpError) as e:
                    gpurun.cmd_run(self.args("run", "--gpu", "4090", "--minutes", "30", *extra, "--", "true"), self.api, gpu.NAMES)
                self.assertIn(why, str(e.exception))
            sp.assert_not_called()
        self.assertEqual(self.api.n, 0)

    @JOBS
    def test_a_lost_answer_never_leaves_or_rents_a_second_gpu(self):
        for trouble in ("answer lost", 502, 524):
            self.api.trouble, self.api.n, self.n = trouble, 0, 0
            self.api.state.clear()
            shutil.rmtree(self.d + "/box1", ignore_errors=True)
            st = self.job("echo one > out/a.txt")
            self.assertEqual((st["stage"], self.api.n, self.api.running()), ("done", 1, []), trouble)

    @JOBS
    def test_a_launch_that_never_arrived_is_said(self):
        self.api.trouble = "never arrived"
        st = self.job("true")
        self.assertEqual((st["stage"], self.api.n, len(self.api.launches())), ("failed", 0, 1))
        self.assertIn("Nothing is running", st["say"])

    @JOBS
    def test_unknown_is_not_called_nothing(self):
        self.api.trouble, real = "answer lost", self.api.__class__.__call__
        with mock.patch.object(FakeServer, "__call__", lambda a, m, p, *x, **k: 1 / 0 if (m, p) == ("GET", "/launch") else real(a, m, p, *x, **k)):
            st = self.job("true")
        self.assertEqual((st["stage"], self.api.n), ("failed", 1))
        self.assertIn("not known whether", st["say"])

    @JOBS
    def test_a_worker_that_ended_before_the_answer_finds_its_gpu(self):
        self.api.state["gl_000001"], self.api.jobs["gl_000001"], self.api.n = "running", "gr_0a1b2c3d", 1
        st = self.job("echo one > out/a.txt", stage="renting", tries=1)
        self.assertEqual((st["stage"], self.api.n, self.api.launches(), self.api.running()), ("done", 1, [], []))

    @JOBS
    def test_a_gpu_of_another_job_is_left_alone(self):
        self.api.state["gl_000009"], self.api.jobs["gl_000009"] = "running", "gr_ffffffff"
        st = self.job("true")
        self.assertEqual((st["stage"], self.api.n, self.api.running()), ("failed", 0, ["gl_000009"]))
        self.assertIn("already have a GPU", st["say"])

    @JOBS
    def test_the_launch_goes_out_on_a_new_connection(self):
        at = []
        with mock.patch("lp.net.close_all", side_effect=lambda: at.append(len(self.api.calls))):
            self.started()
        self.assertEqual([self.api.calls[i][:2] for i in at], [("POST", "/launch")])        # nothing is asked between the two: the launch is the next request
        self.assertNotIn("preview", self.api.calls[at[0]][2])

    def test_the_parser_works_without_fcntl_and_without_this_module(self):
        code = ("import sys; sys.modules['fcntl'] = None\nfrom lp import cli, gpu\nimport argparse\np = argparse.ArgumentParser(); gpu.add_parsers(p.add_subparsers())\n"
                "a = p.parse_args(['gpu', 'run', '--', 'true']); assert 'lp.gpurun' not in sys.modules\nimport os; from lp import gpurun; os.name = 'nt'\n"
                "for f in (gpurun.cmd_run, gpurun.cmd_job):\n    try: f(a, None, *([{}] if f is gpurun.cmd_run else []))\n    except gpurun.LpError as e: print('Windows' in str(e))")
        p = subprocess.run([sys.executable, "-W", "ignore", "-c", code], capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(p.stdout.split(), ["True", "True"], p.stderr)

    @unittest.skipUnless(os.path.exists("/usr/sbin/sshd") and shutil.which("ssh"), "no sshd here")
    def test_another_machine_at_the_address_is_refused(self):
        import socket
        for n in ("me", "one", "two"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", "%s/%s" % (self.d, n)], check=True)
        folder = self.d + "/a folder"
        os.makedirs(folder)

        class PortTaken(Exception):
            pass

        def banner(port):
            """The answer at the port is our sshd's: it greets with SSH-2.0 (a port picked with bind(0) and closed can be
            taken by another process before sshd binds it; then sshd exits and someone else answers)."""
            try:
                with socket.create_connection(("127.0.0.1", port), 1) as c:
                    c.settimeout(2)
                    return c.recv(64).startswith(b"SSH-2.0-")
            except OSError:
                return False

        def ask(port, key, lid):
            d = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", "/dev/null", "-p", str(port), "-h", "%s/%s" % (self.d, key), "-o", "ListenAddress=127.0.0.1", "-o", "PidFile=none"],
                                 stderr=subprocess.DEVNULL)
            try:
                t0 = time.time()
                while not banner(port):
                    if d.poll() is not None:
                        raise PortTaken(port)           # sshd could not bind: the port went to someone else
                    if time.time() - t0 > 30:
                        self.fail("sshd did not answer on port %d in 30 s" % port)
                    time.sleep(0.05)
                if d.poll() is not None:
                    raise PortTaken(port)
                with self.assertRaises((gpurun.Lost, gpurun.Swapped)) as e:     # our key is not known there: the identity is checked before that
                    self.saved["Box"]({"id": lid, "ssh": "ssh -p %d root@127.0.0.1" % port}, folder).sh("true", timeout=20)
                return type(e.exception).__name__, str(e.exception)
            finally:
                d.kill()
                d.wait()
        for attempt in range(5):        # the same address for all four answers; a new port (and a fresh LP_HOME) if it was taken
            with socket.socket() as k:
                k.bind(("127.0.0.1", 0))
                port = k.getsockname()[1]
            os.environ["LP_HOME"] = "%s/home%d" % (self.d, attempt)
            try:
                with mock.patch.object(gpurun, "ssh_key", lambda: (self.d + "/me", "")):
                    got = [ask(port, "one", "gl_1"), ask(port, "one", "gl_1"), ask(port, "two", "gl_1"), ask(port, "two", "gl_2")]
                break
            except PortTaken:
                continue
        else:
            self.fail("no free port for sshd in 5 tries")
        self.assertEqual([g[0] for g in got], ["Lost", "Lost", "Swapped", "Lost"], got)
        self.assertTrue(all("denied" in g[1].lower() for g in got if g[0] == "Lost"), got)
        self.assertIn("another identity", got[2][1])

    @JOBS
    def test_another_machine_ends_the_job_and_rents_no_second(self):
        sh = gpurun.Box.sh

        def swapped(box, cmd, **kw):
            if "@rc@" in cmd:
                raise gpurun.Swapped("answers with another identity")
            return sh(box, cmd, **kw)
        with mock.patch.object(gpurun.Box, "sh", swapped):
            st = self.job("sleep 1")
        self.assertEqual((st["stage"], self.api.n, self.api.running()), ("failed", 1, []))
        self.assertIn("another identity", st["say"])

    def test_results_stay_in_their_folder(self):
        import tarfile
        out, tar = self.d + "/results", self.d + "/t.tar"
        os.makedirs(out)
        os.symlink(self.d, out + "/link")
        with tarfile.open(tar, "w") as t:
            for name, kind, to in (("./a/b.txt", tarfile.REGTYPE, ""), ("a/same.txt", tarfile.LNKTYPE, "./a/b.txt"), ("../evil1", tarfile.REGTYPE, ""), (self.d + "/evil2", tarfile.REGTYPE, ""),
                                   ("link/evil3", tarfile.REGTYPE, ""), ("s", tarfile.SYMTYPE, self.d), ("s/evil4", tarfile.REGTYPE, ""), ("gone", tarfile.LNKTYPE, "nothing"), ("pipe", tarfile.FIFOTYPE, "")):
                m = tarfile.TarInfo(name)
                m.type, m.linkname, m.size, m.mode = kind, to, 3 if kind == tarfile.REGTYPE else 0, 0o6755
                t.addfile(m, io.BytesIO(b"abc") if m.size else None)
        with tarfile.open(tar) as t:
            n = gpurun.unpack(t, out)
        self.assertEqual([x for x in os.listdir(self.d) if x.startswith("evil")], [])
        self.assertEqual(sorted(os.path.relpath(os.path.join(d, f), out).replace(os.sep, "/") for d, _, fs in os.walk(out) for f in fs), ["a/b.txt", "a/same.txt", "s/evil4"])
        with open(out + "/a/same.txt") as f:
            self.assertEqual((n, f.read()), (3, "abc"))
        if os.name != "nt":                      # Windows keeps no such bits
            self.assertEqual(os.stat(out + "/a/b.txt").st_mode & 0o7777, 0o755)

    def test_tools_the_command_needs(self):
        from lp import gpurun
        self.assertEqual(gpurun.tools_for("splat, ml", "bash job.sh"), ["splat", "ml"])
        self.assertEqual(gpurun.tools_for(None, "/opt/blender/blender -b a.blend"), ["blender"])
        self.assertEqual(gpurun.tools_for("blender", "blender -b"), ["blender"])
        self.assertEqual(gpurun.tools_for(None, ""), [])

    @JOBS
    def test_no_credits_and_missing_file_are_plain(self):
        self.api.balance = 0
        for a in (["run", "--yes", "--", "true"], ["run", "--yes", "--up", self.d + "/nope", "--", "true"], ["run", "--yes"]):
            with self.assertRaises(LpError):
                gpurun.cmd_run(self.args(*a), self.api, gpu.NAMES)
        self.assertFalse([c for c in self.api.calls if c[0] == "POST"])
        for a in (["run", "--", "true"], ["run", "--yes", "--max-credits", "9", "--", "true"]):
            with self.assertRaises(LpError) as e:
                gpurun.cmd_run(self.args(*a), self.api, gpu.NAMES)
            self.assertIn("no GPU credits left", str(e.exception))
        self.assertEqual(self.api.n, 0)

    @JOBS
    def test_results_come_back_and_the_box_is_stopped(self):
        st = self.job("mkdir -p out/sub; echo one > out/a.txt; sleep 0.3; echo two > out/sub/b.txt; echo finished")
        self.assertEqual((st["stage"], st["billed"], self.api.running()), ("done", 3, []))
        with open(self.d + "/res/a.txt") as a, open(self.d + "/res/sub/b.txt") as b:
            self.assertEqual((a.read(), b.read()), ("one\n", "two\n"))
        self.assertEqual(next(c[2]["max_credits"] for c in self.api.launches()), 20)
        self.assertIn("finished", self.say(gpurun.cmd_job, self.args("job", st["id"]), self.api))

    @JOBS
    def test_a_hidden_failure_is_not_finished(self):
        n = 0
        for script, kw, code, words in (
                ("false | cat", {"cmd": "false | cat"}, 1, "ended with an error (exit 1)"),
                ("echo a > out/still.png", {"expect": ["*.png", "boat.mp4"]}, 65, "Ended, but boat.mp4 is missing."),
                (": > out/boat.mp4", {"expect": ["boat.mp4"]}, 65, "Ended, but boat.mp4 is missing."),           # an empty file is none
                ("exit 3", {"expect": ["a.ply", "b.json"]}, 3, "Ended, but a.ply, b.json are missing. The command ended with an error (exit 3)."),
                ("mkdir -p out/frames; echo a > out/frames/1.png; echo b > 'out/my film.mp4'", {"expect": ["frames/*.png", "my film.mp4"]}, 0, "Finished.")):
            n += 1
            st = self.job(script, id="gr_0000000%d" % n, out="%s/res%d" % (self.d, n), **kw)
            self.assertEqual((st["code"], st["stage"], self.api.running()), (code, "failed" if code else "done", []), script)
            self.assertIn(words, st["say"])
            self.assertEqual("Finished" in st["say"], code == 0)

    @JOBS
    def test_memory_kills_are_said(self):
        events = self.d + "/events"                     # the kernel's own count, which goes up during the job
        wrap = gpurun.WRAP
        for n, (kills, expect, code, words) in enumerate((("1", [], 137, "The command ended with an error; the last lines are in the log. A program was ended because the machine's main memory was full."),
                                                          ("1", ["a"], 0, "On the way one program was ended"), ("1", ["b"], 65, "Ended, but b is missing. A program was ended"), ("0", [], 0, "Finished."))):
            with open(events, "w") as f:
                f.write("low 0\noom 0\noom_kill 0\noom_group_kill 0\n")
            with mock.patch.object(gpurun, "WRAP", wrap.replace("/sys/fs/cgroup/memory.events", events)):
                st = self.job("echo x > out/a; echo 'oom_kill %s' >> %s" % (kills, events), id="gr_1000000%d" % n, out="%s/mem%d" % (self.d, n), expect=expect)
            self.assertEqual(st["code"], code)
            self.assertIn(words, st["say"])

    @JOBS
    def test_a_reader_that_stops_early_is_no_failure_when_every_expected_file_is_there(self):
        for n, (expect, code, words) in enumerate(((["a"], 0, "Finished."), ([], 141, "(exit 141)"), (["a", "b"], 141, "b is missing"))):
            st = self.job("echo x > out/a; exit 141", id="gr_2000000%d" % n, out="%s/pipe%d" % (self.d, n), expect=expect)
            self.assertEqual(st["code"], code, expect)
            self.assertIn(words, st["say"])

    @JOBS
    def test_the_price_names_the_ready_made_jobs_and_stops_there(self):
        os.makedirs(self.d + "/gpu-jobs")
        a = ("run", "--gpu", "4090", "--", "true")
        for there in (False, True):
            if there:
                open(self.d + "/gpu-jobs/README.md", "w").close()
            with mock.patch.dict(os.environ, {"LP_GPU_JOBS": self.d + "/gpu-jobs"}):
                t = self.say(gpurun.cmd_run, self.args(*a), self.api, gpu.NAMES)
                self.assertEqual(("gpu-jobs/README.md" in t, "gpu-jobs/README.md" in gpu.ready_made()), (there, there))
            self.assertIn("Stop here: show the person this price and wait for the answer", t)
            self.assertIn("gpu run --gpu 4090", t.splitlines()[-1])
        self.assertEqual(self.api.n, 0)

    @JOBS
    def test_each_job_has_a_folder_of_its_own(self):
        os.makedirs(self.d + "/old")
        a = ("run", "--gpu", "4090", "--out", self.d + "/old", "--", "true")
        self.assertIn("Nothing is rented yet", self.say(gpurun.cmd_run, self.args(*a), self.api, gpu.NAMES))      # an empty one is fine
        open(self.d + "/old/film.mp4", "w").close()
        with self.assertRaises(LpError) as e:
            gpurun.cmd_run(self.args(*a), self.api, gpu.NAMES)
        self.assertIn("files from before", str(e.exception))
        for bad in ("../x", "/etc/x", ""):
            with self.assertRaises(LpError):
                gpurun.cmd_run(self.args("run", "--gpu", "4090", "--expect", bad, "--", "true"), self.api, gpu.NAMES)
        t = self.say(gpurun.cmd_run, self.args("run", "--gpu", "4090", "--expect", "my film.mp4", "--", "true"), self.api, gpu.NAMES)
        self.assertIn("--expect 'my film.mp4'", t.splitlines()[-1])

    @JOBS
    def test_failing_command_is_said_and_stopped(self):
        st = self.job("echo part > out/p.txt; exit 7")
        self.assertEqual((st["stage"], st["code"], self.api.running()), ("failed", 7, []))
        self.assertIn("exit 7", st["say"])
        self.assertTrue(os.path.exists(self.d + "/res/p.txt"))

    @JOBS
    def test_dead_host_goes_on_from_the_saved_files(self):
        self.dies_after = {1: 8}
        st = self.job("for i in 1 2 3; do [ -f out/f$i ] && { echo skip $i; continue; }; echo $i > out/f$i; "
                      "[ $i = 1 ] && [ ! -f out/again ] && { echo x > out/again; %s; }; done; echo end" % self.gate())
        self.assertEqual((st["stage"], st["tries"], self.api.running()), ("done", 2, []))
        self.assertEqual(sorted(os.listdir(self.d + "/res")), ["again", "f1", "f2", "f3"])
        with open(os.path.join(gpurun.base(st["id"]), "job.log")) as f:
            self.assertIn("skip 1", f.read())
        self.assertEqual([c[2]["max_credits"] for c in self.api.launches()], [20, 17])   # never above what was agreed

    @JOBS
    def test_a_gpu_that_ssh_cannot_reach_is_stopped_soon_and_not_rented_again(self):
        real = gpurun.REACH_S
        gpurun.REACH_S = 0.2

        def blocked(box, cmd, *a, **k):
            raise gpurun.Lost("ssh: connect to host 127.0.0.1 port 2222: Connection timed out")
        try:
            with mock.patch.object(gpurun.Box, "sh", blocked):
                st = self.job("true")
        finally:
            gpurun.REACH_S = real
        self.assertEqual((st["stage"], self.api.n, self.api.running()), ("failed", 1, []))      # stopped, and no second machine
        self.assertIn("could not reach it over ssh", st["say"])
        self.assertNotIn("went away", st["say"])

    @JOBS                                   # gpu run refuses on Windows before it shows a price
    def test_the_price_says_the_real_top_within_the_limit(self):
        real = FakeServer.__call__

        def top(srv, m, path, body=None, auth=True):
            d = real(srv, m, path, body, auth)
            return dict(d, max_credits=1) if path == "/launch" and body and body.get("preview") else d
        with mock.patch.object(FakeServer, "__call__", top):
            t = self.say(gpurun.cmd_run, self.args("run", "--gpu", "4090", "--minutes", "6", "--max-credits", "2", "--", "true"), self.api, gpu.NAMES)
        self.assertIn("at most 1 GPU credit.", t)            # the one figure to agree to: the server's price, not the limit given
        self.assertIn("After a yes to at most 1 credit,", t)
        self.assertIn("--max-credits 1 ", t)
        self.assertNotIn("limit of 2", t)

    @JOBS
    def test_the_figure_to_agree_to_is_never_above_the_balance(self):
        """r2-gpu-run-consent-over-balance: 32 credits, 60 minutes asked (48 credits): run says what gpu price says, at most 32
        credits for the 40 minutes they pay for, and the command to start it carries those 40 minutes and 32 credits."""
        import shlex
        self.api.balance = 32
        t = self.say(gpurun.cmd_run, self.args("run", "--gpu", "4090", "--minutes", "60", "--", "true"), self.api, gpu.NAMES)
        self.assertIn("RTX 4090 for up to 40 minutes: at most 32 GPU credits. You have 32 GPU credits.", t)
        self.assertIn("Your credits pay for 40 of the 60 minutes asked for", t)
        self.assertNotIn("limit of", t)
        self.assertIn("After a yes to at most 32 credits", t)
        a = self.args(*shlex.split(t.splitlines()[-1])[2:])
        self.assertEqual((a.minutes, a.max_credits), (40, 32))
        with mock.patch.object(gpurun, "spawn") as sp:
            self.say(gpurun.cmd_run, a, self.api, gpu.NAMES)           # the printed command starts as it stands
        self.assertEqual(gpurun.load(sp.call_args.args[0])["max_credits"], 32)
        t = self.say(gpurun.cmd_run, self.args("run", "--gpu", "4090", "--minutes", "5", "--max-credits", "100", "--", "true"), self.api, gpu.NAMES)
        self.assertIn("at most 4 GPU credits", t)
        self.assertIn("After a yes to at most 4 credits", t)
        self.assertNotIn("100 credits", t)
        self.assertNotIn("--max-credits 100", t)
        self.assertEqual(self.api.n, 0)

    @JOBS
    def test_two_dead_hosts_end_plainly(self):
        self.dies_after = {1: 1, 2: 1}
        st = self.job(self.gate())
        self.assertEqual((st["stage"], self.api.n, self.api.running()), ("failed", 2, []))
        self.assertIn("machine went away", st["say"])

    @JOBS
    def test_stop_from_outside_never_rents_again(self):
        self.stop_at = 6
        with contextlib.redirect_stdout(io.StringIO()):
            st = self.job("echo one > out/a.txt; " + self.gate())
            self.stopper.join(10)
        self.assertEqual((st["stage"], self.api.n, self.api.running()), ("stopped", 1, []))
        self.assertEqual(gpurun.load(st["id"])["stage"], "stopped")
        self.assertTrue(os.path.exists(self.d + "/res/a.txt"))

    @JOBS
    def test_ended_worker_is_picked_up_on_the_same_machine(self):
        class Killed(BaseException):
            pass
        real, sh = gpurun.stop, gpurun.Box.sh

        def killed(box, cmd, **kw):
            if "@rc@" in cmd and box.gated >= 3:
                raise Killed()
            return sh(box, cmd, **kw)
        gpurun.stop, gpurun.Box.sh = (lambda *a: None), killed          # a killed process does not clean up
        try:
            with self.assertRaises(Killed):
                # the job waits at its gate until the worker is gone: no sleep to race with the third poll
                self.job("echo one > out/a.txt; %s; echo two > out/b.txt" % self.gate("go"))
        finally:
            gpurun.stop, gpurun.Box.sh = real, sh
        open(os.path.join(self.d, "go"), "w").close()               # the job goes on while nobody follows it
        self.assertEqual(len(self.api.running()), 1)
        first = "%s/box1" % self.d
        init = gpurun.Box.__init__
        gpurun.Box.__init__ = lambda box, view, folder: box.__dict__.update(root=first, polls=0, gated=0)      # the same machine again
        started = []
        spawn, gpurun.spawn = gpurun.spawn, started.append
        try:
            t = self.say(gpurun.cmd_job, self.args("job", "gr_0a1b2c3d"), self.api)
            self.assertIn("Picked the job up again", t)
            self.assertEqual(started, ["gr_0a1b2c3d"])
            gpurun.work("gr_0a1b2c3d", self.api)
        finally:
            gpurun.Box.__init__, gpurun.spawn = init, spawn
        st = gpurun.load("gr_0a1b2c3d")
        self.assertEqual((st["stage"], self.api.n, st["tries"], self.api.running()), ("done", 1, 1, []))
        self.assertEqual(sorted(os.listdir(self.d + "/res")), ["a.txt", "b.txt"])

    @JOBS
    def test_only_one_worker_follows_a_job(self):
        st = {"id": "gr_0a1b2c3d", "stage": "running", "created": 1}
        gpurun.save(st)
        f = gpurun.lock(st["id"])
        self.assertEqual((gpurun.work(st["id"], self.api), self.api.calls, gpurun.revive(st)), (0, [], False))
        f.close()

    @JOBS
    def test_out_of_credits_is_not_started_again(self):
        self.dies_after = {1: 1}
        self.api.reason["gl_000001"] = "credits used up"
        st = self.job(self.gate())
        self.assertEqual((st["stage"], self.api.n), ("failed", 1))
        self.assertIn("credits used up", st["say"])

    @JOBS
    def test_the_owner_of_a_workspace_is_asked(self):
        real, url, asked = self.api, "https://logicpacks.io/m/yes/gy_abcdef12", []

        def api(method, path, body=None, auth=True):
            if (method, path) == ("POST", "/launch") and not body.get("preview"):
                asked.append(body)
                return {"state": "waiting_for_yes", "request_id": "gy_abcdef12", "confirm_url": url, "gpu": "RTX 4090", "minutes": 30, "max_credits": 24}
            if path == "/launch-request/gy_abcdef12":
                asked.append(method)
                return {"state": answers.pop(0)} if method == "GET" else first.pop() if first else {}
            return real(method, path, body, auth)

        def job():
            del asked[:]
            with mock.patch.object(gpurun, "spawn", side_effect=lambda j: ids.append(j) or gpurun.work(j, api)), mock.patch("lp.gpu.time.sleep"):
                with self.assertRaises(LpError) as e:          # the answer is there at once, so gpu run itself says it
                    self.say(gpurun.cmd_run, self.args("run", "--gpu", "4090", "--minutes", "30", "--max-credits", "30", "--yes", "--", "true"), api, gpu.NAMES)
            st = gpurun.load(ids[-1])
            self.assertIn(st["say"].rstrip("."), str(e.exception))
            return st
        ids, answers, first = [], ["waiting_for_yes", "declined"], []
        st = job()
        self.assertEqual((st["stage"], len(asked), real.launches()), ("failed", 3, []))       # asked once, nothing rented, no second try
        self.assertIn("The owner said no", st["say"])
        self.assertIn(url, st["note"])
        answers[:] = ["waiting_for_yes"] * 9
        with mock.patch.object(gpurun, "asked_to_stop", side_effect=lambda rid: len(asked) > 2):
            st = job()
        self.assertEqual((st["stage"], asked[-1], real.launches()), ("stopped", "DELETE", []))     # a late click starts nothing
        first[:], answers[:], real.state["gl_000009"] = [{"state": "approved", "launch": {"id": "gl_000009"}}], ["waiting_for_yes"] * 9, "running"
        with mock.patch.object(gpurun, "asked_to_stop", side_effect=lambda rid: len(asked) > 2):
            st = job()
        self.assertEqual((st["stage"], real.running()), ("stopped", []))                           # the click came first: that GPU is stopped


class Windows(unittest.TestCase):
    """The real words on the real system; elsewhere the name of the system is set."""
    def test_refused_before_anything_is_asked(self):
        p = argparse.ArgumentParser()
        gpu.add_parsers(p.add_subparsers())
        asked = []
        for argv, f in ((["run", "--gpu", "4090", "--yes", "--max-credits", "9", "--", "true"], lambda a: gpurun.cmd_run(a, lambda *x, **k: asked.append(x), gpu.NAMES)),
                        (["job", "gr_0a1b2c3d"], lambda a: gpurun.cmd_job(a, lambda *x, **k: asked.append(x)))):
            a = p.parse_args(["gpu"] + argv)
            with contextlib.nullcontext() if os.name == "nt" else mock.patch.object(gpurun.os, "name", "nt"), self.assertRaises(LpError) as e:
                f(a)
            self.assertIn("do not work on Windows yet", str(e.exception))
            way = [x.split("   (")[0].split() for x in str(e.exception).split("\n") if "gpu launch" in x][0]      # the way it names is a command that exists
            b = p.parse_args(way[1:])
            self.assertEqual((way[0], b.gpu, b.minutes, b.credits), ("logicpacks", "4090", 30, True))
        self.assertEqual(asked, [])


if __name__ == "__main__":
    unittest.main()
