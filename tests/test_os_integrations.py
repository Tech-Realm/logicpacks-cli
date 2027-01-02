"""'Open with LogicPacks' file manager integrations (install/distros/integrations/).

Windows: the .reg files parse (UTF-16LE with BOM, as regedit writes them), stay per user (HKCU) and their commands split into exactly
[lpc, folder] under Windows' own command-line rules, for folders with spaces and for drive roots; the PowerShell
installer builds the same commands. Linux: the .desktop files pass stdlib key checks (and desktop-file-validate when
it is installed), the installer writes them into a temporary XDG_DATA_HOME, keeps the default folder app, and the Exec
line and the Nautilus script really start lpc with the folder. macOS: the Quick Action plists parse, the bundle matches
its source script, the installer works into a temporary folder and the real workflow runs through `automator`.
Every run uses a stand-in lpc and a temporary HOME: nothing is installed on this machine.
"""
import ntpath
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INTEG = os.path.join(ROOT, "install", "distros", "integrations")
WIN = os.path.join(INTEG, "windows")
MAC = os.path.join(INTEG, "macos")
LINUX = os.path.join(INTEG, "linux")
BUNDLE = os.path.join(MAC, "Open with LogicPacks.workflow")
NAUTILUS = os.path.join(LINUX, "nautilus", "Open with LogicPacks")
BASH = shutil.which("bash") or "/bin/bash"

DIR_KEY = r"HKEY_CURRENT_USER\Software\Classes\Directory\shell\LogicPacks"
BG_KEY = r"HKEY_CURRENT_USER\Software\Classes\Directory\Background\shell\LogicPacks"


# ---------- Windows helpers ----------

def read_reg_text(data):
    """Text of a .reg file: UTF-16 (LE/BE with BOM, as regedit exports), UTF-8 with BOM, or plain ASCII."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8")
    return data.decode("ascii")


def reg_string(s):
    """Value of a quoted .reg string ("..." with \\ and \" escapes)."""
    assert s.startswith('"') and s.endswith('"') and len(s) >= 2, s
    out, i, body = [], 0, s[1:-1]
    while i < len(body):
        c = body[i]
        if c == "\\":
            assert i + 1 < len(body) and body[i + 1] in '\\"', "bad escape in %r" % s
            out.append(body[i + 1])
            i += 2
            continue
        assert c != '"', "unescaped quote in %r" % s
        out.append(c)
        i += 1
    return "".join(out)


def parse_reg(data):
    """(header, {key: {name: value}}, [deleted keys]) of a .reg file. '@' is the default value."""
    lines = read_reg_text(data).splitlines()
    header = lines[0].strip()
    keys, deleted, cur = {}, [], None
    for raw in lines[1:]:
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1]
            if name.startswith("-"):
                deleted.append(name[1:])
                cur = None
            else:
                assert name not in keys, "key twice: " + name
                cur = keys[name] = {}
            continue
        assert cur is not None, "value outside a key: " + line
        m = re.match(r'^(@|"(?:[^"\\]|\\.)*")=(.*)$', line)
        assert m, "bad value line: " + line
        name = "@" if m.group(1) == "@" else reg_string(m.group(1))
        rhs = m.group(2)
        assert rhs.startswith('"'), "only REG_SZ values expected: " + line
        assert name not in cur, "value twice: " + line
        cur[name] = reg_string(rhs)
    return header, keys, deleted


