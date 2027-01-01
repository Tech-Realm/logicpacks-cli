"""`lp keys own`: your own AI provider keys (BYOK), the same as Settings > Your own keys on the web. Your keys pay instead of
LogicPacks credits: chat models (OpenAI, Anthropic, Google, DeepSeek, Mistral, Groq, OpenRouter, xAI, or any OpenAI-compatible
endpoint), and images and video (Replicate, --media).

    lp keys own ls                               your keys (masked): with LogicPacks and on this computer, who pays, where they are used
    lp keys own providers                        the providers you can bring a key for
    lp keys own add openai                       asks for the key (hidden); or: `... | lp keys own add openai --stdin`
    lp keys own add openai --local               keep it on this computer only: lp ask/chat call OpenAI straight from here
    lp keys own add custom --name mylitellm --base-url https://llm.example.com/v1
                                                 any OpenAI-compatible endpoint (LiteLLM, vLLM, Ollama over a tunnel, Together)
    lp keys own test openai                      one free call to the provider with that key
    lp keys own rm openai                        remove that key (with LogicPacks and on this computer)
    lp keys own add replicate --media            the images and video key; test --media, rm --media, use, model, models and
    lp keys own use own|credits [--media]        workspace work on it (and on the one coding key that pays in workspaces,
    lp keys own model gpt-5.1 [--media]          lp keys own add PROVIDER --workspaces)
    lp keys own models WORKSPACE a,b | --all
    lp keys own workspace WORKSPACE on|off

Models of your keys are own:<provider>/<model> (a custom endpoint: own:<name>/<model>); lp models lists them in their own
section. They are always billed to your own provider account, 0 credits. lp ask and lp chat call the provider straight from
this computer with the copy in your local vault (never through LogicPacks). The key goes to LogicPacks once (sealed for the
gateway) unless you say --local. It is never printed, never taken from the command line, and no answer or tool result carries it.
Print-free: ls(), add(provider, value, kind, local), add_custom(name, base_url, value, local), rm(kind), rm_slot(name),
test(kind), test_slot(name), pays(who, kind), providers(); server_body(...) is the one place the server's request body is made.
"""
import argparse
import getpass
import json
import os
import re
import sys

from . import ownproviders as op
from .util import LpError, term_safe

VAULT_NAME = dict({p: x["vault"] for p, x in op.PROVIDERS.items()},
                  **{a: op.PROVIDERS[p]["vault"] for a, p in op.ALIASES.items() if p in op.PROVIDERS})
MEDIA_PROVIDERS = tuple(p for p, x in op.PROVIDERS.items() if x["kind"] == "media")
RING_PROVIDERS = tuple(p for p, x in op.PROVIDERS.items() if x["kind"] == "coding")
SAFE_KEY_FIELDS = ("provider", "hint", "last4", "state", "added", "created", "model", "models", "video", "tested", "ok", "error")
SAFE_RING_FIELDS = ("slot", "provider", "name", "label", "base", "base_url", "hint", "last4", "state", "added", "created", "tested",
                    "ok", "error", "models")


def server_body(act, kind=None, **fields):
    """The request body for the launcher's own-key door, in one place.
    ring (one key per chat provider + up to 5 custom endpoints, billed to the person, 0 credits):
        ring-save {provider, key, base?, name?} (custom: provider "custom", base, name), ring-test {slot}, ring-remove {slot}
    coding / media (the workspace coding key and the images+video key):
        save {kind, provider, key}, remove, test, pays {pays}, model {model|video}, permodel {name, models}, workspace {name, on}"""
    b = {"act": act}
    if kind:
        b["kind"] = kind
    for k, v in fields.items():
        if v is not None or k == "models":
            b[k] = v
    return b


def _call(body=None):
    from . import webapi
    return webapi.call("own-key", body)


def kind_of(provider, kind=None):
    if kind:
        return kind
    return "media" if op.canon(provider) in MEDIA_PROVIDERS else "coding"


