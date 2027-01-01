"""Own-key providers, in one table, and calls straight from this computer with your own key (never through LogicPacks, never
on LogicPacks credits).

    PROVIDERS            name -> base URL, vault name, auth style, kind. The one place to change when a provider is added.
    CUSTOM_FIELDS        what a custom "OpenAI-compatible endpoint" takes (base URL + key + the models its /models lists).
    check_base_url(url)  the client-side rules for a custom base URL: https, except loopback and tunnel hosts.
    models(refresh)      [{id: "own:<provider>/<model>", provider, model}] for every own key in the local vault (cached a day).
    local_keys()         {vault name: masked metadata} of the own keys on this computer (never a value).
    chat(messages, "own:openai/gpt-5-mini", on_text) -> {message, usage, model, charged_usd: 0.0}

Model ids are "own:<provider>/<model>" (a custom endpoint: "own:<its name>/<model>"); lp models lists them in their own section.
"""
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .util import LpError

# name: base URL (OpenAI-compatible), vault name, auth ("bearer" | "anthropic"), kind (coding | media), label.
# Anthropic and Google answer OpenAI-format /chat/completions on these bases too. "no_usage": the provider refuses
# stream_options (so a streamed answer comes without a token count). coding = direct chat from lp; media = through LogicPacks only.
PROVIDERS = {
    "openai":     {"base": "https://api.openai.com/v1", "vault": "OPENAI_API_KEY", "auth": "bearer", "kind": "coding", "label": "OpenAI"},
    "anthropic":  {"base": "https://api.anthropic.com/v1", "vault": "ANTHROPIC_API_KEY", "auth": "anthropic", "kind": "coding", "label": "Anthropic"},
    "google":     {"base": "https://generativelanguage.googleapis.com/v1beta/openai", "vault": "GEMINI_API_KEY", "auth": "bearer",
                   "kind": "coding", "label": "Google"},
    "deepseek":   {"base": "https://api.deepseek.com/v1", "vault": "DEEPSEEK_API_KEY", "auth": "bearer", "kind": "coding", "label": "DeepSeek"},
    "mistral":    {"base": "https://api.mistral.ai/v1", "vault": "MISTRAL_API_KEY", "auth": "bearer", "kind": "coding", "label": "Mistral",
                   "no_usage": True},
    "groq":       {"base": "https://api.groq.com/openai/v1", "vault": "GROQ_API_KEY", "auth": "bearer", "kind": "coding", "label": "Groq"},
    "openrouter": {"base": "https://openrouter.ai/api/v1", "vault": "OPENROUTER_API_KEY", "auth": "bearer", "kind": "coding", "label": "OpenRouter"},
    "xai":        {"base": "https://api.x.ai/v1", "vault": "XAI_API_KEY", "auth": "bearer", "kind": "coding", "label": "xAI"},
    "replicate":  {"base": "https://api.replicate.com/v1", "vault": "REPLICATE_API_TOKEN", "auth": "bearer", "kind": "media", "label": "Replicate"},
}
ALIASES = {"gemini": "google", "claude": "anthropic", "openai-compatible": "custom"}
CUSTOM = "custom"
# A custom "OpenAI-compatible endpoint" (LiteLLM, vLLM, Ollama over a tunnel, Together, ...): what it takes. ownkeys.server_body
# sends these same fields (minus the key's value rules) when the server takes custom endpoints (ownkeys.SERVER_CUSTOM).
CUSTOM_FIELDS = {"name": "a short name for it (letters, digits, -), e.g. mylitellm",
                 "base_url": "its OpenAI-compatible base, e.g. https://llm.example.com/v1",
                 "key": "its key (asked for, hidden)", "models": "fetched from <base_url>/models"}
# http:// is allowed only to these: this computer, and tunnel hosts that are private to the person.
LOOPBACK = ("localhost",)
TUNNEL_SUFFIXES = (".ts.net", ".localhost")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
CACHE_SECONDS = 86400


def canon(provider):
    p = str(provider or "").strip().lower()
    return ALIASES.get(p, p)


def vault_name(provider, name=None):
    p = canon(provider)
    if p == CUSTOM:
        return "LP_OWN_%s_KEY" % re.sub(r"[^A-Z0-9]", "_", str(name or "").upper())
    return (PROVIDERS.get(p) or {}).get("vault")


def kind_of(provider):
    return (PROVIDERS.get(canon(provider)) or {}).get("kind", "coding")


# ------------------------------------------------------------------ custom endpoints (no secrets in this file)
def _ep_path():
    from . import util
    return util.path("own_endpoints.json")


def endpoints():
    try:
        with open(_ep_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_endpoints(d):
    p = _ep_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, p)


def _bad_ip(ip):
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved or (
        ip.version == 6 and ip.ipv4_mapped is not None and _bad_ip(ip.ipv4_mapped))


