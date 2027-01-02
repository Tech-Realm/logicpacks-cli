"""docs/lpc/ pages for the ship commands (deploy, push, share, connect) and their index (docs/lpc/README.md).

Always checked: each page exists with the required headings, no em-dash or en-dash, no token-looking string (our own
patterns plus lp's secret scanner), links resolve, the exit-code tables use lpc's one table (lp/lpc/out.py EXIT: every
row's code and name match it), every JSON error example has lpc's error shape, the global flags a page lists are lpc's
global flags, and the agents section points at `lpc agent-help` and llms.txt.

Checked against the real command, run the way users and agents run it (`python -m lp.lpc.main <command> ...`, so out.py's
exit codes and JSON wrapping are in the loop), with a throwaway LP_HOME, no tokens, no gh, the Cloudflare and GitHub APIs
pointed at a closed local port and no browser: every built option is in `lpc <cmd> --help`, every exit name the command's
SPEC lists is in its page, and each run's exit code and error.code are a row of the page's table.

Where the command code comes from (first tree whose lp/lpc/cmd_<name>.py is real, i.e. has a SPEC, not the placeholder):
  1. this checkout (after the lead merges M6 connect/deploy/push and M7 share, this is the one used);
  2. LPC_DOCS_SRC, paths joined with os.pathsep (read-only);
  3. `git archive` of the milestone branch (lpc/connect, lpc/share, or origin/...) into a temp dir.
Only when none has it is the check skipped; LPC_DOCS_STRICT=1 turns that skip into a failure.
"""
import atexit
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
PAGES = ("deploy", "push", "share", "connect")
SECTIONS = ("## Synopsis", "## Options", "## Examples", "### Mac and Linux", "### Windows (PowerShell)",
            "## JSON output", "## Agents and scripts", "## Exit codes", "## Offline", "## Related")
EXTRA = {"deploy": ("### What it needs",), "push": ("### Private by default", "### What it needs"),
         "share": ("### Where the link comes from", "### Roles", "### The owner approves developers"),
         "connect": ("## Where tokens are kept", "## How to disconnect")}
DASHES = ("\u2014", "\u2013")
OPT_ROW = re.compile(r"^\|\s*`(--[a-z][a-z0-9-]*|-[A-Za-z])(?:\s[^`]*)?`\s*\|")
TOKEN_RX = [re.compile(p) for p in (
    r"gh[pousr]_[A-Za-z0-9]{16,}", r"github_pat_[A-Za-z0-9_]{16,}", r"\bsk-[A-Za-z0-9_-]{16,}", r"\bAKIA[0-9A-Z]{16}\b",
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", r"lp_sealed_[0-9a-f]{6,}", r"\blpk_[A-Za-z0-9]+\.[A-Za-z0-9]{6,}",
    r"xox[abprs]-[A-Za-z0-9-]{8,}", r"Bearer\s+[A-Za-z0-9._~+/-]{12,}", r"#t=[A-Za-z0-9_-]{8,}",
    r"(?<![A-Za-z0-9/._-])[A-Za-z0-9_+/-]{40,}(?![A-Za-z0-9/._-])", r"\b[0-9a-f]{32,}\b")]
SHARE_DOMAIN_HINTS = ("techrealm", "logicpacks.io")   # other domains: test_docs_lpc_core banned_words check
# which milestone branch holds each command until it is merged into lpc/main
BRANCH = {"connect": "lpc/connect", "deploy": "lpc/connect", "push": "lpc/connect", "share": "lpc/share"}


def read(page):
    with open(os.path.join(DOCS, page + ".md"), encoding="utf-8") as f:
        return f.read()


def section(text, heading):
    start = text.index(heading + "\n") + len(heading) + 1
    nxt = re.search(r"^## ", text[start:], re.M)
    return text[start:start + nxt.start()] if nxt else text[start:]


def options(text):
    """[(option, built, is_global)] from the Options table; a row whose status cell says planned is not built."""
    rows = []
    for line in section(text, "## Options").splitlines():
        m = OPT_ROW.match(line.strip())
        if m:
            cells = line.split("|")
            rows.append((m.group(1), "planned" not in cells[-2].lower(), cells[2].strip().startswith("global:")))
    return rows


