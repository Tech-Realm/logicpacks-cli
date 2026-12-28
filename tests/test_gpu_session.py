"""A GPU from Python: a fake server that counts rentals, and a fake ssh that runs the commands in a folder of this computer."""
import contextlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-gpu-s-"))
from lp import gpu as G, gpu_session as S  # noqa: E402
from lp.util import LpError  # noqa: E402

HOST = "198.51.100.7"
SSH = '''#!%s
import os, subprocess, sys
d = os.environ["FAKE_SSH"]
with open(d + "/calls", "a") as f: f.write(repr(sys.argv[1:]) + "\\n")
def take(n):
    p = os.path.join(d, n)
    if os.path.exists(p):
        t = open(p).read(); os.unlink(p); return t
t = take("fail")
if t is not None:
    sys.stderr.write(t); sys.exit(255)
env = dict(os.environ, HOME=d + "/box"); env.pop("LP_HOME", None)
cut = take("cut")
p = subprocess.Popen(["bash", "-c", sys.argv[-1]], env=env, stdout=subprocess.PIPE if cut else None)
if cut:
    out = sys.stdout.buffer
    n = int(cut)
    while n:
        b = os.read(p.stdout.fileno(), min(n, 4096))
        if not b: break
        out.write(b); out.flush(); n -= len(b)
    p.kill(); sys.stderr.write("client_loop: send disconnect: Broken pipe to %s"); sys.exit(255)
sys.exit(p.wait())
''' % (sys.executable, HOST)


class Server:
    """Stands in for gpu.api."""

    def __init__(self):
        self.config, self.calls, self.rows, self.price, self.lose, self.boot = {"previews": True}, [], [], 4, False, 1
        self.files, self.ask = [], None

    @property
    def rented(self):
        return [b for m, p, b in self.calls if (m, p) == ("POST", "/launch") and not b.get("preview")]

    def view(self, r):
        return dict(r, balance=50)

    def __call__(self, method, path, body=None, auth=True):
        self.calls.append((method, path, body))
        if path == "/config":
            return self.config
        if path == "/launch" and method == "GET":
            return {"launches": list(self.rows)}
        if path == "/launch":
            if body.get("preview"):
                return dict({"preview": True, "gpu": "RTX 3060", "minutes": body["minutes"], "max_credits": self.price, "credits_per_hour": 8, "limit_gb": 25,
                             "balance": 50, "at_limit": "x", "message": "RTX 3060 for up to %d min: at most %d credits. Includes 25 GB." % (body["minutes"], self.price)},
                            **({"needs_yes": True} if self.ask else {}))
            if self.ask:
                return self.ask.pop(0)
            return self.launch(body)
        if path.startswith("/launch-request/"):
            return self.ask.pop(0) if method == "GET" else {}
        if path.startswith("/files"):
            return {"files": self.files}
        r = next(r for r in self.rows if path.startswith("/launch/" + r["id"]))
        if path.endswith("/stop"):
            r.update(state="destroyed", end_reason="stopped by the user", ended=time.time())
        elif r["state"] == "creating":
            self.boot -= 1
            if self.boot <= 0:
                r.update(state="running", started=time.time(), deadline=time.time() + 1800, ssh="ssh -p 41000 root@" + HOST)
        return self.view(r)

    def launch(self, body):
        r = {"id": "gl_%08x" % (len(self.rows) + 1), "gpu": "RTX 3060", "state": "creating", "minutes": body["minutes"], "credits_per_hour": 8, "billed": 1,
             "message": "Starting the machine at root@%s" % HOST, "traffic": {"gb": 1, "limit_gb": 25, "level": 50, "note": "copy: scp root@" + HOST, "copy": "scp root@" + HOST}}
        self.rows.insert(0, r)
        if self.lose:
            raise LpError("cannot read the answer of deploy.logicpacks.io: reset")
        return dict(self.view(r), max_credits=self.price)


