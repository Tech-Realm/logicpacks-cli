"""docs/lpc/gen.md and docs/lpc/gpu.md: the sections a reader (and an agent) needs are there, the text follows the public-text
rules (no em-dash, nothing that looks like a secret, no internal hosts, machines or suppliers), in-page links resolve, and
every flag the pages call built is a real flag of the command, and the exit codes and JSON shape the pages promise are what
the real `lpc gen` / `lpc gpu` return.

The flag check runs the real `--help` of `lpc gen` (lp/lpc/cmd_gen.py main) and `lpc gpu` (lp/gpurent/cli.py) in a
subprocess when those modules are in this tree; LPC_DOCS_SRC=<another checkout> checks against that tree instead (read-only:
python -B, nothing is written there). Without either, that part is skipped and says why.

The end-to-end part runs the real lpc router (lp.lpc.main.main) in a subprocess, offline and paid-action free: LPC_API_OFF=1
(the LogicPacks API counts as down), a temp HOME / LP_HOME (no sign-in, no vault keys), a clean env (no provider keys), a
scratch cwd and stdin from /dev/null. Each case checks the exit code, the --json error code, the M14b JSON shape and that the
page's exit-code table has that row. `lpc gpu` is checked as the placeholder (exit 10) on a tree without lp/gpurent, and on
the real thing with LPC_DOCS_SRC=<a checkout of the GPU branch>."""
import json
import os
import re
import subprocess
import sys
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")

HEADINGS = {
    "gen.md": ["# lpc gen", "## Synopsis", "## Sign in first (optional): lpc login", "## Who pays: your own keys or LogicPacks credits", "### Own keys",
               "## Provider and model selection", "## Options", "## Output files", "## JSON output", "## Exit codes",
               "## Offline", "## Examples", "### Mac and Linux", "### Windows (PowerShell)", "### For agents", "## Related"],
    "gpu.md": ["# lpc gpu", "## Synopsis", "## The RTX4090 flow", "### In the hub: --open", "## Options", "## Other commands",
               "## What goes on the GPU", "### The four modes", "### The menu", "### Flags", "### Sync", "### Conflicts",
               "### The note: GPU-ACCESS.md and .lpc/gpu.json", "### What is never copied", "### Move", "### Windows",
               "### Sync errors", "## Own provider keys", "## Stopping and leftover boxes", "## Safety: stop to stop paying", "## JSON output",
               "## Exit codes", "## Offline", "## Examples", "### Mac and Linux", "### Windows (PowerShell)", "### For agents",
               "## Related"],
}

SECRET_PATTERNS = [
    r"sk-[A-Za-z0-9_\-]{16,}",                 # OpenAI style
    r"sk-ant-[A-Za-z0-9_\-]{8,}",
    r"r8_[A-Za-z0-9]{20,}",                    # Replicate
    r"AIza[0-9A-Za-z_\-]{20,}",                # Google
    r"gh[pousr]_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AKIA[0-9A-Z]{16}",
    r"xox[abprs]-[A-Za-z0-9\-]{10,}",
    r"lp_sealed_[0-9a-f]{8,}",                 # a real lp placeholder value
    r"lp_(live|test|sk)_[A-Za-z0-9]{8,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"ssh-(ed25519|rsa) AAAA[0-9A-Za-z+/]{20,}",
    r"(?i)bearer\s+[A-Za-z0-9._\-]{20,}",
    r"(?<![A-Za-z0-9])[0-9a-f]{32,}(?![A-Za-z0-9])",      # long hex (tokens, hashes)
    r"(?<![A-Za-z0-9/._\-])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9])",   # long base64
    r"(?i)(api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?[A-Za-z0-9_\-]{12,}",
]

