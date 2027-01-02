"""The M17 test kit behaves: fake ssh runs remote commands in the remote root, rsync (real or emulated) pushes / pulls real
files, -N -L forwards a port, the recorder sees every argv and file list."""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gpulink_fakes as gf  # noqa: E402


def ssh(*args, **kw):
    return subprocess.run(json.loads(os.environ["LPC_SSH"]) + list(args), capture_output=True, **kw)


def rsync(*args, **kw):
    return subprocess.run(json.loads(os.environ["LPC_RSYNC"]) + list(args), capture_output=True, text=True, **kw)


OPTS = ["-F", "none", "-i", "/x/id_ed25519", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-p", "22022"]


class Base(unittest.TestCase):
    rsync_mode = None

    def setUp(self):
        self.kit = gf.Kit(rsync=self.rsync_mode)
        self.addCleanup(self.kit.close)


class TestSsh(Base):
    def test_parse_like_openssh(self):
        p = gf.parse_ssh(["-tt", "-p2222", "-oBatchMode=yes", "-i", "k", "-l", "bob", "-N", "-L", "8080:localhost:80",
                          "box.example", "ls", "-la"])
        self.assertEqual((p["host"], p["port"], p["user"]), ("box.example", 2222, "bob"))
        self.assertEqual(p["cmd_words"], ["ls", "-la"])
        self.assertIn("N", p["flags"])
        self.assertEqual(p["o"]["batchmode"], ["yes"])
        p = gf.parse_ssh(["-T", "root@1.2.3.4", "echo hi"])
        self.assertEqual((p["user"], p["host"], p["cmd_words"]), ("root", "1.2.3.4", ["echo hi"]))

    @unittest.skipIf(os.name == "nt", "the fake box is POSIX sh: its pwd is an MSYS path on Windows")
    def test_remote_command_runs_in_remote_root(self):
        r = ssh(*(OPTS + ["root@127.0.0.1", "mkdir -p ~/w && echo hi > ~/w/a.txt && cd ~ && pwd && echo $HOME"]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.read_remote("~/w/a.txt"), "hi\n")
        self.assertEqual(gf.read_remote("w/a.txt"), "hi\n")
        self.assertEqual(gf.read_remote("/root/w/a.txt"), "hi\n")
        out = r.stdout.decode().split()
        self.assertEqual(os.path.realpath(out[0]), os.path.realpath(gf.remote_root()))
        self.assertEqual(gf.remote_files(), ["w/a.txt"])

    def test_words_joined_and_rc(self):
        r = ssh("-T", "root@h", "exit", "7")
        self.assertEqual(r.returncode, 7)
        self.assertEqual(self.kit.recorder.ssh_cmds()[-1], "exit 7")

    def test_local_env_does_not_leak_setenv_does(self):
        os.environ["VAST_API_KEY"] = "leaky"
        r = ssh("-o", "SetEnv=HF_TOKEN=tok123", "root@h", 'echo "[$VAST_API_KEY][$LP_HOME][$HF_TOKEN]"')
        self.assertEqual(r.stdout.decode().strip(), "[][][tok123]")
        self.assertEqual(self.kit.recorder.calls("ssh")[-1]["env_names"], ["HF_TOKEN"])

    def test_stdin_passes_and_tar_members_recorded(self):
        src = gf.make_tree(self.kit.tmp("t"), {"a.py": "1", "d": {"b.txt": "2"}})
        import io
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            t.add(os.path.join(src, "a.py"), "a.py")
            t.add(os.path.join(src, "d", "b.txt"), "d/b.txt")
        r = ssh("root@h", "mkdir -p ~/p && tar -xf - -C ~/p", input=buf.getvalue())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.remote_files("p"), ["a.py", "d/b.txt"])
        self.assertEqual(self.kit.recorder.calls("ssh")[-1]["tar_members"], ["a.py", "d/b.txt"])
        r = ssh("root@h", "cd ~/p && tar -cf - .")
        self.assertIn("./d/b.txt", self.kit.recorder.calls("ssh")[-1]["tar_members"])

    def test_down_and_forced_rc(self):
        os.environ["LPC_FAKE_SSH_DOWN"] = "1"
        self.assertEqual(ssh("root@h", "true").returncode, 255)
        del os.environ["LPC_FAKE_SSH_DOWN"]
        os.environ["LPC_FAKE_SSH_RC_FOR"] = json.dumps({"rsync --version": 127})
        self.assertEqual(ssh("root@h", "rsync --version").returncode, 127)
        self.assertEqual(ssh("root@h", "true").returncode, 0)

    def test_forward_port(self):
        svc = gf.EchoServer()
        self.addCleanup(svc.close)
        lport = gf.free_port()
        p = subprocess.Popen(json.loads(os.environ["LPC_SSH"]) + OPTS + ["-N", "-o", "ExitOnForwardFailure=yes",
                             "-L", "%d:localhost:%d" % (lport, svc.port), "root@127.0.0.1"])
        self.addCleanup(p.kill)
        self.assertTrue(self.kit.recorder.wait_forward(lport))
        self.assertEqual(gf.roundtrip(lport, b"hello"), b"box:hello")
        self.assertEqual(p.poll(), None)       # stays up like ssh -N
        p.terminate()
        p.wait(10)

    def test_forward_background_f_killed_by_kit(self):
        svc = gf.EchoServer()
        self.addCleanup(svc.close)
        lport = gf.free_port()
        r = ssh("-fN", "-L", "%d:127.0.0.1:%d" % (lport, svc.port), "root@h")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.kit.recorder.wait_forward(lport))
        self.assertEqual(gf.roundtrip(lport, b"x"), b"box:x")
        pids = self.kit.recorder.forward_pids()
        self.assertTrue(pids)
        for pid in pids:                        # the Kit's close() does this too
            gf._kill(pid)