class Base(unittest.TestCase):
    def setUp(self):
        p = mock.patch("webbrowser.open", return_value=False)      # never a real page, also when the tests run in a terminal
        p.start()
        self.addCleanup(p.stop)
        self.d = tempfile.mkdtemp(prefix="lpgs-")
        self.addCleanup(shutil.rmtree, self.d, True)         # runs last, after kill()
        os.makedirs(self.d + "/box")
        os.makedirs(self.d + "/bin")
        with open(self.d + "/bin/ssh", "w") as f:
            f.write(SSH)
        os.chmod(self.d + "/bin/ssh", 0o755)
        self.srv, self.out, self.err = Server(), io.StringIO(), io.StringIO()
        S._active = None
        for p in (mock.patch.dict(os.environ, {"FAKE_SSH": self.d, "PATH": self.d + "/bin" + os.pathsep + os.environ["PATH"]}),
                  mock.patch.object(G, "api", self.srv), mock.patch.object(S, "POLL_S", 0.01), mock.patch.object(S.atexit, "register"),
                  mock.patch("sys.stdout", self.out), mock.patch("sys.stderr", self.err)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.kill)

    def kill(self):
        with contextlib.suppress(OSError, ValueError):
            with open(self.d + "/box/.lp-gpu/kernel.pid") as f:      # never there on Windows: the machine's side needs bash
                os.killpg(os.getpgid(int(f.read())), signal.SIGKILL)

    def set(self, name, text):
        with open(os.path.join(self.d, name), "w") as f:
            f.write(text)

    def start(self, **kw):
        g = S.start(confirm=True, max_credits=9, **kw)
        self.out.truncate(0), self.out.seek(0), self.err.truncate(0), self.err.seek(0)
        return g

    def fails(self, code, fn, *a, **kw):
        with self.assertRaises(S.GpuError) as e:
            fn(*a, **kw)
        self.assertEqual(e.exception.code, code, str(e.exception))
        self.assertNotIn(HOST, str(e.exception))
        return str(e.exception)

    def said(self):
        return self.out.getvalue() + self.err.getvalue()


