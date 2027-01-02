"""docs/lpc quick starts and index: links resolve (or are marked planned), no em-dash, install lines match install/."""
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
INSTALL = os.path.join(ROOT, "install")
QUICKSTARTS = ("quickstart-mac.md", "quickstart-linux.md", "quickstart-windows.md")

# The pages the index must name (by file name), existing or planned.
INDEX_PAGES = ("hub", "code", "creative", "gen", "gpu", "deploy", "push", "share", "connect", "login", "init",
               "spaces", "note", "doctor", "update", "stop", "version", "agent-help", "troubleshooting",
               "sdk-cookbook", "quickstart-mac", "quickstart-linux", "quickstart-windows")

SH_INSTALL = "curl -fsSL https://logicpacks.io/install.sh | sh"
SH_UNINSTALL = "curl -fsSL https://logicpacks.io/install.sh | sh -s -- --uninstall"
PS_INSTALL = "irm https://logicpacks.io/install.ps1 | iex"
PS_UNINSTALL = "$env:LPC_UNINSTALL=1; irm https://logicpacks.io/install.ps1 | iex"
EXPECTED = {
    "quickstart-mac.md": (SH_INSTALL, SH_UNINSTALL),
    "quickstart-linux.md": (SH_INSTALL, SH_UNINSTALL),
    "quickstart-windows.md": (PS_INSTALL, PS_UNINSTALL),
}
LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def code_lines(text):
    """Lines inside fenced code blocks."""
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("```"):
            inside = not inside
            continue
        if inside:
            out.append(line.strip())
    return out


def lpc_installer(name):
    """The text of install/<name> when it is the lpc installer (M9), else None."""
    path = os.path.join(INSTALL, name)
    if not os.path.isfile(path):
        return None
    text = read(path)
    return text if "lpc installer" in text else None


class Index(unittest.TestCase):
    def setUp(self):
        self.text = read(os.path.join(DOCS, "README.md"))

    def test_every_link_resolves_or_is_planned(self):
        rows = 0
        for line in self.text.splitlines():
            for _label, target in LINK.findall(line):
                if re.match(r"[a-z]+:", target):
                    continue
                rows += 1
                path = os.path.normpath(os.path.join(DOCS, target.split("#")[0]))
                if os.path.isfile(path):
                    continue
                self.assertRegex(line, r"\|\s*planned\s*\|\s*$", "%s is missing and not marked planned" % target)
        self.assertGreaterEqual(rows, len(INDEX_PAGES))

    def test_ready_rows_exist(self):
        for line in self.text.splitlines():
            if re.search(r"\|\s*ready\s*\|\s*$", line):
                for _label, target in LINK.findall(line):
                    self.assertTrue(os.path.isfile(os.path.join(DOCS, target)), target)

    def test_names_every_page(self):
        targets = {t for _l, t in LINK.findall(self.text)}
        for page in INDEX_PAGES:
            self.assertIn(page + ".md", targets)

    def test_every_doc_in_folder_is_indexed(self):
        targets = {t for _l, t in LINK.findall(self.text)}
        for name in os.listdir(DOCS):
            if name.endswith(".md") and name != "README.md":
                self.assertIn(name, targets, "%s is in docs/lpc but not in the index" % name)


class QuickStarts(unittest.TestCase):
    def test_no_em_dash_anywhere_in_docs_lpc(self):
        for name in sorted(os.listdir(DOCS)):
            if name.endswith(".md"):
                text = read(os.path.join(DOCS, name))
                self.assertNotIn("\u2014", text, name)
                self.assertNotIn("&mdash;", text, name)

    def test_sections_and_commands(self):
        for name in QUICKSTARTS:
            text = read(os.path.join(DOCS, name))
            code = code_lines(text)
            for heading in ("Install", "First run in a folder", "Sign in", "First gen", "Stop", "Uninstall"):
                self.assertRegex(text, r"(?m)^## \d\. " + re.escape(heading), "%s: %s" % (name, heading))
            for cmd in ("lpc .", "lpc login", "lpc stop", "pipx install logicpacks", "uv tool install logicpacks"):
                self.assertIn(cmd, code, "%s: %s" % (name, cmd))
            self.assertTrue(any(c.startswith('lpc gen image "') for c in code), name)

    def test_under_one_page(self):
        for name in QUICKSTARTS:
            text = read(os.path.join(DOCS, name))
            self.assertLess(len(text.split()), 500, name)
            self.assertLess(len(text.splitlines()), 110, name)

    def test_one_install_line_each(self):
        for name, (install, uninstall) in EXPECTED.items():
            code = code_lines(read(os.path.join(DOCS, name)))
            self.assertEqual([c for c in code if c == install], [install], name)
            self.assertIn(uninstall, code, name)

    def test_windows_mentions_winget_and_scoop(self):
        text = read(os.path.join(DOCS, "quickstart-windows.md"))
        self.assertIn("winget", text)
        self.assertIn("scoop", text)

    def test_linux_covers_distros(self):
        text = read(os.path.join(DOCS, "quickstart-linux.md"))
        for word in ("Ubuntu", "Debian", "Fedora", "Arch", "apt", "dnf", "pacman"):
            self.assertIn(word, text)

    def test_local_links_in_quickstarts_resolve_or_are_indexed(self):
        index = read(os.path.join(DOCS, "README.md"))
        for name in QUICKSTARTS:
            for _label, target in LINK.findall(read(os.path.join(DOCS, name))):
                if re.match(r"[a-z]+:", target):
                    continue
                if not os.path.isfile(os.path.join(DOCS, target)):
                    self.assertIn("(%s)" % target, index, "%s links %s, not in the index" % (name, target))


class InstallLinesMatchInstallers(unittest.TestCase):
    """When M9's lpc installers are in install/, the documented lines must be the ones their headers show."""

    def test_sh_lines(self):
        text = lpc_installer("install.sh")
        if text is None:
            self.skipTest("install/install.sh is not the lpc installer yet (M9)")
        self.assertIn(SH_INSTALL, text)
        self.assertIn(SH_UNINSTALL, text)

    def test_ps1_lines(self):
        text = lpc_installer("install.ps1")
        if text is None:
            self.skipTest("install/install.ps1 is not the lpc installer yet (M9)")
        self.assertIn(PS_INSTALL, text)
        self.assertIn(PS_UNINSTALL, text)

    def test_sh_help_runs(self):
        """End to end: the real installer's --help prints the documented usage (runs nothing else)."""
        if lpc_installer("install.sh") is None:
            self.skipTest("install/install.sh is not the lpc installer yet (M9)")
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no sh")
        out = subprocess.run([sh, os.path.join(INSTALL, "install.sh"), "--help"], capture_output=True, text=True,
                             timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(SH_INSTALL, out.stdout)


if __name__ == "__main__":
    unittest.main()
