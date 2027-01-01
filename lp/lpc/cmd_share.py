"""`lpc share`: lp/lpc/share.py does the work (kept out of this module so `lpc agent-help` stays light)."""

PASS_GLOBALS = ("--json", "--yes")
SPEC = {
    "summary": "a link to this folder's workspace for a friend, served from this computer through a Cloudflare tunnel (runs until Ctrl-C or --stop)",
    "usage": "lpc share [DIR] [--domain HOST] [--role viewer|developer|full] [--name NAME] | lpc share [DIR] --stop | --people | --approve ID | --kick ID | --invite ROLE",
    "args": [{"name": "DIR", "help": "folder", "default": "."}],
    "options": [
        {"flag": "--domain HOST", "help": "your own host name: tunnel + DNS made in YOUR Cloudflare account (lpc connect cloudflare), removed on stop"},
        {"flag": "--role ROLE", "help": "which one-time link to print: viewer (read only), developer (shell + edits after you let them in), full; default: a viewer and a developer link"},
        {"flag": "--name NAME", "help": "who the link is for (shown in People)"},
        {"flag": "--stop", "help": "end the link (the tunnel, and its DNS record with --domain)"},
        {"flag": "--people", "help": "who joined, who waits to be let in"},
        {"flag": "--approve ID", "help": "let a waiting developer in"},
        {"flag": "--kick ID", "help": "remove someone now (their sign-in ends)"},
        {"flag": "--invite ROLE", "help": "one more one-time link while the share runs"},
    ],
    "json": {"url": "the share address (https)", "mode": "named (our domain) | quick (trycloudflare, temporary) | domain (yours)",
             "note": "plain line when the link is temporary, else null", "why": "why there is no link of ours (sign-in, API down), or null",
             "links": "{role: one-time link}", "folder": "absolute folder path",
             "people": "--people: [{id, name, level, state, waiting}]", "stopped": "--stop: true when a share was ended"},
    "exits": ["ok", "error", "usage", "not_found", "conflict", "missing_dependency", "network", "timeout", "interrupted"],
    "prompts": None,
    "destructive": False,
    "example": "lpc share . --json",
}


def run(argv):
    from .share import run as _run
    return _run(argv)