class Starting(Base):
    def typed(self, text, tty=True):
        i = io.StringIO(text)
        i.isatty = lambda: tty
        return mock.patch("sys.stdin", i)

    def test_only_a_typed_yes_starts(self):
        for text in ("n\n", "\n", "", "no\n", "yess\n", "confirm\n"):
            with self.typed(text):
                self.fails("not_confirmed", S.start)
        with self.typed("yes\n", tty=False):                         # a pipe is not a person
            self.fails("not_confirmed", S.start)
        self.assertEqual(self.srv.rented, [])
        with self.typed("yes\n"):
            g = S.start()
        self.assertEqual(len(self.srv.rented), 1)
        b = self.srv.rented[0]
        self.assertEqual((b["minutes"], b["max_credits"], b["shown_limit_gb"], b["gpu"]), (30, 4, 25, "RTX 3060"))
        self.assertIn("at most 4 credits", self.said())
        self.assertIn("is ready", self.said())
        self.assertNotIn(HOST, self.said() + repr(g))

    def test_confirm_needs_the_most_it_may_cost(self):
        self.assertIn("max_credits", self.fails("not_confirmed", S.start, confirm=True))
        for yes in ("yes", 1, "True"):                               # only True itself is a yes
            with self.typed("", tty=False):
                self.fails("not_confirmed", S.start, confirm=yes, max_credits=9)
        self.srv.price = 10
        self.fails("price_changed", S.start, confirm=True, max_credits=9)
        for bad in (0, -1, 2.5, True, "9"):
            self.fails("bad_request", S.start, confirm=True, max_credits=bad)
        self.fails("bad_request", S.start, minutes=4)
        self.assertEqual(self.srv.rented, [])

    def test_a_server_that_could_rent_on_a_preview_gets_nothing(self):
        for c in ({}, {"previews": "true"}, {"previews": False}):
            self.srv.config = c
            self.fails("unavailable", S.start, confirm=True, max_credits=9)
            self.fails("unavailable", S.price)
        self.assertEqual([m for m, _, _ in self.srv.calls if m != "GET"], [])

    def test_a_running_gpu_is_used_again(self):
        g = self.start()
        with self.typed("", tty=False):
            self.assertIs(S.start("RTX 4090"), g)                    # no question: nothing new is paid for
        S._active = None                                             # another notebook
        self.assertEqual(S.start().id, g.id)
        self.assertEqual(S.current().id, g.id)
        self.assertEqual(len(self.srv.rented), 1)
        self.assertIn("no second one", self.said())
        g.stop()
        self.assertIsNone(S.current())

    def test_a_lost_answer_does_not_lose_the_gpu_or_start_a_second(self):
        self.srv.lose = True
        g = S.start(confirm=True, max_credits=9)
        self.assertEqual((g.id, len(self.srv.rented)), ("gl_00000001", 1))

    def test_errors_have_their_own_code(self):
        def no(http, text):
            e = LpError("LogicPacks Deploy: " + text)
            if http:
                e.http = http
            return e
        for http, text, code in ((402, "not enough GPU credits", "no_credits"), (503, "no RTX 3060 is free from a checked host right now", "none_free"),
                                 (503, "the GPU provider is not answering", "unavailable"), (429, "launch rate limit: 6 per hour", "too_many_launches"),
                                 (409, "cost more than the 4 credits you were shown", "price_changed"), (401, "bad token", "not_signed_in"), (403, "this key can't do that", "not_allowed"),
                                 (None, "not signed in to LogicPacks on this computer: run `lp login`", "not_signed_in")):
            with mock.patch.object(G, "api", side_effect=no(http, text + " root@" + HOST)):
                self.fails(code, S.price)

    def test_a_start_that_fails_or_takes_too_long(self):
        real = self.srv.launch

        def dead(body):
            return dict(real(body), state="failed", end_reason="no machine came up at " + HOST)
        self.srv.launch = dead
        self.fails("start_failed", S.start, confirm=True, max_credits=9)
        self.srv.launch, self.srv.rows, self.srv.boot = real, [], 10 ** 9
        with mock.patch.object(S, "WAIT_S", 0.05):
            self.assertIn("stop()", self.fails("start_timeout", S.start, confirm=True, max_credits=9))

    ASK = {"state": "waiting_for_yes", "request_id": "gy_abcdef12", "confirm_url": "https://logicpacks.io/m/yes/gy_abcdef12", "gpu": "RTX 3060", "minutes": 30,
           "max_credits": 4}

    def test_the_owner_of_a_workspace_is_asked_once(self):
        ask, row = dict(self.ASK, expires_at=time.time() + 300), os.path.join(self.d, "ask")
        ok = {"id": "gl_00000001", "gpu": "RTX 3060", "state": "running", "minutes": 30, "started": time.time(), "deadline": time.time() + 1800, "ssh": "ssh -p 1 root@" + HOST}
        with mock.patch.object(G.time, "sleep"), mock.patch.dict(os.environ, LP_GPU_ASK_FILE=row, LP_ASKED_BY="Sam \n x" + "y" * 99, LP_PROJECT="demo"):
            self.srv.ask = [ask, {"state": "waiting_for_yes"}, {"state": "approved", "launch": ok}]
            g = S.start()                                            # nobody types here: the owner clicks
            self.assertEqual((g.id, open(row).read()), ("gl_00000001", "gy_abcdef12"))
            b = self.srv.rented[0]
            self.assertEqual((b["can_wait"], len(b["asked_by"]), b["project"], b["max_credits"]), (True, 60, "demo", 4))
            self.assertIn(self.ASK["confirm_url"], self.said())
            for end, code in (({"state": "declined"}, "not_confirmed"), ({"state": "expired"}, "not_confirmed"), ({"state": "failed", "error": "none free"}, "unavailable")):
                self.srv.ask = [ask, end]
                self.assertNotIn("could not be reached", self.fails(code, S.start))      # a clear answer, not a lost one
            for url in ("http://logicpacks.io/x", "https://logicpacks.io@evil.example/x", "https://evil.example/x", "https://evillogicpacks.io/x", "https://logicpacks.io.evil.example/x", "https://logicpacks.io/x\n\x1b[2J"):
                self.srv.ask = [dict(ask, confirm_url=url)]
                self.fails("not_confirmed", S.start)
            self.srv.ask = [ask]
            with mock.patch.object(G.time, "sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                S.start()
            self.assertEqual(self.srv.calls[-1][:2], ("DELETE", "/launch-request/gy_abcdef12"))

    def test_the_question_is_two_lines_and_waits_as_long_as_the_server_says(self):
        for ahead, wait in ((870, 870), (300, 300), (0, 930), (-5000, 930), (90000, 930)):      # 0: no time given; the last two: a wrong clock here
            now, seen, said = [1797760000.0], [], []
            ask = dict(self.ASK, **({"expires_at": now[0] + ahead} if ahead else {}))

            def call(method, path, body=None):
                if path == "/launch":
                    return ask
                seen.append(method)
                return {"state": "waiting_for_yes"} if method == "GET" else {}
            with mock.patch.object(G.time, "time", lambda: now[0]), mock.patch.object(G.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)), \
                    mock.patch.object(G, "open_yes") as page, self.assertRaises(G.LpError):
                G.send_launch({"gpu": "3060"}, said.append, call)
            self.assertTrue(0 <= now[0] - 1797760000.0 - wait - 30 <= 4, (ahead, now[0]))
            until = G.time.strftime("%H:%M UTC", G.time.gmtime(1797760000.0 + (ahead or 930)))
            self.assertEqual(said[0].split("\n"), ["The owner has to say yes to this GPU: RTX 3060, 30 min, at most 4 credits. Waiting until %s." % until, self.ASK["confirm_url"]])
            page.assert_called_once_with(self.ASK["confirm_url"])
            self.assertEqual(seen[-1], "DELETE")

    def test_the_page_opens_only_for_a_person_at_their_own_computer(self):
        url, tty = self.ASK["confirm_url"], mock.Mock(isatty=lambda: True)
        clean = {k: v for k, v in os.environ.items() if k not in ("LP_MACHINE", "CI", "SSH_CONNECTION", "SSH_TTY")}
        for extra, terminal, opens in (({}, True, True), ({}, False, False), ({"LP_MACHINE": "warm-otter"}, True, False), ({"CI": "true"}, True, False), ({"SSH_CONNECTION": "x"}, True, False)):
            io_ = tty if terminal else mock.Mock(isatty=lambda: False)
            with mock.patch.dict(os.environ, dict(clean, **extra), clear=True), mock.patch.object(G.sys, "stdin", io_), mock.patch.object(G.sys, "stderr", io_), \
                    mock.patch("webbrowser.open", return_value=True) as page:
                self.assertEqual((G.open_yes(url), page.call_count), (opens, int(opens)), (extra, terminal))


