"""`lpc agent-help [--json | --llms | --agents-md]`: a compact reference for coding agents, generated from lp/lpc/spec.py
(itself checked against the router's command list), so it cannot go stale.

  python -m lp.lpc.cmd_agent_help --write   regenerates lp/lpc/llms.txt and lp/lpc/AGENTS-snippet.md (tests fail when stale)
"""
import os
import sys

from . import out, spec

HERE = os.path.dirname(os.path.abspath(__file__))
LLMS_FILE = os.path.join(HERE, "llms.txt")
AGENTS_FILE = os.path.join(HERE, "AGENTS-snippet.md")


def _fields(d):
    return ", ".join("%s" % k for k in d) if d else "-"


def text(s=None):
    s = s or spec.schema()
    L = ["lpc agent reference (%s). Global flags work on every command, in any position:" % s["schema"]]
    for f in s["global_flags"]:
        L.append("  %-11s %s" % (f["flag"], f["help"]))
    L.append("Success (--json): {\"ok\": true, ...fields}. Error: {\"ok\": false, \"exit_code\": N, "
             "\"error\": {\"code\", \"message\", \"hint\"}}.")
    L.append("")
    L.append("Commands (fields = the --json success object):")
    for n, c in s["commands"].items():
        L.append("  %s" % c["usage"])
        L.append("      %s" % c["summary"])
        for o in c.get("options") or []:
            L.append("      %-14s %s" % (o["flag"], o["help"]))
        L.append("      json: %s" % _fields(c.get("json")))
        extra = [e for e in c.get("exits") or [] if e not in ("ok", "error", "usage")]
        if extra:
            L.append("      exits: %s" % ", ".join("%d %s" % (out.CODE[e], e) for e in extra))
        if c.get("prompts"):
            L.append("      confirm: %s (--yes, else exit 5 when not on a TTY)" % c["prompts"])
    L.append("")
    L.append("Exit codes:")
    for e in s["exit_codes"]:
        L.append("  %-4d %-19s %s" % (e["code"], e["name"], e["meaning"]))
    L.append("")
    for r in s["rules"]:
        L.append("- " + r)
    return "\n".join(L) + "\n"


def llms(s=None):
    """llms.txt for lpc (shipped in the package as lp/lpc/llms.txt and served on the site)."""
    s = s or spec.schema()
    L = ["# lpc", "",
         "> lpc is LogicPacks on your own computer: `lpc .` opens a folder's workspace (code, Creative Studio, terminal,"
         " agent) in the browser from a local server. It works with your own AI keys and local models; LogicPacks"
         " credits turn on when you sign in. Install: `pipx install logicpacks` (gives `lpc`).", "",
         "## Driving lpc from an agent", "",
         "- Add `--json` to any command: stdout is exactly one JSON object, logs go to stderr.",
         "- lpc never prompts without a TTY; a step that needs a confirm exits 5. Rerun with `--yes` only when the"
         " person asked for that action.",
         "- Add `--no-open` so lpc prints links instead of opening a browser.",
         "- `lpc agent-help --json` prints this whole reference as a schema.",
         "- Errors: `{\"ok\": false, \"exit_code\": N, \"error\": {\"code\": \"...\", \"message\": \"...\", \"hint\": \"...\"}}`.",
         "", "## Global flags", ""]
    for f in s["global_flags"]:
        L.append("- `%s`: %s" % (f["flag"], f["help"]))
    L += ["", "## Commands", ""]
    for n, c in s["commands"].items():
        line = "- `%s`: %s." % (c["usage"], c["summary"])
        if c.get("json"):
            line += " JSON: %s." % ", ".join("`%s`" % k for k in c["json"])
        if c.get("prompts"):
            line += " Confirms: %s (`--yes`)." % c["prompts"]
        L.append(line)
    L += ["", "## Exit codes", ""]
    for e in s["exit_codes"]:
        L.append("- %d `%s`: %s" % (e["code"], e["name"], e["meaning"]))
    L += ["", "## Optional", "",
          "- [lp CLI and packs](https://logicpacks.io/llms.txt): the rest of LogicPacks for agents",
          "- [Setup](https://logicpacks.io/setup.md)", ""]
    return "\n".join(L)


def agents_md(s=None):
    """A short block people paste into their AGENTS.md / CLAUDE.md."""
    s = s or spec.schema()
    names = ", ".join("`lpc %s`" % n for n in s["commands"] if n not in ("hub", "version", "agent-help"))
    return "\n".join([
        "## lpc (LogicPacks local workspace)",
        "",
        "- Run lpc with `--json --no-open`: stdout is one JSON object; read `ok`, and on failure `error.code` and `error.hint`.",
        "- Never answer prompts: without a TTY lpc exits 5 (`needs_confirm`). Add `--yes` only for an action I asked for"
        " (renting a GPU costs money; deploy/push publish).",
        "- Exit codes: 0 ok, 1 error, 2 usage, 3 not signed in (`lpc login`), 4 LogicPacks API down (own keys still work),"
        " 5 needs confirm, 6 not found, 7 out of credits/limit, 8 busy, 9 missing tool or key, 10 not in this build.",
        "- `lpc code . --no-open --json` gives a `url` for the folder's workspace; `lpc stop` stops it.",
        "- Commands: %s. Full reference: `lpc agent-help` (or `--json`)." % names,
        "- Never print keys; lpc keeps them in the local key store.",
        "",
    ])


def run(argv):
    mode = "text"
    for a in argv:
        if a == "--llms":
            mode = "llms"
        elif a == "--agents-md":
            mode = "agents"
        elif a == "--json":
            os.environ["LPC_JSON"] = "1"
        else:
            raise out.Fail("usage", "unknown option %s" % out.shown_arg(a), hint="lpc agent-help [--json | --llms | --agents-md]")
    s = spec.schema()
    if out.json_mode():
        out.emit(s)
        return 0
    sys.stdout.write({"text": text, "llms": llms, "agents": agents_md}[mode](s))
    return 0


def write_files():
    s = spec.schema()
    for p, body in ((LLMS_FILE, llms(s)), (AGENTS_FILE, agents_md(s))):
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        print("wrote %s" % p)


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        write_files()
    else:
        sys.exit(out.run("agent-help", run, out.strip_globals(sys.argv[1:])))
