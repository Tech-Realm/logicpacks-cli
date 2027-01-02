"""`lpc stop` knows every kind of local server (hub, code, creative, mail, spaces, jupyter), wherever its state lives, and
on Windows ends each one's whole process tree (taskkill /T), not just the pid (e2e-swarm / wine smoke finding: after
`lpc creative .`, `lpc stop --all` left m70.exe running).

Stand-ins (tests/fixtures/lpc/fake_server.py) play each server; their state files go where the real ones write them:
  code, mail   LP_HOME/run/<hash>.json                      lpc's registry
  creative     LP_HOME/creative/<id>/server.json            m70 started by `lpc creative`
  creative,    LP_HOME/hub/ws/<folder>-<hash>/<kind>/server.json   children the hub started ("by": "hub")
  jupyter
  code         LP_HOME/ws/<hash>/server.json                lpws local mode (the hub's code children)
  spaces       LP_HOME/run/spaces-api.json                  the Spaces page server
  hub          LP_HOME/hub/hub.json                         `lpws hub`
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE = os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_server.py")
IS_WIN = sys.platform.startswith("win")
sys.path.insert(0, ROOT)

from lp.lpc import cmd_hub, paths, registry, servers  # noqa: E402
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)   # Windows has no SIGKILL; os.kill(pid, SIGTERM) is TerminateProcess there

ALL_KINDS = {"hub", "code", "creative", "mail", "spaces", "jupyter"}


def _wait_gone(pid, limit=5.0):
    t0 = time.time()
    while registry.pid_alive(pid) and time.time() - t0 < limit:
        try:
            os.waitpid(int(pid), os.WNOHANG)
        except (ChildProcessError, OSError):
            pass
        time.sleep(0.02)
    return not registry.pid_alive(pid)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-stopk-"))
        self.home = os.path.join(self.tmp, "lphome")
        self.user = os.path.join(self.tmp, "user")
        os.makedirs(self.user)
        env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k != "LOGICPACKS_API_KEY"}
        env.update(LP_HOME=self.home, HOME=self.user, LPC_NO_BROWSER="1", LPC_BIN_DIR=os.path.join(self.tmp, "nobin"))
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pids = []
        self.addCleanup(self._reap)
        self.proj = os.path.join(self.tmp, "proj one")
        self.other = os.path.join(self.tmp, "proj two")
        os.makedirs(self.proj)
        os.makedirs(self.other)

    def _reap(self):
        for pid in self.pids:
            try:
                os.kill(int(pid), _SIGKILL)
            except (OSError, ValueError):
                pass

    def fake(self, hub=False, child=False):
        """(pid, port, child pid or None) of a stand-in server started the way lpc leaves servers: its own session, nobody's
        child (so a stop from another process sees it gone at once)."""
        argv = [sys.executable, FAKE, "--detach"] + (["--hub"] if hub else [])
        cf = None
        if child:
            cf = os.path.join(self.tmp, "child-%d" % len(self.pids))
            argv += ["--child", cf]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        pid, port = (int(x) for x in r.stdout.split())
        self.pids.append(pid)
        cpid = None
        if cf:
            t0 = time.time()
            while not os.path.exists(cf) and time.time() - t0 < 5:
                time.sleep(0.01)
            with open(cf) as fh:
                cpid = int(fh.read())
            self.pids.append(cpid)
        return pid, port, cpid

    @staticmethod
    def put(path, obj):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(obj, f)
        return path

    def start_all(self):
        """One stand-in per kind (and where each kind's state really lives). {name: (pid, state file, child pid)}"""
        s = {}
        pid, port, _ = self.fake()
        registry.write(self.proj, "code", {"pid": pid, "port": port, "bin": "lpws", "state": self.tmp})
        s["code"] = (pid, registry.state_file(self.proj, "code"), None)
        pid, port, _ = self.fake()
        mail = paths.sub("mail")
        registry.write(mail, "mail", {"pid": pid, "port": port, "bin": "lpmail", "state": self.tmp})
        s["mail"] = (pid, registry.state_file(mail, "mail"), None)
        pid, port, cpid = self.fake(child=True)                       # m70 + its ffmpeg
        f = self.put(os.path.join(self.home, "creative", "0123456789abcdef", "server.json"),
                     {"pid": pid, "port": port, "url": "http://127.0.0.1:%d/" % port, "root": self.proj})
        s["creative"] = (pid, f, cpid)
        pid, port, _ = self.fake()                                    # Creative Studio the hub started for the other folder
        f = self.put(os.path.join(self.home, "hub", "ws", "proj-two-0badf00d", "creative", "server.json"),
                     {"by": "hub", "pid": pid, "port": port, "server": "creative", "root": "\\\\?\\" + self.other if IS_WIN else self.other})
        s["hub-creative"] = (pid, f, None)
        pid, port, cpid = self.fake(child=True)                       # uv + the jupyter-lab it runs
        f = self.put(os.path.join(self.home, "hub", "ws", "proj-one-0000beef", "jupyter", "server.json"),
                     {"by": "hub", "pid": pid, "port": port, "server": "jupyter", "root": self.proj, "token": "t"})
        s["jupyter"] = (pid, f, cpid)
        pid, port, _ = self.fake()                                    # lpws code server the hub started (lpws's own state)
        f = self.put(os.path.join(self.home, "ws", "a1b2c3d4e5f60718", "server.json"),
                     {"pid": pid, "port": port, "root": self.other, "engine": "lpws", "local": True})
        s["hub-code"] = (pid, f, None)
        pid, port, _ = self.fake()
        self.put(os.path.join(self.home, "run", "spaces-api.json"), {"pid": pid, "port": port, "token": "x"})
        s["spaces"] = (pid, None, None)
        pid, port, _ = self.fake(hub=True)
        f = self.put(os.path.join(self.home, "hub", "hub.json"), {"pid": pid, "port": port})
        s["hub"] = (pid, f, None)
        return s


class TestDiscovery(Base):
    def test_every_kind_is_found(self):
        s = self.start_all()
        found = {(e["kind"], str(e["pid"])) for e in servers.discovered()}
        for name, kind in (("creative", "creative"), ("hub-creative", "creative"), ("jupyter", "jupyter"),
                           ("hub-code", "code"), ("spaces", "spaces")):
            self.assertIn((kind, str(s[name][0])), found, name)
        self.assertEqual(cmd_hub.live_hub()["pid"], s["hub"][0])      # LP_HOME/hub, where lpws hub writes it

    def test_a_reused_pid_is_not_killed(self):
        """A state file whose pid is alive but whose port no longer answers (the server died, the pid was reused) is left."""
        dead = registry.free_port()
        self.put(os.path.join(self.home, "creative", "feedfacefeedface", "server.json"), {"pid": os.getpid(), "port": dead})
        self.put(os.path.join(self.home, "hub", "ws", "x-00000000", "jupyter", "server.json"), {"pid": os.getpid(), "port": dead})
        self.put(os.path.join(self.home, "ws", "0000000000000000", "server.json"), {"pid": os.getpid(), "port": dead})
        self.assertEqual(servers.discovered(), [])
        self.assertEqual(servers.stop(all_=True), [])              # and we are still here

    def test_share_servers_are_left_to_lpc_share(self):
        pid, port, _ = self.fake()
        self.put(os.path.join(self.home, "ws", "share-0011223344556677", "server.json"), {"pid": pid, "port": port})
        self.assertEqual(servers.discovered(), [])

    def test_hub_dirs(self):
        """Only the hub dir lpws itself uses: with LP_HOME set, HOME's hub belongs to another profile."""
        self.assertEqual(paths.hub_dirs(), [os.path.join(self.home, "hub")])
        with mock.patch.dict(os.environ, {"LP_HOME": ""}):
            self.assertEqual(paths.hub_dirs(), [os.path.join(self.user, ".logicpacks", "hub")])

    def test_hub_code_child_gets_a_clean_stop(self):
        """A code server under <hub dir>/ws/*/code/server.json is an lpws: it carries state + bin for lpws's clean stop."""
        pid, port, _ = self.fake()
        kd = os.path.join(self.home, "hub", "ws", "proj-one-00c0ffee", "code")
        self.put(os.path.join(kd, "server.json"), {"by": "hub", "pid": pid, "port": port, "server": "code", "root": self.proj})
        (e,) = servers.discovered()
        self.assertEqual((e["kind"], e["state"]), ("code", kd))
        self.assertIn("bin", e)
        seen = []
        with mock.patch.object(paths, "IS_WIN", True), \
                mock.patch.object(registry, "clean_stop", side_effect=lambda x, w: seen.append(x) or False), \
                mock.patch.object(registry, "kill_tree", side_effect=lambda p, *a, **k: os.kill(int(p), _SIGKILL)):
            e["bin"] = "lpws"
            self.assertTrue(servers.stop_discovered(e))
        self.assertEqual([x["state"] for x in seen], [kd])
        self.assertTrue(_wait_gone(pid))

    def test_ancestors(self):
        a = registry.ancestors()
        self.assertIn(os.getpid(), a)
        if hasattr(os, "getppid"):
            self.assertIn(os.getppid(), a)
        self.assertTrue(registry.holds_me(os.getpid()))
        self.assertFalse(registry.holds_me(2 ** 22 + 4321))

    def test_shown_path(self):
        self.assertEqual(registry.shown_path("\\\\?\\C:\\Users\\a"), "C:\\Users\\a")
        self.assertEqual(registry.shown_path("\\\\?\\UNC\\srv\\share"), "\\\\srv\\share")
        self.assertEqual(registry.shown_path(self.proj), self.proj)
        self.assertIsNone(registry.shown_path(None))

    def test_norm_path_drops_the_windows_verbatim_prefix(self):
        self.assertEqual(registry.norm_path("\\\\?\\" + self.proj), registry.norm_path(self.proj))
        self.assertEqual(registry.norm_path(""), "")


class TestStopAll(Base):
    def _lpc(self, *args):
        env = dict(os.environ, PYTHONPATH=ROOT)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=ROOT, env=env, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        return r.returncode, r.stdout.decode(), r.stderr.decode()

    def test_stop_all_stops_every_kind_for_real(self):
        """The real `lpc stop --all --json`: every kind is in the answer, every process (and the children) is gone, the
        state files that named them are gone."""
        s = self.start_all()
        rc, out, err = self._lpc("stop", "--all", "--json")
        self.assertEqual(rc, 0, err)
        o = json.loads(out)
        self.assertEqual({e["kind"] for e in o["stopped"]}, ALL_KINDS, o)
        self.assertEqual({str(e["pid"]) for e in o["stopped"]}, {str(v[0]) for v in s.values()})
        for name, (pid, f, cpid) in s.items():
            self.assertTrue(_wait_gone(pid), name)
            if f and name != "hub":                  # the real hub removes its own hub.json on SIGTERM (the fake does not)
                self.assertFalse(os.path.exists(f), "%s: %s still there" % (name, f))
        self.assertTrue(_wait_gone(s["jupyter"][2]), "uv's jupyter-lab (same process group) outlived the stop")
        rc, out, _ = self._lpc("stop", "--all", "--json")
        self.assertEqual(json.loads(out)["stopped"], [])

    def test_stop_dir_stops_only_that_folder(self):
        s = self.start_all()
        got = servers.stop(self.proj)
        self.assertEqual(sorted(e["kind"] for e in got), ["code", "creative", "jupyter"])
        for name in ("code", "creative", "jupyter"):
            self.assertTrue(_wait_gone(s[name][0]), name)
        for name in ("mail", "hub-creative", "hub-code", "spaces", "hub"):
            self.assertTrue(registry.pid_alive(s[name][0]), name)
        got = servers.stop(self.other)                              # \\?\ in the hub's root on Windows: same folder
        self.assertEqual(sorted(e["kind"] for e in got), ["code", "creative"])

    def test_kind_filter(self):
        s = self.start_all()
        got = servers.stop(kind="jupyter", all_=True)
        self.assertEqual([(e["kind"], e["pid"]) for e in got], [("jupyter", s["jupyter"][0])])
        rc, out, _ = self._lpc("stop", "--all", "--kind", "creative", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(str(e["pid"]) for e in json.loads(out)["stopped"]),
                         sorted([str(s["creative"][0]), str(s["hub-creative"][0])]))
        self.assertTrue(registry.pid_alive(s["hub"][0]))
        rc, out, _ = self._lpc("stop", "--kind", "nonsense", "--json")
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out)["error"]["code"], "usage")

    def test_windows_every_kind_goes_through_the_tree_kill(self):
        """On Windows each server's process tree ends (kill_tree: taskkill /T), the hub's children before the hub, and
        the hub.json the hub would have removed goes too. IS_WIN is simulated; kill_tree is recorded (then really kills)."""
        s = self.start_all()
        order = []

        def tree(pid, *a, **k):
            order.append(int(pid))
            os.kill(int(pid), _SIGKILL)
            return _wait_gone(pid)
        with mock.patch.object(paths, "IS_WIN", True), mock.patch.object(registry, "kill_tree", side_effect=tree), \
                mock.patch.object(registry, "_owner_token", return_value=None):
            from lp.lpc import cmd_stop
            with mock.patch("sys.stdout"):
                self.assertEqual(cmd_stop.run(["--all"]), 0)
        self.assertEqual(sorted(order), sorted(v[0] for v in s.values()))
        self.assertEqual(order[-1], s["hub"][0])                    # children first, the hub last
        self.assertFalse(os.path.exists(s["hub"][1]))


