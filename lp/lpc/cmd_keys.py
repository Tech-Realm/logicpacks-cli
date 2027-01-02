"""`lpc keys own add|ls|rm|providers`: your own provider keys (OpenAI, Anthropic, Google, OpenRouter, Replicate, Vast, fal, ...),
kept in this computer's vault, so lpc gen / gpu / the agent run on them with no LogicPacks sign-in and no credits.

    lpc keys own ls                        the keys here (masked), which lpc features each one serves, and keys seen in the env
    lpc keys own add openai                asks for the key (hidden) on a terminal
    ... | lpc keys own add openai --stdin  the key from stdin (agents); or --from-env VAR
    lpc keys own add vast --no-check       skip the provider's free check (GET /models)
    lpc keys own rm openai --yes           forget it on this computer
    lpc keys own providers                 what you can bring a key for

Local only: the key never leaves this computer (no LogicPacks API call; the provider check talks to the provider alone). The value
is never taken from the command line, never printed, never in --json. Replacing a stored key or removing one asks first
(--yes answers it). Vault and metadata: lp/vault.py + ~/.logicpacks/keys.json (own_key: true), the same store lp's own-key commands
and lp.lpc.account read, so a key added here is used by every lpc feature at once.
"""
import getpass
import os
import re
import sys

from lp.util import LpError

from . import _args, out

# Providers lpc can use with an own key: lp's own-provider table, plus the GPU rental and the extra media provider lpc knows.
EXTRA = {
    "vast": {"vault": "VAST_API_KEY", "label": "Vast.ai (GPU rental)", "kind": "gpu", "hosts": ["console.vast.ai", "cloud.vast.ai"]},
    "fal": {"vault": "FAL_KEY", "label": "fal (images and video)", "kind": "media", "hosts": ["fal.run", "queue.fal.run", "rest.alpha.fal.ai"]},
}
ALIASES = {"vastai": "vast", "vast.ai": "vast", "fal.ai": "fal"}

SPEC = {
    "summary": "your own provider keys (OpenAI, Anthropic, Google, OpenRouter, Replicate, Vast, fal, ...) in this computer's vault:"
               " lpc gen / gpu / the agent use them with no sign-in; values never printed",
    "usage": "lpc keys own ls | lpc keys own add PROVIDER [--stdin | --from-env VAR] [--no-check] | lpc keys own rm PROVIDER"
             " | lpc keys own providers",
    "args": [{"name": "ACTION", "help": "ls | add | rm | providers", "default": "ls"},
             {"name": "PROVIDER", "help": "add/rm: openai, anthropic, google (gemini), openrouter, replicate, vast, fal, ... (providers)"}],
    "subcommands": {"own ls": "JSON {keys [{provider, vault_name, hint, added, serves, checked}], env [vault names set in the env]}",
                    "own add": "JSON {added, vault_name, hint, replaced, check: ok|unreachable|skipped, serves}",
                    "own rm": "JSON {removed, vault_name, had}",
                    "own providers": "JSON {providers [{name, label, kind, vault_name}]}"},
    "options": [{"flag": "--stdin", "help": "add: read the key from stdin (never pass a key as an argument)"},
                {"flag": "--from-env VAR", "help": "add: read the key from this environment variable"},
                {"flag": "--no-check", "help": "add: skip the provider's free key check"}],
    "json": {"keys": "ls: own keys here, masked (see subcommands for add / rm / providers)"},
    "exits": ["ok", "error", "usage", "needs_confirm", "not_found", "forbidden"],
    "prompts": "the key (hidden) on a TTY without --stdin/--from-env; a confirm before replacing or removing a key",
    "destructive": True,
    "example": "printf '%s' \"$OPENAI_API_KEY\" | lpc keys own add openai --stdin --json",
}


def _op():
    from lp import ownproviders
    return ownproviders


def providers():
    """name -> {vault, label, kind, hosts}: lp's PROVIDERS table first, then EXTRA."""
    op = _op()
    from lp.keycmds import PROVIDER_HOSTS
    rows = {}
    for p, x in op.PROVIDERS.items():
        rows[p] = {"vault": x["vault"], "label": x["label"], "kind": x["kind"], "hosts": list(PROVIDER_HOSTS.get(p, []))}
    rows.update({p: dict(x) for p, x in EXTRA.items()})
    return rows