class RsyncCases:
    def test_push_files_from_and_read_back(self):
        src = gf.make_tree(self.kit.tmp("proj"), {"a.py": "print(1)", "sub/b.txt": "bee", ".env": "SECRET=1",
                                                  "keys": {"id_ed25519": "k"}})
        lst = os.path.join(self.kit.base, "list0")
        with open(lst, "wb") as f:
            f.write(b"a.py\0sub/b.txt\0")
        e = " ".join(gf.fake_ssh_argv() + ["-p", "22022", "-o", "BatchMode=yes"])
        r = rsync("-a", "-s", "--from0", "--files-from=" + lst, "-e", e, src + "/", "root@127.0.0.1:proj/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.remote_files("proj"), ["a.py", "sub/b.txt"])
        self.assertEqual(gf.read_remote("~/proj/a.py"), "print(1)")
        rec = self.kit.recorder
        self.assertEqual(rec.calls("rsync")[-1]["files_from"], ["a.py", "sub/b.txt"])
        rec.assert_never(self, ".env", "id_ed25519")

    def test_push_tilde_target_and_pull_back(self):
        src = gf.make_tree(self.kit.tmp("p2"), {"x.txt": "1", "d": {"y.txt": "2"}})
        r = rsync("-a", src + "/", "root@h:~/p2/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.remote_files("p2"), ["d/y.txt", "x.txt"])
        gf.write_remote("p2/out/result.bin", b"\x00\x01")
        back = self.kit.tmp("back")
        r = rsync("-a", "root@h:p2/", back + "/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.list_tree(back), ["d/y.txt", "out/result.bin", "x.txt"])

    def test_pull_only_subset(self):
        gf.write_remote("w/keep.txt", "k")
        gf.write_remote("w/.env", "SECRET")
        back = self.kit.tmp("sub")
        lst = os.path.join(self.kit.base, "l")
        with open(lst, "w") as f:
            f.write("keep.txt\n")
        r = rsync("-a", "--files-from", lst, "root@h:w/", back + "/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.list_tree(back), ["keep.txt"])

    def test_files_from_stdin(self):
        src = gf.make_tree(self.kit.tmp("p6"), {"a": "1", "b": "2"})
        r = rsync("-a", "--from0", "--files-from=-", src + "/", "root@h:p6/", input="b\0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.remote_files("p6"), ["b"])
        self.assertEqual(self.kit.recorder.calls("rsync")[-1]["files_from"], ["b"])

    def test_itemize_reports_only_changes(self):
        src = gf.make_tree(self.kit.tmp("p3"), {"a": "1", "b": "2"})
        r = rsync("-a", "--out-format=%n", src + "/", "root@h:p3/")
        self.assertEqual(sorted(x for x in r.stdout.split() if not x.endswith("/")), ["a", "b"])
        t = time.time() + 5
        with open(os.path.join(src, "b"), "w") as f:
            f.write("22")
        os.utime(os.path.join(src, "b"), (t, t))
        r = rsync("-a", "--out-format=%n", src + "/", "root@h:p3/")
        self.assertEqual([x for x in r.stdout.split() if not x.endswith("/")], ["b"])


def _old_rsync_on_path():
    """macOS 15+ ships openrsync as /usr/bin/rsync: no -s/--from0. lpc's own rsync_bin() counts it as missing (tar path)."""
    if not shutil.which("rsync") or os.environ.get("LPC_RSYNC"):
        return False
    from lp.gpurent.link import remote as _rem
    return _rem.rsync_bin() is None


@unittest.skipIf(_old_rsync_on_path(), "the rsync on PATH is too old for lpc (openrsync / 2.x); lpc uses tar then, and "
                                       "TestRsyncEmulated covers these cases")
class TestRsyncAuto(Base, RsyncCases):
    rsync_mode = None

    def test_mode_matches_install(self):
        rsync("-a", self.kit.tmp("e") + "/", "root@h:e/")
        self.assertEqual(self.kit.recorder.calls("rsync")[-1]["mode"], "real" if shutil.which("rsync") else "emulate")


class TestRsyncEmulated(Base, RsyncCases):
    rsync_mode = "emulate"

    def test_delete_and_exclude(self):
        src = gf.make_tree(self.kit.tmp("p4"), {"a": "1", "skip.log": "x", "n": {"c": "3"}})
        gf.write_remote("p4/old.txt", "gone")
        r = rsync("-a", "--delete", "--exclude=*.log", src + "/", "root@h:p4/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.remote_files("p4"), ["a", "n/c"])

    def test_missing_file_rc23(self):
        src = gf.make_tree(self.kit.tmp("p5"), {"a": "1"})
        lst = os.path.join(self.kit.base, "l5")
        with open(lst, "w") as f:
            f.write("a\nnope\n")
        r = rsync("-a", "--files-from=" + lst, src + "/", "root@h:p5/")
        self.assertEqual(r.returncode, 23)
        self.assertEqual(gf.remote_files("p5"), ["a"])


@unittest.skipIf(os.name == "nt", "the fake box rm guard parses POSIX absolute paths; Windows paths in a sh command are not that")
class TestRmGuard(Base):
    def test_refuses_rm_outside_root(self):
        victim = os.path.join(self.kit.base, "local", "victim.txt")
        with open(victim, "w") as f:
            f.write("keep")
        for cmd in ("rm -f %s" % victim, "cd ~ && rm -rf %s/" % os.path.dirname(victim), "true; /bin/rm '%s'" % victim,
                    "rm -rf /", "sudo rm -rf /root/x", "rmdir %s" % os.path.dirname(victim)):
            r = ssh("root@h", cmd)
            self.assertEqual(r.returncode, 126, cmd)
            self.assertIn("refused", r.stderr.decode())
        self.assertTrue(os.path.exists(victim))
        self.assertTrue(self.kit.recorder.calls("ssh")[-1]["refused_rm"])

    def test_allows_rm_inside_root(self):
        gf.write_remote("d/x", "1")
        gf.write_remote("d/y", "1")
        root = gf.remote_root()
        r = ssh("root@h", "rm -f ~/d/x && rm -rf %s/d/y && echo /etc/passwd | cat && ls /" % root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.remote_files(), [])

    def test_allow_env(self):
        extra = self.kit.tmp("scratch")
        os.environ["LPC_FAKE_RM_ALLOW"] = extra
        self.assertEqual(ssh("root@h", "rm -rf %s" % extra).returncode, 0)


@unittest.skipIf(os.name == "nt", "box shims are posix shebang scripts")
class TestBox(unittest.TestCase):
    def setUp(self):
        self.kit = gf.Kit(box=True)
        self.addCleanup(self.kit.close)

    def run_box(self, cmd):
        r = ssh("root@h", cmd)
        return r.returncode, r.stdout.decode().strip()

    def test_path_is_only_the_shims(self):
        self.assertEqual(self.run_box("command -v python3"), (0, os.path.join(self.kit.box_bin, "python3")))
        self.assertEqual(self.run_box("echo $PATH"), (0, self.kit.box_bin))
        os.environ["FAKE_UNAME"] = "Linux aarch64"
        self.assertEqual(self.run_box("uname -s; uname -m"), (0, "Linux\naarch64"))
        self.assertEqual(self.run_box("python3 -c 'import sys; print(sys.version_info)'"), (0, "3.11"))

    def test_venv_pip_pypi_switches(self):
        self.assertEqual(self.run_box("python3 -m venv ~/.lpc-venv")[0], 0)
        self.assertTrue(os.path.exists(gf.remote_path("~/.lpc-venv/bin/python")))
        self.assertEqual(self.run_box("~/.lpc-venv/bin/python -m pip install logicpacks==9.9.9")[0], 1)
        os.environ["FAKE_PYPI"] = "9.9.9"
        self.assertEqual(self.run_box("~/.lpc-venv/bin/python -m pip install logicpacks==9.9.9")[0], 0)
        self.assertEqual(self.run_box("~/.lpc-venv/bin/lpc --version"), (0, "lpc 9.9.9 (binaries x)"))
        self.assertEqual(self.kit.pip_calls(), [{"venv": True, "args": ["logicpacks==9.9.9"]}] * 2)
        os.environ["FAKE_NONET"] = "1"
        self.assertEqual(self.run_box("python3 -c 'import urllib.request; urllib.request.urlopen(1)'")[0], 1)
        self.assertEqual(self.run_box("pip --version")[0], 0)
        os.environ["FAKE_NOPIP"] = "1"
        self.assertEqual(self.run_box("pip --version")[0], 1)
        os.environ["FAKE_NOVENV"] = "1"
        self.assertEqual(self.run_box("python3 -m venv ~/v2")[0], 1)

    def test_no_python3(self):
        os.remove(os.path.join(self.kit.box_bin, "python3"))
        self.assertEqual(self.run_box("command -v python3 || echo nopy"), (0, "nopy"))


class TestKit(Base):
    def test_rec_shape_and_saved(self):
        from lp.gpurent import records, keys
        rec = self.kit.rec(port=2222)
        self.assertTrue(rec["id"].startswith("gpu-"))
        self.assertEqual(rec["conn"], {"host": "127.0.0.1", "port": 2222, "user": "root"})
        self.assertEqual(records.load(rec["id"])["state"], "running")
        self.assertTrue(records.mine(rec))
        r = keys.run(rec["conn"], rec["id"], "echo ok > ~/k.txt")     # the real keys.py path, through the fake ssh
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(gf.read_remote("k.txt"), "ok\n")
        argv = self.kit.recorder.calls("ssh")[-1]["argv"]
        self.assertIn("UserKnownHostsFile=" + keys.known_hosts(rec["id"]), argv)

    def test_env_restored(self):
        k = gf.Kit()
        root = k.remote_root
        self.assertEqual(os.environ["LPC_FAKE_REMOTE_ROOT"], root)
        k.close()
        self.assertEqual(os.environ["LPC_FAKE_REMOTE_ROOT"], self.kit.remote_root)
        self.assertFalse(os.path.exists(root))

    def test_path_escape_refused(self):
        with self.assertRaises(ValueError):
            gf.remote_path("../../etc/passwd")

    @unittest.skipIf(os.name == "nt", "posix shim")
    def test_path_shims(self):
        b = gf.write_path_shims(os.path.join(self.kit.base, "bin"))
        r = subprocess.run([os.path.join(b, "ssh"), "root@h", "echo shim"], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "shim")


if __name__ == "__main__":
    unittest.main()
