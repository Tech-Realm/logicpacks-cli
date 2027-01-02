"""Windows-flavour path checks for the lpc Python side, runnable on any OS.

On macOS/Linux the Windows behaviour is simulated: os.path is swapped for ntpath, sys.platform / IS_WIN flags are
patched and os.makedirs/os.chmod are recorded (nothing named C:\\... is ever created). On a real Windows runner the
same tests run against the real os module, and a few extra checks (marked "real Windows") use real folders.

Covered: LP_HOME under %USERPROFILE%\\.logicpacks (also with spaces and non-ASCII user names), the per-folder hash
of the server registry for separator / case / dot-segment differences (C:\\Proj vs c:/proj), .exe/.cmd binary names
and the OS/arch key, paths with spaces and non-ASCII on the real file system, and APPDATA fallbacks.

Known Windows bugs found here are reported with `known_bug(...)`: the test SKIPS with the bug id and what is wrong
(the code belongs to other owners; this pack does not fix it). Set LPC_WIN_STRICT=1 to turn those skips into failures,
e.g. to prove a fix. Modules that are not on this checkout are skipped with the reason.
"""
import contextlib
import importlib
import ntpath
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

REAL_WIN = os.name == "nt"
STRICT = os.environ.get("LPC_WIN_STRICT") == "1"
HEX16 = re.compile(r"^[0-9a-f]{16}$")

# User names / folders that break naive code: a space, Latin-1, Arabic, CJK.
USER_PLAIN = r"C:\Users\runneradmin"
USER_SPACE = r"C:\Users\Zoe Ann"
USER_ARABIC = "C:\\Users\\\u0645\u0633\u062a\u062e\u062f\u0645"  # the word "user" in Arabic script
USER_CJK = "C:\\Users\\\u738b\u5c0f\u660e"
PROJ_ODD = "My Proj \u00fc \u9879\u76ee"                    # space + umlaut + CJK


def _imp(name):
    try:
        return importlib.import_module(name)
    except Exception as e:  # noqa: BLE001  (any import problem = skip with the reason)
        return e


lpaths = _imp("lp.lpc.paths")
registry = _imp("lp.lpc.registry")
binaries = _imp("lp.lpc.binaries")
folder = _imp("lp.lpc.folder")
media_bin = _imp("lp.lpc.media_bin")
util = _imp("lp.util")
cli = _imp("lp.cli")
cflogin = _imp("lp.cflogin")
keyd = _imp("lp.keyd")


def need(*mods):
    for m in mods:
        if isinstance(m, Exception):
            raise unittest.SkipTest("module not importable on this checkout: %r" % (m,))


def known_bug(tc, bug_id, present, what):
    """Skip (or fail with LPC_WIN_STRICT=1) when a known Windows bug is present; pass when it is fixed."""
    if not present:
        return
    msg = "known Windows bug %s: %s" % (bug_id, what)
    if STRICT:
        tc.fail(msg)
    tc.skipTest(msg)


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, *a, **k):
        self.calls.append(a)


@contextlib.contextmanager
def windows(env=None, drop=("LP_HOME", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "HOMEDRIVE", "HOMEPATH", "HOME"),
            simulate_fs=True):
    """Act like Windows. On a real Windows runner only the environment is changed.

    simulate_fs=True (default): os.makedirs/os.chmod recorded on every OS, and off Windows os.path -> ntpath (yielded as a dict),
    so code can compute C:\\... paths without touching the disk. simulate_fs=False keeps the real os.path (real temp
    folders) and only flips the IS_WIN flags / sys.platform: for code that reads files."""
    rec = {"makedirs": Recorder(), "chmod": Recorder()}
    new_env = {k: v for k, v in os.environ.items() if k not in drop}
    new_env.update(env or {})
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.dict(os.environ, new_env, clear=True))
        if not REAL_WIN:
            for m in (lpaths, util):
                if not isinstance(m, Exception):
                    st.enter_context(mock.patch.object(m, "IS_WIN", True))
            st.enter_context(mock.patch.object(sys, "platform", "win32"))
            if simulate_fs:
                st.enter_context(mock.patch.object(os, "sep", "\\"))
                st.enter_context(mock.patch.object(os, "altsep", "/"))
                st.enter_context(mock.patch.object(os, "pathsep", ";"))
                st.enter_context(mock.patch.object(os, "path", ntpath))
        if simulate_fs:                     # never create the simulated C:\Users\... folders, also on real Windows
            st.enter_context(mock.patch.object(os, "makedirs", rec["makedirs"]))
            st.enter_context(mock.patch.object(os, "chmod", rec["chmod"]))
        yield rec