def _safe(d, fields):
    out = {}
    for x in fields:
        v = d.get(x)
        if x not in d or isinstance(v, dict):
            continue
        if isinstance(v, list):
            v = [y for y in v if isinstance(y, (str, int, float))]
        out[x] = v
    return out


def _safe_key(k):
    """What may be shown about a saved key: never its value."""
    if not isinstance(k, dict):
        return {"saved": bool(k)}
    out = _safe(k, SAFE_KEY_FIELDS)
    out["saved"] = True
    return out


def _ring(r):
    """The server's ring, as a list of slots with safe fields only (it may come as a list or as {slot: {...}})."""
    if isinstance(r, dict):
        rows = r.get("slots") if isinstance(r.get("slots"), list) else \
            (r.get("keys") or []) + (r.get("custom") or []) if isinstance(r.get("keys"), list) else \
            [dict(v, slot=v.get("slot") or k) for k, v in r.items() if isinstance(v, dict)]
    elif isinstance(r, list):
        rows = r
    else:
        return []
    return [_safe(x, SAFE_RING_FIELDS) for x in rows if isinstance(x, dict)]


def _part(d, kind):
    p = d.get("media") if kind == "media" else d
    if not isinstance(p, dict):
        return None
    return {"kind": kind, "key": _safe_key(p.get("key")) if p.get("key") else None, "pays": p.get("pays"), "paused": p.get("paused"),
            "off": bool(p.get("off")), "left": p.get("left"), "providers": p.get("providers") or [],
            "workspaces": [{k: w.get(k) for k in ("name", "on", "day", "used", "models", "off")} for w in p.get("workspaces") or []],
            "people": [{k: w.get(k) for k in ("id", "name", "in", "on", "day", "used")} for w in p.get("people") or []]}


def view(d):
    if d.get("none"):
        return {"open": False, "parts": [], "ring": [], "note": "Your own keys are not open for this account yet."}
    parts = [x for x in (_part(d, "coding"), _part(d, "media")) if x]
    out = {"open": True, "parts": parts, "ring": _ring(d.get("ring"))}
    if d.get("ring_hidden"):     # the server shows the ring only to a sign-in made by hand (browser-approved lp login)
        out["ring_note"] = "Your own provider keys with LogicPacks show here after `lp login` (approved in your browser)."
    return out


def local():
    """The own keys on this computer (masked hint only) and the custom endpoints (no secrets in either)."""
    eps = op.endpoints()
    keys = []
    for vname, m in sorted(op.local_keys().items()):
        prov = m.get("provider") or "?"
        row = {"provider": prov, "vault": vname, "hint": m.get("hint"), "kind": op.kind_of(prov) if prov in op.PROVIDERS else "coding",
               "registered": bool(m.get("registered")), "created": m.get("created")}
        if prov in eps:
            row.update(custom=True, base_url=eps[prov].get("base_url"), models=len(eps[prov].get("models") or []))
        keys.append(row)
    have = {k["provider"] for k in keys}
    endpoints = [{"name": n, "base_url": e.get("base_url"), "models": len(e.get("models") or []), "key_here": n in have}
                 for n, e in sorted(eps.items())]
    return {"keys": keys, "endpoints": endpoints}


def _with_server(fn):
    """The server's view, or {server_error} when it can't be reached / says no; never raises."""
    try:
        return view(fn())
    except LpError as e:
        return {"open": None, "parts": [], "ring": [], "server_error": str(e)}


def ls():
    """The server's view (if reachable) plus what is on this computer."""
    v = _with_server(_call)
    v["local"] = local()
    return v


