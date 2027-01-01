"""lpc.ai: chat with no LogicPacks account. Your own keys (OpenAI, Anthropic, Google, OpenRouter, DeepSeek, Mistral, Groq, xAI or any
OpenAI-compatible endpoint) and local models (Ollama, LM Studio) are called straight from this computer; LogicPacks credits are used
when you have neither and the LogicPacks API answers.

    lpc.ai.chat("Explain LoRA in two lines")                 # streams; Reply has .model, .usage, .paid_by
    lpc.ai.chat("hi", model="own:openai/gpt-5-mini")         # one of lpc.ai.models()
    lpc.ai.chat("hi", model="local:ollama/llama3.2")         # a model on this computer, nothing leaves it
    lpc.ai.models()                                          # what you can use now and who pays
    lpc.ai.status()                                          # the API, your keys, local servers

Keys: lpc.keys.add_own("openai") (or `lp keys own add openai --local`); they stay in this computer's vault and never go to LogicPacks.
Tools, images, files and streaming work the same as lpc.chat.
"""
import json
import os
import urllib.request

from ._base import Error, Info, Table, mocked
from . import _lpc

__all__ = ["chat", "models", "status", "LOCAL"]
LOCAL = {"ollama": os.environ.get("OLLAMA_HOST_URL", "http://127.0.0.1:11434/v1"), "lmstudio": "http://127.0.0.1:1234/v1"}
# a sensible first pick among the models each provider lists (the newest small/fast ones first); else its first listed model
PREFER = {"openai": ("gpt-5-mini", "gpt-5", "gpt-4.1-mini", "gpt-4o-mini"),
          "anthropic": ("claude-sonnet-5-6", "claude-haiku-5-5", "claude-opus-5-6"),
          "google": ("gemini-2.5-flash", "gemini-2.5-pro"),
          "openrouter": ("openai/gpt-5-mini", "anthropic/claude-sonnet-5-6", "deepseek/deepseek-v3.2")}


class AiModels(Table):
    columns = ["id", "pays", "provider"]


