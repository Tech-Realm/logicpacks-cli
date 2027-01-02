"""lpc: LogicPacks on your own computer.

  lpc [.|DIR]            the LogicPacks page for this folder (code, Creative Studio, terminal, agent)
  lpc code [DIR]         the coding workspace for the folder, in the browser (a running one is reused)
  lpc creative [DIR]     Creative Studio (image and video) for the folder
  lpc gpu [GPU]          rent a GPU with your own provider key and open a terminal on it
  lpc deploy             deploy the folder to Cloudflare (your wrangler login)
  lpc push               push the folder to GitHub (makes the repo when missing)
  lpc share              a link to this folder's workspace for a friend
  lpc connect cloudflare|github|ls|rm   your own Cloudflare / GitHub, kept in the local key store
  lpc keys add|ls|rm PROVIDER       your own provider keys (OpenAI, Replicate, Vast, ...) in the local vault, never shown
  lpc gen image|video PROMPT
  lpc mail [DIR]         the Email workspace: inbox, read, reply, send (with a confirm); lpc mail --help
  lpc approve CODE       allow (or deny) what an AI agent asked for, like attaching a file; lpc approvals ls|token|revoke
  lpc doctor             what this computer has: binaries, keys (never shown), tools, ports, the LogicPacks API
  lpc update             get the newest binaries
  lpc stop [DIR|--all]   stop the servers of a folder (or every one)
  lpc login              sign in to LogicPacks (browser; --no-open on ssh boxes): credits for AI, Studio, GPU
  lpc logout             forget the sign-in on this computer
  lpc whoami             who, plan, AI / Studio / GPU credits (--json)
  lpc credits            just your credits: AI, Studio, GPU (3 signed out, 4 API down)
  lpc init [DIR]         sign in if needed and set the folder up
  lpc spaces [ls|open|search|new]  your spaces of notes (work offline)
  lpc note search TEXT    find notes (ls, read, new, edit, comment too)
  lpc version            versions
  lpc tool               (for the workspace agent) one Cloudflare/GitHub tool call, JSON in and out
  lpc agent-help         every command, flag, exit code and JSON shape, for coding agents (--json: a schema)

Options for every command: --json (one JSON object on stdout), --yes (accept confirms), --no-input (never prompt),
--no-open (print links, open no browser). Exit codes and JSON shapes: lpc agent-help.
"""
import os
import sys

from . import out, preflight

COMMANDS = ("code", "creative", "gpu", "deploy", "push", "share", "connect", "gen", "doctor", "update", "stop", "version", "hub",
            "login", "logout", "whoami", "credits", "init", "spaces", "note", "agent-help", "tool", "mail", "keys",
            "approve", "approvals")


def _version_text():
    from lp import __version__
    from . import binaries
    return "lpc %s (binaries %s)" % (__version__, binaries.version())


def _cmd(name):
    """The module behind `lpc <name>`: lp/lpc/cmd_<name>.py with run(argv) -> exit code."""
    import importlib
    return importlib.import_module("lp.lpc.cmd_" + name.replace("-", "_"))


# Commands whose own argv handling has no --help: `lpc <cmd> --help` prints their agent-help entry instead (lp/lpc/spec.py),
# so every command answers --help / -h with exit 0 (tests/lpc_e2e/test_e2e_command_matrix.py checks each one).
SPEC_HELP = ("hub", "code", "doctor", "update", "stop", "version", "agent-help", "tool")


def _wants_help(argv):
    """-h / --help before any bare `--` (what follows `--` belongs to a remote command)."""
    i = argv.index("--") if "--" in argv else len(argv)
    return any(a in ("-h", "--help") for a in argv[:i])


