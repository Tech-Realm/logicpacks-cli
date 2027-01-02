"""AUR packages (install/distros/aur): logicpacks (from the sdist) and logicpacks-bin (from the wheel).
PKGBUILDs parse (bash -n, and bash's own values == the small parser's), .SRCINFO matches the PKGBUILD, the man page /
completions step installs the right files, and update_aur.py fills pkgver + sha256sums deterministically from local
release files (no network).   python3 tests/test_distro_aur.py"""
import hashlib
import io
import json
import re
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUR = os.path.join(ROOT, "install", "distros", "aur")
SCRIPT = os.path.join(AUR, "update_aur.py")
PKGS = ("logicpacks", "logicpacks-bin")
EXTRAS = ("lpc.1", "lpc.bash", "_lpc", "lpc.fish")
# written by install/distros/meta.py from meta.json: the profile.d / fish snippets that put _lpcdir first on PATH
SNIPPETS = ("logicpacks.sh", "logicpacks.fish")
sys.path.insert(0, AUR)
import update_aur  # noqa: E402

BASH = shutil.which("bash")
FIELDS = ("pkgname", "_pyname", "_lpcdir", "install", "pkgver", "pkgrel", "pkgdesc", "url", "arch", "license", "depends", "makedepends",
          "optdepends", "provides", "conflicts", "noextract", "source", "sha256sums")


def bash_values(pkgbuild):
    """Source the PKGBUILD in a real bash and dump its variables (NUL-separated, arrays marked)."""
    script = 'set -e; source "$1"; for v in %s; do\n' \
             '  if declare -p "$v" 2>/dev/null | grep -q "^declare -a"; then eval "a=(\\"\\${$v[@]}\\")"; ' \
             '    printf "A\\0%%s\\0%%s\\0" "$v" "${#a[@]}"; for x in "${a[@]}"; do printf "%%s\\0" "$x"; done\n' \
             '  elif declare -p "$v" >/dev/null 2>&1; then eval "s=\\${$v}"; printf "S\\0%%s\\0%%s\\0" "$v" "$s"; fi\n' \
             'done' % " ".join(FIELDS)
    out = subprocess.run([BASH, "-c", script, "x", pkgbuild], capture_output=True, check=True).stdout.decode()
    parts, vals, i = out.split("\0"), {}, 0
    while i < len(parts) - 1:
        if parts[i] == "A":
            n = int(parts[i + 2])
            vals[parts[i + 1]] = parts[i + 3:i + 3 + n]
            i += 3 + n
        else:
            vals[parts[i + 1]] = parts[i + 2]
            i += 3
    return vals


def make_sdist(d, version, name="logicpacks", meta_version=None):
    path = os.path.join(d, "logicpacks-%s.tar.gz" % version)
    meta = ("Metadata-Version: 2.4\nName: %s\nVersion: %s\n" % (name, meta_version or version)).encode()
    with open(path, "wb") as raw:
        import gzip
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:
            with tarfile.open(fileobj=gz, mode="w") as t:
                for fn, data in (("PKG-INFO", meta), ("lp/__init__.py", b'__version__ = "%s"\n' % version.encode())):
                    ti = tarfile.TarInfo("logicpacks-%s/%s" % (version, fn))
                    ti.size, ti.mtime = len(data), 0
                    t.addfile(ti, io.BytesIO(data))
    return path


def make_wheel(d, version, name="logicpacks"):
    path = os.path.join(d, "logicpacks-%s-py3-none-any.whl" % version)
    with zipfile.ZipFile(path, "w") as z:
        for fn, data in (("lp/__init__.py", '__version__ = "%s"\n' % version),
                         ("logicpacks-%s.dist-info/METADATA" % version,
                          "Metadata-Version: 2.4\nName: %s\nVersion: %s\n" % (name, version))):
            zi = zipfile.ZipInfo(fn, date_time=(1980, 1, 1, 0, 0, 0))
            z.writestr(zi, data)
    return path


