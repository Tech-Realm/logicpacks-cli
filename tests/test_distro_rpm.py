"""install/distros/rpm: spec template, version filling, the %install helper's layout, and a real-package run.

Runs on any OS (no rpmbuild, no docker): the build host's fedora build is the recorded proof in the commit message.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KIT = os.path.join(ROOT, "install", "distros", "rpm")
SPEC = os.path.join(KIT, "logicpacks.spec")
BUILD = os.path.join(KIT, "build_rpm.sh")
HELPER = os.path.join(KIT, "lp_rpm_install.py")

sys.path.insert(0, KIT)
import lp_rpm_install as H  # noqa: E402

# The distro layout both the .rpm and the .deb follow (README.md "Layout").
LAYOUT = {
    "libdir": "/usr/lib/logicpacks",
    "bindir": "/usr/bin",
    "bash": "/usr/share/bash-completion/completions",
    "zsh": "/usr/share/zsh/site-functions",
    "fish": "/usr/share/fish/vendor_completions.d",
    "man1": "/usr/share/man/man1",
}


def tags(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z][A-Za-z0-9]*):\s+(.*\S)\s*$", line)
        if m:
            out.setdefault(m.group(1), []).append(m.group(2))
    return out


def sh(*args, **kw):
    return subprocess.run(["bash", BUILD] + list(args), capture_output=True, text=True, timeout=60, **kw)


def make_wheel(path, version="9.9.9", scripts=None, tag="py3-none-any", extra=None):
    """A small wheel shaped like logicpacks: lp/__init__ + lp/lpc/main + entry points."""
    if scripts is None:
        scripts = {"logicpacks": "lp.cli:main", "lpc": "lp.lpc.main:entry"}
    info = "logicpacks-%s.dist-info" % version
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("lp/__init__.py", "__version__ = %r\n" % version)
        z.writestr("lp/cli.py", "import sys\ndef main():\n    print('logicpacks', __import__('lp').__version__, sys.argv[1:])\n    return 0\n")
        z.writestr("lp/lpc/__init__.py", "")
        z.writestr("lp/lpc/main.py", "import subprocess, sys\ndef entry():\n"
                   "    if sys.argv[1:] == ['spawn']:\n"
                   "        return subprocess.run([sys.executable, '-m', 'lp']).returncode\n"
                   "    print('lpc', __import__('lp').__version__, sys.argv[1:])\n    return 3\n")
        z.writestr("lp/__main__.py", "import os\nprint('child', __import__('lp').__version__, os.environ.get('PYTHONDONTWRITEBYTECODE'))\n")
        z.writestr("lp/__pycache__/cli.cpython-39.pyc", b"junk")
        z.writestr(info + "/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: %s\n" % tag)
        z.writestr(info + "/METADATA", "Metadata-Version: 2.1\nName: logicpacks\nVersion: %s\n" % version)
        z.writestr(info + "/entry_points.txt", "[console_scripts]\n" + "".join("%s = %s\n" % kv for kv in scripts.items()))
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return path


class SpecTemplate(unittest.TestCase):
    def setUp(self):
        with open(SPEC) as f:
            self.text = f.read()
        self.t = tags(self.text)

    def test_required_tags(self):
        for tag in ("Name", "Version", "Release", "Summary", "License", "URL", "Source0", "BuildArch"):
            self.assertIn(tag, self.t, tag)
        self.assertEqual(self.t["Name"], ["logicpacks"])
        self.assertEqual(self.t["Version"], ["@VERSION@"])
        self.assertEqual(self.t["Release"], ["@RELEASE@%{?dist}"])
        self.assertEqual(self.t["BuildArch"], ["noarch"])
        self.assertEqual(self.t["License"], ["Apache-2.0"])
        self.assertEqual(self.t["Source0"], ["logicpacks-@PYVERSION@-py3-none-any.whl"])

    def test_requires(self):
        req = self.t["Requires"]
        self.assertIn("python3 >= 3.9", req)
        self.assertTrue(any(r.startswith("python3-cryptography") for r in req), req)
        # the floor matches pyproject's only runtime dependency
        with open(os.path.join(ROOT, "pyproject.toml")) as f:
            py = f.read()
        self.assertIn('requires-python = ">=3.9"', py)
        m = re.search(r'dependencies = \["cryptography>=(\d+)"\]', py)
        self.assertTrue(m, "pyproject dependencies changed: update logicpacks.spec Requires")
        self.assertIn("python3-cryptography >= %s" % m.group(1), req)

    def test_sections_and_helper(self):
        for sec in ("%description", "%prep", "%build", "%install", "%check", "%files", "%changelog"):
            self.assertRegex(self.text, r"(?m)^%s\b" % re.escape(sec), sec)
        self.assertIn("lp_rpm_install.py", self.t["Source1"][0])
        self.assertIn("--libdir %{lpdir}", self.text)
        self.assertIn("%global lpdir %{_prefix}/lib/logicpacks", self.text)
        self.assertRegex(self.text, r"(?m)^%files -f ")

    def test_bytecode_owned_by_package(self):
        install = self.text.split("%install", 1)[1].split("%check", 1)[0]
        self.assertIn("python3 -m compileall -q -j0 -d %{lpdir} %{buildroot}%{lpdir}", install)
        check = self.text.split("%check", 1)[1].split("%files", 1)[0]
        self.assertIn("python3 -B -s", check)  # %check must not drop stray .pyc files into the build root
        self.assertIn("%global __brp_python_bytecompile %{nil}", self.text)
        self.assertIn("test -s %{buildroot}%{lpdir}/logicpacks-distro.json", check)

    def test_no_attribution(self):
        low = self.text.lower()
        files = [n for n in os.listdir(KIT) if os.path.isfile(os.path.join(KIT, n)) and not n.endswith((".pyc", ".pyo"))]
        self.assertIn("logicpacks.spec", files)
        for word in ("claude", "anthropic"):
            for name in files:  # __pycache__ (made by importing the helper) and other dirs are skipped
                with open(os.path.join(KIT, name)) as f:
                    self.assertNotIn(word, f.read().lower(), name)
        self.assertNotIn("claude", low)


@unittest.skipIf(sys.platform == "win32", "build_rpm.sh renders the spec and drives the rpm build for a Linux build host (bash; on Windows `bash` is WSL's)")
class Render(unittest.TestCase):
    def test_fills_every_placeholder(self):
        r = sh("render", "1.0.47")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("@", re.sub(r"<[^>]+@[^>]+>", "", r.stdout))  # only the changelog email keeps an @
        t = tags(r.stdout)
        self.assertEqual(t["Version"], ["1.0.47"])
        self.assertEqual(t["Release"], ["1%{?dist}"])
        self.assertEqual(t["Source0"], ["logicpacks-1.0.47-py3-none-any.whl"])
        self.assertIn("lp.__version__ == '1.0.47'", r.stdout)
        self.assertIn("- 1.0.47-1", r.stdout)

    def test_release_and_prerelease(self):
        r = sh("render", "1.0.48rc1", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = tags(r.stdout)
        self.assertEqual(t["Version"], ["1.0.48~rc1"])
        self.assertEqual(t["Release"], ["3%{?dist}"])
        self.assertEqual(t["Source0"], ["logicpacks-1.0.48rc1-py3-none-any.whl"])

    def test_version_mapping(self):
        for py, want in (("1.0.47", "1.0.47"), ("2.0", "2.0"), ("1.0.48a2", "1.0.48~a2"), ("1.0.48b1", "1.0.48~b1"),
                         ("1.0.48.dev3", "1.0.48~dev3"), ("1.0.48.post1", "1.0.48^post1")):
            r = sh("version", py)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, want), py)

    def test_bad_input_exit_2(self):
        for args in (("render", "1.0.47-1"), ("render", "1.0;rm"), ("render", "1.0.47", "1 2"), ("render",), ("version", "abc"),
                     ("nope",), ("box", "--fedora", "41;x")):
            r = sh(*args)
            self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))

    def test_option_without_value_exit_2(self):
        for args in (("rpm", "--wheel"), ("rpm", "--out"), ("box", "--ref"), ("box", "--fedora"), ("rpm", "--extras", "")):
            r = sh(*args)
            self.assertEqual(r.returncode, 2, (args, r.stderr))
            self.assertIn("needs a value", r.stderr)
            self.assertNotIn("unbound variable", r.stderr)

    def test_help_is_the_comment_block_only(self):
        r = sh("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Exit codes:", r.stdout)
        self.assertNotIn("set -euo", r.stdout)
        self.assertNotIn("#!/bin/bash", r.stdout)

    def test_remote_script_parses_and_watches_load(self):
        with open(BUILD) as f:
            src = f.read()
        remote = src.split('ssh "$H" "bash -s" <<EOF', 1)[1].split("\nEOF\n", 1)[0].split("\n", 1)[1]
        # what the build host receives: the local shell expands $VAR and $(...) and turns \$ into $
        filled = remote.replace("$R", "/var/lib/lpd-build/wf-distro-rpm-20261231000000").replace("$name", "n").replace(
            "$img", "fedora:43").replace("$rel", "1").replace("$verify", "1").replace("$EXTRA_DIRS_IN_TREE", "install/man")
        filled = filled.replace("\\$", "$")
        r = subprocess.run(["bash", "-n"], input=filled, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("l >= 40", remote)            # HELPER-RULES: pause at load 40 while running
        self.assertIn("docker pause", remote)
        self.assertIn("docker unpause", remote)
        self.assertIn("trap 'exit 129' HUP INT PIPE TERM", remote)
        self.assertIn('if [ "\\$rc" != 0 ]; then own_dir', remote)  # failed or cut-off runs remove the remote work dir
        self.assertIn("sleep 3600; case \\$R in /var/lib/lpd-build/wf-distro-rpm-[0-9]*) rm -rf \\$R", remote)

    def test_also_image_is_checked_before_any_ssh(self):
        # a bad --also image is refused locally (exit 2) before LPC_BUILD_HOST= is even read
        for bad in ("rocky", "Rocky:10", "x;rm:1", "a:b c"):
            r = sh("box", "--also", bad, env=dict(os.environ, LPC_BUILD_HOST=""))
            self.assertEqual(r.returncode, 2, (bad, r.stderr))
            self.assertIn("bad --also image", r.stderr)
        r = sh("box", "--also", env=dict(os.environ, LPC_BUILD_HOST=""))
        self.assertEqual(r.returncode, 2)
        self.assertIn("needs a value", r.stderr)
        r = sh("box", "--also", "rockylinux/rockylinux:10", env=dict(os.environ, LPC_BUILD_HOST=""))
        self.assertEqual(r.returncode, 2)
        self.assertIn("set LPC_BUILD_HOST=", r.stderr)

    def test_verify_covers_every_image_and_the_cups_first_clash_note(self):
        with open(BUILD) as f:
            src = f.read()
        remote = src.split('ssh "$H" "bash -s" <<EOF', 1)[1].split("\nEOF\n", 1)[0]
        self.assertIn('for VIMG in "\\$IMG" \\$ALSO; do', remote)
        self.assertIn('"\\$VIMG" bash -ec', remote)
        self.assertIn("is another program called lpc", remote)        # %post note when cups-client came first
        self.assertIn("the printer lpc kept", remote)                  # rpm -e leaves /usr/bin/lpc alone
        self.assertIn('for i in \\$pulled_also; do docker rmi', remote)  # images pulled for --also are removed

    def test_rpm_mode_needs_rpmbuild_or_wheel(self):
        r = sh("rpm", "--wheel", "/nonexistent.whl", "--out", tempfile.gettempdir())
        self.assertEqual(r.returncode, 2)

    def test_script_is_strict_and_never_runs_docker_locally(self):
        with open(BUILD) as f:
            src = f.read()
        self.assertIn("set -euo pipefail", src)
        docker_lines = [l for l in src.splitlines() if re.search(r"\bdocker (run|pull|rmi|rm)\b", l)]
        self.assertTrue(docker_lines)
        # every docker command sits inside the heredoc sent to the build host (between <<EOF and EOF)
        body = src.split('ssh "$H" "bash -s" <<EOF', 1)
        self.assertEqual(len(body), 2)
        remote = body[1].split("\nEOF\n", 1)[0]
        for l in docker_lines:
            self.assertIn(l, remote)
        self.assertIn("/proc/loadavg", remote)
        self.assertIn("l < 30", remote)
        self.assertIn("nice -n 19", remote)
        self.assertIn("docker rmi", remote)
        # the remote cleanup only removes its own timestamped dir
        self.assertIn("/var/lib/lpd-build/wf-distro-rpm-[0-9]*) rm -rf $R", src)


class Helper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lprpmtest")
        self.addCleanup(shutil.rmtree, self.tmp)

    def p(self, *a):
        return os.path.join(self.tmp, *a)

    def run_helper(self, *args):
        return subprocess.run([sys.executable, HELPER] + list(args), capture_output=True, text=True, timeout=60)

    def test_layout_constants_match_shared_layout(self):
        self.assertEqual(H.LIBDIR, LAYOUT["libdir"])
        self.assertEqual(H.BINDIR, LAYOUT["bindir"])
        self.assertEqual(H.BASH_DIR, LAYOUT["bash"])
        self.assertEqual(H.ZSH_DIR, LAYOUT["zsh"])
        self.assertEqual(H.FISH_DIR, LAYOUT["fish"])
        self.assertEqual(H.MAN1_DIR, LAYOUT["man1"])
        self.assertEqual(H.COMMANDS, ("lpc", "logicpacks"))
        with open(os.path.join(KIT, "README.md")) as f:
            readme = f.read()
        for path in LAYOUT.values():
            self.assertIn(path, readme)

    def test_deb_layout_agrees_when_present(self):
        deb = os.path.join(ROOT, "install", "distros", "deb")
        if not os.path.isdir(deb):
            self.skipTest("install/distros/deb not merged yet")
        text = ""
        for dp, _, fns in os.walk(deb):
            for fn in fns:
                try:
                    with open(os.path.join(dp, fn)) as f:
                        text += f.read()
                except (UnicodeDecodeError, OSError):
                    pass
        for path in (LAYOUT["libdir"], "/usr/bin/lpc", "/usr/bin/logicpacks", H.LPC_DIR, H.PROFILE_SH[0], H.FISH_CONF[0]):
            self.assertIn(path, text, "the .deb should use the same %s" % path)

    @unittest.skipIf(sys.platform == "win32", "rpm packaging: lp_rpm_install.py lays out the buildroot in rpmbuild's %install on Linux (POSIX paths, #! wrappers)")
    def test_buildroot_layout_and_filelist(self):
        w = make_wheel(self.p("logicpacks-9.9.9-py3-none-any.whl"), extra={
            "logicpacks-9.9.9.data/purelib/lp/extra_mod.py": "X = 1\n",
            "logicpacks-9.9.9.data/scripts/logicpacks": "#!python\n"})
        ex = self.p("extras")
        for rel, body in (("completions/lpc.bash", "complete -F _lpc lpc\n"), ("completions/_lpc", "#compdef lpc\n"),
                          ("completions/lpc.fish", "complete -c lpc\n"), ("man/lpc.1", ".TH LPC 1\n"),
                          ("man/logicpacks.1", ".TH LOGICPACKS 1\n"), ("completions/bash/logicpacks", "complete logicpacks\n"),
                          ("README.txt", "ignored\n")):
            os.makedirs(os.path.dirname(self.p("extras", rel)), exist_ok=True)
            with open(self.p("extras", rel), "w") as f:
                f.write(body)
        root = self.p("buildroot")
        r = self.run_helper("--wheel", w, "--root", root, "--extras", ex, "--filelist", self.p("files"))
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.p("files")) as f:
            lines = f.read().split()
        self.assertEqual(lines, ["/usr/lib/logicpacks", "/usr/bin/logicpacks",
                                 "%config(noreplace)", "/etc/profile.d/logicpacks.sh",
                                 "/usr/share/fish/vendor_conf.d/logicpacks.fish",
                                 "/usr/share/bash-completion/completions/logicpacks",
                                 "/usr/share/bash-completion/completions/lpc",
                                 "/usr/share/fish/vendor_completions.d/lpc.fish",
                                 "/usr/share/man/man1/logicpacks.1*", "/usr/share/man/man1/lpc.1*",
                                 "/usr/share/zsh/site-functions/_lpc"])
        lines = [l for l in lines if l != "%config(noreplace)"]
        # no /usr/bin/lpc: Fedora's cups-client has /usr/bin/lpc (the printer tool); lpc is in LPC_DIR, owned via libdir
        self.assertFalse(os.path.exists(os.path.join(root, "usr/bin/lpc")))
        for line in lines:  # every listed path exists in the build root, under the shared layout
            self.assertTrue(any(line.startswith(v) for v in list(LAYOUT.values()) + ["/etc/profile.d/", "/usr/share/fish/vendor_conf.d/"]), line)
            self.assertTrue(os.path.exists(os.path.join(root, line.rstrip("*").lstrip("/"))), line)
        lib = os.path.join(root, "usr/lib/logicpacks")
        self.assertTrue(os.path.isfile(os.path.join(lib, "lp/lpc/main.py")))
        self.assertTrue(os.path.isfile(os.path.join(lib, "lp/extra_mod.py")))  # .data/purelib folded in
        self.assertTrue(os.path.isdir(os.path.join(lib, "logicpacks-9.9.9.dist-info")))
        self.assertFalse(os.path.exists(os.path.join(lib, "lp/__pycache__")))
        self.assertFalse(any(n.endswith(".data") for n in os.listdir(lib)))
        wrapper = os.path.join(root, "usr/lib/logicpacks/bin/lpc")
        self.assertEqual(os.stat(wrapper).st_mode & 0o777, 0o755)
        with open(os.path.join(root, "etc/profile.d/logicpacks.sh")) as f:
            self.assertEqual(f.read(), H.PROFILE_SH[1])
        self.assertIn('PATH="/usr/lib/logicpacks/bin${PATH:+:$PATH}"', H.PROFILE_SH[1])
        with open(wrapper) as f:
            src = f.read()
        self.assertTrue(src.startswith("#!/usr/bin/python3 -s\n"))
        self.assertIn('LIBDIR = "/usr/lib/logicpacks"', src)
        self.assertIn("sys.path.insert(0, LIBDIR)", src)
        self.assertIn('os.environ["PYTHONPATH"] = LIBDIR', src)
        self.assertIn('os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")', src)
        with open(os.path.join(lib, "logicpacks-distro.json")) as f:
            self.assertEqual(json.load(f), {"manager": "rpm", "upgrade": "sudo dnf upgrade logicpacks"})
        self.assertIn("from lp.lpc.main import entry", src)
        self.assertNotIn(root, src)  # the build root never leaks into the payload

    @unittest.skipIf(sys.platform == "win32", "rpm packaging: lp_rpm_install.py lays out the buildroot in rpmbuild's %install on Linux (POSIX paths, #! wrappers)")
    def test_wrappers_run_and_pass_exit_code(self):
        w = make_wheel(self.p("logicpacks-9.9.9-py3-none-any.whl"))
        lib, bindir = self.p("lib"), self.p("bin")
        r = self.run_helper("--wheel", w, "--root", "/", "--libdir", lib, "--bindir", bindir, "--no-path-snippets")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(bindir, "lpc")))
        a = subprocess.run([sys.executable, os.path.join(lib, "bin", "lpc"), "--version"], capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual((a.returncode, a.stdout.strip()), (3, "lpc 9.9.9 ['--version']"))
        b = subprocess.run([sys.executable, os.path.join(bindir, "logicpacks"), "x"], capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual((b.returncode, b.stdout.strip()), (0, "logicpacks 9.9.9 ['x']"))
        # running the wrappers never writes bytecode into the package folder (rpm -V clean, rpm -e leaves nothing)
        strays = [dp for dp, dns, fns in os.walk(lib) if "__pycache__" in dp or any(f.endswith(".pyc") for f in fns)]
        self.assertEqual(strays, [])

    @unittest.skipIf(sys.platform == "win32", "rpm packaging: lp_rpm_install.py lays out the buildroot in rpmbuild's %install on Linux (POSIX paths, #! wrappers)")
    def test_children_find_the_package(self):
        """`python3 -m lp` started by the CLI (util.lp_command, gpu workers, systemd units) imports from the private libdir."""
        w = make_wheel(self.p("logicpacks-9.9.9-py3-none-any.whl"))
        lib, bindir = self.p("lib"), self.p("bin")
        r = self.run_helper("--wheel", w, "--root", "/", "--libdir", lib, "--bindir", bindir, "--manager", "deb",
                            "--upgrade", "sudo apt upgrade logicpacks", "--no-path-snippets")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(lib, "logicpacks-distro.json")) as f:
            self.assertEqual(json.load(f)["upgrade"], "sudo apt upgrade logicpacks")
        for pp in (None, "", "/elsewhere"):
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE")}
            if pp is not None:
                env["PYTHONPATH"] = pp
            a = subprocess.run([sys.executable, os.path.join(lib, "bin", "lpc"), "spawn"], capture_output=True, text=True,
                               cwd=self.tmp, env=env, timeout=60)
            self.assertEqual((a.returncode, a.stdout.strip()), (0, "child 9.9.9 1"), (pp, a.stderr))
        strays = [dp for dp, dns, fns in os.walk(lib) if "__pycache__" in dp or any(f.endswith(".pyc") for f in fns)]
        self.assertEqual(strays, [])

    def test_refuses_bad_wheels(self):
        cases = {
            "no lpc": make_wheel(self.p("a.whl"), scripts={"logicpacks": "lp.cli:main"}),
            "platform": make_wheel(self.p("b.whl"), tag="cp39-cp39-linux_x86_64"),
            "unsafe": make_wheel(self.p("c.whl"), extra={"../evil.py": "x"}),
            "data dir": make_wheel(self.p("d.whl"), extra={"logicpacks-9.9.9.data/data/share/x": "x"}),
            "nested attr": make_wheel(self.p("e.whl"), scripts={"logicpacks": "lp.cli:main", "lpc": "lp.lpc:main.entry"}),
        }
        for why, w in cases.items():
            r = self.run_helper("--wheel", w, "--root", self.p("root-" + why.replace(" ", "")))
            self.assertEqual(r.returncode, 2, (why, r.stdout, r.stderr))
            self.assertIn("lp_rpm_install:", r.stderr)
        r = self.run_helper("--wheel", self.p("missing.whl"), "--root", self.p("r"))
        self.assertEqual(r.returncode, 2)

    @unittest.skipIf(sys.platform == "win32", "rpm packaging: lp_rpm_install.py lays out the buildroot in rpmbuild's %install on Linux (POSIX paths, #! wrappers)")
    def test_classify_extra(self):
        c = H.classify_extra
        self.assertEqual(c("x/lpc.bash-completion"), "/usr/share/bash-completion/completions/lpc")
        self.assertEqual(c("x/lpc.zsh"), "/usr/share/zsh/site-functions/_lpc")
        self.assertEqual(c("x/lpc-gen.1"), "/usr/share/man/man1/lpc-gen.1")
        self.assertIsNone(c("x/lpc"))  # a bare name outside bash/ is ambiguous
        self.assertIsNone(c("x/other.fish"))


@unittest.skipIf(sys.platform == "win32", "rpm packaging: lp_rpm_install.py lays out the buildroot in rpmbuild's %install on Linux (POSIX paths, #! wrappers)")
class RealPackage(unittest.TestCase):
    """End to end with this checkout's real lp package: pack it as the wheel would, install with the helper, run the wrappers."""

    def test_real_package_noarch_and_runs(self):
        for top in ("lp", "logicpacks"):
            for dp, dns, fns in os.walk(os.path.join(ROOT, top)):
                dns[:] = [d for d in dns if d != "__pycache__"]
                for fn in fns:
                    with open(os.path.join(dp, fn), "rb") as f:
                        head = f.read(4)
                    self.assertNotIn(head, (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"MZ\x90\x00"),
                                     "native file in a noarch package: %s" % os.path.join(dp, fn))
        with open(os.path.join(ROOT, "pyproject.toml")) as f:
            py = f.read()
        scripts = dict(re.findall(r'(?m)^(\w+) = "([\w.:]+)"$', py.split("[project.scripts]", 1)[1].split("\n[", 1)[0]))
        self.assertEqual(scripts.get("logicpacks"), "lp.cli:main")
        if "lpc" not in scripts:  # lpc lands with M0 (lpc/core); until then the wheel lacks it
            scripts["lpc"] = "lp.cli:main"
        sys.path.insert(0, ROOT)
        try:
            import lp
            version = lp.__version__
        finally:
            sys.path.remove(ROOT)
        tmp = tempfile.mkdtemp(prefix="lprpmreal")
        self.addCleanup(shutil.rmtree, tmp)
        whl = os.path.join(tmp, "logicpacks-%s-py3-none-any.whl" % version)
        info = "logicpacks-%s.dist-info" % version
        with zipfile.ZipFile(whl, "w", zipfile.ZIP_DEFLATED) as z:
            for top in ("lp", "logicpacks"):
                for dp, dns, fns in os.walk(os.path.join(ROOT, top)):
                    dns[:] = [d for d in dns if d != "__pycache__"]
                    for fn in fns:
                        full = os.path.join(dp, fn)
                        z.write(full, os.path.relpath(full, ROOT))
            z.writestr(info + "/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
            z.writestr(info + "/entry_points.txt", "[console_scripts]\n" + "".join("%s = %s\n" % kv for kv in scripts.items()))
        lib, bindir = os.path.join(tmp, "lib"), os.path.join(tmp, "bin")
        r = subprocess.run([sys.executable, HELPER, "--wheel", whl, "--root", "/", "--libdir", lib, "--bindir", bindir,
                            "--no-path-snippets"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        env = dict(os.environ, HOME=tmp, PYTHONPATH="", LP_NO_UPDATE_CHECK="1")
        where = {"logicpacks": bindir, "lpc": os.path.join(lib, "bin")}
        for cmd in ("logicpacks", "lpc"):
            out = subprocess.run([sys.executable, os.path.join(where[cmd], cmd), "--version"], capture_output=True, text=True,
                                 cwd=tmp, env=env, timeout=60)
            self.assertEqual(out.returncode, 0, (cmd, out.stderr))
            self.assertIn(version, out.stdout, cmd)
        # the real util.lp_command() child, started from the wrapper's own environment (no PYTHONPATH of ours)
        with open(os.path.join(lib, "bin", "lpc")) as f:
            preamble = f.read().split("\nfrom ", 1)[0]
        probe = preamble + (
            "\nimport subprocess\nfrom lp import util\n"
            "r = subprocess.run(util.lp_command() + ['--version'], capture_output=True, text=True)\n"
            "print('RC', r.returncode, r.stdout.strip(), r.stderr.strip()[-200:])\n"
            "from lp import selfupdate\nprint('HINT', selfupdate.upgrade_hint())\n")
        out = subprocess.run([sys.executable, "-s", "-c", probe], capture_output=True, text=True, cwd=tmp, env=env, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        rc_line = [l for l in out.stdout.splitlines() if l.startswith("RC ")][0]
        self.assertTrue(rc_line.startswith("RC 0 "), rc_line)
        self.assertIn(version, rc_line)
        self.assertIn("HINT sudo dnf upgrade logicpacks", out.stdout)
        # `logicpacks self-update` on a distro install names the package manager, offline (no manifest fetch first)
        su = subprocess.run([sys.executable, os.path.join(bindir, "logicpacks"), "self-update"], capture_output=True,
                            text=True, cwd=tmp, env=dict(env, LP_UPDATE_URL="http://127.0.0.1:9/none"), timeout=60)
        self.assertNotEqual(su.returncode, 0)
        self.assertIn("sudo dnf upgrade logicpacks", su.stdout + su.stderr)
        self.assertNotIn("git pull", su.stdout + su.stderr)
        strays = [dp for dp, dns, fns in os.walk(lib) if "__pycache__" in dp or any(f.endswith(".pyc") for f in fns)]
        self.assertEqual(strays, [])


class SelfUpdateHint(unittest.TestCase):
    """lp/selfupdate.py: the distro marker wins over the pip / source-checkout guesses."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        self.addCleanup(sys.path.remove, ROOT)
        from lp import selfupdate
        self.su = selfupdate
        self.tmp = tempfile.mkdtemp(prefix="lprpmsu")
        self.addCleanup(shutil.rmtree, self.tmp)
        os.makedirs(os.path.join(self.tmp, "lp"))
        self.fake = os.path.join(self.tmp, "lp", "selfupdate.py")

    def hint(self, marker):
        if marker is not None:
            with open(os.path.join(self.tmp, "logicpacks-distro.json"), "w") as f:
                f.write(marker)
        orig_file, orig_pyz = self.su.__file__, self.su.current_pyz
        self.su.__file__, self.su.current_pyz = self.fake, (lambda: None)
        try:
            return self.su.distro_package(), self.su.upgrade_hint()
        finally:
            self.su.__file__, self.su.current_pyz = orig_file, orig_pyz

    def test_marker(self):
        d, h = self.hint(json.dumps({"manager": "rpm", "upgrade": "sudo dnf upgrade logicpacks"}))
        self.assertEqual(d, {"manager": "rpm", "upgrade": "sudo dnf upgrade logicpacks"})
        self.assertEqual(h, "sudo dnf upgrade logicpacks")

    def test_no_or_bad_marker(self):
        for marker in (None, "not json", "[]", json.dumps({"manager": "rpm"})):
            d, h = self.hint(marker)
            self.assertIsNone(d, marker)
            self.assertEqual(h, "lp self-update", marker)

    def test_self_update_refuses_on_distro_install(self):
        with open(os.path.join(self.tmp, "logicpacks-distro.json"), "w") as f:
            json.dump({"manager": "rpm", "upgrade": "sudo dnf upgrade logicpacks"}, f)
        orig_file, orig_pyz, orig_latest = self.su.__file__, self.su.current_pyz, self.su.latest
        self.su.__file__, self.su.current_pyz = self.fake, (lambda: None)
        self.su.latest = lambda *a, **k: self.fail("must not fetch the manifest")
        try:
            class A:
                check = False
                force = False
            with self.assertRaises(self.su.LpError) as e:
                self.su.cmd_self_update(A())
            self.assertIn("sudo dnf upgrade logicpacks", str(e.exception))
        finally:
            self.su.__file__, self.su.current_pyz, self.su.latest = orig_file, orig_pyz, orig_latest


if __name__ == "__main__":
    unittest.main()