def providers():
    """The providers table (lp/ownproviders.py PROVIDERS) and what a custom endpoint takes."""
    rows = [{"name": p, "label": x["label"], "kind": x["kind"], "base_url": x["base"], "direct": x["kind"] == "coding"}
            for p, x in op.PROVIDERS.items()]
    rows.append({"name": op.CUSTOM, "label": "OpenAI-compatible endpoint", "kind": "coding", "base_url": None, "direct": True})
    return {"providers": rows, "custom_fields": dict(op.CUSTOM_FIELDS)}


def _check_value(value):
    value = str(value or "").strip()
    if not 8 <= len(value) <= 400 or any(not 32 < ord(c) < 127 for c in value):
        raise LpError("that doesn't look like a key")
    return value


def _vault_put(provider, vname, value, hosts=None):
    """A copy in the local vault (masked metadata, never printed). Returns the vault name."""
    import secrets
    from . import scan, util
    from .keycmds import PROVIDER_HOSTS, _vault
    v = _vault()
    old = v.meta().get(vname) or {}
    m = {"placeholder": old.get("placeholder") or "lp_sealed_" + secrets.token_hex(10), "hint": scan.mask(value), "provider": provider,
         "hosts": hosts if hosts is not None else PROVIDER_HOSTS.get(provider, []), "packs": old.get("packs") or [],
         "rate": old.get("rate"), "created": util.now(), "own_key": True, "registered": False}
    v.put(vname, value, m)
    op.forget_models(provider)
    return vname


def _mark_registered(vname, yes=True):
    try:
        from .keycmds import _vault
        v = _vault()
        m = v.meta()
        if vname in m:
            m[vname]["registered"] = bool(yes)
            v.save_meta(m)
    except Exception:
        pass


def _register(saved, body, vname):
    """Send one save to the server; a failure (also the door's "not there yet") keeps the local copy and is reported."""
    try:
        d = _call(body)
    except LpError as e:
        if not saved.get("vault"):
            raise
        saved["server_error"] = str(e)
        return {"open": None, "parts": [], "ring": []}
    saved["registered"] = True
    if vname:
        _mark_registered(vname)
    return view(d) if isinstance(d, dict) else {}


def add(provider, value, kind=None, vault=True, local=False, workspaces=False):
    """Save a known provider's key. Chat providers go to your ring with LogicPacks (ring-save) and stay in this computer's vault
    for direct calls; local=True keeps it here only. --media (Replicate) and workspaces=True use the coding/media key (save).
    When LogicPacks can't take it, the local copy stays and the answer says why (saved.server_error)."""
    provider = op.canon(provider)
    if not provider:
        raise LpError("which provider? e.g. lp keys own add openai")
    if provider == op.CUSTOM:
        raise LpError("lp keys own add custom --name NAME --base-url URL")
    if provider in op.endpoints():
        raise LpError("%s is a custom endpoint: lp keys own add custom --name %s --base-url URL replaces it" % (provider, provider))
    value = _check_value(value)
    kind = kind_of(provider, kind)
    ring = kind == "coding" and not workspaces
    vname = VAULT_NAME.get(provider) if kind == "coding" or not local else None
    if ring and provider not in RING_PROVIDERS:
        raise LpError("own keys work for: %s (or any OpenAI-compatible endpoint: lp keys own add custom ...)" % ", ".join(RING_PROVIDERS))
    if local and kind == "media":
        raise LpError("image and video keys work through LogicPacks only: lp keys own add %s --media" % provider)
    if local and not vault:
        raise LpError("--local keeps the key in this computer's vault; leave out --no-vault")
    if workspaces and kind == "coding" and provider not in WORKSPACE_PROVIDERS:
        # the web refuses these for the workspaces' coding key; lp stored them here as if that worked (r5-keys-cli-web-own-key-check-parity)
        raise LpError("the key that pays in workspaces can be from: %s. Nothing was saved. For lp ask and agent here: lp keys own add %s"
                      % (", ".join(WORKSPACE_PROVIDERS), provider))
    if local and kind == "coding" and provider in op.PROVIDERS:     # kept here only, so LogicPacks never checks it: this computer does
        _refused_here(provider, value)
    saved = {"provider": provider, "kind": "ring" if ring else kind, "vault": None, "local": bool(local), "registered": False}
    if vault and vname:
        try:
            saved["vault"] = _vault_put(provider, vname, value)
        except Exception as e:
            if local:
                raise LpError("could not keep the key in this computer's vault: %s" % type(e).__name__)
            saved["vault_error"] = "no copy on this computer (%s)" % type(e).__name__
    if local:
        v = {}
    elif ring:
        v = _register(saved, server_body("ring-save", provider=provider, key=value), saved["vault"])
    else:
        v = _register(saved, server_body("save", kind, provider=provider, key=value), saved["vault"])
    del value
    return dict(v, saved=saved, local=globals()["local"]())