class TestProfilesAndSelf(Base):
    _lpc = TestStopAll._lpc

    def test_lp_home_never_reaches_the_home_profile(self):
        """LP_HOME=<other> lpc stop --all leaves the HOME profile's hub and the children it started (review finding:
        tests run `stop --all` with LP_HOME=tmp and the real HOME, which killed the real hub's Creative Studio)."""
        upid, uport, _ = self.fake(hub=True)
        self.put(os.path.join(self.user, ".logicpacks", "hub", "hub.json"), {"pid": upid, "port": uport})
        cpid, cport, _ = self.fake()
        cf = self.put(os.path.join(self.user, ".logicpacks", "hub", "ws", "proj-abc-12345678", "creative", "server.json"),
                      {"by": "hub", "pid": cpid, "port": cport, "server": "creative", "root": self.proj})
        mine, mport, _ = self.fake()                                # and one of this profile's, which does go
        self.put(os.path.join(self.home, "hub", "ws", "proj-one-0000beef", "jupyter", "server.json"),
                 {"by": "hub", "pid": mine, "port": mport, "server": "jupyter", "root": self.proj})
        rc, out, err = self._lpc("stop", "--all", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual([(e["kind"], e["pid"]) for e in json.loads(out)["stopped"]], [("jupyter", mine)])
        self.assertTrue(_wait_gone(mine))
        self.assertNotIn(str(upid), {str(e["pid"]) for e in json.loads(out)["stopped"]})
        self.assertNotIn(str(cpid), {str(e["pid"]) for e in json.loads(out)["stopped"]})
        time.sleep(0.2)
        self.assertTrue(registry.pid_alive(upid), "HOME profile's hub was stopped")
        self.assertTrue(registry.pid_alive(cpid), "HOME profile's hub child was stopped")
        self.assertTrue(os.path.exists(cf))
        with mock.patch.dict(os.environ, {"LP_HOME": ""}):           # without LP_HOME that profile is the one
            self.assertEqual(cmd_hub.live_hub()["pid"], upid)
            self.assertEqual([e["pid"] for e in servers.discovered() if e.get("by") == "hub"], [cpid])

    def test_a_server_this_lpc_runs_inside_is_skipped_for_real(self):
        """The real `lpc stop --all --json` run from a 'terminal' of a server (its child): that server is left running and
        reported in `skipped`, the others stop, and lpc finishes with its JSON and exit 0."""
        s = self.start_all()
        _, port, _ = self.fake()
        term = ("import os, subprocess, sys; sys.path.insert(0, %r); from lp.lpc import registry; "
                "registry.write(%r, 'code', {'pid': os.getpid(), 'port': %d, 'bin': 'lpws', 'state': %r}); "
                "sys.exit(subprocess.call([sys.executable, '-m', 'lp.lpc.main', 'stop', '--all', '--json']))"
                % (ROOT, self.other, port, self.tmp))
        env = dict(os.environ, PYTHONPATH=ROOT)
        r = subprocess.run([sys.executable, "-c", term], cwd=ROOT, env=env, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        o = json.loads(r.stdout.decode())
        self.assertEqual([(e["kind"], e["folder"]) for e in o["skipped"]], [("code", self.other)])
        self.assertIn("runs inside", o["skipped"][0]["reason"])
        self.assertEqual({e["kind"] for e in o["stopped"]}, ALL_KINDS)
        for name, (pid, _f, _c) in s.items():
            self.assertTrue(_wait_gone(pid), name)

    def test_held_hub_is_skipped(self):
        pid, port, _ = self.fake(hub=True)
        self.put(os.path.join(self.home, "hub", "hub.json"), {"pid": pid, "port": port})
        skipped = []
        with mock.patch.object(registry, "ancestors", return_value={os.getpid(), pid}):
            self.assertIsNone(cmd_hub.stop_hub(skipped=skipped))
        self.assertEqual([(e["kind"], e["pid"]) for e in skipped], [("hub", pid)])
        self.assertTrue(registry.pid_alive(pid))

    def test_kind_hub_or_spaces_needs_all(self):
        for k in ("hub", "spaces"):
            rc, out, _ = self._lpc("stop", "--kind", k, "--json")
            self.assertEqual(rc, 2, k)
            o = json.loads(out)
            self.assertEqual(o["error"]["code"], "usage")
            self.assertIn("--all", o["error"]["hint"])

    def test_json_folder_has_no_windows_verbatim_prefix(self):
        pid, port, _ = self.fake()
        self.put(os.path.join(self.home, "hub", "ws", "proj-two-0badf00d", "creative", "server.json"),
                 {"by": "hub", "pid": pid, "port": port, "server": "creative", "root": "\\\\?\\" + self.other})
        rc, out, err = self._lpc("stop", self.other, "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual([(e["kind"], e["folder"]) for e in json.loads(out)["stopped"]], [("creative", self.other)])

    def test_windows_kind_hub_drops_its_childrens_stale_files(self):
        """`lpc stop --all --kind hub` on Windows: taskkill /T ends the children with the hub; their server.json go too
        (a live child's stays)."""
        pid, port, _ = self.fake(hub=True)
        self.put(os.path.join(self.home, "hub", "hub.json"), {"pid": pid, "port": port})
        cpid, cport, _ = self.fake()
        dead = self.put(os.path.join(self.home, "hub", "ws", "p-1", "creative", "server.json"),
                        {"by": "hub", "pid": cpid, "port": cport, "server": "creative", "root": self.proj})
        lpid, lport, _ = self.fake()
        alive = self.put(os.path.join(self.home, "hub", "ws", "p-2", "jupyter", "server.json"),
                         {"by": "hub", "pid": lpid, "port": lport, "server": "jupyter", "root": self.other})

        def tree(p, *a, **k):
            for x in (p, cpid):
                os.kill(int(x), _SIGKILL)
                _wait_gone(x)
            return True
        with mock.patch.object(paths, "IS_WIN", True), mock.patch.object(registry, "kill_tree", side_effect=tree):
            self.assertEqual(cmd_hub.stop_hub()["pid"], pid)
        self.assertFalse(os.path.exists(dead))
        self.assertTrue(os.path.exists(alive))
        self.assertFalse(os.path.exists(os.path.join(self.home, "hub", "hub.json")))


class TestKillTree(Base):
    def test_windows_runs_taskkill_tree(self):
        pid, _, _ = self.fake()
        calls = []
        real_kill = os.kill

        def run(argv, **kw):
            calls.append((argv, kw.get("creationflags")))
            real_kill(pid, _SIGKILL)                           # what taskkill does
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        with mock.patch.object(paths, "IS_WIN", True), mock.patch("subprocess.run", side_effect=run), \
                mock.patch.object(registry.os, "kill", wraps=os.kill) as k:
            self.assertTrue(registry.kill_tree(pid, wait=2))
        self.assertEqual(calls, [(["taskkill", "/T", "/F", "/PID", str(pid)], 0x08000000)])
        self.assertEqual([c for c in k.call_args_list if c.args[1] != 0], [])     # no TerminateProcess needed

    def test_windows_falls_back_to_terminate_process(self):
        pid, _, _ = self.fake()
        with mock.patch.object(paths, "IS_WIN", True), \
                mock.patch("subprocess.run", side_effect=OSError("no taskkill")):
            self.assertTrue(registry.kill_tree(pid, wait=0.2))       # os.kill = TerminateProcess on Windows
        self.assertTrue(_wait_gone(pid))

    @unittest.skipIf(IS_WIN, "POSIX signals")
    def test_posix_group_and_plain(self):
        pid, _, cpid = self.fake(child=True)
        self.assertTrue(registry.kill_tree(pid, wait=2, group=True))
        self.assertTrue(_wait_gone(cpid), "group kill left the child")
        # plain (the registry servers, as before): the pid only
        pid, _, cpid = self.fake(child=True)
        self.assertTrue(registry.kill_tree(pid, wait=2))
        self.assertTrue(registry.pid_alive(cpid))
        os.kill(cpid, _SIGKILL)

    def test_gone_already(self):
        self.assertTrue(registry.kill_tree(2 ** 22 + 4321))


if __name__ == "__main__":
    unittest.main()
