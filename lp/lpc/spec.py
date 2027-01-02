"""The machine-readable command table behind `lpc agent-help`, `lpc agent-help --json`, lp/lpc/llms.txt and the AGENTS.md
snippet (M14b). One source, so the docs cannot drift from the router:

  * the router's command list is lp.lpc.main.COMMANDS (M0);
  * a command module may describe itself with a module-level SPEC dict (lp/lpc/cmd_<name>.py) — that wins;
  * otherwise the entry below is used. tests/test_lpc_agentux.py fails when a registered command has neither.

SPEC keys: summary, usage, args [{name, help, default?}], options [{flag, help}], subcommands {name: summary},
json {field: description} (the success object besides "ok"), exits [error-code names from out.EXIT], prompts (what it
would ask on a TTY, or None), destructive (bool), example.
"""
from . import out

COMMON_EXITS = ["ok", "error", "usage"]

FOLDER_JSON = {
    "kind": "server kind (code | creative | hub)",
    "folder": "absolute folder path",
    "url": "one-time pair link (opens the workspace signed in)",
    "port": "127.0.0.1 port",
    "pid": "server process id",
    "reused": "true when an already running server was reused",
    "ms": "milliseconds until ready",
    "opened": "true when a browser was opened",
}

TABLE = {
    "hub": {
        "summary": "the LogicPacks page for a folder: code, Creative Studio, terminal, Jupyter, agent (also `lpc .`)",
        "usage": "lpc [DIR] | lpc hub [DIR]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [],
        "json": FOLDER_JSON,
        "exits": COMMON_EXITS + ["not_found", "missing_dependency", "timeout", "conflict"],
        "prompts": None,
        "example": "lpc . --no-open --json",
    },
    "code": {
        "summary": "the coding workspace for a folder in the browser; a running one is reused",
        "usage": "lpc code [DIR]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [],
        "json": FOLDER_JSON,
        "exits": COMMON_EXITS + ["not_found", "missing_dependency", "timeout", "conflict"],
        "prompts": None,
        "example": "lpc code . --no-open --json",
    },
    "creative": {
        "summary": "Creative Studio (image and video) for a folder",
        "usage": "lpc creative [DIR]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [],
        "json": FOLDER_JSON,
        "exits": COMMON_EXITS + ["missing_dependency", "timeout", "conflict", "unsupported"],
        "prompts": None,
        "example": "lpc creative . --no-open --json",
    },
    "gpu": {
        "summary": "rent a GPU with your own provider key (or LogicPacks credits) and open a terminal on it",
        "usage": "lpc gpu [GPU] [--open] [-- COMMAND...]",
        "args": [{"name": "GPU", "help": "card name, e.g. RTX4090", "default": "the cheapest free card"}],
        "options": [{"flag": "--open", "help": "show the machine in the hub instead of a terminal"}],
        "json": {"id": "machine id", "gpu": "card", "price_per_hour": "provider price", "ssh": "ssh command",
                 "cost_so_far": "spend when it stopped"},
        "exits": COMMON_EXITS + ["needs_confirm", "missing_dependency", "limit", "not_signed_in", "api_unavailable",
                                 "network", "unsupported"],
        "prompts": "renting (costs money) and, on exit, whether to stop the machine",
        "destructive": True,
        "example": "lpc gpu RTX4090 --yes --json",
    },
    "deploy": {
        "summary": "deploy the folder to Cloudflare with your wrangler login",
        "usage": "lpc deploy [DIR]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [],
        "json": {"url": "deployed address", "project": "Cloudflare project name"},
        "exits": COMMON_EXITS + ["needs_confirm", "missing_dependency", "forbidden", "network", "unsupported"],
        "prompts": "the project name the first time",
        "example": "lpc deploy . --yes --json",
    },
    "push": {
        "summary": "push the folder to GitHub with your gh/git login; makes the repo when missing",
        "usage": "lpc push [DIR]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [],
        "json": {"repo": "owner/name", "url": "repo address", "created": "true when the repo was made"},
        "exits": COMMON_EXITS + ["needs_confirm", "missing_dependency", "forbidden", "network", "unsupported"],
        "prompts": "creating the repo and its visibility",
        "example": "lpc push . --yes --json",
    },
    "share": {
        "summary": "a link to this folder's workspace for a friend (viewer or developer)",
        "usage": "lpc share [DIR] [--domain HOST]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [{"flag": "--domain HOST", "help": "use your own Cloudflare domain"}],
        "json": {"url": "share link", "quick_tunnel": "true when it fell back to a quick tunnel (no LogicPacks API)"},
        "exits": COMMON_EXITS + ["missing_dependency", "api_unavailable", "not_signed_in", "network", "unsupported"],
        "prompts": None,
        "example": "lpc share . --no-open --json",
    },
    "connect": {
        "summary": "connect a Cloudflare or GitHub account (kept in the local key store, never printed); prints a sign-in link"
                   " and code, then waits for the browser sign-in",
        "usage": "lpc connect cloudflare|github",
        "args": [{"name": "SERVICE", "help": "cloudflare | github"}],
        "subcommands": {"cloudflare": "Cloudflare (wrangler OAuth or token)", "github": "GitHub (device flow or token)"},
        "options": [],
        "json": {"service": "cloudflare | github", "account": "account name", "connected": "true when stored"},
        "exits": COMMON_EXITS + ["needs_confirm", "missing_dependency", "network", "unsupported"],
        "prompts": None,
        "example": "lpc connect github --no-open --json",
    },
    "gen": {
        "summary": "make an image or a video from a prompt (own keys or LogicPacks credits)",
        "usage": "lpc gen image|video PROMPT [-o FILE]",
        "args": [{"name": "KIND", "help": "image | video"}, {"name": "PROMPT", "help": "what to make"}],
        "subcommands": {"image": "an image", "video": "a short video"},
        "options": [{"flag": "-o FILE", "help": "where to write it"}],
        "json": {"files": "written file paths", "model": "model used", "credits": "credits spent, if any"},
        "exits": COMMON_EXITS + ["missing_dependency", "limit", "not_signed_in", "api_unavailable", "network",
                                 "unsupported"],
        "prompts": None,
        "example": "lpc gen image \"a red fox\" -o fox.png --json",
    },
    "doctor": {
        "summary": "what this computer has: binaries, keys (never shown), tools, ports, the LogicPacks API",
        "usage": "lpc doctor [--timeout S] [--fetch]",
        "args": [],
        "options": [{"flag": "--timeout S", "help": "seconds for all network checks together (default 1.5)"},
                    {"flag": "--fetch", "help": "first download the native parts this lpc pins (sha256-checked)"}],
        "json": {"checks": "[{group, name, ok, detail}]",
                 "network": "{dns: ok|slow|offline, budget_s, ms}"},
        "exits": COMMON_EXITS + ["network"],      # network: --fetch could not download the pinned native parts
        "prompts": None,
        "example": "lpc doctor --json",
    },
    "update": {
        "summary": "get the newest native binaries for this computer (sha256-checked)",
        "usage": "lpc update [--version V]",
        "args": [],
        "options": [{"flag": "--version V", "help": "a given binaries version"}],
        "json": {"version": "binaries version", "files": "[{name, path}]"},
        "exits": COMMON_EXITS + ["network", "not_found"],
        "prompts": None,
        "example": "lpc update --json",
    },
    "stop": {
        "summary": "stop the local servers of a folder (or all of them, with the hub and Spaces); Windows ends each process tree; a server whose terminal runs this lpc is left running (skipped)",
        "usage": "lpc stop [DIR] [--all] [--kind KIND]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [{"flag": "--all", "help": "every folder"},
                    {"flag": "--kind KIND", "help": "only this kind: hub, code, creative, mail, spaces, jupyter (hub and spaces need --all)"}],
        "json": {"stopped": "[{kind, folder, pid, port}]",
                 "skipped": "[{kind, folder, pid, port, reason}]: servers this lpc runs inside (a terminal of theirs), left running"},
        "exits": COMMON_EXITS,
        "prompts": None,
        "example": "lpc stop --all --json",
    },
    "version": {
        "summary": "lpc and binaries versions",
        "usage": "lpc version",
        "args": [],
        "options": [],
        "json": {"version": "lpc version", "binaries": "binaries version"},
        "exits": ["ok", "usage"],
        "prompts": None,
        "example": "lpc version --json",
    },
    "agent-help": {
        "summary": "this reference: every command, flag, exit code and JSON shape (--json: as a schema)",
        "usage": "lpc agent-help [--llms | --agents-md]",
        "args": [],
        "options": [{"flag": "--llms", "help": "print llms.txt"}, {"flag": "--agents-md", "help": "print the AGENTS.md snippet"}],
        "json": {"schema": "lpc-agent-help/1", "commands": "{name: spec}", "global_flags": "[{flag, help}]",
                 "exit_codes": "[{code, name, meaning}]", "error_shape": "the error object"},
        "exits": COMMON_EXITS,
        "prompts": None,
        "example": "lpc agent-help --json",
    },
    # planned by other milestones; shown once their command is registered in main.COMMANDS
    "login": {
        "summary": "connect your LogicPacks account (device flow: prints a link and code, waits): sign-in, credits, vault keys",
        "usage": "lpc login",
        "args": [],
        "options": [],
        "json": {"handle": "account handle", "credits": "{ai, gpu, studio}"},
        "exits": COMMON_EXITS + ["needs_confirm", "api_unavailable", "network", "timeout"],
        "prompts": None,
        "example": "lpc login --no-open --json",
    },
    "init": {
        "summary": "get a folder ready: sign in when needed (asks first unless --yes), then set the folder up",
        "usage": "lpc init [DIR] [--no-login]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [{"flag": "--no-login", "help": "skip the sign-in"}],
        "json": {"folder": "absolute folder path", "account": "signed_in | offline | skipped | ...",
                 "folder_setup": "what was set up in the folder"},
        "exits": COMMON_EXITS + ["needs_confirm", "api_unavailable", "network"],
        "prompts": None,
        "example": "lpc init . --no-open --json",
    },
    "logout": {
        "summary": "forget this computer's LogicPacks sign-in (and switch its key off on the account when the API answers)",
        "usage": "lpc logout",
        "args": [],
        "options": [],
        "json": {"was_signed_in": "true when there was a sign-in", "handle": "account handle or null",
                 "key_switched_off": "true when the key was switched off on the account"},
        "exits": COMMON_EXITS,
        "prompts": None,
        "example": "lpc logout --json",
    },
    "whoami": {
        "summary": "who this computer is on LogicPacks: handle, plan, AI / Studio / GPU credits, key names (never values)",
        "usage": "lpc whoami [--cached]",
        "args": [],
        "options": [{"flag": "--cached", "help": "no network: what lpc knew last"}],
        "json": {"signed_in": "bool", "handle": "account handle", "plan": "plan name", "credits": "{ai, studio, gpu}"},
        "exits": COMMON_EXITS + ["not_signed_in", "api_unavailable"],
        "prompts": None,
        "example": "lpc whoami --json",
    },
    "credits": {
        "summary": "your LogicPacks credits: AI, Studio and GPU (the credits part of lpc whoami)",
        "usage": "lpc credits [--cached]",
        "args": [],
        "options": [{"flag": "--cached", "help": "no network: what lpc knew last"}],
        "json": {"handle": "account handle", "plan": "plan name", "credits": "{ai, studio, gpu}"},
        "exits": COMMON_EXITS + ["not_signed_in", "api_unavailable"],
        "prompts": None,
        "example": "lpc credits --json",
    },
    "spaces": {
        "summary": "your spaces (notes): list, open, search, new",
        "usage": "lpc spaces ls|open|search|new ...",
        "args": [],
        "subcommands": {"ls": "list spaces", "open": "open one", "search": "search notes", "new": "make a space"},
        "options": [],
        "json": {"spaces": "[{name, notes}]"},
        "exits": COMMON_EXITS + ["not_found", "conflict", "not_signed_in", "api_unavailable", "forbidden"],
        "prompts": None,
        "example": "lpc spaces ls --json",
    },
    "mail": {
        "summary": "the email workspace for a folder (IMAP/SMTP or Gmail/Outlook sign-in kept in the local key store)",
        "usage": "lpc mail [DIR]",
        "args": [{"name": "DIR", "help": "folder", "default": "."}],
        "options": [],
        "json": FOLDER_JSON,
        "exits": COMMON_EXITS + ["missing_dependency", "timeout", "conflict", "unsupported"],
        "prompts": None,
        "example": "lpc mail . --no-open --json",
    },
    "note": {
        "summary": "add, read and search notes in a space",
        "usage": "lpc note add|read|search ...",
        "args": [],
        "options": [],
        "json": {"note": "{space, slug, text}"},
        "exits": COMMON_EXITS + ["not_found", "conflict", "not_signed_in", "api_unavailable", "forbidden"],
        "prompts": None,
        "example": "lpc note search \"deploy\" --json",
    },
}

