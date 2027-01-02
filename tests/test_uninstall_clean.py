"""install/distros/uninstall/uninstall.sh and uninstall.ps1: remove lpc, keep the user's data unless --purge.

Every run uses a throwaway HOME tree and a PATH with stand-in lpc / uv / pipx / brew that only log their arguments,
then checks exactly which paths were removed and which were kept. The .ps1 runs under pwsh when it is installed
(it is written to run on Linux/macOS pwsh too); otherwise only its static checks run.

    python3 -m unittest tests.test_uninstall_clean -v
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIR = os.path.join(ROOT, "install", "distros", "uninstall")
SH = os.path.join(DIR, "uninstall.sh")
PS1 = os.path.join(DIR, "uninstall.ps1")
sys.path.insert(0, ROOT)
from lp import uninstall as lp_uninstall  # noqa: E402  (read only: its PROGRAM / DATA lists)

MARK = "# lpc (LogicPacks)"
BASH = shutil.which("bash")
PWSH = shutil.which("pwsh")
IS_WIN = sys.platform.startswith("win")

# what a used lpc + lp install leaves in ~/.logicpacks
PROGRAM_ITEMS = {"bin/lpws-1.1.1/lpws": "x", "bin/cloudflared": "x", "shim-bin/lp": "x", "pyshim/python": "x",
                 "uv/uv": "#!/bin/sh\n", "ca/ca.pem": "x", "keyd.json": "{}", "keyd.log": "log", "mcp.log": "log",
                 "run/abc.json": "{}", "cache/notes-index.sqlite": "x", "open-with-lpc": "/x/lpc",
                 "tmp/t": "x", "lpc-install.json": "{}", "lpc-offered": "", "lpc-path-added.txt": "C:\\x"}
# user data, including what lpws keeps per workspace (ws/<hash>: chats, checkpoints, attachments, keys, activity,
# shares) and the hub (settings, recents, sessions): a plain uninstall must leave every byte of it
DATA_ITEMS = {"vault.bin": "secret-vault", "keys.json": "{}", "identity.bin": "id", "config.json": "{}",
              "ledgers/main.jsonl": "{}", "spaces/notes/hello.md": "# hi", "machines/m.json": "{}",
              "mail/a.json": "{}", "share/abc.json": "{}", "remote.json": "{}", "runs/r.json": "{}",
              "machine-data/x": "x",
              "ws/abc/chats/c1.json": "chat history", "ws/abc/cp/1.tar": "checkpoint", "ws/abc/att/a.png": "att",
              "ws/abc/keys/env": "OPENAI_API_KEY=ws-secret", "ws/abc/keys/owner.env": "o", "ws/abc/activity.jsonl": "{}",
              "ws/abc/deploys.json": "[]", "ws/abc/access.json": "{}", "ws/abc/server.json": "{}", "ws/share-k1": "{}",
              "ws/ai.json": "{}", "hub/settings.json": "{}", "hub/recents.json": "[]", "hub/sessions/s1.json": "{}",
              "hub/gpu/g.json": "{}", "..odd-name": "x"}
PROGRAM_TOP = sorted({k.split("/")[0] for k in PROGRAM_ITEMS})
DATA_TOP = sorted({k.split("/")[0] for k in DATA_ITEMS})

FAKE_UV_ONLY = """#!/bin/sh
echo "uv $*" >> "%(log)s"
[ "$*" = "tool list" ] && echo "logicpacks v1.1.1"
exit 0
"""
FAKE = """#!/bin/sh
echo "%(name)s $*" >> "%(log)s"
case "%(name)s $*" in
  "uv tool list") echo "logicpacks v1.1.1"; echo "- lpc"; echo "- logicpacks" ;;
  "pipx list --short") echo "logicpacks 1.1.0" ;;
  "brew list --formula lpc") exit 0 ;;
  "brew list --formula logicpacks") exit 1 ;;
  "brew list --cask logicpacks") exit 1 ;;
  "lpc stop --all --json") echo '{"stopped": []}' ;;
  "logicpacks uninstall --yes") rm -rf "$LP_HOME/bin" "$LP_HOME/uv" ;;   # what lp deletes itself (its PROGRAM)
