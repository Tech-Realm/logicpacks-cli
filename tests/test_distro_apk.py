"""install/distros/alpine: the APKBUILD template, build_apk.sh (version mapping, render, input checks), the generated
post-install/post-upgrade clash note, and the APKBUILD's own check() and package() functions run for real on a small
wheel shaped like logicpacks.

Runs on any OS without docker (package() needs a Linux `install -D`). The container build/install/remove
(abuild in alpine with a throwaway key, apk add, lpc --version, logicpacks --version, apk del leaves nothing, cups-client
next to it) runs with LP_APK_BOX=1 and LPC_BUILD_HOST=user@host set: `build_apk.sh box`, docker on our build host only.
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
DISTROS = os.path.join(ROOT, "install", "distros")
KIT = os.path.join(DISTROS, "alpine")
APKBUILD = os.path.join(KIT, "APKBUILD")
BUILD = os.path.join(KIT, "build_apk.sh")
HELPER = os.path.join(DISTROS, "rpm", "lp_rpm_install.py")
sys.path.insert(0, DISTROS)
import meta  # noqa: E402

LP_LPC = "#!/usr/bin/python3 -s\n# lpc: installed by the logicpacks distro package\n"
CUPS_LPC = "#!/bin/sh\necho 'lpc: not implemented by the CUPS version of lpc'\n"


def rd(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def wr(p, text, mode=0o755):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(p, mode)


# build_apk.sh, the APKBUILD functions and post-install/post-upgrade are Alpine shell scripts run with POSIX paths; on a
# Windows runner `bash` is the WSL launcher and sh gets C:\ paths, so the runs are for Linux/macOS (the text checks run everywhere)
POSIX_KIT = unittest.skipIf(os.name == "nt", "Alpine packaging shell scripts: run on Linux/macOS")


def sh(*args, **kw):
    kw.setdefault("timeout", 60)
    return subprocess.run(["bash", BUILD] + list(args), capture_output=True, text=True, **kw)


def make_wheel(path, version="9.9.9"):
    info = "logicpacks-%s.dist-info" % version
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("lp/__init__.py", "__version__ = %r\n" % version)
        z.writestr("lp/cli.py", "def main():\n    print('lp', __import__('lp').__version__)\n    return 0\n")
        z.writestr("lp/lpc/__init__.py", "")
        z.writestr("lp/lpc/main.py", "def entry():\n    print('lpc', __import__('lp').__version__)\n    return 0\n")
        z.writestr(info + "/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(info + "/METADATA", "Metadata-Version: 2.1\nName: logicpacks\nVersion: %s\n" % version)
        z.writestr(info + "/entry_points.txt", "[console_scripts]\nlogicpacks = lp.cli:main\nlpc = lp.lpc.main:entry\n")
    return path


def apkbuild_vars(text, names):
    """Source the APKBUILD in a real shell (as abuild does) and read variables back."""
    script = text + "\n" + "".join('printf "%%s\\0" "$%s"\n' % n for n in names)
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return dict(zip(names, r.stdout.split("\0")))


class Template(unittest.TestCase):
    def setUp(self):
        self.text = rd(APKBUILD)
        self.m = meta.load()

    def test_placeholders_and_fields(self):
        for ph in ("pkgver=@APKVERSION@", "_pyver=@PYVERSION@", "pkgrel=@PKGREL@"):
            self.assertIn(ph, self.text.splitlines())
        self.assertRegex(self.text, r'(?m)^sha512sums=""$')           # build_apk.sh runs abuild checksum
        self.assertIn("# Maintainer: %s" % self.m["maintainer"], self.text)
        self.assertNotRegex(self.text, r"(?i)claude|anthropic")

    def test_values_come_from_meta(self):
        lx = self.m["linux"]
        v = apkbuild_vars(self.text, ["pkgname", "pkgdesc", "url", "license", "arch", "depends", "_libdir", "_lpcdir",
                                      "_usrbinlpc", "options", "provides", "install", "subpackages", "source"])
        self.assertEqual(v["pkgname"], self.m["ids"]["apk"])
        self.assertEqual(v["pkgdesc"], self.m["summary"])
        self.assertEqual((v["url"], v["license"], v["arch"]), (self.m["urls"]["homepage"], self.m["license"], "noarch"))
        self.assertEqual(v["depends"].split(), ["python3>=" + self.m["python_min"], "py3-cryptography>=" + self.m["cryptography_min"]])
        self.assertEqual((v["_libdir"], v["_lpcdir"]), (lx["lib_dir"], lx["lpc_dir"]))
        self.assertEqual(v["_usrbinlpc"], "1" if lx["usr_bin_lpc"]["apk"] else "0")
        self.assertEqual(v["install"].split(), ["logicpacks.post-install", "logicpacks.post-upgrade"])
        self.assertEqual(v["subpackages"].split(), ["logicpacks-doc", "logicpacks-bash-completion",
                                                    "logicpacks-zsh-completion", "logicpacks-fish-completion"])
        src = v["source"].split()
        self.assertEqual(src[0], "https://files.pythonhosted.org/packages/py3/l/logicpacks/logicpacks-@PYVERSION@-py3-none-any.whl")
        self.assertEqual(src[1:], ["lp_rpm_install.py", "lpc.1", "lpc.bash", "_lpc", "lpc.fish"])

    def test_cups_clash_at_the_package_level(self):
        """cups-client provides cmd:lpc (its /usr/sbin/lpc); an automatic cmd:lpc from our /usr/bin/lpc made apk refuse
        both together (seen on Alpine 3.24). So: no tracedeps, hand-written provides without cmd:lpc."""
        v = apkbuild_vars(self.text, ["options", "provides"])
        self.assertIn("!tracedeps", v["options"].split())
        self.assertNotIn("cmd:lpc", v["provides"])
        self.assertTrue(v["provides"].startswith("cmd:logicpacks="))
        self.assertTrue(self.m["linux"]["usr_bin_lpc"]["apk"])      # Alpine's CUPS lpc is /usr/sbin/lpc: /usr/bin is free
        self.assertIn("Alpine", self.m["clash"]["known"]["/usr/sbin/lpc"])

    def test_meta_check_covers_the_apk_files(self):
        targets = [rel for rel, _ in meta.targets(self.m)]
        self.assertIn("install/distros/alpine/APKBUILD", targets)
        gen = dict(meta.generated_files(self.m))
        for name in ("logicpacks.post-install", "logicpacks.post-upgrade"):
            rel = "install/distros/alpine/" + name
            self.assertEqual(gen[rel], rd(os.path.join(ROOT, rel)), rel + " is not what meta.py writes")
        r = subprocess.run([sys.executable, os.path.join(DISTROS, "meta.py"), "check", "--json"], capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_meta_drift_is_caught_and_fixed(self):
        """A hand edit of pkgdesc/_lpcdir is drift: the editor meta.py write uses puts meta.json's values back."""
        bad = self.text.replace('pkgdesc="%s"' % self.m["summary"], 'pkgdesc="hand edited"').replace(
            '_lpcdir="%s"' % self.m["linux"]["lpc_dir"], '_lpcdir="/opt/x"')
        self.assertNotEqual(bad, self.text)
        fixed = meta.edit_apkbuild(bad, self.m, "APKBUILD")
        self.assertEqual(fixed, self.text)