WORKSPACE_PROVIDERS = ("openrouter", "openai", "deepseek", "google", "groq", "mistral", "together")   # the launcher's coding-key list (gemini = google)


def _refused_here(provider, value):
    """Before anything is kept: the provider's own free check (/models). A key it refuses is not stored, as the web refuses it; a check
    that can't be made (network) decides nothing."""
    base, auth, _ = op._where(provider)
    try:
        op.list_remote(base, auth, value, timeout=15)
    except LpError as e:
        if re.search(r" answered (401|403)\b", str(e)):
            raise LpError("%s refused this key (%s). Nothing was saved." % (provider, str(e).split(": ", 1)[-1] if ": " in str(e) else "not valid"), code=2)


def add_custom(name, base_url, value, local=False):
    """A custom OpenAI-compatible endpoint: the URL is checked (https, or http to localhost / a tunnel host), its /models is
    fetched with the key from this computer, and name, URL and models stay here (lp/ownproviders.py); the key goes in the vault
    as LP_OWN_<NAME>_KEY, and (unless local) to your ring with LogicPacks."""
    value = _check_value(value)
    ep = op.add_custom(name, base_url, value)
    from urllib.parse import urlsplit
    vname = op.vault_name(op.CUSTOM, ep["name"])
    try:
        _vault_put(ep["name"], vname, value, hosts=[urlsplit(ep["base_url"]).hostname])
    except Exception as e:
        op.remove_custom(ep["name"])
        raise LpError("could not keep the key in this computer's vault: %s" % type(e).__name__)
    op.remember_models(ep["name"], ep["models"])
    saved = {"provider": ep["name"], "kind": "ring", "custom": True, "base_url": ep["base_url"], "models": ep["models"], "vault": vname,
             "local": bool(local), "registered": False}
    v = {} if local else _register(saved, server_body("ring-save", provider=op.CUSTOM, key=value, base=ep["base_url"], name=ep["name"]),
                                   vname)
    del value
    return dict(v, saved=saved, local=local_view())


def local_view():
    return local()


def rm(kind="coding"):
    return view(_call(server_body("remove", kind)))


def _local_vname(prov):
    if prov in op.PROVIDERS:
        return op.vault_name(prov)
    return op.vault_name(op.CUSTOM, prov)


def rm_slot(name, local_only=False):
    """Remove one own key: from your ring with LogicPacks (ring-remove) and from this computer (the vault entry and, for a
    custom endpoint, its entry). A server failure is reported; the local removal still happens."""
    prov = op.canon(name)
    if not op.NAME_RE.match(prov or ""):
        raise LpError("lp keys own rm <provider or endpoint name> (lp keys own ls)")
    vname = _local_vname(prov)
    gone_key = False
    if vname in op.local_keys():
        from .keycmds import _vault
        gone_key = bool(_vault().delete(vname))
    gone_ep = op.remove_custom(prov) if prov not in op.PROVIDERS else False
    op.forget_models(prov)
    out = {"removed": {"provider": prov, "key_here": gone_key, "endpoint": bool(gone_ep), "server": False}}
    if not local_only:
        try:
            out.update(view(_call(server_body("ring-remove", slot=prov))))
            out["removed"]["server"] = True
        except LpError as e:
            out["server_error"] = str(e)
    if not (gone_key or gone_ep or out["removed"]["server"]):
        raise LpError("no own key named %s here%s (lp keys own ls)" % (name, ": " + out["server_error"] if out.get("server_error") else ""))
    out["default_cleared"] = _drop_default(prov)
    out["local"] = local()
    return out