esac
exit 0
"""
# Windows: pwsh only runs real programs, so each stand-in is a small console .exe (the launcher pip puts in front of
# console scripts) running the same logic in Python; macOS/Linux keep the sh stand-ins above
FAKE_PY = """#!python
import os, shutil, sys
NAME, LOG, UV_ONLY = @ARGS@
a = NAME + " " + " ".join(sys.argv[1:])
with open(LOG, "a") as f:
    f.write(a + "\\n")
out = {"uv tool list": ["logicpacks v1.1.1"] + ([] if UV_ONLY else ["- lpc", "- logicpacks"])}
if not UV_ONLY:
    out["pipx list --short"] = ["logicpacks 1.1.0"]
    out["lpc stop --all --json"] = ['{"stopped": []}']
if a in out:
    print("\\n".join(out[a]))
if a == "logicpacks uninstall --yes" and not UV_ONLY:   # what lp deletes itself (its PROGRAM)
    for n in ("bin", "uv"):
        shutil.rmtree(os.path.join(os.environ["LP_HOME"], n), ignore_errors=True)
rc = {"brew list --formula logicpacks": 1, "brew list --cask logicpacks": 1}
sys.exit(0 if UV_ONLY else rc.get(a, 0))
"""


def put_fake(path, name, log, uv_only=False):
    """Write the stand-in for `name` at path (path + ".exe" on Windows); returns the file written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not IS_WIN:
        with open(path, "w", encoding="utf-8") as f:
            f.write((FAKE_UV_ONLY if uv_only else FAKE) % {"name": name, "log": log})
        os.chmod(path, 0o755)
        return path
    try:
        from pip._vendor.distlib.scripts import ScriptMaker
    except ImportError:
        raise unittest.SkipTest("Windows stand-in tools need pip's launcher (pip._vendor.distlib)")
    src = tempfile.mkdtemp(prefix="lpc-uninst-fake-")
    try:
        with open(os.path.join(src, os.path.basename(path)), "w", encoding="utf-8") as f:
            f.write(FAKE_PY.replace("@ARGS@", repr((name, log, uv_only))))
        m = ScriptMaker(src, os.path.dirname(path), add_launchers=True)
        m.executable = sys.executable
        m.make(os.path.basename(path))
    finally:
        shutil.rmtree(src, True)
    return path + ".exe"


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def sh_names():
    body = read(SH)
    return re.search(r'^REMOVE_NAMES="([^"]+)"', body, re.M).group(1).split()


def ps1_names():
    body = read(PS1)
    return re.findall(r"'([^']+)'", re.search(r"^\$RemoveNames = @\(([^)]*)\)", body, re.M).group(1))


class Lists(unittest.TestCase):
    def test_both_scripts_remove_the_same_names(self):
        self.assertEqual(sh_names(), ps1_names())

    def test_covers_lp_uninstall_program_and_never_data(self):
        names = set(sh_names())
        self.assertLessEqual(set(lp_uninstall.PROGRAM), names)
        self.assertFalse(names & set(lp_uninstall.DATA), "a user-data name is in the default remove list")
        for keep in ("vault.bin", "keys.json", "spaces", "ledgers", "mail", "share", "config.json", "identity.bin", "ws", "hub"):
            self.assertNotIn(keep, names)

    def test_fixture_matches_the_lists(self):
        self.assertLessEqual(set(PROGRAM_TOP), set(sh_names()))
        self.assertFalse(set(DATA_TOP) & set(sh_names()))


