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
LPC_GEN_REGISTRY=1 (off by default until M4 switches it on): own keys go through lp/lpc/gen_own.py, the lp/mediaprov registry
(bfl, ideogram, kling, localgen, luma, minimax, recraft, runway, stability; -m takes own:<provider>/<model>, local:... or a
provider name), then lp/ownmedia for the providers the registry does not have; --models lists every registry model with has_key.
Credits unchanged. Registry models run on your own key only (--credits with one is a usage error) and wait for the file
(--no-wait with one is a usage error); progress goes to stderr on a terminal.
Print-free: models(kind), pick(kind, model, prefer), generate(kind, prompt, ...). Router entry: run(argv).
"""
import argparse
import json
import os
import sys
import threading

from ..util import LpError

GATEWAY_WAIT = 6.0     # seconds the LogicPacks API gets to answer before own keys are used
PROBE_WAIT = 2.0       # no fresh answer cached: lpc's /v1/health probe gets this long (a slow link still says "up")
REACH_WAIT = 2.0       # the probe says down (or checks another host): the gateway itself gets one short try, no retries


class _State(threading.local):
    """What the last gateway_models()/pick() call found out, per thread (SDK callers may ask from several threads):
    "down" when the LogicPacks API did not answer (the probe and the gateway's own short try, a network error, a 5xx, or no
    answer in time), "up" when it answered, None when it was not asked (signed out, --own, a test stub)."""

    def __init__(self):
        self.state = None

    def __getitem__(self, k):
        return getattr(self, k)

    def __setitem__(self, k, v):
        setattr(self, k, v)


_GW = _State()


def _origin(url):
    try:
        from urllib.parse import urlsplit
        u = urlsplit(url or "")
        return (u.scheme.lower(), (u.hostname or "").lower(), u.port or {"http": 80, "https": 443}.get(u.scheme.lower()))
    except ValueError:
        return None


def _probe(gw_base):
    """lpc's API probe for the host the gateway is on: True (answers), False (down), None (no probe for that host: the
    gateway is set to another host than lpc probes, or lpc's api module is not here). Only a fresh cached answer is used;
    a stale or missing one is probed now (PROBE_WAIT), in this process, so no background probe races it."""
    try:
        from . import api
    except ImportError:
        return None
    try:
        if os.environ.get("LPC_API_OFF"):
            return False
        if _origin(api.base()) != _origin(gw_base):
            return None
        d = api._read()
        if api._fresh(d):
            return bool(d.get("ok"))
        return bool(api.probe(timeout=PROBE_WAIT))
    except Exception:
        return None


def _reach(g, wait=REACH_WAIT):
    """One GET <gateway>/models, no retries: True when the gateway answers at all (any status below 500, a refusal
    included), False on a network error, a timeout or a 5xx."""
    import urllib.error
    import urllib.request
    try:
        req = urllib.request.Request(g.base.rstrip("/") + "/models", headers={
            "Authorization": "Bearer " + g.key, "Accept": "application/json", "User-Agent": "lpc"})
        with urllib.request.urlopen(req, timeout=wait) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        try:
            e.close()
        except Exception:
            pass
        return e.code < 500
    except Exception:
        return False


def _signed_in_gateway():
    """The resolved gateway (key and base) when signed in, else None. Never raises, never prints the key."""
    try:
        from ..agent import Gateway
        g = Gateway()
        g.resolve()
        return g if g.key else None
    except Exception:
        return None


def _probe_is_live(gw_base):
    """True when _probe(gw_base) would ask the network now (no fresh cached answer for the gateway's host)."""
    try:
        from . import api
        if os.environ.get("LPC_API_OFF") or _origin(api.base()) != _origin(gw_base):
            return False
        return not api._fresh(api._read())
    except Exception:
        return False


def _credits_up(g):
    """True / False: does the LogicPacks API (the gateway gen would use) answer? A probe that says down, or one that cannot
    speak for the gateway's host, is checked with the gateway's own short try; an answer there heals a stale 'down'.
    When the probe has to ask the network, the gateway's try runs at the same time: offline costs one wait
    (max(PROBE_WAIT, REACH_WAIT)), not the two in a row (OFF-09: 4.3 s on a black-holed network, near the 5 s budget)."""
    box = {}
    th = None
    if _probe_is_live(g.base):
        th = threading.Thread(target=lambda: box.__setitem__("up", _reach(g)), daemon=True)
        th.start()
    p = _probe(g.base)
    if p:
        return True
    if th is not None:
        th.join(REACH_WAIT + 0.5)
        reached = bool(box.get("up"))
    else:
        reached = _reach(g)
    if reached:
        if p is False:
            try:
                from . import api
                api._write(True)
            except Exception:
                pass
        return True
    return False


def _api_down():
    """True when signed in and the LogicPacks API gen would use is not answering (see _credits_up); False otherwise."""
    g = _signed_in_gateway()
    return bool(g) and not _credits_up(g)


def _network_error(e):
    if isinstance(e, OSError):
        return True
    st = getattr(e, "status", None)
    if getattr(e, "code", None) == "network" or (isinstance(st, int) and st >= 500):
        return True
    import re
    msg = str(e)
    return bool(re.search(r"\(5\d\d\)\s*$", msg)) or "not JSON" in msg or "did not answer" in msg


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
    """The gateway's image/video models when signed in and it answers within `wait` seconds; [] otherwise (never raises).
    Sets _GW["state"] ("down" / "up"), so callers can say why the list is empty."""
    _GW["state"] = None
    g = _signed_in_gateway()
    if not g:
        return []
    if not _credits_up(g):          # offline: no gateway listing, no 503 retries, no 6 s wait
        _GW["state"] = "down"
        return []
    use_account_gateway(kind)
    box = {}

    def ask():
        try:
            from .. import studio
            box["ms"] = studio.merge(studio._ai().models(kind))
        except Exception as e:
            box["ms"] = []
            box["down"] = _network_error(e)
    th = threading.Thread(target=ask, daemon=True)
    th.start()
    th.join(wait)
    _GW["state"] = "down" if ("ms" not in box or box.get("down")) else "up"
    return [m for m in box.get("ms") or [] if m["kind"] == kind and not m.get("own")]


def own_key_hint(kind):
    """`lpc keys add <provider> (...)`: the providers that make this kind on an own key."""
    try:
        from .. import ownmedia
        ps = sorted({m["provider"] for m in ownmedia.catalog()["models"] if m["kind"] == kind})
    except Exception:
        ps = []
    return "lpc keys add <provider>" + (" (%s)" % ", ".join(ps) if ps else "")


def _api_down_error(kind):
    return ApiDown("no %s model on LogicPacks credits right now: the LogicPacks API is not answering, so credits are off "
                   "(your own key still works)" % kind, hint=own_key_hint(kind))


def models(kind, prefer=None):
    from .. import ownmedia
    _GW["state"] = None
    gw = [] if prefer == "own" else gateway_models(kind)
    own = [] if prefer == "credits" else ownmedia.models(kind)
    if prefer != "credits" and _registry():
        own = _registry().models(kind) + own         # every registry model, each with has_key
    return gw + own


def _registry():
    """lp/lpc/gen_own (the lp/mediaprov registry) when LPC_GEN_REGISTRY=1, else None: the default path stays as it was."""
    from . import gen_own
    return gen_own if gen_own.enabled() else None


def _own_first(kind):
    """The own-key model the auto route picks: the registry first (when on), then lp/ownmedia. None when there is none."""
    from .. import ownmedia
    reg = _registry()
    if reg:
        mid = reg.auto(kind)
        if mid:
            return mid
    own = ownmedia.models(kind)
    return own[0]["id"] if own else None


def _own_keys_text(kind):
    """The own-key names that serve kind here, for messages and hints (the registry's too when it is on)."""
    names = ["OPENAI_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN", "FAL_KEY"]
    reg = _registry()
    if reg:
        names = reg.key_names(kind) + names
    return ", ".join(names[:-1]) + " or " + names[-1]


def pick(kind, model=None, prefer=None):
    """(who pays: "own" | "credits", model id). Raises ApiDown when credits are the only way and the API is not answering."""
    from .. import ownmedia
    _GW["state"] = None
    if model:
        if _registry() and _registry().handles(model):
            if prefer == "credits":                      # an own-key model never runs silently when credits were asked for
                raise _registry()._bad("%s runs on your own key, not LogicPacks credits" % model,
                                       hint="drop --credits, or pick a credits model: lpc gen %s --credits --models" % kind)
            return "own", model                          # gen_own checks it (kind, key) and says why in its own words
        if ownmedia.is_own(model):
            if not ownmedia.find(model):
                ids = ", ".join(m["id"] for m in ownmedia.catalog()["models"] if m["kind"] == kind)
                raise LpError("no own %s model %r; own models: %s" % (kind, model, ids))
            return "own", model
        g = _signed_in_gateway()
        if g and not _credits_up(g):
            _GW["state"] = "down"
            raise ApiDown("%s runs on LogicPacks credits, and the LogicPacks API is not answering right now, so credits are off "
                          "(an own-key model still works: -m own:<provider>/<model>, lpc gen %s --models)" % (model, kind),
                          hint=own_key_hint(kind))
        return "credits", model
    memo = []

    def own_first():                                     # asked once: it can probe a local ComfyUI / A1111 server
        if not memo:
            memo.append(_own_first(kind) if _registry() else (ownmedia.models(kind) or [{}])[0].get("id"))
        return memo[0]
    c = _credentials(kind, prefer)
    if c is not None and prefer is None:
        # lpc/login's route (release-window/lpc-account.md): own key when there is one, else credits when signed in and up
        if c.route == "own":
            own = own_first()
            if own:
                return "own", own
        elif c.route == "none" and not own_first():
            if not (getattr(c, "signed_in", False) and getattr(c, "api", None) is False):
                raise NoRoute(c.why or "sign in (lpc login) or add your own key")
            # signed in and the account says the API is down (maybe from a stale cache): the check below confirms it
            # (the gateway's own short try) and raises ApiDown, or finds it answering again and uses credits
    if prefer != "own":
        gw = [m for m in gateway_models(kind) if m["available"]]
        if gw:
            return "credits", gw[0]["id"]
    if prefer != "credits":
        own = own_first()
        if own:
            return "own", own
    if _GW["state"] == "down":
        raise _api_down_error(kind)
    if prefer == "credits":
        if not _signed_in():       # signed out is exit 3 everywhere, like -m <credits model> (lead, 1.1.1)
            raise NoRoute("Not signed in to LogicPacks: run `lpc login` for credits, or use your own key (--own or an own:... model)")
        raise LpError("LogicPacks credits are not available right now (the LogicPacks API may not be answering)")
    raise LpError("no %s model you can use here. Add your own key (lpc keys add openai|google|replicate|fal, or set %s "
                  "in the environment), or sign in to LogicPacks for credits (lpc login)" % (kind, _own_keys_text(kind)))


def _signed_in():
    """A LogicPacks key is here (lpc login, or LOGICPACKS_API_KEY). Unknown counts as signed in (the old message)."""
    try:
        from . import account
        return account.signed_in()
    except Exception:  # noqa: BLE001
        return True


class NoRoute(LpError):
    """Neither credits nor an own key serve this (exit 3, as lpc login's contract says)."""


class ApiDown(LpError):
    """Signed in, no own key for this, and the LogicPacks API is not answering: credits are off (exit 4 api_unavailable).
    .hint: how to add an own key (lpc keys add <provider>)."""

    def __init__(self, message, hint=None):
        super().__init__(message)
        self.hint = hint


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
    if who == "own" and _registry() and _registry().handles(mid):
        return _registry().generate(kind, prompt, mid, out=out, ratio=ratio, seconds=seconds, size=size, refs=refs, start=start,
                                    folder=folder, wait=wait, on_progress=on_progress)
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
        if m.get("registry"):
            pay = "your own %s key" % m["provider_label"] if m["has_key"] else "no key here: %s" % (
                "start ComfyUI / Automatic1111" if m["local"] else (" + " if m["keys_all"] else " or ").join(m["keys"]))
            if m["local"] and m["has_key"]:
                pay = "this computer (ComfyUI / Automatic1111)"
            lines.append("%-52s %-26s %s" % (m["id"], (m["label"] or "")[:26], pay))
            continue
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
             "models": "with --models: [{id, kind, label, own, provider, ...}]",
             "api": "with --models: false when the LogicPacks API is not answering (credits' models not listed), true when it answered"},
    "exits": ["ok", "error", "usage", "not_signed_in", "api_unavailable", "missing_dependency", "limit", "network", "forbidden", "not_found"],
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
        if _GW["state"] == "down":
            note = ("LogicPacks credits' %s models are not listed: the LogicPacks API is not answering right now. Own keys still "
                    "work: %s" % (a.kind, own_key_hint(a.kind)))
            return {"models": ms, "api": False, "note": note}, "\n".join(x for x in (_models_text(ms), note) if x)
        d = {"models": ms}
        if _GW["state"] == "up":
            d["api"] = True
        return d, (_models_text(ms) or "no %s models here yet: add your own key (lpc keys add openai ...) or sign in (lpc login)" % a.kind)
    tty = sys.stderr.isatty() and not quiet
    shown = []

    def prog(state, p):
        if tty:
            sys.stderr.write("\r%s %s   " % (state, "%d%%" % p if isinstance(p, (int, float)) and p else ""))
            sys.stderr.flush()
            shown.append(1)
    try:
        d = generate(a.kind, " ".join(a.prompt), a.model, prefer, a.output, a.ratio, getattr(a, "seconds", None), a.size, a.ref,
                     getattr(a, "start", None), wait=not getattr(a, "no_wait", False), on_progress=prog)
    finally:
        if tty and (shown or a.kind == "video"):
            sys.stderr.write("\n")
    if d.get("file") and d.get("route") != "own":          # the registry's result (route "own") keeps its job id
        d = {k: v for k, v in d.items() if k != "job"}
    if d.get("file"):
        pay = "your own %s key, no LogicPacks credits" % d.get("provider") if d.get("own_key") else "%s%s credits" % ("about " if d.get("estimated") else "", d.get("credits"))
        return d, "saved %s (%s, %s)%s" % (d["file"], d.get("label") or d.get("model"), pay, "\n" + d["note"] if d.get("note") else "")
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


