"""Windows 'Open with LogicPacks': .reg lint, PSScriptAnalyzer on the .ps1, and a Wine regedit round-trip.

Files: install/distros/integrations/windows/{open-with-lpc.reg, remove-open-with-lpc.reg, install-context-menu.ps1}.

- Static (always): a strict .reg linter. UTF-16LE with BOM and CRLF (what regedit exports), the 5.00 header, keys only
  under HKEY_CURRENT_USER\\Software\\Classes (no HKLM/HKCR/HKU anywhere), REG_SZ strings whose every backslash and quote is
  escaped, and command values that reach lpc as exactly [exe, folder] for folders with spaces and drive roots. The linter
  also rejects broken samples (so it is not vacuous) and passes the .reg twin of what the PowerShell script writes when
  lpc.exe sits under C:\\Program Files\\... . The .ps1 writes and removes the same two keys.
- PSScriptAnalyzer (when pwsh with the PSScriptAnalyzer module is found; LPC_PWSH=path/to/pwsh): no findings at any
  severity, syntax compatible with Windows PowerShell 5.1 and PowerShell 7; -DryRun install and -Uninstall -DryRun name
  the same keys.
- Wine (when `wine` is installed): a throwaway WINEPREFIX; regedit /S imports the .reg, `reg query` and regedit /E read
  it back value for value, remove-open-with-lpc.reg takes it all out again (reg query fails, the export and the prefix's
  user.reg hold no LogicPacks key), a neighbouring key survives, HKLM (system.reg) is never touched; the same for the
  spaced-path twin, twice-install / once-uninstall and uninstall-when-absent.
Nothing is written outside temporary folders.
"""
import importlib.util
import ntpath
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WIN = os.path.join(ROOT, "install", "distros", "integrations", "windows")
ADD_REG = os.path.join(WIN, "open-with-lpc.reg")
REMOVE_REG = os.path.join(WIN, "remove-open-with-lpc.reg")
PS1 = os.path.join(WIN, "install-context-menu.ps1")

HEADER = "Windows Registry Editor Version 5.00"
HKCU = "HKEY_CURRENT_USER"
CLASSES = HKCU + "\\Software\\Classes\\"
DIR_KEY = CLASSES + "Directory\\shell\\LogicPacks"
BG_KEY = CLASSES + "Directory\\Background\\shell\\LogicPacks"
FORBIDDEN_HIVES = ("HKEY_LOCAL_MACHINE", "HKLM", "HKEY_CLASSES_ROOT", "HKCR", "HKEY_USERS", "HKU\\",
                   "HKEY_CURRENT_CONFIG", "HKCC")
SPACED_LPC = r"C:\Program Files\LogicPacks Tools\lpc.exe"
FOLDERS = [r"C:\Users\Jo Doe\My Project", r"C:\code", r"C:\a b\c & d (1) %PATH%", r"\\server\share\team folder"]
ROOTS = ["C:\\", "D:\\"]