def win_argv(cmdline):
    """Split a command line the way Windows programs do (CommandLineToArgvW / the MSVC runtime, which Python's
    lpc.exe launcher uses): argv[0] runs to the closing quote or the first space; after it, 2n backslashes + quote =
    n backslashes and a quote toggle, 2n+1 backslashes + quote = n backslashes and a literal quote."""
    i, n, args = 0, len(cmdline), []
    if cmdline.startswith('"'):
        j = cmdline.index('"', 1)
        args.append(cmdline[1:j])
        i = j + 1
    else:
        j = i
        while j < n and cmdline[j] not in " \t":
            j += 1
        args.append(cmdline[i:j])
        i = j
    while True:
        while i < n and cmdline[i] in " \t":
            i += 1
        if i >= n:
            return args
        cur, quoted = [], False
        while i < n and (quoted or cmdline[i] not in " \t"):
            c = cmdline[i]
            if c == "\\":
                k = i
                while k < n and cmdline[k] == "\\":
                    k += 1
                count = k - i
                if k < n and cmdline[k] == '"':
                    cur.append("\\" * (count // 2))
                    if count % 2:
                        cur.append('"')
                        i = k + 1
                    else:
                        i = k
                else:
                    cur.append("\\" * count)
                    i = k
                continue
            if c == '"':
                if quoted and i + 1 < n and cmdline[i + 1] == '"':
                    cur.append('"')
                    i += 2
                    continue
                quoted = not quoted
                i += 1
                continue
            cur.append(c)
            i += 1
        args.append("".join(cur))


def explorer_run(command, folder):
    """The argv lpc gets when Explorer runs `command` for `folder` (%V is replaced verbatim, no env expansion)."""
    return win_argv(command.replace("%V", folder))


def win_folder_of(arg):
    """What lpc makes of its folder argument on Windows (registry.folder_of -> abspath, which drops a trailing \\.)."""
    return ntpath.normpath(arg)


FOLDERS = [r"C:\Users\Jo Doe\My Project", r"C:\code", r"C:\a b\c & d (1) %PATH%", "C:\\Users\\Ünïcødé\\päck one",
           r"\\server\share\team folder"]
ROOTS = ["C:\\", "D:\\"]


def ps1_templates():
    with open(os.path.join(WIN, "install-context-menu.ps1"), encoding="utf-8") as f:
        text = f.read()
    out = {}
    for name in ("DirCommand", "BgCommand", "DirKey", "BgKey", "MenuText"):
        m = re.search(r"^\$%s = (['\"])(.*)\1\s*$" % name, text, re.M)
        assert m, "missing $%s in install-context-menu.ps1" % name
        out[name] = m.group(2)
    return text, out


class WindowsReg(unittest.TestCase):
    def load(self, name):
        with open(os.path.join(WIN, name), "rb") as f:
            return f.read()

    def test_add_reg_parses_and_stays_per_user(self):
        data = self.load("open-with-lpc.reg")
        header, keys, deleted = parse_reg(data)
        self.assertEqual(header, "Windows Registry Editor Version 5.00")
        self.assertEqual(deleted, [])
        self.assertEqual(set(keys), {DIR_KEY, DIR_KEY + r"\command", BG_KEY, BG_KEY + r"\command"})
        for k in keys:
            self.assertTrue(k.startswith("HKEY_CURRENT_USER\\Software\\Classes\\"), k)
        self.assertNotIn(b"HKEY_LOCAL_MACHINE", data)
        self.assertNotIn(b"HKEY_CLASSES_ROOT", data)
        self.assertEqual(keys[DIR_KEY]["@"], "Open with LogicPacks")
        self.assertEqual(keys[BG_KEY]["@"], "Open with LogicPacks")
        self.assertEqual(keys[DIR_KEY + r"\command"], {"@": 'lpc.exe "%V"'})
        self.assertEqual(keys[BG_KEY + r"\command"], {"@": 'lpc.exe "%V\\."'})

    def test_reg_files_are_utf16le_bom_crlf(self):
        # regedit's own export format; deeper lint + a Wine round-trip: tests/test_open_with_windows.py
        for name in ("open-with-lpc.reg", "remove-open-with-lpc.reg"):
            data = self.load(name)
            self.assertEqual(data[:2], b"\xff\xfe", name)
            text = data[2:].decode("utf-16-le")
            text.encode("ascii")
            self.assertNotIn("\n", text.replace("\r\n", ""), name + " has a bare LF")
            self.assertTrue(text.endswith("\r\n"), name)

    def test_utf16_and_utf8_bom_copies_parse_the_same(self):
        data = self.load("open-with-lpc.reg")
        text = read_reg_text(data)
        plain = parse_reg(data)
        self.assertEqual(parse_reg(b"\xff\xfe" + text.encode("utf-16-le")), plain)     # what regedit exports
        self.assertEqual(parse_reg(b"\xfe\xff" + text.encode("utf-16-be")), plain)
        self.assertEqual(parse_reg(b"\xef\xbb\xbf" + text.encode("utf-8")), plain)

    def test_remove_reg_deletes_exactly_what_add_writes(self):
        header, keys, deleted = parse_reg(self.load("remove-open-with-lpc.reg"))
        self.assertEqual(header, "Windows Registry Editor Version 5.00")
        self.assertEqual(keys, {})
        self.assertEqual(sorted(deleted), sorted([DIR_KEY, BG_KEY]))
        _, added, _ = parse_reg(self.load("open-with-lpc.reg"))
        for k in added:     # deleting the parent removes its \command too
            self.assertTrue(any(k == d or k.startswith(d + "\\") for d in deleted), k)

    def test_splitter_matches_windows_rules(self):
        self.assertEqual(win_argv(r'"C:\Program Files\x.exe" "a b" c'), [r"C:\Program Files\x.exe", "a b", "c"])
        self.assertEqual(win_argv(r'x.exe "a\"b" c\\d "e\\"'), ["x.exe", 'a"b', r"c\\d", "e\\"])
        self.assertEqual(win_argv('lpc.exe "D:\\"'), ["lpc.exe", 'D:"'])   # why the background entry adds \.

    def test_folder_paths_with_spaces_reach_lpc_as_one_argument(self):
        _, keys, _ = parse_reg(self.load("open-with-lpc.reg"))
        dir_cmd, bg_cmd = keys[DIR_KEY + r"\command"]["@"], keys[BG_KEY + r"\command"]["@"]
        for folder in FOLDERS:
            argv = explorer_run(dir_cmd, folder)
            self.assertEqual(argv, ["lpc.exe", folder], folder)
            argv = explorer_run(bg_cmd, folder)
            self.assertEqual(len(argv), 2, (folder, argv))
            self.assertEqual(win_folder_of(argv[1]), win_folder_of(folder), folder)

    def test_drive_root_from_folder_background(self):
        _, keys, _ = parse_reg(self.load("open-with-lpc.reg"))
        bg_cmd = keys[BG_KEY + r"\command"]["@"]
        for root in ROOTS:
            argv = explorer_run(bg_cmd, root)
            self.assertEqual(len(argv), 2, argv)
            self.assertNotIn('"', argv[1])
            self.assertEqual(win_folder_of(argv[1]), root)

    def test_powershell_installer_builds_the_same_commands(self):
        text, t = ps1_templates()
        _, keys, _ = parse_reg(self.load("open-with-lpc.reg"))
        self.assertEqual("HKEY_CURRENT_USER\\" + t["DirKey"], DIR_KEY)
        self.assertEqual("HKEY_CURRENT_USER\\" + t["BgKey"], BG_KEY)
        self.assertEqual(t["MenuText"], keys[DIR_KEY]["@"])
        self.assertIn("[Microsoft.Win32.Registry]::CurrentUser", text)
        for bad in ("LocalMachine", "HKLM", "HKEY_LOCAL_MACHINE", "ClassesRoot", "HKCR"):
            self.assertNotIn(bad, text)
        # PowerShell's -f with {0} = the full lpc.exe path, which can hold spaces.
        for lpc in (r"C:\Users\Jo Doe\AppData\Roaming\Python\Python312\Scripts\lpc.exe", r"C:\Tools\lpc.exe"):
            dir_cmd, bg_cmd = t["DirCommand"].replace("{0}", lpc), t["BgCommand"].replace("{0}", lpc)
            self.assertEqual(dir_cmd.replace('"%s"' % lpc, "lpc.exe"), keys[DIR_KEY + r"\command"]["@"])
            self.assertEqual(bg_cmd.replace('"%s"' % lpc, "lpc.exe"), keys[BG_KEY + r"\command"]["@"])
            for folder in FOLDERS:
                self.assertEqual(explorer_run(dir_cmd, folder), [lpc, folder])
                argv = explorer_run(bg_cmd, folder)
                self.assertEqual(argv[0], lpc)
                self.assertEqual(win_folder_of(argv[1]), win_folder_of(folder))
            for root in ROOTS:
                self.assertEqual(win_folder_of(explorer_run(bg_cmd, root)[1]), root)

    @unittest.skipUnless(shutil.which("pwsh") or shutil.which("powershell"), "PowerShell not installed")
    def test_powershell_installer_parses_and_dry_runs(self):
        ps = shutil.which("pwsh") or shutil.which("powershell")
        penv = dict(os.environ, DOTNET_SYSTEM_GLOBALIZATION_INVARIANT="1")     # slim Linux images have no ICU
        script = os.path.join(WIN, "install-context-menu.ps1")
        check = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$null,[ref]$e); "
                 "if ($e.Count) { $e | ForEach-Object { $_.Message }; exit 3 }" % script.replace("'", "''"))
        r = subprocess.run([ps, "-NoProfile", "-Command", check], capture_output=True, text=True, timeout=120, env=penv)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "my tools", "lpc.exe")
            os.makedirs(os.path.dirname(fake))
            open(fake, "w").close()
            r = subprocess.run([ps, "-NoProfile", "-File", script, "-LpcPath", fake, "-DryRun"],
                               capture_output=True, text=True, timeout=120, env=penv)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('"%V"', r.stdout)
            self.assertIn("would write HKCU\\Software\\Classes\\Directory\\shell\\LogicPacks", r.stdout)
            r = subprocess.run([ps, "-NoProfile", "-File", script, "-LpcPath", os.path.join(d, "nope.exe"), "-DryRun"],
                               capture_output=True, text=True, timeout=120, env=penv)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)


