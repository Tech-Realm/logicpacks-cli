"""Nix flake for lpc (install/distros/nix): static checks that run without nix (balanced delimiters outside strings and
comments, the expected flake outputs and package attributes, version in sync with lp/__init__.py, every required source
path exists). When `nix` is on PATH it also evaluates the flake (no build, no network beyond the locked nixpkgs)."""
import os
import re
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NIXDIR = os.path.join(ROOT, "install", "distros", "nix")
sys.path.insert(0, os.path.join(ROOT, "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)
SYSTEMS = ["x86_64-linux", "aarch64-linux", "x86_64-darwin", "aarch64-darwin"]


def read(name):
    with open(os.path.join(NIXDIR, name), encoding="utf-8") as f:
        return f.read()


def lp_version():
    with open(os.path.join(ROOT, "lp", "__init__.py"), encoding="utf-8") as f:
        return re.search(r'^__version__\s*=\s*"([^"]+)"', f.read(), re.M).group(1)


def nix_balance(src):
    """Check {} [] () balance in Nix code, skipping # and /* */ comments and "..." / ''...'' strings, while still checking
    the code inside ${...} interpolations. Returns None when balanced, else a message with the line number."""
    pairs = {"}": "{", "]": "[", ")": "("}
    stack = []  # entries: "{", "[", "(", "${" (interpolation), '"' or "''" (string)
    i, n, line = 0, len(src), 1
    while i < n:
        c = src[i]
        two = src[i:i + 2]
        top = stack[-1] if stack else None
        if c == "\n":
            line += 1
        if top == '"':
            if c == "\\":
                if i + 1 < n and src[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if two == "${":
                stack.append("${")
                i += 2
                continue
            if c == '"':
                stack.pop()
            i += 1
            continue
        if top == "''":
            if src.startswith("'''", i):  # escaped ''
                i += 3
                continue
            if src.startswith("''$", i) or src.startswith("''\\", i):
                i += 3
                continue
            if two == "${":
                stack.append("${")
                i += 2
                continue
            if two == "''":
                stack.pop()
                i += 2
                continue
            i += 1
            continue
        # code
        if c == "#":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if two == "/*":
            end = src.find("*/", i + 2)
            if end < 0:
                return "unterminated /* comment at line %d" % line
            line += src.count("\n", i, end)
            i = end + 2
            continue
        if c == '"':
            stack.append('"')
        elif two == "''":
            stack.append("''")
            i += 2
            continue
        elif two == "${":
            stack.append("${")
            i += 2
            continue
        elif c in "{[(":
            stack.append(c)
        elif c in "}])":
            if not stack:
                return "unexpected %r at line %d" % (c, line)
            want = pairs[c]
            if top == "${" and c == "}":
                stack.pop()
            elif top != want:
                return "mismatched %r at line %d (open %r)" % (c, line, top)
            else:
                stack.pop()
        i += 1
    if stack:
        return "unclosed %r at end of file" % stack[-1]
    return None


class BalanceHelper(unittest.TestCase):
    def test_checker_catches_errors(self):
        self.assertIsNone(nix_balance('{ a = "x${toString 1}}"; b = [ (1) ]; }'))
        self.assertIsNone(nix_balance("{ s = ''\n if [ x ]; then echo ${y}; fi } '' ; # } \n /* { */ }"))
        self.assertIsNotNone(nix_balance("{ a = [ 1 ; }"))
        self.assertIsNotNone(nix_balance("{ a = 1; }}"))
        self.assertIsNotNone(nix_balance('{ a = "open; }'))
        self.assertIsNotNone(nix_balance("{ a = ''open; }"))


class FlakeStatic(unittest.TestCase):
    def setUp(self):
        self.flake = read("flake.nix")
        self.pkg = read("package.nix")

    def test_files_present(self):
        for f in ("flake.nix", "package.nix", "README.md"):
            self.assertTrue(os.path.isfile(os.path.join(NIXDIR, f)), f)

    def test_balanced(self):
        for name in ("flake.nix", "package.nix"):
            self.assertIsNone(nix_balance(read(name)), name)

    def test_flake_outputs(self):
        f = self.flake
        self.assertRegex(f, r"\bnixpkgs\.url\s*=\s*\"github:NixOS/nixpkgs/")
        # nixpkgs >= 26.11 dropped x86_64-darwin (found by the build host's nix build): that system needs its own input.
        self.assertRegex(f, r'nixpkgs-x86darwin\.url\s*=\s*"github:NixOS/nixpkgs/nixpkgs-\d\d\.\d\d-darwin"')
        self.assertRegex(f, r'system == "x86_64-darwin" then nixpkgs-x86darwin')
        for s in SYSTEMS:
            self.assertIn('"%s"' % s, f)
        self.assertRegex(f, r"\bpackages\s*=\s*forAllSystems")
        self.assertRegex(f, r"\bapps\s*=\s*forAllSystems")
        self.assertRegex(f, r"\bdefault\s*=\s*logicpacks;")
        self.assertRegex(f, r"\bdefault\s*=\s*lpc;")
        self.assertRegex(f, r'type\s*=\s*"app";')
        self.assertIn('program = "${pkg}/bin/lpc";', f)
        self.assertRegex(f, r"callPackage\s+\./package\.nix\s*\{\s*src\s*=\s*root;")
        self.assertRegex(f, r"root\s*=\s*\.\./\.\./\.\.;")
        # ../../.. from install/distros/nix really is the repo root (pyproject + lp package).
        root = os.path.normpath(os.path.join(NIXDIR, "..", "..", ".."))
        self.assertEqual(root, os.path.normpath(ROOT))

    def test_package_attributes(self):
        p = self.pkg
        self.assertIn("python3.pkgs.buildPythonPackage", p)
        self.assertRegex(p, r'pname\s*=\s*"logicpacks";')
        self.assertRegex(p, r"pyproject\s*=\s*true;")
        self.assertRegex(p, r"build-system\s*=\s*\[\s*python3\.pkgs\.setuptools\s*\];")
        self.assertRegex(p, r"dependencies\s*=\s*\[\s*python3\.pkgs\.cryptography\s*\];")
        self.assertRegex(p, r'versionAtLeast\s+python3\.version\s+"3\.9"')
        self.assertRegex(p, r'mainProgram\s*=\s*"lpc";')
        self.assertIn("lib.licenses.asl20", p)
        self.assertIn("installShellCompletion", p)
        self.assertIn("installManPage", p)
        for s in SYSTEMS:
            self.assertIn('"%s"' % s, p)

    def test_python_pname_matches_project_name(self):
        # nixpkgs' pythonMetadataCheck fails the build when buildPythonPackage's pname is not the pyproject name
        m = re.search(r"buildPythonPackage\s*\{[^}]*?pname\s*=\s*\"([^\"]+)\"", self.pkg, re.S)
        self.assertTrue(m, "no pname in buildPythonPackage")
        with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
            name = re.search(r'^name\s*=\s*"([^"]+)"', f.read(), re.M).group(1)
        norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
        self.assertEqual(norm(m.group(1)), norm(name))

    def test_children_get_a_working_interpreter(self):
        # lp/lpc start children as `sys.executable -m lp ...` (keyd, mcp, gpu jobs, lpc spaces/mail): a
        # buildPythonApplication wrapper leaves sys.executable as the bare interpreter (no lp, no cryptography). The bins
        # must come from a python3.withPackages env, whose sys.executable is the env's own python.
        p = self.pkg
        code = re.sub(r"#[^\n]*", "", p)
        self.assertNotIn("buildPythonApplication", code)
        self.assertRegex(p, r"env\s*=\s*python3\.withPackages\s*\(_:\s*\[\s*lpPkg\s*\]\);")
        self.assertIn('ln -s "${env}/bin/$b" "$out/bin/$b"', p)
        self.assertRegex(p, r"for b in lpc logicpacks;")
        self.assertNotIn("PYTHONPATH", code)   # would leak into the user's other Pythons
        # the install check really starts a child the way lp does (shim = sys.executable -m lp) in a clean env
        self.assertIn("env -i ", p)
        self.assertIn('shim="$h/lp/shim-bin/lp"', p)
        self.assertIn('run "$shim" --version', p)
        self.assertRegex(p, r'run "\$exe" -c .*import lp, lp\.lpc\.main, lp\.keyd, cryptography')
        # the shim format the check parses is what lp writes
        with open(os.path.join(ROOT, "lp", "cli.py"), encoding="utf-8") as f:
            cli = f.read()
        self.assertIn('d = util.path("shim-bin")', cli)
        self.assertIn('"#!/bin/sh\\nexec %s \\"$@\\"\\n"', cli)
        with open(os.path.join(ROOT, "lp", "util.py"), encoding="utf-8") as f:
            self.assertIn('return [sys.executable, "-m", "lp"]', f.read())

    def test_console_scripts_in_pyproject(self):
        with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
            py = f.read()
        self.assertIn('lpc = "lp.lpc.main:entry"', py)
        self.assertIn('logicpacks = "lp.cli:main"', py)
        self.assertIn('"lp.lpc.main"', self.pkg)

    def test_no_rec_self_reference_to_src(self):
        # Inside a derivation attribute set a bare `src` can mean the attribute itself (the build host's nix eval hit this with
        # `rec`). The package must read the argument through srcRoot.
        body = self.pkg[self.pkg.index("lpPkg = "):]
        self.assertNotRegex(body, r"\(src \+|root = src;|maybeMissing \(src")
        self.assertIn("srcRoot = src;", self.pkg)

    def test_version_read_from_lp(self):
        # no hard-coded version: package.nix parses lp/__init__.py, so a release bump needs no edit here
        self.assertNotRegex(self.pkg, r'\bversion\s*=\s*"')
        self.assertIn('builtins.readFile (srcRoot + "/lp/__init__.py")', self.pkg)
        pat = re.search(r'builtins\.match "(__version__ \*= \*\\"\(\[\^\\"\]\+\)\\"\.\*)" versionLine', self.pkg)
        self.assertIsNotNone(pat)
        rx = pat.group(1).replace('\\"', '"')   # Nix string escapes -> POSIX ERE (whole-string match, like builtins.match)
        with open(os.path.join(ROOT, "lp", "__init__.py"), encoding="utf-8") as f:
            hits = [m.group(1) for m in (re.fullmatch(rx, l) for l in f.read().split("\n")) if m]
        self.assertEqual(hits[:1], [lp_version()])

    def test_python_floor_matches_pyproject(self):
        with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
            py = f.read()
        self.assertIn('requires-python = ">=3.9"', py)
        self.assertRegex(py, r'dependencies = \[[^\]]*"cryptography')

    def check_source_paths(self, root):
        req = re.findall(r'\(srcRoot \+ "(/[^"]+)"\)', self.pkg)
        self.assertGreaterEqual(len(req), 4)
        for rel in req:
            if rel == "/lp/__init__.py":
                continue
            self.assertTrue(os.path.exists(os.path.join(root, rel.lstrip("/"))), rel)
        lic_list = re.search(r"licenseFiles\s*=\s*\[([^\]]*)\]", self.pkg).group(1)
        optional = re.findall(r'"(/[^"]+)"', lic_list)
        self.assertIn("fs.maybeMissing (srcRoot + p)", self.pkg)
        self.assertIn("map optional (licenseFiles", self.pkg)
        # pyproject's licence files must be inside the fileset (and exist), or the setuptools build fails.
        with open(os.path.join(root, "pyproject.toml"), encoding="utf-8") as f:
            for lic in re.search(r"license-files\s*=\s*\[([^\]]*)\]", f.read()).group(1).split(","):
                rel = "/" + lic.strip().strip('"')
                self.assertIn(rel, req + optional)
                self.assertTrue(os.path.isfile(os.path.join(root, rel.lstrip("/"))), rel)

    def test_required_source_paths_exist(self):
        self.check_source_paths(ROOT)

    @unittest.skipUnless(os.path.isfile(os.path.join(ROOT, "scripts", "export-oss.sh")) and os.path.isdir(os.path.join(ROOT, "oss")),
                         "monorepo only: the public tree has no scripts/ or oss/ (test_required_source_paths_exist covers its layout)")
    def test_public_export_layout(self):
        # scripts/export-oss.sh copies oss/* to the root of the public repo and rewrites pyproject's "oss/ to ": the
        # flake must evaluate there too (nix run github:Tech-Realm/logicpacks-cli?dir=install/distros/nix).
        import tempfile
        with open(os.path.join(ROOT, "scripts", "export-oss.sh"), encoding="utf-8") as f:
            exp = f.read()
        self.assertIn("s.replace('\"oss/', '\"')", exp)
        self.assertRegex(exp, r'INCLUDE = \[[^\]]*"install"')
        with tempfile.TemporaryDirectory() as t:
            for name in ("PYPI.md",):
                shutil.copy2(os.path.join(ROOT, name), os.path.join(t, name))
            for d in ("lp", "logicpacks"):
                os.makedirs(os.path.join(t, d))
            for name in os.listdir(os.path.join(ROOT, "oss")):
                src = os.path.join(ROOT, "oss", name)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(t, name))
            with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
                pp = f.read().replace('"oss/', '"')
            with open(os.path.join(t, "pyproject.toml"), "w", encoding="utf-8") as f:
                f.write(pp)
            self.assertFalse(os.path.exists(os.path.join(t, "oss")))
            self.check_source_paths(t)

    def test_no_private_words_for_export(self):
        # export-oss.sh refuses these words in anything that leaves
        for name in ("flake.nix", "package.nix", "README.md"):
            text = read(name)
            self.assertEqual(banned_words.found(text), [], name)   # the list is private: tests/private/

    def test_lock_pins_both_inputs(self):
        import json
        with open(os.path.join(NIXDIR, "flake.lock"), encoding="utf-8") as f:
            lock = json.load(f)
        self.assertEqual(sorted(lock["nodes"]["root"]["inputs"]), ["nixpkgs", "nixpkgs-x86darwin"])
        for name in ("nixpkgs", "nixpkgs-x86darwin"):
            locked = lock["nodes"][name]["locked"]
            self.assertEqual((locked["owner"], locked["repo"]), ("NixOS", "nixpkgs"))
            self.assertRegex(locked["rev"], r"^[0-9a-f]{40}$")
            self.assertTrue(locked["narHash"].startswith("sha256-"))

    def test_readme_has_nix_run(self):
        r = read("README.md")
        self.assertRegex(r, r"nix run 'github:Tech-Realm/logicpacks-cli\?dir=install/distros/nix'")
        self.assertIn("nix build ./install/distros/nix", r)


@unittest.skipUnless(shutil.which("nix"), "nix not installed")
class FlakeEval(unittest.TestCase):
    def nix(self, *args):
        env = dict(os.environ, NIX_CONFIG="experimental-features = nix-command flakes")
        return subprocess.run(["nix"] + list(args), cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)

    def test_eval_version_and_app(self):
        r = self.nix("eval", "--raw", "./install/distros/nix#packages.x86_64-linux.default.version")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), lp_version())
        r = self.nix("eval", "--raw", "./install/distros/nix#apps.aarch64-darwin.default.program")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip().endswith("/bin/lpc"), r.stdout)


if __name__ == "__main__":
    unittest.main()
