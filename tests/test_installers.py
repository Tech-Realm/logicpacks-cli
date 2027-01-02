"""The one-line lpc installers: install/install.sh (macOS, Linux) and install/install.ps1 (Windows).

Static checks always run. The end-to-end runs (real uv download from GitHub, real uv-managed Python, a stand-in
logicpacks wheel from tests/installer_fixture.py) run with LPC_INSTALL_E2E=1:

    LPC_INSTALL_E2E=1 python3 -m unittest tests.test_installers -v

On POSIX they use a throwaway HOME and a minimal PATH (no uv on it, so the pinned download is exercised).
On Windows (CI) they run the script in Windows PowerShell for the runner's own profile (a throwaway VM).
"""
import functools
import http.server
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SH = os.path.join(ROOT, "install", "install.sh")
PS1 = os.path.join(ROOT, "install", "install.ps1")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import installer_fixture  # noqa: E402

E2E = os.environ.get("LPC_INSTALL_E2E") == "1"
MARK = "# lpc (LogicPacks)"


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


class StaticChecks(unittest.TestCase):
    def test_same_pins_in_both_scripts(self):
        sh, ps = read(SH), read(PS1)
        sh_pin = re.search(r'^LPC_VERSION_PIN="([^"]+)"', sh, re.M).group(1)
        ps_pin = re.search(r"^\$LpcVersionPin = '([^']+)'", ps, re.M).group(1)
        self.assertEqual(sh_pin, ps_pin)
        sh_uv = re.search(r'^UV_VERSION="([^"]+)"', sh, re.M).group(1)
        ps_uv = re.search(r"^\$UvVersion = '([^']+)'", ps, re.M).group(1)
        self.assertEqual(sh_uv, ps_uv)

    def test_every_uv_target_has_a_sha256(self):
        sh, ps = read(SH), read(PS1)
        for t in ("aarch64-apple-darwin", "x86_64-apple-darwin", "x86_64-unknown-linux-musl", "aarch64-unknown-linux-musl"):
            self.assertRegex(sh, rf"{t}\) echo [0-9a-f]{{64}} ;;")
        for t in ("x86_64-pc-windows-msvc", "aarch64-pc-windows-msvc"):
            self.assertRegex(ps, rf"'{t}'\s*=\s*'[0-9a-f]{{64}}'")

    def test_scripts_say_the_next_step_and_how_to_undo(self):
        for body in (read(SH), read(PS1)):
            self.assertIn("lpc .", body)
            self.assertIn("update --version", body)
            self.assertNotIn("doctor --fetch", body)   # 1.1.0 shipped that: an option 1.1.0's lpc did not have
            self.assertIn("uv tool install", body)
            self.assertIn("Uninstall", body)
            self.assertNotIn("downloads.logicpacks.io", body)   # the old download host is not a download source

    def test_install_ps1_is_one_scriptblock_for_iex(self):
        ps = read(PS1)
        code = [ln for ln in ps.splitlines() if ln.strip() and not ln.startswith("#")]
        self.assertTrue(code[0].startswith("& {"))
        self.assertEqual(code[-1].strip(), "} @args")

    @unittest.skipIf(os.name == "nt", "POSIX sh")
    def test_install_sh_parses_and_lints(self):
        subprocess.run(["sh", "-n", SH], check=True)
        if shutil.which("shellcheck"):
            subprocess.run(["shellcheck", "-s", "sh", SH], check=True)

    @unittest.skipIf(os.name == "nt", "POSIX sh")
    def test_unknown_option_fails_before_doing_anything(self):
        with tempfile.TemporaryDirectory() as home:
            p = subprocess.run(["sh", SH, "--bogus"], env={"HOME": home, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual(p.returncode, 1)
            self.assertIn("unknown option", p.stderr)
            self.assertEqual(os.listdir(home), [])


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@unittest.skipUnless(E2E and os.name != "nt", "set LPC_INSTALL_E2E=1 (downloads uv and a Python)")
class PosixEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-inst-")
        cls.wheel = installer_fixture.build(os.path.join(cls.tmp, "whl"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_sh(self, home, *args, **env):
        e = {"HOME": home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LPC_SPEC": self.wheel}
        e.update(env)
        return subprocess.run(["sh", SH, *args], env=e, capture_output=True, text=True, timeout=600)

    def test_install_rerun_uninstall(self):
        home = tempfile.mkdtemp(dir=self.tmp)
        p = self.run_sh(home)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("uv checksum OK.", p.stdout)
        self.assertIn("Native parts ready.", p.stdout)
        self.assertIn("Next: cd into your project and run   lpc .", p.stdout)
        lpc = os.path.join(home, ".local", "bin", "lpc")
        self.assertTrue(os.access(lpc, os.X_OK))
        self.assertIn("lpc 9.9.9", subprocess.run([lpc, "--version"], capture_output=True, text=True).stdout)
        rcs = [os.path.join(home, f) for f in (".zshrc", ".bashrc", ".profile") if os.path.exists(os.path.join(home, f))]
        self.assertTrue(rcs)
        # a login shell started from the rc file finds lpc
        out = subprocess.run(["sh", "-c", f". {rcs[-1]}; command -v lpc"], env={"HOME": home, "PATH": "/usr/bin:/bin"},
                             capture_output=True, text=True).stdout.strip()
        self.assertEqual(out, lpc)
        # idempotent: a second run adds no second PATH line and does not download uv again
        p2 = self.run_sh(home)
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertNotIn("Installing uv", p2.stdout)
        for rc in rcs:
            self.assertEqual(read(rc).count(MARK), 1, rc)
        self.assertEqual(read(os.path.join(home, ".logicpacks", "fixture-fetched")).count("fetched"), 2)
        self.assertIn('"method": "install.sh"', read(os.path.join(home, ".logicpacks", "lpc-install.json")))
        # uninstall: tool, PATH lines and our uv go; ~/.logicpacks stays
        p3 = self.run_sh(home, "--uninstall")
        self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
        self.assertFalse(os.path.exists(lpc))
        for rc in rcs:
            self.assertNotIn(MARK, read(rc))
        self.assertFalse(os.path.exists(os.path.join(home, ".logicpacks", "uv")))
        self.assertTrue(os.path.isdir(os.path.join(home, ".logicpacks")))

    def test_warns_when_another_lpc_comes_first(self):
        """The one clash check (install/distros/clash-check.sh, inlined by meta.py): uv's bin folder is already on PATH
        but after a folder holding the CUPS printer tool `lpc`; install.sh says so and names the fix. Without it: quiet."""
        home = tempfile.mkdtemp(dir=self.tmp)
        cups = os.path.join(home, "sbin")
        os.makedirs(cups)
        with open(os.path.join(cups, "lpc"), "w") as f:
            f.write("#!/bin/sh\necho 'lpc: not implemented by the CUPS version of lpc'\n")
        os.chmod(os.path.join(cups, "lpc"), 0o755)
        bin_dir = os.path.join(home, ".local", "bin")
        p = self.run_sh(home, "--no-modify-path", PATH=":".join([cups, bin_dir, "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("runs %s/lpc here, another program with the same name" % cups, p.stderr)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', p.stderr)
        p = self.run_sh(home, "--no-modify-path", PATH=":".join([bin_dir, cups, "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("another program with the same name", p.stderr)

    def test_failed_native_fetch_warns_but_installs(self):
        home = tempfile.mkdtemp(dir=self.tmp)
        p = self.run_sh(home, "--no-modify-path", LPC_FIXTURE_FETCH_FAIL="1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("could not download the native parts now", p.stderr)
        self.assertIn("Add this yourself", p.stdout)
        self.assertFalse(any(os.path.exists(os.path.join(home, f)) for f in (".zshrc", ".bashrc", ".profile")))

    def test_bad_uv_checksum_installs_nothing(self):
        mirror = tempfile.mkdtemp(dir=self.tmp)
        os.makedirs(os.path.join(mirror, "0.14.0"))
        for t in ("aarch64-apple-darwin", "x86_64-apple-darwin", "x86_64-unknown-linux-musl", "aarch64-unknown-linux-musl"):
            with open(os.path.join(mirror, "0.14.0", f"uv-{t}.tar.gz"), "wb") as f:
                f.write(b"not uv")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=mirror))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            home = tempfile.mkdtemp(dir=self.tmp)
            p = self.run_sh(home, LPC_UV_BASE=f"http://127.0.0.1:{srv.server_port}")
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("uv checksum mismatch", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(home, ".logicpacks", "uv")))
        self.assertFalse(os.path.exists(os.path.join(home, ".local", "bin", "lpc")))

    def test_version_without_lpc_is_refused_and_removed(self):
        home = tempfile.mkdtemp(dir=self.tmp)
        p = self.run_sh(home, "--no-fetch", LPC_SPEC="logicpacks==1.0.46")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("has no lpc command", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(home, ".local", "bin", "logicpacks")))


@unittest.skipUnless(E2E and os.name == "nt", "Windows CI with LPC_INSTALL_E2E=1")
class WindowsEndToEnd(unittest.TestCase):
    """Runs install.ps1 the way the site tells people to (Get-Content | iex stands in for irm | iex)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-inst-")
        cls.wheel = installer_fixture.build(os.path.join(cls.tmp, "whl"))

    def ps(self, extra_env=None, shell="powershell"):
        env = dict(os.environ, LPC_SPEC=self.wheel)
        # no uv on PATH, so the pinned uv download (SHA-256 checked) is what gets tested
        env["PATH"] = ";".join(e for e in env.get("PATH", "").split(";") if e and not os.path.exists(os.path.join(e, "uv.exe")))
        env.update(extra_env or {})
        cmd = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", f"Get-Content -Raw '{PS1}' | Invoke-Expression"]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=900)

    def user_path(self):
        out = subprocess.run(["powershell", "-NoProfile", "-Command", "[Environment]::GetEnvironmentVariable('Path','User')"],
                             capture_output=True, text=True).stdout
        return out.strip()

    def test_install_rerun_uninstall(self):
        p = self.ps()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("uv checksum OK.", p.stdout)
        self.assertIn("Native parts ready.", p.stdout)
        self.assertIn("lpc .", p.stdout)
        lpc = os.path.join(os.path.expanduser("~"), ".local", "bin", "lpc.exe")
        self.assertTrue(os.path.exists(lpc), p.stdout)
        self.assertIn("lpc 9.9.9", subprocess.run([lpc, "--version"], capture_output=True, text=True).stdout)
        bin_dir = os.path.dirname(lpc).lower()
        self.assertIn(bin_dir, [e.rstrip("\\").lower() for e in self.user_path().split(";")])
        # PowerShell 7 rerun: idempotent, PATH entry not doubled
        shell = "pwsh" if shutil.which("pwsh") else "powershell"
        p2 = self.ps(shell=shell)
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertNotIn("Installing uv", p2.stdout)
        self.assertEqual([e.rstrip("\\").lower() for e in self.user_path().split(";")].count(bin_dir), 1)
        p3 = self.ps({"LPC_FIXTURE_FETCH_FAIL": "1"})
        self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
        self.assertIn("could not download the native parts now", p3.stdout + p3.stderr)
        p4 = self.ps({"LPC_UNINSTALL": "1"})
        self.assertEqual(p4.returncode, 0, p4.stdout + p4.stderr)
        self.assertFalse(os.path.exists(lpc))
        self.assertNotIn(bin_dir, [e.rstrip("\\").lower() for e in self.user_path().split(";")])


if __name__ == "__main__":
    unittest.main()