def _drop_default(prov):
    """The default model of this computer was own:<prov>/...: with its key gone it only failed ("no own key for ...") until someone noticed.
    Back to the account's default (r3-keys-own-rm-stale-default-model). The model that was dropped, else None."""
    from . import settings
    try:
        m = settings.computer().get("model") or ""
        if m.startswith("own:%s/" % prov):
            os.remove(settings._computer_file())
            return m
    except (OSError, LpError, AttributeError):
        pass
    return None


def test(kind="coding"):
    return view(_call(server_body("test", kind)))


def test_local(name):
    """One free call (its /models) straight from this computer with the copy here."""
    prov = op.canon(name)
    base, auth, vname = op._where(prov)
    key = op._key(vname)
    ids = op.list_remote(base, auth, key, timeout=20)
    op.remember_models(prov, ids)
    out = {"provider": prov, "ok": True, "where": "this computer", "models": len(ids)}
    if prov not in op.PROVIDERS and ids:
        # An endpoint of one's own: a /models that answers says little (r4-keys-key-tests-dont-test: "works" while every chat got 400).
        # One chat of one token to the first model; a provider's key keeps the free /models check.
        try:
            op._req("POST", base, "/chat/completions", auth, key, {"model": ids[0], "max_tokens": 1,
                                                                   "messages": [{"role": "user", "content": "hi"}]}, timeout=30).close()
            out["chat"] = ids[0]
        except LpError as e:
            out.update(ok=False, error="it lists %d models, but a chat with %s failed: %s" % (len(ids), ids[0], e))
    return out


def test_slot(name, local_only=False):
    """ring-test with LogicPacks; a key kept only on this computer (or local_only) is tested from here instead."""
    prov = op.canon(name)
    m = op.local_keys().get(_local_vname(prov))
    if local_only or (m and not m.get("registered")):
        return test_local(prov)
    d = _call(server_body("ring-test", slot=prov))
    v = view(d) if isinstance(d, dict) else {}
    res = _safe(d, ("ok", "error", "models", "tested", "state")) if isinstance(d, dict) else {}
    return dict(v, test=dict(res, provider=prov, where="LogicPacks"))


def pays(who, kind="coding"):
    if who not in ("own", "credits"):
        raise LpError("own or credits")
    return view(_call(server_body("pays", kind, pays=who)))


def model(name, kind="coding", video=False):
    """The model your key answers with (media: the picture model, or video=True the video model)."""
    return view(_call(server_body("model", kind, **{("video" if video else "model"): name})))


def per_model(workspace, models=None, kind="coding"):
    """models: a list of model ids that run on your key in this workspace (the rest on credits); None = all of them."""
    return view(_call(server_body("permodel", kind, name=workspace, models=models)))


def workspace(name, on, kind="coding"):
    return view(_call(server_body("workspace", kind, name=name, on=bool(on))))


# ------------------------------------------------------------------ CLI (`lp keys own ...`, dispatched from lp/cli.py main)
def read_secret(provider, use_stdin=False):
    """The key, from a hidden prompt or one line of stdin: never from argv."""
    if use_stdin or not sys.stdin.isatty():
        v = sys.stdin.readline().strip()
    else:
        v = getpass.getpass("%s key (hidden, not saved in your shell history): " % provider).strip()
    if not v:
        raise LpError("no key given")
    return v