def _load_sibling(name):
    spec = importlib.util.spec_from_file_location("_lp_" + name, os.path.join(os.path.dirname(__file__), name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_OSI = _load_sibling("test_os_integrations")
win_argv = _OSI.win_argv          # Windows' own command-line splitting (CommandLineToArgvW rules)


def read(path):
    with open(path, "rb") as f:
        return f.read()


# ---------- the linter ----------

def lex_reg_string(s):
    """(value, problem) for a quoted .reg string token: only \\\\ and \\" escapes, no bare quote inside."""
    if len(s) < 2 or not (s.startswith('"') and s.endswith('"')):
        return None, "not a quoted string: %s" % s
    out, i, body = [], 0, s[1:-1]
    while i < len(body):
        c = body[i]
        if c == "\\":
            if i + 1 >= len(body) or body[i + 1] not in '\\"':
                return None, "unescaped backslash in %s (write \\\\)" % s
            out.append(body[i + 1])
            i += 2
            continue
        if c == '"':
            return None, "unescaped quote in %s (write \\\")" % s
        out.append(c)
        i += 1
    return "".join(out), None


def command_problems(cmd, background=True):
    """Why a shell\\...\\command value would not give lpc exactly [exe, folder] (empty list = fine). Drive roots
    (C:\\) only reach the Directory\\Background entry (a drive's own right-click menu is the Drive class)."""
    probs = []
    if "%V" not in cmd and "%1" not in cmd:
        return ["command has no %%V: %s" % cmd]
    exe = win_argv(cmd)[0]
    if not cmd.startswith('"') and " " in cmd.split('"')[0].strip():
        probs.append("executable path with a space is not quoted: %s" % cmd)
    if not re.search(r'"%V(\\\.)?"', cmd):
        probs.append("%%V is not wrapped in quotes: %s" % cmd)
    for folder in FOLDERS:
        argv = win_argv(cmd.replace("%V", folder))
        if len(argv) != 2 or argv[0] != exe or ntpath.normpath(argv[1]) != ntpath.normpath(folder):
            probs.append("folder %r reaches lpc as %r" % (folder, argv))
    for root in ROOTS if background else ():
        argv = win_argv(cmd.replace("%V", root))
        if len(argv) != 2 or '"' in argv[1] or ntpath.normpath(argv[1]) != root:
            probs.append("drive root %r reaches lpc as %r" % (root, argv))
    return probs


def lint_reg(data):
    """(problems, keys, deleted) for a .reg file's bytes. keys = {key: {name: value}} ('@' = default value)."""
    probs, keys, deleted = [], {}, []
    if data[:2] != b"\xff\xfe":
        probs.append("no UTF-16LE BOM (regedit writes FF FE)")
        body = data[3:] if data[:3] == b"\xef\xbb\xbf" else data
        try:
            text = body.decode("utf-16-le") if b"\x00" in body else body.decode("utf-8")
        except UnicodeDecodeError:
            return probs + ["not decodable"], keys, deleted
    else:
        try:
            text = data[2:].decode("utf-16-le")
        except UnicodeDecodeError:
            return probs + ["not valid UTF-16LE"], keys, deleted
    if text.replace("\r\n", "").count("\n") or text.replace("\r\n", "").count("\r"):
        probs.append("line ends are not all CRLF")
    if not text.endswith("\r\n"):
        probs.append("last line has no CRLF")
    if any(ord(c) > 127 for c in text):
        probs.append("non-ASCII text")
    upper = text.upper()
    for bad in FORBIDDEN_HIVES:
        if bad in upper:
            probs.append("mentions %s (HKCU only)" % bad.rstrip("\\"))
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[0] != HEADER:
        probs.append("first line is not %r" % HEADER)
    if len(lines) > 1 and lines[1] != "":
        probs.append("no blank line after the header")
    cur = None
    for n, line in enumerate(lines[1:], 2):
        if line != line.rstrip(" \t"):
            probs.append("line %d: trailing whitespace" % n)
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            m = re.match(r"^\[(-?)([^\\\]]+)\\([^\]]+)\]$", line)
            if not m:
                probs.append("line %d: bad key line %s" % (n, line))
                cur = None
                continue
            hive, path = m.group(2), m.group(3)
            full = hive + "\\" + path
            if hive != HKCU:
                probs.append("line %d: hive %s (HKCU only)" % (n, hive))
            if not full.startswith(CLASSES):
                probs.append("line %d: key outside HKCU\\Software\\Classes: %s" % (n, full))
            if path.endswith("\\") or "\\\\" in path or '"' in path:
                probs.append("line %d: malformed key path %s" % (n, full))
            if m.group(1):
                deleted.append(full)
                cur = None
            elif full in keys:
                probs.append("line %d: key twice %s" % (n, full))
                cur = keys[full]
            else:
                cur = keys[full] = {}
            continue
        m = re.match(r'^(@|"(?:[^"\\]|\\.)*")=(.*)$', line)
        if not m:
            probs.append("line %d: bad value line %s" % (n, line))
            continue
        if cur is None:
            probs.append("line %d: value outside an added key" % n)
            continue
        name = "@"
        if m.group(1) != "@":
            name, p = lex_reg_string(m.group(1))
            if p:
                probs.append("line %d: %s" % (n, p))
                continue
        rhs = m.group(2)
        if not rhs.startswith('"'):
            probs.append("line %d: only REG_SZ strings expected: %s" % (n, line))
            continue
        value, p = lex_reg_string(rhs)
        if p:
            probs.append("line %d: %s" % (n, p))
            continue
        if name in cur:
            probs.append("line %d: value twice %s" % (n, name))
        cur[name] = value
    for k, vals in keys.items():
        if k.endswith("\\command") and "@" in vals:
            bg = "\\Directory\\Background\\" in k
            probs += ["%s: %s" % (k, p) for p in command_problems(vals["@"], bg)]
    return probs, keys, deleted


# ---------- .reg twin of what install-context-menu.ps1 writes ----------

def ps1_text():
    with open(PS1, encoding="utf-8") as f:
        return f.read()


def ps1_var(text, name):
    m = re.search(r"^\$%s = (['\"])(.*)\1\s*$" % name, text, re.M)
    assert m, "missing $%s in install-context-menu.ps1" % name
    return m.group(2)


def reg_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def ps1_twin_reg(lpc):
    """The .reg that writes exactly what `install-context-menu.ps1 -LpcPath <lpc>` writes (UTF-16LE BOM, CRLF)."""
    t = ps1_text()
    menu = ps1_var(t, "MenuText")
    out = [HEADER, ""]
    for key_var, cmd_var in (("DirKey", "DirCommand"), ("BgKey", "BgCommand")):
        key = HKCU + "\\" + ps1_var(t, key_var)
        cmd = ps1_var(t, cmd_var).replace("{0}", lpc)
        out += ["[%s]" % key, "@=" + reg_quote(menu), '"Icon"=' + reg_quote(lpc + ",0"), "",
                "[%s\\command]" % key, "@=" + reg_quote(cmd), ""]
    return b"\xff\xfe" + "\r\n".join(out).encode("utf-16-le")


def ps1_twin_expected(lpc):
    t = ps1_text()
    menu = ps1_var(t, "MenuText")
    return {DIR_KEY: {"@": menu, "Icon": lpc + ",0"}, DIR_KEY + "\\command": {"@": '"%s" "%%V"' % lpc},
            BG_KEY: {"@": menu, "Icon": lpc + ",0"}, BG_KEY + "\\command": {"@": '"%s" "%%V\\."' % lpc}}


def to_reg(text):
    return b"\xff\xfe" + text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le")


GOOD = HEADER + "\n\n[%s]\n@=\"Open with LogicPacks\"\n\n[%s\\command]\n@=\"lpc.exe \\\"%%V\\\"\"\n" % (DIR_KEY, DIR_KEY)


class RegLint(unittest.TestCase):
    def test_shipped_reg_files_are_clean(self):
        for path in (ADD_REG, REMOVE_REG):
            probs, _, _ = lint_reg(read(path))
            self.assertEqual(probs, [], os.path.basename(path))

    def test_add_writes_exactly_the_two_entries(self):
        _, keys, deleted = lint_reg(read(ADD_REG))
        self.assertEqual(deleted, [])
        self.assertEqual(keys, {DIR_KEY: {"@": "Open with LogicPacks"}, DIR_KEY + "\\command": {"@": 'lpc.exe "%V"'},
                                BG_KEY: {"@": "Open with LogicPacks"}, BG_KEY + "\\command": {"@": 'lpc.exe "%V\\."'}})

    def test_remove_is_the_mirror_of_add(self):
        _, added, _ = lint_reg(read(ADD_REG))
        _, keys, deleted = lint_reg(read(REMOVE_REG))
        self.assertEqual(keys, {})
        self.assertEqual(sorted(deleted), sorted([DIR_KEY, BG_KEY]))
        for k in added:
            self.assertTrue(any(k == d or k.startswith(d + "\\") for d in deleted), k)
        for d in deleted:
            self.assertIn(d, added)     # never deletes something add did not write

    def test_linter_accepts_a_good_sample(self):
        self.assertEqual(lint_reg(to_reg(GOOD))[0], [])

    def test_linter_rejects_broken_samples(self):
        cases = {
            "no UTF-16LE BOM": GOOD.replace("\n", "\r\n").encode("ascii"),
            "not all CRLF": b"\xff\xfe" + GOOD.encode("utf-16-le"),
            "HKEY_LOCAL_MACHINE": to_reg(GOOD.replace(HKCU, "HKEY_LOCAL_MACHINE")),
            "HKEY_CLASSES_ROOT": to_reg(GOOD.replace(CLASSES, "HKEY_CLASSES_ROOT\\")),
            "outside HKCU\\Software\\Classes": to_reg(GOOD.replace("Software\\Classes\\", "Software\\")),
            "unescaped backslash": to_reg(GOOD.replace('lpc.exe \\"%V\\"', 'C:\\\\Tools\\lpc.exe \\"%V\\"')),
            "unescaped quote": to_reg(GOOD.replace('\\"%V\\"', '"%V"')),
            "quotes": to_reg(GOOD.replace('\\"%V\\"', "%V")),                     # %V unquoted: spaces split it
            "not quoted": to_reg(GOOD.replace("lpc.exe", "C:\\\\Program Files\\\\lpc.exe")),
            "REG_SZ": to_reg(GOOD.replace('@="Open with LogicPacks"', '@=dword:00000001')),
            "first line": to_reg(GOOD.replace(HEADER, "REGEDIT4")),
            "drive root": to_reg(GOOD.replace("Directory\\shell", "Directory\\Background\\shell")),  # "%V" at C:\
        }
        for want, data in cases.items():
            probs = lint_reg(data)[0]
            self.assertTrue(any(want.lower() in p.lower() for p in probs), "%s not caught: %r" % (want, probs))

    def test_spaced_lpc_path_twin_of_the_ps1_is_clean(self):
        data = ps1_twin_reg(SPACED_LPC)
        probs, keys, _ = lint_reg(data)
        self.assertEqual(probs, [])
        self.assertEqual(keys, ps1_twin_expected(SPACED_LPC))
        raw = data[2:].decode("utf-16-le")
        self.assertIn('@="\\"C:\\\\Program Files\\\\LogicPacks Tools\\\\lpc.exe\\" \\"%V\\""', raw)
        for folder in FOLDERS:
            self.assertEqual(win_argv(keys[DIR_KEY + "\\command"]["@"].replace("%V", folder)), [SPACED_LPC, folder])


class Ps1Static(unittest.TestCase):
    def test_writes_and_removes_the_same_keys(self):
        t = ps1_text()
        written = re.findall(r"^Write-MenuEntry -Key \$(\w+)", t, re.M)
        removed = re.findall(r"^\s+Clear-MenuEntry -Key \$(\w+)", t, re.M)
        self.assertEqual(sorted(written), ["BgKey", "DirKey"])
        self.assertEqual(sorted(removed), sorted(written))
        self.assertEqual(HKCU + "\\" + ps1_var(t, "DirKey"), DIR_KEY)
        self.assertEqual(HKCU + "\\" + ps1_var(t, "BgKey"), BG_KEY)

    def test_per_user_only_and_plain(self):
        t = ps1_text()
        t.encode("ascii")   # no BOM question for Windows PowerShell 5.1
        self.assertIn("[Microsoft.Win32.Registry]::CurrentUser", t)
        for bad in FORBIDDEN_HIVES + ("LocalMachine", "ClassesRoot", "Registry::", "Invoke-Expression", "iex "):
            self.assertNotIn(bad.lower(), t.lower())


def find_pwsh():
    p = os.environ.get("LPC_PWSH") or shutil.which("pwsh") or shutil.which("powershell")
    if not p:
        return None
    r = subprocess.run([p, "-NoProfile", "-Command",
                        "if (Get-Module -ListAvailable PSScriptAnalyzer) { exit 0 } else { exit 4 }"],
                       capture_output=True, text=True, timeout=180, env=pwsh_env())
    return p if r.returncode == 0 else None


def pwsh_env():
    return dict(os.environ, DOTNET_SYSTEM_GLOBALIZATION_INVARIANT="1", NO_COLOR="1",
                POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off")


PWSH = find_pwsh()


@unittest.skipUnless(PWSH, "pwsh with the PSScriptAnalyzer module not found (LPC_PWSH=path/to/pwsh)")
class Ps1Analyzer(unittest.TestCase):
    def ps(self, *args):
        return subprocess.run([PWSH, "-NoProfile", *args], capture_output=True, text=True, timeout=300, env=pwsh_env())

    def test_script_analyzer_has_no_findings(self):
        script = PS1.replace("'", "''")
        cmd = ("Import-Module PSScriptAnalyzer; "
               "$s = @{ IncludeDefaultRules = $true; Rules = @{ PSUseCompatibleSyntax = @{ Enable = $true; "
               "TargetVersions = @('5.1', '7.0') } } }; "
               "$r = @(Invoke-ScriptAnalyzer -Path '%s' -Severity Information,Warning,Error -Settings $s); "
               "'PSSA ' + (Get-Module PSScriptAnalyzer).Version.ToString() + ' findings=' + $r.Count; "
               "$r | ForEach-Object { $_.RuleName + ' ' + $_.Severity + ' line ' + $_.Line + ': ' + $_.Message }; "
               "exit $r.Count" % script)
        r = self.ps("-Command", cmd)
        self.assertIn("findings=0", r.stdout, r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_dry_run_install_and_uninstall_name_the_same_keys(self):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "Program Files", "LogicPacks Tools", "lpc.exe")
            os.makedirs(os.path.dirname(fake))
            open(fake, "w").close()
            r = self.ps("-File", PS1, "-LpcPath", fake, "-DryRun")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            wrote = re.findall(r"^would write HKCU\\(\S+)\\command = (.*)$", r.stdout, re.M)
            u = self.ps("-File", PS1, "-Uninstall", "-DryRun")
            self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
            removed = re.findall(r"^would remove HKCU\\(\S+)$", u.stdout, re.M)
            self.assertEqual(sorted(k for k, _ in wrote), sorted(removed))
            self.assertEqual(sorted(HKCU + "\\" + k for k in removed), sorted([DIR_KEY, BG_KEY]))
            real = os.path.abspath(fake)     # Resolve-Path keeps symlinks (macOS /var -> /private/var)
            self.assertEqual(dict(wrote)[DIR_KEY[len(HKCU) + 1:]], '"%s" "%%V"' % real)
            self.assertEqual(dict(wrote)[BG_KEY[len(HKCU) + 1:]], '"%s" "%%V\\."' % real)


# ---------- Wine ----------

WINE = shutil.which("wine") or shutil.which("wine64")


def wine_tool(name):
    for d in (os.path.dirname(WINE), os.path.dirname(os.path.realpath(WINE))):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return shutil.which(name)


@unittest.skipUnless(WINE, "wine not installed")
class WineRoundTrip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lp-openwith-wine-")
        cls.env = dict(os.environ, WINEPREFIX=os.path.join(cls.tmp, "prefix"), WINEDEBUG="-all",
                       WINEDLLOVERRIDES="mscoree,mshtml=", WINEARCH=os.environ.get("WINEARCH", "win64"),
                       MVK_CONFIG_LOG_LEVEL="0")
        cls.env.pop("DISPLAY", None)
        cls.log = []
        r = cls.run_wine("wineboot", "-i", timeout=300)
        cls.flush()
        if not os.path.exists(os.path.join(cls.env["WINEPREFIX"], "user.reg")):
            cls.tearDownClass()
            raise unittest.SkipTest("wineboot made no prefix: %s" % r.stdout[-500:])
        cls.system_before = cls.hive("system.reg")

    @classmethod
    def tearDownClass(cls):
        ws = wine_tool("wineserver")
        if ws:
            subprocess.run([ws, "-k"], env=cls.env, capture_output=True, timeout=60)
        shutil.rmtree(cls.tmp, ignore_errors=True)
        out = os.environ.get("LPC_WINE_LOG")
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write("\n".join(cls.log) + "\n")

    @classmethod
    def run_wine(cls, *args, timeout=120):
        t0 = time.monotonic()
        # Output goes to a file, not a pipe: wine's helper processes (services, winedevice) inherit the handle and
        # would hold a pipe open for seconds after the command itself is done.
        with tempfile.TemporaryFile(dir=cls.tmp) as f:
            r = subprocess.run([WINE, *args], cwd=cls.tmp, env=cls.env, stdin=subprocess.DEVNULL, stdout=f,
                               stderr=subprocess.STDOUT, timeout=timeout)
            f.seek(0)
            out = f.read().decode("utf-8", "replace")
        cls.log.append("$ wine %s -> %d (%.1fs)%s" % (" ".join(args), r.returncode, time.monotonic() - t0,
                                                     ("\n" + out.strip()) if out.strip() else ""))
        return subprocess.CompletedProcess(r.args, r.returncode, out, "")

    @classmethod
    def flush(cls):
        """Stop wineserver so it writes the hives to user.reg / system.reg, then start it again, persistent: a wine
        call then takes ~0.1 s instead of a cold ~6 s server + services start each time."""
        ws = wine_tool("wineserver")
        if ws:
            t0 = time.monotonic()
            subprocess.run([ws, "-k"], env=cls.env, capture_output=True, timeout=120)
            subprocess.run([ws, "-w"], env=cls.env, capture_output=True, timeout=120)
            subprocess.run([ws, "-p"], env=cls.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)     # no pipes: the daemon would outlive them
            cls.log.append("$ wineserver -k; -w; -p (%.1fs)" % (time.monotonic() - t0))

    @classmethod
    def hive(cls, name):
        with open(os.path.join(cls.env["WINEPREFIX"], name), "rb") as f:
            return f.read().decode("utf-8", "replace")

    def put(self, name, data):
        with open(os.path.join(self.tmp, name), "wb") as f:
            f.write(data)
        return name

    def import_reg(self, data, name):
        r = self.run_wine("regedit", "/S", self.put(name, data))
        self.assertEqual(r.returncode, 0, r.stdout)

    def exported(self):
        """LogicPacks keys and values as regedit /E writes them back (UTF-16LE .reg), parsed strictly."""
        out = os.path.join(self.tmp, "export.reg")
        if os.path.exists(out):
            os.remove(out)
        r = self.run_wine("regedit", "/E", "export.reg", HKCU + "\\Software\\Classes\\Directory")
        self.assertEqual(r.returncode, 0, r.stdout)
        data = read(out)
        self.assertEqual(data[:2], b"\xff\xfe", "Wine's export is UTF-16LE with a BOM too")
        lines = data[2:].decode("utf-16-le").replace("\r\n", "\n").split("\n")
        keys, cur = {}, None
        for line in lines[1:]:
            if line.startswith("["):
                name = line[1:-1]
                cur = keys.setdefault(name, {}) if "\\LogicPacks" in name else None
            elif cur is not None and "=" in line:
                m = re.match(r'^(@|"(?:[^"\\]|\\.)*")=(".*")$', line)
                self.assertIsNotNone(m, "unexpected value in export: " + line)
                name = "@" if m.group(1) == "@" else lex_reg_string(m.group(1))[0]
                cur[name] = lex_reg_string(m.group(2))[0]
        return keys, data[2:].decode("utf-16-le")

    def query(self, key):
        """Default value of one key via `reg query /ve`, or None when reg says the key is not there."""
        r = self.run_wine("reg", "query", key.replace(HKCU, "HKCU", 1), "/ve")
        if r.returncode != 0:
            return None
        m = re.search(r"^\s+\S.*?\s{4}REG_SZ\s{4}(.*?)\r?$", r.stdout, re.M)
        return m.group(1) if m else ""

    def tree(self):
        """{key: {name: value}} under HKCU\\Software\\Classes\\Directory from one `reg query /s` ('@' = default)."""
        r = self.run_wine("reg", "query", "HKCU\\Software\\Classes\\Directory", "/s")
        keys, cur = {}, None
        for line in r.stdout.splitlines():
            line = line.rstrip("\r")
            if line.startswith("HKEY_"):
                cur = keys.setdefault(line.strip(), {})
                continue
            m = re.match(r"^\s+(\S.*?)\s{4}(REG_\w+)\s{4}(.*)$", line)
            if m and cur is not None:
                cur["@" if m.group(1) == "(Default)" else m.group(1)] = m.group(3)
        return keys

    def logicpacks_tree(self):
        return {k: v for k, v in self.tree().items() if "\\LogicPacks" in k}

    def assert_gone(self):
        self.assertEqual(self.logicpacks_tree(), {})
        self.assertIsNone(self.query(DIR_KEY), "reg query still finds " + DIR_KEY)
        keys, raw = self.exported()
        self.assertEqual(keys, {})
        self.assertNotIn("LogicPacks", raw)
        self.flush()
        self.assertNotIn("LogicPacks", self.hive("user.reg"))
        self.assertNotIn("LogicPacks", self.hive("system.reg"))

    def round_trip(self, add, expected, name):
        self.import_reg(add, name + "-add.reg")
        self.assertEqual(self.logicpacks_tree(), expected)                    # reg query /s
        self.assertEqual(self.query(BG_KEY + "\\command"), expected[BG_KEY + "\\command"]["@"])
        keys, _ = self.exported()                                             # regedit /E
        self.assertEqual(keys, expected)
        self.flush()
        self.assertIn("LogicPacks", self.hive("user.reg"))          # the hive check below is not vacuous
        self.assertNotIn("LogicPacks", self.hive("system.reg"))     # HKCU only: nothing in HKLM
        self.import_reg(read(REMOVE_REG), name + "-remove.reg")
        self.assert_gone()

    def test_1_shipped_reg_install_query_uninstall(self):
        _, expected, _ = lint_reg(read(ADD_REG))
        neighbour = CLASSES + "Directory\\shell\\KeepMe"
        r = self.run_wine("reg", "add", neighbour.replace(HKCU, "HKCU", 1), "/ve", "/d", "neighbour", "/f")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.round_trip(read(ADD_REG), expected, "shipped")
        self.assertEqual(self.tree().get(neighbour), {"@": "neighbour"}, "uninstall must only remove LogicPacks keys")
        self.run_wine("reg", "delete", neighbour.replace(HKCU, "HKCU", 1), "/f")

    def test_2_spaced_lpc_path_twin_of_the_ps1(self):
        self.round_trip(ps1_twin_reg(SPACED_LPC), ps1_twin_expected(SPACED_LPC), "ps1twin")

    def test_3_install_twice_uninstall_once_and_uninstall_when_absent(self):
        self.import_reg(read(ADD_REG), "twice-1.reg")
        self.import_reg(read(ADD_REG), "twice-2.reg")
        _, expected, _ = lint_reg(read(ADD_REG))
        self.assertEqual(self.exported()[0], expected)
        self.import_reg(read(REMOVE_REG), "once.reg")
        self.assert_gone()
        self.import_reg(read(REMOVE_REG), "again.reg")      # nothing to remove: still fine, still clean
        self.assert_gone()

    def test_4_hklm_untouched(self):
        self.flush()
        before = [l for l in self.system_before.splitlines() if "Directory\\\\shell" in l or "LogicPacks" in l]
        after = [l for l in self.hive("system.reg").splitlines() if "Directory\\\\shell" in l or "LogicPacks" in l]
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
