"""install/distros/deb: build_deb.py turns a freshly built logicpacks wheel into logicpacks_<ver>_all.deb (pure Python), and
make_apt_repo.py lays out an apt repo. The .deb is parsed with the stdlib only (ar members, control, md5sums, file list), its
unpacked /usr/bin/lpc and /usr/bin/logicpacks wrappers are run for real, and the Packages/Release indexes are checked.
LP_DISTRO_WHEEL=<path> uses a given wheel instead of building one."""
import gzip
import hashlib
import io
import json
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
DEB_DIR = os.path.join(ROOT, "install", "distros", "deb")
DISTROS = os.path.join(ROOT, "install", "distros")
sys.path.insert(0, DEB_DIR)
import build_deb  # noqa: E402
import make_apt_repo  # noqa: E402


def lp_version():
    with open(os.path.join(ROOT, "lp", "__init__.py")) as f:
        return re.search(r'__version__\s*=\s*"([^"]+)"', f.read()).group(1)


def build_wheel(out):
    """A fresh wheel of this checkout: python -m build, else uv build, else pip wheel. Returns its path or raises."""
    tries = []
    if subprocess.run([sys.executable, "-c", "import build"], capture_output=True).returncode == 0:
        tries.append([sys.executable, "-m", "build", "--wheel", "--outdir", out, ROOT])
    uv = shutil.which("uv")
    if uv:
        tries.append([uv, "build", "--wheel", "-q", "-o", out, ROOT])
    tries.append([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", out, ROOT])
    os.makedirs(out, exist_ok=True)
    want = "logicpacks-%s-py3-none-any.whl" % lp_version()
    errors = []
    for cmd in tries:
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=out, timeout=600)
        path = os.path.join(out, want)
        if r.returncode == 0 and os.path.isfile(path):
            return path
        errors.append("%s -> rc %s %s" % (cmd[:3], r.returncode, (r.stderr or "")[-300:]))
    raise RuntimeError("could not build %s:\n%s" % (want, "\n".join(errors)))


def rb(path):
    with open(path, "rb") as f:
        return f.read()


def write(path, text):
    with open(path, "w", newline="\n") as f:
        f.write(text)


def read_deb(path):
    return make_apt_repo.read_ar(rb(path))


def tar_members(data):
    tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    return tf, {m.name: m for m in tf.getmembers()}


def fake_wheel(path, name="logicpacks", version="9.9.9", files=None, requires=(), entry_points=None, tag="py3-none-any", purelib=True):
    """A small wheel built with zipfile for edge cases."""
    di = "%s-%s.dist-info" % (name.replace("-", "_"), version)
    meta = "Metadata-Version: 2.1\nName: %s\nVersion: %s\n" % (name, version) + "".join("Requires-Dist: %s\n" % r for r in requires)
    with zipfile.ZipFile(path, "w") as z:
        for rel, body in (files or {}).items():
            z.writestr(rel, body)
        z.writestr(di + "/METADATA", meta + "\nlong description\n")
        z.writestr(di + "/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: %s\nTag: %s\n" % ("true" if purelib else "false", tag))
        if entry_points:
            z.writestr(di + "/entry_points.txt", "[console_scripts]\n" + "".join("%s = %s\n" % kv for kv in entry_points.items()))
        z.writestr(di + "/RECORD", "")
    return path


def safe_extract(data_tar_gz, dest):
    tf, members = tar_members(data_tar_gz)
    for m in tf.getmembers():
        target = os.path.realpath(os.path.join(dest, m.name))
        assert target == os.path.realpath(dest) or target.startswith(os.path.realpath(dest) + os.sep), m.name
        assert not (m.issym() or m.islnk()), m.name
    tf.extractall(dest)
    return members


def clean_env():
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class DebFromRealWheel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpdeb-")
        cls.version = lp_version()
        given = os.environ.get("LP_DISTRO_WHEEL")
        cls.wheel = given if given else build_wheel(os.path.join(cls.tmp, "wheel"))
        cls.extras = os.path.join(cls.tmp, "extras-none")     # no completions/man in this run: the folder does not exist
        cls.deb = build_deb.build(cls.wheel, os.path.join(cls.tmp, "out"), extras_root=cls.extras)
        cls.members = read_deb(cls.deb)
        m = dict(cls.members)
        cls.ctl_tf, cls.ctl = tar_members(m["control.tar.gz"])
        cls.data_tf, cls.data = tar_members(m["data.tar.gz"])
        cls.control = dict(make_apt_repo.parse_control(cls.ctl_tf.extractfile("./control").read().decode()))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_file_name_and_ar_members(self):
        self.assertEqual(os.path.basename(self.deb), "logicpacks_%s_all.deb" % self.version)
        raw = rb(self.deb)
        self.assertTrue(raw.startswith(b"!<arch>\n"))
        self.assertEqual([n for n, _ in self.members], ["debian-binary", "control.tar.gz", "data.tar.gz"])
        self.assertEqual(dict(self.members)["debian-binary"], b"2.0\n")
        # every ar header: 60 bytes, mode 100644, uid/gid 0, magic `\n
        pos = 8
        for name, data in self.members:
            hdr = raw[pos:pos + 60]
            self.assertEqual(hdr[58:60], b"`\n")
            self.assertEqual(hdr[40:48].strip(), b"100644")
            self.assertEqual(hdr[28:34].strip(), b"0")
            self.assertEqual(int(hdr[48:58]), len(data))
            pos += 60 + len(data) + len(data) % 2
        self.assertEqual(pos, len(raw))

    def test_control_fields(self):
        c = self.control
        self.assertEqual(c["Package"], "logicpacks")
        self.assertEqual(c["Version"], self.version)
        self.assertEqual(c["Architecture"], "all")
        # the floor matches lp/deps.py MIN and pyproject's cryptography>=41: apt refuses Debian 12 / Ubuntu 22.04 instead of
        # lp pip-installing its own cryptography at run time
        self.assertEqual(c["Depends"], "python3 (>= 3.9), python3-cryptography (>= 41)")
        self.assertRegex(c["Maintainer"], r"^.+ <[^@\s]+@[^@\s]+>$")
        self.assertTrue(c["Installed-Size"].isdigit() and int(c["Installed-Size"]) > 100)
        self.assertIn("\n .\n", c["Description"])
        self.assertTrue(c["Description"].split("\n")[0].strip())

    def test_control_tar(self):
        self.assertEqual(sorted(self.ctl), [".", "./conffiles", "./control", "./md5sums", "./postinst", "./prerm"])
        self.assertEqual(self.ctl_tf.extractfile("./conffiles").read().decode(), "/etc/profile.d/logicpacks.sh\n")
        for s in ("./postinst", "./prerm"):
            self.assertEqual(self.ctl[s].mode & 0o777, 0o755)
            body = self.ctl_tf.extractfile(s).read().decode()
            self.assertTrue(body.startswith("#!/bin/sh\n"))
            self.assertIn("/usr/lib/logicpacks", body)

    def test_changelog(self):
        text = gzip.decompress(self.data_tf.extractfile("./usr/share/doc/logicpacks/changelog.Debian.gz").read()).decode()
        self.assertTrue(text.startswith("logicpacks (%s) stable; urgency=medium\n" % self.version), text)
        self.assertRegex(text, r"\n -- .+ <[^>]+>  \w{3}, \d\d \w{3} \d{4} \d\d:\d\d:\d\d \+0000\n$")

    @unittest.skipIf(sys.platform == "win32", "the deb postinst is POSIX sh run by dpkg on Linux")
    def test_postinst_warns_when_another_lpc_comes_first(self):
        """Ubuntu desktops: cups-bsd ships /usr/sbin/lpc and /etc/environment puts /usr/sbin before /usr/bin. The postinst
        carries the one clash check (install/distros/clash-check.sh, inlined by meta.py) and names the clash; run here
        with the system folders swapped for temp ones."""
        body = self.ctl_tf.extractfile("./postinst").read().decode()
        sys.path.insert(0, DISTROS)
        try:
            import meta
            block = meta.clash_block()
        finally:
            sys.path.pop(0)
        self.assertIn("".join(("    " + l if l else "") + "\n" for l in block.splitlines()), body)
        usual = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        self.assertIn('lpc_clash_check "%s"' % usual, body)
        base = os.path.join(self.tmp, "pi")
        names = ("lsbin", "lbin", "sbin", "bin", "sbin2", "bin2")
        dirs = [os.path.join(base, d) for d in names]
        for d in dirs:
            os.makedirs(d)
        ours = os.path.join(dirs[3], "lpc")
        write(ours, "#!/usr/bin/python3\n# lpc: LogicPacks wrapper from the logicpacks Debian package\n")
        os.chmod(ours, 0o755)
        script = body.replace(usual, ":".join(dirs)).replace("python3 -m compileall", "true")
        path = os.path.join(base, "postinst")
        write(path, script)

        def run():
            return subprocess.run(["sh", path, "configure"], capture_output=True, text=True, timeout=30)
        r = run()
        self.assertEqual((r.returncode, r.stderr), (0, ""))                        # ours first: silent
        write(os.path.join(dirs[2], "lpc"), "#!/bin/sh\necho printer\n")           # the CUPS lpc
        os.chmod(os.path.join(dirs[2], "lpc"), 0o755)
        os.symlink(os.path.join(dirs[2], "lpc"), os.path.join(dirs[4], "lpc"))     # usrmerge: /sbin -> /usr/sbin
        os.symlink(ours, os.path.join(dirs[1], "lpc"))                              # a link to ours counts as ours...
        r = run()
        self.assertEqual((r.returncode, r.stderr), (0, ""))                        # ...and it comes first
        os.remove(os.path.join(dirs[1], "lpc"))
        r = run()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr.count("is another program called lpc"), 1, r.stderr)
        self.assertIn(dirs[2] + "/lpc", r.stderr)
        self.assertIn("/etc/profile.d/logicpacks.sh puts /usr/lib/logicpacks/bin first on PATH", r.stderr)
        r = subprocess.run(["sh", path, "upgrade"], capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ""))                        # only on configure

    def test_lpc_dir_and_path_snippets(self):
        """lpc also in /usr/lib/logicpacks/bin; profile.d and fish snippets put it first for non-root shells."""
        for need in ("./usr/lib/logicpacks/bin/lpc", "./etc/profile.d/logicpacks.sh",
                     "./usr/share/fish/vendor_conf.d/logicpacks.fish"):
            self.assertIn(need, self.data)
        self.assertEqual(self.data["./usr/lib/logicpacks/bin/lpc"].mode & 0o777, 0o755)
        self.assertEqual(self.data_tf.extractfile("./usr/lib/logicpacks/bin/lpc").read(),
                         self.data_tf.extractfile("./usr/bin/lpc").read())

    @unittest.skipIf(sys.platform == "win32", "/etc/profile.d snippet: POSIX shells on Linux only")
    def test_profile_snippet_puts_lpc_dir_first(self):
        prof = self.data_tf.extractfile("./etc/profile.d/logicpacks.sh").read().decode()
        r = subprocess.run(["sh", "-c", '. "$1"; printf %s "$PATH"', "x", "/dev/stdin"], input=prof, capture_output=True,
                           text=True, env={"PATH": "/usr/sbin:/usr/bin:/bin"}, timeout=30)
        want = "/usr/sbin:/usr/bin:/bin" if os.getuid() == 0 else "/usr/lib/logicpacks/bin:/usr/sbin:/usr/bin:/bin"
        self.assertEqual(r.stdout, want)

    def test_unpacked_lpc_dir_wrapper_runs(self):
        """/usr/lib/logicpacks/bin/lpc finds the code in its parent folder (not ../lib/logicpacks)."""
        dest = os.path.join(self.tmp, "root-lpcdir")
        os.makedirs(dest)
        safe_extract(dict(self.members)["data.tar.gz"], dest)
        w = os.path.join(dest, "usr", "lib", "logicpacks", "bin", "lpc")
        r = subprocess.run([sys.executable, w, "--version"], capture_output=True, text=True, cwd=dest, env=clean_env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn(self.version, r.stdout + r.stderr)
        probe = "import runpy,sys; g=runpy.run_path(sys.argv[1], run_name='probe'); import lp; print(lp.__file__)"
        r = subprocess.run([sys.executable, "-c", probe, w], capture_output=True, text=True, cwd=dest, env=clean_env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertEqual(os.path.realpath(r.stdout.strip()), os.path.realpath(os.path.join(dest, "usr", "lib", "logicpacks", "lp", "__init__.py")))

    def test_md5sums_cover_every_file(self):
        lines = self.ctl_tf.extractfile("./md5sums").read().decode().splitlines()
        sums = {}
        for line in lines:
            h, path = line.split("  ", 1)
            sums[path] = h
        files = {n[2:]: m for n, m in self.data.items() if m.isfile()}
        self.assertEqual(set(sums), set(files))
        for path, h in sums.items():
            self.assertEqual(hashlib.md5(self.data_tf.extractfile("./" + path).read()).hexdigest(), h, path)

    def test_file_list(self):
        names = set(self.data)
        for need in ["./usr", "./usr/bin", "./usr/lib/logicpacks",
                     "./usr/lib/logicpacks/lp/__init__.py", "./usr/lib/logicpacks/lp/cli.py",
                     "./usr/lib/logicpacks/logicpacks-%s.dist-info/METADATA" % self.version,
                     "./usr/bin/lpc", "./usr/bin/logicpacks", "./usr/share/doc/logicpacks/copyright",
                     "./usr/share/doc/logicpacks/changelog.Debian.gz"]:
            self.assertIn(need, names)
        wheel_files = [n for n in zipfile.ZipFile(self.wheel).namelist() if not n.endswith("/")]
        for n in wheel_files:
            self.assertIn("./usr/lib/logicpacks/" + n, names)
        for n, m in self.data.items():
            self.assertTrue(n == "." or n.startswith("./"), n)
            self.assertNotIn("__pycache__", n)
            self.assertFalse(n.endswith(".pyc"), n)
            self.assertFalse(n.startswith("./usr/lib/logicpacks/cryptography"), "cryptography must come from python3-cryptography")
            self.assertEqual((m.uid, m.gid, m.uname, m.gname), (0, 0, "root", "root"), n)
            self.assertTrue(m.isdir() or m.isfile(), n)
        self.assertFalse([n for n in names if n.startswith("./usr/share/man") or "completion" in n])

    def test_wrappers_executable_python3(self):
        for w in ("./usr/bin/lpc", "./usr/bin/logicpacks"):
            self.assertEqual(self.data[w].mode & 0o777, 0o755)
            body = self.data_tf.extractfile(w).read().decode()
            self.assertTrue(body.startswith("#!/usr/bin/python3\n"), w)
            compile(body, w, "exec")

    def test_unpacked_wrappers_run(self):
        """The real end to end without dpkg: unpack data.tar.gz and run /usr/bin/lpc --version and logicpacks --version
        from the unpacked tree with this python; the code must come from the unpacked /usr/lib/logicpacks."""
        dest = os.path.join(self.tmp, "root")
        os.makedirs(dest)
        safe_extract(dict(self.members)["data.tar.gz"], dest)
        for name in ("lpc", "logicpacks"):
            w = os.path.join(dest, "usr", "bin", name)
            self.assertTrue(os.access(w, os.X_OK))
            r = subprocess.run([sys.executable, w, "--version"], capture_output=True, text=True, cwd=dest, env=clean_env(), timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-800:])
            self.assertIn(self.version, r.stdout + r.stderr)
        probe = "import runpy,sys; g=runpy.run_path(sys.argv[1], run_name='probe'); import lp; print(lp.__file__)"
        r = subprocess.run([sys.executable, "-c", probe, os.path.join(dest, "usr", "bin", "lpc")], capture_output=True, text=True,
                           cwd=dest, env=clean_env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertEqual(os.path.realpath(r.stdout.strip()), os.path.realpath(os.path.join(dest, "usr", "lib", "logicpacks", "lp", "__init__.py")))

    def test_reproducible(self):
        env = dict(os.environ, SOURCE_DATE_EPOCH="1767225600")
        outs = []
        for i in range(2):
            r = subprocess.run([sys.executable, os.path.join(DEB_DIR, "build_deb.py"), self.wheel, "-o", os.path.join(self.tmp, "rep%d" % i),
                                "--extras-root", self.extras, "--json"], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            outs.append(json.loads(r.stdout))
        self.assertTrue(outs[0]["ok"])
        self.assertEqual(outs[0]["sha256"], outs[1]["sha256"])
        # without SOURCE_DATE_EPOCH the wheel's own time is used, read the same in every time zone
        shas = []
        for i, tz in enumerate(("UTC", "Asia/Karachi")):
            env = dict(os.environ, TZ=tz)
            env.pop("SOURCE_DATE_EPOCH", None)
            r = subprocess.run([sys.executable, os.path.join(DEB_DIR, "build_deb.py"), self.wheel, "-o", os.path.join(self.tmp, "tz%d" % i),
                                "--extras-root", self.extras, "--json"], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            shas.append(json.loads(r.stdout)["sha256"])
        self.assertEqual(shas[0], shas[1])
        self.assertEqual(outs[0]["sha256"], hashlib.sha256(rb(outs[0]["deb"])).hexdigest())

    def test_dpkg_deb_accepts_it(self):
        dpkg = shutil.which("dpkg-deb")
        if not dpkg:
            self.skipTest("dpkg-deb not installed here (the stdlib checks above still ran)")
        r = subprocess.run([dpkg, "--info", self.deb], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Package: logicpacks", r.stdout)
        r = subprocess.run([dpkg, "--contents", self.deb], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("./usr/bin/lpc", r.stdout)

    def test_apt_repo(self):
        repo = os.path.join(self.tmp, "apt")
        r = subprocess.run([sys.executable, os.path.join(DEB_DIR, "make_apt_repo.py"), self.deb, "-o", repo, "--json"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["ok"], out["packages"], out["signed"]), (True, 1, False))
        dist = os.path.join(repo, "dists", "stable")
        pkgs = rb(os.path.join(dist, "main", "binary-all", "Packages"))
        self.assertEqual(gzip.decompress(rb(os.path.join(dist, "main", "binary-all", "Packages.gz"))), pkgs)
        for arch in ("amd64", "arm64"):
            self.assertEqual(rb(os.path.join(dist, "main", "binary-%s" % arch, "Packages")), pkgs)
        p = dict(make_apt_repo.parse_control(pkgs.decode()))
        for k in ("Package", "Version", "Architecture", "Maintainer", "Installed-Size", "Depends", "Filename", "Size", "MD5sum", "SHA1", "SHA256", "Description"):
            self.assertIn(k, p)
        self.assertEqual((p["Package"], p["Version"], p["Architecture"]), ("logicpacks", self.version, "all"))
        self.assertEqual(p["Filename"], "pool/main/l/logicpacks/logicpacks_%s_all.deb" % self.version)
        deb = rb(os.path.join(repo, p["Filename"]))
        self.assertEqual(deb, rb(self.deb))
        self.assertEqual(int(p["Size"]), len(deb))
        self.assertEqual(p["MD5sum"], hashlib.md5(deb).hexdigest())
        self.assertEqual(p["SHA1"], hashlib.sha1(deb).hexdigest())
        self.assertEqual(p["SHA256"], hashlib.sha256(deb).hexdigest())
        # Release: fields + every listed index hash/size matches the file on disk
        rel = rb(os.path.join(dist, "Release")).decode()
        f = dict(make_apt_repo.parse_control(rel))
        self.assertEqual((f["Suite"], f["Codename"], f["Components"]), ("stable", "stable", "main"))
        self.assertEqual(set(f["Architectures"].split()), {"all", "amd64", "arm64"})
        self.assertTrue(f["Date"].endswith("UTC") or f["Date"].endswith("GMT"))
        seen = 0
        for section, algo in (("MD5Sum", hashlib.md5), ("SHA256", hashlib.sha256)):
            for line in f[section].strip().splitlines():
                h, size, path = line.split()
                data = rb(os.path.join(dist, path))
                self.assertEqual((algo(data).hexdigest(), int(size)), (h, len(data)), path)
                seen += 1
        self.assertEqual(seen, 2 * 3 * 3)
        self.assertFalse(os.path.exists(os.path.join(dist, "InRelease")))
        self.assertFalse(os.path.exists(os.path.join(dist, "Release.gpg")))


class DebEdgeCases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpdeb-edge-")
        self.none = os.path.join(self.tmp, "no-extras")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    LP_FILES = {
        "lp/__init__.py": "__version__ = '9.9.9'\n",
        "lp/cli.py": "import sys\ndef main(argv=None):\n    print('cli', sys.argv[1:])\n    return 0\n",
    }

    def _unpack(self, deb):
        dest = os.path.join(self.tmp, "root-" + os.path.basename(deb))
        os.makedirs(dest)
        return dest, safe_extract(dict(read_deb(deb))["data.tar.gz"], dest)

    def _run(self, dest, name, *args):
        return subprocess.run([sys.executable, os.path.join(dest, "usr", "bin", name)] + list(args), capture_output=True, text=True,
                              cwd=dest, env=clean_env(), timeout=60)

    def test_lpc_falls_back_to_cli_until_wheel_has_lpc(self):
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=self.LP_FILES)
        dest, _ = self._unpack(build_deb.build(whl, self.tmp, extras_root=self.none))
        r = self._run(dest, "lpc", "x")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "cli ['x']"), r.stderr)

    def test_wheel_entry_points_are_used(self):
        files = dict(self.LP_FILES)
        files["lp/lpc/__init__.py"] = ""
        files["lp/lpc/main.py"] = "import sys\ndef entry():\n    print('lpc', sys.argv[0], sys.argv[1:])\n    return 3\n"
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=files,
                         entry_points={"logicpacks": "lp.cli:main", "lpc": "lp.lpc.main:entry"})
        deb = build_deb.build(whl, self.tmp, extras_root=self.none)
        dest, _ = self._unpack(deb)
        r = self._run(dest, "lpc", "gen", "--json")
        self.assertEqual(r.returncode, 3, r.stderr)        # exit codes pass through
        self.assertEqual(r.stdout.strip(), "lpc lpc ['gen', '--json']")
        self.assertEqual(self._run(dest, "logicpacks").stdout.strip(), "cli []")

    def test_real_import_error_is_not_hidden(self):
        files = dict(self.LP_FILES)
        files["lp/lpc/__init__.py"] = ""
        files["lp/lpc/main.py"] = "import no_such_module_xyz\ndef entry():\n    return 0\n"
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=files, entry_points={"lpc": "lp.lpc.main:entry"})
        dest, _ = self._unpack(build_deb.build(whl, self.tmp, extras_root=self.none))
        r = self._run(dest, "lpc")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no_such_module_xyz", r.stderr)

    def test_dependencies(self):
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=self.LP_FILES,
                         requires=["cryptography>=41", "tomli>=2; python_version < '3.11'", "rich; extra == 'tui'"])
        with self.assertRaises(build_deb.BuildError) as cm:
            build_deb.build(whl, self.tmp, extras_root=self.none)
        self.assertIn("tomli", str(cm.exception))
        self.assertNotIn("rich", str(cm.exception))
        self.assertNotIn("cryptography", str(cm.exception))
        dep = fake_wheel(os.path.join(self.tmp, "tomli-2.0.1-py3-none-any.whl"), name="tomli", version="2.0.1", files={"tomli/__init__.py": "X = 1\n"})
        deb = build_deb.build(whl, self.tmp, vendor_wheels=[dep], extras_root=self.none)
        _, names = self._unpack(deb)
        self.assertIn("./usr/lib/logicpacks/tomli/__init__.py", names)
        self.assertIn("./usr/lib/logicpacks/tomli-2.0.1.dist-info/METADATA", names)
        # CLI: the same failure is exit code 2 with a JSON error
        r = subprocess.run([sys.executable, os.path.join(DEB_DIR, "build_deb.py"), whl, "-o", self.tmp, "--extras-root", self.none, "--json"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertFalse(json.loads(r.stdout)["ok"])

    def test_rejects_non_pure_and_wrong_wheels(self):
        plat = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-cp39-cp39-linux_x86_64.whl"), files=self.LP_FILES, tag="cp39-cp39-linux_x86_64", purelib=False)
        with self.assertRaises(build_deb.BuildError):
            build_deb.build(plat, self.tmp, extras_root=self.none)
        other = fake_wheel(os.path.join(self.tmp, "other-1.0-py3-none-any.whl"), name="other", version="1.0", files={"other/__init__.py": ""})
        with self.assertRaises(build_deb.BuildError):
            build_deb.build(other, self.tmp, extras_root=self.none)
        evil = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.8-py3-none-any.whl"), version="9.9.8", files={"lp/../../etc/x": "no"})
        with self.assertRaises(build_deb.BuildError):
            build_deb.build(evil, self.tmp, extras_root=self.none)

    def test_purelib_data_folder_and_pycache(self):
        files = dict(self.LP_FILES)
        files["logicpacks-9.9.9.data/purelib/lp/extra.py"] = "E = 1\n"
        files["logicpacks-9.9.9.data/scripts/lp-old"] = "#!/bin/sh\n"
        files["lp/__pycache__/cli.cpython-39.pyc"] = "junk"
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=files)
        _, names = self._unpack(build_deb.build(whl, self.tmp, extras_root=self.none))
        self.assertIn("./usr/lib/logicpacks/lp/extra.py", names)
        self.assertFalse([n for n in names if "lp-old" in n or "__pycache__" in n or ".data" in n])

    def test_default_extras_are_the_files_meta_json_names(self):
        """No --extras-root: the generated man page and completions meta.json names (docs/lpc/man/lpc.1,
        install/distros/completions/...) go in; before the bundle the deb looked in install/distros/man, which is empty."""
        with open(os.path.join(DISTROS, "meta.json")) as f:
            extras = json.load(f)["extras"]
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=self.LP_FILES)
        deb = build_deb.build(whl, self.tmp)
        tf, names = tar_members(dict(read_deb(deb))["data.tar.gz"])
        pairs = {"./usr/share/bash-completion/completions/lpc": extras["bash"], "./usr/share/zsh/vendor-completions/_lpc": extras["zsh"],
                 "./usr/share/fish/vendor_completions.d/lpc.fish": extras["fish"]}
        for dest, rel in pairs.items():
            with open(os.path.join(ROOT, rel), "rb") as f:
                self.assertEqual(tf.extractfile(dest).read(), f.read(), dest)
        with open(os.path.join(ROOT, extras["man"]), "rb") as f:
            self.assertEqual(gzip.decompress(tf.extractfile("./usr/share/man/man1/lpc.1.gz").read()), f.read())
        self.assertFalse([n for n in names if n.endswith(".ps1") or n.endswith(".py") and "completion" in n])

    def test_completions_and_man_page(self):
        extras = os.path.join(self.tmp, "distros")
        os.makedirs(os.path.join(extras, "completions"))
        os.makedirs(os.path.join(extras, "man"))
        for fn in ("lpc.bash", "_lpc", "logicpacks.zsh", "lpc.fish", ".hidden"):
            write(os.path.join(extras, "completions", fn), "# " + fn + "\n")
        write(os.path.join(extras, "man", "lpc.1"), ".TH LPC 1\n")
        write(os.path.join(extras, "man", "README"), "not a man page\n")
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=self.LP_FILES)
        deb = build_deb.build(whl, self.tmp, extras_root=extras)
        tf, names = tar_members(dict(read_deb(deb))["data.tar.gz"])
        for p in ("./usr/share/bash-completion/completions/lpc", "./usr/share/zsh/vendor-completions/_lpc",
                  "./usr/share/zsh/vendor-completions/_logicpacks", "./usr/share/fish/vendor_completions.d/lpc.fish"):
            self.assertIn(p, names)
            self.assertEqual(names[p].mode & 0o777, 0o644)
        self.assertEqual(gzip.decompress(tf.extractfile("./usr/share/man/man1/lpc.1.gz").read()), b".TH LPC 1\n")
        self.assertFalse([n for n in names if "hidden" in n or "README" in n])

    def test_deb_version(self):
        for pep, deb in [("1.0.47", "1.0.47"), ("1.0.48rc1", "1.0.48~rc1"), ("1.0.48b2", "1.0.48~b2"), ("1.0.48.dev3", "1.0.48~~dev3"),
                         ("1.0.48.post1", "1.0.48+post1"), ("2.0a1", "2.0~a1"), ("1.0.48preview1", "1.0.48~rc1"),
                         ("1.0.48pre2", "1.0.48~rc2"), ("1.0.48c1", "1.0.48~rc1"), ("1.0.48alpha1", "1.0.48~a1"),
                         ("1.0.48+local.abc", "1.0.48+local.local.abc"), ("1.0.48+cc-1", "1.0.48+local.cc.1"), ("v1.0-2", "1.0+post2"),
                         ("1.0.48a1.dev2", "1.0.48~a1~dev2"), ("1.0.48.post1.dev2", "1.0.48+post1~dev2"), ("2!1.0", "2:1.0"),
                         ("1.0.48RC1", "1.0.48~rc1"), ("1.0.48a", "1.0.48~a0")]:
            self.assertEqual(build_deb.deb_version(pep), deb, pep)
        for bad in ("", "abc", "1.0.48 rc1", "1.0.48+", "1..0"):
            with self.assertRaises(build_deb.BuildError, msg=bad):
                build_deb.deb_version(bad)

    def test_deb_version_sorts_like_pep440(self):
        """PEP 440 order (from the spec's examples) must survive dpkg's version compare, so apt never takes a dev build for
        newer than an alpha, or a release for older than its rc."""
        pep_order = ["1.0.dev0", "1.0.dev456", "1.0a1.dev1", "1.0a1", "1.0a1.post1.dev1", "1.0a1.post1", "1.0a2", "1.0b1.dev456",
                     "1.0b2", "1.0b2.post345.dev456", "1.0b2.post345", "1.0rc1.dev456", "1.0rc1", "1.0", "1.0+abc.5", "1.0+abc.7",
                     "1.0.post456.dev34", "1.0.post456", "1.0.post457", "1.1.dev1", "1.1", "1!0.1"]
        debs = [build_deb.deb_version(v) for v in pep_order]
        for (pa, a), (pb, b) in zip(zip(pep_order, debs), zip(pep_order[1:], debs[1:])):
            self.assertLess(dpkg_compare(a, b), 0, "%s (%s) should sort before %s (%s)" % (pa, a, pb, b))
        self.assertEqual(dpkg_compare("1.0.47", "1.0.47"), 0)
        self.assertGreater(dpkg_compare("1.0.48~~dev3", "1.0.48~~dev2"), 0)
        self.assertEqual(os.path.basename(build_deb.build(
            fake_wheel(os.path.join(self.tmp, "logicpacks-2!1.0-py3-none-any.whl"), version="2!1.0", files=self.LP_FILES),
            self.tmp, extras_root=self.none)), "logicpacks_1.0_all.deb")      # the epoch is not in the file name

    def test_cryptography_floor(self):
        """Depends floor = max(lp/deps.py MIN 41, the wheel's own cryptography lower bound)."""
        for requires, want in [((), "41"), (("cryptography",), "41"), (("cryptography>=41",), "41"), (("cryptography>=44.0.1",), "44.0.1"),
                               (("cryptography (>=42)",), "42"), (("cryptography>=40",), "41"), (("cryptography~=43.0",), "43.0")]:
            whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=self.LP_FILES, requires=requires)
            deb = build_deb.build(whl, os.path.join(self.tmp, "o"), extras_root=self.none)
            m = dict(read_deb(deb))
            with tarfile.open(fileobj=io.BytesIO(m["control.tar.gz"]), mode="r:gz") as tf:
                ctl = dict(make_apt_repo.parse_control(tf.extractfile("./control").read().decode()))
            self.assertEqual(ctl["Depends"], "python3 (>= 3.9), python3-cryptography (>= %s)" % want, requires)

    def test_wrappers_turn_off_lp_auto_install(self):
        """lp/deps.py would pip-install cryptography into ~/.logicpacks when it is missing; from the .deb it must not."""
        files = dict(self.LP_FILES)
        files["lp/cli.py"] = "import os\ndef main(argv=None):\n    print(os.environ.get('LP_NO_AUTO_DEPS'))\n    return 0\n"
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=files)
        dest, _ = self._unpack(build_deb.build(whl, self.tmp, extras_root=self.none))
        self.assertEqual(self._run(dest, "lpc").stdout.strip(), "1")
        self.assertEqual(self._run(dest, "logicpacks").stdout.strip(), "1")

    def _cli(self, script, *args):
        r = subprocess.run([sys.executable, os.path.join(DEB_DIR, script)] + list(args) + ["--json"], capture_output=True, text=True, timeout=120)
        self.assertNotIn("Traceback", r.stderr)
        out = json.loads(r.stdout)
        return r.returncode, out

    def test_build_cli_json_errors(self):
        corrupt = os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl")
        write(corrupt, "PK not really a zip")
        rc, out = self._cli("build_deb.py", corrupt, "-o", self.tmp, "--extras-root", self.none)
        self.assertEqual((rc, out["ok"]), (2, False))
        self.assertIn("not a readable wheel", out["error"])
        os.makedirs(os.path.join(self.tmp, "good"))
        good = fake_wheel(os.path.join(self.tmp, "good", "logicpacks-9.9.9-py3-none-any.whl"), files=self.LP_FILES)
        blocker = os.path.join(self.tmp, "a-file")
        write(blocker, "x")
        rc, out = self._cli("build_deb.py", good, "-o", os.path.join(blocker, "sub"), "--extras-root", self.none)
        self.assertEqual((rc, out["ok"]), (2, False))
        self.assertIn("a-file", out["error"])
        rc, out = self._cli("build_deb.py", os.path.join(self.tmp, "missing.whl"), "-o", self.tmp)
        self.assertEqual((rc, out["ok"]), (2, False))
        rc, out = self._cli("build_deb.py", good, "-o", os.path.join(self.tmp, "ok"), "--extras-root", self.none)
        self.assertEqual((rc, out["ok"]), (0, True))
        self.assertTrue(os.path.isfile(out["deb"]))

    def test_repo_errors(self):
        bad = os.path.join(self.tmp, "bad.deb")
        write(bad, "not an ar file")
        r = subprocess.run([sys.executable, os.path.join(DEB_DIR, "make_apt_repo.py"), bad, "-o", os.path.join(self.tmp, "apt")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("make_apt_repo:", r.stderr)
        apt = os.path.join(self.tmp, "apt")

        def ar(members):
            return build_deb.ar_archive(members, 0)

        def deb(name, raw):
            path = os.path.join(self.tmp, name)
            with open(path, "wb") as f:
                f.write(raw)
            return path
        cases = {
            "not an ar archive": deb("bad.deb", b"not an ar file"),
            "cut short": deb("trunc.deb", ar([("debian-binary", b"2.0\n"), ("control.tar.gz", b"x" * 400)])[:200]),
            "not readable": deb("size.deb", b"!<arch>\n" + b"debian-binary   0           0     0     100644  12xy34    `\n" + b"2.0\n"),
            "control.tar.gz is not readable": deb("gz.deb", ar([("debian-binary", b"2.0\n"), ("control.tar.gz", b"garbage")])),
            "no control.tar": deb("noctl.deb", ar([("debian-binary", b"2.0\n"), ("data.tar.gz", b"")])),
            "No such file": os.path.join(self.tmp, "missing.deb"),
        }
        for want, path in cases.items():
            rc, out = self._cli("make_apt_repo.py", path, "-o", apt)
            self.assertEqual((rc, out["ok"]), (2, False), want)
            self.assertIn(want, out["error"])
        # control.tar.zst (recent Ubuntu dpkg-deb default): a clear error or, with zstd available, a real read
        rc, out = self._cli("make_apt_repo.py", deb("zst.deb", ar([("debian-binary", b"2.0\n"), ("control.tar.zst", b"garbage")])), "-o", apt)
        self.assertEqual((rc, out["ok"]), (2, False))
        self.assertIn("zst", out["error"])

    def test_repo_reads_zstd_control(self):
        try:
            from compression import zstd  # noqa: F401
        except ImportError:
            if not shutil.which("zstd"):
                self.skipTest("no zstd (Python < 3.14 and no zstd command)")
        whl = fake_wheel(os.path.join(self.tmp, "logicpacks-9.9.9-py3-none-any.whl"), files=self.LP_FILES)
        members = dict(read_deb(build_deb.build(whl, os.path.join(self.tmp, "o"), extras_root=self.none)))
        tar = gzip.decompress(members["control.tar.gz"])
        try:
            from compression import zstd
            zst = zstd.compress(tar)
        except ImportError:
            zst = subprocess.run([shutil.which("zstd"), "-q", "-c"], input=tar, capture_output=True, check=True).stdout
        path = os.path.join(self.tmp, "logicpacks_9.9.9_all.deb")
        with open(path, "wb") as f:
            f.write(build_deb.ar_archive([("debian-binary", b"2.0\n"), ("control.tar.zst", zst), ("data.tar.gz", members["data.tar.gz"])], 0))
        self.assertIn("Package: logicpacks", make_apt_repo.deb_control(path))


def _dpkg_order(c):
    if c == "~":
        return -1
    if c.isdigit():
        return 0
    if c.isalpha():
        return ord(c)
    return ord(c) + 256


def _verrevcmp(a, b):
    """dpkg's lib/dpkg/version.c verrevcmp, for the version parts."""
    i = j = 0
    while i < len(a) or j < len(b):
        first_diff = 0
        while (i < len(a) and not a[i].isdigit()) or (j < len(b) and not b[j].isdigit()):
            ac = _dpkg_order(a[i]) if i < len(a) else 0
            bc = _dpkg_order(b[j]) if j < len(b) else 0
            if ac != bc:
                return ac - bc
            i += 1
            j += 1
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        while i < len(a) and a[i].isdigit() and j < len(b) and b[j].isdigit():
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < len(a) and a[i].isdigit():
            return 1
        if j < len(b) and b[j].isdigit():
            return -1
        if first_diff:
            return first_diff
    return 0


def dpkg_compare(a, b):
    """dpkg --compare-versions in Python: epoch, then upstream (no Debian revision in our versions)."""
    ea, _, va = a.rpartition(":") if ":" in a else ("0", "", a)
    eb, _, vb = b.rpartition(":") if ":" in b else ("0", "", b)
    if int(ea or 0) != int(eb or 0):
        return int(ea or 0) - int(eb or 0)
    return _verrevcmp(va, vb)


if __name__ == "__main__":
    unittest.main()
