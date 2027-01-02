"""install/distros/deb/apt_e2e.py: the .deb from a local (signed) apt repo, installed for real in clean Debian/Ubuntu
containers by apt_e2e_in.sh.

Without docker (every machine): the .post1 wheel copy, the two-version repo, the throwaway-key signature (checked with gpg),
the output parser, the CLI's JSON and exit codes, and the in-container script's own guards.
With docker (LP_DEB_E2E=1, or docker answering): the real run, every default image, every step checked.
LP_DISTRO_WHEEL=<path> uses a given wheel instead of building one."""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEB_DIR = os.path.join(ROOT, "install", "distros", "deb")
sys.path.insert(0, DEB_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apt_e2e  # noqa: E402
import build_deb  # noqa: E402
from test_distro_deb import dpkg_compare, fake_wheel  # noqa: E402

SCRIPT = os.path.join(DEB_DIR, "apt_e2e.py")
OK_STEPS = ["os", "apt-update", "candidate", "install-v1", "dpkg-status", "files", "postinst-compile", "dpkg-verify",
            "lpc-version", "lpc-version-text", "logicpacks-version", "agent-help", "exit-code", "spaces-new", "note-new",
            "note-search", "spaces-ls", "system-crypto", "no-pip", "upgrade", "upgrade-lpc", "upgrade-data", "remove",
            "remove-clean", "purge", "purge-gone", "user-data-kept"]
REFUSE_STEPS = ["os", "apt-update", "candidate", "refused", "nothing-installed"]
BADSIG_STEPS = ["os", "badsig-rejected", "badsig-no-install"]
WANT_STEPS = {"ok": OK_STEPS, "refuse": REFUSE_STEPS, "badsig": BADSIG_STEPS}


def small_wheel(d, version="1.2.3"):
    files = {"lp/__init__.py": '__version__ = "%s"\n' % version,
             "lp/cli.py": "def main(argv=None):\n    return 0\n",
             "lp/lpc/__init__.py": "", "lp/lpc/main.py": "def entry():\n    return 0\n"}
    return fake_wheel(os.path.join(d, "logicpacks-%s-py3-none-any.whl" % version), version=version, files=files,
                      requires=["cryptography>=41"], entry_points={"lpc": "lp.lpc.main:entry", "logicpacks": "lp.cli:main"})


def rd(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def docker_ok():
    if os.environ.get("LP_DEB_E2E") == "0":
        return False
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class BumpAndRepo(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-apt-e2e-test-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_bump_wheel(self):
        src = small_wheel(self.d)
        dst = apt_e2e.bump_wheel(src, os.path.join(self.d, "out"), "1.2.3.post1")
        self.assertTrue(dst.endswith("logicpacks-1.2.3.post1-py3-none-any.whl"))
        with zipfile.ZipFile(dst) as z:
            names = z.namelist()
            self.assertIn("logicpacks-1.2.3.post1.dist-info/METADATA", names)
            self.assertFalse([n for n in names if n.startswith("logicpacks-1.2.3.dist-info/")])
            self.assertIn("Version: 1.2.3.post1\n", z.read("logicpacks-1.2.3.post1.dist-info/METADATA").decode())
            self.assertIn('__version__ = "1.2.3.post1"', z.read("lp/__init__.py").decode())
            with zipfile.ZipFile(src) as zs:
                self.assertEqual(z.read("lp/cli.py"), zs.read("lp/cli.py"))
            record = z.read("logicpacks-1.2.3.post1.dist-info/RECORD").decode().splitlines()
            for line in record:
                name, digest, size = line.rsplit(",", 2)
                if name.endswith("/RECORD"):
                    self.assertEqual((digest, size), ("", ""))
                    continue
                data = z.read(name)
                want = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                self.assertEqual((digest, int(size)), (want, len(data)), name)
            self.assertEqual(len(record), len([n for n in names if not n.endswith("/")]))
        w = build_deb.Wheel(dst)
        self.assertEqual((w.name, w.version), ("logicpacks", "1.2.3.post1"))
        w.close()

    def test_bump_wheel_rejects_bad_input(self):
        bad = os.path.join(self.d, "bad.whl")
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("lp/__init__.py", "x = 1\n")
        with self.assertRaises(apt_e2e.E2EError):
            apt_e2e.bump_wheel(bad, self.d, "2.0")
        nover = fake_wheel(os.path.join(self.d, "logicpacks-1.0-py3-none-any.whl"), version="1.0", files={"lp/__init__.py": "x = 1\n"})
        with self.assertRaises(apt_e2e.E2EError):
            apt_e2e.bump_wheel(nover, os.path.join(self.d, "o"), "1.0.post1")

    @unittest.skipIf(sys.platform == "win32", "apt e2e: builds the .deb repo and installs it in Linux docker containers (POSIX modes, gpg, docker volume paths)")
    def test_prepare_unsigned(self):
        prep = apt_e2e.prepare(small_wheel(self.d), os.path.join(self.d, "work"), sign=False)
        self.assertEqual((prep["pv1"], prep["pv2"], prep["v1"], prep["v2"]), ("1.2.3", "1.2.3.post1", "1.2.3", "1.2.3+post1"))
        self.assertGreater(dpkg_compare(prep["v2"], prep["v1"]), 0, "the upgrade build must sort after the first one")
        self.assertFalse(prep["signed"])
        pk = rd(os.path.join(prep["repo"], "dists/stable/main/binary-amd64/Packages"))
        self.assertIn("Version: 1.2.3\n", pk)
        self.assertIn("Version: 1.2.3+post1\n", pk)
        for d in prep["debs"]:
            self.assertTrue(os.path.isfile(os.path.join(prep["repo"], "pool/main/l/logicpacks", os.path.basename(d))))
        self.assertEqual([f["file"] for f in prep["deb_files"]], ["logicpacks_1.2.3_all.deb", "logicpacks_1.2.3+post1_all.deb"])
        self.assertFalse(os.path.exists(os.path.join(prep["repo"], "dists/stable/InRelease")))
        self.assertIsNone(prep["repo_badsig"])
        for d, dirs, files in os.walk(prep["repo"]):
            self.assertEqual(os.stat(d).st_mode & 0o777, 0o755, d)
            for fn in files:
                self.assertEqual(os.stat(os.path.join(d, fn)).st_mode & 0o777, 0o644, fn)

    def test_prepare_post_version_bumps_post(self):
        w = small_wheel(self.d, "2.0.post4")
        prep = apt_e2e.prepare(w, os.path.join(self.d, "work"), sign=False)
        self.assertEqual(prep["pv2"], "2.0.post5")
        self.assertGreater(dpkg_compare(prep["v2"], prep["v1"]), 0)

    @unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgv"), "gpg/gpgv not installed")
    @unittest.skipIf(sys.platform == "win32", "apt e2e: builds the .deb repo and installs it in Linux docker containers (POSIX modes, gpg, docker volume paths)")
    def test_prepare_signed_verifies(self):
        prep = apt_e2e.prepare(small_wheel(self.d), os.path.join(self.d, "work"), sign=True)
        self.assertTrue(prep["signed"])
        dist = os.path.join(prep["repo"], "dists/stable")
        keyring = os.path.join(prep["repo"], apt_e2e.KEYRING)
        self.assertTrue(rd(keyring, "rb")[:1] in (b"\x98", b"\x99", b"\xc6"), "binary (not armored) public key")
        # what apt does: gpgv against the keyring given with signed-by
        r = subprocess.run(["gpgv", "--keyring", keyring, os.path.join(dist, "InRelease")], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        r = subprocess.run(["gpgv", "--keyring", keyring, os.path.join(dist, "Release.gpg"), os.path.join(dist, "Release")], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        # a changed Release must not verify
        with open(os.path.join(dist, "Release"), "a") as f:
            f.write("Tampered: yes\n")
        r = subprocess.run(["gpgv", "--keyring", keyring, os.path.join(dist, "Release.gpg"), os.path.join(dist, "Release")], capture_output=True)
        self.assertNotEqual(r.returncode, 0)
        # the InRelease text is the Release the repo was made with
        self.assertIn("SHA256:", rd(os.path.join(dist, "InRelease")))
        # the badsig copy: same keyring, InRelease changed after signing -> gpgv must reject it
        bad = prep["repo_badsig"]
        self.assertTrue(bad and os.path.isdir(bad))
        r = subprocess.run(["gpgv", "--keyring", os.path.join(bad, apt_e2e.KEYRING), os.path.join(bad, "dists/stable/InRelease")], capture_output=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Label: LogicPackz", rd(os.path.join(bad, "dists/stable/InRelease")))
        # no secret key is left anywhere in the repo
        for d, _, files in os.walk(prep["repo"]):
            for fn in files:
                self.assertNotIn(b"PRIVATE KEY", rd(os.path.join(d, fn), "rb"), fn)

    def test_sign_without_gpg(self):
        with self.assertRaises(apt_e2e.E2EError):
            apt_e2e.sign_repo(self.d, gpg="no-such-gpg-xyz")


class Parsing(unittest.TestCase):
    def test_parse_output(self):
        text = "noise\nSTEP os ok debian 13\nSTEP apt-update ok \nSTEP install-v1 fail exit 100: apt-get\n---- last\nE2E_RESULT fail install-v1\n"
        p = apt_e2e.parse_output(text)
        self.assertEqual([(s["name"], s["ok"]) for s in p["steps"]], [("os", True), ("apt-update", True), ("install-v1", False)])
        self.assertEqual(p["steps"][0]["detail"], "debian 13")
        self.assertEqual((p["result"], p["failed_step"]), ("fail", "install-v1"))
        self.assertEqual(apt_e2e.parse_output("STEP a ok\nE2E_RESULT ok\n")["result"], "ok")
        self.assertIsNone(apt_e2e.parse_output("docker: no such image\n")["result"])

    def test_parse_image_arg(self):
        self.assertEqual(apt_e2e.parse_image_arg("ubuntu:24.04=ok"), ("ubuntu:24.04", "ok"))
        self.assertEqual(apt_e2e.parse_image_arg("debian:bookworm-slim=refuse"), ("debian:bookworm-slim", "refuse"))
        self.assertEqual(apt_e2e.parse_image_arg("ubuntu:24.04"), ("ubuntu:24.04", "ok"))
        self.assertEqual(apt_e2e.parse_image_arg("debian:trixie-slim=badsig"), ("debian:trixie-slim", "badsig"))
        for bad in ("ubuntu:24.04=maybe", "=ok"):
            with self.assertRaises(apt_e2e.E2EError):
                apt_e2e.parse_image_arg(bad)

    @unittest.skipIf(sys.platform == "win32", "apt e2e: builds the .deb repo and installs it in Linux docker containers (POSIX modes, gpg, docker volume paths)")
    def test_docker_cmd(self):
        cmd = apt_e2e.docker_cmd("docker", "n1", "ubuntu:24.04", "/r", "/s.sh", {"V1": "1", "EXPECT": "ok"})
        self.assertEqual(cmd[:5], ["docker", "run", "--rm", "--name", "n1"])
        self.assertIn("/r:/repo:ro", cmd)
        self.assertIn("/s.sh:/e2e.sh:ro", cmd)
        self.assertEqual(cmd[-3:], ["ubuntu:24.04", "sh", "/e2e.sh"])
        self.assertLess(cmd.index("EXPECT=ok"), cmd.index("V1=1"))
        self.assertNotIn("--privileged", cmd)
        self.assertNotIn("--network=host", cmd)

    @unittest.skipIf(sys.platform == "win32", "apt e2e: builds the .deb repo and installs it in Linux docker containers (POSIX modes, gpg, docker volume paths)")
    def test_run_image_reads_results(self):
        """run_image with a stand-in docker: a shell script that prints what apt_e2e_in.sh prints."""
        d = tempfile.mkdtemp(prefix="lp-apt-e2e-fake-")
        try:
            fake = os.path.join(d, "docker")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = run ] || exit 0\necho 'STEP os ok x'\necho 'STEP refused ok'\necho 'E2E_RESULT ok'\n")
            os.chmod(fake, 0o755)
            prep = {"v1": "1", "v2": "1+post1", "pv1": "1", "pv2": "1.post1", "signed": False, "repo": d}
            r = apt_e2e.run_image(fake, "debian:bookworm-slim", "refuse", prep, timeout=30)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["tail"], "")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = run ] || exit 0\necho 'STEP os ok'\necho 'STEP install-v1 fail exit 100'\necho 'E2E_RESULT fail install-v1'\nexit 1\n")
            r = apt_e2e.run_image(fake, "ubuntu:24.04", "ok", prep, timeout=30)
            self.assertFalse(r["ok"])
            self.assertEqual(r["failed_step"], "install-v1")
            self.assertIn("install-v1 fail", r["tail"])
            # badsig needs a signed repo: without one it fails at once, no container started
            r = apt_e2e.run_image(fake, "debian:trixie-slim", "badsig", dict(prep, repo_badsig=None), timeout=30)
            self.assertEqual((r["ok"], r["failed_step"]), (False, "badsig-rejected"))
            # exit 0 without an E2E_RESULT line is still a failure (the script was cut short)
            with open(fake, "w") as f:
                f.write("#!/bin/sh\necho 'STEP os ok'\n")
            self.assertFalse(apt_e2e.run_image(fake, "ubuntu:24.04", "ok", prep, timeout=30)["ok"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class InContainerScript(unittest.TestCase):
    """apt_e2e_in.sh on this machine: it must stop before touching anything."""
    SH = os.path.join(DEB_DIR, "apt_e2e_in.sh")

    def _run(self, env):
        d = tempfile.mkdtemp(prefix="lp-apt-e2e-sh-")
        try:
            e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "E2E_LOG": os.path.join(d, "log")}
            e.update(env)
            return subprocess.run(["sh", self.SH], capture_output=True, text=True, env=e, timeout=30)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_syntax(self):
        self.assertEqual(subprocess.run(["sh", "-n", self.SH]).returncode, 0)

    def test_needs_env(self):
        r = self._run({})
        self.assertEqual(r.returncode, 1)
        self.assertIn("STEP env fail EXPECT is not set", r.stdout)
        self.assertIn("E2E_RESULT fail env", r.stdout)

    @unittest.skipIf(os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"), "running inside a container")
    def test_refuses_outside_a_container(self):
        r = self._run({"EXPECT": "ok", "V1": "1", "V2": "2", "PV1": "1", "PV2": "2", "SIGNED": "0"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("STEP container fail", r.stdout)
        self.assertNotIn("STEP os", r.stdout)

    def test_every_step_name_is_in_the_script(self):
        text = rd(self.SH)
        for name in OK_STEPS + REFUSE_STEPS + BADSIG_STEPS:
            self.assertRegex(text, r"(step_ok|run|die) %s\b" % name.replace("-", r"\-"), name)


class Cli(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-apt-e2e-cli-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _cli(self, *args):
        r = subprocess.run([sys.executable, SCRIPT] + list(args), capture_output=True, text=True, timeout=300)
        return r.returncode, r.stdout, r.stderr

    def test_build_only_json(self):
        w = small_wheel(self.d)
        rc, out, err = self._cli("--wheel", w, "--build-only", "--no-sign", "-o", os.path.join(self.d, "w"), "--json")
        self.assertEqual(rc, 0, err)
        j = json.loads(out)
        self.assertEqual((j["ok"], j["versions"], j["signed"], j["results"]), (True, ["1.2.3", "1.2.3+post1"], False, []))
        self.assertEqual(len(j["debs"]), 2)
        self.assertTrue(os.path.isfile(os.path.join(self.d, "w", "repo", "dists", "stable", "Release")))

    def test_errors_are_json_with_exit_2(self):
        rc, out, _ = self._cli("--wheel", os.path.join(self.d, "nope.whl"), "--build-only", "--no-sign", "--json")
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out)["exit_code"], 2)
        rc, out, _ = self._cli("--wheel", small_wheel(self.d), "--docker", "no-such-docker-xyz", "--json")
        self.assertEqual(rc, 2)
        self.assertIn("docker", json.loads(out)["error"])
        rc, out, _ = self._cli("--image", "ubuntu:24.04=sometimes", "--build-only", "--json")
        self.assertEqual(rc, 2)

    def test_temp_work_folder_is_removed(self):
        before = set(os.listdir(tempfile.gettempdir()))
        rc, out, err = self._cli("--wheel", small_wheel(self.d), "--build-only", "--no-sign", "--json")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(json.loads(out)["work"])
        new = [n for n in set(os.listdir(tempfile.gettempdir())) - before if n.startswith("lp-apt-e2e-")]
        self.assertEqual(new, [])


@unittest.skipUnless(os.environ.get("LP_DEB_E2E") == "1" or docker_ok(), "docker not available (LP_DEB_E2E=1 forces the real run)")
@unittest.skipIf(sys.platform == "win32", "apt e2e: builds the .deb repo and installs it in Linux docker containers (POSIX modes, gpg, docker volume paths)")
class RealContainers(unittest.TestCase):
    """The real thing: build the wheel of this checkout, the two debs, the signed repo, and install it in every default image."""

    def test_default_images(self):
        d = tempfile.mkdtemp(prefix="lp-apt-e2e-real-")
        try:
            args = [sys.executable, SCRIPT, "--json", "-o", os.path.join(d, "work")]
            if os.environ.get("LP_DISTRO_WHEEL"):
                args += ["--wheel", os.environ["LP_DISTRO_WHEEL"]]
            signed = bool(shutil.which("gpg") and shutil.which("gpgv"))
            if not signed:
                args.append("--no-sign")
            r = subprocess.run(args, capture_output=True, text=True, timeout=3600)
            j = json.loads(r.stdout)
            for res in j.get("results", []):
                print("\n%s %s %s %ss: %s" % (res["image"], res["expect"], "PASS" if res["ok"] else "FAIL", res["seconds"],
                                             " ".join(s["name"] for s in res["steps"])), file=sys.stderr)
                if not res["ok"]:
                    print(res.get("tail", ""), file=sys.stderr)
            self.assertEqual(r.returncode, 0, r.stdout[-4000:] + r.stderr[-2000:])
            self.assertTrue(j["ok"])
            got = {(x["image"], x["expect"]) for x in j["results"]}
            self.assertEqual(got, {x for x in apt_e2e.DEFAULT_IMAGES if signed or x[1] != "badsig"})
            self.assertEqual(j["signed"], signed)
            for res in j["results"]:
                self.assertEqual([s["name"] for s in res["steps"]], WANT_STEPS[res["expect"]], res["image"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
