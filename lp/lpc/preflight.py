"""Check a command line against the command's SPEC before the command does anything (round 3: `lpc . --bogus`).

hub, code, creative, mail, share and gpu start servers, tunnels or rentals; their own option checks used to run late (or
not at all on the reuse fast path). The router wraps them (lp/lpc/main.py, one line) so a bad command line ends with exit 2
(usage), a `usage: ...` line on stderr and, with --json, the one JSON error object, before any child process starts or any
lock/state file is written.

What is accepted comes from the command's SPEC (lp.lpc.spec.get: the module's SPEC, else spec.TABLE), read only:
  * options: each SPEC option's first word is the flag; a second word means it takes a value (`--port N`, `--domain HOST`);
    `--flag=value` works too. EXTRA below lists the few flags a command parses that its SPEC does not list (yet).
  * positionals: at most len(SPEC args) (each of these commands takes one optional DIR / GPU).
  * a first word in SPEC subcommands (`lpc gpu ls`, `lpc mail send`) or in SUBS below (the aliases the commands dispatch
    on but their SPECs do not list: `lpc gpu list|offers`, `lpc mail summarize|presets`) hands over to the command as is:
    subcommands check their own options and start no servers.
  * creative, share and gpu parse with argparse, which takes a unique prefix of a long option (`--max` for --max-price);
    the preflight takes the same prefixes for them (ABBREV), so it is not narrower than the command.
  * `--` ends the check (what follows belongs to the command: `lpc gpu -- nvidia-smi`); -h/--help passes through.
Global flags (--json, --yes, --no-input, --no-open) were stripped by the router already.
Light: os/sys only until a command line actually has an option or a second word in it, so `lpc code .` stays fast.
"""
import sys

STRICT = ("hub", "code", "creative", "mail", "share", "gpu")

# flags a command parses today but its SPEC (owned by the command's owner) does not list
EXTRA = {
    "hub": ("--kind KIND",),           # lp/lpc/cmd_hub.py run()
    "gpu": ("--disk N", "--terminal", "--bring-back", "--no-bring-back"),   # lp/gpurent/cli.py _p_start() (M17 modes)
}
# subcommand words a command dispatches on that its SPEC subcommands do not list (aliases); the drift guard in
# tests/test_lpc_preflight.py checks these against lp/gpurent/cli.py SUBS and the words lp/lpc/cmd_mail.py run() compares
SUBS = {
    "gpu": ("list", "offers", "help", "_keep"),        # _keep: the hidden keeper of a --move (M17)
    "mail": ("summarize", "presets", "help"),
}
# leading words a command takes that are neither a subcommand nor a positional (`lpc mail open [DIR]`)
WORDS = {"mail": ("open",)}
# commands whose own parser is argparse (allow_abbrev on): a unique prefix of a long option is that option
ABBREV = ("creative", "share", "gpu")
HELP = ("-h", "--help")
NUMERIC = {"N": float, "MIN": int}


def _flags(s, name):
    """{flag: metavar or None} for command `name` from its spec `s` plus EXTRA."""
    got = {}
    for o in list(s.get("options") or []) + [{"flag": f} for f in EXTRA.get(name, ())]:
        words = str(o.get("flag") or "").split()
        if not words or not words[0].startswith("-") or words[0] == "--":
            continue
        meta = words[1] if len(words) > 1 and not words[1].startswith("-") and words[1] != "|" else None
        for f in words[0].split("|"):                    # "--sync|--note|--move": each one is a flag
            if f.startswith("-"):
                got[f] = meta
    return got


def problem(name, argv, spec_of=None):
    """The usage problem in argv for `lpc <name>` as a message, or None when it is fine. spec_of(name) -> spec dict."""
    if name not in STRICT:
        return None
    argv = list(argv)
    if "--" in argv:
        argv = argv[:argv.index("--")]
    if any(a in HELP for a in argv):
        return None
    if argv[:1] and argv[0] in WORDS.get(name, ()):
        argv = argv[1:]
    if not any(a.startswith("-") and a != "-" for a in argv) and len(argv) <= 1:
        return None                                      # `lpc code .`: nothing to check, nothing heavy imported
    s = (spec_of or _spec)(name) or {}
    if argv[:1] and (argv[0] in (s.get("subcommands") or {}) or argv[0] in SUBS.get(name, ())):
        return None
    flags = _flags(s, name)
    nargs = len(s.get("args") or [])
    from . import out
    pos, i = 0, 0
    while i < len(argv):
        a = argv[i]
        i += 1
        if not a.startswith("-") or a == "-":
            pos += 1
            if pos > nargs:
                return "unexpected argument %s" % out.shown_arg(a)
            continue
        flag, eq, val = a.partition("=")
        if flag not in flags and name in ABBREV and flag.startswith("--") and len(flag) > 2:
            hits = [f for f in flags if f.startswith(flag)]
            if len(hits) == 1:
                flag = hits[0]
            elif hits:
                return "ambiguous option %s (%s)" % (out.shown_arg(a), ", ".join(sorted(hits)))
        if flag not in flags:
            return "unknown option %s" % out.shown_arg(a)
        meta = flags[flag]
        if meta is None:
            if eq:
                return "%s takes no value" % flag
            continue
        if not eq:
            if i >= len(argv):
                return "%s needs a value (%s %s)" % (flag, flag, meta)
            val = argv[i]
            i += 1
        conv = NUMERIC.get(meta)
        if conv is not None:
            try:
                conv(val)
            except ValueError:
                return "%s needs a number (%s %s), not %s" % (flag, flag, meta, out.shown_arg(val))
    return None


def _spec(name):
    from . import spec
    return spec.get(name)


def usage(name, spec_of=None):
    s = (spec_of or _spec)(name) or {}
    return s.get("usage") or "lpc %s" % name


def check(name, argv, spec_of=None):
    """Raise out.Fail("usage") (after a `usage:` line on stderr) when argv is not a valid `lpc <name>` command line."""
    msg = problem(name, argv, spec_of)
    if msg is None:
        return
    from . import out
    sys.stderr.write("usage: %s\n" % usage(name, spec_of))
    sys.stderr.flush()
    raise out.Fail("usage", msg, hint="%s --help, or lpc agent-help" % ("lpc" if name == "hub" else "lpc " + name))


def guard(name, fn, rest):
    """The router's (name, fn, rest) with fn checked first: check(name, argv) runs inside out.run, before the command."""
    if name not in STRICT:
        return name, fn, rest

    def checked(argv):
        check(name, argv)
        return fn(argv)
    return name, checked, rest
