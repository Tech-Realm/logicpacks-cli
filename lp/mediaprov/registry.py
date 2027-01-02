"""Which media adapters and models exist, where their keys come from, and the one call that runs any of them.

    from lp.mediaprov import registry
    registry.providers()                  [{id, label, kinds, keys, keys_all, local, has_key}]   (key VALUES never)
    registry.models(kind=None, provider=None)
                                          [{id, provider, model, kind, kinds, label, note, local}]
    registry.find("own:bfl/flux-dev")     the model entry ("bfl/flux-dev", "flux-dev" when unique, "local:comfyui/<ckpt>")
    registry.generate(model, prompt, opts=None, key=None, out_dir=None, timeout=None, http=None, sleep=time.sleep)
                                          -> MediaResult.to_dict() (lp/mediaprov/result.py: the same keys for every
                                             model; built by result.normalize() per provider); raises contract.MediaError

The catalog is lp/mediaprov/models.json (so listing models imports no adapter and stays fast). It is built from the
adapters' PROVIDER / MODELS: `python -m lp.mediaprov.registry --write` rebuilds it, and a test checks it matches.

Keys: the environment first, then this computer's vault (lp keys add <NAME>), read only when a call needs them and never
printed. Kling needs two (KLING_ACCESS_KEY + KLING_SECRET_KEY). localgen needs none (ComfyUI / A1111 on this computer).
Nothing here calls the LogicPacks API: own keys and local servers work when it is down.
"""
import importlib
import json
import os
import re
import sys
import tempfile
import time

from . import contract, result

ADAPTERS = ("bfl", "ideogram", "kling", "localgen", "luma", "minimax", "recraft", "runway", "stability")
CATALOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.json")

# Option words every adapter takes (lpc gen --ratio/--seconds/--image/--negative), mapped to each adapter's own name
# when it uses another one. An option the adapter already has under its own name is passed through untouched.
_ALIASES = {
    "kling": {"ratio": "aspect_ratio", "seconds": "duration", "negative": "negative_prompt"},
    "luma": {"ratio": "aspect_ratio", "seconds": "duration", "image": "image_url"},
    "minimax": {"duration": "seconds"},
    "recraft": {"negative": "negative_prompt"},
    "runway": {"seconds": "duration"},
    "stability": {"aspect_ratio": "ratio"},
    "bfl": {"aspect_ratio": "ratio"},
    "ideogram": {"aspect_ratio": "ratio"},
}
# Runway takes pixel ratios; the usual words map to its sizes.
_RUNWAY_RATIO = {"video": {"16:9": "1280:720", "9:16": "720:1280", "1:1": "960:960", "4:3": "1104:832", "3:4": "832:1104",
                           "21:9": "1584:672"},
                 "image": {"16:9": "1920:1080", "9:16": "1080:1920", "1:1": "1024:1024", "4:3": "1440:1080",
                           "3:4": "1080:1440", "21:9": "2112:912"}}
# How each adapter saves: "out_dir" (it writes files there), "download" (ideogram: fetch inside the call, bytes back),
# None (the contract writes bytes / downloads URLs itself).
_SAVE = {"bfl": "out_dir", "kling": "out_dir", "localgen": "out_dir", "minimax": "out_dir", "recraft": "out_dir",
         "runway": "out_dir", "ideogram": "download", "luma": None, "stability": None}

_CAT = None


# ------------------------------------------------------------------ catalog
def adapter(provider):
    if provider not in ADAPTERS:
        raise contract.MediaError("not_found", "no media provider %r (one of %s)" % (provider, ", ".join(ADAPTERS)),
                                  provider=provider)
    return importlib.import_module("lp.mediaprov." + provider)


def _provider_entry(pid, mod):
    p = mod.PROVIDER if isinstance(mod.PROVIDER, dict) else {}
    keys = list(p.get("keys") or getattr(mod, "KEY_NAMES", None) or [])
    if not keys:
        for attr in ("VAULT_KEY", "VAULT"):
            if isinstance(getattr(mod, attr, None), str):
                keys = [getattr(mod, attr)]
    if pid == "bfl":
        label = mod.PROVIDER_ENTRY["label"]
    elif pid == "luma":
        label = "Luma"
    else:
        label = p.get("label") or p.get("name") or pid
    models = _models_of(pid, mod)
    kinds = sorted({k for m in models for k in m["kinds"]})
    return {"label": label, "keys": keys, "keys_all": pid == "kling", "kinds": kinds, "local": pid == "localgen",
            "base_env": p.get("env_base") or getattr(mod, "BASE_ENV", None) or
            ("LP_MEDIAPROV_%s_BASE" % pid.upper() if pid != "localgen" else None)}