# ---------- desktop entry helpers ----------

def parse_desktop(path):
    """{group: {key: value}} with the spec's structural rules: a group header first, no duplicate groups or keys,
    key names [A-Za-z0-9-] (plus [locale]), UTF-8."""
    with open(path, "rb") as f:
        text = f.read().decode("utf-8")
    groups, cur = {}, None
    for n, raw in enumerate(text.split("\n"), 1):
        line = raw.rstrip("\r")
        if not line.strip() or line.startswith("#"):
            continue
        if line.startswith("["):
            assert line.endswith("]"), "%s:%d bad group line" % (path, n)
            name = line[1:-1]
            assert name not in groups, "%s: group twice: %s" % (path, name)
            cur = groups[name] = {}
            continue
        assert cur is not None, "%s:%d key before the first group" % (path, n)
        assert "=" in line, "%s:%d not key=value" % (path, n)
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        assert re.match(r"^[A-Za-z0-9-]+(\[[A-Za-z0-9_@.-]+\])?$", k), "%s:%d bad key %r" % (path, n, k)
        assert k not in cur, "%s: key twice: %s" % (path, k)
        cur[k] = v
    assert text.lstrip().startswith("[Desktop Entry]") or text.lstrip().startswith("#"), path
    return groups


def desktop_exec_argv(value):
    """Split an Exec value by the desktop-entry spec: general string escapes first, then double-quoted arguments
    with \\" \\` \\$ \\\\ escapes; unquoted reserved characters are not allowed."""
    s = value.replace("\\s", " ").replace("\\n", "\n").replace("\\t", "\t").replace("\\r", "\r").replace("\\\\", "\\")
    args, i, n = [], 0, len(s)
    while i < n:
        if s[i] == " ":
            i += 1
            continue
        cur = []
        if s[i] == '"':
            i += 1
            while True:
                assert i < n, "unterminated quote in Exec=%s" % value
                c = s[i]
                if c == "\\":
                    assert i + 1 < n and s[i + 1] in '"`$\\', "bad escape in Exec=%s" % value
                    cur.append(s[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                assert c not in "`$", "unescaped %s in Exec=%s" % (c, value)
                cur.append(c)
                i += 1
            assert i >= n or s[i] == " ", "junk after quote in Exec=%s" % value
        else:
            while i < n and s[i] != " ":
                assert s[i] not in '"\'\t\n<>~|&;$*?#()`\\', "reserved char %r unquoted in Exec=%s" % (s[i], value)
                cur.append(s[i])
                i += 1
        args.append("".join(cur))
    return args


def launch_desktop_exec(value, folder, env):
    """Run an Exec line the way a file manager does for one folder (%f -> the path, %% -> %)."""
    argv = []
    for a in desktop_exec_argv(value):
        if a == "%f":
            argv.append(folder)
        else:
            assert not re.search(r"%[^%]", a.replace("%%", "")), "field code left in " + a
            argv.append(a.replace("%%", "%"))
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)


def check_categories_like(value, what):
    assert value.endswith(";"), "%s must end with ;: %s" % (what, value)
    assert all(x for x in value[:-1].split(";")), "%s has an empty item: %s" % (what, value)


class LinuxDesktop(unittest.TestCase):
    def test_application_entry_keys(self):
        g = parse_desktop(os.path.join(LINUX, "logicpacks.desktop"))
        self.assertEqual(list(g), ["Desktop Entry"])
        e = g["Desktop Entry"]
        for k in ("Type", "Name", "Exec", "MimeType", "Categories", "Icon", "Comment", "Terminal"):
            self.assertIn(k, e)
        self.assertEqual(e["Type"], "Application")
        self.assertIn(e["Version"], ("1.0", "1.1", "1.2", "1.3", "1.4", "1.5"))
        self.assertEqual(e["Exec"], "lpc %f")
        self.assertEqual(desktop_exec_argv(e["Exec"]), ["lpc", "%f"])
        self.assertEqual(e["MimeType"], "inode/directory;")
        self.assertIn(e["Terminal"], ("true", "false"))
        self.assertIn(e["StartupNotify"], ("true", "false"))
        for k in ("MimeType", "Categories", "Keywords"):
            check_categories_like(e[k], k)
        cats = e["Categories"][:-1].split(";")
        self.assertIn("Development", cats)        # IDE needs Development next to it
        self.assertNotIn("TryExec", e)            # lpc may live outside the menu's PATH; the installer writes a full path
        self.assertNotIn("NoDisplay", e)

    def test_dolphin_service_menu_keys(self):
        g = parse_desktop(os.path.join(LINUX, "dolphin", "logicpacks-open.desktop"))
        e = g["Desktop Entry"]
        self.assertEqual(e["Type"], "Service")
        self.assertEqual(e["MimeType"], "inode/directory;")
        self.assertEqual(e["X-KDE-ServiceTypes"], "KonqPopupMenu/Plugin")      # KDE 5 needs it, KDE 6 ignores it
        check_categories_like(e["Actions"], "Actions")
        for action in e["Actions"][:-1].split(";"):
            a = g["Desktop Action %s" % action]
            self.assertEqual(a["Name"], "Open with LogicPacks")
            self.assertEqual(desktop_exec_argv(a["Exec"]), ["lpc", "%f"])

    @unittest.skipUnless(shutil.which("desktop-file-validate"), "desktop-file-validate not installed")
    def test_desktop_file_validate(self):
        r = subprocess.run(["desktop-file-validate", os.path.join(LINUX, "logicpacks.desktop")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("error", (r.stdout + r.stderr).lower())

    def test_exec_parser(self):
        self.assertEqual(desktop_exec_argv('"/home/agent doe/.local/bin/lpc" %f'), ["/home/agent doe/.local/bin/lpc", "%f"])
        self.assertEqual(desktop_exec_argv('"/a/\\\\$x" %f'), ["/a/$x", "%f"])
        with self.assertRaises(AssertionError):
            desktop_exec_argv("/home/agent doe/lpc %f".replace(" doe", "$doe"))


# ---------- shared run helpers ----------

class Sandbox(unittest.TestCase):
    """A temporary HOME with a stand-in lpc that records its arguments, and stub tools (osascript, notify-send...)."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lp-openwith-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.stubs = os.path.join(self.tmp, "stubs")
        os.makedirs(self.home)
        os.makedirs(self.stubs)
        self.rec = os.path.join(self.tmp, "lpc-calls.txt")
        self.alerts = os.path.join(self.tmp, "alerts.txt")
        for tool in ("osascript", "notify-send", "zenity"):
            self.stub(os.path.join(self.stubs, tool), 'printf "%%s\\n" "$*" >> "%s"\n' % self.alerts)
        self.folder = os.path.join(self.tmp, "My Project (v2) & co")
        os.makedirs(self.folder)
        self.folder2 = os.path.join(self.tmp, "second folder")
        os.makedirs(self.folder2)
        self.file = os.path.join(self.folder2, "notes file.txt")
        open(self.file, "w").close()

    def stub(self, path, body):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("#!/bin/bash\n" + body)
        os.chmod(path, 0o755)
        return path

    def fake_lpc(self, path):
        return self.stub(path, 'for a in "$@"; do printf "%%s\\n" "$a" >> "%s"; done\n' % self.rec)

    def env(self, **extra):
        e = {"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin", "LANG": "C.UTF-8"}
        e.update(extra)
        return e

    def calls(self):
        if not os.path.exists(self.rec):
            return []
        with open(self.rec) as f:
            return f.read().splitlines()


SYSTEM_LPC_DIRS = ("/usr/local/bin/lpc", "/usr/bin/lpc", "/opt/homebrew/bin/lpc")


def other_lpc_installed():
    return any(os.path.exists(p) for p in SYSTEM_LPC_DIRS)


@unittest.skipIf(sys.platform == "win32", "nautilus / dolphin / .desktop integration: Linux file managers only")
class LinuxRuns(Sandbox):
    def test_nautilus_script_opens_selected_folders_and_parent_of_a_file(self):
        self.fake_lpc(os.path.join(self.home, ".local", "bin", "lpc"))
        sel = "\n".join([self.folder, self.folder2 + "/", self.file]) + "\n"
        r = subprocess.run([BASH, NAUTILUS], cwd=self.tmp, env=self.env(NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=sel),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [self.folder, self.folder2 + "/", self.folder2])

    def test_nautilus_script_nothing_selected_opens_current_folder(self):
        self.fake_lpc(os.path.join(self.home, ".local", "bin", "lpc"))
        r = subprocess.run([BASH, NAUTILUS], cwd=self.folder, env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([os.path.realpath(c) for c in self.calls()], [self.folder])

    def test_nautilus_script_uses_installer_config_and_relative_args(self):
        lpc = self.fake_lpc(os.path.join(self.tmp, "venv dir", "bin", "lpc"))
        os.makedirs(os.path.join(self.home, ".logicpacks"))
        with open(os.path.join(self.home, ".logicpacks", "open-with-lpc"), "w") as f:
            f.write(lpc + "\n")
        r = subprocess.run([BASH, NAUTILUS, os.path.basename(self.folder)], cwd=self.tmp, env=self.env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [self.folder])

    @unittest.skipIf(other_lpc_installed(), "an lpc is installed system-wide here")
    def test_nautilus_script_skips_the_printer_lpc_and_says_so(self):
        env = self.env(PATH=self.stubs + ":/usr/sbin:/usr/bin:/bin")
        r = subprocess.run([BASH, NAUTILUS, self.folder], cwd=self.tmp, env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 1)
        with open(self.alerts) as f:
            self.assertIn("lpc was not found", f.read())

    def run_installer(self, *args, **env):
        return subprocess.run([BASH, os.path.join(LINUX, "install-linux.sh")] + list(args),
                              env=self.env(XDG_DATA_HOME=os.path.join(self.home, "share"), **env),
                              capture_output=True, text=True, timeout=60)

    def test_installer_writes_entries_with_full_lpc_path_and_keeps_default_folder_app(self):
        lpc = self.fake_lpc(os.path.join(self.tmp, "my tools", "lpc"))
        mime_log = os.path.join(self.tmp, "xdg-mime.txt")
        self.stub(os.path.join(self.stubs, "xdg-mime"),
                  'echo "$*" >> "%s"\n[ "$1" = query ] && echo org.gnome.Nautilus.desktop\nexit 0\n' % mime_log)
        r = self.run_installer("--lpc", lpc)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        share = os.path.join(self.home, "share")
        app = os.path.join(share, "applications", "logicpacks.desktop")
        script = os.path.join(share, "nautilus", "scripts", "Open with LogicPacks")
        kf6 = os.path.join(share, "kio", "servicemenus", "logicpacks-open.desktop")
        kf5 = os.path.join(share, "kservices5", "ServiceMenus", "logicpacks-open.desktop")
        for p in (app, script, kf6, kf5):
            self.assertTrue(os.path.isfile(p), p)
        for p in (script, kf6, kf5):      # KDE 6 only loads executable service menus
            self.assertTrue(os.stat(p).st_mode & stat.S_IXUSR, p)
        e = parse_desktop(app)["Desktop Entry"]
        self.assertEqual(e["Exec"], '"%s" %%f' % lpc)
        self.assertEqual(desktop_exec_argv(e["Exec"]), [lpc, "%f"])
        a = parse_desktop(kf6)["Desktop Action openWithLogicPacks"]
        self.assertEqual(desktop_exec_argv(a["Exec"]), [lpc, "%f"])
        with open(os.path.join(self.home, ".logicpacks", "open-with-lpc")) as f:
            self.assertEqual(f.read().strip(), lpc)
        with open(mime_log) as f:
            self.assertEqual(f.read().splitlines(), ["query default inode/directory",
                                                     "default org.gnome.Nautilus.desktop inode/directory"])
        # Launch like a file manager: the desktop Exec line, the Dolphin action and the installed Nautilus script.
        self.assertEqual(launch_desktop_exec(e["Exec"], self.folder, self.env()).returncode, 0)
        self.assertEqual(launch_desktop_exec(a["Exec"], self.folder2, self.env()).returncode, 0)
        r = subprocess.run([script], cwd=self.tmp, env=self.env(NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=self.folder + "\n"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [self.folder, self.folder2, self.folder])
        # Uninstall removes exactly what it wrote.
        r = self.run_installer("--uninstall")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for p in (app, script, kf6, kf5, os.path.join(self.home, ".logicpacks", "open-with-lpc")):
            self.assertFalse(os.path.exists(p), p)

    def test_installer_plain_path_and_dry_run(self):
        lpc = self.fake_lpc(os.path.join(self.home, ".local", "bin", "lpc"))
        r = self.run_installer("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "share")))
        self.assertIn("would write", r.stdout)
        r = self.run_installer()            # found on its own in ~/.local/bin; no spaces, so no quotes
        self.assertEqual(r.returncode, 0, r.stderr)
        e = parse_desktop(os.path.join(self.home, "share", "applications", "logicpacks.desktop"))["Desktop Entry"]
        self.assertEqual(e["Exec"], "%s %%f" % lpc)
        self.assertEqual(self.run_installer("--bogus").returncode, 2)

    @unittest.skipIf(other_lpc_installed(), "an lpc is installed system-wide here")
    def test_installer_without_lpc_keeps_plain_exec(self):
        r = self.run_installer(PATH=self.stubs + ":/usr/sbin:/usr/bin:/bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lpc was not found", r.stderr)
        e = parse_desktop(os.path.join(self.home, "share", "applications", "logicpacks.desktop"))["Desktop Entry"]
        self.assertEqual(e["Exec"], "lpc %f")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".logicpacks", "open-with-lpc")))

    def test_shell_scripts_parse(self):
        for p in (NAUTILUS, os.path.join(LINUX, "install-linux.sh"), os.path.join(MAC, "install-quick-action.sh"),
                  os.path.join(MAC, "open-with-lpc.sh")):
            r = subprocess.run([BASH, "-n", p], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, p + r.stderr)
            self.assertTrue(os.access(p, os.X_OK), p + " is not executable")


# ---------- macOS ----------

def load_plist(*parts):
    with open(os.path.join(BUNDLE, "Contents", *parts), "rb") as f:
        return plistlib.load(f)


class MacPlists(unittest.TestCase):
    def test_info_plist_is_a_finder_service_for_folders(self):
        info = load_plist("Info.plist")
        (svc,) = info["NSServices"]
        self.assertEqual(svc["NSMenuItem"], {"default": "Open with LogicPacks"})
        self.assertEqual(svc["NSMessage"], "runWorkflowAsService")
        self.assertEqual(svc["NSSendFileTypes"], ["public.folder"])
        self.assertEqual(svc["NSRequiredContext"], {"NSApplicationIdentifier": "com.apple.finder"})

    def test_workflow_runs_one_shell_action_on_folders(self):
        wf = load_plist("document.wflow")
        meta = wf["workflowMetaData"]
        self.assertEqual(meta["workflowTypeIdentifier"], "com.apple.Automator.servicesMenu")
        self.assertEqual(meta["serviceInputTypeIdentifier"], "com.apple.Automator.fileSystemObject.folder")
        self.assertEqual(meta["serviceApplicationBundleID"], "com.apple.finder")
        (step,) = wf["actions"]
        act = step["action"]
        self.assertEqual(act["BundleIdentifier"], "com.apple.RunShellScript")
        p = act["ActionParameters"]
        self.assertEqual(p["shell"], "/bin/bash")
        self.assertEqual(p["inputMethod"], 1)        # as arguments: "$@" carries paths with spaces intact
        with open(os.path.join(MAC, "open-with-lpc.sh"), encoding="utf-8") as f:
            self.assertEqual(p["COMMAND_STRING"], f.read())

    def test_bundle_is_fresh(self):
        r = subprocess.run([sys.executable, os.path.join(MAC, "build_workflow.py"), "--check"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(shutil.which("plutil"), "plutil not installed")
    def test_plutil_lint(self):
        for name in ("Info.plist", "document.wflow"):
            r = subprocess.run(["plutil", "-lint", os.path.join(BUNDLE, "Contents", name)], capture_output=True,
                               text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class MacRuns(Sandbox):
    def run_action(self, *paths, **env):
        return subprocess.run([BASH, os.path.join(MAC, "open-with-lpc.sh")] + list(paths), env=self.env(**env),
                              capture_output=True, text=True, timeout=60)

    def test_action_opens_folders_and_parent_of_a_file(self):
        self.fake_lpc(os.path.join(self.home, ".local", "bin", "lpc"))
        r = self.run_action(self.folder, self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [self.folder, self.folder2])
        self.assertTrue(os.path.exists(os.path.join(self.home, ".logicpacks", "open-with.log")))

    def test_action_prefers_installer_config(self):
        self.fake_lpc(os.path.join(self.home, ".local", "bin", "lpc-other"))
        lpc = self.fake_lpc(os.path.join(self.tmp, "venv dir", "bin", "lpc"))
        os.makedirs(os.path.join(self.home, ".logicpacks"))
        with open(os.path.join(self.home, ".logicpacks", "open-with-lpc"), "w") as f:
            f.write(lpc + "\n")
        self.assertEqual(self.run_action(self.folder).returncode, 0)
        self.assertEqual(self.calls(), [self.folder])

    def test_action_reports_a_failing_lpc(self):
        self.stub(os.path.join(self.home, ".local", "bin", "lpc"), "echo boom >&2; exit 4\n")
        r = self.run_action(self.folder)
        self.assertEqual(r.returncode, 1)
        with open(self.alerts) as f:
            self.assertIn(self.folder, f.read())

    @unittest.skipIf(other_lpc_installed(), "an lpc is installed system-wide here")
    def test_action_never_runs_the_printer_lpc(self):
        # /usr/sbin/lpc is the macOS printer tool (always there on macOS); it must be skipped
        r = self.run_action(self.folder, PATH=self.stubs + ":/usr/sbin:/usr/bin:/bin")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.calls(), [])
        with open(self.alerts) as f:
            self.assertIn("lpc was not found", f.read())

    def installer(self, *args):
        return subprocess.run([BASH, os.path.join(MAC, "install-quick-action.sh")] + list(args), env=self.env(),
                              capture_output=True, text=True, timeout=60)

    @unittest.skipIf(sys.platform == "win32", "installs the macOS Finder Quick Action into ~/Library/Services: macOS only")
    def test_installer_into_a_temp_folder_and_back_out(self):
        real = os.path.expanduser("~/Library/Services/Open with LogicPacks.workflow")
        had_real = os.path.exists(real)
        dest = os.path.join(self.tmp, "Services dir")
        lpc = self.fake_lpc(os.path.join(self.tmp, "my tools", "lpc"))
        r = self.installer("--dest", dest, "--lpc", lpc, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(dest))
        r = self.installer("--dest", dest, "--lpc", lpc)
        self.assertEqual(r.returncode, 0, r.stderr)
        target = os.path.join(dest, "Open with LogicPacks.workflow")
        for name in ("Info.plist", "document.wflow"):
            with open(os.path.join(target, "Contents", name), "rb") as a, \
                    open(os.path.join(BUNDLE, "Contents", name), "rb") as b:
                self.assertEqual(a.read(), b.read())
        self.assertEqual(os.listdir(dest), ["Open with LogicPacks.workflow"])
        with open(os.path.join(self.home, ".logicpacks", "open-with-lpc")) as f:
            self.assertEqual(f.read().strip(), lpc)
        self.assertEqual(self.installer("--dest", dest, "--lpc", lpc).returncode, 0)    # reinstall replaces
        r = self.installer("--dest", dest, "--uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(target))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".logicpacks", "open-with-lpc")))
        self.assertEqual(self.installer("--nope").returncode, 2)
        self.assertEqual(os.path.exists(real), had_real)      # this Mac's own Services folder was not touched

    @unittest.skipUnless(sys.platform == "darwin" and os.path.exists("/usr/bin/automator"), "macOS automator only")
    def test_real_workflow_runs_in_automator(self):
        """Automator loads the installed bundle and runs its shell action with the folder (temp HOME + PATH reach it)."""
        dest = os.path.join(self.tmp, "Services")
        lpc = self.fake_lpc(os.path.join(self.home, ".local", "bin", "lpc"))
        self.assertEqual(self.installer("--dest", dest, "--lpc", lpc).returncode, 0)
        r = subprocess.run(["/usr/bin/automator", "-i", self.folder, os.path.join(dest, "Open with LogicPacks.workflow")],
                           env=self.env(), capture_output=True, text=True, timeout=180)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([os.path.realpath(c) for c in self.calls()], [self.folder])


if __name__ == "__main__":
    unittest.main()
