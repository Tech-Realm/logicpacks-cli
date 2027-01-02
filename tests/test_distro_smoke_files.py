"""install/distros/smoke: the cross-distro install smoke files (local, no docker).

Dockerfiles exist and install the wheel the way each quick start says, run_smoke.sh is bash -n clean, uses
set -euo pipefail, removes only its own named containers/images (no prune, no other containers), refuses to run
off the build host, and check_result.py judges raw outputs correctly (offline words, version, tracebacks, summary)."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SMOKE = os.path.join(ROOT, "install", "distros", "smoke")
SCRIPT = os.path.join(SMOKE, "run_smoke.sh")
CHECK = os.path.join(SMOKE, "check_result.py")

# distro -> (FROM image, method, install command fragment)
EXPECTED = {
    "ubuntu-24.04": ("ubuntu:24.04", "pipx", "pipx install /opt/wheel/${WHEEL}"),
    "ubuntu-24.04-cups": ("ubuntu:24.04", "pipx", "pipx install /opt/wheel/${WHEEL}"),
    "ubuntu-22.04": ("ubuntu:22.04", "pip-user", "pip install -q --user /opt/wheel/${WHEEL}"),
    "debian-stable": ("debian:stable", "pipx", "pipx install /opt/wheel/${WHEEL}"),
    "fedora": ("fedora:latest", "uv-tool", "uv tool install -q /opt/wheel/${WHEEL}"),
    "archlinux": ("archlinux:latest", "uv-tool", "uv tool install -q /opt/wheel/${WHEEL}"),
    "alpine": ("alpine:latest", "pipx", "pipx install /opt/wheel/${WHEEL}"),
}
WHEEL = "logicpacks-1.0.47-py3-none-any.whl"


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


class DockerfileTests(unittest.TestCase):
    def test_all_six_dockerfiles(self):
        for d, (base, method, install) in EXPECTED.items():
            with self.subTest(distro=d):
                p = os.path.join(SMOKE, "Dockerfile." + d)
                self.assertTrue(os.path.isfile(p), p)
                txt = _read(p)
                froms = re.findall(r"^FROM\s+(\S+)", txt, re.M)
                self.assertEqual(froms, [base])
                self.assertIn("ARG WHEEL", txt)
                self.assertIn("LPC_SMOKE_METHOD=%s" % method, txt)
                self.assertIn("COPY ${WHEEL} /opt/wheel/", txt)
                # installs as a normal user (quick starts need no sudo), after USER smoke
                self.assertRegex(txt, r"(?m)^USER agent$")
                self.assertLess(txt.index("USER agent"), txt.index(install), "wheel must install as the user")
                self.assertIn("/home/agent/.local/bin", txt)
                self.assertNotIn("sudo", txt)

    def test_cups_image_sets_up_the_clash(self):
        txt = _read(os.path.join(SMOKE, "Dockerfile.ubuntu-24.04-cups"))
        self.assertIn("cups-bsd", txt)
        self.assertIn("LPC_SMOKE_EXPECT_OTHER=/usr/sbin/lpc", txt)
        path = re.search(r"PATH=(\S+)", txt).group(1).split(":")
        self.assertLess(path.index("/home/agent/.local/bin"), path.index("/usr/sbin"))   # a login shell's order

    def test_clash_step_uses_the_one_check(self):
        txt = _read(SCRIPT)
        self.assertIn('CLASH_CHECK="$HERE/../clash-check.sh"', txt)
        self.assertIn('run_step "$c" "$raw" clash sh /tmp/lpc-clash-check.sh --json', txt)
        self.assertIn('--expect-other "$(expect_other_of "$d")"', txt)
        self.assertTrue(os.path.isfile(os.path.join(SMOKE, "..", "clash-check.sh")))

    def test_script_knows_exactly_these_distros(self):
        m = re.search(r'^ALL_DISTROS="([^"]+)"', _read(SCRIPT), re.M)
        self.assertIsNotNone(m)
        self.assertEqual(sorted(m.group(1).split()), sorted(EXPECTED))


class ScriptStaticTests(unittest.TestCase):
    def setUp(self):
        self.txt = _read(SCRIPT)
        self.code = "\n".join(l for l in self.txt.splitlines() if not l.lstrip().startswith("#"))

    @unittest.skipIf(sys.platform == "win32", "run_smoke.sh is the Linux distro smoke matrix run on the Linux docker host (bash; on Windows `bash` is WSL's)")
    def test_bash_n_clean(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_strict_mode_and_executable(self):
        self.assertTrue(self.txt.startswith("#!/usr/bin/env bash\n"))
        self.assertRegex(self.txt, r"(?m)^set -euo pipefail$")
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        self.assertTrue(os.access(CHECK, os.X_OK))

    def test_never_prunes_or_mass_removes(self):
        for bad in ("prune", "docker ps", "docker kill", "docker stop", "docker system", "rm -rf /", "-aq", "xargs"):
            self.assertNotIn(bad, self.code, bad)

    def test_removes_only_its_own_names(self):
        rm_lines = [l.strip() for l in self.code.splitlines() if re.search(r"docker (rm|rmi|container rm|image rm)\b", l)]
        self.assertTrue(rm_lines)
        for l in rm_lines:
            with self.subTest(line=l):
                # rm/rmi -f only ever take the guarded function argument "$1"; plain rmi takes a base this run pulled
                ok = (re.search(r'docker rm -f "\$1"', l) or re.search(r'docker rmi -f "\$1"', l)
                      or re.search(r'docker rmi "\$b"', l))
                self.assertTrue(ok, l)
        # the guards: container names start with the run prefix, images carry the run id tag
        self.assertIn('PREFIX="lpc-smoke-$RUN_ID"', self.code)
        self.assertRegex(self.code, r'own_container\(\) \{ case "\$1" in "\$PREFIX"-\*\)')
        self.assertRegex(self.code, r'own_image\(\) \{ case "\$1" in lpc-smoke-\*:"\$RUN_ID"\)')
        self.assertRegex(self.code, r'rm_container\(\) \{\n\s+own_container "\$1" \|\|')
        self.assertRegex(self.code, r'rm_image\(\) \{\n\s+own_image "\$1" \|\|')
        # bases: only those this run pulled (appended right before docker pull, after an inspect miss)
        self.assertRegex(self.code, r'if ! docker image inspect "\$base".*\n.*\n\s+MY_BASES\+=\("\$base"\)')
        self.assertIn('for b in "${MY_BASES[@]+"${MY_BASES[@]}"}"', self.code)
        # every container it starts is named and recorded first
        runs = [l for l in self.code.splitlines() if "docker run" in l]
        self.assertEqual(len(runs), 1)
        self.assertIn('--name "$c"', runs[0])
        self.assertIn('MY_CONTAINERS+=("$c")', self.code)
        self.assertIn("trap cleanup EXIT", self.code)

    def test_rm_rf_is_guarded(self):
        lines = [l.strip() for l in self.code.splitlines() if "rm -rf" in l or "rm -r " in l]
        self.assertEqual(lines, ['[ -d "$CTX" ] && rm -rf -- "$CTX"'])
        self.assertIn('case "$CTX" in /tmp/lpc-smoke-ctx.*) ;;', self.code)
        self.assertIn("CTX=$(mktemp -d /tmp/lpc-smoke-ctx.XXXXXX)", self.code)

    def test_load_gate_and_nice(self):
        self.assertIn("LOAD_START=${LPC_SMOKE_LOAD_START:-30}", self.code)
        self.assertIn("LOAD_PAUSE=${LPC_SMOKE_LOAD_PAUSE:-40}", self.code)
        self.assertIn("/proc/loadavg", self.code)
        self.assertIn('docker pause "$1"', self.code)
        self.assertIn("nice -n 19 docker build", self.code)
        self.assertIn("--cpu-shares 128", self.code)
        self.assertIn("lpd-internal.slice", self.code)
        # the three checks, offline by default
        self.assertIn("NETWORK=none", self.code)
        for cmd in ("lpc --version", "lpc --help", "lpc doctor --json"):
            self.assertIn(cmd, self.code)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_shellcheck(self):
        r = subprocess.run(["shellcheck", "-S", "warning", SCRIPT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


@unittest.skipIf(sys.platform == "win32", "run_smoke.sh is the Linux distro smoke matrix run on the Linux docker host (bash; on Windows `bash` is WSL's)")
class ScriptRunTests(unittest.TestCase):
    def run_script(self, *args, env=None):
        e = dict(os.environ, **(env or {}))
        return subprocess.run(["bash", SCRIPT] + list(args), capture_output=True, text=True, env=e, timeout=30)

    def test_dry_run_plan_uses_only_own_names(self):
        r = self.run_script("--wheel", "/nonexistent/" + WHEEL, "--dry-run", "--out", "/nonexistent/out")
        self.assertEqual(r.returncode, 0, r.stderr)
        run_id = re.search(r"^run id:\s+(\S+)", r.stdout, re.M).group(1)
        self.assertIn("version 1.0.47", r.stdout)
        self.assertIn("network: none", r.stdout)
        rows = re.findall(r"^distro (\S+): base (\S+), method (\S+), image (\S+), container (\S+)$", r.stdout, re.M)
        self.assertEqual([x[0] for x in rows], list(EXPECTED))
        for d, base, method, image, cont in rows:
            self.assertEqual((base, method), EXPECTED[d][:2])
            self.assertEqual(image, "lpc-smoke-%s:%s" % (d, run_id))
            self.assertEqual(cont, "lpc-smoke-%s-%s" % (run_id, d))

    def test_dry_run_subset_and_network(self):
        r = self.run_script("--wheel", WHEEL, "--dry-run", "--distros", "alpine,fedora", "--network", "bridge")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(re.findall(r"^distro (\S+):", r.stdout, re.M), ["alpine", "fedora"])
        self.assertIn("network: bridge", r.stdout)

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.run_script("--dry-run").returncode, 2)
        self.assertEqual(self.run_script("--wheel", "foo.whl", "--dry-run").returncode, 2)
        self.assertEqual(self.run_script("--wheel", WHEEL, "--dry-run", "--network", "host").returncode, 2)
        self.assertEqual(self.run_script("--wheel", WHEEL, "--dry-run", "--distros", "gentoo").returncode, 2)
        self.assertEqual(self.run_script("--bogus").returncode, 2)

    def test_refuses_off_the_build_host(self):
        # on the Mac: not Linux; on a Linux CI box: not an allowed host. Never touches docker either way.
        r = self.run_script("--wheel", WHEEL, env={"LPC_SMOKE_HOSTS": "no-such-host-xyz"})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertRegex(r.stderr, r"only on the build host|not an allowed smoke host|set LPC_SMOKE_HOSTS")


def _raw(tmp, build_rc=0, version="lpc 1.0.47 (binaries 2026.12.31)\n", help_out="usage: lpc ...\n  doctor   checks\n",
         doctor=None, doctor_rc=0, doctor_secs="1.2", stderr="", clash=None, clash_rc=0):
    os.makedirs(tmp, exist_ok=True)
    files = {"build.rc": "%d\n" % build_rc, "build.log": "Step 1/10 : FROM x\nboom\n" if build_rc else "ok\n"}
    if doctor is None:
        doctor = {"checks": [{"group": "system", "name": "platform", "ok": True, "detail": "linux-x86_64"},
                             {"group": "logicpacks", "name": "api", "ok": False,
                              "detail": "https://api.logicpacks.io not answering: own keys and local models only"}],
                  "ok": True}
    if clash is None:
        clash = {"ok": True, "state": "logicpacks", "first": "/home/agent/.local/bin/lpc", "others": []}
    if build_rc == 0:
        for name, out, rc, secs in (("version", version, 0, "0.2"), ("help", help_out, 0, "0.2"),
                                    ("doctor", doctor if isinstance(doctor, str) else json.dumps(doctor),
                                     doctor_rc, doctor_secs),
                                    ("clash", clash if isinstance(clash, str) else json.dumps(clash), clash_rc, "0.0")):
            files[name + ".out"] = out
            files[name + ".err"] = stderr if name == "doctor" else ""
            files[name + ".rc"] = "%d\n" % rc
            files[name + ".secs"] = secs + "\n"
    for n, body in files.items():
        with open(os.path.join(tmp, n), "w") as f:
            f.write(body)
    return tmp


class CheckResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="smoke-check-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def judge(self, raw, network="none", version="1.0.47", expect_other=None):
        extra = ["--expect-other", expect_other] if expect_other is not None else []
        r = subprocess.run([sys.executable, CHECK, "distro", "--raw", raw, "--distro", "alpine", "--method", "pipx",
                            "--base", "alpine:latest", "--wheel-version", version, "--network", network] + extra,
                           capture_output=True, text=True)
        return r.returncode, json.loads(r.stdout)

    def failed(self, res):
        return [c["name"] for c in res["checks"] if not c["ok"]]

    def test_pass_offline(self):
        rc, res = self.judge(_raw(os.path.join(self.tmp, "a")))
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["ok"])
        self.assertEqual([c["name"] for c in res["checks"]], ["install", "version", "help", "doctor", "clash", "no-traceback"])
        self.assertEqual(res["steps"]["doctor"]["rc"], 0)
        self.assertEqual(res["network"], "none")

    def test_offline_but_api_claims_answer_fails(self):
        doc = {"checks": [{"group": "logicpacks", "name": "api", "ok": True, "detail": "x answers: credits on"}]}
        rc, res = self.judge(_raw(os.path.join(self.tmp, "b"), doctor=doc))
        self.assertEqual(rc, 1)
        self.assertEqual(self.failed(res), ["doctor"])
        # the same output is fine with the network on
        rc, res = self.judge(_raw(os.path.join(self.tmp, "b2"), doctor=doc), network="bridge")
        self.assertEqual(rc, 0, res)

    def test_build_failure(self):
        rc, res = self.judge(_raw(os.path.join(self.tmp, "c"), build_rc=1))
        self.assertEqual(rc, 1)
        self.assertEqual(self.failed(res), ["install"])
        self.assertIn("boom", res["checks"][0]["detail"])
        self.assertEqual(res["steps"], {})

    def test_version_mismatch_and_bad_json_and_traceback(self):
        rc, res = self.judge(_raw(os.path.join(self.tmp, "d"), version="lpc 1.0.46\n"))
        self.assertEqual(self.failed(res), ["version"])
        rc, res = self.judge(_raw(os.path.join(self.tmp, "e"), doctor="oops not json"))
        self.assertEqual(self.failed(res), ["doctor"])
        rc, res = self.judge(_raw(os.path.join(self.tmp, "f"), doctor_rc=1,
                                  stderr="Traceback (most recent call last):\n  File x\nKeyError: 'y'\n"))
        self.assertEqual(rc, 1)
        self.assertEqual(self.failed(res), ["doctor", "no-traceback"])

    def test_clash(self):
        other_first = {"ok": False, "state": "other", "first": "/usr/sbin/lpc", "others": ["/usr/sbin/lpc"]}
        rc, res = self.judge(_raw(os.path.join(self.tmp, "h1"), clash=other_first, clash_rc=1))
        self.assertEqual((rc, self.failed(res)), (1, ["clash"]))
        self.assertIn("/usr/sbin/lpc", [c for c in res["checks"] if c["name"] == "clash"][0]["detail"])
        rc, res = self.judge(_raw(os.path.join(self.tmp, "h2")), expect_other="/usr/sbin/lpc")
        self.assertEqual((rc, self.failed(res)), (1, ["clash"]))                  # the cups image must show it
        seen = {"ok": True, "state": "logicpacks", "first": "/home/agent/.local/bin/lpc", "others": ["/usr/sbin/lpc"]}
        rc, res = self.judge(_raw(os.path.join(self.tmp, "h3"), clash=seen), expect_other="/usr/sbin/lpc")
        self.assertEqual(rc, 0, res)
        rc, res = self.judge(_raw(os.path.join(self.tmp, "h4"), clash="sh: not found", clash_rc=127))
        self.assertEqual(self.failed(res), ["clash"])
        rc, res = self.judge(_raw(os.path.join(self.tmp, "h5")), expect_other="")      # empty = nothing expected
        self.assertEqual(rc, 0, res)

    def test_doctor_too_slow(self):
        rc, res = self.judge(_raw(os.path.join(self.tmp, "g"), doctor_secs="75.0"))
        self.assertEqual(self.failed(res), ["doctor"])

    def test_summary(self):
        good, bad = os.path.join(self.tmp, "good.json"), os.path.join(self.tmp, "bad.json")
        with open(good, "w") as f:
            json.dump({"distro": "alpine", "ok": True, "checks": []}, f)
        with open(bad, "w") as f:
            json.dump({"distro": "fedora", "ok": False, "checks": [{"name": "doctor", "ok": False}]}, f)
        r = subprocess.run([sys.executable, CHECK, "summary", good, bad], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout), {"ok": False, "passed": ["alpine"], "failed": {"fedora": ["doctor"]}})
        r = subprocess.run([sys.executable, CHECK, "summary", good], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