class Static(unittest.TestCase):
    def test_sh_is_strict_and_rm_is_guarded(self):
        body = read(SH)
        self.assertIn("set -euo pipefail", body)
        self.assertTrue(body.startswith("#!/usr/bin/env bash"))
        for ln in body.splitlines():
            if re.search(r"\brm -", ln) and not ln.lstrip().startswith("#"):
                self.assertIn(" -- ", ln, ln)
        self.assertNotRegex(body, r"rm -rf [^\n]*\*")       # never a wildcard delete

    def test_ps1_is_strict_and_uses_literal_paths(self):
        body = read(PS1)
        self.assertIn("$ErrorActionPreference = 'Stop'", body)
        self.assertIn("Set-StrictMode", body)
        for ln in body.splitlines():
            if "Remove-Item" in ln and not ln.lstrip().startswith("#"):
                self.assertIn("-LiteralPath", ln, ln)
                self.assertNotIn("-Recurse", ln, "Remove-Item -Recurse follows junctions in Windows PowerShell 5.1: " + ln)
        self.assertIn("function Remove-Tree", body)
        self.assertNotRegex(body, r"\[CmdletBinding|\[Parameter\(", "an advanced script rejects -Force with exit 1, not 2")

    @unittest.skipUnless(BASH, "bash missing")
    def test_sh_parses(self):
        self.assertEqual(subprocess.run([BASH, "-n", SH]).returncode, 0)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck missing")
    def test_shellcheck(self):
        r = subprocess.run(["shellcheck", "-S", "error", SH], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)


