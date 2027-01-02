"""`lpc tool`: one agent tool call for lpws (conntools.py). The request comes in $LPC_TOOL_REQ or on stdin; the answer is one
JSON line {"ok": true, "result": ...} or {"ok": false, "error": "..."}. Exit 0 / 1."""
import json
import sys

from . import conntools

SPEC = {
    "summary": "(for the workspace agent) run one Cloudflare/GitHub connection tool: the JSON request in $LPC_TOOL_REQ or on stdin;"
               " deletes run only with confirmed=true, which lpws sets after the person confirms on the card",
    "usage": "lpc tool < {\"name\": TOOL, \"args\": {...}, \"cwd\": DIR}",
    "args": [],
    "options": [{"flag": "--list", "help": "the tools that need a confirm"}],
    "json": {"result": "the tool's answer", "error": "why it did not run (with ok false)"},
    "exits": ["ok", "error", "usage"],
    "prompts": None,
    "example": "echo '{\"name\": \"cf_zones_list\"}' | lpc tool",
}


def run(argv):
    bad = [a for a in argv if a != "--list"]
    if bad:                      # the request comes on stdin / $LPC_TOOL_REQ; anything on the command line is a usage error
        from . import out
        raise out.Fail("usage", "unknown argument %s" % out.shown_arg(bad[0]), hint="lpc tool --list, or the JSON request on stdin")
    if "--list" in argv:
        sys.stdout.write(json.dumps({"ok": True, "destructive": sorted(conntools.DESTRUCTIVE)}) + "\n")
        return 0
    return conntools.main_stdin()