def _spec_help_text(s):
    L = ["usage: %s" % s.get("usage", ""), "", s.get("summary", "")]
    if s.get("args"):
        L += ["", "arguments:"]
        for a in s["args"]:
            L.append("  %-14s %s%s" % (a["name"], a.get("help", ""), " (default: %s)" % a["default"] if a.get("default") else ""))
    if s.get("subcommands"):
        L += ["", "subcommands:"] + ["  %-14s %s" % (k, v) for k, v in s["subcommands"].items()]
    if s.get("options"):
        L += ["", "options:"] + ["  %-14s %s" % (o["flag"], o.get("help", "")) for o in s["options"]]
    L += ["", "global flags: --json, --yes, --no-input, --no-open"]
    if s.get("json"):
        L.append("--json fields: %s" % ", ".join(s["json"]))
    if s.get("exits"):
        L.append("exit codes: %s" % ", ".join("%d %s" % (out.CODE[e], e) for e in s["exits"] if e in out.CODE))
    if s.get("example"):
        L.append("example: %s" % s["example"])
    return "\n".join(L)


def _spec_help(name):
    def show(argv):
        from . import spec
        s = spec.get(name) or {"summary": "", "usage": "lpc %s" % name}
        out.emit({"command": name, "help": _spec_help_text(s), "usage": s.get("usage"), "exits": s.get("exits") or []},
                 human=lambda d: d["help"])
        return 0
    return show


def _usage(msg):
    raise out.Fail("usage", msg, hint="lpc --help, or lpc agent-help for every command")


def _version(argv):
    from lp import __version__
    from . import binaries
    if argv:
        _usage("unknown option %s" % out.shown_arg(argv[0]))
    out.emit({"version": __version__, "binaries": binaries.version()}, human=lambda d: _version_text())
    return 0


def _help(argv):
    out.emit({"help": __doc__.strip()}, human=lambda d: d["help"])
    return 0


def _route(argv):
    """(name, fn, rest) for argv (global flags already stripped)."""
    if argv[:1] in (["--version"], ["-V"]):
        return "version", _version, argv[1:]
    if argv[:1] in (["-h"], ["--help"], ["help"]):
        return "help", _help, argv[1:]
    if not argv or (argv[0] not in COMMANDS):
        if argv and argv[0].startswith("-"):
            return "lpc", lambda a: _usage("unknown option %s" % out.shown_arg(argv[0])), []
        if argv and not os.path.isdir(argv[0]):
            return "lpc", lambda a: _usage("no command or folder %r" % out.shown_arg(argv[0])), []
        if _wants_help(argv):
            return "hub", _spec_help("hub"), []
        return "hub", lambda a: _run_cmd("hub", a), argv
    if argv[0] in SPEC_HELP and _wants_help(argv[1:]):
        return argv[0], _spec_help(argv[0]), []
    if argv[0] == "version":
        return "version", _version, argv[1:]
    name = argv[0]
    if name == "code":
        return name, lambda a: _reuse_or_run("code", a), argv[1:]
    return name, lambda a: _run_cmd(name, a), argv[1:]


def _reuse_or_run(name, argv):
    """`lpc code DIR`: a live server for the folder is reused without the heavy imports (lp/lpc/fast.py)."""
    from . import fast
    rc = fast.try_reuse(name, argv)
    return _run_cmd(name, argv) if rc is None else rc


def _run_cmd(name, argv):
    """cmd_<name>.run(argv); global flags the module lists in PASS_GLOBALS go back into its argv (before any `--`)."""
    mod = _cmd(name)
    want = getattr(mod, "PASS_GLOBALS", ())
    extra = out.passthrough(want) if isinstance(want, (tuple, list)) else []
    argv = list(argv)
    i = argv.index("--") if "--" in argv else len(argv)
    return mod.run(argv[:i] + extra + argv[i:])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    out.fix_nul_stdin()
    out.set_argv(argv)
    argv = out.strip_globals(argv)
    name, fn, rest = preflight.guard(*_route(argv))  # owner-wire: M0 (lp/lpc/preflight.py: bad options fail before any server starts)
    return out.run(name, fn, rest)


def entry():
    sys.exit(main())


if __name__ == "__main__":
    entry()