def canon(name):
    p = str(name or "").strip().lower()
    p = ALIASES.get(p, p)
    return _op().ALIASES.get(p, p)


def _provider(name, action):
    if not name:
        raise out.Fail("usage", "which provider? lpc keys own %s PROVIDER" % action, hint="lpc keys own providers")
    p = canon(name)
    table = providers()
    if p not in table:
        raise out.Fail("usage", "lpc does not know the provider %r" % str(name)[:40],
                       hint="one of: %s (lpc keys own providers)" % ", ".join(sorted(table)))
    return p, table[p]


def serves(vault_name):
    """The lpc features (lp.lpc.account.FEATURES) an own key with this vault name serves."""
    from . import account
    return sorted(f for f, (_kind, names) in account.FEATURES.items() if vault_name in names)


def _vault():
    from lp.keycmds import _vault as v
    return v()


def _meta():
    try:
        m = _vault().meta() or {}
    except Exception:
        return {}
    return m if isinstance(m, dict) else {}


def _by_vault_name():
    return {x["vault"]: p for p, x in providers().items()}


def ls():
    meta = _meta()
    names = _by_vault_name()
    rows = []
    for vn, m in sorted(meta.items()):
        if not isinstance(m, dict) or not m.get("own_key"):
            continue
        rows.append({"provider": names.get(vn) or m.get("provider"), "vault_name": vn, "hint": m.get("hint"),
                     "added": m.get("created"), "serves": serves(vn), "checked": m.get("checked")})
    env = sorted(vn for vn in names if os.environ.get(vn))
    return {"keys": rows, "env": env}


def _ls_text(d):
    lines = []
    for r in d["keys"]:
        lines.append("  %-11s %-20s %-8s %s" % (r["provider"], r["vault_name"], r["hint"] or "", ", ".join(r["serves"]) or "-"))
    if not lines:
        lines.append("  no own keys on this computer yet: lpc keys own add openai (lpc keys own providers)")
    if d["env"]:
        lines.append("  in the environment too: %s" % ", ".join(d["env"]))
    return "\n".join(lines)


def _check_value(value):
    value = str(value or "").strip()
    if not 8 <= len(value) <= 400 or any(not 32 < ord(c) < 127 for c in value):
        raise out.Fail("usage", "that doesn't look like a key (paste only the key itself)")
    return value


def _tty():
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def read_value(stdin=False, env=None, label="the"):
    if env:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$", env):
            raise out.Fail("usage", "--from-env takes a variable name")
        v = os.environ.get(env)
        if not v:
            raise out.Fail("usage", "%s is empty or not set" % env)
        return _check_value(v)
    if stdin or (not out.stdin_tty() and _piped()):     # handed in through a pipe or a file
        return _check_value(sys.stdin.readline())
    if not out.interactive() or not _tty():
        raise out.Fail("needs_confirm", "needs the key and lpc may not prompt here",
                       hint="pipe it in with --stdin, or name a variable with --from-env VAR")
    return _check_value(getpass.getpass("%s key (input hidden): " % label))


def _piped():
    """stdin is a pipe or a file (something was handed in), not a closed / null stdin."""
    try:
        import stat
        mode = os.fstat(sys.stdin.fileno()).st_mode
        return stat.S_ISFIFO(mode) or stat.S_ISREG(mode)
    except (AttributeError, ValueError, OSError):
        return False


def check(provider, value):
    """The provider's own free check (GET <base>/models). "ok" | "skipped" (no check for this provider) | "unreachable".
    A 401/403 raises Fail(forbidden): the key is not kept."""
    op = _op()
    if provider not in op.PROVIDERS:
        return "skipped"
    base, auth, _vn = op._where(provider)
    try:
        op.list_remote(base, auth, value, timeout=15)
        return "ok"
    except LpError as e:
        if re.search(r"\b(401|403)\b", str(e)):
            raise out.Fail("forbidden", "%s refused this key. Nothing was saved." % provider,
                           hint="check the key at the provider, then lpc keys own add %s again" % provider)
        return "unreachable"