@unittest.skipIf(os.name == "nt", "the machine's side needs bash")
class Working(Base):
    def setUp(self):
        super().setUp()
        self.g = self.start()

    def test_run_shows_output_and_returns_the_exit_code(self):
        self.assertEqual(self.g.run("echo out; echo err >&2; pwd; exit 3"), 3)
        self.assertIn("out\n", self.out.getvalue())
        self.assertIn("/box/work", self.out.getvalue())
        self.assertEqual(self.err.getvalue(), "err\n")
        self.assertEqual(self.g.run(["echo", "a  b", "$HOME"]), 0)
        self.assertIn("a  b $HOME", self.out.getvalue())
        self.fails("command_failed", self.g.run, "exit 7", check=True)
        self.assertEqual(self.g.run("kill -9 $$"), 137)

    def test_python_runs_a_file_or_code(self):
        p = os.path.join(self.d, "t.py")
        with open(p, "w") as f:
            f.write("import sys; print('argv', sys.argv[1:]); sys.exit(4)")
        self.assertEqual(self.g.python(p, args=["x", 1]), 4)
        self.assertIn("argv ['x', '1']", self.out.getvalue())
        self.assertEqual(self.g.python("print(6 * 7)\nraise ValueError('no')"), 1)
        self.assertIn("42", self.out.getvalue())
        self.assertIn("ValueError: no", self.err.getvalue())
        self.fails("bad_request", self.g.python, "missing.py")

    def test_a_cut_line_loses_nothing_and_runs_nothing_twice(self):
        for cut in ("1", "30", "700"):
            self.out.truncate(0), self.out.seek(0)
            self.g.run("true")
            self.set("cut", cut)
            with mock.patch.object(S.time, "sleep"):
                self.assertEqual(self.g.run("echo run >> n%s; for i in $(seq 60); do echo line $i; sleep 0.01; done; exit 5" % cut), 5)
            self.assertEqual(self.out.getvalue(), "".join("line %d\n" % i for i in range(1, 61)))
            with open(self.d + "/box/work/n" + cut) as f:
                self.assertEqual(f.read(), "run\n")
        self.assertIn("trying again", self.err.getvalue())
        self.assertNotIn(HOST, self.said())

    def test_an_unreachable_gpu(self):
        self.g.run("true")
        with mock.patch.object(S.time, "sleep"), mock.patch.object(S, "RETRY_S", -1):
            self.set("fail", "ssh: connect to host %s port 41000: Connection refused" % HOST)
            t = self.fails("connection_lost", self.g.run, "true")
            self.assertIn("stop()", t)
            self.assertIn("UTC", t)
            for why, code in (("stopped by the user", "not_running"), ("the credits are used up", "limit_reached"), ("host went away", "machine_lost")):
                self.srv.rows[0].update(state="destroyed", end_reason=why + " " + HOST)
                self.g._over = False
                self.set("fail", "Connection reset")
                self.fails(code, self.g.run, "true")
                self.srv.rows[0]["state"] = "running"

    def test_the_machine_key_is_pinned_for_each_rental(self):
        self.g.run("true")
        a = eval(open(self.d + "/calls").read().splitlines()[-1])
        for o in ("StrictHostKeyChecking=accept-new", "HostKeyAlias=" + self.g.id, "GlobalKnownHostsFile=" + os.devnull, "IdentitiesOnly=yes", "ForwardAgent=no"):
            self.assertIn(o, a)
        self.assertTrue([o for o in a if o.startswith("UserKnownHostsFile=") and self.g.id in o])
        self.set("fail", "@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\nHost key verification failed.")
        self.fails("host_key_changed", self.g.run, "true")
        self.set("fail", "root@%s: Permission denied (publickey)." % HOST)
        self.fails("no_access", self.g.run, "true")

    def test_cells_keep_variables_and_show_errors(self):
        c = self.g.cell
        c("import os\nx = 41\ndef f(): return x + 1")
        c("f()")
        self.assertEqual(self.out.getvalue(), "42\n")
        c("os.system('echo from a child'); os.write(2, b'raw\\n');")
        self.assertIn("from a child\n", self.out.getvalue())
        self.assertIn("raw\n", self.err.getvalue())
        t = self.fails("cell_failed", c, "print('before')\n1 / 0")
        self.assertIn("ZeroDivisionError", t)
        self.assertIn('File "<cell>", line 2', self.err.getvalue())
        self.assertNotIn("gpu_box", self.err.getvalue())
        self.assertNotIn(".lp-gpu", self.err.getvalue())
        c("!echo shell $((1+1))\ny = 5")
        self.assertIn("shell 2\n", self.out.getvalue())
        c("import pickle\nclass K: pass\nprint(type(pickle.loads(pickle.dumps(K()))).__name__)")
        self.assertIn("K\n", self.out.getvalue())
        self.fails("cell_failed", c, "def broken(:")
        self.assertIn("SyntaxError", self.err.getvalue())
        self.g.restart()
        self.assertIn("NameError", self.fails("cell_failed", c, "x"))

    def test_a_cell_survives_a_cut_line(self):
        self.g.cell("n = 0")
        self.set("cut", "60")
        with mock.patch.object(S.time, "sleep"):
            self.g.cell("import time\nn += 1\nfor i in range(30): print(i); time.sleep(0.01)")
        self.assertEqual(self.out.getvalue(), "".join("%d\n" % i for i in range(30)))
        self.g.cell("print('n', n)")
        self.assertIn("n 1\n", self.out.getvalue())

    def test_a_dead_python_is_said(self):
        self.g.cell("x = 1")
        self.assertIn("variables are gone", self.fails("cell_failed", self.g.cell, "import os; os._exit(1)"))
        self.assertIn("NameError", self.fails("cell_failed", self.g.cell, "x"))      # a new one, not a hang

    PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20

    def test_only_real_pictures_are_shown(self):
        got = []
        with mock.patch.object(S._Screen, "image", lambda s, m, raw: got.append((m, raw))):
            self.g.cell("class P:\n  def _repr_png_(self): return %r\n  def _repr_html_(self): return '<script>x</script>'\nP()" % self.PNG)
            self.g.cell("class H:\n  def _repr_html_(self): return '<script>x</script>'\n  def __repr__(self): return 'H!'\ndisplay(H())")
        self.assertEqual(got, [("image/png", self.PNG)])
        self.assertIn("H!", self.out.getvalue())
        self.assertNotIn("script", self.out.getvalue())
        shown = []
        fake = mock.MagicMock(display=lambda d, **k: shown.append(d))
        with mock.patch.object(S, "_notebook", return_value=True), mock.patch.dict(sys.modules, {"IPython": mock.MagicMock(), "IPython.display": fake}):
            s = S._Screen()
            s.image("image/png", self.PNG)
            for m, raw in (("image/png", b"<svg onload=x>"), ("image/svg+xml", b"<svg>"), ("text/html", b"<script>"), (None, self.PNG), ("image/jpeg", self.PNG)):
                s.image(m, raw)
        self.assertEqual([list(d) for d in shown], [["image/png"]])

    def test_a_chatty_job_is_cut_in_the_middle(self):
        self.assertEqual(self.g.run("head -c 9000000 /dev/zero | tr '\\0' 'x' | fold -w 99; echo THE END"), 0)
        n = len(self.out.getvalue())
        self.assertLess(n, 6 << 20)
        self.assertGreater(n, 3 << 20)
        self.assertTrue(self.out.getvalue().endswith("THE END\n"))
        self.assertIn("left out", self.err.getvalue())

    def test_restart_ends_the_old_python(self):
        from lp import gpu_box
        self.g.cell("x = 1")
        pid = int(open(self.d + "/box/.lp-gpu/kernel.pid").read())
        self.g.restart()
        end = time.time() + 5
        while gpu_box.alive(pid) and time.time() < end:
            time.sleep(0.05)
        self.assertFalse(gpu_box.alive(pid), "the old Python runs on and keeps the GPU's memory")

    def test_a_chatty_job_that_is_already_over_is_cut_too(self):
        from lp import gpu_box
        d = os.path.join(self.d, "old-job")
        os.makedirs(d)
        line = json.dumps({"t": "out", "d": "x" * 1000}).encode() + b"\n"
        for count, cut in ((9000, True), (4500, False), (100, False)):          # 9 MB; a bit over the first part; small
            with open(os.path.join(d, "events"), "wb") as f:
                f.write(line * count)
            out = io.TextIOWrapper(io.BytesIO())
            with mock.patch.object(gpu_box, "jdir", return_value=d), mock.patch.object(gpu_box, "ended", return_value=True), mock.patch.object(gpu_box.sys, "stdout", out):
                gpu_box.tail("j", 0)
            got = out.buffer.getvalue()
            self.assertEqual(b'"skip"' in got, cut, count)
            self.assertLessEqual(len(got), gpu_box.HEAD + gpu_box.TAIL + 5000)
            if not cut:
                self.assertEqual(got, line * count)

    def test_ctrl_c_stops_the_job_there(self):
        real, n = S.queue.Queue.get, []

        def get(q, *a, **k):
            n.append(1)
            if len(n) == 8:
                raise KeyboardInterrupt
            return real(q, *a, **k)
        for work, code in ((lambda: self.g.run("trap 'echo bye; exit 9' INT; for i in $(seq 400); do echo $i; sleep 0.05; done"), 9), (None, None)):
            n.clear()
            with mock.patch.object(S.queue.Queue, "get", get):
                if work:
                    self.assertEqual(work(), code)
                    self.assertIn("bye", self.out.getvalue())
                else:
                    self.fails("cell_failed", self.g.cell, "z = 1\nimport time\nfor i in range(400): print(i, flush=True); time.sleep(0.05)")
        self.g.cell("print('z', z)")                                 # the variables are still there
        self.assertIn("z 1", self.out.getvalue())

    def test_status_is_one_request_and_safe_to_show(self):
        n = len(self.srv.calls)
        s = self.g.status()
        self.assertEqual(len(self.srv.calls), n + 1)
        self.assertEqual((s["state"], s["credits_used"], s["max_credits"], s["limit_gb"]), ("running", 1, 4, 25))
        self.assertTrue(1700 < s["seconds_left"] <= 1800)
        c = self.g.cost()
        self.assertEqual((c["credits_used"], c["credits_left"]), (1, 50))
        self.assertNotIn(HOST, json.dumps([s, c]) + str(s) + repr(self.g))
        self.assertEqual(s["steps"], [x for x in s["steps"] if HOST not in x])

    def test_tools_still_loading_is_said_while_it_runs(self):
        text = "Ready: the GPU and PyTorch work. Still loading: our tools. The first 30 seconds are free."
        self.srv.rows[0]["progress"] = {"text": text, "loading": ["base"]}
        self.assertIn("The first 30 seconds are free", str(self.g.status()))
        self.srv.rows[0]["progress"] = {"text": "Ready.", "loading": []}
        s = self.g.status()
        self.assertEqual((s["step"], "Ready" in str(s)), (None, False))

    def test_a_job_can_say_its_step(self):
        t = threading.Thread(target=self.g.run, args=("printf 'epoch 3\\033[2J of 9' > $LP_STEP; sleep 3",), daemon=True)
        t.start()
        for _ in range(60):
            j = self.g.status(job=True)["job"]
            if j["text"]:
                break
            time.sleep(0.05)
        self.assertEqual((j["running"], j["text"]), (True, "epoch 3 [2J of 9"))
        t.join()
        self.assertFalse(self.g.status(job=True)["job"]["running"])

    def test_files_there_and_back(self):
        src = os.path.join(self.d, "data")
        os.makedirs(src + "/sub dir")
        for n, b in (("a.txt", b"a"), ("sub dir/b.bin", bytes(range(256)) * 99)):
            with open(os.path.join(src, n), "wb") as f:
                f.write(b)
        os.symlink("/etc/passwd", src + "/link")
        self.g.put(src)
        self.g.put(src + "/a.txt", to="deep/er")
        self.assertEqual(self.g.run("cat data/a.txt deep/er/a.txt; test ! -e data/link"), 0)
        self.assertEqual(self.out.getvalue(), "aa")
        to = os.path.join(self.d, "here")
        self.g.run("ln -s /etc/passwd data/evil; chmod 755 data/a.txt")
        got = self.g.get("data/", to=to)
        self.assertEqual(sorted(os.path.relpath(p, os.path.realpath(to)) for p in got), ["data/a.txt", "data/sub dir/b.bin"])
        self.assertEqual(open(to + "/data/sub dir/b.bin", "rb").read(), bytes(range(256)) * 99)
        self.assertFalse(os.stat(to + "/data/a.txt").st_mode & stat.S_IXUSR)
        self.fails("file_exists", self.g.get, "data", to=to)
        self.g.get("data", to=to, overwrite=True)
        for bad in (".", "..", "/", "a/.."):
            self.fails("bad_request", self.g.get, bad, to=to)
        self.fails("bad_request", self.g.get, "nothing")
        self.fails("bad_request", self.g.put, self.d + "/nothing")
        with mock.patch.object(S, "FILES", 1000):
            self.fails("too_big", self.g.get, "data", to=to + "2")
            self.fails("too_big", self.g.put, src)

    def test_the_machine_cannot_write_where_it_likes(self):
        def tgz(*members):
            f = tempfile.TemporaryFile()
            with tarfile.open(fileobj=f, mode="w:gz") as t:
                for name, kind, data in members:
                    m = tarfile.TarInfo(name)
                    m.type, m.size = kind, len(data)
                    if kind != tarfile.REGTYPE:
                        m.linkname, m.size = data.decode(), 0
                    t.addfile(m, io.BytesIO(data) if m.size else None)
            f.seek(0)
            return f
        to, R = os.path.join(self.d, "t"), tarfile.REGTYPE
        for name in ("../x", "out/../../x", "/etc/x", "out//x", "out/./x", "other/x", "outx", "out/a\\b", "out/a\nb"):
            self.fails("bad_request", S._unpack, tgz(("out/ok", R, b"1"), (name, R, b"1")), "out", to, False)
        self.assertFalse(os.path.exists(to))                         # all names are looked at before anything is written
        self.assertEqual(S._unpack(tgz(("out", tarfile.SYMTYPE, b"/etc"), ("out/l", tarfile.LNKTYPE, b"/etc/passwd"), ("out/p", tarfile.FIFOTYPE, b"")), "out", to, False), [])
        os.makedirs(to)
        os.symlink(self.d, to + "/out")                              # a link of the person's own folder is not followed out of it
        self.fails("bad_request", S._unpack, tgz(("out/x", R, b"1")), "out", to, True)
        self.fails("connection_lost", S._unpack, io.BytesIO(tgz(("o", R, b"1" * 9999)).read()[:60]), "o", to, False)
        self.assertEqual([x for x in os.listdir(self.d) if x == "x"], [])

    def test_nonsense_from_the_machine_is_not_shown_or_run(self):
        st = {"at": 0, "end": None}
        for b in (b"\x80\x04cos\nsystem\n", b"[]", b"null", b"{}", b'{"t":"html","s":"<b>"}', b'{"t":"img","mime":"image/png","b64":"!!"}', b'{"t":"out"}', b'{"t":"end","code":"x"}'):
            self.g._event(b + b"\n", st, S._Screen())
        self.assertEqual((st["end"], self.said()), (None, ""))

    def test_the_end_is_said_and_stop_is_safe_to_repeat(self):
        self.g._bye()
        self.assertIn("still running", self.said())
        with self.g:
            pass
        self.g.stop()
        self.assertEqual(len([1 for m, p, b in self.srv.calls if p.endswith("/stop")]), 1)
        self.fails("not_running", self.g.run, "true")
        n = len(self.said())
        self.g._bye()
        self.assertEqual(len(self.said()), n)

    def test_the_magic_never_starts_one(self):
        S._magic("", "print('hi')")
        self.assertIn("hi\n", self.out.getvalue())
        self.fails("bad_request", S._magic, "--start", "x")
        self.g.stop()
        self.fails("not_running", S._magic, "", "print(1)")
        self.assertEqual(len(self.srv.rented), 1)

    def test_a_long_cell_shows_time_and_credits(self):
        with mock.patch.object(S, "BEAT_S", 0.2):
            self.g.cell("import time; time.sleep(2.5)")
        self.assertIn("Running for 1 s, about 1 credit used since the GPU started", self.err.getvalue())


