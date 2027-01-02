"""The /usr/sbin/lpc (CUPS) name clash (task cups-lpc-clash): lp/lpc/clash.py (what `lpc doctor` calls),
install/distros/common/lpc_clash.py (its CLI) and the POSIX twin install/distros/common/lpc_clash_check.sh (deb/rpm
postinst), run under sh, bash and dash. Every case builds a temp PATH with fakes: a CUPS-like lpc that prints `lpc>` and
reads stdin, a LogicPacks-like lpc, a wrapper that runs the real `python -m lp.lpc.main`, and other programs called lpc.
Nothing reads the machine's real PATH except the last test, which checks the real /usr/sbin/lpc when there is one."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from lp.lpc import clash  # noqa: E402

COMMON = os.path.join(ROOT, "install", "distros", "common")
SH = os.path.join(COMMON, "lpc_clash_check.sh")
PYCLI = os.path.join(COMMON, "lpc_clash.py")
POSIX = os.name != "nt"
SHELLS = [s for s in ("sh", "bash", "dash") if POSIX and shutil.which(s)]

# CUPS lpc: an interactive prompt that reads commands from stdin until EOF or "quit" (what real CUPS lpc does)
FAKE_CUPS = """#!/bin/sh
printf 'lpc> '
while read line; do
  case "$line" in quit|exit) exit 0 ;; *) echo "?Invalid command"; printf 'lpc> ' ;; esac