def add(provider, value, do_check=True):
    import secrets
    from lp import scan, util
    p, x = _provider(provider, "add")
    value = _check_value(value)
    vn = x["vault"]
    meta = _meta()
    old = meta.get(vn) if isinstance(meta.get(vn), dict) else None
    if old is not None and not out.confirm("your %s key is already stored here (%s): replace it?" % (p, old.get("hint") or "…")):
        raise out.Fail("needs_confirm", "kept the stored %s key" % p, hint="rerun with --yes to replace it")
    state = check(p, value) if do_check else "skipped"
    old = old or {}
    m = {"placeholder": old.get("placeholder") or "lp_sealed_" + secrets.token_hex(10), "hint": scan.mask(value), "provider": p,
         "hosts": x["hosts"], "packs": old.get("packs") or [], "rate": old.get("rate"), "created": util.now(), "own_key": True,
         "registered": False, "checked": state, "source": "lpc"}
    try:
        _vault().put(vn, value, m)
    except LpError as e:
        raise out.Fail("error", "could not keep the key in this computer's vault: %s" % e)
    del value
    try:
        _op().forget_models(p)
    except Exception:
        pass
    return {"added": p, "vault_name": vn, "hint": m["hint"], "replaced": bool(old), "check": state, "serves": serves(vn),
            "where": "this computer"}


def rm(provider):
    p, x = _provider(provider, "rm")
    vn = x["vault"]
    m = _meta().get(vn)
    if not isinstance(m, dict) or not m.get("own_key"):
        raise out.Fail("not_found", "no own %s key on this computer" % p, hint="lpc keys own ls")
    if not out.confirm("forget the %s key (%s) on this computer?" % (p, m.get("hint") or "…")):
        raise out.Fail("needs_confirm", "kept the %s key" % p, hint="rerun with --yes to remove it")
    had = bool(_vault().delete(vn))
    try:
        _op().forget_models(p)
    except Exception:
        pass
    return {"removed": p, "vault_name": vn, "had": had}


def parser():
    p = _args.Parser(prog="lpc keys", description=__doc__, formatter_class=__import__("argparse").RawDescriptionHelpFormatter)
    p.add_argument("group", nargs="?", default="own", choices=["own"])
    p.add_argument("action", nargs="?", default="ls", choices=["ls", "add", "rm", "providers"])
    p.add_argument("provider", nargs="?")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--stdin", action="store_true")
    src.add_argument("--from-env", metavar="VAR")
    p.add_argument("--no-check", action="store_true")
    return p


def run(argv):
    argv = list(argv)
    if argv[:1] in (["ls"], ["add"], ["rm"], ["providers"]):     # `lpc keys ls` = `lpc keys own ls`
        argv = ["own"] + argv
    a = _args.parse(parser(), argv)
    if a.action in ("ls", "providers") and a.provider:
        raise out.Fail("usage", "lpc keys own %s takes no provider" % a.action)
    if a.action != "add" and (a.stdin or a.from_env or a.no_check):
        raise out.Fail("usage", "--stdin, --from-env and --no-check go with lpc keys own add")
    if a.action == "ls":
        d = ls()
        out.emit(d, human=_ls_text)
        return 0
    if a.action == "providers":
        rows = [{"name": p, "label": x["label"], "kind": x["kind"], "vault_name": x["vault"]} for p, x in providers().items()]
        out.emit({"providers": rows}, human=lambda d: "\n".join("  %-11s %-22s %-7s %s" % (r["name"], r["label"], r["kind"], r["vault_name"])
                                                                  for r in rows))
        return 0
    if a.action == "add":
        p, x = _provider(a.provider, "add")
        value = read_value(stdin=a.stdin, env=a.from_env, label=x["label"])
        d = add(p, value, do_check=not a.no_check)
        del value
        note = {"ok": "the provider accepted it", "unreachable": "the provider could not be reached to check it (kept anyway)",
                "skipped": "not checked"}[d["check"]]
        out.emit(d, human=lambda d: "%s key kept on this computer (%s, %s)%s; lpc uses it for: %s" % (
            d["added"], d["vault_name"], d["hint"], ", " + note, ", ".join(d["serves"]) or "-"))
        return 0
    d = rm(a.provider)
    out.emit(d, human=lambda d: "%s key removed from this computer" % d["removed"])
    return 0
