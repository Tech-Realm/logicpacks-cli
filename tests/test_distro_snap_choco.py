"""Chocolatey package and snapcraft.yaml for lpc (install/distros/chocolatey; snap/snapcraft.yaml + install/distros/snap docs).

- lpc.nuspec parses as nuspec XML with the fields the Chocolatey community feed needs; its version is lp.__version__.
- chocolateyinstall.ps1 / chocolateyuninstall.ps1 stay PowerShell 5.1 safe (a small lint: no ternary, ??, ?., &&, ||,
  -Parallel, PS6+ only parameters, non-ASCII bytes; balanced brackets) and change nothing system-wide beyond the shims.
- snapcraft.yaml (parsed with a small YAML subset parser, no PyYAML) has the core24 / python plugin / classic keys and
  its apps point at console scripts of this package; the README explains classic confinement.
- End to end: when PowerShell (pwsh, or $LPC_TEST_PWSH) is present, the real install and uninstall scripts run with
  Chocolatey's helpers stubbed and fake uv.exe / python.exe on PATH, for both the uv and the pip path. When uv is present,
  `uv tool install` of this source tree (what the choco uv path and the snap python plugin do) gives a working
  logicpacks command.
- Packed files: install/distros/pack-in-containers.sh packs the snap and the nupkg in containers, then runs this file
  with LPC_TEST_CHOCO_NUPKG (the .nupkg: its contents are checked and the PowerShell end to end runs the nupkg's own
  scripts) and LPC_TEST_SNAP_ROOT (the unpacked snap: meta/snap.yaml, apps, venv). LPC_TEST_REQUIRE_PACKED=1 turns
  those skips into failures. The pack scripts themselves are checked here too (syntax, pins, refusals).
"""
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import zipfile
import unittest
import xml.etree.ElementTree as ET
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHOCO = os.path.join(ROOT, "install", "distros", "chocolatey")
sys.path.insert(0, os.path.join(ROOT, "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)
SNAP = os.path.join(ROOT, "install", "distros", "snap")  # README (docs)
SNAPCRAFT_YAML = os.path.join(ROOT, "snap", "snapcraft.yaml")  # recipe: at the repo root so snapcraft mounts it
INSTALL_PS1 = os.path.join(CHOCO, "tools", "chocolateyinstall.ps1")
UNINSTALL_PS1 = os.path.join(CHOCO, "tools", "chocolateyuninstall.ps1")
NS = "{http://schemas.microsoft.com/packaging/2015/06/nuspec.xsd}"
PACK_SH = os.path.join(ROOT, "install", "distros", "pack-in-containers.sh")
PACK_REMOTE_SH = os.path.join(ROOT, "install", "distros", "pack-remote.sh")
PACKED_NUPKG = os.environ.get("LPC_TEST_CHOCO_NUPKG", "")
PACKED_SNAP_ROOT = os.environ.get("LPC_TEST_SNAP_ROOT", "")
REQUIRE_PACKED = os.environ.get("LPC_TEST_REQUIRE_PACKED") == "1"
SNAP_APP_RE = r"^bin/python3 \$SNAP/bin/([A-Za-z0-9_.-]+)$"  # the snap's own interpreter, see snap/snapcraft.yaml


def lp_version():
    with open(os.path.join(ROOT, "lp", "__init__.py"), encoding="utf-8") as f:
        return re.search(r'__version__\s*=\s*"([^"]+)"', f.read()).group(1)


def console_scripts():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"^\[project\.scripts\]\s*$(.*?)(?=^\[|\Z)", text, re.M | re.S)
    return set(re.findall(r'^\s*([A-Za-z0-9_.-]+)\s*=', m.group(1), re.M)) if m else set()


# ---------------------------------------------------------------- PowerShell 5.1 lint

def ps_code_only(src):
    """Return src with comments and string contents blanked (same length), keeping code inside "$( ... )"."""
    out = list(src)
    n = len(src)
    i = 0
    stack = ["code"]  # code | dq | sub (code inside "$(...)"; depth tracked in parallel list)
    depth = [0]

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        mode = stack[-1]
        c = src[i]
        if mode in ("code", "sub"):
            if src.startswith("<#", i):
                j = src.find("#>", i + 2)
                j = n if j < 0 else j + 2
                blank(i, j)
                i = j
            elif c == "#":
                j = src.find("\n", i)
                j = n if j < 0 else j
                blank(i, j)
                i = j
            elif src.startswith("@'", i) and src[i + 2:i + 3] in ("\n", "\r"):
                j = src.find("\n'@", i)
                j = n if j < 0 else j + 3
                blank(i, j)
                i = j
            elif src.startswith('@"', i) and src[i + 2:i + 3] in ("\n", "\r"):
                j = src.find('\n"@', i)
                j = n if j < 0 else j + 3
                blank(i, j)
                i = j
            elif c == "'":
                j = i + 1
                while j < n:
                    if src[j] == "'" and src[j + 1:j + 2] == "'":
                        j += 2
                        continue
                    if src[j] == "'":
                        break
                    j += 1
                blank(i, min(j + 1, n))
                i = j + 1
            elif c == '"':
                out[i] = " "
                stack.append("dq")
                depth.append(0)
                i += 1
            elif mode == "sub" and c == "(":
                depth[-1] += 1
                i += 1
            elif mode == "sub" and c == ")":
                depth[-1] -= 1
                if depth[-1] == 0:
                    out[i] = " "
                    stack.pop()
                    depth.pop()
                i += 1
            else:
                i += 1
        else:  # dq
            if c == "`":
                blank(i, min(i + 2, n))
                i += 2
            elif c == '"' and src[i + 1:i + 2] == '"':
                blank(i, i + 2)
                i += 2
            elif c == '"':
                out[i] = " "
                stack.pop()
                depth.pop()
                i += 1
            elif src.startswith("$(", i):
                out[i] = " "
                out[i + 1] = " "
                stack.append("sub")
                depth.append(1)
                i += 2
            else:
                if c != "\n":
                    out[i] = " "
                i += 1
    return "".join(out)


PS51_RULES = [
    (r"\?\?", "null-coalescing ?? / ??= (PowerShell 7+)"),
    (r"[\w\)\]\}]\?[\.\[]", "null-conditional ?. / ?[ (PowerShell 7+)"),
    (r"[^|\s]\s+\?\s[^{\n]*?\s:\s", "ternary a ? b : c (PowerShell 7+)"),
    (r"&&", "pipeline chain && (PowerShell 7+)"),
    (r"\|\|", "pipeline chain || (PowerShell 7+)"),
    (r"-Parallel\b", "ForEach-Object -Parallel (PowerShell 7+)"),
    (r"-AsHashtable\b", "ConvertFrom-Json -AsHashtable (PowerShell 6+)"),
    (r"-AdditionalChildPath\b", "Join-Path -AdditionalChildPath (PowerShell 6+)"),
    (r"\$PSStyle\b", "$PSStyle (PowerShell 7.2+)"),
    (r"\$Is(Windows|Linux|MacOS|CoreCLR)\b", "$IsWindows/$IsLinux/$IsMacOS (undefined in 5.1)"),
]


def ps51_problems(src):
    problems = []
    if any(ord(ch) > 127 for ch in src):
        problems.append("non-ASCII text (5.1 reads BOM-less UTF-8 as ANSI)")
    code = ps_code_only(src)
    for rx, why in PS51_RULES:
        for m in re.finditer(rx, code):
            line = code.count("\n", 0, m.start()) + 1
            problems.append("line %d: %s" % (line, why))
    for o, c in ("()", "{}", "[]"):
        if code.count(o) != code.count(c):
            problems.append("unbalanced %s%s: %d vs %d" % (o, c, code.count(o), code.count(c)))
    return problems


# ---------------------------------------------------------------- small YAML subset parser

def _scalar(v):
    v = v.strip()
    if v == "":
        return None
    if (v[0] == v[-1]) and v[0] in "'\"" and len(v) >= 2:
        return v[1:-1]
    if v.startswith("[") and v.endswith("]"):
        return [_scalar(x) for x in v[1:-1].split(",") if x.strip()]
    if v in ("true", "false"):
        return v == "true"
    return v


def _closed(v):
    """A quoted scalar that starts with ' or " ends on this text (doubled '' and escaped \\" do not close it)."""
    q, body = v[0], v[1:]
    body = body.replace("''", "") if q == "'" else body.replace("\\\\", "").replace('\\"', "")
    return body.endswith(q)


def _strip_comment(line):
    q = None
    for k, ch in enumerate(line):
        if q:
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
        elif ch == "#" and (k == 0 or line[k - 1] in " \t"):
            return line[:k].rstrip()
    return line.rstrip()


def parse_yaml(text):
    """Mappings, lists of scalars or one-line mappings, block scalars (| and >), inline [a, b] lists."""
    raw = text.splitlines()
    lines = [(len(l) - len(l.lstrip(" ")), _strip_comment(l).strip(), l) for l in raw]

    def next_content(i):
        while i < len(lines) and not lines[i][1]:
            i += 1
        return i

    def block(i, indent):
        i = next_content(i)
        if i < len(lines) and lines[i][1].startswith("- "):
            return seq(i, indent)
        return mapping(i, indent)

    def seq(i, indent):
        items = []
        while True:
            i = next_content(i)
            if i >= len(lines) or lines[i][0] != indent or not lines[i][1].startswith("- "):
                return items, i
            body = lines[i][1][2:].strip()
            m = re.match(r"^([^:'\"]+):(?:\s+(.*))?$", body)
            items.append({m.group(1).strip(): _scalar(m.group(2) or "")} if m else _scalar(body))
            i += 1

    def mapping(i, indent):
        out = {}
        while True:
            i = next_content(i)
            if i >= len(lines) or lines[i][0] != indent or lines[i][1].startswith("- "):
                return out, i
            ind, content, _ = lines[i]
            m = re.match(r"^([^:]+?):(?:\s+(.*))?$", content)
            if not m:
                raise ValueError("line %d: not a key: %r" % (i + 1, content))
            key, rest = m.group(1).strip(), (m.group(2) or "").strip()
            if key in out:
                raise ValueError("line %d: duplicate key %r" % (i + 1, key))
            i += 1
            if rest in ("|", ">", "|-", ">-"):
                buf = []
                while i < len(lines) and (not lines[i][2].strip() or lines[i][0] > indent):
                    buf.append(lines[i][2])
                    i += 1
                pad = min((len(b) - len(b.lstrip(" ")) for b in buf if b.strip()), default=0)
                out[key] = "\n".join(b[pad:] for b in buf).strip("\n") + "\n"
            elif rest[:1] in ("'", '"') and not _closed(rest):
                # a long quoted scalar folded over more lines (snapcraft writes meta/snap.yaml that way at 80 columns)
                parts = [rest]
                while i < len(lines) and lines[i][0] > indent and not _closed(" ".join(parts)):
                    parts.append(lines[i][2].strip())
                    i += 1
                if not _closed(" ".join(parts)):
                    raise ValueError("line %d: unterminated quoted value for %r" % (i, key))
                out[key] = _scalar(" ".join(parts))
            elif rest:
                out[key] = _scalar(rest)
            else:
                j = next_content(i)
                if j < len(lines) and (lines[j][0] > indent or (lines[j][0] == indent and lines[j][1].startswith("- "))):
                    out[key], i = block(j, lines[j][0])
                else:
                    out[key] = None
        return out, i

    doc, end = block(0, 0)
    end = next_content(end)
    if end < len(lines):
        raise ValueError("line %d: unexpected indentation: %r" % (end + 1, lines[end][1]))
    return doc


# ---------------------------------------------------------------- tests

class TestNuspec(unittest.TestCase):
    def setUp(self):
        self.tree = ET.parse(os.path.join(CHOCO, "lpc.nuspec"))
        self.meta = self.tree.getroot().find(NS + "metadata")

    def field(self, name):
        el = self.meta.find(NS + name)
        return (el.text or "").strip() if el is not None else ""

    def test_root_and_required_fields(self):
        self.assertEqual(self.tree.getroot().tag, NS + "package")
        self.assertIsNotNone(self.meta)
        for name in ("id", "version", "title", "authors", "owners", "description", "summary", "tags",
                     "projectUrl", "packageSourceUrl", "licenseUrl", "requireLicenseAcceptance"):
            self.assertTrue(self.field(name), "nuspec <%s> is missing or empty" % name)
        self.assertEqual(self.field("id"), "lpc")
        self.assertRegex(self.field("id"), r"^[a-z0-9][a-z0-9.-]*$")  # community feed: lowercase ids
        self.assertNotIn(",", self.field("tags"))  # tags are space separated
        self.assertGreaterEqual(len(self.field("description")), 30)
        for name in ("projectUrl", "packageSourceUrl", "licenseUrl", "projectSourceUrl", "docsUrl", "bugTrackerUrl"):
            v = self.field(name)
            if v:
                self.assertTrue(v.startswith("https://"), name)
                self.assertEqual(banned_words.found(v), [], name)

    def test_version_matches_package(self):
        self.assertEqual(self.field("version"), lp_version())

    def test_files_ship_the_tools_folder(self):
        files = self.tree.getroot().find(NS + "files")
        self.assertIsNotNone(files)
        srcs = [(f.get("src"), f.get("target")) for f in files.findall(NS + "file")]
        self.assertIn(("tools\\**", "tools"), srcs)
        self.assertTrue(os.path.isfile(INSTALL_PS1))
        self.assertTrue(os.path.isfile(UNINSTALL_PS1))


class TestPs51Lint(unittest.TestCase):
    def test_lint_catches_ps7_syntax(self):
        bad = {
            "$a = $b ? 1 : 2": "ternary",
            "$a = $b ?? 'x'": "??",
            "$a ??= 3": "??",
            "${a}?.Name": "null-conditional",
            "git status && echo ok": "&&",
            "git status || echo no": "||",
            "1..3 | ForEach-Object -Parallel { $_ }": "-Parallel",
            "$j | ConvertFrom-Json -AsHashtable": "AsHashtable",
            "if ($IsWindows) { }": "IsWindows",
            "if ($a) { ": "unbalanced",
            "Write-Host 'caf\u00e9'": "non-ASCII",
        }
        for src, word in bad.items():
            probs = ps51_problems(src + "\n")
            self.assertTrue(any(word in p for p in probs), "%r not caught: %r" % (src, probs))

    def test_lint_ignores_strings_comments_and_aliases(self):
        ok = textwrap.dedent('''\
            # a ? b : c && d || e ?? f
            <# block ?? comment #>
            $s = 'a ? b : c && d'
            $t = "x ?? y $(Get-Date -Format 'yyyy') `"q && r`" done"
            $u = "$(& python -c "import os; print('a ?? b')" 2>$null)"
            Get-ChildItem | ? { $_.Name -like '*.ps1' } | % { $_ }
            $IsSystem = [Security.Principal.WindowsIdentity]::GetCurrent().IsSystem
            ''')
        self.assertEqual(ps51_problems(ok), [])

    def test_choco_scripts_are_ps51_safe(self):
        for path in (INSTALL_PS1, UNINSTALL_PS1):
            with open(path, "rb") as f:
                data = f.read()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"), "%s: keep it ASCII without BOM" % path)
            self.assertEqual(ps51_problems(data.decode("ascii", errors="replace")), [], path)

    def test_no_system_wide_changes_beyond_shims(self):
        with open(INSTALL_PS1, encoding="ascii") as f:
            inst = f.read()
        with open(UNINSTALL_PS1, encoding="ascii") as f:
            uninst = f.read()
        code = ps_code_only(inst) + ps_code_only(uninst)
        for rx in (r"Machine", r"HKLM:", r"Install-ChocolateyPath", r"New-Service", r"Register-ScheduledTask",
                   r"Install-ChocolateyPackage", r"Install-ChocolateyEnvironmentVariable", r"Start-ChocolateyProcessAsAdmin",
                   r"--system\b", r"Program Files", r"SetEnvironmentVariable"):
            self.assertIsNone(re.search(rx, code, re.I), "system-wide change: %s" % rx)
        self.assertIn("'--user'", inst)
        self.assertIn("'tool', 'install'", inst)
        self.assertIn("Install-BinFile", inst)
        self.assertIn("Uninstall-BinFile", uninst)
        self.assertIn("'tool', 'uninstall'", uninst)
        self.assertIn("'pip', 'uninstall'", uninst)
        self.assertIn("$ErrorActionPreference = 'Stop'", inst)


class TestSnapcraft(unittest.TestCase):
    def setUp(self):
        with open(SNAPCRAFT_YAML, encoding="utf-8") as f:
            self.text = f.read()
        self.y = parse_yaml(self.text)

    def test_parser_subset(self):
        doc = parse_yaml("a: 1\nb:\n  - x\n  - k: v\nc: |\n  line1\n  line2\nd:\n  e: '2'\n  f:\ng: [p, q]\n")
        self.assertEqual(doc, {"a": "1", "b": ["x", {"k": "v"}], "c": "line1\nline2\n", "d": {"e": "2", "f": None},
                               "g": ["p", "q"]})
        with self.assertRaises(ValueError):
            parse_yaml("a: 1\na: 2\n")

    def test_parser_folded_quoted_scalar(self):
        # what snapcraft 8 writes into the packed meta/snap.yaml for the long summary (folded at 80 columns)
        packed = ("name: lpc\ntitle: lpc (LogicPacks CLI)\nversion: 1.1.0\n"
                  "summary: 'LogicPacks lpc: local workspaces, coding agent, image and video gen in one\n  CLI'\n"
                  "d: \"a \\\" b\n  c\"\ne: 'it''s\n  ok'\nbase: core24\n")
        doc = parse_yaml(packed)
        self.assertEqual(doc["summary"], "LogicPacks lpc: local workspaces, coding agent, image and video gen in one CLI")
        self.assertEqual(doc["d"], 'a \\" b c')
        self.assertEqual(doc["e"], "it''s ok")
        self.assertEqual(doc["base"], "core24")
        with self.assertRaises(ValueError):
            parse_yaml("s: 'never closed\n  still open\nb: 1\n")

    def test_required_top_level_keys(self):
        for key in ("name", "base", "version", "summary", "description", "grade", "confinement", "parts", "apps"):
            self.assertIn(key, self.y, key)
        self.assertEqual(self.y["name"], "lpc")
        self.assertRegex(self.y["name"], r"^[a-z0-9][a-z0-9-]{0,39}$")
        self.assertEqual(self.y["base"], "core24")
        self.assertEqual(self.y["confinement"], "classic")
        self.assertIn(self.y["grade"], ("stable", "devel"))
        self.assertLessEqual(len(self.y["summary"]), 78)
        self.assertEqual(self.y["version"], lp_version())
        self.assertIn("'%s'" % lp_version(), self.text)  # quoted so YAML never reads it as a number
        self.assertTrue(self.y["description"].strip())

    def test_python_part(self):
        parts = self.y["parts"]
        self.assertEqual(len(parts), 1)
        part = list(parts.values())[0]
        self.assertEqual(part["plugin"], "python")
        # snapcraft's project folder is the one holding snap/snapcraft.yaml; only it is mounted into the LXD /
        # Multipass build instance and uploaded by remote-build, so the source must not climb out of it.
        project = os.path.dirname(os.path.dirname(SNAPCRAFT_YAML))
        self.assertEqual(project, ROOT)
        self.assertEqual(part["source"], ".")
        self.assertNotIn("..", part["source"])
        src = os.path.normpath(os.path.join(project, part["source"]))
        self.assertEqual(src, ROOT)
        self.assertTrue(os.path.isfile(os.path.join(src, "pyproject.toml")))
        # classic + python plugin: staged interpreter, copied venv, patchelf
        self.assertIn("enable-patchelf", part["build-attributes"])
        self.assertIn("python3.12-venv", part["stage-packages"])
        env = {k: v for d in part["build-environment"] for k, v in d.items()}
        self.assertEqual(env.get("PARTS_PYTHON_INTERPRETER"), "python3.12")

    def test_apps_are_console_scripts(self):
        apps = self.y["apps"]
        self.assertIn("lpc", apps)
        self.assertIn("logicpacks", apps)
        scripts = console_scripts()
        self.assertIn("logicpacks", scripts)
        for name, app in apps.items():
            # not bin/<script>: its `#!/usr/bin/env python3.12` would pick the host's Python under classic confinement
            m = re.match(SNAP_APP_RE, app["command"])
            self.assertTrue(m, app["command"])
            # lpc becomes a console script with the M0 entry point; until then only it may be missing.
            if m.group(1) != "lpc" or "lpc" in scripts:
                self.assertIn(m.group(1), scripts, name)
            self.assertNotIn("plugs", app)  # classic snaps take no plugs

    def test_no_stray_recipe_outside_repo_root_snap(self):
        self.assertFalse(os.path.exists(os.path.join(SNAP, "snapcraft.yaml")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "snapcraft.yaml")))  # two recipes would confuse snapcraft

    def test_readme_says_build_from_repo_root(self):
        with open(os.path.join(SNAP, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertIn("snap/snapcraft.yaml", readme)
        self.assertIn("repo root", readme)
        self.assertIn("--destructive-mode", readme)
        self.assertNotIn("from this folder with `snapcraft pack`", readme)

    def test_readme_explains_classic(self):
        with open(os.path.join(SNAP, "README.md"), encoding="utf-8") as f:
            readme = f.read().lower()
        self.assertIn("classic confinement", readme)
        for word in ("folder", "browser", "--classic"):
            self.assertIn(word, readme)


def _find_pwsh():
    p = os.environ.get("LPC_TEST_PWSH") or shutil.which("pwsh")
    return p if p and os.path.isfile(p) else None


def _write_exec(path, body):
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _distlib_launcher():
    """pip's vendored distlib console launcher (t64.exe): the same .exe stub pip puts in front of lpc.exe."""
    import importlib.util
    spec = importlib.util.find_spec("pip")
    if not spec or not spec.origin:
        return None
    p = os.path.join(os.path.dirname(spec.origin), "_vendor", "distlib", "t64.exe")
    return p if os.path.isfile(p) else None


def _write_win_exe(path, main_py):
    """A real Windows .exe that runs main_py with this Python: launcher + shebang + zip with __main__.py."""
    launcher = _distlib_launcher()
    if not launcher:
        raise AssertionError("pip's distlib launcher (pip/_vendor/distlib/t64.exe) not found: needed for the fake exes")
    with open(launcher, "rb") as f:
        head = f.read()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("__main__.py", main_py)
    exe = sys.executable
    shebang = ('#!"%s"\n' % exe) if " " in exe else ("#!%s\n" % exe)
    with open(path, "wb") as f:
        f.write(head + shebang.encode("utf-8") + buf.getvalue())


HARNESS = r'''
$ErrorActionPreference = 'Stop'
function Install-BinFile { param([string]$Name, [string]$Path) Add-Content -LiteralPath $env:SHIMLOG "add $Name $Path" }
function Uninstall-BinFile { param([string]$Name, [string]$Path) Add-Content -LiteralPath $env:SHIMLOG "rm $Name $Path" }
function Get-PackageParameters { $h = @{}; if ($env:FAKE_METHOD) { $h['Method'] = $env:FAKE_METHOD }; return $h }
& (Join-Path $env:TOOLS $env:SCRIPT)
'''


def _extract_tools(nupkg, dest):
    """The tools/ folder of a packed .nupkg (zip; NuGet may percent-encode names) into dest/tools."""
    with zipfile.ZipFile(nupkg) as z:
        for info in z.infolist():
            name = info.filename.replace("%20", " ").replace("\\", "/")
            if name.startswith("tools/") and not name.endswith("/"):
                path = os.path.join(dest, *name.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(z.read(info))
    return os.path.join(dest, "tools")


@unittest.skipUnless(_find_pwsh() or REQUIRE_PACKED, "PowerShell (pwsh or LPC_TEST_PWSH) not installed")
class TestChocoScriptsRun(unittest.TestCase):
    """Run the real scripts under PowerShell with Chocolatey's helpers stubbed and fake uv/python on PATH.
    With LPC_TEST_CHOCO_NUPKG the scripts come out of the packed .nupkg instead of the source tree."""

    def setUp(self):
        self.pwsh = _find_pwsh()
        self.assertTrue(self.pwsh, "LPC_TEST_REQUIRE_PACKED=1 but no pwsh")
        self.tmp = tempfile.mkdtemp(prefix="lpc-choco-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tools = os.path.join(self.tmp, "tools")
        if PACKED_NUPKG:
            self.assertEqual(_extract_tools(PACKED_NUPKG, self.tmp), self.tools)
        else:
            shutil.copytree(os.path.join(CHOCO, "tools"), self.tools)
        self.install_ps1 = os.path.join(self.tools, "chocolateyinstall.ps1")
        self.uninstall_ps1 = os.path.join(self.tools, "chocolateyuninstall.ps1")
        self.fakebin = os.path.join(self.tmp, "userbin")  # the user's scripts folder after the install
        os.mkdir(self.fakebin)
        self.path = os.path.join(self.tmp, "path")  # what is on PATH
        os.mkdir(self.path)
        self.log = os.path.join(self.tmp, "calls.log")
        self.shimlog = os.path.join(self.tmp, "shims.log")
        self.harness = os.path.join(self.tmp, "harness.ps1")
        with open(self.harness, "w") as f:
            f.write(HARNESS)

    def fake_installer(self, name, makes):
        # A fake uv.exe / python.exe: logs its args; an install creates the exes in the user's scripts folder.
        if sys.platform == "win32":     # Windows runs only real executables: the same logic as a launcher-fronted script
            _write_win_exe(os.path.join(self.path, name + ".exe"), textwrap.dedent('''\
                import os, sys
                name, log, bindir, makes = %r, %r, %r, %r
                args = " ".join(sys.argv[1:])
                with open(log, "a") as f:
                    f.write(name + " " + args + "\\n")
                if "tool dir --bin" in args or "sysconfig" in args:
                    print(bindir)
                elif "version_info" in args:
                    print(1)
                elif "install" in args:
                    for e in makes:
                        open(os.path.join(bindir, e + ".exe"), "w").close()
                ''') % (name, self.log, self.fakebin, list(makes)))
            return
        body = textwrap.dedent('''\
            #!/bin/sh
            echo "%(name)s $*" >> "%(log)s"
            case "$*" in
              *"tool dir --bin"*|*sysconfig*) echo "%(bin)s" ;;
              *version_info*) echo 1 ;;
              *install*) for e in %(makes)s; do : > "%(bin)s/$e.exe"; done ;;
            esac
            exit 0
            ''') % {"name": name, "log": self.log, "bin": self.fakebin, "makes": " ".join(makes)}
        _write_exec(os.path.join(self.path, name + ".exe"), body)

    def run_script(self, script, method="", version="1.0.47.20270101"):
        env = {"PATH": self.path + os.pathsep + "/usr/bin:/bin", "HOME": self.tmp, "TOOLS": self.tools,
               "SCRIPT": script, "SHIMLOG": self.shimlog, "FAKE_METHOD": method,
               "ChocolateyPackageVersion": version, "USERNAME": "qa", "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
               "POWERSHELL_TELEMETRY_OPTOUT": "1", "TMPDIR": self.tmp}
        if sys.platform == "win32":
            # only our folder on PATH (no py.exe / python.exe of the runner); Windows processes need SystemRoot
            # (CPython cannot seed its hash without it) and a TEMP / profile folder
            env["PATH"] = self.path
            for k in ("SystemRoot", "windir", "ComSpec", "PATHEXT"):
                if os.environ.get(k):
                    env[k] = os.environ[k]
            env.update(TEMP=self.tmp, TMP=self.tmp, USERPROFILE=self.tmp, APPDATA=self.tmp, LOCALAPPDATA=self.tmp)
        return subprocess.run([self.pwsh, "-NoProfile", "-NonInteractive", "-File", self.harness], env=env,
                              capture_output=True, text=True, timeout=120)

    def read(self, path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def state(self):
        return dict(l.split("=", 1) for l in self.read(os.path.join(self.tools, "lpc-install-state.txt")))

    def test_pwsh_parser_accepts_scripts(self):
        for path in (self.install_ps1, self.uninstall_ps1):
            cmd = ("$e=$null; $t=$null; [void][System.Management.Automation.Language.Parser]::ParseFile('%s', [ref]$t, [ref]$e);"
                   " if ($e.Count) { $e | ForEach-Object { $_.ToString() }; exit 1 }" % path)
            r = subprocess.run([self.pwsh, "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True,
                               text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_uv_path_install_then_uninstall(self):
        self.fake_installer("uv", ["lpc", "logicpacks"])
        self.fake_installer("python", ["lpc", "logicpacks"])  # present but uv wins
        r = self.run_script("chocolateyinstall.ps1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.read(self.log)
        self.assertIn("uv tool install --force logicpacks==1.0.47", calls)
        self.assertFalse(any(c.startswith("python") and "pip" in c for c in calls), calls)
        self.assertEqual(self.read(self.shimlog), ["add lpc " + os.path.join(self.fakebin, "lpc.exe"),
                                                   "add logicpacks " + os.path.join(self.fakebin, "logicpacks.exe")])
        st = self.state()
        self.assertEqual(st["method"], "uv")
        self.assertEqual(st["shims"], "lpc,logicpacks")
        r = self.run_script("chocolateyuninstall.ps1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("uv tool uninstall logicpacks", self.read(self.log))
        self.assertEqual(self.read(self.shimlog)[2:], ["rm lpc " + os.path.join(self.fakebin, "lpc.exe"),
                                                       "rm logicpacks " + os.path.join(self.fakebin, "logicpacks.exe")])
        self.assertFalse(os.path.exists(os.path.join(self.tools, "lpc-install-state.txt")))

    def test_choco_version_maps_to_pypi_version(self):
        cases = {"1.0.47": "1.0.47", "1.0.47.20270101": "1.0.47", "1.0.48-rc1": "1.0.48rc1",
                 "1.0.48-rc.1": "1.0.48rc1", "1.0.48-beta.2": "1.0.48beta2", "1.0.48-rc.1+build.7": "1.0.48rc1",
                 "1.0.48" + ".1-rc.2": "1.0.48rc2"}   # in parts: export-oss.sh reads a.b.c.d as an IP literal
        self.fake_installer("uv", ["lpc", "logicpacks"])
        for choco, py in cases.items():
            if os.path.exists(self.log):
                os.remove(self.log)
            r = self.run_script("chocolateyinstall.ps1", version=choco)
            self.assertEqual(r.returncode, 0, choco + ": " + r.stdout + r.stderr)
            self.assertIn("uv tool install --force logicpacks==" + py, self.read(self.log), choco)

    def test_pip_user_path_when_no_uv(self):
        self.fake_installer("python", ["logicpacks"])  # an older logicpacks without lpc.exe
        r = self.run_script("chocolateyinstall.ps1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.read(self.log)
        self.assertTrue(any(c.startswith("python -m pip install --user --upgrade") and c.endswith("logicpacks==1.0.47")
                            for c in calls), calls)
        self.assertEqual(self.read(self.shimlog), ["add logicpacks " + os.path.join(self.fakebin, "logicpacks.exe")])
        self.assertIn("no lpc.exe", r.stdout + r.stderr)
        self.assertEqual(self.state()["method"], "pip")
        r = self.run_script("chocolateyuninstall.ps1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(any(c.startswith("python -m pip uninstall --yes") for c in self.read(self.log)))

    def test_method_param_forces_pip(self):
        self.fake_installer("uv", ["lpc", "logicpacks"])
        self.fake_installer("python", ["lpc", "logicpacks"])
        r = self.run_script("chocolateyinstall.ps1", method="pip")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("uv ") for c in self.read(self.log)))
        self.assertEqual(self.state()["method"], "pip")

    def test_fails_plainly_without_python_or_uv(self):
        r = self.run_script("chocolateyinstall.ps1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("needs Python 3.9+", r.stdout + r.stderr)
        self.assertEqual(self.read(self.shimlog), [])

    def test_method_uv_without_uv_fails(self):
        self.fake_installer("python", ["lpc", "logicpacks"])
        r = self.run_script("chocolateyinstall.ps1", method="uv")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("uv.exe is not on PATH", r.stdout + r.stderr)

    def test_bad_method_rejected(self):
        r = self.run_script("chocolateyinstall.ps1", method="msi")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown /Method:msi", r.stdout + r.stderr)


def _zip_names(nupkg):
    with zipfile.ZipFile(nupkg) as z:
        return [i.filename.replace("%20", " ").replace("\\", "/") for i in z.infolist()]


@unittest.skipUnless(PACKED_NUPKG or REQUIRE_PACKED, "no packed .nupkg (LPC_TEST_CHOCO_NUPKG)")
class TestPackedNupkg(unittest.TestCase):
    """The .nupkg that `choco pack` wrote: the nuspec and the two scripts, byte for byte, nothing else of ours."""

    def setUp(self):
        self.assertTrue(PACKED_NUPKG and os.path.isfile(PACKED_NUPKG), "LPC_TEST_CHOCO_NUPKG=%r" % PACKED_NUPKG)

    def test_file_name_is_id_and_version(self):
        self.assertEqual(os.path.basename(PACKED_NUPKG), "lpc.%s.nupkg" % lp_version())

    def test_contents(self):
        names = _zip_names(PACKED_NUPKG)
        ours = sorted(n for n in names if not (n.startswith("_rels/") or n.startswith("package/")
                                               or n == "[Content_Types].xml"))
        self.assertEqual(ours, ["lpc.nuspec", "tools/chocolateyinstall.ps1", "tools/chocolateyuninstall.ps1"])
        with zipfile.ZipFile(PACKED_NUPKG) as z:
            real = {i.filename.replace("%20", " ").replace("\\", "/"): i for i in z.infolist()}
            for rel in ("tools/chocolateyinstall.ps1", "tools/chocolateyuninstall.ps1"):
                with open(os.path.join(CHOCO, *rel.split("/")), "rb") as f:
                    self.assertEqual(z.read(real[rel]), f.read(), rel)
            root = ET.fromstring(z.read(real["lpc.nuspec"]))
        # choco pack rewrites the nuspec with its own schema namespace: match on the local names
        local = lambda el: el.tag.rsplit("}", 1)[-1]
        self.assertEqual(local(root), "package")
        meta = next(el for el in root if local(el) == "metadata")
        fields = {local(el): (el.text or "").strip() for el in meta}
        self.assertEqual(fields["id"], "lpc")
        self.assertEqual(fields["version"], lp_version())
        self.assertTrue(fields["description"])


@unittest.skipUnless(PACKED_SNAP_ROOT or REQUIRE_PACKED, "no unpacked snap (LPC_TEST_SNAP_ROOT)")
class TestPackedSnap(unittest.TestCase):
    """The unpacked .snap that snapcraft wrote (what snapd mounts at /snap/lpc/current)."""

    def setUp(self):
        self.root = PACKED_SNAP_ROOT
        self.assertTrue(self.root and os.path.isdir(self.root), "LPC_TEST_SNAP_ROOT=%r" % self.root)
        with open(os.path.join(self.root, "meta", "snap.yaml"), encoding="utf-8") as f:
            self.meta = parse_yaml(f.read())
        with open(SNAPCRAFT_YAML, encoding="utf-8") as f:
            self.recipe = parse_yaml(f.read())

    def test_meta(self):
        m = self.meta
        self.assertEqual((m["name"], m["version"], m["base"], m["confinement"], m["grade"]),
                         ("lpc", lp_version(), "core24", "classic", self.recipe["grade"]))
        self.assertEqual({k: v["command"] for k, v in m["apps"].items()},
                         {k: v["command"] for k, v in self.recipe["apps"].items()})

    def test_apps_resolve_inside_the_snap(self):
        self.assertTrue(os.path.isfile(os.path.join(self.root, "bin", "python3")))
        for name, app in self.meta["apps"].items():
            script = re.match(SNAP_APP_RE, app["command"]).group(1)
            path = os.path.join(self.root, "bin", script)
            self.assertTrue(os.path.isfile(path), path)
            with open(path, encoding="utf-8") as f:
                self.assertTrue(f.readline().startswith("#!"), path)

    def test_venv_points_into_the_snap(self):
        with open(os.path.join(self.root, "pyvenv.cfg"), encoding="utf-8") as f:
            cfg = {k.strip(): v.strip() for k, v in (l.split("=", 1) for l in f.read().splitlines() if "=" in l)}
        self.assertEqual(cfg["home"], "/snap/lpc/current/usr/bin")
        site = os.path.join(self.root, "lib", "python3.12", "site-packages")
        self.assertTrue(os.path.isfile(os.path.join(site, "lp", "__init__.py")))
        self.assertTrue(os.path.isfile(os.path.join(site, "lp", "lpc", "main.py")))


class TestPackScripts(unittest.TestCase):
    """install/distros/pack-in-containers.sh and pack-remote.sh (the builds themselves run on a Linux docker host)."""

    @unittest.skipIf(sys.platform == "win32", "pack-in-containers.sh / pack-remote.sh run on a Linux docker host")
    def test_bash_syntax(self):
        for path in (PACK_SH, PACK_REMOTE_SH):
            self.assertTrue(os.access(path, os.X_OK), path)
            r = subprocess.run(["bash", "-n", path], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_pins(self):
        with open(PACK_SH, encoding="utf-8") as f:
            text = f.read()
        for key in ("SNAPCRAFT_SHA3", "CORE24_SHA3"):
            self.assertRegex(text, r"\b%s=[0-9a-f]{96}\n" % key)  # SHA3-384
        for key in ("SNAPCRAFT_REV", "CORE24_REV"):
            self.assertRegex(text, r"\b%s=\d+\b" % key)
        self.assertRegex(text, r"IMG_CHOCO=chocolatey/choco:v\d+\.\d+\.\d+-linux\n")
        self.assertIn("IMG_UBUNTU=ubuntu:24.04", text)  # = core24, so --destructive-mode is a clean core24 build
        self.assertIn("--destructive-mode", text)
        self.assertNotIn("snapcraft upload", text)
        self.assertNotIn("choco push", text)

    def _run(self, *args, env=None):
        e = dict(os.environ, **(env or {}))
        return subprocess.run(["bash", PACK_SH] + list(args), capture_output=True, text=True, timeout=60, env=e)

    @unittest.skipIf(sys.platform == "win32", "pack-in-containers.sh / pack-remote.sh run on a Linux docker host")
    def test_usage_and_bad_target(self):
        r = self._run()
        self.assertEqual(r.returncode, 2)
        self.assertIn("pack-in-containers.sh <repo-tree> <out-dir>", r.stderr)
        r = self._run(ROOT, tempfile.gettempdir(), "msi")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown target", r.stderr)

    @unittest.skipIf(sys.platform.startswith("linux"), "the refusal is for non-Linux hosts")
    @unittest.skipIf(sys.platform == "win32", "pack-in-containers.sh / pack-remote.sh run on a Linux docker host")
    def test_refuses_off_linux(self):
        r = self._run(ROOT, tempfile.gettempdir())
        self.assertEqual(r.returncode, 2)
        self.assertIn("Linux docker host", r.stderr)

    @unittest.skipIf(sys.platform == "win32", "pack-in-containers.sh / pack-remote.sh run on a Linux docker host")
    def test_remote_needs_host(self):
        env = dict(os.environ)
        env.pop("PACK_HOST", None)
        r = subprocess.run(["bash", PACK_REMOTE_SH], capture_output=True, text=True, timeout=60, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PACK_HOST", r.stderr)
        env["PACK_HOST"] = "nobody@invalid.invalid"
        r = subprocess.run(["bash", PACK_REMOTE_SH, "HEAD", tempfile.gettempdir(), "msi"], capture_output=True, text=True,
                           timeout=60, env=env)
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown target", r.stderr)

    def test_packed_files_are_ignored(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertIn("/*.snap", lines)
        self.assertIn("dist/", lines)


@unittest.skipUnless(shutil.which("uv"), "uv not installed")
class TestUvToolInstallFromSource(unittest.TestCase):
    """What the choco uv path and the snap python plugin do: install this source tree as a tool, run its command."""

    def test_uv_tool_install_gives_working_command(self):
        tmp = tempfile.mkdtemp(prefix="lpc-uvtool-")
        self.addCleanup(shutil.rmtree, tmp, True)
        env = dict(os.environ, UV_TOOL_DIR=os.path.join(tmp, "tools"), UV_TOOL_BIN_DIR=os.path.join(tmp, "bin"),
                   UV_NO_PROGRESS="1")
        r = subprocess.run(["uv", "tool", "install", "--python", sys.executable, ROOT], env=env, capture_output=True,
                           text=True, timeout=600)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        exe = os.path.join(tmp, "bin", "logicpacks")
        self.assertTrue(os.path.isfile(exe), os.listdir(os.path.join(tmp, "bin")))
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(lp_version(), r.stdout + r.stderr)
        if "lpc" in console_scripts():
            self.assertTrue(os.path.isfile(os.path.join(tmp, "bin", "lpc")))


if __name__ == "__main__":
    unittest.main()