def _models_of(pid, mod):
    raw = mod.MODELS
    items = [dict(v, id=k) for k, v in raw.items()] if isinstance(raw, dict) else [dict(m) for m in raw]
    out = []
    for m in items:
        name = m.get("model") or m.get("name") or m.get("server") or m["id"].split("/", 1)[-1]
        kinds = list(m.get("kinds") or [m.get("kind") or "image"])
        label = m.get("label") or ("Kling " + re.sub(r"(\d)-(\d)", r"\1.\2", name[len("kling-"):]).replace("-", " ")
                                   if pid == "kling" else name)
        e = {"id": m["id"], "provider": pid, "model": name, "kind": m.get("kind") or kinds[0], "kinds": kinds,
             "label": label, "note": m.get("note") or ""}
        if pid == "kling" and not m.get("text2video", True):
            e["needs_image"] = True
        elif m.get("needs_image"):
            e["needs_image"] = True
        out.append(e)
    return out


def build_catalog():
    """The catalog from the adapters themselves (what models.json must hold)."""
    providers, models = {}, []
    for pid in ADAPTERS:
        mod = adapter(pid)
        providers[pid] = _provider_entry(pid, mod)
        models.extend(_models_of(pid, mod))
    return {"_": "Own-key and local media models (lp/mediaprov). Built from the adapters by "
                 "`python -m lp.mediaprov.registry --write`; tests/test_mediaprov_contract.py checks it matches.",
            "version": 1, "providers": providers, "models": models}


def catalog():
    global _CAT
    if _CAT is None:
        with open(CATALOG, encoding="utf-8") as f:
            _CAT = json.load(f)
    return _CAT


def models(kind=None, provider=None):
    return [dict(m) for m in catalog()["models"]
            if (kind is None or kind in m["kinds"]) and (provider is None or m["provider"] == provider)]


def providers(env=None, vault=True):
    out = []
    for pid, p in catalog()["providers"].items():
        d = dict(p, id=pid)
        d["has_key"] = True if p["local"] else key_for(pid, env=env, vault=vault) is not None
        out.append(d)
    return out


def find(model):
    """The catalog entry for a model word, or MediaError(not_found)."""
    m = str(model or "").strip()
    cat = catalog()["models"]
    for e in cat:
        if m == e["id"]:
            return dict(e)
    if m.startswith("local:"):
        base = m.split("/", 1)[0]
        for e in cat:
            if e["id"] == base:
                return dict(e, id=m)                      # local:comfyui/<checkpoint>: the adapter picks the checkpoint
    if m.startswith("own:"):
        m = m[4:]
    if "/" in m:
        pid, name = m.split("/", 1)
        hits = [e for e in cat if e["provider"] == pid and e["model"] == name]
    else:
        hits = [e for e in cat if e["model"] == m]
    if len(hits) == 1:
        return dict(hits[0])
    if len(hits) > 1:
        raise contract.MediaError("not_found", "%r matches several models: %s" % (model, ", ".join(e["id"] for e in hits)),
                                  hint="name it with its provider, e.g. %s" % hits[0]["id"])
    raise contract.MediaError("not_found", "no media model %r" % (model,))


# ------------------------------------------------------------------ keys
def _good(v):
    return isinstance(v, str) and 4 <= len(v.strip()) <= 1000 and all(32 < ord(c) < 127 for c in v.strip())


def _vault_get(name):
    """A vault key's value, or None. Never printed; any vault problem is 'no key'."""
    if os.environ.get("LP_MEDIAPROV_NO_VAULT"):
        return None
    try:
        from ..ownmedia import _vault_get as get
        v = get(name)
    except Exception:
        return None
    return v if _good(v) else None


def key_for(provider, env=None, vault=True):
    """The key value for a provider (a dict for kling), or None. SECRET: never print it."""
    env = os.environ if env is None else env
    p = catalog()["providers"].get(provider)
    if not p or p["local"]:
        return None

    def one(name):
        v = env.get(name)
        if _good(v):
            return v.strip()
        return _vault_get(name) if vault else None

    if p["keys_all"]:
        got = {n: one(n) for n in p["keys"]}
        return got if all(got.values()) else None
    for n in p["keys"]:
        v = one(n)
        if v:
            return v
    return None