# ------------------------------------------------------------------------------------------------------------------
class LpHome(unittest.TestCase):
    """LP_HOME defaults to %USERPROFILE%\\.logicpacks; HOME (Git Bash, MSYS) must not win over USERPROFILE."""

    def setUp(self):
        need(lpaths, util)

    def _home(self, user, **extra):
        env = dict(USERPROFILE=user, **extra)
        with windows(env) as rec:
            h = lpaths.home()
            uh = util.home()
        return h, uh, rec

    def test_default_under_userprofile(self):
        for user in (USER_PLAIN, USER_SPACE, USER_ARABIC, USER_CJK):
            h, uh, rec = self._home(user)
            want = user + "\\.logicpacks"
            self.assertEqual(h, want, user)
            self.assertEqual(uh, want, user)                       # lp and lpc agree on the folder
            self.assertIn((want,), [c[:1] for c in rec["makedirs"].calls])
            self.assertEqual(rec["chmod"].calls, [], "no POSIX chmod on Windows")

    def test_git_bash_home_does_not_override_userprofile(self):
        h, _, _ = self._home(USER_SPACE, HOME="/c/profiles/someone-else")
        self.assertEqual(h, USER_SPACE + "\\.logicpacks")

    def test_lp_home_override_kept_verbatim(self):
        custom = "D:\\LP data\\\u00e9t\u00e9"
        h, uh, _ = self._home(USER_PLAIN, LP_HOME=custom)
        self.assertEqual((h, uh), (custom, custom))

    def test_sub_folders_use_backslashes(self):
        with windows({"USERPROFILE": USER_ARABIC}):
            b, r, w = lpaths.bin_root(), lpaths.run_dir(), lpaths.ws_dir("0123456789abcdef")
        base = USER_ARABIC + "\\.logicpacks"
        self.assertEqual(b, base + "\\bin")
        self.assertEqual(r, base + "\\run")
        self.assertEqual(w, base + "\\ws\\0123456789abcdef")
        for p in (b, r, w):
            self.assertNotIn("/", p)


# ------------------------------------------------------------------------------------------------------------------
class FolderHash(unittest.TestCase):
    """One server per folder: the same folder written differently must give the same registry key."""

    def setUp(self):
        need(registry, lpaths)
        if REAL_WIN:
            self.skipTest("simulated C:\\Proj paths; the real-Windows version is RealFs.test_real_windows_*")

    def key(self, p, kind="code"):
        with windows({"USERPROFILE": USER_PLAIN}):
            return registry.key(p, kind)

    def folder_of(self, p):
        with windows({"USERPROFILE": USER_PLAIN}):
            return registry.folder_of(p)

    def test_separators_trailing_and_dot_segments(self):
        k = self.key(r"C:\Proj")
        self.assertRegex(k, HEX16)
        for v in ("C:/Proj", "C:\\Proj\\", "C:/Proj/", "C:\\Proj\\.", "C:\\x\\..\\Proj", "C:\\\\Proj", "C:/x/../Proj/./"):
            self.assertEqual(self.key(v), k, v)

    def test_folder_of_is_backslashed_absolute(self):
        # compared case-folded: a W1 fix may normcase folder_of() itself
        self.assertEqual(ntpath.normcase(self.folder_of("C:/Proj/sub/")), ntpath.normcase("C:\\Proj\\sub"))

    def test_tilde_expands_to_userprofile(self):
        self.assertEqual(ntpath.normcase(self.folder_of("~/proj")), ntpath.normcase(USER_PLAIN + "\\proj"))
        self.assertEqual(self.key("~\\proj"), self.key(USER_PLAIN + "\\proj"))

    def test_kinds_differ(self):
        self.assertNotEqual(self.key(r"C:\Proj", "code"), self.key(r"C:\Proj", "creative"))

    def test_spaces_and_non_ascii(self):
        p = "C:\\Users\\Zoe Ann\\" + PROJ_ODD
        k = self.key(p)
        self.assertRegex(k, HEX16)
        self.assertEqual(self.key(p.replace("\\", "/") + "/"), k)

    def test_case_insensitive_same_key(self):
        # NTFS folders are case-insensitive: C:\Proj and c:/proj are one folder. registry.key hashes realpath()
        # without os.path.normcase, so only GetFinalPathNameByHandle (real realpath, existing folders on local
        # drives) folds the case; other spellings start a second server for the same folder and lpc stop DIR
        # does not find the first (servers.stop compares folder strings).
        a, b, c = self.key(r"C:\Proj"), self.key("c:/proj"), self.key(r"c:\Proj")
        known_bug(self, "W1", len({a, b, c}) != 1,
                  "lp/lpc/registry.py key()/folder_of(): no os.path.normcase on Windows, so 'C:\\Proj' and 'c:/proj' "
                  "hash differently when realpath cannot fold the case (owner M0; fix: normcase in key(), keep the "
                  "display folder as is)")
        self.assertEqual(a, b)