def check_base_url(url, resolve=False):
    """The client-side SSRF rules for a custom endpoint. Returns the cleaned URL or raises LpError.
    https:// only, except loopback (localhost, 127.x, ::1) and tunnel hosts (*.ts.net, *.localhost), which may use http://.
    No user:password@, no ?query or #fragment, no link-local / multicast / unspecified addresses (cloud metadata lives there).
    resolve=True also looks the name up and refuses it when it points at one of those."""
    raw = str(url or "").strip()
    u = urllib.parse.urlsplit(raw)
    try:
        host, _port = (u.hostname or "").lower().rstrip("."), u.port
    except ValueError:
        raise LpError("that base URL has a bad port")
    if u.scheme not in ("https", "http") or not host:
        raise LpError("the base URL starts with https:// (e.g. https://llm.example.com/v1)")
    if "@" in u.netloc or u.username or u.password:
        raise LpError("no user or password inside the URL: the key is asked for separately")
    if u.query or u.fragment or "?" in raw or "#" in raw or ".." in u.path or any(c.isspace() for c in raw):
        raise LpError("the base URL is the API root only, without ?, #, .. or spaces")
    loop = host in LOOPBACK
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        loop = ip.is_loopback
        if not loop and _bad_ip(ip):
            raise LpError("that address can't be an AI endpoint (link-local, multicast or unspecified)")
    tunnel = loop or host.endswith(TUNNEL_SUFFIXES)
    if u.scheme == "http" and not tunnel:
        raise LpError("only https:// keeps your key private on the way (http:// is fine for localhost and Tailscale .ts.net hosts)")
    if resolve and ip is None and not loop:
        import socket
        try:
            addrs = {a[4][0] for a in socket.getaddrinfo(host, None)}
        except (OSError, UnicodeError):
            addrs = set()        # not resolvable from here (yet): the call itself will say so
        for a in addrs:
            try:
                x = ipaddress.ip_address(a.split("%")[0])
            except ValueError:
                continue
            if _bad_ip(x):
                raise LpError("%s points at an address that can't be an AI endpoint (%s)" % (host, a))
            if u.scheme == "http" and not x.is_loopback and not host.endswith(TUNNEL_SUFFIXES):
                raise LpError("only https:// keeps your key private on the way")
    return urllib.parse.urlunsplit((u.scheme, u.netloc.lower(), u.path.rstrip("/"), "", ""))


# ------------------------------------------------------------------ HTTP straight to the provider
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):     # a redirect would carry the key to another host: refuse it
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _headers(auth, key):
    h = {"Content-Type": "application/json", "User-Agent": "lp"}
    if auth == "anthropic":
        h.update({"x-api-key": key, "anthropic-version": "2023-06-01", "Authorization": "Bearer " + key})
    else:
        h["Authorization"] = "Bearer " + key
    return h


def _where(provider):
    """(base, auth, vault name) of a provider or a custom endpoint name."""
    p = canon(provider)
    if p in PROVIDERS:
        x = PROVIDERS[p]
        return x["base"], x["auth"], x["vault"]
    ep = endpoints().get(p)
    if not ep:
        # a name that is no provider is an endpoint of one's own: `lp keys own add qamock` only failed again (r3-keys-own-rm-stale-default-model)
        raise LpError("no own key for %s (%s)" % (provider, "lp keys own add %s" % p if p in PROVIDERS or p in ALIASES else
                                                     "an endpoint of your own: lp keys own add custom --name %s --base-url URL" % p))
    return check_base_url(ep["base_url"], resolve=True), "bearer", vault_name(CUSTOM, p)


def _key(vname):
    from .keycmds import _vault
    v = _vault().get(vname)
    if not v:
        raise LpError("your key is not in this computer's vault (lp keys own add ...)")
    return v


def _redact(text, key):
    """Provider text made safe to print: no piece of the key (nor the provider's own mask of it), no terminal escapes."""
    from .util import scrub_keys, term_safe
    return term_safe(scrub_keys(text, key))


# The ids the gateway keeps (gateway/store.py MODEL_RE): anything else an endpoint lists is dropped, never printed or stored.
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")


def good_ids(ids):
    return sorted({str(m) for m in ids or [] if isinstance(m, str) and MODEL_RE.match(m)})


def _req(method, base, path, auth, key, body=None, timeout=60):
    """One request straight to the provider. Redirects are refused (the key must not follow one); errors never carry the key."""
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method, headers=_headers(auth, key))
    try:
        return _opener.open(r, timeout=timeout)
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read() or b"{}")
            msg = (d.get("error") or {}).get("message") if isinstance(d.get("error"), dict) else d.get("error") or d.get("message")
        except Exception:
            msg = None
        finally:
            e.close()
        if 300 <= e.code < 400:
            msg = "the endpoint answered with a redirect, which lp does not follow with your key; give its final address"
        raise LpError("%s answered %s%s" % (urllib.parse.urlsplit(base).hostname, e.code, _redact(": " + str(msg)[:300], key) if msg else ""))
    except (urllib.error.URLError, OSError) as e:
        raise LpError("could not reach %s: %s" % (urllib.parse.urlsplit(base).hostname, _redact(getattr(e, "reason", e), key)))