# ------------------------------------------------------------------ the call
def _opts_for(pid, entry, opts, out_dir):
    o = {k: v for k, v in dict(opts or {}).items() if v is not None}
    for common, own in _ALIASES.get(pid, {}).items():
        if common in o and own not in o:
            o[own] = o.pop(common)
    d = o.get("duration")
    if pid == "luma" and ((isinstance(d, (int, float)) and not isinstance(d, bool)) or (isinstance(d, str) and d.isdigit())):
        o["duration"] = "%ss" % int(float(d))
    if pid == "kling" and isinstance(o.get("duration"), str) and o["duration"].rstrip("s").isdigit():
        o["duration"] = int(o["duration"].rstrip("s"))
    if pid == "runway" and isinstance(o.get("ratio"), str):
        o["ratio"] = _RUNWAY_RATIO[entry["kind"]].get(o["ratio"], o["ratio"])
    if pid == "localgen" and "kind" not in o:
        o["kind"] = entry["kind"]
    save = _SAVE[pid]
    if save == "out_dir":
        o.setdefault("out_dir", out_dir)
    elif save == "download":
        o.setdefault("download", True)
    return o


def _no_key(pid, entry, p):
    why = ""
    try:                                              # never blocks: cached account + background API probe
        from ..lpc import account
        c = account.credentials(entry["kind"] if entry["kind"] in ("image", "video") else "gen")
        if c.route == "credits":
            why = " (LogicPacks credits pay for the LogicPacks models in `lpc gen`, not for this one.)"
        elif c.api is False:
            why = " (The LogicPacks API is not answering right now, so LogicPacks credits are off too.)"
    except Exception:
        pass
    names = (" and " if p["keys_all"] else " or ").join(p["keys"])
    return contract.MediaError(
        "no_key", "%s needs your own %s key (%s); none on this computer.%s" % (entry["id"], p["label"], names, why),
        provider=pid, model=entry["id"], label=p["label"], keys=p["keys"], keys_all=p["keys_all"])


def generate(model, prompt, opts=None, key=None, out_dir=None, timeout=None, http=None, sleep=time.sleep):
    """Run one media model and return the one result shape (result.MediaResult.to_dict(): contract.result_from saves the
    files, result.normalize reads sizes/lengths and the provider's extras). Raises contract.MediaError only."""
    started = time.monotonic()
    entry = find(model)
    pid = entry["provider"]
    p = catalog()["providers"][pid]
    label = p["label"]
    if not isinstance(prompt, str) or not prompt.strip():
        raise contract.MediaError("bad_input", "a prompt is needed", provider=pid, model=entry["id"], label=label,
                                  keys=p["keys"])
    if key is None and not p["local"]:
        key = key_for(pid)
        if key is None:
            raise _no_key(pid, entry, p)
    secrets = contract.secrets_of(key)
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="lpc-media-")
    out_dir = os.path.abspath(os.path.expanduser(str(out_dir)))
    try:
        os.makedirs(out_dir, exist_ok=True)
        if not os.access(out_dir, os.W_OK):
            raise OSError(13, "not writable")
    except OSError as e:
        raise contract.MediaError("bad_input", "cannot write results to %s: %s" % (out_dir, e.strerror or e),
                                  provider=pid, model=entry["id"], label=label, keys=p["keys"])
    o = _opts_for(pid, entry, opts, out_dir)
    try:
        mod = adapter(pid)
        kw = {"sleep": sleep}
        if http is not None:
            kw["http"] = http
        if timeout is not None:
            kw["timeout"] = timeout
        target = entry["id"]
        if pid == "stability":
            target = mod.find_model(entry["id"])
        raw = mod.generate(target, prompt, o, key, **kw)
    except KeyboardInterrupt:
        raise
    except BaseException as e:                            # one error shape whatever the adapter raised
        if isinstance(e, SystemExit):
            raise contract.MediaError("provider", "%s adapter exited" % label, provider=pid, model=entry["id"],
                                      label=label, keys=p["keys"])
        raise contract.error_from(e, pid, entry["id"], secrets, label=label, keys=p["keys"]) from None
    base = contract.result_from(raw, pid, entry["id"], entry["kind"], out_dir, secrets, started=started, label=label,
                                keys=p["keys"])
    return result.normalize(pid, raw, base, opts=o, label=label, secrets=secrets, local=p["local"]).to_dict()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cat = build_catalog()
    text = json.dumps(cat, indent=1, ensure_ascii=False) + "\n"
    if "--write" in argv:
        with open(CATALOG, "w", encoding="utf-8") as f:
            f.write(text)
        print("wrote %s (%d models)" % (CATALOG, len(cat["models"])))
        return 0
    if "--check" in argv:
        with open(CATALOG, encoding="utf-8") as f:
            same = json.load(f) == cat
        print("models.json matches the adapters" if same else "models.json is stale: run --write")
        return 0 if same else 1
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
