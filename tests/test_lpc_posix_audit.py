"""The Windows audit of lpc: scripts/lpc_posix_audit.py (an AST scan of lp/lpc and the lp modules it imports for POSIX-only
calls) must find no flagged hit outside scripts/lpc_posix_allowlist.json, and every allowlisted hit names its owner.
Plus mocked-nt runs of the parts that are easy to exercise off Windows: lp.lpc.paths, the registry's state files and lock
files, pid checks and stops, and how servers start and open things (an `os` without the POSIX names, os.name == "nt")."""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import lpc_posix_audit as audit  # noqa: E402
from lp.lpc import fast, paths, registry, servers  # noqa: E402

MILESTONES = {"M0", "M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8", "M9", "M10", "M11", "M12", "M13", "M14a", "M14b", "M15",
              "M16"}


# ------------------------------------------------------------------------------------------------ the audit on this repo

class RepoAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = audit.audit()
        cls.allow = audit.load_allowlist()

    def test_no_unallowlisted_posix_hits(self):
        bad = self.r["failing"]
        msg = "\n".join("%s %s:%d %s [%s] owner %s" % (h["kind"], h["file"], h["line"], h["detail"], h["func"], h["owner"])
                        for h in bad)
        self.assertEqual(bad, [], "POSIX-only calls with no platform guard (guard them, add `# lpc-posix-ok: <why>`, or, "
                                  "for an owned file, an allowlist entry naming the owner):\n" + msg)

    def test_allowlist_names_the_owner(self):
        self.assertTrue(os.path.isfile(audit.ALLOWLIST))
        for k, e in self.allow.items():
            f = k.split("::", 1)[0]
            self.assertIn(e.get("owner"), MILESTONES, k)
            self.assertEqual(e["owner"], audit.owner_of(f), "%s: owner does not match the brief's file ownership" % k)
            self.assertTrue((e.get("why") or "").strip(), k)

    def test_unowned_files_are_never_allowlisted(self):
        for k in self.allow:
            self.assertNotEqual(audit.owner_of(k.split("::", 1)[0]), "unowned", "unowned files are fixed, not allowlisted: " + k)

    def test_allowlist_has_no_stale_entries(self):
        self.assertEqual(self.r["stale_allowlist"], [], "these hits are gone: drop them from scripts/lpc_posix_allowlist.json")

    def test_scope_is_lpc_plus_its_imports(self):
        files = set(self.r["files"])
        for f in ("lp/lpc/main.py", "lp/lpc/registry.py", "lp/lpc/paths.py", "lp/util.py"):
            self.assertIn(f, files)
        if os.path.isfile(os.path.join(ROOT, "lp", "gpurent", "session.py")):   # lpc gpu -> lp.gpurent -> session (M5)
            self.assertIn("lp/gpurent/session.py", files)
        self.assertGreater(len(files), 60)
        self.assertTrue(all(f.startswith("lp/") and f.endswith(".py") for f in files))

    def test_known_guards_are_seen(self):
        g = {(h["file"], h["kind"]) for h in self.r["hits"] if h["status"] == "guarded"}
        self.assertIn(("lp/lpc/registry.py", "kill-0-probe"), g)      # if paths.IS_WIN: return lp.util.pid_alive(pid)
        self.assertIn(("lp/lpc/servers.py", "process-group"), g)      # {"creationflags": ...} if IS_WIN else start_new_session
        self.assertIn(("lp/lpc/fast.py", "posix-module"), g)          # try: import fcntl except ImportError

    def test_cli_json_and_exit_code(self):
        p = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "lpc_posix_audit.py"), "--json"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout[-2000:] + p.stderr[-2000:])
        d = json.loads(p.stdout)
        self.assertEqual(d["failing"], 0)
        self.assertGreater(d["files"], 60)
        self.assertEqual(d["counts"]["flagged"], 0)
        for h in d["hits"]:
            self.assertEqual(h["status"], "allowlisted")
            self.assertIn(h["owner"], MILESTONES)


