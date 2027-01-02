"""docs/lpc/agents/: the per-agent guides (Claude Code, Codex, Cursor, Gemini CLI, Aider/Continue) and the drop-in rules
files in docs/lpc/agents/files/.

  * the files and the pages' exit code tables are current: `gen.py --check` passes, and it notices a stale or missing
    file in a copy (then `gen.py --dir COPY` repairs it);
  * every `lpc NAME ...` the pages and files mention is a command in the real `lpc agent-help --json`, every word after it
    that looks like a subcommand is one, and every flag is a global flag or in that command's spec;
  * each page covers agent-help --json, --json/--yes/--no-open, the exit code table and needs_confirm (5), links its
    rules file, and its needs_confirm transcript is what the real `lpc gpu RTX4090 --json` prints (API on a closed port);
  * the rules files carry the shipped snippet, valid front matter where the agent needs it, and no internal details;
  * only commands with SPEC prompts are listed as asking first; deploy/share/push/gen are listed as acting at once and
    their code has no exit 5 path; no page calls allowing all of lpc safe;
  * the copy steps fetch the site copies (docs/lpc/site-staging/lpc/agents/, same bytes as files/), with PowerShell too.
The end-to-end parts run the real router (python -m lp.lpc.main) in a throwaway home."""
import importlib.util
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
AGENTS = os.path.join(ROOT, "docs", "lpc", "agents")
STAGE = os.path.join(ROOT, "docs", "lpc", "site-staging", "lpc", "agents")
LPC = os.path.join(ROOT, "lp", "lpc")
GEN = os.path.join(AGENTS, "gen.py")


def _load():
    spec = importlib.util.spec_from_file_location("_lpc_agents_gen", GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load()
SCHEMA = None


def schema():
    global SCHEMA
    if SCHEMA is None:
        SCHEMA = gen.agent_help()
    return SCHEMA


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def pages():
    return {p: read(os.path.join(AGENTS, p)) for p in gen.PAGES + ("README.md",)}


def rule_files():
    return {rel: read(os.path.join(AGENTS, "files", *rel.split("/"))) for rel in gen.FILES}


def everything():
    d = {"agents/" + k: v for k, v in pages().items()}
    d.update({"files/" + k: v for k, v in rule_files().items()})
    return d


def sandbox_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_", "LOGICPACKS_"))}
    env.update({"PYTHONPATH": ROOT, "HOME": home, "USERPROFILE": home, "LP_HOME": os.path.join(home, "lp"),
                "XDG_CONFIG_HOME": os.path.join(home, ".config"), "APPDATA": os.path.join(home, "AppData"),
                "LPC_NO_BROWSER": "1", "LPC_API_BASE": "http://127.0.0.1:%d" % gen._free_port(),
                "LPC_API_TIMEOUT": "2", "PYTHONIOENCODING": "utf-8"})
    return env


def lpc(*args):
    home = tempfile.mkdtemp(prefix="lpc-agents-test-")
    try:
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=home, env=sandbox_env(home),
                           capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=120)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return r.returncode, r.stdout, r.stderr


# `lpc NAME rest` inside inline code or a console/sh line; rest stops at the end of the span or line
INLINE = re.compile(r"`(lpc(?: [^`\n]*)?)`")
LINE = re.compile(r"^(?:\$ |/run )?(lpc [^\n]*)$", re.M)
PLACEHOLDER = re.compile(r"^[A-Z][A-Z0-9_]*(?:\.\.\.)?$")   # DIR, PROVIDER, WORDS, NAME


def mentions(text):
    """['lpc NAME ...'] written in the text (inline code, command lines, and `/run lpc ...` in prose)."""
    found = [m.group(1) for m in INLINE.finditer(text)]
    found += [m.group(1) for m in LINE.finditer(text)]
    found += [m.group(1) for m in re.finditer(r"`/run (lpc [^`\n]*)`", text)]
    return [f.strip() for f in found]


def strip_quotes(cmd):
    return re.sub(r"'[^']*'|\"[^\"]*\"", "Q", cmd)


