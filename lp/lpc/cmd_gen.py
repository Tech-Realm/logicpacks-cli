"""lpc gen image|video "prompt": a picture or a video from the terminal, saved in ./creative/ (or -o FILE).

    lpc gen image "a red fox in snow"                     the default model, saved as creative/images/<time>-a-red-fox-in-snow.png
    lpc gen image "logo, flat" -m own:openai/gpt-image-1-mini --ratio 1:1 -o logo.png
    lpc gen image "same style" --ref style.png            reference pictures (own-key models that take them)
    lpc gen video "waves at dusk" --seconds 5 -o waves.mp4
    lpc gen video "she waves" --start frame.png           a start frame (models that take one)
    lpc gen image --models | lpc gen video --models       what you can use here

Who pays: with --model, that model's way (own:<provider>/... = your own key, anything else = LogicPacks credits). Without it:
lpc's account route (lp.lpc.account.credentials: your own key when you have one for this, else LogicPacks credits when signed in
and the API answers); without lpc's account module, credits first when they answer, then own keys (OPENAI_API_KEY,
GEMINI_API_KEY, REPLICATE_API_TOKEN, FAL_KEY in the environment or this computer's vault). --own / --credits force one.
Print-free: models(kind), pick(kind, model, prefer), generate(kind, prompt, ...). Router entry: run(argv).
"""
import argparse
import json
import os
import sys
import threading

from ..util import LpError

GATEWAY_WAIT = 6.0     # seconds the LogicPacks API gets to answer before own keys are used


def use_account_gateway(kind):
    """Credits go to the gateway the lpc account names (account.credentials(kind).ai_base: lpd's /v1/gen pass-through, LP_AI_URL,
    or <api>/ai/v1; release-window/lpc-account.md), not to lp's own default (LP_REGISTRY/ai). Only when lp's shared gateway
    client resolved the same key as the lpc account; LOGICPACKS_BASE_URL (set by a workspace) wins. Never raises."""
    if os.environ.get("LOGICPACKS_BASE_URL"):
        return
    c = _credentials(kind)
    if c is None or not c.signed_in or not c.ai_base:
        return
    try:
        from .. import aiapi
        g = aiapi.gateway()
        g.resolve()
        if g.key and g.key == c.key and g.base != c.ai_base:
            g.base = c.ai_base
            aiapi._models.update(at=0, rows=None)
    except Exception:
        pass


def gateway_models(kind, wait=GATEWAY_WAIT):
    """The gateway's image/video models when signed in and it answers within `wait` seconds; [] otherwise (never raises)."""
    try:
        from ..agent import Gateway
        g = Gateway()
        g.resolve()
        if not g.key:
            return []
    except Exception:
        return []
    use_account_gateway(kind)
    box = {}

    def ask():
        try:
            from .. import studio
            box["ms"] = studio.merge(studio._ai().models(kind))
        except Exception:
            box["ms"] = []
    th = threading.Thread(target=ask, daemon=True)
    th.start()
    th.join(wait)
    return [m for m in box.get("ms") or [] if m["kind"] == kind and not m.get("own")]


def models(kind, prefer=None):
    from .. import ownmedia
    gw = [] if prefer == "own" else gateway_models(kind)
    own = [] if prefer == "credits" else ownmedia.models(kind)
    return gw + own