def _text(v):
    lines = []
    if v.get("server_error"):
        lines.append("LogicPacks: %s" % op._redact(v["server_error"], None))
    elif v.get("open") is False:
        lines.append(v.get("note") or "not open")
    if v.get("ring_note"):
        lines.append(v["ring_note"])
    for r in v.get("ring") or []:
        lines.append("your key  %-14s %s%s%s" % (r.get("slot") or r.get("provider") or "?",
                                                 r.get("hint") or ("..." + str(r["last4"]) if r.get("last4") else "(saved)"),
                                                 "  " + str(r.get("base") or r.get("base_url")) if r.get("base") or r.get("base_url") else "",
                                                 "  (%s)" % r["state"] if r.get("state") else ""))
    for p in v.get("parts") or []:
        k = p["key"]
        what = "workspace coding tokens" if p["kind"] == "coding" else "images and video"
        if k:
            lines.append("%s: %s key %s%s, pays: %s%s" % (what, k.get("provider") or "?", k.get("hint") or ("..." + k["last4"] if k.get("last4") else "(saved)"),
                                                      " (%s)" % k["state"] if k.get("state") else "", p["pays"], "  [switched off]" if p["off"] else ""))
        else:
            lines.append("%s: no key saved (pays: LogicPacks credits)" % what)
        for w in p["workspaces"]:
            lines.append("    workspace %-20s %s%s" % (w["name"], "uses it" if w["on"] else "not used", "" if w.get("models") is None else
                                                    " for %s" % ", ".join(w["models"] or []) or " for no model"))
    loc = v.get("local") or {}
    eps = {e["name"]: e for e in loc.get("endpoints") or []}
    for k in loc.get("keys") or []:
        e = eps.get(k["provider"])
        lines.append("on this computer  %-14s %s%s%s" % (k["provider"], k.get("hint") or "(saved)",
                                                          "  %s, %s models" % (e["base_url"], e["models"]) if e else "",
                                                          "" if k.get("registered") else "  (this computer only)"))
    for n, e in eps.items():
        if not e.get("key_here"):
            lines.append("on this computer  %-14s %s  (no key here: lp keys own add custom --name %s --base-url ...)" % (n, e["base_url"], n))
    return term_safe("\n".join(lines), lines=True) or "no own keys yet (lp keys own add openai)"