def _media_error():
    """lp/mediaprov's error class (the registry path raises it); imported only when an error is being handled."""
    from ..mediaprov.contract import MediaError
    return MediaError


def fail_code(e):
    """lpc's exit-code name (lp/lpc/out.py EXIT) for an error here."""
    if isinstance(e, ApiDown):
        return "api_unavailable"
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
        if hint and _registry():
            hint = "lpc login, or add your own key (lpc keys add <provider>, or set %s)" % _own_keys_text(a.kind)
        if code == "api_unavailable":
            hint = getattr(e, "hint", None) or own_key_hint(a.kind)
        raise out.Fail(code, str(e), hint=hint)
    except _media_error() as e:                          # the registry path (LPC_GEN_REGISTRY=1): its own exit codes
        raise out.Fail(e.lpc_code, e.message, hint=e.hint, provider_code=e.code, provider=e.provider)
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
        hint = getattr(e, "hint", None) if isinstance(e, ApiDown) else None
        if a.json:
            print(json.dumps(dict({"error": str(e), "code": fail_code(e)}, **({"hint": hint} if hint else {}))))
        else:
            print("lpc gen: %s" % e + ("\n  %s" % hint if hint else ""), file=sys.stderr)
        return 4 if isinstance(e, ApiDown) else 3 if isinstance(e, NoRoute) else 1
    except _media_error() as e:
        if a.json:
            print(json.dumps({"error": e.message, "code": e.lpc_code, "provider_code": e.code, "hint": e.hint}))
        else:
            print("lpc gen: %s%s" % (e.message, " (%s)" % e.hint if e.hint else ""), file=sys.stderr)
        return e.exit_code
    print(json.dumps(d, indent=2) if a.json else text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