class Notebook(Base):
    def test_our_words_are_text_with_safe_links(self):
        got = []
        fake = mock.MagicMock(display=lambda d, **k: got.append(d))
        with mock.patch.object(S, "_notebook", return_value=True), mock.patch.dict(sys.modules, {"IPython": mock.MagicMock(), "IPython.display": fake}):
            S._say("<b>x</b> & https://logicpacks.io/m/yes/gy_1 https://evil.example/a https://logicpacks.io/a\"onclick=x javascript:x")
        h = got[0]["text/html"]
        self.assertEqual(self.said(), "")
        self.assertIn("&lt;b&gt;x&lt;/b&gt; &amp;", h)
        self.assertIn('<a href="https://logicpacks.io/m/yes/gy_1" target="_blank" rel="noopener noreferrer">', h)
        self.assertEqual((h.count("<a "), h.count('"onclick')), (2, 0))

    def test_prices_need_no_account(self):
        models = [{"gpu": "RTX 4090", "vram_gb": 24, "median_usd_h": 0.4, "available": 3, "grant_ok": True}, {"gpu": "RTX 3060", "vram_gb": 12, "median_usd_h": 0.08, "available": 9, "grant_ok": True},
                  {"gpu": "H100", "vram_gb": 80, "median_usd_h": 2, "available": 1, "grant_ok": False}, {"gpu": "<i>", "available": 0}]

        def api(method, path, body=None, auth=True, balance=12):
            self.assertEqual(method, "GET")
            if path == "/prices":
                return {"models": models}
            if balance is None:
                raise LpError("not signed in to LogicPacks on this computer: run `lp login`")
            return {"balance": balance}
        for n, text in ((12, "You have 12 credits."), (0, "Apply for GPU credits"), (None, "You are not signed in")):
            with mock.patch.object(G, "api", lambda *a, _n=n, **k: api(*a, **dict(k, balance=_n))):
                p = S.prices()
            self.assertEqual([(r["gpu"], r["credits_per_hour"]) for r in p], [("RTX 3060", 8.0), ("RTX 4090", 40.0)])
            self.assertIn(text, str(p))
            self.assertIn(text, p._repr_html_())


class Packaging(unittest.TestCase):
    def test_the_public_name_and_what_lp_loads(self):
        env = dict(os.environ, PYTHONPATH=ROOT)
        # logicpacks.gpu.start is the SDK's own wrapper (it also works in mock mode) with the same signature as lp.gpu_session.start
        code = ("import sys, inspect; from logicpacks import gpu; from lp import gpu_session as g; "
                "print(inspect.signature(gpu.start) == inspect.signature(g.start), 'IPython' in sys.modules, 'lp.cli' in sys.modules)")
        self.assertEqual(subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True).stdout.split(), ["True", "False", "False"])
        code = "import sys; from lp import cli, gpu; cli.build_parser() if hasattr(cli, 'build_parser') else 0; print([m for m in sys.modules if 'gpu_' in m or m.startswith('logicpacks')])"
        self.assertEqual(subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True).stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
