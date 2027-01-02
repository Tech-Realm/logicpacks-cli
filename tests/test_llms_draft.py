"""Content for lpc's llms.txt (M14b ships them): docs/lpc/llms-draft.txt (llmstxt.org format) and docs/lpc/llms-full.md
(the final full reference: every command, flags, JSON fields, exit codes, agent recipes; its examples run for real in
tests/test_llms_full.py).

Checks: format (one H1, summary blockquote, link lines under each H2), size limits, no em/en dash, no secrets or internal
details, every command the lpc router knows is mentioned, and the exit-code table matches `lpc agent-help --json`.

The router lives on other lpc branches. The router checks run against committed code only: by default they `git archive`
the refs in LPC_REFS (default: lpc/main plus the milestone branches about to merge, see DEFAULT_REFS; a ref missing
locally is tried as origin/<ref>) into a temp folder, so uncommitted work in other worktrees never counts. Set
LPC_CORE_DIR (checkouts with lp/lpc/main.py, separated by the path separator) to check against folders instead.
They run the real `lpc` router in a subprocess (with a throwaway LP_HOME). With LPC_REQUIRE_ROUTER=1 (M14b's run) a
missing router fails instead of skipping.

Besides "every command is mentioned", each command's `Exits:` list in the full draft must equal the exits of its
owner SPEC, and every option flag of that SPEC must appear in the full draft.
"""
import atexit
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
SHORT = os.path.join(DOCS, "llms-draft.txt")
FULL = os.path.join(DOCS, "llms-full.md")
LP = os.path.dirname(ROOT)

# docs/lpc pages (README index of the docs helpers) plus the shipped full file
KNOWN_PAGES = {
    "README", "quickstart-mac", "quickstart-linux", "quickstart-windows", "hub", "code", "creative", "gen", "gpu",
    "deploy", "push", "share", "connect", "login", "init", "spaces", "note", "doctor", "update", "stop", "version",
    "agent-help", "troubleshooting", "sdk-cookbook", "llms-full", "mail",
}

# every lpc command this draft documents (router commands of all milestones, built or planned)
DOCUMENTED = (
    "hub", "code", "creative", "mail", "stop", "login", "logout", "whoami", "init", "gen", "gpu", "connect", "deploy",
    "push", "share", "spaces", "note", "doctor", "update", "version", "agent-help", "tool",
)

# git refs the router checks archive by default: the integration branch and the milestones about to merge into it
DEFAULT_REFS = ("lpc/main", "lpc/gpu", "lpc/share", "lpc/connect", "lpc/mail")

EXIT_CODES = [(0, "ok"), (1, "error"), (2, "usage"), (3, "not_signed_in"), (4, "api_unavailable"), (5, "needs_confirm"),
              (6, "not_found"), (7, "limit"), (8, "conflict"), (9, "missing_dependency"), (10, "unsupported"),
              (11, "timeout"), (12, "network"), (13, "forbidden"), (130, "interrupted")]

SECRET_PATTERNS = [
    r"lpk_[A-Za-z0-9_\-]{8,}", r"lp_sealed_[A-Za-z0-9_\-]{6,}", r"\bsk-[A-Za-z0-9_\-]{16,}", r"\bsk-ant-[A-Za-z0-9_\-]+",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}", r"\bAKIA[0-9A-Z]{16}\b", r"\bxox[abpr]-[A-Za-z0-9-]{10,}",
    r"\bAIza[0-9A-Za-z_\-]{20,}", r"\br8_[A-Za-z0-9]{20,}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"(?i)\b(password|secret|token|api_key)\s*[=:]\s*['\"]?[A-Za-z0-9_\-/+]{12,}",
    r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.",
]
# public text: no internal machines, addresses, accounts or suppliers (hosts, suppliers and the banned domain come from
# tests/banned_words.py, whose list is not exported; without it only the generic patterns run)
INTERNAL_PATTERNS = [r"\bVPS\b", r"\b(?!127\.0\.0\.1\b)\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
                     r"/[U]sers/", r"(?i)\blpd\b"] + \
    ["(?i)" + p.pattern for p in banned_words.patterns()]

LINK_LINE = re.compile(r"^- \[([^\]]+)\]\((https://[^\s)]+)\)(: \S.*)?$")
PAGE_URL = re.compile(r"^https://logicpacks\.io/docs/lpc/([a-z0-9-]+|README)\.md$")


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def strip_fences(text):
    """Markdown without fenced code blocks (a '# comment' in a sh block is not a heading)."""
    out, fence = [], False
    for line in text.splitlines():
        if line.startswith("```"):
            fence = not fence
            continue
        if not fence:
            out.append(line)
    return out