# Public-text rules: no internal machines/hosts/addresses, no suppliers behind credits, no internal limits, banned domain.
# (hosts, suppliers, internal services and the banned domain come from tests/banned_words.py: not in public files)
INTERNAL_WORDS = [r"\bVPS\b", r"\blpd\b", r"hard_max", r"daily_cap", r"(?i)funder", r"/opt/", r"/mnt/"] + \
    [p.pattern if p.pattern.startswith("(?i)") else "(?i)" + p.pattern for p in banned_words.patterns()]


def read(name):
    with open(os.path.join(DOCS, name), encoding="utf-8") as f:
        return f.read()


def anchor(heading):
    """GitHub's anchor for a heading text."""
    s = heading.strip().lower()
    s = re.sub(r"[^\w\- ]", "", s)
    return s.replace(" ", "-")


def built_flags(text):
    """Flags in the Options table of a page whose status column says built."""
    out = set()
    sect = text.split("## Options", 1)[1].split("\n## ", 1)[0]
    for line in sect.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3 or not cells[2].startswith("built"):
            continue
        for f in re.findall(r"`(--?[a-z][a-z\-]*)", cells[0]):
            out.add(f)
    return out


class Pages(unittest.TestCase):
    def test_files_exist(self):
        for name in HEADINGS:
            self.assertTrue(os.path.isfile(os.path.join(DOCS, name)), name)

    def test_headings_present_and_in_order(self):
        for name, heads in HEADINGS.items():
            lines = read(name).splitlines()
            pos = []
            for h in heads:
                self.assertIn(h, lines, "%s: missing heading %r" % (name, h))
                pos.append(lines.index(h))
            self.assertEqual(pos, sorted(pos), "%s: headings out of order" % name)
            self.assertEqual(lines[0], heads[0], "%s: first line is the title" % name)

    def test_no_em_dash(self):
        for name in HEADINGS:
            t = read(name)
            for bad, what in (("\u2014", "em-dash"), ("\u2013", "en-dash"), ("&mdash;", "em-dash entity"), ("&ndash;", "en-dash entity")):
                self.assertNotIn(bad, t, "%s has an %s" % (name, what))

    def test_no_secret_looking_strings(self):
        for name in HEADINGS:
            t = read(name)
            for pat in SECRET_PATTERNS:
                m = re.search(pat, t)
                self.assertIsNone(m, "%s: secret-looking %r (pattern %s)" % (name, m and m.group(0)[:12], pat))

    def test_secret_patterns_catch_examples(self):
        # the guard itself works: each of these fake values must be caught
        fakes = ["sk-" + "a1B2" * 6, "ghp_" + "Z9" * 12, "AKIA" + "ABCDEFGHIJKLMNOP", "lp_sealed_" + "0f" * 10,
                 "x " + "deadbeef" * 5 + " y", "token=" + "abcDEF123456" * 2, "Bearer " + "q" * 30]
        for f in fakes:
            self.assertTrue(any(re.search(p, f) for p in SECRET_PATTERNS), f[:8])

    def test_public_text_rules(self):
        for name in HEADINGS:
            t = read(name)
            for pat in INTERNAL_WORDS:
                m = re.search(pat, t)
                self.assertIsNone(m, "%s: internal word %r" % (name, m and m.group(0)))

    def test_ascii_only_outside_code(self):
        # plain ASCII keeps the pages readable in any terminal (and no stray typographic dashes or quotes)
        for name in HEADINGS:
            for i, line in enumerate(read(name).splitlines(), 1):
                self.assertTrue(all(ord(c) < 128 for c in line), "%s:%d non-ASCII: %r" % (name, i, line[:60]))

    def test_in_page_anchors_resolve(self):
        for name in HEADINGS:
            t = read(name)
            anchors = {anchor(h.lstrip("#")) for h in t.splitlines() if h.startswith("#")}
            for a in re.findall(r"\]\(#([^)]+)\)", t):
                self.assertIn(a, anchors, "%s: link to #%s has no heading" % (name, a))

    def test_cross_links(self):
        self.assertIn("(gpu.md)", read("gen.md"))
        self.assertIn("(gen.md)", read("gpu.md"))

    def test_code_fences_balanced(self):
        for name in HEADINGS:
            n = sum(1 for line in read(name).splitlines() if line.startswith("```"))
            self.assertEqual(n % 2, 0, "%s: unbalanced code fence" % name)

    def test_exit_code_tables_use_the_lpc_table(self):
        table = {"ok": 0, "error": 1, "usage": 2, "not_signed_in": 3, "api_unavailable": 4, "needs_confirm": 5, "not_found": 6,
                 "limit": 7, "conflict": 8, "missing_dependency": 9, "unsupported": 10, "timeout": 11, "network": 12,
                 "forbidden": 13, "interrupted": 130}
        for name in HEADINGS:
            sect = read(name).split("## Exit codes", 1)[1].split("\n## ", 1)[0]
            rows = re.findall(r"^\| (\d+) \| `([a-z_]+)` \|", sect, re.M)
            self.assertGreaterEqual(len(rows), 8, name)
            for code, nm in rows:
                self.assertEqual(table.get(nm), int(code), "%s: %s should be %s" % (name, nm, table.get(nm)))

    def test_gen_content(self):
        t = read("gen.md")
        for must in ("lpc gen image", "lpc gen video", "OPENAI_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY",
                     "--own", "--credits", "--models", "--json", "creative/images/", "creative/videos/", "own_key", "lpc login",
                     "lpc login --no-open", "lpc login --start --json", "lpc login --finish --json", "lpc whoami", "(login.md)",
                     "LPC_NO_INPUT=1", "LPC_JSON=1", "never printed", "your own key comes first"):
            self.assertIn(must, t)
        self.assertNotIn("planned", t, "everything gen.md describes is built on lpc/main")

    def test_no_stale_status(self):
        # status lines from before the merges into lpc/main: milestone ids, "first build", lp login as a stand-in
        for name in HEADINGS:
            t = read(name)
            for pat in (r"\bM\d+[ab]?\b", r"(?i)first build", r"(?i)being built", r"(?i)until then `lp login`",
                        r"(?i)0 versus not 0", r"(?i)claude", r"(?i)anthropic"):
                m = re.search(pat, t)
                self.assertIsNone(m, "%s: stale or banned text %r" % (name, m and m.group(0)))

    def test_gpu_content(self):
        t = read("gpu.md")
        for must in ("lpc gpu RTX4090", "Rent it? [Y/n]", "Stop the GPU?", "cost so far", "--open", "--yes", "--stop-on-exit",
                     "lpc gpu stop --all", "lpc gpu ls", "lpc connect vast", "Vast.ai", "RunPod", "planned", "allow_rent",
                     "never printed", "--keep", "`-- COMMAND...`", "remote_exit_code", "LPC_NO_INPUT=1", "(login.md)"):
            self.assertIn(must, t)

    def test_gpu_connected_content(self):
        """What goes on the GPU: the four modes, the menu, the flags, lpc gpu sync, the note files, the secret rules,
        conflicts, bring-back, --move, the no-TTY default and the JSON fields."""
        t = read("gpu.md")
        sect = t.split("## What goes on the GPU", 1)[1].split("\n## ", 1)[0]
        for must in ("What do you want on the GPU? [t]erminal [s]ync [n]ote [m]ove", "--terminal", "--sync", "--note", "--move",
                     "--with-secrets PATH...", "--bring-back", "--no-bring-back", "lpc gpu sync ID", "--push", "--pull",
                     "~/<folder name>", "Bring changes back? [Y/n]", "GPU-ACCESS.md", ".lpc/gpu.json", "ssh_key_path", "cost_usd", "sync_cmd", "terminal", "v", "kind",
                     "the path only, never the key", ".lpc/conflicts/<time>/<path>", ".lpc/conflicts.log", "`.env`", "`*.pem`",
                     "`id_rsa*`", "`.ssh/`", "`.logicpacks/`", "`.npmrc`", "`.git-credentials`", "`.aws/`",
                     "environment variables on the ssh session", "lpc .", "badge", "stop button", "kept, not deleted",
                     "the mode is `note`", "never prompts", "exits 1", "keeps running", ".lpc/trash/<time>/", "7 days",
                     "`.env.example`", "never stored on the GPU", "Creative Studio", "background keeper", "Changes sync in a few seconds each", "`--hours 0.5` or more", "Every 5 minutes", "`keeper`", "keep-ID.log", "stops the keeper", "only you can use it",
                     "writes no note", "direct TCP ssh"):
            self.assertIn(must, sect, "What goes on the GPU: missing %r" % must)
        # the gpu.json example holds a key path, never a key
        js = re.search(r"```json\n(\{\"v\".*?)\n```", sect, re.S).group(1)
        d = json.loads(js)
        for f in ("id", "provider", "gpu", "price_per_hour", "state", "started", "deadline", "idle_stop_minutes", "mode", "ssh",
                  "ssh_key_path", "cost_usd", "sync_cmd", "terminal", "v", "kind", "host", "port", "user", "remote_dir", "sync", "stop", "sync_cmd"):
            self.assertIn(f, d, "gpu.json example: no %s" % f)
        self.assertNotIn("PRIVATE KEY", sect)
        # the --json answer table lists the new fields
        jsect = t.split("## JSON output", 1)[1].split("\n## ", 1)[0]
        for f in ("`mode`", "`note_path`", "`sync`", "`move`", "`conflicts`", "`last_push`", "`last_pull`", "`warning`",
                  "`remote_dir`", "`files`"):
            self.assertIn(f, jsect)
        self.assertIn("lpc gpu sync ID [--push | --pull]", t.split("## Synopsis", 1)[1].split("\n## ", 1)[0])


