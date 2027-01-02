"""install/distros/meta.json is the one metadata source for every distro package, and install/distros/clash-check.sh is
the one lpc name-clash check wired into the deb postinst, the rpm %post, the AUR .install file, install.sh and the smoke
matrix. These tests run meta.py for real (check, drift, write) and run every inlined copy of the clash check in real
shells against temp folders that stand in for /usr/sbin, /usr/bin and friends."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DISTROS = os.path.join(ROOT, "install", "distros")
META = os.path.join(DISTROS, "meta.py")
CLASH = os.path.join(DISTROS, "clash-check.sh")
sys.path.insert(0, DISTROS)
import meta  # noqa: E402

SHELLS = [s for s in ("sh", "dash", "bash", "zsh") if shutil.which(s)]
LP_LPC = "#!/usr/bin/python3\n# lpc: installed by the logicpacks distro package\n"
CUPS_LPC = "#!/bin/sh\necho 'lpc: not implemented by the CUPS version of lpc'\n"


def rd(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def wr(p, text, mode=0o755):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(p, mode)


class MetaSource(unittest.TestCase):
    def test_check_is_clean_on_the_repo(self):
        r = subprocess.run([sys.executable, META, "check", "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["ok"], out["changed"]), (True, []))
        self.assertEqual(out["version"], meta.lp_version())

    def test_meta_agrees_with_pyproject_and_deps(self):
        m = meta.load()
        self.assertEqual(m["package"], "logicpacks")
        self.assertEqual(sorted(m["commands"]), ["logicpacks", "lpc"])
        self.assertLessEqual(len(m["summary"]), 78)
        for rel in m["extras"].values():
            self.assertTrue(os.path.isfile(os.path.join(ROOT, rel)), rel)

    def test_every_package_carries_the_same_values(self):
        """Spot-check the written files against meta.json (meta.py check covers them all; this proves it is not a no-op)."""
        m = meta.load()
        nuspec = rd(os.path.join(DISTROS, "chocolatey", "lpc.nuspec"))
        self.assertIn("<summary>%s</summary>" % m["summary"], nuspec)
        self.assertIn("<version>%s</version>" % meta.choco_version(m["version"]), nuspec)
        self.assertIn("<licenseUrl>%s</licenseUrl>" % m["urls"]["license"], nuspec)
        snap = rd(os.path.join(ROOT, "snap", "snapcraft.yaml"))
        self.assertIn("version: '%s'" % m["version"], snap)
        self.assertIn("summary: '%s'" % m["summary"], snap)
        spec = rd(os.path.join(DISTROS, "rpm", "logicpacks.spec"))
        self.assertRegex(spec, r"(?m)^Summary:\s+%s$" % re.escape(m["summary"]))
        self.assertRegex(spec, r"(?m)^Requires:\s+python3-cryptography >= %s$" % m["cryptography_min"])
        for pkg in m["ids"]["aur"]:
            pb = rd(os.path.join(DISTROS, "aur", pkg, "PKGBUILD"))
            self.assertIn('pkgdesc="%s"' % m["summary"], pb)
            self.assertIn("# Maintainer: %s" % m["maintainer"], pb)
        scoop = json.loads(rd(os.path.join(DISTROS, "windows", "scoop", "lpc.json")))
        self.assertEqual((scoop["homepage"], scoop["license"]), (m["urls"]["homepage"], m["license"]))
        loc = rd(os.path.join(DISTROS, "windows", "winget", "templates", "TechRealm.LogicPacks.locale.en-US.yaml"))
        self.assertIn('ShortDescription: "%s"' % m["summary"], loc)
        sys.path.insert(0, os.path.join(DISTROS, "deb"))
        try:
            import build_deb
        finally:
            sys.path.pop(0)
        self.assertEqual(build_deb.DEFAULT_MAINTAINER, m["maintainer"])
        self.assertEqual(build_deb.PYTHON_DEPENDS, "python3 (>= %s)" % m["python_min"])
        self.assertTrue(build_deb.DESCRIPTION.startswith(m["summary"] + "\n"))
        nix = rd(os.path.join(DISTROS, "nix", "package.nix"))
        self.assertIn("builtins.fromJSON (builtins.readFile ../meta.json)", nix)
        self.assertIn("meta'.extras", nix)
        self.assertNotIn("/install/completions", nix)       # the old paths that never matched the generated files
        rpm_sh = rd(os.path.join(DISTROS, "rpm", "build_rpm.sh"))
        self.assertIn('EXTRA_DIRS_IN_TREE="docs/lpc/man install/distros/completions"', rpm_sh)

    def test_choco_version(self):
        for py, choco in (("1.1.0", "1.1.0"), ("1.0.48rc1", "1.0.48-rc1"), ("1.0.48a2", "1.0.48-a2"),
                          ("1.0.48.dev3", "1.0.48-dev3")):
            self.assertEqual(meta.choco_version(py), choco)
        with self.assertRaises(meta.Bad):
            meta.choco_version("1.0.48+local")

    def _copy_tree(self):
        """A throwaway copy of what meta.py reads and writes."""
        t = tempfile.mkdtemp(prefix="lp-meta-")
        self.addCleanup(shutil.rmtree, t)
        for rel in ("install", "snap", "docs/lpc/man"):
            shutil.copytree(os.path.join(ROOT, rel), os.path.join(t, rel), ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(t, "lp"))
        for rel in ("pyproject.toml", "lp/__init__.py", "lp/deps.py"):
            shutil.copy2(os.path.join(ROOT, rel), os.path.join(t, rel))
        return t

    def test_drift_is_found_then_written_everywhere(self):
        t = self._copy_tree()
        path = os.path.join(t, "install", "distros", "meta.json")
        m = json.loads(rd(path))
        m["summary"] = "LogicPacks lpc: a changed one-line summary for the drift test"
        m["urls"]["homepage"] = "https://example.logicpacks.io"
        wr(path, json.dumps(m, indent=2) + "\n", 0o644)
        # homepage must match pyproject too: change both, as a real edit would
        pp = os.path.join(t, "pyproject.toml")
        wr(pp, rd(pp).replace('Homepage = "https://logicpacks.io"', 'Homepage = "https://example.logicpacks.io"'), 0o644)
        r = meta.run("check", root=t)
        self.assertFalse(r["ok"])
        for rel in ("install/distros/chocolatey/lpc.nuspec", "snap/snapcraft.yaml", "install/distros/rpm/logicpacks.spec",
                    "install/distros/deb/build_deb.py", "install/distros/aur/logicpacks/PKGBUILD",
                    "install/distros/aur/logicpacks-bin/.SRCINFO", "install/distros/windows/scoop/lpc.json",
                    "install/distros/windows/winget/templates/TechRealm.LogicPacks.locale.en-US.yaml"):
            self.assertIn(rel, r["changed"])
        self.assertEqual(meta.run("write", root=t)["ok"], True)
        self.assertEqual(meta.run("check", root=t), {"ok": True, "version": meta.lp_version(), "changed": []})
        self.assertIn(m["summary"], rd(os.path.join(t, "install/distros/aur/logicpacks/.SRCINFO")))
        self.assertIn("https://example.logicpacks.io", rd(os.path.join(t, "install/distros/rpm/logicpacks.spec")))

    def test_disagreeing_with_pyproject_is_bad_input(self):
        t = self._copy_tree()
        path = os.path.join(t, "install", "distros", "meta.json")
        m = json.loads(rd(path))
        m["python_min"] = "3.8"
        m["cryptography_min"] = "40"
        wr(path, json.dumps(m), 0o644)
        with self.assertRaises(meta.Bad) as cm:
            meta.run("check", root=t)
        self.assertIn("requires-python", str(cm.exception))
        self.assertIn("cryptography", str(cm.exception))

    def test_cli_exit_codes(self):
        r = subprocess.run([sys.executable, META, "show", "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["version"], meta.lp_version())
        r = subprocess.run([sys.executable, META, "bogus"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)


@unittest.skipIf(sys.platform == "win32", "clash-check.sh is a POSIX sh check of a colon-separated Linux/macOS PATH for the printer lpc; not used on Windows")
class ClashCheck(unittest.TestCase):
    """The standalone script, run in every POSIX shell on this machine."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="lp-clash-")
        self.addCleanup(shutil.rmtree, self.t)
        self.d = {n: os.path.join(self.t, n) for n in ("local", "sbin", "bin", "home", "sbin2")}
        for p in self.d.values():
            os.makedirs(p)

    def run_check(self, shell, path, *extra):
        r = subprocess.run([shell, CLASH, "--path", path, "--json"] + list(extra), capture_output=True, text=True, timeout=30)
        return r.returncode, json.loads(r.stdout) if r.stdout.strip() else None, r.stderr

    def test_states_in_every_shell(self):
        d = self.d
        path = ":".join([d["local"], d["sbin"], d["bin"], d["home"]])
        for sh in SHELLS:
            with self.subTest(shell=sh):
                for p in (d["sbin"], d["bin"], d["home"]):
                    if os.path.lexists(os.path.join(p, "lpc")):
                        os.remove(os.path.join(p, "lpc"))
                rc, out, _ = self.run_check(sh, path)
                self.assertEqual((rc, out["state"], out["first"]), (2, "none", ""))
                wr(os.path.join(d["bin"], "lpc"), LP_LPC)
                rc, out, _ = self.run_check(sh, path)
                self.assertEqual((rc, out["state"], out["first"], out["others"]), (0, "logicpacks", d["bin"] + "/lpc", []))
                wr(os.path.join(d["sbin"], "lpc"), CUPS_LPC)                     # the printer tool comes first
                rc, out, _ = self.run_check(sh, path)
                self.assertEqual((rc, out["state"], out["first"]), (1, "other", d["sbin"] + "/lpc"))
                rc, out, _ = self.run_check(sh, ":".join([d["home"], d["bin"], d["sbin"]]))
                self.assertEqual((rc, out["others"]), (0, [d["sbin"] + "/lpc"]))    # seen, but ours runs
                wr(os.path.join(d["home"], "lpc"), "#!/bin/sh\nexec ~/.local/share/uv/tools/logicpacks/bin/python -m lp\n")
                rc, out, _ = self.run_check(sh, ":".join([d["home"], d["sbin"]]))
                self.assertEqual(rc, 0)                                             # a uv launcher is LogicPacks too

    def test_links_trailing_slashes_and_empty_entries(self):
        d = self.d
        wr(os.path.join(d["sbin"], "lpc"), CUPS_LPC)
        os.symlink(os.path.join(d["sbin"], "lpc"), os.path.join(d["sbin2"], "lpc"))   # usrmerge: one program, two paths
        wr(os.path.join(d["bin"], "lpc"), LP_LPC)
        os.symlink(os.path.join(d["bin"], "lpc"), os.path.join(d["local"], "lpc"))    # a link to ours is ours
        rc, out, _ = self.run_check("sh", "::%s/:%s:%s:%s" % (d["sbin"], d["sbin2"], d["local"], d["bin"]))
        self.assertEqual((rc, out["others"]), (1, [d["sbin"] + "/lpc"]))
        rc, out, _ = self.run_check("sh", "%s:%s:%s" % (d["local"], d["sbin"], d["sbin2"]))
        self.assertEqual((rc, out["first"]), (0, d["local"] + "/lpc"))

    def test_not_executable_or_a_folder_is_ignored(self):
        d = self.d
        wr(os.path.join(d["sbin"], "lpc"), CUPS_LPC, 0o644)
        os.makedirs(os.path.join(d["local"], "lpc"))
        wr(os.path.join(d["bin"], "lpc"), LP_LPC)
        rc, out, _ = self.run_check("sh", ":".join([d["local"], d["sbin"], d["bin"]]))
        self.assertEqual(rc, 0)

    def test_text_mode_and_usage(self):
        d = self.d
        wr(os.path.join(d["sbin"], "lpc"), CUPS_LPC)
        r = subprocess.run(["sh", CLASH, "--path", d["sbin"]], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not LogicPacks", r.stderr)
        self.assertIn(d["sbin"] + "/lpc", r.stderr)
        self.assertEqual(subprocess.run(["sh", CLASH, "--bogus"], capture_output=True, timeout=30).returncode, 3)

    def test_it_never_runs_the_other_lpc(self):
        d = self.d
        marker = os.path.join(self.t, "ran")
        wr(os.path.join(d["sbin"], "lpc"), "#!/bin/sh\ntouch %s\n" % marker)
        self.run_check("sh", d["sbin"])
        self.assertFalse(os.path.exists(marker))

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_shellcheck(self):
        r = subprocess.run(["shellcheck", "-s", "sh", CLASH], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout)


class InlinedCopies(unittest.TestCase):
    """Each place that carries the check holds the exact block from clash-check.sh, and runs."""

    def setUp(self):
        self.m = meta.load()
        self.block = meta.clash_block()
        self.t = tempfile.mkdtemp(prefix="lp-clash-inl-")
        self.addCleanup(shutil.rmtree, self.t)
        self.sbin, self.bin, self.lpcdir = (os.path.join(self.t, n) for n in ("sbin", "bin", "lpcdir"))
        for p in (self.sbin, self.bin, self.lpcdir):
            os.makedirs(p)

    def swap(self, text, distro):
        """Point the script's usual PATH and lpc_dir at temp folders."""
        return (text.replace(self.m["clash"]["user_path"][distro], "%s:%s" % (self.sbin, self.bin))
                .replace(self.m["linux"]["lpc_dir"], self.lpcdir))

    def test_every_copy_is_the_block(self):
        self.assertIn(self.block, rd(os.path.join(ROOT, "install", "install.sh")))
        spec = rd(os.path.join(DISTROS, "rpm", "logicpacks.spec"))
        self.assertIn(self.block.replace("%", "%%"), spec)
        for pkg in self.m["ids"]["aur"]:
            inst = rd(os.path.join(DISTROS, "aur", pkg, "logicpacks.install"))
            self.assertIn("".join(("    " + line if line else "") + "\n" for line in self.block.splitlines()), inst)
        self.assertIn(self.block, dict(meta.deb_values(self.m))["POSTINST_CLASH"])

    def _expect(self, r, other):
        self.assertEqual(r.returncode, 0, r.stderr)
        if other:
            self.assertIn("%s/lpc is another program called lpc" % other, r.stderr)
            self.assertIn("run %s/lpc" % self.lpcdir, r.stderr)
        else:
            self.assertEqual(r.stderr, "")

    @unittest.skipIf(sys.platform == "win32", "the rpm %post scriptlet is POSIX sh run by rpm on Linux")
    def test_rpm_post_runs(self):
        spec = rd(os.path.join(DISTROS, "rpm", "logicpacks.spec"))
        post = spec.split("# >>> rpm-post", 1)[1].split("# <<< rpm-post", 1)[0].split("\n", 1)[1].replace("%%", "%")
        path = os.path.join(self.t, "post.sh")
        wr(path, self.swap(post, "rpm"))
        r = subprocess.run(["sh", path, "1"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIn("lpc is in %s" % self.lpcdir, r.stderr)                 # Fedora without cups-client: no lpc yet
        wr(os.path.join(self.bin, "lpc"), CUPS_LPC)                           # cups-client's /usr/bin/lpc
        self._expect(subprocess.run(["sh", path, "1"], capture_output=True, text=True, timeout=30), self.bin)

    @unittest.skipIf(sys.platform == "win32", "the AUR .install hooks are bash run by pacman on Arch Linux")
    def test_aur_install_runs(self):
        for pkg in self.m["ids"]["aur"]:
            path = os.path.join(self.t, pkg + ".install")
            wr(path, self.swap(rd(os.path.join(DISTROS, "aur", pkg, "logicpacks.install")), "aur"))
            wr(os.path.join(self.bin, "lpc"), CUPS_LPC)                       # Arch's cups owns /usr/bin/lpc
            for fn in ("post_install", "post_upgrade"):
                r = subprocess.run(["bash", "-c", 'source "$1"; %s 1.1.0-1' % fn, "x", path], capture_output=True,
                                   text=True, timeout=30)
                self._expect(r, self.bin)

    @unittest.skipIf(sys.platform == "win32", "the deb postinst is POSIX sh run by dpkg on Linux")
    def test_deb_postinst_quiet_without_cups(self):
        sys.path.insert(0, os.path.join(DISTROS, "deb"))
        try:
            import build_deb
        finally:
            sys.path.pop(0)
        path = os.path.join(self.t, "postinst")
        wr(path, self.swap(build_deb.postinst(), "deb").replace("python3 -m compileall", "true"))
        wr(os.path.join(self.bin, "lpc"), LP_LPC)                             # our /usr/bin/lpc only
        self._expect(subprocess.run(["sh", path, "configure"], capture_output=True, text=True, timeout=30), None)
        wr(os.path.join(self.sbin, "lpc"), CUPS_LPC)                          # cups-bsd's /usr/sbin/lpc comes first
        self._expect(subprocess.run(["sh", path, "configure"], capture_output=True, text=True, timeout=30), self.sbin)


class PathSnippets(unittest.TestCase):
    def setUp(self):
        self.m = meta.load()
        self.d = self.m["linux"]["lpc_dir"]

    @unittest.skipIf(sys.platform == "win32", "/etc/profile.d snippet: POSIX shells on Linux only")
    def test_profile_puts_lpc_dir_first_once(self):
        prof = meta.profile_sh(self.m)
        for sh in SHELLS:
            with self.subTest(shell=sh):
                f = tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False)
                self.addCleanup(os.remove, f.name)
                f.write(prof)
                f.close()
                r = subprocess.run([sh] + (["-f"] if sh == "zsh" else []) + ["-c", '. "$1"; . "$1"; printf %s "$PATH"', "x", f.name], capture_output=True,
                                   text=True, env={"PATH": "/usr/sbin:/usr/bin:/bin"}, timeout=30)
                want = "/usr/sbin:/usr/bin:/bin" if os.getuid() == 0 else self.d + ":/usr/sbin:/usr/bin:/bin"
                self.assertEqual(r.stdout, want)

    @unittest.skipIf(sys.platform == "win32", "/etc/profile.d snippet: POSIX shells on Linux only")
    def test_profile_finds_our_lpc_before_the_printer_tool(self):
        """A login shell on Ubuntu (PATH from /etc/environment) with the snippet, lpc_dir swapped for a temp one."""
        t = tempfile.mkdtemp(prefix="lp-prof-")
        self.addCleanup(shutil.rmtree, t)
        sbin, lpcdir = os.path.join(t, "sbin"), os.path.join(t, "lpcdir")
        wr(os.path.join(sbin, "lpc"), CUPS_LPC)
        wr(os.path.join(lpcdir, "lpc"), LP_LPC)
        prof = os.path.join(t, "logicpacks.sh")
        wr(prof, meta.profile_sh(self.m).replace(self.d, lpcdir), 0o644)
        r = subprocess.run(["sh", "-c", '. "$1"; command -v lpc; sh "$2" --json', "x", prof, CLASH], capture_output=True,
                           text=True, env={"PATH": sbin + ":/usr/bin:/bin"}, timeout=30)
        if os.getuid() != 0:
            lines = r.stdout.splitlines()
            self.assertEqual(lines[0], lpcdir + "/lpc")
            self.assertEqual(json.loads(lines[1])["others"], [sbin + "/lpc"])

    @unittest.skipUnless(shutil.which("fish"), "fish not installed")
    def test_fish_conf_parses(self):
        r = subprocess.run(["fish", "-n"], input=meta.fish_conf(self.m), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_fish_conf_shape(self):
        text = meta.fish_conf(self.m)
        self.assertIn("if test (id -u) != 0; and not contains -- %s $PATH" % self.d, text)
        self.assertIn("set -gx PATH %s $PATH" % self.d, text)


if __name__ == "__main__":
    unittest.main()