class Versions(unittest.TestCase):
    @POSIX_KIT
    def test_pep440_to_apk(self):
        cases = {"1.1.1": "1.1.1", "1.1.1a1": "1.1.1_alpha1", "1.1.1b2": "1.1.1_beta2", "1.1.1rc3": "1.1.1_rc3",
                 "1.1.1.post2": "1.1.1_p2", "1.1.1rc1.post1": "1.1.1_rc1_p1", "2.0": "2.0"}
        for py, want in cases.items():
            r = sh("version", py)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, want), py + r.stderr)

    @POSIX_KIT
    def test_bad_versions_exit_2(self):
        for py in ("1.1.1.dev1", "v1.1", "1.1.1-1", "latest", ""):
            r = sh("version", py) if py else sh("render")
            self.assertEqual(r.returncode, 2, py + r.stdout)

    @POSIX_KIT
    def test_render_fills_everything(self):
        r = sh("render", "1.1.1rc2", "4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("@", re.sub(r"(?m)^#.*$", "", r.stdout).replace("security@logicpacks.io", ""))
        v = apkbuild_vars(r.stdout, ["pkgver", "_pyver", "pkgrel", "_whl", "provides"])
        self.assertEqual(v, {"pkgver": "1.1.1_rc2", "_pyver": "1.1.1rc2", "pkgrel": "4",
                             "_whl": "logicpacks-1.1.1rc2-py3-none-any.whl", "provides": "cmd:logicpacks=1.1.1_rc2-r4"})
        self.assertEqual(sh("render", "1.1.1", "r1").returncode, 2)

    @POSIX_KIT
    def test_apk_command_input_checks(self):
        t = tempfile.mkdtemp(prefix="lp-apk-in-")
        self.addCleanup(shutil.rmtree, t)
        self.assertEqual(sh("apk", "--out", t).returncode, 2)                          # no wheel
        bad = os.path.join(t, "other-1.0-py3-none-any.whl")
        make_wheel(bad)
        r = sh("apk", "--wheel", bad, "--out", os.path.join(t, "o"), env=dict(os.environ, PATH="/usr/bin:/bin"))
        self.assertEqual(r.returncode, 2, r.stderr)                                   # no abuild here, or bad name
        self.assertEqual(sh("apk", "--bogus").returncode, 2)
        self.assertEqual(sh("box", "--alpine", "3.x").returncode, 2)
        self.assertEqual(sh("box", env=dict(os.environ, LPC_BUILD_HOST="")).returncode, 2)      # no build machine named
        self.assertEqual(sh("nope").returncode, 2)
        self.assertEqual(sh("--help").returncode, 0)

    def test_box_kit_files_exist(self):
        text = rd(BUILD)
        kit = re.search(r'tar -cf "\$stage/kit.tar" -C "\$HERE/\.\." (.*)$', text, re.M).group(1).split()
        for rel in kit:
            self.assertTrue(os.path.isfile(os.path.join(DISTROS, rel)), rel)
        for f in ("lpc.1", "lpc.bash", "_lpc", "lpc.fish"):                         # what APKBUILD's source= lists
            self.assertTrue(any(os.path.isfile(os.path.join(ROOT, os.path.dirname(p), f))
                                for p in self.m_extras()), f)

    def m_extras(self):
        return meta.load()["extras"].values()


@POSIX_KIT
class PostScripts(unittest.TestCase):
    """The generated post-install/post-upgrade, run in a real sh against temp folders standing in for /usr/sbin etc."""

    def setUp(self):
        self.m = meta.load()
        self.t = tempfile.mkdtemp(prefix="lp-apk-post-")
        self.addCleanup(shutil.rmtree, self.t)
        self.sbin, self.bin, self.lpcdir = (os.path.join(self.t, n) for n in ("sbin", "bin", "lpcdir"))
        for p in (self.sbin, self.bin, self.lpcdir):
            os.makedirs(p)

    def run_post(self, name):
        text = rd(os.path.join(KIT, "logicpacks." + name))
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertIn(meta.clash_block(), text)
        up = self.m["clash"]["user_path"]["apk"]
        self.assertIn('"%s"' % up, text)
        path = os.path.join(self.t, name)
        wr(path, text.replace(up, "%s:%s" % (self.sbin, self.bin)).replace(self.m["linux"]["lpc_dir"], self.lpcdir))
        return subprocess.run(["sh", path, "1.1.1-r0"], capture_output=True, text=True, timeout=30)

    def test_quiet_when_ours_runs(self):
        wr(os.path.join(self.bin, "lpc"), LP_LPC)
        for name in ("post-install", "post-upgrade"):
            r = self.run_post(name)
            self.assertEqual((r.returncode, r.stderr), (0, ""), name)

    def test_note_when_cups_comes_first(self):
        wr(os.path.join(self.bin, "lpc"), LP_LPC)
        wr(os.path.join(self.sbin, "lpc"), CUPS_LPC)                  # Alpine cups-client: /usr/sbin/lpc, sbin first
        for name in ("post-install", "post-upgrade"):
            r = self.run_post(name)
            self.assertEqual(r.returncode, 0)
            self.assertIn("%s/lpc is another program called lpc" % self.sbin, r.stderr)
            self.assertIn("run %s/lpc" % self.lpcdir, r.stderr)

    def test_no_lpc_at_all_says_where(self):
        r = self.run_post("post-install")
        self.assertEqual(r.returncode, 0)
        self.assertIn("lpc is in %s" % self.lpcdir, r.stderr)


def _linux_install_d():
    if not sys.platform.startswith("linux") or not shutil.which("install"):
        return False
    t = tempfile.mkdtemp(prefix="lp-apk-inst-")
    try:
        src = os.path.join(t, "a")
        open(src, "w").close()
        return subprocess.run(["install", "-Dm755", src, os.path.join(t, "x", "y", "a")], capture_output=True).returncode == 0
    finally:
        shutil.rmtree(t)


@POSIX_KIT
class Functions(unittest.TestCase):
    """APKBUILD's check() and package() run in a real shell the way abuild calls them (srcdir, pkgdir set)."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="lp-apk-fn-")
        self.addCleanup(shutil.rmtree, self.t)
        self.m = meta.load()
        self.srcdir = os.path.join(self.t, "src")
        self.pkgdir = os.path.join(self.t, "pkg")
        os.makedirs(self.srcdir)
        os.makedirs(self.pkgdir)
        make_wheel(os.path.join(self.srcdir, "logicpacks-9.9.9-py3-none-any.whl"))
        shutil.copy(HELPER, self.srcdir)
        ex = self.m["extras"]
        for key, name in (("man", "lpc.1"), ("bash", "lpc.bash"), ("zsh", "_lpc"), ("fish", "lpc.fish")):
            os.symlink(os.path.join(ROOT, ex[key]), os.path.join(self.srcdir, name))   # abuild links sources like this
        r = sh("render", "9.9.9", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.rendered = os.path.join(self.t, "APKBUILD")
        wr(self.rendered, r.stdout, 0o644)

    def call(self, fn, **env):
        script = 'set -e; srcdir="$1"; pkgdir="$2"; . "$3"; %s' % fn
        return subprocess.run(["sh", "-c", script, "x", self.srcdir, self.pkgdir, self.rendered], capture_output=True,
                              text=True, timeout=120, env=dict(os.environ, **env))

    def test_check_passes_on_the_right_wheel_and_fails_on_another(self):
        r = self.call("check")
        self.assertEqual(r.returncode, 0, r.stderr)
        make_wheel(os.path.join(self.srcdir, "logicpacks-9.9.9-py3-none-any.whl"), version="9.9.8")
        r = self.call("check")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("9.9.8", r.stderr)

    @unittest.skipUnless(_linux_install_d(), "package() uses install -D (Linux/busybox); x86 and the build host run it")
    def test_package_layout(self):
        r = self.call("package")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lx = self.m["linux"]
        p = lambda rel: os.path.join(self.pkgdir, rel.lstrip("/"))  # noqa: E731
        for rel in ("/usr/bin/logicpacks", "/usr/bin/lpc", lx["lpc_dir"] + "/lpc"):
            self.assertTrue(os.access(p(rel), os.X_OK), rel)
            self.assertIn('LIBDIR = "%s"' % lx["lib_dir"], rd(p(rel)))
        self.assertEqual(rd(p("/usr/bin/lpc")), rd(p(lx["lpc_dir"] + "/lpc")))
        self.assertIn("from lp.lpc.main import entry", rd(p("/usr/bin/lpc")))
        self.assertEqual(rd(p(lx["profile_sh"])), meta.profile_sh(self.m))
        self.assertEqual(rd(p(lx["fish_conf"])), meta.fish_conf(self.m))
        for rel in ("/usr/share/bash-completion/completions/lpc", "/usr/share/zsh/site-functions/_lpc",
                    "/usr/share/fish/vendor_completions.d/lpc.fish", "/usr/share/man/man1/lpc.1"):
            self.assertTrue(os.path.isfile(p(rel)), rel)
        marker = json.loads(rd(p(lx["lib_dir"] + "/logicpacks-distro.json")))
        self.assertEqual(marker, {"manager": "apk", "upgrade": "sudo apk upgrade logicpacks"})
        pyc = [f for _d, _s, fs in os.walk(p(lx["lib_dir"])) for f in fs if f.endswith(".pyc")]
        self.assertTrue(pyc, "bytecode is compiled into the package")
        self.assertFalse(os.path.exists(os.path.join(self.srcdir, "extras", "logicpacks-9.9.9-py3-none-any.whl")))
        # the wrappers run against the laid-out tree (LIBDIR pointed at the pkgdir copy)
        lpc = rd(p("/usr/bin/lpc")).replace('LIBDIR = "%s"' % lx["lib_dir"], 'LIBDIR = "%s"' % p(lx["lib_dir"]))
        out = subprocess.run([sys.executable, "-c", lpc], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "lpc 9.9.9", out.stderr)

    @unittest.skipUnless(_linux_install_d(), "package() uses install -D")
    def test_no_usr_bin_lpc_when_meta_says_so(self):
        text = rd(self.rendered).replace("_usrbinlpc=1", "_usrbinlpc=0")
        wr(self.rendered, text, 0o644)
        r = self.call("package")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.pkgdir, "usr/bin/lpc")))
        self.assertTrue(os.path.isfile(os.path.join(self.pkgdir, self.m["linux"]["lpc_dir"].lstrip("/"), "lpc")))


@unittest.skipUnless(os.environ.get("LP_APK_BOX") == "1" and os.environ.get("LPC_BUILD_HOST"),
                     "container build/install/remove: LP_APK_BOX=1 LPC_BUILD_HOST=user@host (docker on our build host only)")
class ContainerE2E(unittest.TestCase):
    def test_build_install_remove_on_box(self):
        out = tempfile.mkdtemp(prefix="lp-apk-e2e-")
        self.addCleanup(shutil.rmtree, out)
        r = sh("box", "--alpine", os.environ.get("LP_APK_ALPINE", "latest"), "--out", out, timeout=1800, cwd=ROOT)
        log = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, log[-4000:])
        for needle in ("refused (UNTRUSTED signature), ok", "lpc 1.", "lp 1.", "user lpc is /usr/lib/logicpacks/bin/lpc",
                       "removed cleanly (no file left)", "is another program called lpc",
                       "root login shell lpc is /usr/sbin/lpc", "removed cleanly, the printer lpc kept", "BOX-APK-OK"):
            self.assertIn(needle, log)
        apks = sorted(f for f in os.listdir(out) if f.endswith(".apk"))
        self.assertEqual(len(apks), 5, apks)
        self.assertEqual(len(os.listdir(os.path.join(out, "keys"))), 1)


if __name__ == "__main__":
    unittest.main()