def _env(src, **extra):
    """A clean env: no provider keys, no sign-in, the LogicPacks API counted as down, a temp HOME."""
    home = os.path.join(_scratch(), "home")
    os.makedirs(home, exist_ok=True)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "USERPROFILE": home, "LP_HOME": os.path.join(home, ".lp"),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": src, "LPC_API_OFF": "1", "LANG": "C.UTF-8"}
    for k in ("SYSTEMROOT", "TMPDIR", "TEMP", "TMP"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if sys.platform == "win32":
        # what every Windows session has (no tokens or keys). Windows' own OpenSSH ssh-keygen exits 255 without PROGRAMDATA
        # (it reads %PROGRAMDATA%/ssh), so the run would stop at making the GPU ssh key, not at the check the page documents
        for k in WIN_SESSION_VARS:
            if os.environ.get(k):
                env[k] = os.environ[k]
    env.update(extra)
    return env


WIN_SESSION_VARS = ("SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                    "PROGRAMW6432", "COMMONPROGRAMFILES", "ALLUSERSPROFILE", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "OS",
                    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS")


def _cwd():
    d = os.path.join(_scratch(), "cwd")
    os.makedirs(d, exist_ok=True)
    return d


def _help(src, code):
    r = subprocess.run([sys.executable, "-B", "-c", code], cwd=_cwd(), env=_env(src), capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def _lpc(src, argv, **extra):
    """The real lpc router: (exit code, stdout, stderr)."""
    code = "import sys; from lp.lpc.main import main; sys.exit(main(sys.argv[1:]))"
    r = subprocess.run([sys.executable, "-B", "-c", code] + list(argv), cwd=_cwd(), env=_env(src, **extra), capture_output=True,
                       text=True, timeout=120, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout, r.stderr


EXIT_TABLE = {"ok": 0, "error": 1, "usage": 2, "not_signed_in": 3, "api_unavailable": 4, "needs_confirm": 5, "not_found": 6,
              "limit": 7, "conflict": 8, "missing_dependency": 9, "unsupported": 10, "timeout": 11, "network": 12,
              "forbidden": 13, "interrupted": 130}


def doc_exit_rows(name):
    sect = read(name).split("## Exit codes", 1)[1].split("\n## ", 1)[0]
    return {nm: int(code) for code, nm in re.findall(r"^\| (\d+) \| `([a-z_]+)` \|", sect, re.M)}


def _global_flags(src):
    """lpc's global flags (lp/lpc/out.py GLOBAL_FLAGS) in that tree: the router takes them, not the command's own --help."""
    p = os.path.join(src, "lp", "lpc", "out.py")
    if not os.path.isfile(p):
        return set()
    with open(p, encoding="utf-8") as f:
        t = f.read()
    m = re.search(r"GLOBAL_FLAGS = \((.*?)\n\)", t, re.S)
    return set(re.findall(r'\("(--[a-z\-]+)"', m.group(1))) if m else set()


_SCRATCH = []


def _scratch():
    if not _SCRATCH:
        import tempfile
        _SCRATCH.append(tempfile.mkdtemp(prefix="lpc-docs-"))
    return _SCRATCH[0]


def _src_with(rel, marker=None):
    """LPC_DOCS_SRC, else this tree: the first that has `rel` (and `marker` in it, when given)."""
    for src in (os.environ.get("LPC_DOCS_SRC"), ROOT):
        p = os.path.join(src, rel) if src else None
        if p and os.path.isfile(p):
            if marker:
                with open(p, encoding="utf-8") as f:
                    if marker not in f.read():
                        continue
            return src
    return None


def _gen_src():
    """A tree with the real lpc gen (not the placeholder) on the lpc router."""
    src = _src_with(os.path.join("lp", "lpc", "cmd_gen.py"), "def generate(")
    return src if src and os.path.isfile(os.path.join(src, "lp", "lpc", "main.py")) else None


class FlagsAreReal(unittest.TestCase):
    """End to end: the real commands' --help lists every flag the pages call built."""

    @classmethod
    def tearDownClass(cls):
        if _SCRATCH:
            import shutil
            shutil.rmtree(_SCRATCH.pop(), ignore_errors=True)

    def test_gen_flags(self):
        src = _src_with(os.path.join("lp", "lpc", "cmd_gen.py"), "def main(")
        if not src:
            self.skipTest("lpc gen (M4) is not in this tree yet; set LPC_DOCS_SRC to a checkout that has it")
        helps = ""
        for kind in ("image", "video"):
            rc, out = _help(src, "import sys; from lp.lpc import cmd_gen; sys.exit(cmd_gen.main(['%s', '--help']))" % kind)
            self.assertEqual(rc, 0, out[-400:])
            helps += out
        glob = _global_flags(src)
        for f in built_flags(read("gen.md")):
            if f in glob:
                continue
            self.assertIn(f, helps, "gen.md calls %s built but lpc gen --help has no such flag" % f)

    def test_gpu_flags(self):
        src = _src_with(os.path.join("lp", "gpurent", "cli.py"))
        if not src:
            self.skipTest("lpc gpu (M5) is not in this tree yet; set LPC_DOCS_SRC to a checkout that has it")
        rc, out = _help(src, "import sys; from lp.gpurent import cli; sys.exit(cli.main(['RTX4090', '--help']))")
        self.assertEqual(rc, 0, out[-400:])
        helps = out
        for sub in (["ls", "--help"], ["prices", "--help"]):
            rc, out = _help(src, "import sys; from lp.gpurent import cli; sys.exit(cli.main(%r))" % sub)
            self.assertEqual(rc, 0, out[-400:])
            helps += out
        glob = _global_flags(src)
        for f in built_flags(read("gpu.md")):
            if f in glob and f not in ("--json", "--yes"):
                continue
            self.assertIn(f, helps, "gpu.md calls %s built but lpc gpu --help has no such flag" % f)
        rc, out = _help(src, "import sys; from lp.gpurent import cli; sys.exit(cli.main(['help']))")
        for sub in ("ls", "stop", "ssh", "sync", "prices", "connect vast"):
            self.assertIn("lpc gpu " + sub, out)
        # lpc gpu sync ID [--push | --pull]
        rc, out = _help(src, "import sys; from lp.gpurent import cli; sys.exit(cli.main(['sync', '--help']))")
        self.assertEqual(rc, 0, out[-400:])
        for f in ("--push", "--pull"):
            self.assertIn(f, out, "gpu.md documents lpc gpu sync %s but its --help has no such flag" % f)


class RealExitCodes(unittest.TestCase):
    """End to end: the real `lpc gen` / `lpc gpu` return the exit codes and JSON the pages document (offline, nothing paid)."""

    @classmethod
    def tearDownClass(cls):
        FlagsAreReal.tearDownClass()

    def _src(self):
        src = _src_with(os.path.join("lp", "lpc", "main.py"))
        if not src:
            self.skipTest("no lpc router (lp/lpc/main.py) in this tree; set LPC_DOCS_SRC")
        return src

    def _case(self, page, src, argv, want, **extra):
        rc, so, se = _lpc(src, argv, **extra)
        lines = [ln for ln in so.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, "%s: --json must print exactly one line on stdout, got %r / %r" % (argv, so[-300:], se[-300:]))
        d = json.loads(lines[0])
        self.assertEqual(rc, EXIT_TABLE[want], "%s: exit %s, the page says %s (%s)" % (argv, rc, want, so[-300:]))
        self.assertEqual(d.get("exit_code"), rc, argv)
        rows = doc_exit_rows(page)
        self.assertEqual(rows.get(want), EXIT_TABLE[want], "%s: the exit-code table has no row for %s" % (page, want))
        if want == "ok":
            self.assertIs(d.get("ok"), True, argv)
        else:
            self.assertIs(d.get("ok"), False, argv)
            self.assertEqual(d["error"]["code"], want, argv)
            self.assertTrue(d["error"]["message"], argv)
        return d

    def test_gen_exit_codes(self):
        src = _gen_src()
        if not src:
            self.skipTest("lpc gen is not in this tree; set LPC_DOCS_SRC")
        g = ["gen"]
        self._case("gen.md", src, g + ["image", "a red fox", "--json"], "not_signed_in")
        self._case("gen.md", src, g + ["video", "waves", "--json"], "not_signed_in")
        self._case("gen.md", src, g + ["image", "a red fox", "--credits", "--json"], "not_signed_in")
        self._case("gen.md", src, g + ["image", "a red fox", "-m", "some-credit-model", "--json"], "not_signed_in")
        self._case("gen.md", src, g + ["image", "a red fox", "--own", "--json"], "error")
        self._case("gen.md", src, g + ["image", "a red fox", "-m", "own:openai/nope", "--json"], "error")
        self._case("gen.md", src, g + ["image", "--json"], "error")                   # empty prompt
        self._case("gen.md", src, g + ["--json"], "usage")                            # no kind
        self._case("gen.md", src, g + ["image", "a red fox", "--bogus", "--json"], "usage")
        self._case("gen.md", src, g + ["image", "a red fox", "-m", "own:openai/gpt-image-1-mini", "--json"], "forbidden")
        d = self._case("gen.md", src, g + ["image", "--models", "--json"], "ok")
        self.assertEqual(d.get("models"), [])
        self.assertEqual(d.get("command"), "gen")
        # an own key in the env (never used: --models only lists) shows own models, with the fields the page lists
        d = self._case("gen.md", src, g + ["image", "--models", "--json"], "ok", OPENAI_API_KEY="not-a-real-key")
        self.assertTrue(d["models"])
        for f in ("id", "kind", "label", "own", "provider", "available", "credits", "resolutions", "seconds", "ratios"):
            self.assertIn(f, d["models"][0], f)
        self.assertTrue(all(m["id"].startswith("own:openai/") for m in d["models"]))
        # global flags as env work the same
        rc, so, _ = _lpc(src, g + ["image", "a red fox"], LPC_JSON="1")
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(so)["error"]["code"], "not_signed_in")

    def test_gen_spec_exits_are_documented(self):
        src = _gen_src()
        if not src:
            self.skipTest("lpc gen is not in this tree; set LPC_DOCS_SRC")
        rc, out = _help(src, "import json; from lp.lpc import cmd_gen; print(json.dumps(cmd_gen.SPEC['exits']))")
        self.assertEqual(rc, 0, out[-400:])
        rows = doc_exit_rows("gen.md")
        for nm in json.loads(out.strip().splitlines()[-1]):
            self.assertIn(nm, rows, "lpc gen can exit %s but gen.md's table has no row for it" % nm)
        for nm in ("unsupported",):          # api_unavailable is real since wf-off-gen-offline (signed in, API down: 4)
            self.assertNotIn(nm, rows, "gen.md documents %s, which lpc gen does not return" % nm)

    def test_gpu_exit_codes(self):
        src = _src_with(os.path.join("lp", "gpurent", "cli.py")) or self._src()
        real = os.path.isfile(os.path.join(src, "lp", "gpurent", "cli.py"))
        if not real:
            # the placeholder on lpc/main until the GPU branch lands: the page's status line says exit 10
            self._case("gpu.md", src, ["gpu", "RTX4090", "--json"], "unsupported")
            return
        self._case("gpu.md", src, ["gpu", "RTX4090", "--json"], "needs_confirm")
        self._case("gpu.md", src, ["gpu", "RTX4090", "--yes", "--json"], "missing_dependency")
        self._case("gpu.md", src, ["gpu", "RTX4090", "--provider", "pool", "--yes", "--json"], "not_signed_in")
        self._case("gpu.md", src, ["gpu", "RTX4090", "--provider", "runpod", "--yes", "--json"], "missing_dependency")
        self._case("gpu.md", src, ["gpu", "RTX4090", "--yes", "--json"], "forbidden", LP_AGENT="1")
        self._case("gpu.md", src, ["gpu", "RTX4090", "--idle", "3", "--yes", "--json"], "usage")
        self._case("gpu.md", src, ["gpu", "RTX4090", "--yes", "--json", "--"], "usage")
        self._case("gpu.md", src, ["gpu", "RTX4090", "--bogus", "--json"], "usage")
        self._case("gpu.md", src, ["gpu", "stop", "--json"], "usage")
        # GPU connected: two mode flags, sync with no id or both directions, sync with an unknown id
        self._case("gpu.md", src, ["gpu", "RTX4090", "--sync", "--note", "--yes", "--json"], "usage")
        self._case("gpu.md", src, ["gpu", "sync", "--json"], "usage")
        self._case("gpu.md", src, ["gpu", "sync", "gpu-nope", "--push", "--pull", "--json"], "usage")
        self._case("gpu.md", src, ["gpu", "sync", "gpu-nope", "--json"], "not_found")
        self._case("gpu.md", src, ["gpu", "stop", "gpu-nope", "--json"], "not_found")
        self._case("gpu.md", src, ["gpu", "ssh", "gpu-nope", "--json"], "usage")
        self._case("gpu.md", src, ["gpu", "prices", "--json"], "missing_dependency")
        d = self._case("gpu.md", src, ["gpu", "ls", "--json"], "ok")
        self.assertEqual(d.get("rentals"), [])
        rc, out = _help(src, "import json; from lp.lpc import cmd_gpu; print(json.dumps(cmd_gpu.SPEC['exits']))")
        self.assertEqual(rc, 0, out[-400:])
        rows = doc_exit_rows("gpu.md")
        for nm in json.loads(out.strip().splitlines()[-1]):
            self.assertIn(nm, rows, "lpc gpu can exit %s but gpu.md's table has no row for it" % nm)
        for nm in rows:     # and no row for an exit lpc gpu never returns
            self.assertIn(nm, json.loads(out.strip().splitlines()[-1]) + ["ok"], "gpu.md documents %s, which lpc gpu does not return" % nm)


if __name__ == "__main__":
    unittest.main()
