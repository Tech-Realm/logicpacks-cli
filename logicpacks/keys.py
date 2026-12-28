"""Your own provider keys (OpenAI, OpenRouter, Replicate, ...): they open more chat models and image/video models, and calls on them
use your provider account instead of LogicPacks credits.

    lpc.keys.providers()            # which providers can be added
    lpc.keys.add_own("openai")      # asks for the key without echoing it (getpass); never printed, never stored in the notebook
    lpc.keys.ls()                   # masked: provider, kind, last 4 characters, models it opens
    lpc.keys.rm("openai")

The key is sealed on the way (the same as `lp keys own add`); LogicPacks keeps only its last four characters for showing.
"""
import getpass

from ._base import Error, Info, NeedsLp, Table, lp_call, mocked

__all__ = ["providers", "add_own", "ls", "rm", "local"]
NEEDS = "own keys from Python need a newer lp (the `lp keys own` commands): pip install -U logicpacks"


def _own():
    try:
        from lp import ownkeys
    except ImportError:
        raise NeedsLp(NEEDS) from None
    return ownkeys


class Keys(Table):
    columns = ["provider", "kind", "last4", "pays", "models"]


def providers():
    """The providers whose keys can be added: [{provider, kind ("coding" | "media"), name}]."""
    if mocked():
        from lp import aimock
        return Table(Info(provider=p, kind="media" if v["media"] else "coding", name=p.title(),
                          opens=", ".join(v["chat"] + [m for m, _ in v["media"]])) for p, v in aimock.OWN.items())
    d = lp_call(_own().providers)
    rows = d.get("providers") if isinstance(d, dict) else d
    return Table(Info(provider=x.get("name"), kind=x.get("kind"), name=x.get("label"), base_url=x.get("base_url")) for x in rows or [])


def _kind_for(provider):
    if not mocked():
        return _own().kind_of(provider)
    for p in providers():
        if p["provider"] == provider:
            return p.get("kind") or "coding"
    return "coding"


def add_own(provider, kind=None, value=None):
    """Add your own key for `provider`. It is read with getpass (nothing is echoed or kept in the notebook) unless value= is given
    (for scripts that read it from a secret store; never type a key into a notebook cell). kind: "coding" (chat models) or "media"
    (pictures and video); the default is what the provider is for. Returns the masked row."""
    kind = kind or _kind_for(provider)
    if mocked():
        from ._base import STATE
        if value is None:
            value = "mock-" + provider + "-0000"      # mock mode never asks: nothing real is sent anywhere
        STATE["mock_ai"].own[provider] = {"kind": kind, "last4": value[-4:]}
        from lp import aiapi
        aiapi._models.update(rows=None)
        return Info(provider=provider, kind=kind, last4=value[-4:], note="mock mode: no key was asked for or stored")
    if value is None:
        value = getpass.getpass("%s key (hidden): " % provider)
    value = (value or "").strip()
    if not value:
        raise Error("no key given; nothing was added")
    try:
        row = lp_call(_own().add, provider, value, kind)
    finally:
        value = None                                         # noqa: F841 - drop our reference at once
    from lp import aiapi
    aiapi._models.update(rows=None)
    saved = (row or {}).get("saved") or {}
    return Info(provider=saved.get("provider", provider), kind=saved.get("kind", kind), on_server=saved.get("registered"),
                on_this_computer=bool(saved.get("vault")), note=(row or {}).get("note") or saved.get("vault_error"))


def ls():
    """Your own keys, masked: provider, kind, last4, pays, models. Never the value."""
    if mocked():
        from ._base import STATE
        from lp import aimock
        return Keys(Info(provider=p, kind=v["kind"], last4="…" + v["last4"], pays="own",
                         models=aimock.OWN.get(p, {}).get("chat", []) + [m for m, _ in aimock.OWN.get(p, {}).get("media", [])])
                    for p, v in STATE["mock_ai"].own.items())
    d = lp_call(_own().ls)
    rows = []
    for part in d.get("parts") or []:          # lp.ownkeys.ls(): {open, parts: [{kind, key: {provider, last4, ...}, pays, workspaces}]}
        k = part.get("key") or {}
        if not k.get("saved"):
            continue
        rows.append(Info(provider=k.get("provider"), kind=part.get("kind"), last4="…" + str(k.get("last4") or "????"), pays=part.get("pays"),
                         models=k.get("models") or ([k["model"]] if k.get("model") else []), state=k.get("state"),
                         workspaces=[w.get("name") for w in part.get("workspaces") or [] if w.get("on")]))
    out = Keys(rows)
    if not d.get("open", True):
        print(d.get("note") or "Your own keys are not open for this account yet.")
    return out


def rm(provider=None, kind=None):
    """Remove your own key (by provider, or by kind). Calls go back to LogicPacks credits."""
    if mocked():
        from ._base import STATE
        STATE["mock_ai"].own.pop(provider, None)
        from lp import aiapi
        aiapi._models.update(rows=None)
        return Info(removed=provider)
    r = lp_call(_own().rm, kind or _own().kind_of(provider or "openai"))
    from lp import aiapi
    aiapi._models.update(rows=None)
    return Info(r or {"removed": provider or kind})


def local():
    """Keys in this computer's own LogicPacks vault (for `lp run` placeholders), masked. Never the values."""
    if mocked():
        return Table()
    from lp.vault import Vault
    meta = lp_call(lambda: Vault().meta())
    return Table(Info(name=k, hint=(m or {}).get("hint"), provider=(m or {}).get("provider"), hosts=(m or {}).get("hosts"))
                 for k, m in sorted(meta.items()))


def _mown():
    from ._base import STATE
    return STATE.setdefault("own_extra", {"pays": {}, "model": {}, "ws": {}})


def test(kind="coding"):
    """One free call to the provider with your saved key."""
    if mocked():
        return Info(ok=True, kind=kind, note="mock mode: nothing was sent")
    return Info(lp_call(_own().test, kind))


def pays(who, kind="coding"):
    """Who pays: "own" (your key) or "credits" (LogicPacks credits)."""
    if who not in ("own", "credits"):
        raise Error('who is "own" or "credits"')
    if mocked():
        _mown()["pays"][kind] = who
        return Info(kind=kind, pays=who)
    return Info(lp_call(_own().pays, who, kind))


def model(name, kind="coding", video=False):
    """The model your key answers with (media: the picture model, or video=True the video model)."""
    if mocked():
        _mown()["model"][(kind, video)] = name
        return Info(kind=kind, model=name, video=video)
    return Info(lp_call(_own().model, name, kind, video))


def per_model(workspace, models=None, kind="coding"):
    """Which models run on your key in one workspace (the rest on credits); models=None: all of them."""
    if mocked():
        _mown()["ws"].setdefault(workspace, {})["models"] = models
        return Info(workspace=workspace, models=models)
    return Info(lp_call(_own().per_model, workspace, models, kind))


def workspace(name, on, kind="coding"):
    """Use your key in that workspace (on=True) or not."""
    if mocked():
        _mown()["ws"].setdefault(name, {})["on"] = bool(on)
        return Info(workspace=name, on=bool(on))
    return Info(lp_call(_own().workspace, name, on, kind))