def list_remote(base, auth, key, timeout=20):
    """The model ids an endpoint lists at /models."""
    with _req("GET", base, "/models", auth, key, timeout=timeout) as r:
        try:
            d = json.loads(r.read() or b"{}")
        except ValueError:
            raise LpError("%s/models did not answer with JSON: is it an OpenAI-compatible base (often ending in /v1)?" % base)
    rows = d.get("data") if isinstance(d, dict) else d
    return good_ids(m.get("id") for m in rows or [] if isinstance(m, dict))[:500]


def add_custom(name, base_url, key):
    """Check the endpoint with the key (its /models) and remember name, base URL and models here. The key goes in the vault (caller)."""
    name = canon(name)
    if not NAME_RE.match(name) or name in PROVIDERS or name == CUSTOM:
        raise LpError("a short name of letters, digits and - for it (not a provider's name), e.g. --name mylitellm")
    base = check_base_url(base_url, resolve=True)
    ids = list_remote(base, "bearer", key)
    d = endpoints()
    d[name] = {"base_url": base, "models": ids, "added": int(time.time()), "fetched": int(time.time())}
    _save_endpoints(d)
    remember_models(name, ids)
    return {"name": name, "base_url": base, "models": ids}


def remove_custom(name):
    d = endpoints()
    x = d.pop(canon(name), None)
    if x is not None:
        _save_endpoints(d)
    forget_models(canon(name))
    return x is not None


# ------------------------------------------------------------------ own-key models and chat
def _cache_path():
    from . import util
    return util.path("own_models.json")


def _load_cache():
    try:
        with open(_cache_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache):
    try:
        from . import util
        util.save_json(_cache_path(), cache)
    except Exception:
        pass


def remember_models(provider, ids):
    c = _load_cache()
    c[canon(provider)] = {"at": time.time(), "ids": list(ids)}
    _save_cache(c)


def forget_models(provider):
    c = _load_cache()
    if c.pop(canon(provider), None) is not None:
        _save_cache(c)


def local_keys():
    """{vault name: masked metadata} of the own keys kept in this computer's vault (never a value)."""
    try:
        from .keycmds import _vault
        meta = _vault().meta() or {}
    except Exception:
        return {}
    return {n: m for n, m in meta.items() if isinstance(m, dict) and m.get("own_key")}


def _have(vname, have=None):
    return vname in (local_keys() if have is None else have)


def models(refresh=False):
    """Chat models your own keys open, straight from each provider's /models (cached a day; a failing provider is skipped)."""
    cache, have = _load_cache(), local_keys()
    out, changed = [], False
    srcs = [(p, x["vault"]) for p, x in PROVIDERS.items() if x["kind"] == "coding"] + [(n, vault_name(CUSTOM, n)) for n in endpoints()]
    for prov, vname in srcs:
        if not _have(vname, have):
            continue
        c = cache.get(prov) or {}
        if refresh or time.time() - c.get("at", 0) > CACHE_SECONDS:
            try:
                base, auth, _ = _where(prov)
                c = {"at": time.time(), "ids": list_remote(base, auth, _key(vname), timeout=8)}
                cache[prov], changed = c, True
            except LpError as e:
                c = dict(c, error=str(e))
        for mid in good_ids(c.get("ids")):
            out.append({"id": "own:%s/%s" % (prov, mid), "provider": prov, "model": mid, "kind": "chat"})
        if c.get("error") and not c.get("ids"):
            out.append({"id": "own:%s/" % prov, "provider": prov, "model": None, "kind": "chat", "error": _redact(c["error"], None)})
    if changed:
        _save_cache(cache)
    return out


def split(model_id):
    m = re.match(r"^own:([a-z0-9-]+)/(.+)$", str(model_id or ""))
    if not m:
        raise LpError("own-key models look like own:openai/gpt-5-mini (lp models lists yours)")
    return m.group(1), m.group(2)


def is_own(model_id):
    return str(model_id or "").startswith("own:")


def chat(messages, model_id, on_text=None, **opts):
    """One completion straight from this computer to the provider, on your key. Same answer shape as aiapi.chat."""
    from . import aiapi
    from .agent import Gateway
    prov, mid = split(model_id)
    if kind_of(prov) != "coding":
        raise LpError("%s keys are for images and video through LogicPacks, not for chat" % prov)
    base, auth, vname = _where(prov)
    key = _key(vname)
    body = {k: v for k, v in dict(opts, model=mid, messages=aiapi.to_messages(messages)).items() if v is not None}
    if on_text:
        body["stream"] = True
        if not (PROVIDERS.get(canon(prov)) or {}).get("no_usage"):
            body["stream_options"] = {"include_usage": True}
        with _req("POST", base, "/chat/completions", auth, key, body, timeout=300) as r:
            try:
                msg, usage = Gateway._read_stream(r, on_text)
            except LpError as e:
                raise LpError(_redact(str(e).replace("gateway: ", "%s: " % prov, 1), key))
    else:
        with _req("POST", base, "/chat/completions", auth, key, body, timeout=300) as r:
            d = json.loads(r.read() or b"{}")
        msg, usage = (d.get("choices") or [{}])[0].get("message") or {}, d.get("usage") or {}
    return {"message": msg, "usage": usage, "model": model_id, "charged_usd": 0.0}
