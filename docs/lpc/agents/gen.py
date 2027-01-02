#!/usr/bin/env python3
"""Builds the drop-in agent rule files in docs/lpc/agents/files/ and the exit code tables in docs/lpc/agents/*.md.

Sources: lp/lpc/AGENTS-snippet.md (the short block lpc ships) and the real `lpc agent-help --json` (run through the
router in a throwaway home with the LogicPacks API pointed at a closed port, so nothing on this computer is read).

  python docs/lpc/agents/gen.py                 write the files
  python docs/lpc/agents/gen.py --check         exit 1 and list the files that are stale (writes nothing)
  python docs/lpc/agents/gen.py --dir DIR ...   work on a copy of docs/lpc/agents (tests use this)

It also writes the site copies of the rules files (flat names, served at https://logicpacks.io/lpc/agents/ by the site
owner; nothing is deployed from here) to docs/lpc/site-staging/lpc/agents/, next to the llms files.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
SNIPPET = os.path.join(ROOT, "lp", "lpc", "AGENTS-snippet.md")

GEN_NOTE = "Generated from lpc agent-help; do not edit by hand."

# file under files/ -> (product, front matter or None)
FILES = {
    "CLAUDE.md": ("Claude Code", None),
    "AGENTS.md": ("Codex", None),
    "GEMINI.md": ("Gemini CLI", None),
    ".cursor/rules/lpc.mdc": ("Cursor", [
        "description: How to drive the lpc CLI (LogicPacks local workspace) from the agent",
        "globs:",
        "alwaysApply: true",
    ]),
    "CONVENTIONS.md": ("Aider", None),
    ".continue/rules/lpc.md": ("Continue", [
        "name: lpc",
        "description: How to drive the lpc CLI (LogicPacks local workspace) from the agent",
        "alwaysApply: true",
    ]),
}

# file under files/ -> its name on the site (https://logicpacks.io/lpc/agents/NAME); flat, no dot folders
SITE = "https://logicpacks.io/lpc/agents/"
SITE_NAMES = {
    "CLAUDE.md": "CLAUDE.md",
    "AGENTS.md": "AGENTS.md",
    "GEMINI.md": "GEMINI.md",
    ".cursor/rules/lpc.mdc": "cursor-lpc.mdc",
    "CONVENTIONS.md": "CONVENTIONS.md",
    ".continue/rules/lpc.md": "continue-lpc.md",
}

# commands that never stop at exit 5: they do their work as soon as they are called (checked against the code by
# tests/test_docs_lpc_agents.py: no out.confirm/out.ask/needs_confirm on their path)
ACTS_AT_ONCE = {
    "deploy": "deploys the folder live to the person's Cloudflare account (and points DNS at it with `--domain`)",
    "share": "opens a public link to this computer's workspace (a viewer link and a developer link with a shell)",
    "push": "creates the GitHub repo when there is none (private unless told otherwise) and pushes to it",
    "gen": "spends LogicPacks credits, or the person's own provider key, on every image or video",
}

# the pages that carry a generated exit code table between these markers
PAGES = ("claude-code.md", "codex.md", "cursor.md", "gemini-cli.md", "aider-continue.md")
START, END = "<!-- gen:exit-codes -->", "<!-- /gen:exit-codes -->"


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def agent_help():
    """The schema printed by the real `lpc agent-help --json` (without the ok/command/exit_code envelope)."""
    home = tempfile.mkdtemp(prefix="lpc-agents-gen-")
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_", "LOGICPACKS_"))}
        env.update({"PYTHONPATH": ROOT, "HOME": home, "USERPROFILE": home, "LP_HOME": os.path.join(home, "lp"),
                    "XDG_CONFIG_HOME": os.path.join(home, ".config"), "APPDATA": os.path.join(home, "AppData"),
                    "LPC_NO_BROWSER": "1", "LPC_API_BASE": "http://127.0.0.1:%d" % _free_port(),
                    "LPC_API_TIMEOUT": "2", "PYTHONIOENCODING": "utf-8"})
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "agent-help", "--json"], cwd=ROOT, env=env,
                           capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=120)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    if r.returncode != 0:
        raise SystemExit("lpc agent-help --json failed (exit %d): %s" % (r.returncode, r.stderr.strip()[-400:]))
    d = json.loads(r.stdout)
    for k in ("ok", "command", "exit_code"):
        d.pop(k, None)
    return d


def snippet():
    with open(SNIPPET, encoding="utf-8") as f:
        return f.read().strip() + "\n"


def _cell(s):
    return s.replace("|", "/").replace("\n", " ")


def exit_table(schema):
    L = ["| Code | Name | Meaning |", "| --- | --- | --- |"]
    for e in schema["exit_codes"]:
        L.append("| %d | `%s` | %s |" % (e["code"], e["name"], _cell(e["meaning"])))
    return "\n".join(L) + "\n"


def rules_body(schema, snip):
    """The shared text of every rule file: the shipped snippet, then the parts an agent needs from agent-help."""
    L = [snip.rstrip(), "",
         "### Before the first lpc call",
         "",
         "- Run `lpc agent-help --json` once: it lists every command, flag, JSON field and exit code of the lpc installed here.",
         "- Global flags (any position, any command): %s." % ", ".join("`%s`" % g["flag"] for g in schema["global_flags"]),
         "- Read the exit code first, then `ok`. `error.code` is the name of the exit code; `error.hint` is the next step.",
         "",
         "### Exit codes",
         "",
         exit_table(schema).rstrip(),
         "",
         "### Commands that ask first",
         "",
         "At a terminal these ask. Without one they never wait for an answer: a step that needs a yes exits 5"
         " (`needs_confirm`), and the rest take the safe default named here. On exit 5, ask the person and rerun with"
         " `--yes` only when they say yes:",
         ""]
    for name, c in schema["commands"].items():
        if c.get("prompts"):
            L.append("- `lpc %s`: %s" % (name, c["prompts"]))
    L += ["",
          "### Commands that act at once",
          "",
          "These never stop at exit 5: they run as soon as they are called, with or without `--yes`. Run them only when"
          " the person asked for that exact action, and keep them off any allow list that skips the agent's own approval:",
          ""]
    for name, what in ACTS_AT_ONCE.items():
        L.append("- `lpc %s`: %s" % (name, what))
    return "\n".join(L) + "\n"


def build_files(schema, snip):
    body = rules_body(schema, snip)
    out = {}
    for rel, (product, front) in FILES.items():
        head = []
        if front:
            head += ["---"] + front + ["---", ""]
        head.append("<!-- lpc rules for %s (%s). %s -->" % (product, schema["schema"], GEN_NOTE))
        head.append("")
        out[rel] = "\n".join(head) + body
    return out


def fill_page(text, table):
    """Replace the generated exit code table between the markers; ValueError when the markers are missing."""
    i, j = text.find(START), text.find(END)
    if i < 0 or j < i:
        raise ValueError("missing %s ... %s" % (START, END))
    return text[:i + len(START)] + "\n" + table + text[j:]


def stage_dir(agents_dir):
    """docs/lpc/site-staging/lpc/agents next to agents_dir (a copy made with --dir gets its own)."""
    return os.path.join(os.path.dirname(agents_dir), "site-staging", "lpc", "agents")


def expected(agents_dir, schema=None, snip=None):
    """({absolute path: wanted content}, [missing hand-written pages]) for every generated file and page."""
    schema = schema or agent_help()
    snip = snip if snip is not None else snippet()
    want, missing = {}, []
    for rel, body in build_files(schema, snip).items():
        want[os.path.join(agents_dir, "files", *rel.split("/"))] = body
        want[os.path.join(stage_dir(agents_dir), SITE_NAMES[rel])] = body
    table = exit_table(schema)
    for p in PAGES:
        path = os.path.join(agents_dir, p)
        text = _read(path)
        if text is None:
            missing.append(path)
        else:
            want[path] = fill_page(text, table)
    return want, missing


def _read(path):
    """The file's text with line endings made \\n (a CRLF checkout is not stale), or None when it is missing."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def main(argv):
    check, agents_dir = False, HERE
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--check":
            check = True
        elif a == "--dir" and args:
            agents_dir = os.path.abspath(args.pop(0))
        else:
            print("usage: gen.py [--check] [--dir DIR]", file=sys.stderr)
            return 2
    want, missing = expected(agents_dir)
    stale = [p for p, body in sorted(want.items()) if _read(p) != body]
    for p in missing:
        print("missing: %s (a hand-written page: restore it from git)" % os.path.relpath(p, agents_dir), file=sys.stderr)
    if check:
        for p in stale:
            print("stale: %s" % os.path.relpath(p, agents_dir), file=sys.stderr)
        if stale or missing:
            print("run: python docs/lpc/agents/gen.py", file=sys.stderr)
            return 1
        print("ok: %d files current" % len(want))
        return 0
    for p in stale:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(want[p])
        print("wrote %s" % os.path.relpath(p, agents_dir))
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
