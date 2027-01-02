"""python -m lp.mediaprov: every own-key / local media model behind one command and one result (lp/mediaprov/contract.py).

    python -m lp.mediaprov list [--kind image|video] [--provider P] [--json]
    python -m lp.mediaprov providers [--json]          which providers this computer has a key for (names only)
    python -m lp.mediaprov gen MODEL PROMPT [--ratio 16:9] [--seconds 5] [--image PATH|URL] [--negative TEXT]
                           [--seed N] [--n N] [--opt key=value ...] [--out-dir DIR] [--timeout S] [--json]

lpc's conventions (lp/lpc/out.py): --json prints exactly one JSON object; errors are
{"ok": false, "error": {"code", "message", "hint"}, "exit_code", "command", "provider_code", "provider", "model", "job"}
with the lpc exit table (usage 2, not_found 6, limit 7, missing_dependency 9, timeout 11, network 12, forbidden 13).
Never calls the LogicPacks API; keys are read from the environment or the vault and never printed.
"""
import argparse
import sys

from ..lpc import out
from . import contract, registry

COMMAND = "media"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise out.Fail("usage", message, hint="python -m lp.mediaprov --help")


def _parser():
    p = _Parser(prog="python -m lp.mediaprov", description="Own-key and local image/video models, one result shape.")
    sub = p.add_subparsers(dest="cmd")
    ls = sub.add_parser("list", help="the models")
    ls.add_argument("--kind", choices=("image", "video"))
    ls.add_argument("--provider")
    pv = sub.add_parser("providers", help="providers and whether this computer has their key")
    g = sub.add_parser("gen", help="make an image or a video")
    g.add_argument("model")
    g.add_argument("prompt")
    g.add_argument("--ratio")
    g.add_argument("--seconds")
    g.add_argument("--image")
    g.add_argument("--negative")
    g.add_argument("--seed")
    g.add_argument("--n")
    g.add_argument("--opt", action="append", default=[], metavar="KEY=VALUE")
    g.add_argument("--out-dir", default=".")
    g.add_argument("--timeout", type=float)
    for sp in (ls, pv, g):
        sp.error = p.error
    return p


def _human_models(d):
    rows = ["%-42s %-6s %s%s" % (m["id"], m["kind"], m["label"], "  (needs an image)" if m.get("needs_image") else "")
            for m in d["models"]]
    return "\n".join(rows) or "no models"


def _human_providers(d):
    return "\n".join("%-10s %-34s %-12s %s" % (p["id"], p["label"], ",".join(p["kinds"]),
                                               "local" if p["local"] else ("key ok" if p["has_key"] else
                                                                            "no key (" + (" + " if p["keys_all"] else " or ").join(p["keys"]) + ")"))
                     for p in d["providers"])


def _human_result(d):
    return "\n".join(f["path"] for f in d["files"])


def _opts(a):
    o = {}
    for kv in a.opt:
        if "=" not in kv:
            raise out.Fail("usage", "--opt takes key=value, got %r" % kv)
        k, v = kv.split("=", 1)
        o[k.strip()] = v
    for name in ("ratio", "seconds", "image", "negative", "seed", "n"):
        v = getattr(a, name)
        if v is not None:
            o[name] = v
    for k in ("seconds", "seed", "n"):                     # numbers stay numbers for the adapters that check types
        v = o.get(k)
        if isinstance(v, str) and v.strip().lstrip("-").isdigit():
            o[k] = int(v)
    return o


def _run(argv):
    a = _parser().parse_args(argv)
    if a.cmd is None:
        raise out.Fail("usage", "say what to do: list, providers or gen", hint="python -m lp.mediaprov --help")
    if a.cmd == "list":
        if a.provider and a.provider not in registry.ADAPTERS:
            raise out.Fail("not_found", "no media provider %r" % a.provider, hint="one of " + ", ".join(registry.ADAPTERS))
        ms = registry.models(kind=a.kind, provider=a.provider)
        out.emit({"models": ms, "count": len(ms)}, human=_human_models)
        return 0
    if a.cmd == "providers":
        out.emit({"providers": registry.providers()}, human=_human_providers)
        return 0
    try:
        r = registry.generate(a.model, a.prompt, _opts(a), out_dir=a.out_dir, timeout=a.timeout)
    except contract.MediaError as e:
        raise out.Fail(e.lpc_code, e.message, hint=e.hint, provider_code=e.code, provider=e.provider, model=e.model,
                       job=e.job)
    out.emit(r, human=_human_result)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = out.strip_globals(argv)          # --json / --yes / --no-input anywhere, as in lpc
    return out.run(COMMAND, _run, argv)


if __name__ == "__main__":
    sys.exit(main())