def lpc_words(mention):
    """The words of one lpc call: quotes made Q, cut at a pipe, redirect or the next command."""
    words = []
    for w in strip_quotes(mention).split():
        if w in ("|", ">", ">>", "&&", "||", ";"):
            break
        words.append(w)
    return words


FLAG = re.compile(r"(?<![\w-])(--?[A-Za-z][\w-]*)")


def spec_flags(c):
    """Every whole flag token anywhere in a command's spec (options, usage, subcommands, help texts)."""
    return set(FLAG.findall(json.dumps(c)))


def usage_words(c):
    return set(re.findall(r"[A-Za-z][\w-]*", c.get("usage") or ""))


class GeneratedFiles(unittest.TestCase):
    def test_gen_check_passes_on_the_repo(self):
        r = subprocess.run([sys.executable, GEN, "--check"], cwd=ROOT, capture_output=True, text=True, timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("files current", r.stdout)

    def test_gen_check_notices_stale_and_missing_then_repairs(self):
        tmp = tempfile.mkdtemp(prefix="lpc-agents-copy-")
        try:
            copy = os.path.join(tmp, "agents")
            shutil.copytree(AGENTS, copy)
            with open(os.path.join(copy, "files", "AGENTS.md"), "a", encoding="utf-8") as f:
                f.write("- hand edit\n")
            os.remove(os.path.join(copy, "files", "GEMINI.md"))
            p = os.path.join(copy, "codex.md")
            text = read(p)
            with open(p, "w", encoding="utf-8") as f:
                f.write(text.replace("| 5 | `needs_confirm` |", "| 5 | `needs_yes` |"))
            r = subprocess.run([sys.executable, GEN, "--check", "--dir", copy], cwd=ROOT, capture_output=True,
                               text=True, timeout=180)
            self.assertEqual(r.returncode, 1)
            for name in ("files/AGENTS.md", "files/GEMINI.md", "codex.md"):
                self.assertIn("stale: " + name, r.stderr.replace(os.sep, "/"))
            self.assertNotIn("stale: cursor.md", r.stderr)
            r = subprocess.run([sys.executable, GEN, "--dir", copy], cwd=ROOT, capture_output=True, text=True,
                               timeout=180)
            self.assertEqual(r.returncode, 0, r.stderr)
            r = subprocess.run([sys.executable, GEN, "--check", "--dir", copy], cwd=ROOT, capture_output=True,
                               text=True, timeout=180)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_missing_page_is_reported_not_a_traceback(self):
        tmp = tempfile.mkdtemp(prefix="lpc-agents-copy-")
        try:
            copy = os.path.join(tmp, "agents")
            shutil.copytree(AGENTS, copy)
            os.remove(os.path.join(copy, "cursor.md"))
            r = subprocess.run([sys.executable, GEN, "--check", "--dir", copy], cwd=ROOT, capture_output=True,
                               text=True, timeout=180)
            self.assertEqual(r.returncode, 1)
            self.assertIn("missing: cursor.md", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_crlf_checkout_is_not_stale(self):
        tmp = tempfile.mkdtemp(prefix="lpc-agents-copy-")
        try:
            copy = os.path.join(tmp, "agents")
            shutil.copytree(AGENTS, copy)
            shutil.copytree(STAGE, os.path.join(tmp, "site-staging", "lpc", "agents"))
            for d, _, names in os.walk(tmp):
                for n in names:
                    p = os.path.join(d, n)
                    if n.endswith((".md", ".mdc")):
                        with open(p, "rb") as f:
                            data = f.read()
                        with open(p, "wb") as f:
                            f.write(data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            r = subprocess.run([sys.executable, GEN, "--check", "--dir", copy], cwd=ROOT, capture_output=True,
                               text=True, timeout=180)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_gitattributes_keeps_lf(self):
        text = read(os.path.join(ROOT, ".gitattributes"))
        if "docs/lpc/** text eol=lf" in text:       # the public tree's .gitattributes keeps all of docs/lpc LF
            return
        self.assertIn("docs/lpc/agents/** text eol=lf", text)
        self.assertIn("docs/lpc/site-staging/lpc/agents/** text eol=lf", text)

    def test_page_without_markers_is_an_error(self):
        with self.assertRaises(ValueError):
            gen.fill_page("# no markers\n", "| x |\n")

    def test_files_start_from_the_shipped_snippet(self):
        snip = gen.snippet()
        for rel, text in rule_files().items():
            with self.subTest(file=rel):
                self.assertIn(snip.strip(), text)
                self.assertIn(gen.GEN_NOTE, text)
                self.assertIn(schema()["schema"], text)

    def test_exit_table_in_files_and_pages_matches_agent_help(self):
        want = [(e["code"], e["name"]) for e in schema()["exit_codes"]]
        self.assertIn((5, "needs_confirm"), want)
        for name, text in everything().items():
            if name == "agents/README.md":
                continue
            with self.subTest(doc=name):
                rows = re.findall(r"^\| (\d+) \| `([a-z_]+)` \|", text, re.M)
                self.assertEqual([(int(c), n) for c, n in rows], want)

    def test_every_prompting_command_is_listed(self):
        for rel, text in rule_files().items():
            section = text.split("### Commands that ask first", 1)[1].split("### Commands that act at once", 1)[0]
            for name, c in schema()["commands"].items():
                with self.subTest(file=rel, cmd=name):
                    self.assertEqual(("- `lpc %s`:" % name) in section, bool(c.get("prompts")))

    def test_only_commands_with_spec_prompts_ask_first(self):
        cmds = schema()["commands"]
        for rel, text in rule_files().items():
            section = text.split("### Commands that ask first", 1)[1].split("### Commands that act at once", 1)[0]
            for name in re.findall(r"^- `lpc ([a-z-]+)`:", section, re.M):
                with self.subTest(file=rel, cmd=name):
                    self.assertIn(name, cmds)
                    self.assertTrue(cmds[name].get("prompts"), "lpc %s is listed as asking first but its SPEC has no prompts" % name)

    def test_acting_commands_are_listed_and_have_no_exit_5_path(self):
        cmds = schema()["commands"]
        self.assertEqual(set(gen.ACTS_AT_ONCE), {"deploy", "share", "push", "gen"})
        for rel, text in rule_files().items():
            section = text.split("### Commands that act at once", 1)[1]
            for name in gen.ACTS_AT_ONCE:
                with self.subTest(file=rel, cmd=name):
                    self.assertIn("- `lpc %s`:" % name, section)
        code = {"deploy": ("cmd_deploy.py", "ship.py"), "share": ("cmd_share.py", "share.py"),
                "push": ("cmd_push.py", "ship.py"), "gen": ("cmd_gen.py",)}
        for name, mods in code.items():
            self.assertIn(name, cmds)
            for m in mods:
                src = read(os.path.join(LPC, m))
                with self.subTest(cmd=name, module=m):
                    self.assertNotIn("out.confirm(", src)
                    self.assertNotIn("needs_confirm", src)
                    for call in re.findall(r"out\.ask\([^\n]*", src):
                        self.assertIn("default=", call)      # an answer with a default never exits 5

    def test_front_matter(self):
        files = rule_files()
        for rel in (".cursor/rules/lpc.mdc", ".continue/rules/lpc.md"):
            text = files[rel]
            self.assertTrue(text.startswith("---\n"), rel)
            head = text.split("---\n")[1]
            fields = dict(line.split(":", 1) for line in head.strip().splitlines())
            self.assertEqual(fields["alwaysApply"].strip(), "true", rel)
            self.assertTrue(fields["description"].strip(), rel)
        for rel in ("CLAUDE.md", "AGENTS.md", "GEMINI.md", "CONVENTIONS.md"):
            self.assertTrue(files[rel].startswith("<!-- lpc rules for "), rel)


class AgainstAgentHelp(unittest.TestCase):
    def test_agent_help_is_the_real_command(self):
        rc, out, err = lpc("agent-help", "--json")
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertTrue(d["ok"])
        self.assertEqual(d["commands"].keys(), schema()["commands"].keys())

    def test_commands_subcommands_and_flags_exist(self):
        s = schema()
        glob = {g["flag"] for g in s["global_flags"]} | {"-y"}
        seen = set()
        for doc, text in everything().items():
            for m in mentions(text):
                words = lpc_words(m)
                if len(words) < 2:
                    continue
                name = words[1]
                if name.startswith("-") or name == ".":          # `lpc --json`, `lpc .` = the hub
                    name = "hub"
                with self.subTest(doc=doc, mention=m):
                    self.assertIn(name, s["commands"], "%s: lpc %s is not a command" % (doc, name))
                    c = s["commands"][name]
                    seen.add(name)
                    known = spec_flags(c)
                    for w in words[2:]:
                        if w.startswith("-"):
                            flag = w.split("=", 1)[0]
                            self.assertTrue(flag in glob or flag in known, "%s: %s not in lpc %s" % (doc, flag, name))
                    rest = [w for w in words[2:] if not w.startswith("-")]
                    if c.get("subcommands") and rest and not PLACEHOLDER.match(rest[0]) and rest[0] not in (".", "Q"):
                        subs = set()
                        for k in c["subcommands"]:
                            subs |= set(k.split())
                        self.assertTrue(rest[0] in subs or rest[0] in usage_words(c),
                                        "%s: %s is not a subcommand of lpc %s" % (doc, rest[0], name))
        for must in ("agent-help", "gpu", "code", "stop", "spaces", "note", "keys", "login"):
            self.assertIn(must, seen)

    def test_flag_check_wants_whole_tokens(self):
        c = schema()["commands"]["deploy"]
        self.assertIn("--no-verify", spec_flags(c))
        for part in ("--no", "--ver", "--no-verif", "--domai"):
            self.assertNotIn(part, spec_flags(c))
        self.assertEqual(lpc_words("lpc agent-help --agents-md | Add-Content CLAUDE.md"), ["lpc", "agent-help", "--agents-md"])
        self.assertEqual(lpc_words("lpc agent-help --agents-md >> CLAUDE.md"), ["lpc", "agent-help", "--agents-md"])
        sp = schema()["commands"]["spaces"]
        if sp.get("subcommands"):
            self.assertNotIn("l", usage_words(sp))

    def test_mentions_parser_catches_a_bad_flag(self):
        text = "run `lpc code . --jsn` and\n$ lpc nosuch --json\n"
        self.assertEqual(mentions(text), ["lpc code . --jsn", "lpc nosuch --json"])


class Pages(unittest.TestCase):
    def test_each_page_covers_the_contract(self):
        for p, text in pages().items():
            if p == "README.md":
                continue
            with self.subTest(page=p):
                for needle in ("lpc agent-help --json", "--json", "--yes", "--no-open", "needs_confirm", "exits 5",
                               "## Exit codes", gen.START, "](../for-agents.md)", "](README.md)", "## Add the rules file"):
                    self.assertIn(needle, text)
                links = re.findall(r"\]\((files/[^)]+)\)", text)
                self.assertTrue(links, p)

    def test_index_lists_every_page_and_file(self):
        text = pages()["README.md"]
        for p in gen.PAGES:
            self.assertIn("](%s)" % p, text)
        for rel in gen.FILES:
            self.assertIn("](files/%s)" % rel, text)
        self.assertIn("](agents/README.md)", read(os.path.join(ROOT, "docs", "lpc", "README.md")))

    def test_links_resolve(self):
        for doc, text in everything().items():
            base = AGENTS if doc.startswith("agents/") else os.path.join(AGENTS, "files")
            for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text):
                if "://" in target:
                    continue
                with self.subTest(doc=doc, link=target):
                    self.assertTrue(os.path.exists(os.path.normpath(os.path.join(base, target))), target)

    def test_copy_commands_fetch_the_site_copies(self):
        self.assertEqual(set(gen.SITE_NAMES), set(gen.FILES))
        for rel, name in gen.SITE_NAMES.items():
            with self.subTest(file=rel):
                self.assertEqual(read(os.path.join(STAGE, name)), read(os.path.join(AGENTS, "files", *rel.split("/"))))
        self.assertEqual(sorted(os.listdir(STAGE)), sorted(gen.SITE_NAMES.values()))
        for p, text in pages().items():
            with self.subTest(page=p):
                self.assertNotRegex(text, r"(?:cat|cp) docs/lpc/agents/files/")    # the source tree is not installed
                urls = re.findall(re.escape(gen.SITE) + r"([\w.-]+)", text)
                for name in urls:
                    self.assertIn(name, gen.SITE_NAMES.values(), name)
                if p != "README.md":
                    self.assertTrue(urls, p)
                    self.assertIn("```powershell\n", text)
                    self.assertIn("lpc agent-help --agents-md", text)
                    for block in re.findall(r"```powershell\n(.*?)```", text, re.S):
                        self.assertNotRegex(block, r"\bcat\b|\bcp\b|mkdir -p|>>")
                    for block in re.findall(r"```sh\n(.*?)```", text, re.S):
                        for name in re.findall(re.escape(gen.SITE) + r"([\w.-]+)", block):
                            self.assertIn(name, gen.SITE_NAMES.values())

    def test_no_page_calls_allowing_all_of_lpc_safe(self):
        bad = re.compile(r"exit 5 still stops|allowing `lpc` is safe|never turns into a silent|"
                         r"\"allow\": \[\"Bash\(lpc:\*\)\"\]\}", re.I)
        for p, text in pages().items():
            with self.subTest(page=p):
                self.assertIsNone(bad.search(text), bad.search(text) and bad.search(text).group(0))
                if re.search(r"\ballow", text):
                    for name in gen.ACTS_AT_ONCE:
                        self.assertIn("`lpc %s`" % name, text)
        cc = pages()["claude-code.md"]
        self.assertIn('"ask": ["Bash(lpc deploy:*)", "Bash(lpc share:*)", "Bash(lpc push:*)", "Bash(lpc gen:*)"', cc)

    def test_needs_confirm_transcript_is_what_lpc_prints(self):
        rc, out, err = lpc("gpu", "RTX4090", "--json")
        self.assertEqual(rc, 5, err)
        got = json.loads(out)
        self.assertEqual(got["error"]["code"], "needs_confirm")
        block = re.compile(r"```console\n\$ (lpc [^\n]+)\n(.*?)\n\[exit (\d+)\]\n```", re.S)
        for p, text in pages().items():
            if p == "README.md":
                continue
            with self.subTest(page=p):
                shown = block.findall(text)
                self.assertTrue(shown, p)
                for cmd, body, code in shown:
                    self.assertEqual(cmd, "lpc gpu RTX4090 --json")
                    self.assertEqual(int(code), rc)
                    self.assertEqual(json.loads(body), got)

    def test_local_command_the_pages_suggest_works_offline(self):
        rc, out, err = lpc("spaces", "ls", "--offline", "--json")
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["ok"])


class Wording(unittest.TestCase):
    FORBIDDEN = re.compile(r"V" r"PS|\blpd\b|ada|maj" r"boor|tech-realm|rpi" r"drive|x86run|"
                           r"\.cache/|temp_0|account 18|lpqa|\u2014|&mdash;", re.I)

    def test_no_internal_details_or_em_dashes(self):
        texts = dict(everything())
        texts["gen.py"] = read(GEN)
        for name, text in texts.items():
            with self.subTest(doc=name):
                self.assertIsNone(self.FORBIDDEN.search(text), self.FORBIDDEN.search(text) and
                                  self.FORBIDDEN.search(text).group(0))
                self.assertEqual(banned_words.found(text), [])   # hosts, suppliers, private domains (private list)

    def test_no_secrets_shape(self):
        for name, text in everything().items():
            with self.subTest(doc=name):
                self.assertIsNone(re.search(r"sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|lp_[A-Za-z0-9]{24,}", text))


if __name__ == "__main__":
    unittest.main()