class Tree:
    """A throwaway HOME with a used ~/.logicpacks, rc files, things outside, and stand-in tools on PATH."""

    def __init__(self, lp_home_elsewhere=False):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-uninst-"))
        self.home = os.path.join(self.tmp, "home")
        self.lpd = os.path.join(self.tmp, "custom-lp") if lp_home_elsewhere else os.path.join(self.home, ".logicpacks")
        self.outside = os.path.join(self.tmp, "outside")
        self.fakebin = os.path.join(self.tmp, "fakebin")
        self.log = os.path.join(self.tmp, "calls.log")
        for rel, body in list(PROGRAM_ITEMS.items()) + list(DATA_ITEMS.items()):
            self.write(os.path.join(self.lpd, rel), body)
        os.chmod(os.path.join(self.lpd, "uv", "uv"), 0o755)
        self.write(os.path.join(self.outside, "precious.txt"), "keep me")
        if not IS_WIN:   # links that point outside (in bin/ and in the data): only the links may go
            os.symlink(self.outside, os.path.join(self.lpd, "bin", "link-out"))
            os.symlink(self.outside, os.path.join(self.lpd, "spaces", "link-out"))
        self.write(os.path.join(self.home, "project", "main.py"), "print(1)")
        self.write(os.path.join(self.home, ".zshrc"), 'alias ll="ls -l"\nexport PATH="$HOME/.local/bin:$PATH"  %s\nexport EDITOR=vim\n' % MARK)
        self.write(os.path.join(self.home, ".bashrc"), "export EDITOR=vim\n")
        self.write(os.path.join(self.home, ".config", "fish", "conf.d", "lpc.fish"), "fish_add_path ~/.local/bin  %s\n" % MARK)
        self.home_lp = os.path.join(self.home, ".logicpacks")
        if lp_home_elsewhere:   # install.sh always writes to ~/.logicpacks; another lp home may live there too
            for rel, body in (("hub/settings.json", "{}"), ("vault.bin", "other"), ("uv/.installed-by-lpc", ""),
                              ("lpc-install.json", "{}"), ("lpc-path-added.txt", "x"), ("bin/lpws", "x")):
                self.write(os.path.join(self.home_lp, rel), body)
            put_fake(os.path.join(self.home_lp, "uv", "uv"), "uv", self.log, uv_only=True)
        # keyd login services: this LP_HOME's (plain names for ~/.logicpacks, sha256-tagged otherwise) and another home's
        tag = "" if not lp_home_elsewhere else "." + hashlib.sha256(self.lpd.encode()).hexdigest()[:10]
        self.plist = os.path.join(self.home, "Library", "LaunchAgents", "io.logicpacks.keyd%s.plist" % tag)
        self.unit = os.path.join(self.home, ".config", "systemd", "user", "lp-keyd%s.service" % tag.replace(".", "-"))
        self.write(self.plist, "<plist/>")
        self.write(self.unit, "[Service]\n")
        self.other_unit = os.path.join(self.home, ".config", "systemd", "user", "lp-keyd-0123456789.service")
        self.write(self.other_unit, "[Service]\n")
        # OS integrations, and look-alikes that are not ours
        share = os.path.join(self.home, ".local", "share")
        self.integrations = [os.path.join(share, "applications", "logicpacks.desktop"),
                             os.path.join(share, "nautilus", "scripts", "Open with LogicPacks"),
                             os.path.join(share, "kio", "servicemenus", "logicpacks-open.desktop"),
                             os.path.join(self.home, "Library", "Services", "Open with LogicPacks.workflow"),
                             os.path.join(self.home, "Applications", "LogicPacks.app")]
        for p in self.integrations[:3]:
            self.write(p, "[Desktop Entry]\nName=Open with LogicPacks\nExec=/home/x/.local/bin/lpc %f\n")
        self.write(os.path.join(self.integrations[3], "Contents", "document.wflow"), "x")
        self.write(os.path.join(self.integrations[4], "Contents", "Info.plist"),
                   "<plist><dict><key>CFBundleIdentifier</key>\n<string>io.logicpacks.app</string></dict></plist>")
        self.not_ours = [os.path.join(share, "applications", "other.desktop"),
                         os.path.join(self.home, "Applications", "Other.app", "Contents", "Info.plist")]
        for p in self.not_ours:
            self.write(p, "x")
        self.write(os.path.join(self.home, ".cursor", "mcp.json"), '{"mcpServers": {"logicpacks": {"command": "lp"}}}')
        os.makedirs(self.fakebin)
        for name in ("lpc", "logicpacks", "uv", "pipx", "brew"):
            put_fake(os.path.join(self.fakebin, name), name, self.log)

    @staticmethod
    def write(p, body):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)

    def tool(self, name):
        """The stand-in for `name` in fakebin (a .exe on Windows)."""
        return os.path.join(self.fakebin, name + (".exe" if IS_WIN else ""))

    def env(self, **kw):
        e = {"PATH": self.fakebin + os.pathsep + "/usr/bin:/bin", "HOME": self.home, "LANG": "C", "TMPDIR": self.tmp,
             "LPC_UNINSTALL_NO_SYSTEM": "1"}   # never launchctl / systemctl / osascript or the real /Applications
        if IS_WIN:   # uninstall.ps1 reads USERPROFILE there; Python (the stand-ins) needs SYSTEMROOT to start
            e.update({k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT") if k in os.environ})
            e.update(USERPROFILE=self.home, TEMP=self.tmp, TMP=self.tmp)
        if self.lpd != os.path.join(self.home, ".logicpacks"):
            e["LP_HOME"] = self.lpd
        e.update(kw)
        return {k: v for k, v in e.items() if v is not None}

    def calls(self):
        return read(self.log).splitlines() if os.path.exists(self.log) else []

    def snapshot(self):
        out = []
        # Windows: pwsh keeps its startup cache in %USERPROFILE%\AppData\Local (the known folder expands USERPROFILE, which
        # is the test HOME here); the uninstaller never touches AppData, so that folder is not part of the picture
        skip = os.path.join(self.home, "AppData") if IS_WIN else None
        for d, dirs, files in os.walk(self.tmp):
            if skip and d == self.home:
                dirs[:] = [n for n in dirs if os.path.join(d, n) != skip]
            for n in dirs + files:
                p = os.path.join(d, n)
                if not p.startswith(self.fakebin) and p != self.log and not n.startswith("lpc-uninst-pwsh"):
                    out.append(os.path.relpath(p, self.tmp))
        return sorted(out)

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Runner:
    """Shared end-to-end checks; subclasses say how to call the script."""
    flag = {"purge": "--purge", "yes": "--yes", "json": "--json", "dry": "--dry-run"}

    def run_script(self, t, args, **env):
        raise NotImplementedError

    def setUp(self):
        self.t = Tree()
        self.addCleanup(self.t.cleanup)

    def jrun(self, t, *args, **env):
        r = self.run_script(t, [self.flag[a] for a in args] + [self.flag["json"]], **env)
        return r, json.loads(r.stdout.strip().splitlines()[-1])

    @staticmethod
    def under(t, paths):
        return sorted(p for p in paths if p.startswith(t.lpd + os.sep))

    def assert_data_kept(self, t):
        for rel, body in DATA_ITEMS.items():
            with open(os.path.join(t.lpd, rel), encoding="utf-8") as f:
                self.assertEqual(f.read(), body, rel)

    def assert_outside_kept(self, t):
        with open(os.path.join(t.outside, "precious.txt")) as f:
            self.assertEqual(f.read(), "keep me")
        self.assertTrue(os.path.isfile(os.path.join(t.home, "project", "main.py")))

    def test_default_removes_exactly_the_program_parts(self):
        t = self.t
        r, j = self.jrun(t)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(j["ok"])
        self.assertFalse(j["purge"])
        self.assertEqual(self.under(t, j["removed"]), sorted(os.path.join(t.lpd, n) for n in PROGRAM_TOP))
        self.assertEqual(sorted(j["kept"]), sorted(os.path.join(t.lpd, n) for n in DATA_TOP))
        self.assertEqual(sorted(os.listdir(t.lpd)), DATA_TOP)
        self.assert_data_kept(t)
        self.assert_outside_kept(t)
        self.assertEqual(j["tool_removed"], ["uv", "pipx"])
        self.assertEqual(j["errors"], [])
        self.assertEqual(j["lp_cleanup"], "done (logicpacks uninstall --yes)")
        self.assertIn("remove the logicpacks MCP entry from " + os.path.join(t.home, ".cursor", "mcp.json"), j["hints"])
        self.assertIn("path_cleaned", j)
        calls = t.calls()
        self.assertIn("logicpacks uninstall --yes", calls)
        self.assertLess(calls.index("logicpacks uninstall --yes"), calls.index("uv tool uninstall logicpacks"))
        self.assertIn("lpc stop --all --json", calls)
        self.assertIn("uv tool uninstall logicpacks", calls)
        self.assertIn("pipx uninstall logicpacks", calls)
        self.assertLess(calls.index("lpc stop --all --json"), calls.index("uv tool uninstall logicpacks"))
        self.assertNotIn("secret-vault", r.stdout + r.stderr)
        self.assertNotIn("ws-secret", r.stdout + r.stderr)
        return j

    def test_plain_output_and_exit_code(self):
        r = self.run_script(self.t, [])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("kept", r.stdout)
        self.assertIn(os.path.join(self.t.lpd, "spaces"), r.stdout)
        self.assertIn("deleted " + os.path.join(self.t.lpd, "bin"), r.stdout)

    def test_purge_without_confirm_changes_nothing(self):
        before = self.t.snapshot()
        r, j = self.jrun(self.t, "purge")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(j["error"], "confirm")
        self.assertEqual(self.t.snapshot(), before)
        self.assertEqual(self.t.calls(), [])

    def test_purge_yes_deletes_the_whole_folder_only(self):
        t = self.t
        r, j = self.jrun(t, "purge", "yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(j["purge"])
        self.assertFalse(os.path.exists(t.lpd))
        self.assertIn(t.lpd, j["removed"])
        self.assertEqual(j["kept"], [])
        self.assert_outside_kept(t)
        self.assertTrue(os.path.isdir(t.home))

    def test_dry_run_changes_nothing(self):
        before = self.t.snapshot()
        r, j = self.jrun(self.t, "dry")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(j["dry_run"])
        self.assertEqual(self.under(self.t, j["removed"]), sorted(os.path.join(self.t.lpd, n) for n in PROGRAM_TOP))
        self.assertEqual(self.t.snapshot(), before)
        self.assertNotIn("logicpacks uninstall --yes", self.t.calls())
        self.assertNotIn("uv tool uninstall logicpacks", self.t.calls())
        self.assertNotIn("lpc stop --all --json", self.t.calls())

    def test_refuses_unsafe_homes(self):
        before = self.t.snapshot()
        for env in ({"HOME": ""}, {"HOME": "/"}, {"HOME": "relative/home"}, {"LP_HOME": "/"},
                    {"LP_HOME": self.t.home}, {"LP_HOME": "rel/lp"}, {"LP_HOME": self.t.home + "/../home/.logicpacks"}):
            env.setdefault("USERPROFILE", env.get("HOME"))
            r = self.run_script(self.t, ["--purge", "--yes"], **env)
            self.assertEqual(r.returncode, 4, (env, r.stdout, r.stderr))
        self.assertEqual(self.t.snapshot(), before)
        self.assertEqual(self.t.calls(), [])

    def test_bad_option(self):
        before = self.t.snapshot()
        r = self.run_script(self.t, ["--nope"])
        self.assertEqual(r.returncode, 2)
        r, j = self.jrun(self.t, "dry")   # sanity: the same tree works
        r = self.run_script(self.t, ["--nope", self.flag["json"]])
        self.assertEqual(r.returncode, 2)
        j = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((j["ok"], j["error"]), (False, "bad_option"))
        self.assertEqual(self.t.snapshot(), before)

    def test_lp_home_elsewhere_uses_the_installer_files_under_home(self):
        t = Tree(lp_home_elsewhere=True)
        self.addCleanup(t.cleanup)
        os.remove(t.tool("uv"))                          # a curl | bash install: uv only in ~/.logicpacks/uv
        os.remove(os.path.join(t.lpd, "uv", "uv"))
        r, j = self.jrun(t)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("uv tool uninstall logicpacks", t.calls())
        self.assertIn("uv", j["tool_removed"])
        for n in ("uv", "lpc-install.json", "lpc-path-added.txt"):
            self.assertFalse(os.path.exists(os.path.join(t.home_lp, n)), n)
            self.assertIn(os.path.join(t.home_lp, n), j["removed"])
        # another lp home under HOME: its data, hub and program stay
        for n in ("vault.bin", "hub/settings.json", "bin/lpws"):
            self.assertTrue(os.path.isfile(os.path.join(t.home_lp, n)), n)
        self.assertEqual(sorted(os.listdir(t.lpd)), DATA_TOP)
        self.assert_data_kept(t)
        return t, j

    def test_no_tools_installed(self):
        t = self.t
        for n in ("lpc", "logicpacks", "uv", "pipx", "brew"):
            os.remove(t.tool(n))
        os.remove(os.path.join(t.lpd, "uv", "uv"))
        r, j = self.jrun(t)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(j["tool_removed"], [])
        self.assertEqual(j["stopped"], "not running")
        self.assertEqual(j["lp_cleanup"], "logicpacks not found")
        self.assertEqual(sorted(os.listdir(t.lpd)), DATA_TOP)


@unittest.skipUnless(BASH and not IS_WIN, "bash on macOS/Linux")
class ShEndToEnd(Runner, unittest.TestCase):
    def run_script(self, t, args, **env):
        return subprocess.run([BASH, SH] + args, env=t.env(**env), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def test_default_removes_exactly_the_program_parts(self):
        j = super().test_default_removes_exactly_the_program_parts()
        t = self.t
        self.assertEqual(j["hints"], ["remove the logicpacks MCP entry from " + os.path.join(t.home, ".cursor", "mcp.json"),
                                      "brew uninstall lpc"])
        with open(os.path.join(t.home, ".zshrc")) as f:
            self.assertEqual(f.read(), 'alias ll="ls -l"\nexport EDITOR=vim\n')
        self.assertTrue(os.path.isfile(os.path.join(t.home, ".zshrc.lpc-backup")))
        with open(os.path.join(t.home, ".bashrc")) as f:
            self.assertEqual(f.read(), "export EDITOR=vim\n")
        self.assertFalse(os.path.exists(os.path.join(t.home, ".bashrc.lpc-backup")))
        self.assertFalse(os.path.exists(os.path.join(t.home, ".config", "fish", "conf.d", "lpc.fish")))
        self.assertEqual(sorted(j["path_cleaned"]), sorted([os.path.join(t.home, ".zshrc"),
                                                            os.path.join(t.home, ".config", "fish", "conf.d", "lpc.fish")]))
        # keyd login service of this home, and the OS integrations, are gone; look-alikes stay
        for p in [t.plist, t.unit] + t.integrations:
            self.assertFalse(os.path.exists(p), p)
            self.assertIn(p, j["removed"])
        for p in t.not_ours + [t.other_unit]:
            self.assertTrue(os.path.exists(p), p)
        self.assertEqual(sorted(j["removed"]), sorted(self.under(t, j["removed"]) + [t.plist, t.unit] + t.integrations))

    def test_lp_home_elsewhere_uses_the_installer_files_under_home(self):
        t, j = super().test_lp_home_elsewhere_uses_the_installer_files_under_home()
        self.assertFalse(os.path.exists(t.unit))           # the sha256-tagged service of this LP_HOME
        self.assertFalse(os.path.exists(t.plist))

    def test_control_characters_in_paths_still_give_json(self):
        t = Tree(lp_home_elsewhere=True)
        self.addCleanup(t.cleanup)
        odd = t.lpd + "-\x01\x1b\tx"
        os.rename(t.lpd, odd)
        t.lpd = odd
        r, j = self.jrun(t)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(j["ok"])
        self.assertTrue(os.path.isfile(os.path.join(odd, "vault.bin")))
        self.assertFalse(os.path.exists(os.path.join(odd, "bin")))

    def test_purge_wrong_answer_on_a_tty_gives_json(self):
        import pty
        t = self.t
        before = t.snapshot()
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(BASH, [BASH, SH, "--purge", "--json"], t.env())
        os.write(fd, b"nope\n")
        buf = b""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 3, buf)
        j = json.loads(buf.decode().strip().splitlines()[-1])
        self.assertEqual(j["error"], "confirm")
        self.assertEqual(t.snapshot(), before)

    def test_own_uv_in_lp_home_is_used_before_it_is_deleted(self):
        t = self.t
        os.remove(os.path.join(t.fakebin, "uv"))
        own = os.path.join(t.lpd, "uv", "uv")
        Tree.write(own, FAKE % {"name": "uv", "log": t.log})
        os.chmod(own, 0o755)
        r, j = self.jrun(t)   # the fake logicpacks uninstall deletes LP_HOME/uv first, as the real one does
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("uv tool uninstall logicpacks", t.calls())
        self.assertFalse(os.path.exists(os.path.join(t.lpd, "uv")))
        self.assertIn(os.path.join(t.lpd, "uv"), j["removed"])
        self.assertEqual([x for x in os.listdir(t.tmp) if x.startswith("lpc-uninstall.")], [])

    def test_purge_typed_confirm_on_a_tty(self):
        import pty
        t = self.t
        pid, fd = pty.fork()
        if pid == 0:   # child: stdin is the pty
            os.execve(BASH, [BASH, SH, "--purge"], t.env())
        os.write(fd, b"purge\n")
        buf = b""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, buf)
        self.assertFalse(os.path.exists(t.lpd))


@unittest.skipUnless(PWSH, "pwsh not installed")
class Ps1EndToEnd(Runner, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.pwsh_home = tempfile.mkdtemp(prefix="lpc-uninst-pwsh-")   # pwsh's own cache/config, outside the HOME tree
        self.addCleanup(shutil.rmtree, self.pwsh_home, True)

    def penv(self, t, **env):
        x = {k: os.path.join(self.pwsh_home, k) for k in ("XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME")}
        x["POWERSHELL_TELEMETRY_OPTOUT"] = "1"
        x["POWERSHELL_UPDATECHECK"] = "Off"
        x["TMPDIR"] = self.pwsh_home
        if IS_WIN:
            x["TEMP"] = x["TMP"] = self.pwsh_home
        x.update(env)
        return t.env(**x)

    def run_script(self, t, args, **env):
        return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", PS1] + args, env=self.penv(t, **env),
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)

    def test_powershell_style_switches(self):
        r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", PS1, "-DryRun", "-Json"], env=self.penv(self.t),
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout.strip().splitlines()[-1])["dry_run"])

    def test_unknown_powershell_switch_is_exit_2(self):
        r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", PS1, "-Force", "-Json"], env=self.penv(self.t),
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1])["error"], "bad_option")


if __name__ == "__main__":
    unittest.main()