def headings(lines, level):
    mark = "#" * level + " "
    return [ln for ln in lines if ln.startswith(mark)]


def mentions(text, cmd):
    if cmd == "hub":
        return "`lpc .`" in text or "lpc . " in text or "lpc hub" in text or "lpc .`" in text
    return re.search(r"lpc %s\b" % re.escape(cmd), text) is not None


_ARCHIVE_ROOT = None


def _cleanup_archives():
    import shutil
    if _ARCHIVE_ROOT and os.path.basename(_ARCHIVE_ROOT).startswith("llms-draft-refs-"):
        shutil.rmtree(_ARCHIVE_ROOT, ignore_errors=True)


def _git(*args):
    return subprocess.run(["git", "-C", ROOT] + list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _archive_refs(refs):
    """git archive each ref's lp/ into a temp folder (committed code only). -> [(label, folder)]; deduped by commit."""
    global _ARCHIVE_ROOT
    out, seen = [], set()
    for ref in refs:
        sha = None
        for r in (ref, "origin/" + ref):
            p = _git("rev-parse", "--verify", "-q", r + "^{commit}")
            if p.returncode == 0:
                sha = p.stdout.decode().strip()
                break
        if not sha or sha in seen:
            continue
        seen.add(sha)
        if _ARCHIVE_ROOT is None:
            _ARCHIVE_ROOT = tempfile.mkdtemp(prefix="llms-draft-refs-")
            atexit.register(_cleanup_archives)
        dest = os.path.join(_ARCHIVE_ROOT, sha[:12])
        os.makedirs(dest)
        tar = _git("archive", "--format=tar", sha, "lp")
        if tar.returncode != 0:
            continue
        subprocess.run(["tar", "-x", "-C", dest], input=tar.stdout, check=True)
        out.append(("%s@%s" % (ref, sha[:8]), dest))
    return out


def _candidates():
    """[(label, folder)] of checkouts to import the router from."""
    env = os.environ.get("LPC_CORE_DIR")
    if env:
        return [(p, p) for p in env.split(os.pathsep) if p]
    refs = os.environ.get("LPC_REFS")
    return _archive_refs(refs.split() if refs else DEFAULT_REFS)


_HOMES_ROOT = None


def _cleanup_homes():
    """lpc may leave a background API probe (lp.lpc.api --probe) that writes run/api.json a moment after the command
    exits, so one throwaway home can come back after its rmtree. Every home lives under one root: remove it, give the
    stray probes time to finish (probe timeout 0.8 s), remove it again."""
    import shutil
    import time
    if _HOMES_ROOT and os.path.basename(_HOMES_ROOT).startswith("llms-draft-homes-"):
        for _ in range(3):
            shutil.rmtree(_HOMES_ROOT, ignore_errors=True)
            time.sleep(1.0)
        shutil.rmtree(_HOMES_ROOT, ignore_errors=True)


def _subproc(src, argv, extra_env=None):
    """Run python with checkout `src` on the path (no TTY, throwaway LP_HOME/HOME, no outside lpc env). -> (rc, stdout)."""
    import shutil
    global _HOMES_ROOT
    if _HOMES_ROOT is None:
        _HOMES_ROOT = tempfile.mkdtemp(prefix="llms-draft-homes-")
        atexit.register(_cleanup_homes)
    home = tempfile.mkdtemp(prefix="llms-draft-", dir=_HOMES_ROOT)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_", "LOGICPACKS_", "PYTHON"))}
    env.update({"PYTHONPATH": src, "LP_HOME": home, "HOME": home, "LPC_NO_BROWSER": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    env.update(extra_env or {})
    try:
        p = subprocess.run([sys.executable] + list(argv), cwd=home, env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    finally:
        if os.path.basename(home).startswith("llms-draft-"):
            shutil.rmtree(home, ignore_errors=True)


def _run_lpc(src, *args, **env):
    """The real lpc router (python -m lp.lpc.main) from checkout `src`."""
    return _subproc(src, ["-m", "lp.lpc.main"] + list(args), extra_env=env)


def _py(src, code):
    return _subproc(src, ["-c", code])


_ROUTERS = None


_PROBE = r"""
import importlib, inspect, json
from lp.lpc import main
try:
    from lp.lpc import spec
    t = sorted(spec.TABLE)
except Exception:
    t = None
owned = []
for c in main.COMMANDS:
    try:
        m = importlib.import_module("lp.lpc.cmd_" + c.replace("-", "_"))
    except Exception:
        if t and c in t:
            owned.append(c)        # handled in the router itself (version): its spec.TABLE entry is the real one
        continue
    # the real command, unless its run() is the exit-10 placeholder (a few lines raising "unsupported")
    try:
        run_src = inspect.getsource(m.run)
    except Exception:
        run_src = ""
    placeholder = len(run_src.strip().splitlines()) <= 3 and '"unsupported"' in run_src
    if getattr(m, "SPEC", None) or not placeholder:
        owned.append(c)
print(json.dumps({"commands": list(main.COMMANDS), "table": t, "owned": owned}))
"""


def routers():
    """[(label, checkout, COMMANDS, spec TABLE names or None, owned commands)] for every checkout whose lp.lpc.main
    imports. `owned`: commands whose spec describes the built command (not the placeholder)."""
    global _ROUTERS
    if _ROUTERS is None:
        _ROUTERS = []
        for label, src in _candidates():
            if not os.path.isfile(os.path.join(src, "lp", "lpc", "main.py")):
                continue
            rc, outp = _py(src, _PROBE)
            if rc == 0 and outp.strip():
                d = json.loads(outp.strip().splitlines()[-1])
                _ROUTERS.append((label, src, d["commands"], d["table"], d["owned"]))
    return _ROUTERS


_AGENT_HELP = {}


def agent_help(src):
    if src not in _AGENT_HELP:
        rc, outp = _run_lpc(src, "agent-help", "--json")
        _AGENT_HELP[src] = (rc, json.loads(outp.strip().splitlines()[-1]) if outp.strip() else None)
    return _AGENT_HELP[src]


def command_block(text, cmd):
    """The full draft's paragraph for `lpc <cmd>` (from its bold synopsis to the next synopsis or heading)."""
    start = "**`lpc [DIR]`" if cmd == "hub" else "**`lpc %s" % cmd
    m = re.search(re.escape(start) + (r"\b" if cmd != "hub" else ""), text)
    if not m:
        return None
    rest = text[m.end():]
    end = re.search(r"\n\*\*`lpc |\n#{2,3} ", rest)
    return text[m.start():m.end() + (end.start() if end else len(rest))]


def draft_exits(text, cmd):
    """Exit codes listed after `Exits:` in the command's paragraph (`same ... exits as the hub` follows the hub)."""
    block = command_block(text, cmd)
    if block is None:
        return None
    m = re.search(r"Exits:(.*?)(?:\.\s|\.$)", block, re.S)
    if not m:
        if "exits as the hub" in block and cmd != "hub":
            return draft_exits(text, "hub")
        return None
    return sorted(int(n) for n in re.findall(r"\b\d+\b", re.sub(r"\([^)]*\)", "", m.group(1))))


class ShortFile(unittest.TestCase):
    """llms-draft.txt in llmstxt.org format."""

    def setUp(self):
        self.text = read(SHORT)
        self.lines = self.text.splitlines()

    def test_single_h1_first(self):
        body = [ln for ln in self.lines if ln.strip()]
        self.assertTrue(body[0].startswith("# "), "first line must be the H1")
        self.assertEqual(len(headings(self.lines, 1)), 1)
        self.assertEqual(body[0], "# lpc")

    def test_blockquote_summary_after_h1(self):
        body = [ln for ln in self.lines if ln.strip()]
        self.assertTrue(body[1].startswith("> "), "the summary blockquote follows the H1")
        self.assertGreater(len(body[1]), 80)
        self.assertIn("lpc", body[1])

    def test_only_h1_and_h2_headings(self):
        for ln in self.lines:
            if ln.startswith("#"):
                self.assertRegex(ln, r"^#{1,2} \S", ln)

    def test_sections_are_link_lists(self):
        sections = headings(self.lines, 2)
        self.assertGreaterEqual(len(sections), 4)
        self.assertEqual(sections[-1], "## Optional", "Optional goes last (llmstxt.org)")
        in_section, links = False, 0
        for ln in self.lines:
            if ln.startswith("## "):
                in_section = True
                continue
            if in_section and ln.strip():
                self.assertRegex(ln, LINK_LINE, "only link lines under an H2: %r" % ln)
                links += 1
        self.assertGreaterEqual(links, 15)

    def test_links_point_at_docs_pages(self):
        urls = [LINK_LINE.match(ln).group(2) for ln in self.lines if LINK_LINE.match(ln)]
        self.assertEqual(len(urls), len(set(urls)), "a page is linked once")
        for u in urls:
            m = PAGE_URL.match(u)
            self.assertIsNotNone(m, "link is not a docs/lpc page: %s" % u)
            self.assertIn(m.group(1), KNOWN_PAGES, u)
        self.assertIn("https://logicpacks.io/docs/lpc/llms-full.md", urls)

    def test_size(self):
        self.assertLess(len(self.text), 8000, "llms.txt stays short; details go in llms-full")

    def test_agent_rules(self):
        for s in ("--json", "--yes", "--no-open", "exits 5", "lpc agent-help --json"):
            self.assertIn(s, self.text)


class FullFile(unittest.TestCase):
    def setUp(self):
        self.text = read(FULL)
        self.lines = strip_fences(self.text)

    def test_single_h1_and_blockquote(self):
        self.assertEqual(len(headings(self.lines, 1)), 1)
        body = [ln for ln in self.lines if ln.strip()]
        self.assertTrue(body[0].startswith("# "))
        self.assertTrue(body[1].startswith("> "))

    def test_size_under_8k_tokens(self):
        # ~4 characters per token for English + code; keep a margin under 8k
        self.assertLess(len(self.text), 36000)
        self.assertLess(len(re.findall(r"\w+|[^\w\s]", self.text)), 11000)

    def test_fences_balanced(self):
        self.assertEqual(sum(1 for ln in self.text.splitlines() if ln.startswith("```")) % 2, 0)

    def test_every_command_has_a_synopsis(self):
        for cmd in DOCUMENTED:
            if cmd == "hub":
                self.assertIn("**`lpc [DIR]`, `lpc hub [DIR]`**", self.text)
                continue
            self.assertRegex(self.text, r"\*\*`lpc %s\b[^`]*`" % re.escape(cmd), "no synopsis line for lpc %s" % cmd)

    def test_exit_code_table(self):
        for code, name in EXIT_CODES:
            self.assertRegex(self.text, r"(?m)^\| %d \| `%s` \|" % (code, name), "exit %d %s" % (code, name))

    def test_json_and_flags_documented(self):
        for s in ("JSON:", "--json", "--yes", "--no-input", "--no-open", "LPC_JSON", "Error shape", '"exit_code"'):
            self.assertIn(s, self.text)

    def test_recipes(self):
        i = self.lines.index("## Recipes")
        rest = self.lines[i + 1:]
        end = next((k for k, ln in enumerate(rest) if ln.startswith("## ")), len(rest))
        recipes = headings(rest[:end], 3)
        self.assertGreaterEqual(len(recipes), 6)
        self.assertLessEqual(len(recipes), 12)
        joined = " ".join(recipes).lower()
        for topic in ("headless", "image", "gpu", "deploy", "push", "share", "credits", "search", "email"):
            self.assertIn(topic, joined, "missing recipe: %s" % topic)
        # recipes show real commands, each with --json somewhere
        self.assertGreaterEqual(self.text.count("```sh"), 6)

    def test_planned_marked(self):
        self.assertGreaterEqual(self.text.count("**planned**"), 3)
        # what the owners said is not built yet
        flat = re.sub(r"\s+", " ", self.text)
        for s in ("`--pr`: **planned**", "without your own Cloudflare: **planned**", "by handle or email: **planned**"):
            self.assertIn(s, flat)
        # built by now: must not be called planned (lpc/mail, lpc/gpu, lpc/share)
        for s in ("email workspace. **planned**", "COMMAND...` (run a command, then return): **planned**",
                  "`pool` (LogicPacks credits) and `runpod`: **planned**", "while renting", "`--invite full`"):
            self.assertNotIn(s, self.text)

    def test_every_command_lists_exits(self):
        for cmd in DOCUMENTED:
            self.assertIsNotNone(draft_exits(self.text, cmd), "no Exits: for lpc %s" % cmd)

    def test_recipe_commands_use_json(self):
        """the file's own rule: every lpc call in a recipe adds --json."""
        i = self.text.index("## Recipes")
        fence = False
        for line in self.text[i:].splitlines():
            if line.startswith("```"):
                fence = not fence
                continue
            if fence and line.startswith("lpc "):
                self.assertIn("--json", line.split("#")[0], line)

    def test_push_does_not_claim_exit_5(self):
        """push makes a private repo without a TTY (no needs_confirm); the recipe must not say it exits 5."""
        block = command_block(self.text, "push")
        self.assertNotIn(5, draft_exits(self.text, "push"))
        self.assertIn("private", block)
        recipe = self.text[self.text.index("### 5."):self.text.index("### 6.")]
        self.assertNotIn("exits 5", recipe)
        self.assertNotIn("--yes", recipe)

    def test_mail_send_rule(self):
        block = command_block(self.text, "mail")
        for s in ("--dry-run", "--yes", "30 minutes", "exits 5"):
            self.assertIn(s, block)

    def test_gpu_recipe_stops(self):
        i = self.text.index("### 3.")
        block = self.text[i:self.text.index("### 4.")]
        self.assertIn("lpc gpu stop", block)
        self.assertNotIn("lpc gpu connect vast", self.text, "one connect for every provider: lpc connect vast")
        self.assertIn("--yes", block)
        self.assertIn("--hours", block)
        self.assertIn("-- nvidia-smi", block)
        self.assertIn("--keep", block)


class BothFiles(unittest.TestCase):
    def setUp(self):
        self.files = {p: read(p) for p in (SHORT, FULL)}

    def test_no_em_or_en_dash(self):
        for p, t in self.files.items():
            for ch in ("\u2014", "\u2013"):
                self.assertNotIn(ch, t, "%s has %r" % (os.path.basename(p), ch))

    def test_ascii_only(self):
        for p, t in self.files.items():
            bad = sorted({c for c in t if ord(c) > 126 or (ord(c) < 32 and c not in "\n")})
            self.assertEqual(bad, [], os.path.basename(p))

    def test_no_secrets(self):
        for p, t in self.files.items():
            for pat in SECRET_PATTERNS:
                self.assertIsNone(re.search(pat, t), "%s matches secret pattern %s" % (os.path.basename(p), pat))

    def test_no_internal_details(self):
        for p, t in self.files.items():
            for pat in INTERNAL_PATTERNS:
                m = re.search(pat, t)
                self.assertIsNone(m, "%s: %r" % (os.path.basename(p), m and m.group(0)))

    def test_documented_commands_mentioned(self):
        full = self.files[FULL]
        for cmd in DOCUMENTED:
            self.assertTrue(mentions(full, cmd), "full file misses lpc %s" % cmd)
        short = self.files[SHORT]
        for cmd in DOCUMENTED:
            self.assertTrue(mentions(short, cmd), "llms-draft misses lpc %s" % cmd)

    def test_scanners_catch_planted_values(self):
        """The secret and dash checks really fire (guards against a silently broken pattern)."""
        planted = ["lpk_" + "a1B2c3D4e5F6g7", "ghp_" + "x" * 30, "sk-" + "Q" * 24, "-----BEGIN RSA " + "PRIVATE KEY-----"]
        for v in planted:
            self.assertTrue(any(re.search(p, "x %s y" % v) for p in SECRET_PATTERNS), v)
        self.assertTrue(any(re.search(p, "ssh root@10.0.0.5") for p in INTERNAL_PATTERNS))
        self.assertFalse(any(re.search(p, "http://127.0.0.1:8080/") for p in INTERNAL_PATTERNS))


class AgainstRouter(unittest.TestCase):
    """Every command the real lpc router registers (lp.lpc.main.COMMANDS) is in both drafts, with its exits and flags."""

    def setUp(self):
        self.r = routers()
        if not self.r:
            msg = "no lpc router importable (no lpc/main ref to archive and no LPC_CORE_DIR)"
            if os.environ.get("LPC_REQUIRE_ROUTER") == "1":
                self.fail(msg)
            self.skipTest(msg)
        self.full, self.short = read(FULL), read(SHORT)

    def test_router_commands_mentioned(self):
        for label, _, cmds, _, _ in self.r:
            for c in cmds:
                self.assertTrue(mentions(self.full, c), "%s: lpc %s missing from llms-full.md" % (label, c))
                self.assertTrue(mentions(self.short, c), "%s: lpc %s missing from llms-draft.txt" % (label, c))
                self.assertIn(c, DOCUMENTED, "%s registers lpc %s: add it to the drafts" % (label, c))

    def test_spec_table_commands_mentioned(self):
        for label, _, _, table, _ in self.r:
            for c in table or []:
                self.assertTrue(mentions(self.full, c), "%s spec.TABLE: lpc %s missing" % (label, c))

    def test_real_help_commands_mentioned(self):
        """e2e: `lpc --help` from the real router; every `lpc <word>` it shows is in the full draft."""
        for label, src, _, _, _ in self.r:
            rc, outp = _run_lpc(src, "--help")
            self.assertEqual(rc, 0, label)
            text = outp
            if outp.strip().startswith("{"):
                text = json.loads(outp.strip().splitlines()[-1]).get("help", outp)
            words = set(re.findall(r"^\s+lpc ([a-z][a-z-]+)", text, re.M))
            self.assertGreaterEqual(len(words), 8, label)
            for w in words:
                self.assertTrue(mentions(self.full, w), "%s --help shows lpc %s" % (label, w))

    def test_agent_help_exit_codes_match(self):
        """e2e: `lpc agent-help --json` (where the router has it): same exit codes and commands as this draft."""
        ran = 0
        for label, src, cmds, _, _ in self.r:
            if "agent-help" not in cmds:
                continue
            rc, d = agent_help(src)
            self.assertEqual(rc, 0, label)
            self.assertEqual([(e["code"], e["name"]) for e in d["exit_codes"]], EXIT_CODES, label)
            for c in d["commands"]:
                self.assertTrue(mentions(self.full, c), "%s agent-help lists lpc %s" % (label, c))
            ran += 1
        if not ran:
            self.skipTest("no router with agent-help importable")

    def _owned_specs(self):
        """{command: [(label, spec)]} from agent-help, only for commands that are built in that checkout."""
        specs = {}
        for label, src, cmds, _, owned in self.r:
            if "agent-help" not in cmds:
                continue
            rc, d = agent_help(src)
            self.assertEqual(rc, 0, label)
            for c, s in d["commands"].items():
                if c in owned:
                    specs.setdefault(c, []).append((label, s))
        if not specs:
            self.skipTest("no router with agent-help importable")
        return specs

    def test_command_exits_match_spec(self):
        """each command's `Exits:` list equals its SPEC's exits (names mapped through the router's exit table)."""
        for c, found in self._owned_specs().items():
            for label, s in found:
                codes = dict((n, k) for k, n in EXIT_CODES)
                want = sorted(codes[n] for n in s.get("exits") or [])
                self.assertEqual(draft_exits(self.full, c), want, "%s: lpc %s exits (SPEC %s)" % (label, c, s.get("exits")))

    def test_command_flags_documented(self):
        """every option flag of a command's SPEC shows up in the full draft."""
        for c, found in self._owned_specs().items():
            for label, s in found:
                for o in s.get("options") or []:
                    for flag in re.findall(r"(?<![\w-])--?[a-z][a-z-]*", o.get("flag", "")):
                        self.assertTrue(flag in self.full, "%s: lpc %s option %s" % (label, c, o["flag"]))

    def test_api_down_exits_are_documented(self):
        """e2e with the LogicPacks API not answering (a closed local port) and nobody signed in: the real exit codes
        and error codes of the account commands are the ones the draft lists, and stdout is one JSON object."""
        down = {"LPC_API_BASE": "http://127.0.0.1:9"}
        cases = [(("login", "--start", "--json"), "login"), (("whoami", "--json"), "whoami"),
                 (("spaces", "ls", "--json"), "spaces"), (("note", "search", "x", "--json"), "note"),
                 (("init", ".", "--json"), "init"), (("version", "--json"), "version")]
        ran = 0
        for label, src, cmds, _, _ in self.r:
            if "login" not in cmds or "agent-help" not in cmds:
                continue
            ran += 1
            for argv, cmd in cases:
                if cmd not in cmds:
                    continue
                rc, outp = _run_lpc(src, *argv, **down)
                self.assertIn(rc, draft_exits(self.full, cmd), "%s: lpc %s exit %d not documented" % (label, " ".join(argv), rc))
                d = json.loads(outp.strip().splitlines()[-1])
                self.assertEqual(d.get("ok"), rc == 0, "%s: %s" % (label, argv))
                if rc:
                    err = d.get("error")
                    if isinstance(err, dict):
                        self.assertEqual(err.get("code"), dict(EXIT_CODES)[rc], "%s: %s" % (label, argv))
        if not ran:
            self.skipTest("no router with login")

    def test_share_roles_match_spec(self):
        for c, found in self._owned_specs().items():
            if c != "share":
                continue
            for label, s in found:
                m = re.search(r"--role ([a-z|]+)", s.get("usage", ""))
                if m:
                    syn = command_block(self.full, "share").split("\n")[0]
                    self.assertIn("--role " + m.group(1), syn, label)


if __name__ == "__main__":
    unittest.main()