def main(argv):
    p = argparse.ArgumentParser(prog="lp keys own", description=__doc__.split("\nPrint-free:")[0].strip(),
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="Model ids: own:<provider>/<model>. The key is asked for hidden (or --stdin), never on the command line.")
    p.add_argument("action", nargs="?", default="ls", choices=["ls", "add", "rm", "test", "use", "model", "models", "workspace", "providers"])
    p.add_argument("args", nargs="*")
    p.add_argument("--media", action="store_true", help="the images and video key")
    p.add_argument("--stdin", action="store_true", help="add: read the key from stdin")
    p.add_argument("--local", action="store_true", help="add: keep the key on this computer only, for direct calls (not sent to "
                   "LogicPacks); test/rm NAME: only here")
    p.add_argument("--name", help="add custom: a short name for the endpoint (letters, digits, -)")
    p.add_argument("--base-url", help="add custom: its OpenAI-compatible base URL (https://, or http:// to localhost / *.ts.net)")
    p.add_argument("--workspaces", action="store_true", help="add: the one coding key that pays in workspaces (instead of your keys)")
    p.add_argument("--all", action="store_true", help="models: every model on your key")
    p.add_argument("--video", action="store_true", help="model --media: the video model")
    p.add_argument("--no-vault", action="store_true", help="add: do not keep a copy on this computer")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    kind = "media" if a.media else "coding"
    if a.action == "ls":
        v = ls()
    elif a.action == "providers":
        v = providers()
    elif a.action == "add":
        if len(a.args) != 1:
            raise LpError("lp keys own add <provider> (the key is asked for, never written on the command line)")
        prov = op.canon(a.args[0])
        if prov == op.CUSTOM:
            if not a.name or not a.base_url:
                raise LpError("lp keys own add custom --name NAME --base-url URL")
            op.check_base_url(a.base_url)          # before asking for the key
            v = add_custom(a.name, a.base_url, read_secret(a.name, a.stdin), local=a.local)
        else:
            if a.name or a.base_url:
                raise LpError("--name and --base-url go with: lp keys own add custom")
            v = add(prov, read_secret(prov, a.stdin), "media" if a.media else None, vault=not a.no_vault, local=a.local,
                    workspaces=a.workspaces)
    elif a.action == "rm":
        v = rm_slot(a.args[0], a.local) if len(a.args) == 1 and not a.media else rm(kind)
    elif a.action == "test":
        v = test_slot(a.args[0], a.local) if len(a.args) == 1 and not a.media else test(kind)
    elif a.action == "use":
        if len(a.args) != 1:
            raise LpError("lp keys own use own|credits [--media]")
        v = pays(a.args[0], kind)
    elif a.action == "model":
        if len(a.args) != 1:
            raise LpError("lp keys own model <model> [--media]")
        v = model(a.args[0], kind, a.video)
    elif a.action == "models":
        if not a.args or (len(a.args) < 2 and not a.all):
            raise LpError("lp keys own models <workspace> a,b,c | --all")
        v = per_model(a.args[0], None if a.all else [x for x in a.args[1].split(",") if x], kind)
    else:   # workspace
        if len(a.args) != 2 or a.args[1] not in ("on", "off"):
            raise LpError("lp keys own workspace <workspace> on|off")
        v = workspace(a.args[0], a.args[1] == "on", kind)
    bad = 2 if a.action == "ls" and v.get("server_error") else 0      # a refusal is not exit 0 (r3-keys-keys-help-own-exit-codes)
    if a.json:
        print(json.dumps(v, indent=2))
        return bad
    if a.action == "providers":
        for r in v["providers"]:
            print("%-12s %-28s %-7s %s" % (r["name"], r["label"], r["kind"], r["base_url"] or "--name NAME --base-url URL (models from <base>/models)"))
        return 0
    if a.action == "add":
        s = v["saved"]
        where = []
        if s.get("registered"):
            where.append("with LogicPacks")
        if s.get("vault"):
            where.append("on this computer (%s)" % s["vault"])
        print("saved your %s key %s" % (s["provider"], " and ".join(where) or ""))
        if s.get("custom"):
            ids = op.good_ids(s["models"])
            print(term_safe("%s: %d models from %s/models, e.g. own:%s/%s" % (s["provider"], len(ids), s["base_url"], s["provider"],
                                                                             ids[0] if ids else "MODEL")))
        if s.get("server_error"):
            print("LogicPacks did not take it (kept on this computer): %s" % op._redact(s["server_error"], None))
        if s.get("vault_error"):
            print("note: %s" % s["vault_error"])
        v = {k: x for k, x in v.items() if k != "server_error"} if s.get("server_error") else v
    elif a.action == "rm" and v.get("removed"):
        r = v["removed"]
        where = (["with LogicPacks"] if r["server"] else []) + (["on this computer"] if r["key_here"] or r["endpoint"] else [])
        print("removed %s %s" % (r["provider"], " and ".join(where)))
        if v.get("default_cleared"):
            print("your default model was %s: back to your account's default (lp models use NAME picks another)" % v["default_cleared"])
    elif a.action == "test" and (v.get("where") or v.get("test")):
        t = v.get("test") or v
        print("%s: %s (%s%s)" % (t["provider"], "works" if t.get("ok", True) else "failed: %s" % op._redact(t.get("error"), None), t["where"],
                                 ", %s models" % t["models"] if isinstance(t.get("models"), int) else ""))
        if not v.get("parts"):
            return 0 if t.get("ok", True) else 2
    print(_text(v))
    return bad