# ------------------------------------------------------------------------------------------------ the scanner itself

class Scanner(unittest.TestCase):
    """The scanner on small made-up modules in a throwaway repo (lp/lpc/x.py)."""

    def scan(self, src, name="lp/lpc/x.py"):
        d = tempfile.mkdtemp(prefix="lpc-audit-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        p = os.path.join(d, *name.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(textwrap.dedent(src))
        audit._CACHE.clear()
        return audit.scan_file(d, name)

    def kinds(self, src, status="flagged"):
        return sorted({h["kind"] for h in self.scan(src) if h["status"] == status})

    def test_each_kind_is_found(self):
        src = '''
        import os, signal, subprocess, socket, stat, select
        import fcntl
        def f(pid, p):
            os.uname(); os.getuid(); os.killpg(pid, signal.SIGKILL); os.setsid()
            os.kill(pid, 0)
            open("/tmp/x"); os.environ["HOME"]
            subprocess.run("ls 2>/dev/null", shell=True)
            subprocess.run(cmd, shell=True)
            subprocess.run(["xdg-open", p])
            subprocess.Popen(["a"], start_new_session=True)
            if os.stat(p).st_mode & 0o077: pass
            os.chmod(p, 0o400)
            os.symlink(p, p + "2")
            select.poll()
            os.rename(p, p + ".old")
            socket.socket(socket.AF_UNIX)
        '''
        self.assertEqual(self.kinds(src), sorted(["posix-module", "os-posix", "process-group", "signal-posix", "kill-0-probe",
                                                  "posix-path", "env-posix", "shell-posix", "shell-dynamic", "posix-command",
                                                  "mode-check", "chmod-readonly", "symlink", "select-posix", "rename-over"]))

    def test_plain_chmod_is_a_note_not_a_failure(self):
        hs = self.scan("import os\ndef f(p):\n    os.chmod(p, 0o600)\n")
        self.assertEqual([h["status"] for h in hs], ["note"])

    def test_guards(self):
        src = '''
        import os, signal, subprocess, sys
        IS_WIN = sys.platform.startswith("win")
        def a(pid):
            if IS_WIN:
                return False
            os.kill(pid, 0)
        def b(pid):
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid)])
            else:
                os.killpg(pid, signal.SIGKILL)
        def c():
            try:
                import fcntl
            except ImportError:
                return None
        def d():
            kw = {"creationflags": 8} if IS_WIN else {"start_new_session": True}
            return kw
        def e():
            if hasattr(os, "getuid"):
                return os.getuid()
        def g():
            return getattr(signal, "SIGKILL", 9)
        def h(p):
            os.symlink(p, p + "2")   # lpc-posix-ok: test
        def i():
            try:
                import pwd
                return pwd.getpwuid(os.getuid())
            except ImportError:
                return None
        def j(p):
            not IS_WIN and os.chmod(p, 0o400)
        '''
        hs = self.scan(src)
        self.assertEqual([h for h in hs if h["status"] == "flagged"], [])
        self.assertIn("pragma", {h["status"] for h in hs})

    def test_mac_only_check_does_not_cover_its_else(self):
        src = '''
        import subprocess, sys
        def o(u):
            cmd = ["open", u] if sys.platform == "darwin" else ["xdg-open", u]
            if sys.platform == "darwin":
                subprocess.run(["open", u])
            else:
                subprocess.run(["xdg-open", u])
        '''
        hs = self.scan(src)
        st = {(h["line"], h["detail"].split("'")[1] if "'" in h["detail"] else h["detail"], h["status"]) for h in hs}
        self.assertIn((6, "open", "guarded"), st)
        self.assertIn((8, "xdg-open", "flagged"), st)

    def test_windows_branch_is_not_a_guard_for_posix_calls(self):
        src = '''
        import os, sys
        def w(pid):
            if sys.platform.startswith("win"):
                os.killpg(pid, 9)
        '''
        self.assertEqual(self.kinds(src), ["process-group"])

    def test_docstring_paths_are_ignored(self):
        self.assertEqual(self.scan('"""state lives in /tmp/x and /usr/lib"""\nX = 1\n'), [])

    # ---- guard inference must not be lenient: each flagged case below runs on Windows (review of the first version)
    def test_and_covers_only_its_body(self):
        src = '''
        import os, sys
        IS_WIN = sys.platform.startswith("win")
        IS_MAC = sys.platform == "darwin"
        def a(pid, force):
            if IS_WIN and force:
                pass
            else:
                os.killpg(pid, 9)
        def b(pid, force):
            if IS_MAC and force:
                os.killpg(pid, 9)
        '''
        st = {h["func"]: h["status"] for h in self.scan(src)}
        self.assertEqual(st, {"a": "flagged", "b": "guarded"})

    def test_or_and_unknown_direction_cover_neither_branch(self):
        src = '''
        import os, sys
        IS_WIN = sys.platform.startswith("win")
        def b(pid, force):
            if force or not IS_WIN:
                os.killpg(pid, 9)
        def d(pid):
            if sys.platform == "win32" or sys.platform == "cygwin":
                os.killpg(pid, 9)
        def k(pid):
            if sys.platform:
                os.killpg(pid, 9)
        def ok(pid):
            if sys.platform == "linux" or sys.platform == "darwin":
                os.killpg(pid, 9)
        def ok2(pid, force):
            if force or IS_WIN:
                return
            os.killpg(pid, 9)
        '''
        st = {h["func"]: h["status"] for h in self.scan(src)}
        self.assertEqual(st, {"b": "flagged", "d": "flagged", "k": "flagged", "ok": "guarded", "ok2": "guarded"})

    def test_oserror_does_not_catch_a_missing_os_name(self):
        src = '''
        import os
        def c():
            try:
                return os.getuid()
            except OSError:
                return 0
        def p(pid):
            try:
                os.killpg(pid, 15)
            except OSError:
                pass
        def ok():
            try:
                return os.getuid()
            except (AttributeError, OSError):
                return 0
        '''
        st = {h["func"]: h["status"] for h in self.scan(src)}
        self.assertEqual(st, {"c": "flagged", "p": "flagged", "ok": "guarded"})

    def test_which_is_a_capability_only_for_posix_tools(self):
        src = '''
        import os, shutil
        def h(pid):
            if shutil.which("foo"):
                os.killpg(pid, 9)
        def ok(pid):
            if shutil.which("pkill"):
                os.killpg(pid, 9)
        '''
        st = {h["func"]: h["status"] for h in self.scan(src)}
        self.assertEqual(st, {"h": "flagged", "ok": "guarded"})

    def test_kill_zero_as_an_ifexp_arm(self):
        src = '''
        import os, signal, sys
        IS_WIN = sys.platform.startswith("win")
        def ok(pid):
            os.kill(pid, signal.CTRL_BREAK_EVENT if IS_WIN else 0)
        def bad(pid, probe):
            os.kill(pid, 0 if probe else signal.SIGTERM)
        def bad2(pid):
            os.kill(pid, 0 if IS_WIN else 15)
        '''
        st = {(h["func"], h["status"]) for h in self.scan(src) if h["kind"] == "kill-0-probe"}
        self.assertEqual(st, {("ok", "guarded"), ("bad", "flagged"), ("bad2", "flagged")})

    def test_owner_map(self):
        self.assertEqual(audit.owner_of("lp/lpc/registry.py"), "M0")
        self.assertEqual(audit.owner_of("lp/lpc/share.py"), "M7")
        self.assertEqual(audit.owner_of("lp/lpc/cmd_spaces.py"), "M15")
        self.assertEqual(audit.owner_of("lp/gpurent/session.py"), "M5")
        self.assertEqual(audit.owner_of("lp/util.py"), "unowned")


# ------------------------------------------------------------------------------------------------ mocked Windows (nt)

POSIX_ONLY = set(audit.OS_POSIX) | set(audit.PROCESS_GROUP) | {"posix_spawn", "POSIX_SPAWN_DUP2", "getpgid"}


class NtOs(types.ModuleType):
    """`os` as Windows has it: os.name == "nt", no getuid/killpg/setsid/WNOHANG/fork/uname..., plus a recorded startfile."""

    def __init__(self, real, calls):
        super().__init__("os")
        self.__dict__["_real"] = real
        self.__dict__["_calls"] = calls

    def __getattr__(self, n):
        if n in POSIX_ONLY:
            raise AttributeError("module 'os' has no attribute %r (Windows)" % n)
        if n == "name":
            return "nt"
        if n == "startfile":
            return lambda *a, **k: self._calls.append(("startfile",) + a)
        if n == "chmod":
            def chmod(*a, **k):
                self._calls.append(("chmod",) + a)
            return chmod
        if n == "kill":
            def kill(pid, sig):
                self._calls.append(("kill", pid, sig))
            return kill
        return getattr(self._real, n)


class NtSignal(types.ModuleType):
    def __init__(self, real):
        super().__init__("signal")
        self.__dict__["_real"] = real

    def __getattr__(self, n):
        if n in audit.SIGNAL_POSIX:
            raise AttributeError("module 'signal' has no attribute %r (Windows)" % n)
        return getattr(self._real, n)


@contextlib.contextmanager
def windows(calls):
    """lp.lpc.paths / registry / servers see Windows: IS_WIN True and the nt os/signal modules."""
    import signal as real_signal
    fake = NtOs(os, calls)
    with mock.patch.object(paths, "IS_WIN", True), mock.patch.object(paths, "os", fake), \
            mock.patch.object(registry, "os", fake), mock.patch.object(servers, "os", fake), \
            mock.patch.dict(sys.modules, {"signal": NtSignal(real_signal)}), \
            mock.patch.object(sys, "platform", "win32"):
        yield fake


class MockedNt(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-nt-")
        self.addCleanup(__import__("shutil").rmtree, self.home, True)
        self.env = mock.patch.dict(os.environ, {"LP_HOME": os.path.join(self.home, "lphome")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.calls = []

    # -- lp.lpc.paths
    def test_paths_make_folders_without_chmod(self):
        with windows(self.calls):
            h = paths.home()
            ws = paths.ws_dir("abc123")
            run = paths.run_dir()
        self.assertTrue(os.path.isdir(h) and os.path.isdir(ws) and os.path.isdir(run))
        self.assertEqual(ws, os.path.join(h, "ws", "abc123"))
        self.assertEqual([c for c in self.calls if c[0] == "chmod"], [], "no POSIX modes on Windows")

    # -- registry state files
    def test_registry_write_read_remove(self):
        folder = os.path.join(self.home, "proj")
        os.makedirs(folder)
        with windows(self.calls):
            e = registry.write(folder, "code", {"pid": 4242, "port": 1234})
            self.assertEqual(registry.read(folder, "code")["port"], 1234)
            self.assertEqual(e["folder"], registry.folder_of(folder))
            self.assertEqual(len(registry.entries()), 1)
            registry.remove(folder, "code")
            self.assertIsNone(registry.read(folder, "code"))
        self.assertEqual([c for c in self.calls if c[0] == "chmod"], [])
        self.assertEqual(os.listdir(paths.run_dir()), [], "no .tmp file left behind")

    # -- pid checks: never os.kill(pid, 0) on Windows (0 is CTRL_C_EVENT there)
    def test_pid_alive_uses_the_windows_check(self):
        import lp.util
        with windows(self.calls), mock.patch.object(lp.util, "pid_alive", side_effect=lambda p: p == 77) as w:
            self.assertTrue(registry.pid_alive(77))
            self.assertFalse(registry.pid_alive("78"))
            self.assertFalse(registry.pid_alive(None))
            self.assertFalse(registry.pid_alive(0))
        self.assertEqual(w.call_count, 2)
        self.assertEqual([c for c in self.calls if c[0] == "kill"], [])

    # -- lock files
    def test_lock_excludes_and_breaks_a_dead_holder(self):
        import lp.util
        folder = os.path.join(self.home, "proj")
        os.makedirs(folder)
        with windows(self.calls), mock.patch.object(lp.util, "pid_alive", side_effect=lambda p: int(p) == os.getpid()):
            with registry.Lock(folder, "code", wait=0.3) as lk:
                self.assertTrue(os.path.isfile(lk.path))
                with open(lk.path) as f:
                    self.assertEqual(f.read(), str(os.getpid()))
                with self.assertRaises(TimeoutError):        # held by a live pid (us): the second one waits, then gives up
                    with registry.Lock(folder, "code", wait=0.2):
                        pass
            self.assertFalse(os.path.exists(lk.path))
            with open(lk.path, "w") as f:                    # a lock left by a dead lpc: broken at once
                f.write("999999")
            t0 = time.time()
            with registry.Lock(folder, "code", wait=5):
                pass
            self.assertLess(time.time() - t0, 2)

    def test_lock_waits_out_a_windows_access_denied_create(self):
        # Windows: O_CREAT|O_EXCL on a lock file another process is still deleting fails with EACCES, not EEXIST
        folder = os.path.join(self.home, "proj")
        os.makedirs(folder)
        real_open, n = os.open, [0]

        def flaky_open(path, flags, *a):
            if path.endswith(".lock") and n[0] < 3:
                n[0] += 1
                raise PermissionError(13, "Permission denied")
            return real_open(path, flags, *a)
        with windows(self.calls), mock.patch.object(os, "open", flaky_open):
            with registry.Lock(folder, "code", wait=5) as lk:
                self.assertTrue(os.path.isfile(lk.path))
        self.assertEqual(n[0], 3)
        with mock.patch.object(os, "open", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(PermissionError):         # off Windows EACCES is a real permission problem: at once
                with registry.Lock(folder, "code", wait=5):
                    pass

    def test_lock_release_outlasts_a_reader_holding_the_file(self):
        # Windows: deleting the lock while another lpc reads it (_stale) is a sharing violation. Seen on a CI runner:
        # the release gave up, the file stayed, and four waiters timed out behind a lock nobody held.
        folder = os.path.join(self.home, "proj")
        os.makedirs(folder)
        real_remove, tries = os.remove, []

        def remove(p):
            tries.append(p)
            if len(tries) < 3:
                raise PermissionError(13, "The process cannot access the file because it is being used by another process")
            real_remove(p)
        with windows(self.calls) as fake:
            lk = registry.Lock(folder, "code", wait=5)
            with lk:
                fake.__dict__["remove"] = remove
            self.assertEqual(len(tries), 3)
            self.assertFalse(os.path.exists(lk.path), "the lock file is gone once the reader lets go")
            with registry.Lock(folder, "code", wait=1):      # and the next lpc gets it at once
                pass

    def test_lock_gives_one_holder_across_threads(self):
        import lp.util
        folder = os.path.join(self.home, "proj")
        os.makedirs(folder)
        inside, most, errs = [0], [0], []
        mu = threading.Lock()

        def worker():
            try:
                with registry.Lock(folder, "code", wait=10):
                    with mu:
                        inside[0] += 1
                        most[0] = max(most[0], inside[0])
                    time.sleep(0.02)
                    with mu:
                        inside[0] -= 1
            except Exception as e:     # pragma: no cover - reported below
                errs.append(e)
        with windows(self.calls), mock.patch.object(lp.util, "pid_alive", side_effect=lambda p: True):
            ts = [threading.Thread(target=worker) for _ in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
        self.assertEqual(errs, [])
        self.assertEqual(most[0], 1)

    # -- stopping a server: clean stop first, then TerminateProcess (os.kill SIGTERM); never SIGKILL / waitpid(WNOHANG)
    @unittest.skipUnless(hasattr(registry, "clean_stop"), "registry.clean_stop arrives with lpc/hub (M3)")
    def test_stop_entry_on_windows(self):
        import lp.util
        import signal
        folder = os.path.join(self.home, "proj")
        os.makedirs(folder)
        alive = {"v": True}
        with windows(self.calls), mock.patch.object(lp.util, "pid_alive", side_effect=lambda p: alive["v"]), \
                mock.patch.object(registry, "clean_stop", return_value=False) as cs:
            registry.write(folder, "code", {"pid": 4242, "port": 1})
            e = dict(registry.read(folder, "code"), _file=registry.state_file(folder, "code"))
            self.assertTrue(registry.stop_entry(e, wait=0.1))
            self.assertIsNone(registry.read(folder, "code"))
        cs.assert_called_once()
        self.assertEqual([c for c in self.calls if c[0] == "kill"], [("kill", 4242, signal.SIGTERM)])

    @unittest.skipUnless(hasattr(registry, "clean_stop"), "registry.clean_stop arrives with lpc/hub (M3)")
    def test_clean_stop_needs_no_wnohang(self):
        import lp.util
        with windows(self.calls), mock.patch.object(registry, "_owner_token", return_value="tok"), \
                mock.patch.object(registry, "_http", side_effect=[(200, {"set-cookie": ["s=1; Path=/"]}, b""), (200, {}, b"")]), \
                mock.patch.object(lp.util, "pid_alive", side_effect=[True, False, False]):
            self.assertFalse(hasattr(registry.os, "WNOHANG"))
            self.assertTrue(registry.clean_stop({"pid": 5, "port": 9}, wait=2))

    # -- starting servers
    def test_spawn_uses_creationflags_not_a_new_session(self):
        seen = {}

        class P:
            pid = 1

        def popen(argv, **kw):
            seen.update(kw)
            return P()
        with windows(self.calls), mock.patch("subprocess.Popen", side_effect=popen):
            servers._spawn(["lpws", "serve"], os.path.join(self.home, "x.log"))
        self.assertNotIn("start_new_session", seen)
        self.assertNotIn("preexec_fn", seen)
        self.assertEqual(seen.get("creationflags"), 0x00000008 | 0x00000200)   # DETACHED_PROCESS | NEW_PROCESS_GROUP

    def test_tool_cmd_is_quoted_for_cmd_exe(self):
        with windows(self.calls), mock.patch.object(sys, "executable", r"C:\Program Files\Python312\python.exe"):
            env = servers.server_env()
        self.assertEqual(env["LPC_TOOL_CMD"], r'"C:\Program Files\Python312\python.exe" -m lp.lpc.main tool')

    def test_open_url_uses_startfile(self):
        with windows(self.calls), mock.patch.dict(os.environ, {"LPC_NO_BROWSER": ""}), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("no open/xdg-open on Windows")):
            self.assertTrue(servers.open_url("http://127.0.0.1:1/"))
        self.assertEqual(self.calls, [("startfile", "http://127.0.0.1:1/")])

    def test_pair_link_skips_the_posix_fast_path(self):
        servers.register_kind(servers.Kind("ntk", "lpws", lambda *a: [], lambda b, s: [b, "pair", "--state", s],
                                           "http://127.0.0.1:{port}/pair#token={token}", pair_file=True))
        self.addCleanup(servers.KINDS.pop, "ntk", None)
        r = subprocess.CompletedProcess([], 0, b"tok123\n", b"")
        with windows(self.calls), mock.patch("subprocess.run", return_value=r) as run, \
                mock.patch.object(fast, "pair_into", side_effect=AssertionError("fcntl path on Windows")):
            link = servers.pair_link("ntk", {"port": 5, "bin": "lpws.exe", "state": self.home})
        self.assertEqual(link, "http://127.0.0.1:5/pair#token=tok123")
        run.assert_called_once()

    def test_fast_reuse_steps_aside_on_windows(self):
        with mock.patch.object(sys, "platform", "win32"):
            self.assertIsNone(fast.try_reuse("code", ["code", "."]))


# ------------------------------------------------------------------------------------------------ allowlist keys and writes

class AllowlistTree(unittest.TestCase):
    """audit()/main() on a throwaway repo: keys count repeats, the allowlist is the one under --root, writes need a why."""

    SRC = '''
    import signal
    def session():
        signal.signal(signal.SIGHUP, None)
    '''
    KEY = "lp/lpc/share.py::session::signal-posix::signal.SIGHUP"

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lpc-audit-tree-")
        self.addCleanup(__import__("shutil").rmtree, self.d, True)
        self.write(self.SRC)

    def write(self, src, rel="lp/lpc/share.py"):
        p = os.path.join(self.d, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(textwrap.dedent(src))
        audit._CACHE.clear()

    def allowfile(self):
        return os.path.join(self.d, "scripts", "lpc_posix_allowlist.json")

    def run_main(self, *args):
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = audit.main(["--root", self.d, "--depth", "0"] + list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_write_needs_a_why_and_goes_under_root(self):
        before = os.path.getmtime(audit.ALLOWLIST) if os.path.exists(audit.ALLOWLIST) else None
        rc, _, err = self.run_main("--write-allowlist")
        self.assertEqual(rc, 2)
        self.assertIn("--why", err)
        self.assertFalse(os.path.exists(self.allowfile()))
        rc, _, _ = self.run_main("--write-allowlist", "--why", "restore of a handler set under hasattr")
        self.assertEqual(rc, 0)
        with open(self.allowfile()) as f:
            d = json.load(f)
        self.assertEqual([e["key"] for e in d["entries"]], [self.KEY])
        self.assertEqual(d["entries"][0]["owner"], "M7")
        self.assertEqual(d["entries"][0]["why"], "restore of a handler set under hasattr")
        self.assertEqual(self.run_main()[0], 0)
        after = os.path.getmtime(audit.ALLOWLIST) if os.path.exists(audit.ALLOWLIST) else None
        self.assertEqual(before, after, "the repo's own allowlist must not be touched by a --root run")

    def test_a_second_identical_hit_is_not_covered(self):
        self.assertEqual(self.run_main("--write-allowlist", "--why", "x")[0], 0)
        self.write(self.SRC + "    signal.signal(signal.SIGHUP, None)\n")
        r = audit.audit(self.d, 0)
        self.assertEqual([h["key"] for h in r["failing"]], [self.KEY + "#2"])
        self.assertEqual(self.run_main()[0], 1)

    def test_guarded_repeats_do_not_shift_the_count(self):
        self.write('''
        import signal
        def session():
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, None)
            signal.signal(signal.SIGHUP, None)
        ''')
        r = audit.audit(self.d, 0)
        self.assertEqual([h["key"] for h in r["failing"]], [self.KEY])

    def test_entries_for_absent_files_are_pending_not_stale(self):
        other = "lp/gpurent/session.py::session::signal-posix::signal.SIGHUP"
        gone = "lp/lpc/share.py::gone::signal-posix::signal.SIGHUP"
        os.makedirs(os.path.dirname(self.allowfile()))
        with open(self.allowfile(), "w") as f:
            json.dump({"entries": [{"key": other, "owner": "M5", "why": "x"}, {"key": gone, "owner": "M7", "why": "x"}]}, f)
        r = audit.audit(self.d, 0)
        self.assertEqual(r["pending_allowlist"], [other])
        self.assertEqual(r["stale_allowlist"], [gone])
        self.assertEqual(self.run_main("--write-allowlist", "--why", "y")[0], 0)    # keeps the pending entry, drops gone
        with open(self.allowfile()) as f:
            keys = [e["key"] for e in json.load(f)["entries"]]
        self.assertEqual(sorted(keys), sorted([other, self.KEY]))


if __name__ == "__main__":
    unittest.main()