REQUIRED_KEYS = ("summary", "usage", "json", "exits")


def registered():
    """The router's command names, in its order (agent-help included even before the router lists it)."""
    from . import main
    names = list(getattr(main, "COMMANDS", ()))
    if "agent-help" not in names:
        names.append("agent-help")
    return names


def get(name):
    """The spec of `lpc <name>`: the module's SPEC when it has one, else TABLE's entry, else None."""
    try:
        import importlib
        mod = importlib.import_module("lp.lpc.cmd_" + name.replace("-", "_"))
        s = getattr(mod, "SPEC", None)
        if isinstance(s, dict):
            base = dict(TABLE.get(name) or {})
            base.update(s)
            return base
    except ImportError:
        pass
    s = TABLE.get(name)
    return dict(s) if s else None


def schema():
    """Everything agent-help knows, as one JSON-able object."""
    cmds = {}
    for n in registered():
        s = get(n)
        if s is None:
            s = {"summary": "(not documented yet)", "usage": "lpc %s" % n, "json": {}, "exits": COMMON_EXITS}
        s.setdefault("args", [])
        s.setdefault("options", [])
        s.setdefault("prompts", None)
        s.setdefault("destructive", False)
        cmds[n] = s
    return {
        "schema": "lpc-agent-help/1",
        "program": "lpc",
        "default_command": "hub (`lpc` or `lpc DIR`)",
        "global_flags": [{"flag": f, "help": h} for f, h in out.GLOBAL_FLAGS],
        "env": {"LPC_JSON": "=1 same as --json", "LPC_YES": "=1 same as --yes", "LPC_NO_INPUT": "=1 same as --no-input",
                "LPC_NO_BROWSER": "=1 same as --no-open", "LPC_API_BASE": "LogicPacks API base URL",
                "LP_HOME": "state folder (default ~/.logicpacks)"},
        "exit_codes": [{"code": c, "name": n, "meaning": m} for n, (c, m) in out.EXIT.items()],
        "success_shape": {"ok": True, "...": "command fields (see commands.<name>.json)"},
        "error_shape": {"ok": False, "command": "name", "exit_code": "int",
                        "error": {"code": "exit code name", "message": "what went wrong", "hint": "what to do (optional)"}},
        "rules": [
            "With --json, stdout is exactly one JSON object; logs and progress go to stderr.",
            "lpc never prompts when stdin is not a TTY, with --no-input or with --json: it exits 5 (needs_confirm) instead.",
            "Pass --yes to accept confirms (renting a GPU, creating a repo, deleting); nothing else is assumed.",
            "Keys and tokens are never printed; refer to them by name.",
        ],
        "commands": cmds,
    }