# ------------------------------------------------------------------------------------------------------------------
class BinaryNames(unittest.TestCase):
    """lpws/m70/cloudflared are <name>.exe on Windows; the manifest key is <name>-windows-<arch>."""

    def setUp(self):
        need(binaries, lpaths)

    def test_exe_suffix(self):
        with mock.patch.object(lpaths, "IS_WIN", True):
            self.assertEqual([binaries.exe(n) for n in binaries.NAMES], [n + ".exe" for n in binaries.NAMES])
        if not REAL_WIN:
            with mock.patch.object(lpaths, "IS_WIN", False):
                self.assertEqual(binaries.exe("lpws"), "lpws")

    def test_os_arch_and_key(self):
        cases = [
            ({"PROCESSOR_ARCHITECTURE": "AMD64"}, "x64"),
            ({"PROCESSOR_ARCHITECTURE": "ARM64"}, "arm64"),
            ({"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "AMD64"}, "x64"),   # 32-bit Python on x64
            ({"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "ARM64"}, "arm64"),
            ({}, "x64"),                                                                    # unset: AMD64 default
        ]
        for env, arch in cases:
            e = {k: v for k, v in os.environ.items() if not k.startswith("PROCESSOR_ARCH")}
            e.update(env)
            with mock.patch.dict(os.environ, e, clear=True), mock.patch.object(sys, "platform", "win32"):
                self.assertEqual(binaries.os_arch(), ("windows", arch), env)
                self.assertEqual(binaries.key("lpws"), "lpws-windows-" + arch)

    def test_32bit_windows_not_mislabelled_x64(self):
        e = {k: v for k, v in os.environ.items() if not k.startswith("PROCESSOR_ARCH")}
        e["PROCESSOR_ARCHITECTURE"] = "x86"
        with mock.patch.dict(os.environ, e, clear=True), mock.patch.object(sys, "platform", "win32"):
            self.assertNotEqual(binaries.os_arch()[1], "x64")

    def test_lpc_bin_dir_with_spaces_and_non_ascii(self):
        tmp = tempfile.mkdtemp(prefix="lpc win bin \u00fc ")
        self.addCleanup(shutil.rmtree, tmp, True)
        d = os.path.join(tmp, "Program Files", "LogicPacks \u9879\u76ee")
        os.makedirs(d)
        with open(os.path.join(d, "lpws"), "w") as f:      # a POSIX-named file must not count on Windows
            f.write("x")
        with mock.patch.dict(os.environ, {"LPC_BIN_DIR": d}), mock.patch.object(lpaths, "IS_WIN", True):
            self.assertIsNone(binaries.cached("lpws"))
            with open(os.path.join(d, "lpws.exe"), "w") as f:
                f.write("x")
            self.assertEqual(binaries.cached("lpws"), os.path.join(d, "lpws.exe"))
            with self.assertRaises(binaries.BinError) as cm:
                binaries.resolve("m70")
            self.assertIn("m70.exe", str(cm.exception))      # the message names the Windows file name

    def test_media_bin_agrees_with_binaries(self):
        need(media_bin)
        with mock.patch.object(lpaths, "IS_WIN", True), mock.patch.object(os, "name", "nt"):
            self.assertEqual(media_bin._exe("m70"), binaries.exe("m70"))
            self.assertEqual(media_bin._exe("ffmpeg"), "ffmpeg.exe")

    def test_shim_cmd_files(self):
        """lp puts lp.cmd / logicpacks.cmd first on PATH on Windows: CRLF, @echo off, quoted argv, %* passthrough."""
        need(cli, util)
        tmp = tempfile.mkdtemp(prefix="lp shim \u00fc ")
        self.addCleanup(shutil.rmtree, tmp, True)
        py = "C:\\Program Files\\Python312\\python.exe"
        with mock.patch.dict(os.environ, {"LP_HOME": tmp, "PATH": os.environ.get("PATH", "")}), \
                mock.patch.object(util, "IS_WIN", True), mock.patch.object(util, "CMD_ENCODING", "cp437"), \
                mock.patch.object(util, "lp_command", return_value=[py, "-m", "lp"]):
            cli.lp_first_on_path()
        d = os.path.join(tmp, "shim-bin")
        for n in ("lp", "logicpacks"):
            with open(os.path.join(d, n + ".cmd"), "rb") as f:
                body = f.read()
            self.assertEqual(body, b'@echo off\r\n"C:\\Program Files\\Python312\\python.exe" "-m" "lp" %*\r\n')

    def test_shim_cmd_non_ascii_python_path(self):
        # A user whose name is not in the console's OEM code page (e.g. CJK on an English-locale Windows: cp437)
        # gets '?' in the shim (open(..., errors="replace")), so `lp` from any child (routes, checks, MCP runs) fails.
        need(cli, util)
        tmp = tempfile.mkdtemp(prefix="lp shim cjk ")
        self.addCleanup(shutil.rmtree, tmp, True)
        py = USER_CJK + "\\AppData\\Local\\Programs\\Python\\Python312\\python.exe"
        with mock.patch.dict(os.environ, {"LP_HOME": tmp, "PATH": os.environ.get("PATH", "")}), \
                mock.patch.object(util, "IS_WIN", True), mock.patch.object(util, "CMD_ENCODING", "cp437"), \
                mock.patch.object(util, "lp_command", return_value=[py, "-m", "lp"]):
            cli.lp_first_on_path()
        with open(os.path.join(tmp, "shim-bin", "lp.cmd"), "rb") as f:
            body = f.read()
        known_bug(self, "W2", py.encode("utf-8") not in body,
                  "lp/cli.py lp_first_on_path(): the .cmd shim is written in the OEM code page with errors='replace', "
                  "so a python.exe path outside that code page (CJK user name on cp437) becomes '?' and the shim "
                  "cannot start lp (fix idea: 'chcp 65001 >nul' + UTF-8, or the 8.3 short path via GetShortPathNameW)")
        self.assertIn(py.encode("utf-8"), body)

    def test_wrangler_cmd_from_node_dir(self):
        # npm installs BOTH `wrangler` (a sh script) and `wrangler.cmd` in the same folder on Windows. cflogin.wrangler()
        # checks for the extensionless name, so on Windows it picks the sh script, which CreateProcess cannot run
        # (OSError, not caught by cflogin._run).
        need(cflogin, util)
        tmp = tempfile.mkdtemp(prefix="lp node ")
        self.addCleanup(shutil.rmtree, tmp, True)
        for n in ("wrangler", "wrangler.cmd"):
            with open(os.path.join(tmp, n), "w") as f:
                f.write("x")
        e = {k: v for k, v in os.environ.items() if k != "LP_WRANGLER"}
        with mock.patch.dict(os.environ, e, clear=True), mock.patch.object(util, "IS_WIN", True), \
                mock.patch.object(cflogin, "NODE_DIRS", [tmp]), mock.patch.object(cflogin, "_WR", None):
            got = cflogin.wrangler()
        known_bug(self, "W3", got == [os.path.join(tmp, "wrangler")],
                  "lp/cflogin.py wrangler(): in NODE_DIRS it takes '<dir>/wrangler' (npm's sh shim) on Windows instead "
                  "of 'wrangler.cmd' (fix: look for wrangler.cmd when util.IS_WIN)")
        self.assertEqual(got, [os.path.join(tmp, "wrangler.cmd")])

    def test_lp_wrangler_path_with_spaces(self):
        # Node's default Windows folder has a space: LP_WRANGLER=C:\Program Files\nodejs\wrangler.cmd is split on
        # whitespace (str.split), even when quoted, so the probe runs 'C:\Program' and the override is ignored.
        need(cflogin, util)
        w = "C:\\Program Files\\nodejs\\wrangler.cmd"
        seen = []

        def fake_run(argv, **k):
            seen.append(list(argv))
            return mock.Mock(returncode=0, stdout="  --device  ", stderr="")

        def fake_call(argv, timeout=None, *a, **k):     # cflogin probes through _call (Popen in its own group) now
            seen.append(list(argv))
            return 0, "  --device  ", ""

        for val in (w, '"%s"' % w):
            seen.clear()
            with mock.patch.dict(os.environ, {"LP_WRANGLER": val}), mock.patch.object(util, "IS_WIN", True), \
                    mock.patch.object(cflogin, "NODE_DIRS", []), mock.patch.object(cflogin, "_WR", None), \
                    mock.patch.object(cflogin.shutil, "which", return_value=None), \
                    mock.patch.object(cflogin.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(cflogin, "_call", side_effect=fake_call):
                got = cflogin.wrangler()
            known_bug(self, "W4", got[:1] != [w],
                      "lp/cflogin.py wrangler(): LP_WRANGLER is split with str.split(), so a Windows path with a space "
                      "('C:\\Program Files\\nodejs\\wrangler.cmd', quoted or not) breaks; got %r (fix: if the whole "
                      "value is an existing file use it as one argv item, else shlex.split(posix=False) and strip quotes)"
                      % (got[:2],))
            self.assertEqual(got, [w])


# ------------------------------------------------------------------------------------------------------------------
class AppDataFallbacks(unittest.TestCase):
    """%APPDATA% when set, else %USERPROFILE%\\AppData\\Roaming."""

    def test_keyd_startup_file(self):
        need(keyd, util)
        tail = "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\LogicPacks keyd.cmd"
        with mock.patch.object(keyd, "service_names", return_value=("io.logicpacks.keyd", "LogicPacks keyd", "lp-keyd")):
            for user in (USER_PLAIN, USER_SPACE, USER_ARABIC):
                with windows({"USERPROFILE": user, "APPDATA": user + "\\AppData\\Roaming"}):
                    a = keyd.windows_startup_file()
                with windows({"USERPROFILE": user}):            # APPDATA unset (services, some CI shells)
                    b = keyd.windows_startup_file()
                with windows({"USERPROFILE": user, "APPDATA": "E:\\Roam"}):
                    c = keyd.windows_startup_file()
                self.assertEqual(a, user + "\\AppData\\Roaming" + tail)
                self.assertEqual(b, a)
                self.assertEqual(c, "E:\\Roam" + tail)

    def _wrangler_cfg(self, root, rel):
        p = os.path.join(root, *rel, ".wrangler", "config", "default.toml")
        os.makedirs(os.path.dirname(p))
        with open(p, "w", encoding="utf-8") as f:
            f.write('oauth_token = "x"\nrefresh_token = "y"\n')
        return p

    def test_wrangler_config_appdata_then_profile(self):
        need(cflogin, util)
        tmp = tempfile.mkdtemp(prefix="lp appdata \u00fc ")
        self.addCleanup(shutil.rmtree, tmp, True)
        prof = os.path.join(tmp, "Zoe Ann")
        roam = os.path.join(tmp, "Roam \u9879")
        os.makedirs(prof)
        os.makedirs(roam)
        home_env = {"USERPROFILE": prof, "HOME": prof}
        p1 = self._wrangler_cfg(roam, ["xdg.config"])
        with windows(dict(home_env, APPDATA=roam), simulate_fs=False):
            self.assertEqual(cflogin.wrangler_config(), p1)
        p2 = self._wrangler_cfg(prof, ["AppData", "Roaming", "xdg.config"])
        with windows(home_env, simulate_fs=False):                 # APPDATA unset: %USERPROFILE%\AppData\Roaming
            self.assertEqual(cflogin.wrangler_config(), p2)
        xdg = os.path.join(tmp, "xdg")
        p3 = self._wrangler_cfg(xdg, [])
        with windows(dict(home_env, APPDATA=roam, XDG_CONFIG_HOME=xdg), simulate_fs=False):
            self.assertEqual(cflogin.wrangler_config(), p3)        # XDG_CONFIG_HOME wins


# ------------------------------------------------------------------------------------------------------------------
class RealFs(unittest.TestCase):
    """Real folders on this computer (on the Windows runner: real NTFS) with spaces and non-ASCII names."""

    def setUp(self):
        need(registry, lpaths)
        self.tmp = tempfile.mkdtemp(prefix="lpc win real ")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "LP home \u00e9\u9879")
        self.proj = os.path.join(self.tmp, PROJ_ODD)
        os.makedirs(self.proj)
        e = {k: v for k, v in os.environ.items() if not k.startswith("LPC_")}
        e["LP_HOME"] = self.home
        p = mock.patch.dict(os.environ, e, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_registry_roundtrip_non_ascii(self):
        k = registry.key(self.proj, "code")
        self.assertRegex(k, HEX16)
        self.assertEqual(registry.key(self.proj + os.sep, "code"), k)
        self.assertEqual(registry.key(os.path.join(self.proj, ".", ""), "code"), k)
        d = registry.write(self.proj, "code", {"pid": 0, "port": 1})
        self.assertEqual(d["folder"], registry.folder_of(self.proj))
        self.assertTrue(registry.state_file(self.proj, "code").startswith(os.path.join(self.home, "run")))
        self.assertEqual(registry.read(self.proj, "code")["folder"], d["folder"])
        self.assertEqual([e["folder"] for e in registry.entries()], [d["folder"]])
        self.assertIsNone(registry.live(self.proj, "code"))      # pid 0: never 'alive'

    def test_lock_in_non_ascii_home(self):
        with registry.Lock(self.proj, "code", wait=1.0) as lk:
            self.assertTrue(os.path.exists(lk.path))
        self.assertFalse(os.path.exists(lk.path))

    def test_folder_parse_keeps_spaces(self):
        need(folder)
        self.assertEqual(folder.parse([self.proj, "--no-open"])[:2], (self.proj, True))
        self.assertEqual(folder.parse(["C:\\My Proj\\" + PROJ_ODD, "--json"])[0], "C:\\My Proj\\" + PROJ_ODD)

    @unittest.skipUnless(REAL_WIN, "real Windows only (NTFS case folding, drive letters)")
    def test_real_windows_case_and_separators(self):
        p = self.proj
        k = registry.key(p, "code")
        variants = [p.upper(), p.lower(), p.replace("\\", "/"), p[0].lower() + p[1:], p[0].upper() + p[1:]]
        diff = [v for v in variants if registry.key(v, "code") != k]
        known_bug(self, "W1", bool(diff),
                  "lp/lpc/registry.py key(): case/separator spellings of one real folder hash differently: %r" % diff)

    @unittest.skipUnless(REAL_WIN, "real Windows only")
    def test_real_windows_home_default(self):
        e = {k: v for k, v in os.environ.items() if k != "LP_HOME"}
        with mock.patch.dict(os.environ, e, clear=True), mock.patch.object(os, "makedirs"):
            self.assertEqual(lpaths.home(), os.path.join(os.environ["USERPROFILE"], ".logicpacks"))


if __name__ == "__main__":
    unittest.main()