def rd(path, encoding="utf-8"):
    with open(path, encoding=encoding) as f:
        return f.read()


def wr(path, data):
    with open(path, "w") as f:
        f.write(data)


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


@unittest.skipUnless(BASH, "bash is needed")
class PkgbuildParses(unittest.TestCase):
    def test_bash_syntax(self):
        for p in PKGS:
            subprocess.run([BASH, "-n", os.path.join(AUR, p, "PKGBUILD")], check=True)
            subprocess.run([BASH, "-n", os.path.join(AUR, p, "lpc.bash")], check=True)

    def test_parser_agrees_with_bash(self):
        for p in PKGS:
            pb = os.path.join(AUR, p, "PKGBUILD")
            want = bash_values(pb)
            got = update_aur.parse_pkgbuild(rd(pb))
            self.assertEqual(want["pkgname"], p)
            for k, v in want.items():
                self.assertEqual(got.get(k), v, "%s: %s" % (p, k))

    def test_required_fields(self):
        for p in PKGS:
            env = update_aur.parse_pkgbuild(rd(os.path.join(AUR, p, "PKGBUILD")))
            self.assertEqual(env["arch"], ["any"])
            self.assertEqual(env["license"], ["Apache-2.0"])
            self.assertEqual(env["depends"], ["python", "python-cryptography"])
            self.assertIn("python-installer", env["makedepends"])
            self.assertRegex(env["pkgver"], r"^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?$")
            self.assertEqual(env["source"][1:], list(EXTRAS + SNIPPETS))
            self.assertEqual(env["install"], "logicpacks.install")
            self.assertEqual(env["_lpcdir"], "/usr/lib/logicpacks/bin")
            self.assertEqual(len(env["sha256sums"]), len(env["source"]))
            for s in env["sha256sums"]:
                self.assertRegex(s, r"^[0-9a-f]{64}$")
            self.assertIn("lpc", env["provides"])
        src = update_aur.parse_pkgbuild(rd(os.path.join(AUR, "logicpacks", "PKGBUILD")))
        self.assertIn("python-build", src["makedepends"])
        self.assertEqual(src["source"][0], "https://files.pythonhosted.org/packages/source/l/logicpacks/"
                                           "logicpacks-%s.tar.gz" % src["pkgver"])
        self.assertEqual(src["conflicts"], ["logicpacks-bin"])
        b = update_aur.parse_pkgbuild(rd(os.path.join(AUR, "logicpacks-bin", "PKGBUILD")))
        whl = "logicpacks-%s-py3-none-any.whl" % b["pkgver"]
        self.assertEqual(b["source"][0], "https://files.pythonhosted.org/packages/py3/l/logicpacks/" + whl)
        self.assertEqual(b["noextract"], [whl])
        self.assertEqual(b["conflicts"], ["logicpacks"])
        self.assertIn("logicpacks", b["provides"])

    def test_no_claude_attribution(self):
        for root, _, files in os.walk(AUR):
            for f in files:
                if f.endswith((".pyc",)):
                    continue
                t = rd(os.path.join(root, f)).lower()
                self.assertNotIn("claude", t, f)
                self.assertNotIn("anthropic", t, f)