def pick(kind, model=None, prefer=None):
    """(who pays: "own" | "credits", model id)."""
    from .. import ownmedia
    if model:
        if ownmedia.is_own(model):
            if not ownmedia.find(model):
                ids = ", ".join(m["id"] for m in ownmedia.catalog()["models"] if m["kind"] == kind)
                raise LpError("no own %s model %r; own models: %s" % (kind, model, ids))
            return "own", model
        return "credits", model
    c = _credentials(kind, prefer)
    if c is not None and prefer is None:
        # lpc/login's route (release-window/lpc-account.md): own key when there is one, else credits when signed in and up
        if c.route == "own":
            own = ownmedia.models(kind)
            if own:
                return "own", own[0]["id"]
        elif c.route == "none" and not ownmedia.models(kind):
            raise NoRoute(c.why or "sign in (lpc login) or add your own key")
    if prefer != "own":
        gw = [m for m in gateway_models(kind) if m["available"]]
        if gw:
            return "credits", gw[0]["id"]
    if prefer != "credits":
        own = ownmedia.models(kind)
        if own:
            return "own", own[0]["id"]
    if prefer == "credits":
        if not _signed_in():       # signed out is exit 3 everywhere, like -m <credits model> (lead, 1.1.1)
            raise NoRoute("Not signed in to LogicPacks: run `lpc login` for credits, or use your own key (--own or an own:... model)")
        raise LpError("LogicPacks credits are not available right now (the LogicPacks API may not be answering)")
    raise LpError("no %s model you can use here. Add your own key (lpc keys add openai|google|replicate|fal, or set OPENAI_API_KEY, "
                  "GEMINI_API_KEY, REPLICATE_API_TOKEN or FAL_KEY in the environment), or sign in to LogicPacks for credits (lpc login)" % kind)


def _signed_in():
    """A LogicPacks key is here (lpc login, or LOGICPACKS_API_KEY). Unknown counts as signed in (the old message)."""
    try:
        from . import account
        return account.signed_in()
    except Exception:  # noqa: BLE001
        return True


class NoRoute(LpError):
    """Neither credits nor an own key serve this (exit 3, as lpc login's contract says)."""


def _credentials(kind, prefer=None):
    try:
        from . import account
    except ImportError:
        return None
    try:
        return account.credentials(kind, prefer=prefer) if prefer else account.credentials(kind)
    except Exception:
        return None


def _sniff_ext(path, default):
    from .. import ownmedia
    try:
        with open(path, "rb") as f:
            return ownmedia._ext(f.read(16), default)
    except OSError:
        return default


def generate(kind, prompt, model=None, prefer=None, out=None, ratio=None, seconds=None, size=None, refs=(), start=None, wait=True,
        on_progress=None, folder=None):
    """Makes it and saves it. Returns {file, model, label, own_key, credits, ...}."""
    from .. import ownmedia, studio
    if not (prompt or "").strip():
        raise LpError('a prompt is needed: lpc gen %s "what it shows"' % kind)
    who, mid = pick(kind, model, prefer)
    if who == "own":
        rs = [ownmedia.ref_of(r, "ref") for r in refs or ()]
        if start:
            rs.append(ownmedia.ref_of(start, "start"))
        if kind == "image":
            return ownmedia.image(prompt, mid, ratio, out, rs, folder)
        return ownmedia.video(prompt, mid, seconds, ratio, out, rs, wait=wait, on_progress=on_progress, folder=folder)
    if refs or start:
        raise LpError("references and start frames go with own-key models here (-m own:...); on credits use Creative Studio (lpc creative .)")
    use_account_gateway(kind)
    if kind == "image":
        dest = out or ownmedia.out_path(None, "image", prompt, "png", folder)
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        d = studio.image(prompt, mid, size, ratio, dest)
        if not out:
            ext = _sniff_ext(d["file"], "png")
            if ext != "png":
                new = d["file"][:-3] + ext
                os.replace(d["file"], new)
                d["file"] = new
        return dict(d, own_key=False)
    dest = out or ownmedia.out_path(None, "video", prompt, "mp4", folder)
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    return dict(studio.video(prompt, mid, seconds, size, ratio, dest, wait=wait, on_progress=on_progress), own_key=False)


def _models_text(ms):
    lines = []
    for m in ms:
        pay = "your own %s key" % m.get("provider") if m.get("local_own") else ", ".join("%s %s credits" % (r, m["credits"][r]) for r in m["resolutions"])
        lines.append("%-52s %-26s %s" % (m["id"], (m["label"] or "")[:26], pay))
    return "\n".join(lines)


