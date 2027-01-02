"""docs/lpc/install-linux-packages.md (the draft M9 links from the download page): every package way is there, only the
ways that are really out are called published, the package ids match the one packaging source (install/distros/meta.json
when it is in the tree), the install and uninstall lines are the installers' own, and the quick starts agree with it.
End to end: the real install.sh answers --help (exit 0, nothing written) with the --uninstall switch the page gives.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
NAME = "install-linux-packages.md"

# Ways that are out today. Move a way here (and mark its row published) only once it is really published.
PUBLISHED = {
    "curl -fsSL https://logicpacks.io/install.sh | sh",
    "irm https://logicpacks.io/install.ps1 | iex",
    "pipx install logicpacks",
    "uv tool install logicpacks",
    "brew install tech-realm/tap/lpc",
}
# Package ids from install/distros/meta.json ("ids"); checked against the file when this tree has it.
IDS = {"deb": "logicpacks", "rpm": "logicpacks", "apk": "logicpacks", "aur": ["logicpacks", "logicpacks-bin"], "nix": "logicpacks",
       "snap": "lpc", "chocolatey": "lpc", "scoop": "lpc", "winget": "TechRealm.LogicPacks"}
ROW_OF = {"deb": "Debian", "rpm": "Fedora", "apk": "Alpine", "aur": "Arch", "nix": "Nix", "snap": "Snap", "chocolatey": "Chocolatey",
          "scoop": "Scoop", "winget": "winget"}


def read(name):
    with open(os.path.join(DOCS, name), encoding="utf-8") as f:
        return f.read()


def rows(text):
    """Table rows as lists of cells (the header and the --- line left out); '\\|' inside a cell stays a pipe."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|") or set(line) <= set("|-: "):
            continue
        cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)[1:-1]]
        if cells and cells[0] not in ("system", "installed with"):
            out.append(cells)
    return out


class Page(unittest.TestCase):
    def setUp(self):
        self.text = read(NAME)
        self.rows = rows(self.text)

    def test_is_marked_draft_and_every_way_has_a_status(self):
        self.assertIn("(draft)", self.text.splitlines()[0])
        for cells in self.rows:
            if len(cells) >= 3 and cells[-1] in ("published", "coming"):
                continue
            self.assertIn(cells[0], ("install.sh", "install.ps1", "pipx, uv", "Homebrew",
                                     "apt, dnf, AUR, snap, Scoop, winget, Chocolatey"), cells)

    def test_only_published_ways_are_called_published(self):
        published = [c for c in self.rows if c[-1] == "published"]
        self.assertEqual({c[1].strip("`") for c in published}, PUBLISHED)
        for cells in self.rows:
            if cells[-1] == "coming":
                cmd = cells[-2].strip("`")
                self.assertNotIn(cmd, PUBLISHED, cells)

    def test_every_package_way_is_there_with_its_id(self):
        ids = IDS
        meta = os.path.join(ROOT, "install", "distros", "meta.json")
        if os.path.isfile(meta):
            with open(meta, encoding="utf-8") as f:
                ids = json.load(f)["ids"]
            self.assertEqual(ids, IDS, "install/distros/meta.json ids changed: update this test and the page")
        coming = [c for c in self.rows if c[-1] == "coming"]
        for kind, row_word in ROW_OF.items():
            with self.subTest(kind=kind):
                row = [c for c in coming if row_word in c[0]]
                self.assertEqual(len(row), 1, "%s: one coming row naming %s" % (kind, row_word))
                want = ids[kind] if isinstance(ids[kind], list) else [ids[kind]]
                for pid in want:
                    self.assertIn("`%s`" % pid, row[0][1], "%s row must give package id %s" % (kind, pid))
                first = want[0]
                self.assertIn(first, row[0][2], "the command must install %s" % first)

    def test_nix_command_points_at_the_flake_folder(self):
        """The flake lives in install/distros/nix, not at the repo root: `nix run github:...` needs ?dir=."""
        row = [c for c in self.rows if c[0] == "Nix"][0]
        self.assertIn("?dir=install/distros/nix", row[2])
        flake = os.path.join(ROOT, "install", "distros", "nix", "flake.nix")
        if os.path.isdir(os.path.join(ROOT, "install", "distros")):
            self.assertTrue(os.path.isfile(flake))
            self.assertFalse(os.path.isfile(os.path.join(ROOT, "flake.nix")))

    def test_deb_keeps_usr_bin_lpc(self):
        self.assertRegex(self.text, r"deb\s+also keeps `/usr/bin/lpc`")

    def test_quickstarts_agree(self):
        win = read("quickstart-windows.md")
        self.assertIn("winget install %s" % IDS["winget"], win)
        self.assertIn("scoop install %s" % IDS["scoop"], win)
        self.assertNotIn("LogicPacks.lpc", win)
        for q in ("quickstart-mac.md", "quickstart-linux.md"):
            self.assertIn("brew install tech-realm/tap/lpc", read(q))
            self.assertNotIn("tech-realm/tap/lpc`) is planned", read(q))
        self.assertIn("(%s)" % NAME, read("quickstart-linux.md"))
        self.assertIn("(%s)" % NAME, win)

    def test_no_internal_details(self):
        for bad in (r"\bVPS\b", r"\$\d", r"\b\d+ ?(GB|MB)\b", r"COPR", r"GitHub Actions", r"docker"):
            self.assertNotRegex(self.text, bad)
        self.assertEqual(banned_words.found(self.text), [])
        self.assertNotIn("\u2014", self.text)


class Installers(unittest.TestCase):
    def test_install_lines_are_the_installers_own(self):
        text = read(NAME)
        sh = os.path.join(ROOT, "install", "install.sh")
        ps = os.path.join(ROOT, "install", "install.ps1")
        if not (os.path.isfile(sh) and os.path.isfile(ps)):
            self.skipTest("no install/ in this tree")
        with open(sh, encoding="utf-8") as f:
            sh_text = f.read()
        with open(ps, encoding="utf-8") as f:
            ps_text = f.read()
        for line in ("curl -fsSL https://logicpacks.io/install.sh | sh", "curl -fsSL https://logicpacks.io/install.sh | sh -s -- --uninstall"):
            self.assertIn(line, sh_text)
            self.assertIn(line.replace("|", "\\|"), text)
        for line in ("irm https://logicpacks.io/install.ps1 | iex", "$env:LPC_UNINSTALL=1; irm https://logicpacks.io/install.ps1 | iex"):
            self.assertIn(line, ps_text)
            self.assertIn(line.replace("|", "\\|"), text)

    def test_real_install_sh_help_writes_nothing(self):
        sh = os.path.join(ROOT, "install", "install.sh")
        if not os.path.isfile(sh) or not shutil.which("sh"):
            self.skipTest("no install.sh or no sh")
        home = tempfile.mkdtemp(prefix="lpcdocs-pkg-")
        try:
            env = {"HOME": home, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            r = subprocess.run(["sh", sh, "--help"], env=env, capture_output=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            self.assertIn(b"--uninstall", r.stdout + r.stderr)
            self.assertEqual(os.listdir(home), [], "--help must not write anything")
        finally:
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