class SrcinfoMatches(unittest.TestCase):
    def test_srcinfo_is_generated_from_pkgbuild(self):
        for p in PKGS:
            env = update_aur.parse_pkgbuild(rd(os.path.join(AUR, p, "PKGBUILD")))
            with open(os.path.join(AUR, p, ".SRCINFO")) as f:
                self.assertEqual(f.read(), update_aur.srcinfo(env), p)

    def test_srcinfo_shape(self):
        t = rd(os.path.join(AUR, "logicpacks", ".SRCINFO"))
        self.assertTrue(t.startswith("pkgbase = logicpacks\n\tpkgdesc = "))
        self.assertTrue(t.endswith("\n\npkgname = logicpacks\n"))
        self.assertIn("\tdepends = python-cryptography\n", t)

    def test_local_sums_current_and_extras_identical(self):
        for p in PKGS:
            env = update_aur.parse_pkgbuild(rd(os.path.join(AUR, p, "PKGBUILD")))
            for src, s in zip(env["source"][1:], env["sha256sums"][1:]):
                self.assertEqual(sha(os.path.join(AUR, p, src)), s, "%s/%s" % (p, src))
        for e in EXTRAS:
            self.assertEqual(sha(os.path.join(AUR, PKGS[0], e)), sha(os.path.join(AUR, PKGS[1], e)), e)

    def test_check_mode_clean_on_repo(self):
        r = subprocess.run([sys.executable, SCRIPT, "--srcinfo", "--check", "--json"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["changed"], [])


class UpdateScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-aur-")
        self.aur = os.path.join(self.tmp, "aur")
        shutil.copytree(AUR, self.aur, ignore=shutil.ignore_patterns("__pycache__"))
        self.rel = os.path.join(self.tmp, "dist")
        os.mkdir(self.rel)
        # bump pkgrel so we can see it go back to 1 on a new pkgver
        for p in PKGS:
            pb = os.path.join(self.aur, p, "PKGBUILD")
            # whatever pkgrel is committed (it goes up each time the generated man page / completions change)
            t, n = re.subn(r"\npkgrel=\d+\n", "\npkgrel=3\n", rd(pb))
            self.assertEqual(n, 1, pb)
            wr(pb, t)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def cmd(self, *args, repo=None):
        repo = repo or self.empty_repo
        return subprocess.run([sys.executable, os.path.join(self.aur, "update_aur.py"), "--aur-dir", self.aur,
                               "--repo-root", repo] + list(args), capture_output=True, text=True)

    @property
    def empty_repo(self):
        d = os.path.join(self.tmp, "empty-repo")
        os.makedirs(d, exist_ok=True)
        return d

    def pkgrel(self, pkg):
        return update_aur.parse_pkgbuild(rd(os.path.join(self.aur, pkg, "PKGBUILD")))["pkgrel"]

    def snapshot(self):
        return {(p, n): rd(os.path.join(self.aur, p, n)) for p in PKGS for n in ("PKGBUILD", ".SRCINFO")}

    def test_fills_version_and_sums_deterministically(self):
        sd, wh = make_sdist(self.rel, "9.8.7"), make_wheel(self.rel, "9.8.7")
        r = self.cmd("--check", sd, wh)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)          # changes pending, nothing written
        r = self.cmd("--json", sd, wh)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(sorted(out["changed"]), sorted("%s/%s" % (p, n) for p in PKGS for n in ("PKGBUILD", ".SRCINFO")))
        self.assertEqual(out["packages"]["logicpacks"], {"pkgver": "9.8.7", "pkgrel": "1", "sha256": sha(sd)})
        self.assertEqual(out["packages"]["logicpacks-bin"], {"pkgver": "9.8.7", "pkgrel": "1", "sha256": sha(wh)})
        first = self.snapshot()
        r2 = self.cmd("--json", sd, wh)
        self.assertEqual(json.loads(r2.stdout)["changed"], [])
        self.assertEqual(self.snapshot(), first)
        self.assertEqual(r2.stdout, self.cmd("--json", sd, wh).stdout)
        for p, f in (("logicpacks", sd), ("logicpacks-bin", wh)):
            pb = os.path.join(self.aur, p, "PKGBUILD")
            env = update_aur.parse_pkgbuild(first[(p, "PKGBUILD")])
            self.assertEqual((env["pkgver"], env["pkgrel"], env["sha256sums"][0]), ("9.8.7", "1", sha(f)))
            self.assertIn(os.path.basename(f), env["source"][0])
            self.assertEqual(first[(p, ".SRCINFO")], update_aur.srcinfo(env))
            if BASH:
                self.assertEqual(bash_values(pb)["sha256sums"], env["sha256sums"])
        # the same bytes from a fresh build give the same output
        shutil.rmtree(self.rel)
        os.mkdir(self.rel)
        sd2, wh2 = make_sdist(self.rel, "9.8.7"), make_wheel(self.rel, "9.8.7")
        self.assertEqual((sha(sd2), sha(wh2)), (sha(sd), sha(wh)))
        self.assertEqual(self.cmd("--check", sd2, wh2).returncode, 0)

    def test_same_version_keeps_pkgrel(self):
        env = update_aur.parse_pkgbuild(rd(os.path.join(self.aur, "logicpacks", "PKGBUILD")))
        sd = make_sdist(self.rel, env["pkgver"])
        self.assertEqual(self.cmd(sd).returncode, 0)
        env2 = update_aur.parse_pkgbuild(rd(os.path.join(self.aur, "logicpacks", "PKGBUILD")))
        self.assertEqual(env2["pkgrel"], "3")
        self.assertEqual(env2["sha256sums"][0], sha(sd))
        # only the sdist was given: logicpacks-bin is untouched
        self.assertIn("pkgrel=3", rd(os.path.join(self.aur, "logicpacks-bin", "PKGBUILD")))

    def test_bad_inputs_exit_2_and_change_nothing(self):
        before = self.snapshot()
        cases = [make_sdist(self.rel, "1.2.3", meta_version="1.2.4"),
                 make_wheel(self.rel, "1.2.5", name="other"),
                 os.path.join(self.rel, "random.zip")]
        wr(cases[-1], "x")
        for c in cases:
            r = self.cmd("--json", c)
            self.assertEqual(r.returncode, 2, c)
            self.assertFalse(json.loads(r.stdout)["ok"])
        r = self.cmd(make_sdist(self.rel, "2.0.0"), os.path.join(self.rel, "logicpacks-2.0.1.tar.gz"))
        self.assertEqual(r.returncode, 2)                                       # missing file
        self.assertEqual(self.cmd().returncode, 2)                              # nothing given
        self.assertEqual(self.snapshot(), before)

    def test_local_extra_edit_is_picked_up(self):
        with open(os.path.join(self.aur, "logicpacks", "lpc.1"), "a") as f:
            f.write(".\\\" edited\n")
        self.assertEqual(self.cmd("--srcinfo", "--check").returncode, 1)
        self.assertEqual(self.pkgrel("logicpacks"), "3")                       # --check wrote nothing
        self.assertEqual(self.cmd("--srcinfo").returncode, 0)
        si = rd(os.path.join(self.aur, "logicpacks", ".SRCINFO"))
        self.assertIn("sha256sums = %s" % sha(os.path.join(self.aur, "logicpacks", "lpc.1")), si)
        self.assertIn("pkgrel = 4", si)                                         # same pkgver: pkgrel goes up once
        self.assertEqual(self.pkgrel("logicpacks"), "4")
        self.assertEqual(self.pkgrel("logicpacks-bin"), "3")                    # its files did not change
        self.assertEqual(self.cmd("--srcinfo", "--check").returncode, 0)
        self.assertEqual(self.cmd("--srcinfo").returncode, 0)
        self.assertEqual(self.pkgrel("logicpacks"), "4")                        # no second bump

    def test_truncated_or_corrupt_release_exits_2_with_json(self):
        before = self.snapshot()
        sd = make_sdist(self.rel, "9.9.9")
        wh = make_wheel(self.rel, "9.9.9")
        bad = os.path.join(self.tmp, "bad")
        os.mkdir(bad)
        with open(sd, "rb") as f:
            data = f.read()
        cases = {"logicpacks-9.9.9.tar.gz": data[:40],                          # truncated gz -> EOFError
                 "logicpacks-9.9.8.tar.gz": data[:10] + b"\x00" * (len(data) - 18) + data[-8:]}   # corrupt deflate
        with open(wh, "rb") as f:
            wdata = f.read()
        cases["logicpacks-9.9.9-py3-none-any.whl"] = wdata[:len(wdata) // 2]
        for name, blob in cases.items():
            p = os.path.join(bad, name)
            with open(p, "wb") as f:
                f.write(blob)
            for extra in ((), ("--check",)):
                r = self.cmd("--json", *extra, p)
                self.assertEqual(r.returncode, 2, name + r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                out = json.loads(r.stdout)
                self.assertFalse(out["ok"])
                self.assertIn(name, out["error"])
        self.assertEqual(self.snapshot(), before)

    def test_downgrade_refused_unless_allowed(self):
        cur = update_aur.parse_pkgbuild(rd(os.path.join(self.aur, "logicpacks", "PKGBUILD")))["pkgver"]
        major, minor, patch = (int(x) for x in cur.split("."))
        old = "%d.%d.%d" % (major, minor, patch - 1) if patch else "%d.%d.0rc1" % (major, minor)
        before = self.snapshot()
        sd = make_sdist(self.rel, old)
        for extra in ((), ("--check",)):
            r = self.cmd("--json", *extra, sd)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("--allow-downgrade", json.loads(r.stdout)["error"])
        self.assertEqual(self.snapshot(), before)
        r = self.cmd("--json", "--allow-downgrade", sd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["packages"]["logicpacks"]["pkgver"], old)
        self.assertEqual(self.pkgrel("logicpacks"), "1")

    def test_vercmp(self):
        v = update_aur.vercmp
        for a, b in (("1.0.46", "1.0.47"), ("1.0.9", "1.0.10"), ("1.0.47rc1", "1.0.47"), ("1.0.47", "1.0.47" + ".1"),
                     ("1.0a", "1.0b"), ("1.0b", "1.0.1"), ("2.0", "10.0")):
            self.assertEqual(v(a, b), -1, (a, b))
            self.assertEqual(v(b, a), 1, (b, a))
        self.assertEqual(v("1.0.46", "1.0.46"), 0)

    def test_generated_extras_are_copied_in(self):
        repo = os.path.join(self.tmp, "repo")
        gen = {"docs/lpc/man/lpc.1": ".TH LPC 1\n", "install/distros/completions/lpc.bash": "complete -F _lpc lpc\n",
               "install/distros/completions/_lpc": "#compdef lpc\n", "install/distros/completions/lpc.fish": "complete -c lpc\n"}
        for rel, data in gen.items():
            os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
            wr(os.path.join(repo, rel), data)
        before = self.snapshot()
        r = self.cmd("--srcinfo", "--check", "--json", repo=repo)
        self.assertEqual(r.returncode, 1)
        out = json.loads(r.stdout)
        self.assertEqual(out["generated_extras"], sorted(EXTRAS))
        self.assertIn("logicpacks/lpc.bash", out["changed"])
        self.assertIn("logicpacks-bin/_lpc", out["changed"])
        self.assertEqual(self.snapshot(), before)
        self.assertNotEqual(rd(os.path.join(self.aur, "logicpacks", "lpc.1")), gen["docs/lpc/man/lpc.1"])
        # with a new release: files copied, sums refreshed, pkgrel back to 1
        sd, wh = make_sdist(self.rel, "9.8.7"), make_wheel(self.rel, "9.8.7")
        self.assertEqual(self.cmd(sd, wh, repo=repo).returncode, 0)
        names = dict(zip(EXTRAS, ("docs/lpc/man/lpc.1", "install/distros/completions/lpc.bash",
                                  "install/distros/completions/_lpc", "install/distros/completions/lpc.fish")))
        for p in PKGS:
            env = update_aur.parse_pkgbuild(rd(os.path.join(self.aur, p, "PKGBUILD")))
            self.assertEqual(env["pkgrel"], "1")
            for src, s in zip(env["source"][1:], env["sha256sums"][1:]):
                if src in SNIPPETS:
                    continue
                self.assertEqual(rd(os.path.join(self.aur, p, src)), gen[names[src]])
                self.assertEqual(s, sha(os.path.join(self.aur, p, src)))
            self.assertEqual(rd(os.path.join(self.aur, p, ".SRCINFO")), update_aur.srcinfo(env))
        self.assertEqual(self.cmd("--srcinfo", "--check", repo=repo).returncode, 0)
        # only one generated file present: only that one is replaced
        os.remove(os.path.join(repo, "docs/lpc/man/lpc.1"))
        wr(os.path.join(repo, "install/distros/completions/lpc.fish"), "complete -c lpc -l json\n")
        r = self.cmd("--srcinfo", "--json", repo=repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(c for c in json.loads(r.stdout)["changed"] if not c.endswith(("PKGBUILD", ".SRCINFO"))),
                         ["logicpacks-bin/lpc.fish", "logicpacks/lpc.fish"])
        self.assertEqual(self.pkgrel("logicpacks"), "2")                       # same pkgver, new completion


@unittest.skipUnless(BASH, "bash is needed")
@unittest.skipIf(sys.platform == "win32", "runs the PKGBUILD's package() helpers as makepkg does on Arch Linux (POSIX paths, symlinks)")
class ExtrasInstall(unittest.TestCase):
    """Run the PKGBUILD's own _install_extras in bash (install -D shimmed when the host's install lacks it)."""
    SHIM = 'install() { local m="$1" s="$2" d="$3"; mkdir -p "$(dirname "$d")"; cp "$s" "$d"; }\n'

    def run_extras(self, pkg, layout, has_lpc=True):
        tmp = tempfile.mkdtemp(prefix="lp-aur-x-")
        self.addCleanup(shutil.rmtree, tmp)
        src, pkgdir, root = os.path.join(tmp, "src"), os.path.join(tmp, "pkg"), os.path.join(tmp, "site", "lp")
        os.makedirs(src)
        os.makedirs(root)
        if has_lpc:
            os.makedirs(os.path.join(pkgdir, "usr", "bin"))
            wr(os.path.join(pkgdir, "usr", "bin", "lpc"), "#!/bin/sh\n")
        for e in EXTRAS:
            shutil.copy(os.path.join(AUR, pkg, e), src)
        for rel, data in layout.items():
            os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
            wr(os.path.join(root, rel), data)
        script = self.SHIM + 'source "$1"; srcdir="$2"; pkgdir="$3"; _install_extras "$4"'
        subprocess.run([BASH, "-c", script, "x", os.path.join(AUR, pkg, "PKGBUILD"), src, pkgdir, root], check=True,
                       capture_output=True)
        got = {}
        for r, _, fs in os.walk(pkgdir):
            for f in fs:
                p = os.path.join(r, f)
                got[os.path.relpath(p, pkgdir)] = os.readlink(p) if os.path.islink(p) else rd(p)
        got.pop("usr/bin/lpc", None)
        return got, src

    def test_nothing_for_a_release_without_lpc(self):
        for pkg in PKGS:
            got, _ = self.run_extras(pkg, {"cli.py": "x", "completions/lpc.bash": "B lpc"}, has_lpc=False)
            self.assertEqual(got, {})

    def test_fallback_files_when_package_ships_none(self):
        for pkg in PKGS:
            got, src = self.run_extras(pkg, {"cli.py": "x", "man/__init__.py": ""})
            self.assertEqual(sorted(got), ["usr/share/bash-completion/completions/logicpacks",
                                           "usr/share/bash-completion/completions/lpc",
                                           "usr/share/fish/vendor_completions.d/lpc.fish",
                                           "usr/share/man/man1/lpc.1",
                                           "usr/share/zsh/site-functions/_lpc"])
            self.assertEqual(got["usr/share/man/man1/lpc.1"], rd(os.path.join(src, "lpc.1")))
            self.assertEqual(got["usr/share/bash-completion/completions/logicpacks"], "lpc")

    def test_shipped_files_win(self):
        got, _ = self.run_extras("logicpacks", {
            "share/man/man1/lpc.1": "MAN lpc", "share/man/man1/logicpacks.1": "MAN lp",
            "completions/lpc.bash": "B lpc", "completions/logicpacks.bash": "B lp",
            "completions/_lpc": "Z", "completions/lpc.fish": "F", "completions/__init__.py": ""})
        self.assertEqual(got, {
            "usr/share/man/man1/lpc.1": "MAN lpc", "usr/share/man/man1/logicpacks.1": "MAN lp",
            "usr/share/bash-completion/completions/lpc": "B lpc",
            "usr/share/bash-completion/completions/logicpacks": "B lp",
            "usr/share/zsh/site-functions/_lpc": "Z", "usr/share/fish/vendor_completions.d/lpc.fish": "F"})



@unittest.skipUnless(BASH, "bash is needed")
class PackageLayout(unittest.TestCase):
    """Run each PKGBUILD's real package() in bash, with `python` shimmed (installer writes /usr/bin/lpc + logicpacks the
    way python-installer does). Arch's cups owns /usr/bin/lpc, so lpc must end up in _lpcdir, with the PATH snippets."""
    SHIM = ('install() { local a=() ; while [ $# -gt 0 ]; do case "$1" in -d) shift; mkdir -p "$@"; return ;; -D*) shift ;; -m*) shift ;; *) a+=("$1"); shift ;; esac; done; '
            'mkdir -p "$(dirname "${a[1]}")"; cp "${a[0]}" "${a[1]}"; }\n'
            'python() { case "$1" in -m) mkdir -p "$pkgdir/usr/bin" "$pkgdir/usr/lib/python3.13/site-packages/lp"; '
            'printf "#!/usr/bin/python\\n# logicpacks lpc\\n" > "$pkgdir/usr/bin/lpc"; printf "#!/usr/bin/python\\n" > "$pkgdir/usr/bin/logicpacks" ;; '
            '-c) echo /usr/lib/python3.13/site-packages ;; esac; }\n')

    def test_lpc_in_lpcdir_with_path_snippets(self):
        for pkg in PKGS:
            tmp = tempfile.mkdtemp(prefix="lp-aur-p-")
            self.addCleanup(shutil.rmtree, tmp)
            src, pkgdir = os.path.join(tmp, "src"), os.path.join(tmp, "pkg")
            os.makedirs(os.path.join(src, "logicpacks-1.0"))
            for e in EXTRAS + SNIPPETS:
                shutil.copy(os.path.join(AUR, pkg, e), src)
            script = self.SHIM + 'source "$1"; srcdir="$2"; pkgdir="$3"; pkgver=1.0; cd "$srcdir"; package'
            r = subprocess.run([BASH, "-c", script, "x", os.path.join(AUR, pkg, "PKGBUILD"), src, pkgdir],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(os.path.join(pkgdir, "usr/bin/lpc")), pkg)
            self.assertTrue(os.path.isfile(os.path.join(pkgdir, "usr/bin/logicpacks")), pkg)
            self.assertIn("logicpacks lpc", rd(os.path.join(pkgdir, "usr/lib/logicpacks/bin/lpc")))
            self.assertEqual(rd(os.path.join(pkgdir, "etc/profile.d/logicpacks.sh")), rd(os.path.join(AUR, pkg, "logicpacks.sh")))
            self.assertEqual(rd(os.path.join(pkgdir, "usr/share/fish/vendor_conf.d/logicpacks.fish")),
                             rd(os.path.join(AUR, pkg, "logicpacks.fish")))
            self.assertTrue(os.path.isfile(os.path.join(pkgdir, "usr/share/man/man1/lpc.1")), pkg)


if __name__ == "__main__":
    unittest.main()