PASS_GLOBALS = ("--json",)
SPEC = {
    "summary": "make a picture or a video from the terminal, on your own provider key or LogicPacks credits; saved in ./creative/",
    "usage": 'lpc gen image|video "PROMPT" [-m MODEL] [-o FILE] [--ratio R] [-s SECONDS] [--ref FILE]... [--start FILE] [--own|--credits]',
    "args": [{"name": "image|video", "help": "what to make"}, {"name": "PROMPT", "help": "what it shows"}],
    "options": [
        {"flag": "-m, --model ID", "help": "own:<provider>/<model> runs on your own key; any other id on credits (--models lists them)"},
        {"flag": "-o, --output FILE", "help": "where to write it (default creative/images|videos/<time>-<prompt>.<ext>)"},
        {"flag": "--ratio R", "help": "shape, e.g. 1:1, 16:9, 9:16"},
        {"flag": "--size Q", "help": "quality on credits, e.g. 1K, 2K, 480p"},
        {"flag": "-s, --seconds N", "help": "video length (nearest the model allows)"},
        {"flag": "--ref FILE", "help": "a reference picture (repeatable; own-key models that take them)"},
        {"flag": "--start FILE", "help": "video start frame (own-key models that take one)"},
        {"flag": "--own / --credits", "help": "only your own keys / only LogicPacks credits"},
        {"flag": "--models", "help": "list the models you can use here"},
        {"flag": "--no-wait", "help": "video: start it and return the job"},
    ],
    "json": {"file": "absolute path written", "model": "model id", "label": "model name", "provider": "own-key provider or null",
             "own_key": "true when your own key paid", "credits": "credits used (0 on an own key)", "bytes": "file size",
             "models": "with --models: [{id, kind, label, own, provider, ...}]"},
    "exits": ["ok", "error", "usage", "not_signed_in", "missing_dependency", "limit", "network", "forbidden", "not_found"],
    "prompts": None,
    "example": 'lpc gen image "a red fox in snow" -o fox.png --json',
}


def _parser():
    ap = argparse.ArgumentParser(prog="lpc gen", description="Make a picture or a video from the terminal.")
    sub = ap.add_subparsers(dest="kind")
    for kind in ("image", "video"):
        x = sub.add_parser(kind)
        x.add_argument("prompt", nargs="*")
        x.add_argument("-m", "--model", help="a model id (lpc gen %s --models); own:<provider>/... runs on your own key" % kind)
        x.add_argument("-o", "--output", help="the file to write (default: creative/%ss/<time>-<prompt>.%s)" % (kind, "png" if kind == "image" else "mp4"))
        x.add_argument("--ratio", help="shape, e.g. 1:1, 16:9, 9:16")
        x.add_argument("--size", help="quality on credits, e.g. 1K, 2K, 480p (each model lists its own)")
        g = x.add_mutually_exclusive_group()
        g.add_argument("--own", action="store_true", help="only your own keys")
        g.add_argument("--credits", action="store_true", help="only LogicPacks credits")
        x.add_argument("--models", action="store_true", help="list what you can use here")
        x.add_argument("--json", action="store_true")
        x.add_argument("--ref", action="append", default=[], help="a reference picture (repeat for more)")
        if kind == "video":
            x.add_argument("-s", "--seconds", type=int, help="length (default: the model's shortest)")
            x.add_argument("--start", help="a start frame (a picture)")
            x.add_argument("--no-wait", action="store_true", help="start it and print the job (videos take minutes)")
    return ap