def exit_rows(text):
    """[(code, name)] from the Exit codes table (| code | name | meaning |)."""
    return [(int(m.group(1)), m.group(2)) for m in
            re.finditer(r"^\|\s*(\d+)\s*\|\s*([a-z_]+)\s*\|", section(text, "## Exit codes"), re.M)]


def json_blocks(text):
    return re.findall(r"```json\n(.*?)```", text, re.S)


def token_hits(text):
    return [m.group(0)[:6] + "..." for rx in TOKEN_RX for m in rx.finditer(text)]


def lpc_out(tree=ROOT):
    """lp/lpc/out.py of a tree, loaded without importing the rest of lp."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_lpc_out_%d" % abs(hash(tree)), os.path.join(tree, "lp", "lpc", "out.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


OUT = lpc_out()

# ------------------------------------------------------------------ source trees
_TMP = tempfile.mkdtemp(prefix="lpc-docs-ship-")


@atexit.register
def _cleanup():
    if os.path.basename(_TMP).startswith("lpc-docs-ship-") and _TMP.startswith(tempfile.gettempdir()):
        shutil.rmtree(_TMP, ignore_errors=True)


def _real(tree, cmd):
    p = os.path.join(tree, "lp", "lpc", "cmd_%s.py" % cmd)
    if not os.path.isfile(p):
        return False
    with open(p, encoding="utf-8") as f:
        return "SPEC" in f.read()


_ARCH = {}


def _archive(ref):
    """`git archive <ref> lp` into a temp dir (read-only use of the repo); None when the ref is not there."""
    if ref in _ARCH:
        return _ARCH[ref]
    dest = None
    if shutil.which("git") and subprocess.run(["git", "-C", ROOT, "rev-parse", "-q", "--verify", ref + "^{commit}"],
                                              capture_output=True).returncode == 0:
        d = os.path.join(_TMP, "src-" + re.sub(r"[^A-Za-z0-9]", "-", ref))
        os.makedirs(d)
        a = subprocess.run(["git", "-C", ROOT, "archive", "--format=tar", ref, "lp"], capture_output=True)
        if a.returncode == 0 and subprocess.run(["tar", "-x", "-C", d], input=a.stdout, capture_output=True).returncode == 0:
            dest = d
    _ARCH[ref] = dest
    return dest


def tree_for(cmd):
    extra = [os.path.abspath(p) for p in (os.environ.get("LPC_DOCS_SRC") or "").split(os.pathsep) if p]
    for t in [ROOT] + extra:
        if _real(t, cmd):
            return t
    for ref in (BRANCH[cmd], "origin/" + BRANCH[cmd]):
        t = _archive(ref)
        if t and _real(t, cmd):
            return t
    return None


class Env:
    """A throwaway home for real command runs: no tokens from this shell, no gh, no LogicPacks API, no browser, and the
    Cloudflare and GitHub APIs on a closed local port, so nothing can reach a real account."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="run-", dir=_TMP)
        self.home = os.path.join(self.dir, "lphome")
        os.makedirs(self.home)
        bindir = os.path.join(self.dir, "bin")
        os.makedirs(bindir)
        git = shutil.which("git")
        path = [bindir]
        if git and sys.platform == "win32":
            # Windows finds programs by extension (PATHEXT): a link named plain `git` is invisible to lpc there, and
            # Git for Windows' git.exe only works from its own folder, so that folder goes on PATH (it holds no gh)
            path.append(os.path.dirname(git))
        elif git:
            os.symlink(git, os.path.join(bindir, "git"))
        drop = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "LPC_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
                "LPC_GITHUB_CLIENT_ID", "LP_API_KEY", "PYTHONPATH", "LPC_JSON", "LPC_YES", "LPC_NO_INPUT")
        self.env = {k: v for k, v in os.environ.items() if k not in drop}
        closed = "http://127.0.0.1:9"
        self.env.update(LP_HOME=self.home, HOME=self.dir, PATH=os.pathsep.join(path + ["/usr/bin", "/bin"]),
                        PYTHONDONTWRITEBYTECODE="1", LPC_API_OFF="1", LPC_NO_BROWSER="1", LPC_SHARE_NO_API="1",
                        LPC_CF_API=closed, LPC_GH_API=closed, LPC_GH_GIT=closed, LPC_GH_WEB=closed, LPC_SHARE_API=closed,
                        LPC_GH_BIN=os.path.join(bindir, "no-gh"), GH_CONFIG_DIR=os.path.join(self.dir, "gh"),
                        GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
                        GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")

    def lpc(self, tree, argv, extra_env=None):
        """`python -m lp.lpc.main ARGV` from `tree` -> (exit code, stdout, stderr)."""
        env = dict(self.env, PYTHONPATH=tree, **(extra_env or {}))
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(argv), env=env, cwd=self.dir, capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, timeout=120)
        return r.returncode, r.stdout, r.stderr

    def lpc_json(self, tree, argv, extra_env=None):
        rc, so, se = self.lpc(tree, list(argv) + ["--json"], extra_env)
        lines = [x for x in so.splitlines() if x.strip()]
        assert len(lines) == 1, "--json must print exactly one line, got %r (stderr %r)" % (so, se[-800:])
        obj = json.loads(lines[0])
        if obj.get("ok") is True and obj.get("command") == "share" and "exit_code" not in obj:
            # lpc share writes its success object at once (out.emit_now, the share may keep running), so it has no
            # exit_code; share.md says so and tells agents to read the process exit code
            assert rc == 0, (rc, obj)
            assert "has no\n`\"exit_code\"` field" in read("share"), "share.md must say share's success JSON has no exit_code"
        else:
            assert obj.get("exit_code") == rc, (rc, obj)
        return rc, obj


