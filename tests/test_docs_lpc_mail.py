"""docs/lpc/mail.md against the real `lpc mail`: its --help, its SPEC, the lpmail sources, and the real command.

  * every subcommand and flag `lpc mail --help` prints is on the page; every SPEC subcommand JSON shape is there;
  * the page's exit table has every code lpc mail and lpmail's CLI can return, with lpc's numbers (lp/lpc/out.py);
  * presets (servers and ports), the agent's tool names, the dry-run window and attachment numbering match the lpmail
    sources (deployd/m-init/lpmail/src);
  * end to end, the real router (`python -m lp.lpc.main`, throwaway HOME and LP_HOME, LogicPacks API off) answers with
    the exit codes and JSON the page documents: --help, the no-terminal send rule, usage errors, no lpmail binary;
  * with LPMAIL_BIN set to a real lpmail binary, also: accounts/presets/tools/drafts, no account (6), an unreachable mail
    server (12, nothing saved), remove without --yes (5), OAuth without a client (9), the page open with the JSON
    fields the page lists, and a second open that reuses the server. It never talks to a real mail provider.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
SRC = os.path.join(ROOT, "deployd", "m-init", "lpmail", "src")
sys.path.insert(0, ROOT)

from lp.lpc import cmd_mail  # noqa: E402
from lp.lpc import out as OUT  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


PAGE = read(os.path.join(DOCS, "mail.md"))


def section(text, heading):
    m = re.search(r"^%s\s*$" % re.escape(heading), text, re.M)
    if not m:
        return ""
    nxt = re.search(r"^## ", text[m.end():], re.M)
    return text[m.end():m.end() + nxt.start()] if nxt else text[m.end():]


def exit_table(text=PAGE):
    rows = {}
    for line in section(text, "## Exit codes").splitlines():
        m = re.match(r"^\|\s*(\d+)\s*\|\s*([a-z_]+)\s*\|", line.strip())
        if m:
            rows[int(m.group(1))] = m.group(2)
    return rows


def src(name):
    path = os.path.join(SRC, name)
    return read(path) if os.path.isfile(path) else None


class Env:
    """A throwaway HOME for the real lpc, LogicPacks API off, no browser, no binaries unless LPMAIL_BIN is given."""

    def __init__(self, lpmail=None):
        self.tmp = tempfile.mkdtemp(prefix="lpcdocs-mail-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        keep = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")
        self.env = {k: v for k, v in os.environ.items() if k in keep}
        self.env.update(HOME=self.home, USERPROFILE=self.home, LP_HOME=os.path.join(self.home, ".logicpacks"),
                        PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1", LPC_API_OFF="1", LPC_NO_BROWSER="1",
                        LP_MASTER_BACKEND="file", LPC_BIN_DIR=os.path.join(self.tmp, "no-bins"),
                        LPC_MANIFEST_URL=os.path.join(self.tmp, "no-such-manifest.json"))
        os.makedirs(self.env["LPC_BIN_DIR"])
        if lpmail:   # the page is started through lpc's server registry, which looks in LPC_BIN_DIR (as the M16 e2e sets it)
            self.env.update(LPMAIL_BIN=lpmail, LPC_BIN_DIR=os.path.dirname(lpmail))

    def run(self, *argv, stdin=None, env=None):
        e = dict(self.env, **(env or {}))
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(argv), cwd=self.tmp, env=e, capture_output=True,
                           timeout=120, input=stdin if stdin is not None else b"")
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def json(self, *argv, stdin=None, env=None):
        rc, so, se = self.run(*(list(argv) + ["--json"]), stdin=stdin, env=env)
        lines = [x for x in so.splitlines() if x.strip()]
        if len(lines) != 1:
            raise AssertionError("lpc %s --json printed %d lines: %r %r" % (" ".join(argv), len(lines), so[-400:], se[-400:]))
        d = json.loads(lines[0])
        assert d.get("command") == "mail" and d.get("exit_code") == rc, d
        return rc, d

    def close(self):
        if os.path.basename(self.tmp).startswith("lpcdocs-mail-") and os.path.dirname(self.tmp) == tempfile.gettempdir().rstrip(os.sep):
            shutil.rmtree(self.tmp, ignore_errors=True)


class PageMatchesHelpAndSpec(unittest.TestCase):
    def test_every_subcommand_and_flag_of_the_help_is_on_the_page(self):
        help_text = cmd_mail.__doc__
        subs = set(re.findall(r"lpc mail ([a-z]+)", help_text)) | set(re.findall(r"\|\s*([a-z]+)", help_text))
        subs -= {"tls", "starttls", "none", "gmail", "outlook", "icloud", "fastmail", "zoho", "yahoo", "custom", "microsoft"}
        self.assertGreaterEqual(len(subs), 12, subs)
        for sub in sorted(subs):
            with self.subTest(sub=sub):
                self.assertIn("lpc mail %s" % sub, PAGE)
        for flag in sorted(set(re.findall(r"--[a-z][a-z-]+", help_text + read(cmd_mail.__file__)))):
            if flag in ("--help", "--after-prompt", "--reply-to-uid", "--forward-uid", "--n", "--uid", "--id", "--provider",
                        "--port", "--root", "--state", "--host", "--label", "--ttl", "--json", "--no-open",
                        "--agent", "--path", "--all", "--allow-secret"):
                continue          # lpmail's own argv (lpc passes them: draft --agent, pick --path), the global flags the
                                  # page names up top, or `remove --all` (refused as a typo'd option, named in a comment)
            with self.subTest(flag=flag):
                self.assertIn(flag, PAGE, "mail.md does not name %s" % flag)

    def test_spec_subcommands_and_json_shapes(self):
        for sub, what in cmd_mail.SPEC["subcommands"].items():
            self.assertIn("lpc mail %s" % sub, PAGE)
        json_part = section(PAGE, "## JSON output")
        for field in cmd_mail.SPEC["json"]:
            self.assertIn("`%s`" % field, json_part)
        for key, shape in cmd_mail.SPEC["subcommand_json"].items():
            for word in re.findall(r"[a-z_]+", shape):
                with self.subTest(sub=key, field=word):
                    self.assertIn(word, json_part, "mail.md's JSON part lacks %s (%s)" % (word, key))

    def test_search_shape_has_no_pages(self):
        """search answers folder/query/total/items/source (no page, pages); --local has no total."""
        json_part = section(PAGE, "## JSON output")
        row = [l for l in json_part.splitlines() if l.startswith("| `search` |")][0]
        self.assertNotIn("pages", row)
        for f in ("folder", "query", "total", "items", "source"):
            self.assertIn(f, row)
        local = [l for l in json_part.splitlines() if l.startswith("| `search --local` |")][0]
        self.assertIn("no `total`", local)
        self.assertNotIn("pages", cmd_mail.SPEC["subcommand_json"]["search"])
        self.assertIn("newest 50", PAGE)
        self.assertIn("newest 100", PAGE)

    def test_exit_table_covers_spec_and_lpmail_with_lpcs_numbers(self):
        rows = exit_table()
        for code, name in rows.items():
            self.assertEqual(OUT.NAME.get(code), name, "row %d says %s; lp/lpc/out.py says %s" % (code, name, OUT.NAME.get(code)))
        for name in cmd_mail.SPEC["exits"]:
            self.assertIn(OUT.CODE[name], rows, "SPEC exit %s is not in mail.md's table" % name)
        cli = src("cli.rs")
        if cli:
            for code, name in re.findall(r"(\d+) => \"([a-z_]+)\"", cli):
                self.assertEqual(OUT.CODE[name], int(code), "lpmail maps %s to %s" % (name, code))
                self.assertIn(int(code), rows, "lpmail can exit %s (%s); mail.md does not say" % (code, name))
        self.assertEqual(sorted(rows), sorted(set(rows)))
        self.assertLessEqual(set(rows), {0, 1} | {OUT.CODE[n] for n in cmd_mail.SPEC["exits"]} | {OUT.CODE["timeout"]})

    def test_presets_match_lpmail(self):
        code = src("oauth.rs")
        if not code:
            self.skipTest("no lpmail sources in this tree")
        found = re.findall(r'id: "([a-z]+)",\s*name: "[^"]*",\s*imap: \("([^"]+)", (\d+), "([a-z]+)"\),\s*smtp: \("([^"]+)", (\d+), "([a-z]+)"\)', code)
        self.assertEqual(len(found), 6, found)
        for pid, ih, ip, isec, sh, sp, ssec in found:
            with self.subTest(preset=pid):
                row = "| `%s` | %s:%s %s | %s:%s %s |" % (pid, ih, ip, isec, sh, sp, ssec)
                self.assertIn(row, PAGE)
        self.assertIn("`custom`", PAGE)

    def test_agent_tools_dry_run_window_and_attachment_numbers(self):
        agent, store, mail = src("agent.rs"), src("store.rs"), src("mail.rs")
        if not agent:
            self.skipTest("no lpmail sources in this tree")
        tools = set(re.findall(r'"name": "(mail_[a-z_]+)"', agent))
        self.assertEqual(set(re.findall(r"`(mail_[a-z_]+)`", PAGE)), tools)
        self.assertNotIn("mail_send", tools, "the agent must have no send tool (the page says so)")
        self.assertIn("now + 1800", store)
        self.assertIn("within 30 minutes of the dry run", PAGE)
        self.assertIn('"n": n', mail)
        self.assertIn(".enumerate()", mail)
        self.assertIn("Attachments count from 0", PAGE)
        self.assertNotRegex(PAGE, r"attachment 1 of")
        self.assertIn("Send this to %d recipient(s)?", read(cmd_mail.__file__))
        self.assertIn("Send this to N recipient(s)?", PAGE)

    def test_no_internal_numbers_or_secrets(self):
        self.assertEqual(banned_words.found(PAGE), [])
        for bad in (r"\b\d+(\.\d+)? ?MB\b", r"\bVPS\b", r"\$\d", r"GreenMail", r"sk-[A-Za-z0-9]{10,}", r"#token=[A-Za-z0-9_-]{8,}"):
            self.assertNotRegex(PAGE, bad)


class RealRouter(unittest.TestCase):
    """The real lpc, offline; no lpmail binary needed."""

    @classmethod
    def setUpClass(cls):
        cls.e = Env()

    @classmethod
    def tearDownClass(cls):
        cls.e.close()

    def documented(self, rc):
        self.assertIn(rc, exit_table(), "lpc mail exited %d: not in mail.md's exit table" % rc)

    def test_help_is_the_synopsis_source(self):
        rc, so, _ = self.e.run("mail", "--help")
        self.assertEqual(rc, 0)
        self.assertIn("lpc mail send --to A", so)
        self.assertIn("lpc mail --help", PAGE)

    def test_send_without_a_terminal_needs_the_dry_run(self):
        rc, d = self.e.json("mail", "send", "--to", "a@example.com", "--subject", "x", "--text", "y")
        self.assertEqual((rc, d["error"]["code"]), (5, "needs_confirm"))
        self.assertIn("--dry-run", d["error"]["hint"])
        self.assertIn(d["error"]["message"], PAGE, "the page quotes the real error")
        self.documented(rc)

    def test_usage_errors_exit_2(self):
        for argv in (["read", "abc"], ["bogus"], ["send", "--reply-to", "x"], ["search"], ["save", "1"]):
            with self.subTest(argv=argv):
                rc, d = self.e.json("mail", *argv)
                self.assertEqual((rc, d["error"]["code"]), (2, "usage"))

    def test_no_lpmail_binary_is_9_with_lpc_update(self):
        rc, d = self.e.json("mail", "ls")                      # no binaries, no manifest: cannot fetch lpmail
        self.assertEqual((rc, d["error"]["code"]), (9, "missing_dependency"), d)
        self.assertEqual(d["error"].get("hint"), "lpc update")
        rc, d = self.e.json("mail", "accounts", env={"LPMAIL_BIN": os.path.join(self.e.tmp, "no-lpmail")})
        self.assertEqual((rc, d["error"]["code"]), (9, "missing_dependency"))
        self.assertIn("`lpc update`", section(PAGE, "## Offline"))


LPMAIL = os.environ.get("LPMAIL_BIN")


@unittest.skipUnless(LPMAIL and os.path.isfile(LPMAIL), "set LPMAIL_BIN to a real lpmail binary for these")
class RealLpmail(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.e = Env(lpmail=os.path.abspath(LPMAIL))

    @classmethod
    def tearDownClass(cls):
        cls.e.run("stop", "--all")
        cls.e.close()

    def test_lists_work_offline(self):
        rc, d = self.e.json("mail", "accounts")
        self.assertEqual((rc, d["accounts"]), (0, []))
        rc, d = self.e.json("mail", "drafts")
        self.assertEqual((rc, d["drafts"]), (0, []))
        rc, d = self.e.json("mail", "presets")
        for p in d["presets"]:
            self.assertIn("| `%s` | %s:%d %s | %s:%d %s |" % (p["id"], p["imap"]["host"], p["imap"]["port"], p["imap"]["security"],
                                                             p["smtp"]["host"], p["smtp"]["port"], p["smtp"]["security"]), PAGE)
            self.assertLessEqual({"id", "name", "imap", "smtp", "help", "oauth", "oauth_ready"}, set(p))
        rc, d = self.e.json("mail", "tools")
        self.assertEqual({t["name"] for t in d["tools"]}, set(re.findall(r"`(mail_[a-z_]+)`", PAGE)))

    def test_no_account_is_6(self):
        for argv in (["ls"], ["folders"], ["send", "--to", "a@example.com", "--subject", "x", "--text", "y", "--dry-run"],
                     ["send", "--to", "a@example.com", "--subject", "x", "--text", "y", "--yes"]):
            with self.subTest(argv=argv):
                rc, d = self.e.json("mail", *argv)
                self.assertEqual((rc, d["error"]["code"]), (6, "not_found"), d)

    def test_unreachable_server_is_12_and_saves_nothing(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                              # a port nothing listens on
        rc, d = self.e.json("mail", "add", "--email", "docs@test.lp", "--password-stdin", "--imap", "127.0.0.1:%d:none" % port,
                            "--smtp", "127.0.0.1:%d:none" % port, stdin=b"not-a-real-password\n")
        self.assertEqual((rc, d["error"]["code"]), (12, "network"), d)
        self.assertNotIn("not-a-real-password", json.dumps(d))
        self.assertEqual(self.e.json("mail", "accounts")[1]["accounts"], [])

    def test_confirms_and_oauth(self):
        rc, d = self.e.json("mail", "remove", "nobody@test.lp")
        self.assertEqual(rc, 5)
        rc, d = self.e.json("mail", "remove", "nobody@test.lp", "--yes")
        self.assertEqual(rc, 6)
        rc, d = self.e.json("mail", "add", "--email", "docs@test.lp")
        self.assertEqual(rc, 5)
        self.assertIn("--password-stdin", d["error"]["hint"])
        env = {"LPMAIL_GOOGLE_CLIENT_ID": "", "LPMAIL_MS_CLIENT_ID": ""}
        rc, d = self.e.json("mail", "add", "--oauth", "google", "--email", "docs@test.lp", env=env)
        self.assertEqual((rc, d["error"]["code"]), (9, "missing_dependency"))
        for name in re.findall(r"LPMAIL_[A-Z_]+", d["error"]["message"]):
            self.assertIn("`%s`" % name, PAGE)
        rc, d = self.e.json("mail", "add", "--oauth", "yahoo")
        self.assertEqual(rc, 2)

    def test_the_page_opens_and_is_reused(self):
        rc, d = self.e.json("mail", "--no-open")
        self.assertEqual(rc, 0, d)
        for field in cmd_mail.SPEC["json"]:
            self.assertIn(field, d)
            self.assertIn("`%s`" % field, PAGE)
        self.assertRegex(d["url"], r"^http://127\.0\.0\.1:%d/pair#token=" % d["port"])
        self.assertIs(d["reused"], False)
        self.assertIs(d["opened"], False)
        rc, d2 = self.e.json("mail", ".", "--no-open")
        self.assertEqual((rc, d2["reused"], d2["port"]), (0, True, d["port"]))
        import urllib.error
        import urllib.request
        with urllib.request.urlopen(d["url"].split("#")[0], timeout=30) as r:
            self.assertEqual(r.status, 200, "the pair page of the one-time link loads")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen("http://127.0.0.1:%d/api/state" % d["port"], timeout=30)
        self.assertEqual(cm.exception.code, 401, "the mail API needs the browser signed in through the link")


if __name__ == "__main__":
    unittest.main()
