"""docs/lpc/ pages for the core lpc commands (hub, code, creative, stop, update, doctor, version): each page exists, has the
required sections, no em-dash, and every option it marks as built shows up in that command's help (lpc --help, the
command module's own help text, or `lpc <cmd> --help` when that answers). When lp.lpc is importable the pages are also
checked against the real command: exit codes for unknown options, doctor's JSON fields, version output.

The command runs happen in a child python with a throwaway LP_HOME, LPC_API_OFF=1, LPC_NO_BROWSER=1 and an empty
LPC_BIN_DIR, so nothing can start a server, open a browser or reach the network.

LPC_DOCS_SRC=/path/to/a/tree checks the pages against the lp/lpc of another checkout (read-only)."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
PAGES = {   # page -> (command words after `lpc`, module lp.lpc.cmd_<name> or None)
    "hub": ([], "hub"),
    "code": (["code"], "code"),
    "creative": (["creative"], "creative"),
    "stop": (["stop"], "stop"),
    "update": (["update"], "update"),
    "doctor": (["doctor"], "doctor"),
    "version": (["version"], None),
}
SECTIONS = ("## Synopsis", "## Options", "## Examples", "### Mac and Linux", "### Windows (PowerShell)",
            "## JSON output", "## Exit codes", "## Offline", "## Related")
DASHES = ("\u2014", "\u2013")       # em-dash and en-dash
GLOBAL = ("--json", "--yes", "-y", "--no-input", "--no-open")   # lp/lpc/out.py GLOBAL_FLAGS: every command, any position
OPT_ROW = re.compile(r"^\|\s*`(--[a-z][a-z0-9-]*|-[A-Za-z])(?:\s[^`]*)?`\s*\|")


def read(page):
    with open(os.path.join(DOCS, page + ".md"), encoding="utf-8") as f:
        return f.read()


def section(text, heading):
    start = text.index(heading + "\n") + len(heading) + 1
    nxt = re.search(r"^## ", text[start:], re.M)
    return text[start:start + nxt.start()] if nxt else text[start:]


def options(text):
    """[(option, built)] from the Options table: a row whose status cell says planned is not built yet."""
    out = []
    for line in section(text, "## Options").splitlines():
        m = OPT_ROW.match(line.strip())
        if m:
            out.append((m.group(1), "planned" not in line.split("|")[-2].lower()))
    return out


def src_root():
    return os.environ.get("LPC_DOCS_SRC") or ROOT


_RUNNER = r"""
import contextlib, io, json, sys
from lp.lpc import main as M
argv = json.loads(sys.argv[1])
out, err = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    try:
        rc = M.main(argv)
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
print(json.dumps({"rc": rc, "out": out.getvalue(), "err": err.getvalue()}))
"""

_DOC = r"""
import importlib, sys
print(importlib.import_module(sys.argv[1]).__doc__ or "")
"""


class Env:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="lpcdocs-")
        self.home = os.path.join(self.tmp, "home")
        self.bins = os.path.join(self.tmp, "bin")
        os.makedirs(self.home)
        os.makedirs(self.bins)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_HOME", "LOGICPACKS_API_KEY"))}
        env.update(PYTHONPATH=src_root(), PYTHONDONTWRITEBYTECODE="1", LP_HOME=self.home, LPC_API_OFF="1",
                   LPC_NO_BROWSER="1", LPC_BIN_DIR=self.bins,
                   LPC_MANIFEST_URL=os.path.join(self.tmp, "no-such-manifest.json"))
        self.env = env

    def py(self, code, *args):
        r = subprocess.run([sys.executable, "-c", code] + list(args), cwd=self.tmp, env=self.env,
                           capture_output=True, timeout=60)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def lpc(self, *argv):
        rc, out, err = self.py(_RUNNER, json.dumps(list(argv)))
        if rc != 0:
            raise AssertionError("lpc runner failed: %s" % err[-2000:])
        return json.loads(out.strip().splitlines()[-1])

    def close(self):
        if self.tmp.startswith(tempfile.gettempdir()) and os.path.basename(self.tmp).startswith("lpcdocs-"):
            shutil.rmtree(self.tmp, ignore_errors=True)


class PagesTest(unittest.TestCase):
    def test_every_page_exists_with_sections(self):
        for page in PAGES:
            with self.subTest(page=page):
                self.assertTrue(os.path.isfile(os.path.join(DOCS, page + ".md")), page)
                text = read(page)
                self.assertTrue(text.startswith("# lpc"), "%s: title must start with '# lpc'" % page)
                purpose = text.split("\n\n", 2)[1].strip()
                self.assertTrue(purpose and "\n" not in purpose, "%s: one-line purpose under the title" % page)
                pos = -1
                for h in SECTIONS:
                    self.assertIn(h + "\n", text, "%s: missing section %s" % (page, h))
                    self.assertGreater(text.index(h + "\n"), pos, "%s: section %s out of order" % (page, h))
                    pos = text.index(h + "\n")
                self.assertTrue(options(text), "%s: the Options table lists no option" % page)
                self.assertRegex(section(text, "## Exit codes"), r"\|\s*0\s*\|", "%s: exit code 0 missing" % page)
                self.assertIn("```powershell", section(text, "## Examples"), page)

    def test_no_dashes_and_no_internal_text(self):
        for page in PAGES:
            with self.subTest(page=page):
                text = read(page)
                for d in DASHES:
                    self.assertNotIn(d, text, "%s: has a %r" % (page, d))
                low = text.lower()
                for word in ("vps", "funder", "rtx", "lpd"):   # deny-ok (banned-word list)
                    self.assertNotIn(word, low, "%s: public text must not mention %r" % (page, word))
                self.assertEqual(banned_words.found(text), [], "%s: public text must not mention these" % page)

    def test_json_documented_on_every_page(self):
        for page in PAGES:
            with self.subTest(page=page):
                self.assertIn("--json", dict(options(read(page))), "%s: --json row (built or planned) missing" % page)

    def test_related_links_resolve(self):
        for page in PAGES:
            with self.subTest(page=page):
                links = re.findall(r"\]\(([^)#]+\.md)\)", read(page))
                self.assertTrue(links, page)
                for link in links:
                    self.assertTrue(os.path.isfile(os.path.join(DOCS, link)), "%s links to missing %s" % (page, link))


class AgainstCommandTest(unittest.TestCase):
    """The pages against the real lp.lpc (skipped when this tree has no lp.lpc)."""

    @classmethod
    def setUpClass(cls):
        cls.env = Env()
        rc, _, err = cls.env.py("import lp.lpc.main")
        if rc != 0:
            cls.env.close()
            raise unittest.SkipTest("lp.lpc is not importable from %s" % src_root())

    @classmethod
    def tearDownClass(cls):
        cls.env.close()

    def help_text(self, page):
        """The help of this command only. The top-level `lpc --help` counts only for the hub page (it is the hub's help);
        the folder commands share lp.lpc.folder's parser, so its docstring counts for hub and code."""
        words, mod = PAGES[page]
        parts = []
        if page == "hub":
            parts.append(self.env.lpc("--help")["out"])
        mods = (["lp.lpc.cmd_" + mod] if mod else []) + (["lp.lpc.folder"] if page in ("hub", "code") else [])
        for m in mods:
            rc, out, err = self.env.py(_DOC, m)
            self.assertEqual(rc, 0, err[-1000:])
            parts.append(out)
        if words:
            r = self.env.lpc(*(words + ["--help"]))
            if r["rc"] == 0:
                parts.append(r["out"] + r["err"])
        return "\n".join(parts)

    def test_built_options_are_in_help(self):
        top = self.env.lpc("--help")["out"]
        for page in PAGES:
            with self.subTest(page=page):
                text = self.help_text(page)
                for opt, built in options(read(page)):
                    if not built:
                        continue
                    if opt in GLOBAL:          # a global flag: the router's own help names it for every command
                        self.assertIn(opt, top + " -y", "%s documents global %s but lpc --help does not list it" % (page, opt))
                        continue
                    if page == "version":      # top-level flags: check they work, `lpc --help` does not list them
                        r = self.env.lpc(opt)
                        self.assertEqual(r["rc"], 0, opt)
                        self.assertTrue(r["out"].startswith("lpc "), r)
                        continue
                    self.assertRegex(text, r"(?<![\w-])%s(?![\w-])" % re.escape(opt),
                                     "%s documents %s as built but the help does not show it" % (page, opt))

    def test_built_options_accepted_planned_rejected(self):
        """What the page marks built is accepted by the real command (exit code is not 2); what it marks planned is still
        an unknown option (exit code 2). Catches a page that wrongly marks `--json` built (or keeps it planned once built).
        Nothing can start: LPC_BIN_DIR is empty and the manifest is a missing file."""
        values = {"--kind": "code", "--version": "0.0.0", "--port": "0"}
        for page in ("hub", "code", "stop", "update", "doctor", "creative"):
            for opt, built in options(read(page)):
                with self.subTest(page=page, opt=opt):
                    words = PAGES[page][0] or ["."]          # the hub's options follow its folder: `lpc . --kind code`
                    argv = words + [opt] + ([values[opt]] if opt in values else [])
                    r = self.env.lpc(*argv)
                    if built:
                        self.assertNotEqual(r["rc"], 2, "%s marks %s built but lpc rejects it: %r" % (page, opt, r))
                    else:
                        self.assertEqual(r["rc"], 2, "%s marks %s planned but lpc accepts it: %r" % (page, opt, r))

    def test_missing_folder_exit_codes(self):
        missing = os.path.join(self.env.tmp, "no-such-folder")
        r = self.env.lpc(missing)
        self.assertEqual(r["rc"], 2, r)
        self.assertIn("no command or folder", r["err"])
        r = self.env.lpc("--json", missing)             # the router: a typo or a missing folder, both usage
        self.assertEqual(r["rc"], 2, r)
        d = json.loads(r["out"].strip().splitlines()[-1])
        self.assertEqual((d["ok"], d["error"]["code"], d["exit_code"], d["command"]), (False, "usage", 2, "lpc"))
        for argv in ((["code", missing, "--json"]), (["hub", missing, "--json"])):
            with self.subTest(argv=argv):
                r = self.env.lpc(*argv)
                self.assertEqual(r["rc"], 6, r)
                d = json.loads(r["out"].strip().splitlines()[-1])
                self.assertEqual((d["ok"], d["error"]["code"], d["exit_code"]), (False, "not_found", 6))
                self.assertIn("no such folder", d["error"]["message"])
        hub = section(read("hub"), "## Exit codes")
        self.assertIn("`lpc /nope` exits 2", hub)
        self.assertRegex(hub, r"\|\s*6\s*\|")
        code = section(read("code"), "## Exit codes")
        self.assertIn("no such folder", code)
        self.assertRegex(code, r"\|\s*6\s*\|")

    def test_hub_unknown_option_after_folder(self):
        r = self.env.lpc(".", "--bogus")
        self.assertEqual(r["rc"], 2, r)
        self.assertIn("unknown option --bogus", r["err"])

    def test_unknown_option_exit_code_2(self):
        for page in ("hub", "code", "stop", "update"):
            with self.subTest(page=page):
                self.assertRegex(section(read(page), "## Exit codes"), r"\|\s*2\s*\|")
                r = self.env.lpc(*(PAGES[page][0] + ["--no-such-option"]))
                self.assertEqual(r["rc"], 2, r)

    def test_version_output(self):
        r = self.env.lpc("version")
        self.assertEqual(r["rc"], 0)
        self.assertRegex(r["out"].strip(), r"^lpc \S+ \(binaries \S+\)$")
        self.assertEqual(self.env.lpc("--version")["out"], r["out"])
        self.assertEqual(self.env.lpc("-V")["out"], r["out"])

    def test_doctor_json_fields_match_page(self):
        r = self.env.lpc("doctor", "--json")
        self.assertEqual(r["rc"], 0, r)
        top = json.loads(r["out"])
        self.assertEqual((top["ok"], top["command"], top["exit_code"]), (True, "doctor", 0))
        rows = top["checks"]
        self.assertIsInstance(rows, list)
        doc = section(read("doctor"), "## JSON output")
        documented = set(re.findall(r"^- `(\w+)`:", doc, re.M))
        self.assertEqual(documented, {"group", "name", "ok", "detail"})
        groups = set()
        for row in rows:
            self.assertEqual(set(row), documented)
            groups.add(row["group"])
        for g in groups:
            self.assertIn("`%s`" % g, doc, "doctor group %r not documented" % g)
        api = [x for x in rows if x["group"] == "logicpacks" and x["name"] == "api"][0]
        self.assertFalse(api["ok"])
        self.assertIn("not answering: own keys and local models only", api["detail"])
        self.assertIn("not answering: own keys and local models only", read("doctor"))
        self.assertNotRegex(r["out"], r"sk-[A-Za-z0-9]{8}")

    def test_stop_with_nothing_running(self):
        r = self.env.lpc("stop", "--all")
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual(r["out"].strip(), "nothing running")
        self.assertIn("`nothing running`", read("stop"))
        r = self.env.lpc("stop")
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual(r["out"].strip(), "nothing running for this folder")
        self.assertIn("`nothing running for this folder`", read("stop"))
        r = self.env.lpc("stop", "--kind")          # no value: a usage error
        self.assertEqual(r["rc"], 2, r)
        self.assertIn("`--kind` with no value is a usage error", read("stop"))
        r = self.env.lpc("stop", "--all", "--json")
        self.assertEqual(r["rc"], 0, r)
        d = json.loads(r["out"])
        self.assertEqual((d["ok"], d["stopped"], d["command"]), (True, [], "stop"))
        for f in ("kind", "folder", "pid", "port"):
            self.assertIn("- `%s`:" % f, section(read("stop"), "## JSON output"))

    def test_update_offline_exit_1(self):
        env = self.env.env
        saved = env.pop("LPC_BIN_DIR")
        try:
            r = self.env.lpc("update")      # the manifest is a missing file: what an offline update sees
        finally:
            env["LPC_BIN_DIR"] = saved
        self.assertEqual(r["rc"], 1, r)
        self.assertIn("cannot read the binaries manifest", r["err"])
        self.assertIn("manifest could not be read", read("update"))
        self.assertEqual(self.env.lpc("update", "--version")["rc"], 2)
        page = read("update")
        self.assertIn("running servers keep their binary until `lpc stop`", page)
        self.assertIn("has nothing for this computer", page)
        self.assertIn("`lpc update --version 0.1.0 --json` prints JSON too", page)
        r = self.env.lpc("update", "--version", "0.1.0", "--json")
        self.assertEqual(r["rc"], 1, r)
        d = json.loads(r["out"])
        self.assertEqual((d["ok"], d["error"]["code"], d["command"]), (False, "error", "update"))

    def test_code_json_fields_on_failure(self):
        r = self.env.lpc("code", self.env.tmp, "--json", "--no-open")   # empty LPC_BIN_DIR: cannot start
        self.assertEqual(r["rc"], 9, r)
        d = json.loads(r["out"])
        self.assertEqual((d["ok"], d["error"]["code"], d["exit_code"], d["command"]), (False, "missing_dependency", 9, "code"))
        self.assertRegex(section(read("code"), "## Exit codes"), r"\|\s*9\s*\|\s*`missing_dependency`")
        doc = section(read("code"), "## JSON output")
        for f in ("ok", "kind", "folder", "url", "port", "pid", "reused", "ms", "opened"):
            self.assertIn("- `%s`:" % f, doc)

    def test_creative_matches_page(self):
        """Creative Studio is built: no m70 on this computer is exit 9 as the page says; --status/--stop answer 0 with
        the documented fields; every option the page marks built is accepted."""
        page = read("creative")
        self.assertNotIn("planned", page.lower())
        r = self.env.lpc("creative", "--json")
        self.assertEqual(r["rc"], 9, r)
        self.assertEqual(json.loads(r["out"])["error"]["code"], "missing_dependency")
        self.assertRegex(section(page, "## Exit codes"), r"\|\s*9\s*\|")
        r = self.env.lpc("creative", self.env.tmp, "--status", "--json")
        self.assertEqual(r["rc"], 0, r)
        d = json.loads(r["out"])
        for f in ("running", "url", "pid", "port", "dir", "version"):
            self.assertIn(f, d)
            self.assertIn("`%s`" % f, section(page, "## JSON output"))
        r = self.env.lpc("creative", self.env.tmp, "--stop", "--json")
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual(json.loads(r["out"])["stopped"], False)
        self.assertEqual(self.env.lpc("creative", "--bogus")["rc"], 2)
        self.assertEqual(self.env.lpc("creative", os.path.join(self.env.tmp, "nope"))["rc"], 6)
        from_spec = self.env.py("import json; from lp.lpc import cmd_creative as c; print(json.dumps(c.SPEC))")
        self.assertEqual(from_spec[0], 0, from_spec[2])
        for o in json.loads(from_spec[1])["options"]:
            self.assertIn("`%s`" % o["flag"], page)


if __name__ == "__main__":
    unittest.main()