done
echo
"""
FAKE_OURS = """#!/bin/sh
case "$1" in --version|-V) echo "lpc 1.1.0 (binaries 0.1.0)" ;; *) echo "hub" ;; esac
"""
FAKE_OTHER = """#!/bin/sh
echo "lpc: a different tool, version 3"
"""


def _write_exe(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, 0o755)
    return path


@unittest.skipUnless(POSIX, "the fakes are #!/bin/sh programs; Windows has no CUPS lpc")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-clash-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cups_dir = os.path.join(self.tmp, "usr", "sbin")      # ends in /sbin like the real one
        self.ours_dir = os.path.join(self.tmp, "usr", "bin")
        self.other_dir = os.path.join(self.tmp, "opt", "other")
        self.empty_dir = os.path.join(self.tmp, "empty")
        os.makedirs(self.empty_dir)
        self.cups = _write_exe(os.path.join(self.cups_dir, "lpc"), FAKE_CUPS)
        self.ours = _write_exe(os.path.join(self.ours_dir, "lpc"), FAKE_OURS)
        self.other = _write_exe(os.path.join(self.other_dir, "lpc"), FAKE_OTHER)

    def P(self, *dirs):
        # /bin:/usr/bin of the host stay at the end so the fakes' own #!/bin/sh + commands work; they hold no lpc on
        # Linux CI, and on macOS /usr/sbin (the real CUPS lpc) is not in it
        return os.pathsep.join(list(dirs))

    def py(self, *args, env=None):
        e = dict(os.environ)
        e.pop("LPC_CLASH_USER_PATH", None)
        e.pop("LPC_CLASH_ROOT_PATH", None)
        e.update(env or {})
        r = subprocess.run([sys.executable, PYCLI] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           stdin=subprocess.DEVNULL, env=e, timeout=60)
        return r.returncode, r.stdout.decode(), r.stderr.decode()

    def sh(self, shell, *args, env=None):
        e = dict(os.environ)
        e.pop("LPC_CLASH_USER_PATH", None)
        e.pop("LPC_CLASH_ROOT_PATH", None)
        e.update(env or {})
        r = subprocess.run([shell, SH] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           stdin=subprocess.DEVNULL, env=e, timeout=60)
        return r.returncode, r.stdout.decode(), r.stderr.decode()


class DetectTest(Base):
    def test_cups_first_is_a_clash_with_one_fix_line(self):
        r = clash.detect(self.P(self.cups_dir, self.ours_dir), "")
        self.assertTrue(r["clash"])
        self.assertEqual(r["user"]["first"], self.cups)
        self.assertEqual(r["user"]["first_kind"], "cups")
        self.assertEqual(r["user"]["ours"], self.ours)
        self.assertNotIn("\n", r["message"])
        self.assertIn("alias lpc=%s" % self.ours, r["message"])
        self.assertIn("put %s before %s in PATH" % (self.ours_dir, self.cups_dir), r["message"])
        self.assertIn("logicpacks lpc", r["message"])
        self.assertIn("python -m lp.lpc", r["message"])
        self.assertIn("CUPS", r["message"])

    def test_ours_first_is_ok(self):
        r = clash.detect(self.P(self.ours_dir, self.cups_dir), "")
        self.assertFalse(r["clash"])
        self.assertEqual(r["message"], "lpc: ok, %s is LogicPacks lpc" % self.ours)
        kinds = [h["kind"] for h in r["user"]["found"]]
        self.assertEqual(kinds, ["logicpacks", "cups"])
        self.assertEqual(r["user"]["found"][0]["version"], "lpc 1.1.0 (binaries 0.1.0)")

    def test_debian_root_path_puts_sbin_first(self):
        # the user's PATH is fine, root's (Debian ENV_SUPATH order: sbin before bin) finds CUPS: `sudo lpc` is wrong
        r = clash.detect(self.P(self.ours_dir, self.cups_dir), self.P(self.cups_dir, self.ours_dir))
        self.assertTrue(r["clash"])
        self.assertFalse(r["user"]["clash"])
        self.assertTrue(r["root"]["clash"])
        self.assertIn("root's PATH finds %s first" % self.cups, r["message"])
        self.assertIn("sudo %s" % self.ours, r["message"])

    def test_root_path_without_lpc_at_all_is_not_a_clash(self):
        r = clash.detect(self.P(self.empty_dir), self.P(self.cups_dir))
        self.assertFalse(r["clash"])
        self.assertEqual(r["message"], "lpc: no lpc on PATH; run logicpacks lpc ... or python -m lp.lpc ...")

    def test_only_cups_says_ours_is_missing(self):
        r = clash.detect(self.P(self.cups_dir), "")
        self.assertTrue(r["clash"])
        self.assertIsNone(r["user"]["ours"])
        self.assertIn("LogicPacks lpc is not on your PATH", r["message"])

    def test_other_non_logicpacks_lpc(self):
        r = clash.detect(self.P(self.other_dir, self.ours_dir), "")
        self.assertTrue(r["clash"])
        self.assertEqual(r["user"]["first_kind"], "other")
        self.assertIn("(not LogicPacks)", r["message"])

    def test_no_run_judges_by_path_and_script_text(self):
        wrapper = _write_exe(os.path.join(self.tmp, "w", "lpc"), "#!/bin/sh\nexec python3 -m lp.lpc.main \"$@\"\n")
        r = clash.detect(self.P(self.cups_dir, os.path.dirname(wrapper)), "", run=False)
        self.assertEqual([(h["kind"], h["how"]) for h in r["user"]["found"]], [("cups", "path"), ("logicpacks", "script")])
        self.assertTrue(r["clash"])

    def test_cups_prompt_does_not_hang(self):
        # stdin is closed for `lpc --version`: the prompt loop ends at EOF at once
        h = clash.classify(self.cups, timeout=10)
        self.assertEqual((h["kind"], h["how"]), ("cups", "version"))

    def test_hanging_lpc_times_out(self):
        slow = _write_exe(os.path.join(self.tmp, "slow", "lpc"), "#!/bin/sh\nexec sleep 30\n")
        h = clash.classify(slow, timeout=0.5)
        self.assertEqual(h["kind"], "other")

    def test_same_file_twice_on_path_counted_once(self):
        link_dir = os.path.join(self.tmp, "link")
        os.makedirs(link_dir)
        os.symlink(self.ours, os.path.join(link_dir, "lpc"))
        self.assertEqual(clash.find_all(self.P(link_dir, self.ours_dir, self.ours_dir)), [os.path.join(link_dir, "lpc")])

    def test_non_executable_and_dirs_are_skipped(self):
        d = os.path.join(self.tmp, "noexec")
        os.makedirs(os.path.join(d, "lpc-dir"))
        with open(os.path.join(d, "lpc"), "w") as f:
            f.write(FAKE_CUPS)
        os.makedirs(os.path.join(self.tmp, "isdir", "lpc"))
        self.assertEqual(clash.find_all(self.P(d, os.path.join(self.tmp, "isdir"), self.ours_dir)), [self.ours])

    def test_default_paths_env_overrides(self):
        u, r = clash.default_paths({"PATH": "/a", "LPC_CLASH_USER_PATH": "/u", "LPC_CLASH_ROOT_PATH": "/r"})
        self.assertEqual((u, r), ("/u", "/r"))
        if os.geteuid() != 0:
            u, r = clash.default_paths({"PATH": "/a"})
            self.assertEqual(u, "/a")
            self.assertTrue(r)       # login.defs ENV_SUPATH or the built-in default


class CliTest(Base):
    def test_json_shape_and_exit_codes(self):
        env = {"LPC_CLASH_USER_PATH": self.P(self.cups_dir, self.ours_dir), "LPC_CLASH_ROOT_PATH": ""}
        code, out, _ = self.py("--json", env=env)
        self.assertEqual(code, 0)              # postinst use: always 0
        self.assertEqual(out.count("\n"), 1)
        d = json.loads(out)
        self.assertEqual(sorted(d), ["clash", "exit_code", "message", "ok", "root", "user"])
        self.assertEqual(sorted(d["user"]), ["clash", "first", "first_kind", "found", "ours"])
        self.assertEqual(sorted(d["user"]["found"][0]), ["how", "kind", "path", "version"])
        self.assertTrue(d["ok"] and d["clash"])
        self.assertIsNone(d["root"])
        code, out, _ = self.py("--json", "--strict", env=env)
        self.assertEqual((code, json.loads(out)["exit_code"]), (11, 11))
        code, out, _ = self.py("--strict", "--path", self.P(self.ours_dir, self.cups_dir), "--root-path", "")
        self.assertEqual(code, 0)
        self.assertEqual(out, "lpc: ok, %s is LogicPacks lpc\n" % self.ours)

    def test_bad_flag_is_exit_2(self):
        self.assertEqual(self.py("--bogus")[0], 2)
        self.assertEqual(self.py("--path")[0], 2)
        for s in SHELLS:
            self.assertEqual(self.sh(s, "--bogus")[0], 2, s)
            self.assertEqual(self.sh(s, "--root-path")[0], 2, s)

    def test_real_lpc_through_a_wrapper(self):
        # the real command, behind a wrapper whose text does not name lp.lpc: detected by its real --version output
        # the source goes in through a neutral symlink: the checkout's own path may contain "logicpacks" (CI:
        # the runner checks out into a folder named logicpacks-cli), and a wrapper naming it would be classified by its text instead
        src = os.path.join(self.tmp, "src")
        os.symlink(ROOT, src)
        code = "import runpy, sys; sys.path.insert(0, %r); runpy.run_module('lp.' + 'lpc.main', run_name='__main__')" % src
        w = _write_exe(os.path.join(self.tmp, "real", "lpc"), "#!/bin/sh\nexec %s -c \"%s\" \"$@\"\n" % (sys.executable, code))
        h = clash.classify(w, timeout=60)
        self.assertEqual((h["kind"], h["how"]), ("logicpacks", "version"), h)
        r = clash.detect(self.P(self.cups_dir, os.path.dirname(w)), "", timeout=60)
        self.assertTrue(r["clash"])
        self.assertEqual(r["user"]["ours"], w)
        for s in SHELLS:
            code_, out, _ = self.sh(s, "--json", "--path", self.P(self.cups_dir, os.path.dirname(w)), "--root-path", "")
            d = json.loads(out)
            self.assertEqual((code_, d["user"]["ours"], d["message"]), (0, w, r["message"]), s)

    def test_always_available_forms_work(self):
        env = dict(os.environ, PYTHONPATH=ROOT)
        r = subprocess.run([sys.executable, "-m", "lp.lpc", "--version"], stdout=subprocess.PIPE, env=env,
                           stdin=subprocess.DEVNULL, timeout=60, cwd=self.tmp)
        self.assertEqual(r.returncode, 0)
        self.assertRegex(r.stdout.decode().strip(), clash.OUR_VERSION)
        r = subprocess.run([sys.executable, "-m", "lp", "lpc", "--json", "--version"], stdout=subprocess.PIPE, env=env,
                           stdin=subprocess.DEVNULL, timeout=60, cwd=self.tmp)    # = `logicpacks lpc ...`
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("version", json.loads(r.stdout.decode()))


@unittest.skipUnless(SHELLS, "needs a POSIX shell")
class ShellParityTest(Base):
    """lpc_clash_check.sh under sh, bash and dash gives the same answer and message as lp/lpc/clash.py."""

    def scenarios(self):
        c, o, x, e = self.cups_dir, self.ours_dir, self.other_dir, self.empty_dir
        return {
            "cups_first": (self.P(c, o), ""),
            "ours_first": (self.P(o, c), ""),
            "debian_root": (self.P(o, c), self.P(c, o)),
            "only_cups": (self.P(c), ""),
            "other_first": (self.P(x, o), ""),
            "nothing": (self.P(e), self.P(e, self.tmp)),
            "root_only_cups_no_ours": (self.P(e), self.P(c)),
        }

    @staticmethod
    def _core(d):
        def sc(s):
            if s is None:
                return None
            return {**{k: s[k] for k in ("clash", "first", "first_kind", "ours")}, **{
                "found": [(h["path"], h["kind"], h["how"]) for h in s["found"]]}}
        return {"clash": d["clash"], "message": d["message"], "exit_code": d["exit_code"], "user": sc(d["user"]),
                "root": sc(d["root"])}

    def test_parity_all_shells(self):
        for name, (up, rp) in self.scenarios().items():
            want = clash.detect(up, rp)
            for strict in (False, True):
                want_code = 11 if (strict and want["clash"]) else 0
                want_d = dict(want, exit_code=want_code)
                args = ["--json", "--path", up, "--root-path", rp] + (["--strict"] if strict else [])
                for s in SHELLS:
                    code, out, err = self.sh(s, *args)
                    self.assertEqual(code, want_code, (name, s, strict, err))
                    d = json.loads(out)
                    self.assertEqual(self._core(d), self._core(want_d), (name, s))
                    code, out, _ = self.sh(s, *args[1:])     # plain text: exactly the one line
                    self.assertEqual(out, want["message"] + "\n", (name, s))

    def test_env_overrides_and_no_run(self):
        env = {"LPC_CLASH_USER_PATH": self.P(self.cups_dir, self.ours_dir), "LPC_CLASH_ROOT_PATH": ""}
        for s in SHELLS:
            code, out, _ = self.sh(s, "--json", "--no-run", env=env)
            d = json.loads(out)
            self.assertEqual(code, 0)
            self.assertEqual([(h["kind"], h["how"]) for h in d["user"]["found"]], [("cups", "path"), ("other", "unknown")], s)

    def test_strange_path_chars_stay_valid_json(self):
        d = os.path.join(self.tmp, 'we"ird\\ dir *')
        _write_exe(os.path.join(d, "lpc"), FAKE_CUPS)
        for s in SHELLS:
            code, out, _ = self.sh(s, "--json", "--strict", "--path", self.P(d, self.ours_dir), "--root-path", "")
            j = json.loads(out)
            self.assertEqual((code, j["user"]["first"]), (11, os.path.join(d, "lpc")), s)

    def test_postinst_style_run_never_fails(self):
        # what a deb/rpm postinst does: `sh lpc_clash_check.sh || true` is not even needed, it exits 0
        for s in SHELLS:
            code, out, _ = self.sh(s, env={"LPC_CLASH_USER_PATH": self.P(self.cups_dir), "LPC_CLASH_ROOT_PATH": self.P(self.cups_dir, self.ours_dir)})
            self.assertEqual(code, 0, s)
            self.assertEqual(out.count("\n"), 1)


@unittest.skipUnless(POSIX and os.path.exists("/usr/sbin/lpc"), "no real CUPS lpc on this machine")
class RealCupsTest(unittest.TestCase):
    def test_real_usr_sbin_lpc_is_cups(self):
        h = clash.classify("/usr/sbin/lpc", timeout=10)
        self.assertEqual(h["kind"], "cups", h)
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-clash-real-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        ours = _write_exe(os.path.join(tmp, "bin", "lpc"), FAKE_OURS)
        r = clash.detect("/usr/sbin" + os.pathsep + os.path.dirname(ours), "")
        self.assertTrue(r["clash"])
        self.assertIn("alias lpc=%s" % ours, r["message"])
        for s in SHELLS:
            out = subprocess.run([s, SH, "--json", "--path", "/usr/sbin" + os.pathsep + os.path.dirname(ours),
                                  "--root-path", ""], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=60).stdout
            self.assertEqual(json.loads(out)["message"], r["message"], s)


if __name__ == "__main__":
    unittest.main()