def _local_models(timeout=0.4):
    """Models of local OpenAI-compatible servers that answer now (Ollama, LM Studio): [{id, provider, model}]."""
    out = []
    for name, base in LOCAL.items():
        try:
            req = urllib.request.Request(base + "/models", headers={"User-Agent": "logicpacks-sdk"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read() or b"{}")
        except Exception:      # noqa: BLE001 - not running
            continue
        for m in (d.get("data") if isinstance(d, dict) else d) or []:
            if isinstance(m, dict) and m.get("id"):
                out.append({"id": "local:%s/%s" % (name, m["id"]), "provider": name, "model": m["id"]})
    return out


def _own_models(refresh=False):
    if mocked():
        from lp import aimock
        from ._base import STATE
        own = (STATE.get("mock_ai") and STATE["mock_ai"].own) or {}
        return [{"id": "own:%s/%s" % (p, m), "provider": p, "model": m} for p in own for m in aimock.OWN.get(p, {}).get("chat", [])]
    try:
        from lp import ownproviders as op
        return [m for m in op.models(refresh) if m.get("model")]
    except Exception:          # noqa: BLE001
        return []


def models(refresh=False):
    """The chat models you can use now: your own keys (pays: your key), local servers (pays: nothing, this computer) and LogicPacks
    models when its API answers (pays: credits)."""
    rows = [Info(id=m["id"], pays="your %s key" % m["provider"], provider=m["provider"]) for m in _own_models(refresh)]
    if not mocked():
        rows += [Info(id=m["id"], pays="this computer", provider=m["provider"]) for m in _local_models()]
    if _lpc.credits_on("chat"):
        try:
            from ._ai import models as lp_models
            rows += [Info(id=m["id"], pays="LogicPacks credits", provider="logicpacks") for m in lp_models("chat") if not m.get("own_key")
                     and str(m.get("pays", "credits")).startswith(("credits", "plan"))]
        except Exception:      # noqa: BLE001 - the list of credit models is a bonus
            pass
    return AiModels(rows)


def status():
    """Where chat goes now: the LogicPacks API (answers or not), signed in, own keys, local servers. Asks no model anything."""
    own = sorted({m["provider"] for m in _own_models()})
    local = [] if mocked() else sorted({m["provider"] for m in _local_models()})
    try:
        r = _pick(None)[0]
        default = {"own": "your own key", "local": "a model on this computer", "credits": "LogicPacks credits"}[r]
    except Error:
        default = "nothing yet: add a key (lpc.keys.add_own) or start Ollama"
    return Info(api="answers" if _lpc.api_up() else "does not answer", signed_in=_lpc.signed_in(), own_keys=own or "none",
                local_servers=local or "none", chat_goes_to=default)


def _best(rows):
    by = {}
    for m in rows:
        by.setdefault(m["provider"], []).append(m)
    for prov, ms in by.items():
        ids = [m["model"] for m in ms]
        for want in PREFER.get(prov, ()):
            if want in ids:
                return ms[ids.index(want)]["id"]
    return rows[0]["id"]


def _pick(model):
    """(route, model id): route "own" | "local" | "credits"."""
    m = str(model or "")
    if m.startswith("own:"):
        return "own", m
    if m.startswith("local:"):
        return "local", m
    if m:
        if _lpc.credits_on("chat"):
            return "credits", m
        raise Error("%s is a LogicPacks model: it needs the LogicPacks API (%s) and a sign-in. With your own key: model=\"own:openai/...\" "
                    "(lpc.ai.models())" % (m, "it answers" if _lpc.api_up() else "it does not answer right now"))
    own = _own_models()
    if own:
        return "own", _best(own)
    if not mocked():
        loc = _local_models()
        if loc:
            return "local", loc[0]["id"]
    if _lpc.credits_on("chat"):
        return "credits", None
    why = _lpc.route("chat")[1]
    raise Error((why + " " if why else "") + "No model to ask: add your own key (lpc.keys.add_own(\"openai\")), start Ollama or LM Studio here, or sign in to use "
                "LogicPacks credits when the LogicPacks API answers.")


def _own_backend(messages, model=None, on_text=None, tools=None, **opts):
    if mocked():
        from . import _mock
        return _mock.ai_chat(messages, model, on_text)
    from lp import ownproviders
    opts.pop("fallback", None)
    if tools:
        opts["tools"] = tools
    return ownproviders.chat(messages, model, on_text=on_text, **opts)


def _local_backend(messages, model=None, on_text=None, tools=None, **opts):
    from lp import aiapi
    from lp.agent import Gateway
    name, mid = model[len("local:"):].split("/", 1)
    base = LOCAL.get(name)
    if not base:
        raise Error("local models are local:ollama/<model> or local:lmstudio/<model>")
    opts.pop("fallback", None)
    body = {k: v for k, v in dict(opts, model=mid, messages=aiapi.to_messages(messages), tools=tools or None).items() if v is not None}
    body["stream"] = bool(on_text)
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "logicpacks-sdk"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            if on_text:
                msg, usage = Gateway._read_stream(r, on_text)
            else:
                d = json.loads(r.read() or b"{}")
                msg, usage = (d.get("choices") or [{}])[0].get("message") or {}, d.get("usage") or {}
    except OSError as e:
        raise Error("%s on this computer did not answer: %s" % (name, getattr(e, "reason", e))) from None
    return {"message": msg, "usage": usage, "model": model, "charged_usd": 0.0}


def chat(messages, model=None, stream=True, images=None, files=None, tools=None, system=None, max_tokens=None, temperature=None,
         dry_run=False, show=True, **opts):
    """Ask a model, local-first. model None: your own key's model (lpc.ai.models()), else a local server's, else LogicPacks credits
    when its API answers. "own:<provider>/<model>" and "local:ollama/<model>" never touch LogicPacks. Returns a Reply (.paid_by)."""
    from ._ai import chat as _chat
    route, mid = _pick(model)
    if dry_run:
        if route == "credits":
            return Info(_chat(messages, model=mid, dry_run=True, images=images, files=files), paid_by="LogicPacks credits")
        return Info(model=mid, paid_by="your own key" if route == "own" else "nothing (this computer)", usd_max=None,
                    note="no LogicPacks credits; your provider's own price" if route == "own" else "free: it runs here")
    backend = {"own": _own_backend, "local": _local_backend, "credits": None}[route]
    r = _chat(messages, model=mid, stream=stream, images=images, files=files, tools=tools, system=system, max_tokens=max_tokens,
              temperature=temperature, show=show, _backend=backend, **opts)
    r.paid_by = {"own": "your own key", "local": "nothing (this computer)", "credits": "LogicPacks credits"}[route]
    return r