# ------------------------------------------------------------------ the pages
class Pages(unittest.TestCase):
    def test_pages_exist_with_headings(self):
        for p in PAGES:
            t = read(p)
            self.assertTrue(t.startswith("# lpc %s\n" % p), p)
            for h in SECTIONS + EXTRA[p]:
                self.assertIn("\n" + h + "\n", t, "%s.md lacks %r" % (p, h))
            pos = [t.index("\n" + h + "\n") for h in SECTIONS]
            self.assertEqual(pos, sorted(pos), "%s.md: shared sections out of order" % p)

    def test_no_dashes(self):
        for p in PAGES + ("README",):
            for n, line in enumerate(read(p).splitlines(), 1):
                for d in DASHES:
                    self.assertNotIn(d, line, "%s.md:%d has a long dash" % (p, n))

    def test_token_detector_is_not_blind(self):
        import random
        import string
        rnd = random.Random(7)
        fake = "gh" + "p_" + "".join(rnd.choice(string.ascii_letters + string.digits) for _ in range(36))
        self.assertTrue(token_hits("export GH=%s" % fake))
        self.assertTrue(token_hits("Authorization: Bear" + "er " + "a" * 8 + "Zx9" * 6))
        self.assertFalse(token_hits("lpc connect cloudflare --token-env MY_CF_TOKEN"))

    def test_no_token_looking_strings(self):
        for p in PAGES + ("README",):
            self.assertEqual(token_hits(read(p)), [], "%s.md has a token-looking string" % p)

    def test_lp_scanner_finds_nothing(self):
        sys.path.insert(0, ROOT)
        try:
            from lp import scan
        except Exception as e:      # pragma: no cover
            self.skipTest("lp.scan not importable: %s" % e)
        finally:
            sys.path.remove(ROOT)
        hits = scan.scan_paths([os.path.join(DOCS, p + ".md") for p in PAGES + ("README",)])
        self.assertEqual([(os.path.basename(h["path"]), h["line"], h["rule"]) for h in hits], [])

    def test_links_resolve_and_index_lists_pages(self):
        for p in PAGES + ("README",):
            t = read(p)
            for target in re.findall(r"\]\(([^)#\s]+\.md)\)", t):
                self.assertTrue(os.path.isfile(os.path.join(DOCS, target)), "%s.md links to missing %s" % (p, target))
            for anchor in re.findall(r"\]\(#([a-z0-9-]+)\)", t):
                heads = [re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", t, re.M)]
                self.assertIn(anchor, heads, "%s.md: #%s has no heading" % (p, anchor))
        idx = read("README")
        for p in PAGES:
            self.assertIn("](%s.md)" % p, idx)
            self.assertIn("](README.md)", read(p), "%s.md does not link back to the index" % p)

    def test_options_tables(self):
        globals_ = {f for f, _h in OUT.GLOBAL_FLAGS}
        for p in PAGES:
            opts = options(read(p))
            self.assertIn(("--json", True, True), opts, "%s: --json must be listed as a built global flag" % p)
            for opt, _built, is_global in opts:
                self.assertEqual(is_global, opt in globals_, "%s.md: %s global marking does not match out.py" % (p, opt))
            for line in section(read(p), "## Options").splitlines()[2:]:
                if line.startswith("|") and not line.startswith("|---"):
                    cell = line.split("|")[-2].strip().lower()
                    self.assertTrue(cell.startswith(("built", "planned")), "%s.md status cell: %r" % (p, line))

    def test_exit_tables_use_lpc_table(self):
        for p in PAGES:
            rows = exit_rows(read(p))
            self.assertTrue(rows, p)
            self.assertEqual(rows[0], (0, "ok"), p)
            self.assertEqual([c for c, _n in rows], sorted(c for c, _n in rows), "%s.md: codes not in order" % p)
            for code, name in rows:
                self.assertIn(name, OUT.CODE, "%s.md: %s is not an lpc exit name" % (p, name))
                self.assertEqual(OUT.CODE[name], code, "%s.md: %s is %d in out.py, not %d" % (p, name, OUT.CODE[name], code))
            for must in ("error", "usage"):
                self.assertIn(must, [n for _c, n in rows], p)

    def test_index_exit_list_matches_out(self):
        idx = read("README")
        listed = re.findall(r"(\d+) ([a-z_]+)[,.\n]", section(idx, "## The same for every command").replace("\n  ", " "))
        self.assertEqual({n: int(c) for c, n in listed}, OUT.CODE)
        for f, _h in OUT.GLOBAL_FLAGS:
            self.assertIn("`%s`" % f, idx)

    def test_json_examples_have_lpc_shape(self):
        for p in PAGES:
            blocks = json_blocks(read(p))
            self.assertTrue(blocks, p)
            errors = 0
            for b in blocks:
                if '"ok": false' in b:
                    errors += 1
                    obj = json.loads(b)
                    self.assertIsInstance(obj["error"], dict, p)
                    self.assertIn(obj["error"]["code"], OUT.CODE, p)
                    self.assertTrue(obj["error"]["message"], p)
                    self.assertEqual(obj["exit_code"], OUT.CODE[obj["error"]["code"]], p)
                    self.assertEqual(obj["command"], p, p)
            self.assertEqual(errors, 1, "%s.md: one error example" % p)
            self.assertNotIn('"error": "<', read(p), "%s.md: the old string error shape" % p)

    def test_agents_section(self):
        for p in PAGES:
            s = section(read(p), "## Agents and scripts")
            for word in ("--json", "lpc agent-help", "llms.txt", "needs_confirm"):
                self.assertIn(word, s, "%s.md agents section lacks %r" % (p, word))
            self.assertRegex(s, r"exits? 5", "%s.md agents section does not say when exit 5 happens" % p)

    def test_share_domain_named_only_if_in_code(self):
        t = read("share")
        tr = tree_for("share")
        src = ""
        if tr:
            with open(os.path.join(tr, "lp", "lpc", "share.py"), encoding="utf-8") as f:
                src = f.read()
        for h in SHARE_DOMAIN_HINTS:
            if h in t:
                self.assertIn(h, src, "share.md names %s but the share code does not" % h)
        self.assertIn("temporary link (trycloudflare)", t)
        self.assertIn("private", read("push").lower())
        self.assertIn("never printed", read("connect").lower())
        self.assertIn("lpc connect rm", read("connect"))


# ------------------------------------------------------------------ the real commands, through the lpc router
class RealCommands(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tree(self, cmd):
        t = tree_for(cmd)
        if not t:
            msg = "no real lp/lpc/cmd_%s.py here, in LPC_DOCS_SRC or on %s" % (cmd, BRANCH[cmd])
            if os.environ.get("LPC_DOCS_STRICT"):
                self.fail(msg)
            self.skipTest(msg)
        return t

    def documented(self, page, rc, obj=None):
        """The exit code (and error.code) is a row of the page's exit table."""
        rows = dict(exit_rows(read(page)))
        self.assertIn(rc, rows, "lpc %s exited %d, which %s.md does not list" % (page, rc, page))
        if obj is not None and not obj.get("ok"):
            self.assertIsInstance(obj["error"], dict)
            self.assertEqual(obj["error"]["code"], rows[rc], obj)
            self.assertEqual(obj["command"], page)

    def test_built_options_in_help_and_spec_exits_documented(self):
        for p in PAGES:
            t = self.tree(p)
            rc, h, err = self.env.lpc(t, [p, "--help"])
            self.assertEqual(rc, 0, err)
            for opt, built, is_global in options(read(p)):
                if built and not is_global:
                    self.assertIn(opt, h, "%s.md marks %s built but `lpc %s --help` lacks it" % (p, opt, p))
            names = [n for _c, n in exit_rows(read(p))]
            spec = self.env.lpc_json(t, ["agent-help"])[1]["commands"][p]
            for e in spec.get("exits") or []:
                self.assertIn(e, names, "lpc %s can exit %s (SPEC), %s.md does not say" % (p, e, p))

    def test_connect(self):
        t = self.tree("connect")
        rc, obj = self.env.lpc_json(t, ["connect", "ls"])
        self.assertEqual((rc, obj["ok"], obj["command"]), (0, True, "connect"))
        self.assertEqual([x["name"] for x in obj["connections"]], ["cloudflare", "github"])
        doc = section(read("connect"), "## JSON output")
        for x in obj["connections"]:
            self.assertFalse(x["connected"])
            for k in x:
                self.assertIn('"%s"' % k, doc, "connect.md JSON lacks %s" % k)
        self.assertEqual(self.env.lpc(t, ["connect"])[0], 0, "plain `lpc connect` lists")
        rc, obj = self.env.lpc_json(t, ["connect", "rm", "nosuch"])
        self.assertEqual(rc, 2)
        self.documented("connect", rc, obj)
        self.assertEqual(self.env.lpc(t, ["connect", "--nosuch"])[0], 2)
        rc, obj = self.env.lpc_json(t, ["connect", "rm", "github"])
        self.assertEqual((rc, obj["removed"], obj["had"]), (0, "github", False))
        rc, obj = self.env.lpc_json(t, ["connect", "github", "--token-env", "LPC_DOCS_EMPTY"], {"LPC_DOCS_EMPTY": ""})
        self.assertEqual(rc, 2)
        self.documented("connect", rc, obj)
        rc, obj = self.env.lpc_json(t, ["connect", "cloudflare", "--token-env", "LPC_DOCS_T"], {"LPC_DOCS_T": "abc"})
        self.assertEqual(rc, 1)
        self.documented("connect", rc, obj)
        # offline: a plausible token, GitHub on a closed port -> network, nothing stored
        rc, obj = self.env.lpc_json(t, ["connect", "github", "--no-gh", "--token-env", "LPC_DOCS_T"], {"LPC_DOCS_T": "x" * 24})
        self.assertEqual(rc, 12, obj)
        self.documented("connect", rc, obj)
        self.assertFalse(self.env.lpc_json(t, ["connect", "ls"])[1]["connections"][1]["connected"])

    def test_deploy(self):
        t = self.tree("deploy")
        d = os.path.join(self.env.dir, "empty")
        os.makedirs(d)
        rc, obj = self.env.lpc_json(t, ["deploy", d, "--no-verify"])
        self.assertEqual(rc, 2)
        self.assertIn("nothing to deploy", obj["error"]["message"])
        self.assertIn("nothing to deploy in the folder", read("deploy"))
        self.documented("deploy", rc, obj)
        s = os.path.join(self.env.dir, "site")
        os.makedirs(s)
        with open(os.path.join(s, "index.html"), "w") as f:
            f.write("<h1>hi</h1>\n")
        rc, obj = self.env.lpc_json(t, ["deploy", s, "--no-verify"])
        self.assertEqual((rc, obj["error"]["code"]), (9, "missing_dependency"), obj)
        self.assertIn("lpc connect cloudflare", obj["error"].get("hint", ""))
        self.documented("deploy", rc, obj)
        rc, obj = self.env.lpc_json(t, ["deploy", s, "--wait", "abc"])
        self.assertEqual(rc, 2)
        self.documented("deploy", rc, obj)

    def _repo(self, name, files):
        d = os.path.join(self.env.dir, name)
        os.makedirs(d)
        for fn, body in files.items():
            with open(os.path.join(d, fn), "w") as f:
                f.write(body)
        return d

    def test_push(self):
        t = self.tree("push")
        if not shutil.which("git"):
            self.skipTest("no git")
        d = self._repo("proj", {"app.py": "print(1)\n", ".env": "NAME=value\n"})
        for cmd in (["init", "-q"], ["add", "-f", "app.py", ".env"], ["commit", "-q", "-m", "x"]):
            subprocess.run(["git", "-C", d] + cmd, check=True, env=self.env.env, capture_output=True)
        rc, obj = self.env.lpc_json(t, ["push", d, "--yes"])
        self.assertEqual((rc, obj["error"]["code"]), (13, "forbidden"), obj)
        self.assertIn(".env", obj["error"]["message"])
        self.documented("push", rc, obj)
        clean = self._repo("clean", {"app.py": "print(1)\n"})
        rc, obj = self.env.lpc_json(t, ["push", clean, "--private"])
        self.assertEqual((rc, obj["error"]["code"]), (9, "missing_dependency"), obj)
        self.assertTrue(os.path.isfile(os.path.join(clean, ".gitignore")), "push.md says the local steps happen first")
        self.documented("push", rc, obj)
        rc, obj = self.env.lpc_json(t, ["push", clean, "--public", "--private"])
        self.assertEqual(rc, 2)
        self.documented("push", rc, obj)

    def test_share(self):
        t = self.tree("share")
        d = os.path.join(self.env.dir, "ws")
        os.makedirs(d)
        rc, obj = self.env.lpc_json(t, ["share", d, "--stop"])
        self.assertEqual((rc, obj["ok"], obj["stopped"]), (0, True, False))
        self.assertIn('"stopped": false', read("share"))
        rc, obj = self.env.lpc_json(t, ["share", d, "--people"])
        self.assertEqual((rc, obj["error"]["code"]), (6, "not_found"), obj)
        self.assertIn("not shared", obj["error"]["message"])
        self.documented("share", rc, obj)
        rc, obj = self.env.lpc_json(t, ["share", d, "--invite", "full"])
        self.assertEqual(rc, 6, "--invite full is accepted (then: not shared)")
        rc, obj = self.env.lpc_json(t, ["share", d, "--role", "full", "--name", "Ali", "--stop"])
        self.assertEqual(rc, 0, "--role full and --name are accepted")
        rc, obj = self.env.lpc_json(t, ["share", d, "--role", "both"])
        self.assertEqual(rc, 2, "there is no role 'both'")
        self.documented("share", rc, obj)
        self.assertNotIn("`both`", read("share"))

    def test_share_note_matches_code(self):
        t = self.tree("share")
        with open(os.path.join(t, "lp", "lpc", "share.py"), encoding="utf-8") as f:
            m = re.search(r'^TEMP_NOTE = "([^"]+)"', f.read(), re.M)
        self.assertTrue(m)
        self.assertIn(m.group(1), read("share"))


if __name__ == "__main__":
    unittest.main()
