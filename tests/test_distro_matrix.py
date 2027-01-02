"""install/distros/matrix + docs/release/DISTRO-BUILDS-*.md: the distro build/install matrix (local, no docker).

run_matrix.sh is bash -n clean (its embedded container scripts too), refuses non-Linux hosts and bad input, and removes only its
own wf-drt-<run> containers and images it pulled. table.py renders rows and smoke results and fails on a red row. The
release doc's matrix covers every package kind with the five columns and no red row. The AUR PKGBUILDs point at a
release that has the lpc command. export-oss.sh exports snap/ and says so in its header."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MATRIX = os.path.join(ROOT, "install", "distros", "matrix")
RUN = os.path.join(MATRIX, "run_matrix.sh")
TABLE = os.path.join(MATRIX, "table.py")
DOC = os.path.join(ROOT, "docs", "release", "DISTRO-BUILDS-1.1.1.md")
BASH = "/bin/bash"


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def _block(text, start_re, end_re):
    """Lines from the first line matching start_re up to and including the next line matching end_re."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(start_re, line):
            for j in range(i + 1, len(lines)):
                if re.match(end_re, lines[j]):
                    return "\n".join(lines[i:j + 1])
    raise AssertionError("no block %r" % start_re)


@unittest.skipUnless(os.path.exists(BASH), "needs bash")
class RunMatrixScriptTests(unittest.TestCase):
    def setUp(self):
        self.text = _read(RUN)

    def test_bash_syntax(self):
        subprocess.run([BASH, "-n", RUN], check=True)

    def test_embedded_container_scripts_parse(self):
        # ROW_FN, ARCH_SCRIPT and NIX_SCRIPT are single-quoted bash programs run inside the containers
        for var in ("ROW_FN", "ARCH_SCRIPT", "NIX_SCRIPT"):
            blk = _block(self.text, r"^%s='" % var, r"^.*'$")
            code = 'eval "$1"; printf "%%s\\n" "$%s" | bash -n' % var
            r = subprocess.run([BASH, "-c", code, "x", blk], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, "%s: %s" % (var, r.stderr))
        # deb_script writes a heredoc program per image: both modes must parse
        fn = _block(self.text, r"^deb_script\(\) \{", r"^\}$")
        for args in ("ok 0", "ok 1", "refuse 0"):
            r = subprocess.run([BASH, "-c", '%s\ndeb_script %s | bash -n' % (fn, args)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, "deb_script %s: %s" % (args, r.stderr))

    def test_row_function_prints_json(self):
        blk = _block(self.text, r"^ROW_FN='", r"^.*'$")
        code = 'eval "$1"; eval "$ROW_FN"; set +u; row "Debian GNU/Linux 13 (trixie)" deb "apt install ok" "lpc 1.1.0" "purge clean" "ours first" true ""'
        r = subprocess.run([BASH, "-c", code, "x", blk], capture_output=True, text=True, check=True)
        line = r.stdout.strip()
        self.assertTrue(line.startswith("MATRIX "))
        row = json.loads(line[len("MATRIX "):])
        self.assertEqual(row["distro"], "Debian GNU/Linux 13 (trixie)")
        self.assertIs(row["ok"], True)

    def test_strict_mode_and_own_names_only(self):
        self.assertIn("set -euo pipefail", self.text)
        self.assertIn("NAME=wf-drt-$RUN_ID", self.text)
        self.assertIn('--filter "name=^${NAME}-"', self.text)
        self.assertNotRegex(self.text, r"docker (system|image|container|volume) prune")
        self.assertNotIn("rm -rf", self.text)
        # base images go only when this run pulled them
        self.assertIn('PULLED+=("$img")', self.text)

    def test_load_gate_and_nice(self):
        self.assertIn("MATRIX_LOAD_START:-30", self.text)
        self.assertIn("MATRIX_LOAD_PAUSE:-40", self.text)
        self.assertIn("nice -n 19", self.text)
        self.assertIn("lpd-internal.slice", self.text)
        self.assertIn("docker pause", self.text)

    def test_checks_each_row_needs(self):
        # deb: apt install, login-user PATH, clash check, remove + purge; refuse on old cryptography
        for s in ("apt-get install", "runuser -l lpuser", "clash-check.sh", "apt-get purge", "python3-cryptography"):
            self.assertIn(s, self.text)
        # arch: .SRCINFO in sync, makepkg, pacman -U / -R, cups clash note
        for s in ("makepkg --printsrcinfo", "makepkg -f", "pacman -U", "pacman -R", "another program called lpc"):
            self.assertIn(s, self.text)
        # nix: build, profile install / remove in our own profile
        for s in ("build ./install/distros/nix", "profile install --profile", "profile remove --profile"):
            self.assertIn(s, self.text)

    def _run(self, *args):
        return subprocess.run([BASH, RUN] + list(args), capture_output=True, text=True)

    def test_usage_errors_exit_2(self):
        self.assertEqual(self._run().returncode, 2)
        self.assertEqual(self._run("--bogus").returncode, 2)
        with tempfile.TemporaryDirectory() as d:
            r = self._run("--src", ROOT, "--dist", d, "--out", d, "--steps", "deb,rpm")
            self.assertEqual(r.returncode, 2)
            self.assertIn("unknown step", r.stderr)

    @unittest.skipIf(sys.platform.startswith("linux"), "the host guard is what is tested here")
    def test_refuses_off_linux(self):
        with tempfile.TemporaryDirectory() as d:
            r = self._run("--src", ROOT, "--dist", d, "--out", d)
            self.assertEqual(r.returncode, 2)
            self.assertIn("Linux docker host", r.stderr)


class TableTests(unittest.TestCase):
    def _table(self, *args):
        return subprocess.run([sys.executable, TABLE] + list(args), capture_output=True, text=True)

    def _rows(self, d, rows, name="m.jsonl"):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def test_green_rows_render(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._rows(d, [{"distro": "Fedora Linux 43", "artifact": "logicpacks-1.1.0-1.fc43.noarch.rpm",
                                "install": "rpm -i ok", "version": "lpc 1.1.0", "uninstall": "rpm -e clean",
                                "clash": "ours | cups kept", "ok": True, "note": ""}])
            r = self._table(p)
            self.assertEqual(r.returncode, 0, r.stderr)
            lines = r.stdout.splitlines()
            self.assertEqual(lines[0], "| distro | artifact | install | version | uninstall | clash | result |")
            self.assertIn("| green |", lines[2])
            self.assertIn("ours \\| cups kept", lines[2])   # a pipe in a cell is escaped

    def test_red_row_exits_1(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._rows(d, [{"distro": "x", "ok": True}, {"distro": "y", "ok": False, "note": "exit 1"}])
            r = self._table(p)
            self.assertEqual(r.returncode, 1)
            self.assertIn("RED: exit 1", r.stdout)
            j = json.loads(self._table(p, "--json").stdout)
            self.assertFalse(j["ok"])
            self.assertEqual(len(j["rows"]), 2)

    def test_bad_input_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bad.jsonl")
            with open(p, "w") as f:
                f.write("{not json\n")
            self.assertEqual(self._table(p).returncode, 2)
            j = json.loads(self._table(p, "--json").stdout)
            self.assertEqual(j["exit_code"], 2)
            self.assertEqual(self._table().returncode, 2)
            self.assertEqual(self._table(os.path.join(d, "missing.jsonl")).returncode, 2)

    def test_smoke_results_become_rows(self):
        with tempfile.TemporaryDirectory() as d:
            res = {"distro": "alpine", "base_image": "alpine:latest", "method": "pipx", "ok": True, "checks": [
                {"name": "install", "ok": True, "detail": "image built"},
                {"name": "version", "ok": True, "detail": "lpc 1.1.0"},
                {"name": "doctor", "ok": True, "detail": "9 checks, offline api row: https://api.example not answering"},
                {"name": "clash", "ok": True, "detail": "LogicPacks lpc first"}]}
            with open(os.path.join(d, "alpine.json"), "w") as f:
                json.dump(res, f)
            with open(os.path.join(d, "summary.json"), "w") as f:
                json.dump({"ok": True}, f)
            r = self._table("--smoke", d, "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            rows = json.loads(r.stdout)["rows"]
            self.assertEqual(len(rows), 1)   # summary.json is not a distro
            self.assertEqual(rows[0]["distro"], "alpine:latest (alpine)")
            self.assertEqual(rows[0]["version"], "lpc 1.1.0")
            self.assertEqual(rows[0]["install"], "ok")
            self.assertIn("not answering", rows[0]["note"])


@unittest.skipUnless(os.path.isfile(DOC), "docs/release/ is not exported: the release table is checked in the private tree")
class ReleaseDocTests(unittest.TestCase):
    """The acceptance table: distro, artifact, install, lpc --version, uninstall; all green or with a precise fix."""

    def setUp(self):
        self.assertTrue(os.path.isfile(DOC), "docs/release/DISTRO-BUILDS-1.1.1.md is missing")
        self.text = _read(DOC)
        self.rows = []
        header = None
        for line in self.text.splitlines():
            if not line.startswith("|"):
                header = None if not line.strip() else header
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cells and cells[0] == "distro":
                header = cells
                continue
            if header and not set(line) <= set("|-: "):
                self.rows.append(dict(zip(header, cells)))
        self.assertTrue(self.rows, "no matrix rows found")

    def test_columns(self):
        self.assertRegex(self.text, r"\| distro \| artifact \| install \| (lpc --version|version) \| uninstall \|")

    def test_every_kind_is_covered(self):
        arts = " ".join(r.get("artifact", "") for r in self.rows).lower()
        for kind in (".deb", ".rpm", "aur", "flake", ".snap", ".nupkg", "wheel"):
            self.assertIn(kind, arts, "no %s row in the matrix" % kind)
        distros = " ".join(r.get("distro", "") for r in self.rows).lower()
        for d in ("debian", "ubuntu", "fedora", "rocky", "arch", "nix"):
            self.assertIn(d, distros)

    def test_no_red_row_without_a_fix(self):
        for r in self.rows:
            res = r.get("result", "").lower()
            self.assertTrue(res.startswith("green") or "fix:" in res or res.startswith("documented"),
                            "row without green or a precise fix: %r" % r)


class AurReleaseTests(unittest.TestCase):
    def test_pkgbuilds_point_at_a_release_with_lpc(self):
        # 1.0.46 shipped only `logicpacks`; lpc arrived in 1.1.0. A PKGBUILD behind that installs no lpc at all.
        for pkg in ("logicpacks", "logicpacks-bin"):
            text = _read(os.path.join(ROOT, "install", "distros", "aur", pkg, "PKGBUILD"))
            v = re.search(r"^pkgver=(\S+)$", text, re.M).group(1)
            self.assertGreaterEqual(tuple(int(x) for x in v.split(".")[:3]), (1, 1, 0), "%s pkgver %s has no lpc" % (pkg, v))
            srcinfo = _read(os.path.join(ROOT, "install", "distros", "aur", pkg, ".SRCINFO"))
            self.assertIn("pkgver = %s" % v, srcinfo)


@unittest.skipUnless(os.path.exists("/bin/sh"), "needs sh")
class ClashCheckFixTests(unittest.TestCase):
    """Two clash-check bugs the distro rebuild found on real installs."""
    CHECK = os.path.join(ROOT, "install", "distros", "clash-check.sh")

    def _bin(self, d, text):
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "lpc")
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, 0o755)
        return p

    def test_renamed_copy_still_runs(self):
        # run_smoke.sh copies it to /tmp/lpc-clash-check.sh; that copy printed nothing and exited 0 (smoke "not JSON")
        with tempfile.TemporaryDirectory() as d:
            ours = self._bin(os.path.join(d, "bin"), "#!/bin/sh\n# logicpacks lpc\n")
            copy = os.path.join(d, "lpc-clash-check.sh")
            with open(self.CHECK) as f, open(copy, "w") as g:
                g.write(f.read())
            r = subprocess.run(["/bin/sh", copy, "--json", "--path", os.path.dirname(ours)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["state"], "logicpacks")
            # sourced under another name it only defines the function (install.sh / postinst use it that way)
            r = subprocess.run(["/bin/sh", "-c", '. "$1"; type lpc_clash_check >/dev/null && echo defined', "other.sh", copy],
                               capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "defined")

    def test_aur_lpc_is_logicpacks_without_a_marker(self):
        # python-installer's console script has no word logicpacks in it; the check knows it by lp.lpc.main
        bare = "#!/usr/bin/python\n# -*- coding: utf-8 -*-\nimport re\nimport sys\nfrom lp.lpc.main import entry\n"
        with tempfile.TemporaryDirectory() as d:
            p = self._bin(os.path.join(d, "bin"), bare)
            r = subprocess.run(["/bin/sh", self.CHECK, "--json", "--path", os.path.dirname(p)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["state"], "logicpacks")


@unittest.skipUnless(os.path.exists("/bin/sh"), "needs sh")
class PipUserClashTests(unittest.TestCase):
    """A plain `pip install --user` / system pip / python-installer (AUR) lpc is `#!/usr/bin/python3 ... from
    lp.lpc.main import entry`, with no word logicpacks in it. The check knows it by lp.lpc.main (smoke ubuntu-22.04
    pip-user row was red before), and still calls a CUPS lpc another program."""
    CHECK = os.path.join(ROOT, "install", "distros", "clash-check.sh")
    PIP_SCRIPT = ("#!/usr/bin/python3\n# -*- coding: utf-8 -*-\nimport re\nimport sys\nfrom lp.lpc.main import entry\n"
                  "if __name__ == '__main__':\n    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
                  "    sys.exit(entry())\n")
    CUPS = "\x7fELF\x02\x01\x01 lpc cups printer binary bytes, no marker\n"

    def _check(self, check, order=("pipuser", "cups")):
        with tempfile.TemporaryDirectory() as d:
            for sub, text in (("pipuser", self.PIP_SCRIPT), ("cups", self.CUPS)):
                os.makedirs(os.path.join(d, sub))
                p = os.path.join(d, sub, "lpc")
                with open(p, "w") as f:
                    f.write(text)
                os.chmod(p, 0o755)
            path = ":".join(os.path.join(d, sub) for sub in order)
            r = subprocess.run(["/bin/sh", check, "--json", "--path", path], capture_output=True, text=True)
            return r.returncode, json.loads(r.stdout)

    def test_pip_user_lpc_is_logicpacks_and_cups_is_still_seen(self):
        rc, j = self._check(self.CHECK)
        self.assertEqual((rc, j["state"]), (0, "logicpacks"))
        self.assertEqual(len(j["others"]), 1)
        self.assertTrue(j["others"][0].endswith("/cups/lpc"))

    def test_cups_first_is_still_other(self):
        rc, j = self._check(self.CHECK, order=("cups", "pipuser"))
        self.assertEqual((rc, j["state"]), (1, "other"))
        self.assertTrue(j["first"].endswith("/cups/lpc"))

    def test_every_copy_has_the_pattern(self):
        for rel in ("install/install.sh", "install/distros/rpm/logicpacks.spec", "install/distros/deb/build_deb.py",
                    "install/distros/aur/logicpacks/logicpacks.install",
                    "install/distros/aur/logicpacks-bin/logicpacks.install"):
            text = _read(os.path.join(ROOT, rel))
            self.assertIn("logicpacks|lp[.]lpc[.]main", text, rel)
            self.assertNotIn('grep -qi logicpacks "$_lcc_r"', text, rel)

    def test_install_sh_copy_knows_pip_user_lpc(self):
        # install.sh carries the same block: source it and run the function on the same two files
        with tempfile.TemporaryDirectory() as d:
            src = _read(os.path.join(ROOT, "install", "install.sh"))
            m = re.search(r"# >>> lpc-clash-check.*?# <<< lpc-clash-check\n", src, re.S)
            self.assertIsNotNone(m)
            check = os.path.join(d, "clash-check.sh")
            with open(check, "w") as f:
                f.write(m.group(0) + 'lpc_clash_check "$2"; rc=$?\n'
                        'printf \'{"state": "%s", "first": "%s"}\\n\' "$([ $rc = 0 ] && echo logicpacks || echo other)" '
                        '"$LPC_CLASH_FIRST"\n')
            sub = os.path.join(d, "bin")
            os.makedirs(sub)
            p = os.path.join(sub, "lpc")
            with open(p, "w") as f:
                f.write(self.PIP_SCRIPT)
            os.chmod(p, 0o755)
            r = subprocess.run(["/bin/sh", check, "--path", sub], capture_output=True, text=True)
            self.assertEqual(json.loads(r.stdout)["state"], "logicpacks", r.stderr)

    def test_pkgbuilds_have_no_marker_hack(self):
        for name in ("logicpacks", "logicpacks-bin"):
            text = _read(os.path.join(ROOT, "install", "distros", "aur", name, "PKGBUILD"))
            self.assertNotIn("sed -i \"1a", text)


class ExportSnapTests(unittest.TestCase):
    def test_snap_is_exported_and_documented(self):
        p = os.path.join(ROOT, "scripts", "export-oss.sh")
        if not os.path.isfile(p):
            self.skipTest("export script stays in the private repo")
        text = _read(p)
        inc = re.search(r"^INCLUDE = (\[.*\])$", text, re.M)
        self.assertIsNotNone(inc)
        include = json.loads(inc.group(1))
        self.assertIn("snap", include)
        header = text.split("set -euo pipefail", 1)[0]
        for item in include:
            name = os.path.basename(item)
            self.assertIn(name, header, "export-oss.sh header does not mention %s" % item)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "snap", "snapcraft.yaml")))


if __name__ == "__main__":
    unittest.main()