def _do(a, quiet=False):
    """(result dict, human text). Raises LpError."""
    prefer = "own" if a.own else "credits" if a.credits else None
    if a.models:
        ms = models(a.kind, prefer)
        return {"models": ms}, (_models_text(ms) or "no %s models here yet: add your own key (lpc keys add openai ...) or sign in (lpc login)" % a.kind)
    tty = sys.stderr.isatty() and not quiet

    def prog(state, p):
        if tty:
            sys.stderr.write("\r%s %s   " % (state, "%d%%" % p if isinstance(p, (int, float)) and p else ""))
            sys.stderr.flush()
    d = generate(a.kind, " ".join(a.prompt), a.model, prefer, a.output, a.ratio, getattr(a, "seconds", None), a.size, a.ref,
                 getattr(a, "start", None), wait=not getattr(a, "no_wait", False), on_progress=prog)
    if tty and a.kind == "video":
        sys.stderr.write("\n")
    d = {k: v for k, v in d.items() if k != "job"} if d.get("file") else d
    if d.get("file"):
        pay = "your own %s key, no LogicPacks credits" % d.get("provider") if d.get("own_key") else "%s%s credits" % ("about " if d.get("estimated") else "", d.get("credits"))
        return d, "saved %s (%s, %s)" % (d["file"], d.get("label") or d.get("model"), pay)
    return d, "started %s on %s: %s" % (d.get("label") or d.get("model"), "your own key" if d.get("own_key") else "credits", d.get("status"))


def _allowance_cls():
    """lp/agent.py's Allowance, imported only when an error is on its way out (an except clause evaluates it then)."""
    from ..agent import Allowance
    return Allowance


def _allowance(e):
    """lp/agent.py's Allowance (the gateway said no: not signed in, no tokens, a limit) as an LpError of this module.
    It is not an LpError, so it used to leave `lpc gen --model <credits model>` as a traceback with exit 1."""
    msg = str(e)
    if msg.lower().startswith("not signed in"):
        return NoRoute("Not signed in to LogicPacks: run `lpc login` for credits, or use your own key (an own:... model)")
    err = LpError(msg)
    err.code = "limit"
    return err


def fail_code(e):
    """lpc's exit-code name (lp/lpc/out.py EXIT) for an error here."""
    if isinstance(e, NoRoute):
        return "not_signed_in"
    if getattr(e, "code", None) == "limit":
        return "limit"
    return {"byok_key": "forbidden", "byok_billing": "limit", "byok_limit": "limit", "network": "network", "byok_model": "not_found",
            "missing": "missing_dependency"}.get(getattr(e, "code", None), "error")


def run(argv):
    """`lpc gen ...` through the lpc router (lp/lpc/main.py): out.emit / out.Fail conventions."""
    from . import out
    try:
        a = _parser().parse_args(list(argv))
    except SystemExit as e:
        if e.code in (0, None):
            return 0
        raise out.Fail("usage", "lpc gen image|video \"PROMPT\" (lpc gen image --help)")
    if not a.kind:
        raise out.Fail("usage", 'lpc gen image|video "PROMPT"', hint="lpc gen image --help")
    try:
        try:
            d, text = _do(a, quiet=out.json_mode())
        except _allowance_cls() as e:
            raise _allowance(e)
    except LpError as e:
        code = fail_code(e)
        hint = "lpc login, or lpc keys add openai" if code in ("not_signed_in", "missing_dependency") else None
        raise out.Fail(code, str(e), hint=hint)
    out.emit(d, human=lambda _d: text)
    return 0


def main(argv=None):
    """Standalone (python -m lp.lpc.cmd_gen): prints itself."""
    ap = _parser()
    a = ap.parse_args(argv)
    if not a.kind:
        ap.print_help()
        return 2
    try:
        try:
            d, text = _do(a, quiet=a.json)
        except _allowance_cls() as e:
            raise _allowance(e)
    except LpError as e:
        if a.json:
            print(json.dumps({"error": str(e), "code": fail_code(e)}))
        else:
            print("lpc gen: %s" % e, file=sys.stderr)
        return 3 if isinstance(e, NoRoute) else 1
    print(json.dumps(d, indent=2) if a.json else text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
