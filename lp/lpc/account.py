"""The LogicPacks account on this computer, and the ONE way every lpc feature gets its AI/GPU/Studio credentials.

    from lp.lpc import account
    c = account.credentials("chat")        # "chat" | "agent" | "gen" | "image" | "video" | "studio" | "gpu" | "share" | "deploy"
    c.route                                # "own" (your own provider key) | "credits" (LogicPacks credits) | "none"
    c.env("lpws")                          # env for a child: LOGICPACKS_API_KEY / LOGICPACKS_BASE_URL / LP_AI_ACCOUNT ({} unless credits)
    c.write_ai_file(path)                  # the KEY=value file m70 reads (<run>/ai), 0600; says LP_AI_STATUS=... when there is no key
    c.headers()                            # {"Authorization": "Bearer lpk_..."} for calls to c.api_base (share minting, gpu, ...)

Never blocks on the network: it reads the cached account (~/.logicpacks/lpc-account.json, no secrets in it) and
lp.lpc.api.available() (a background probe). `lpc login` / `lpc whoami` refresh the cache (refresh()).

Contract and examples: release-window/lpc-account.md. The key is a secret: never print it, log it or put it in argv; to_dict() and
repr() show only a masked hint.
"""
import json
import os
import sys
import time

KEY = "LOGICPACKS_API_KEY"
DEFAULT_BASE = "https://api.logicpacks.io"
STATE_FILE = "lpc-account.json"

# feature -> (credit kind, vault names of own keys that serve it). Own keys come from lp/ownproviders.py's table.
_CODING = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY",
           "OPENROUTER_API_KEY", "XAI_API_KEY")
_MEDIA = ("REPLICATE_API_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "FAL_KEY")
FEATURES = {
    "chat": ("ai", _CODING), "agent": ("ai", _CODING),
    "gen": ("studio", _MEDIA), "image": ("studio", _MEDIA), "video": ("studio", _MEDIA), "studio": ("studio", _MEDIA),
    "gpu": ("gpu", ("VAST_API_KEY",)),
    "share": (None, ()), "deploy": ("compute", ()),
}
CREDIT_FIELDS = {"ai": "ai_usd", "studio": "studio_usd", "gpu": "gpu_credits", "compute": "compute_credits"}


# ------------------------------------------------------------------ places
def _home():
    try:
        from . import paths
        return paths.home()
    except ImportError:           # before lpc/core lands: the same rule as lp.lpc.paths
        h = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
        os.makedirs(h, exist_ok=True)
        return h


def api_base():
    """The LogicPacks API: LPC_API_BASE, else LP_REGISTRY, else https://api.logicpacks.io (lp.lpc.api.base() once it is there)."""
    try:
        from . import api
        return api.base()
    except ImportError:
        return (os.environ.get("LPC_API_BASE") or os.environ.get("LP_REGISTRY") or DEFAULT_BASE).rstrip("/")


def ai_base(st=None):
    """The AI gateway's OpenAI-style base: LP_AI_URL (+ /v1), else what the account said, used as it is (it is already an
    OpenAI base: lpd's pass-through is <api>/v1/gen, which takes /images/generations etc. straight after it), else <api>/ai/v1."""
    st = load() if st is None else st
    said = (st.get("ai_base") or "").rstrip("/") if st.get("api_base") == api_base() else ""
    if said and not os.environ.get("LP_AI_URL"):
        return said
    b = (os.environ.get("LP_AI_URL") or api_base() + "/ai").rstrip("/")
    return b if b.endswith("/v1") else b + "/v1"


def _state_path():
    return os.path.join(_home(), STATE_FILE)


def load():
    """The cached account (handle, plan, credits, key names/placeholders); {} when never signed in here."""
    try:
        with open(_state_path(), "rb") as f:
            d = json.loads(f.read() or b"{}")
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    p = _state_path()
    tmp = "%s.%d.tmp" % (p, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def forget():
    try:
        os.remove(_state_path())
    except OSError:
        pass
    _sync_account_keys([])


# ------------------------------------------------------------------ the key (never printed)
def _vault_meta():
    try:
        with open(os.path.join(_home(), "keys.json"), "rb") as f:
            m = json.loads(f.read() or b"{}")
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def signed_in():
    """A LogicPacks key is here (env, or `lpc login` / `lp login` in the vault). Reads only the vault's key list."""
    return bool(os.environ.get(KEY)) or KEY in _vault_meta()


def lp_key():
    """The LogicPacks key: LOGICPACKS_API_KEY in the env (CI) first, then the vault. None when signed out. SECRET."""
    if os.environ.get(KEY):
        return os.environ[KEY]
    if KEY not in _vault_meta():
        return None
    try:
        from lp.vault import Vault
        return Vault().get(KEY)
    except Exception:
        return None


def _hint(k):
    if not k:
        return None
    return k[:4] + "…" + k[-3:] if len(k) >= 12 else "…"


# ------------------------------------------------------------------ the network part (login / whoami only)
class Offline(Exception):
    """The LogicPacks API did not answer."""


class Revoked(Exception):
    """The API answered 401: the key is switched off or wrong."""


def _get(url, key=None, timeout=4.0):
    import urllib.error
    import urllib.request
    h = {"User-Agent": "lpc", "Accept": "application/json"}
    if key:
        h["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, headers=h)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if _loopback(url) else urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read(1 << 20) or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read(1 << 16) or b"{}")
        except ValueError:
            body = {}
        return e.code, body if isinstance(body, dict) else {}
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Offline(str(getattr(e, "reason", e)))


def _loopback(url):
    host = url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0].strip("[]")
    return host in ("127.0.0.1", "localhost", "::1")


def api_up(timeout=3.0):
    """GET <api>/v1/health now. True / False. LPC_API_OFF=1 says down. Stores the answer where lp.lpc.api keeps it."""
    if os.environ.get("LPC_API_OFF"):
        ok = False
    else:
        try:
            code, d = _get(api_base() + "/v1/health", timeout=timeout)
            ok = code == 200 and d.get("ok", True) is not False
        except Offline:
            ok = False
    try:
        from . import api
        api._write(ok)
    except ImportError:
        _cache_write(ok)
    except Exception:
        pass
    return ok


def _cache_file():
    d = os.path.join(_home(), "run")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "api.json")


def _cache_write(ok):
    """Same file and shape as lp.lpc.api keeps (used only until lpc/core is in this tree)."""
    try:
        p = _cache_file()
        tmp = "%s.%d.tmp" % (p, os.getpid())
        with open(tmp, "w") as f:
            json.dump({"ok": bool(ok), "checked": time.time(), "base": api_base()}, f)
        os.replace(tmp, p)
    except OSError:
        pass


def _num(x):
    try:
        return None if x is None or x == "" else float(x)
    except (TypeError, ValueError):
        return None


def normalize(d, source):
    """One shape for whatever the API answered (GET /v1/lpc/account, or the gateway's /v1/check as a fallback)."""
    cr = d.get("credits") if isinstance(d.get("credits"), dict) else {}
    credits = {"ai_usd": _num(cr.get("ai_usd", d.get("balance_usd"))), "studio_usd": _num(cr.get("studio_usd")),
               "gpu_credits": _num(cr.get("gpu_credits", cr.get("gpu"))), "compute_credits": _num(cr.get("compute_credits", cr.get("compute")))}
    keys = []
    for k in d.get("keys") or []:
        if isinstance(k, dict) and k.get("name") and str(k.get("placeholder") or "").startswith("lp_sealed_"):
            keys.append({f: k.get(f) for f in ("name", "placeholder", "provider", "hint", "hosts", "host_url", "owner", "grant", "exp",
                                               "status") if k.get(f) is not None})
    return {"handle": d.get("handle") or d.get("account"), "plan": d.get("plan") or d.get("tier"), "credits": credits, "keys": keys,
            "ai_base": d.get("ai_base") or ((d.get("gateway") or {}).get("base_url") if isinstance(d.get("gateway"), dict) else None),
            "source": source}


def refresh(timeout=4.0, key=None):
    """Pull the account state with the key and cache it. Raises Offline / Revoked; returns the new state.
    GET <api>/v1/lpc/account (lpd, M12); when that is not there yet (404) or lpd is offline behind the api router/edge
    (503 error=origin_offline: the registry and gateway may still be up), the gateway's GET <ai>/v1/check."""
    key = key or lp_key()
    if not key:
        raise Revoked("not signed in")
    base = api_base()
    code, d = _get(base + "/v1/lpc/account", key, timeout)
    if code == 401:
        raise Revoked((d.get("error") or {}).get("message") if isinstance(d.get("error"), dict) else d.get("error") or "key refused")
    if code == 200:
        st = normalize(d, "lpc/account")
    elif code in (404, 405, 501) or (code == 503 and d.get("error") == "origin_offline"):
        code, d = _get(ai_base({}) + "/check", key, timeout)
        if code == 401:
            raise Revoked("key refused by the AI gateway")
        if code != 200:
            raise Offline("the API answered %s" % code)
        st = normalize(d, "gateway check")
        st["ai_base"] = st["ai_base"] if st["ai_base"] and _same_host(st["ai_base"], base) else None
    else:
        raise Offline("the API answered %s" % code)
    old = load()
    st["handle"] = st["handle"] or old.get("handle") or _login_handle()
    st.update(api_base=base, checked=int(time.time()), key_hint=_hint(key))
    _save(st)
    _sync_account_keys(st["keys"])
    return st


def _same_host(a, b):
    h = lambda u: u.split("://", 1)[-1].split("/", 1)[0]
    return h(a) == h(b)


def _login_handle():
    try:
        from lp import util
        return (util.config().get("login") or {}).get("handle")
    except Exception:
        return None


def _sync_account_keys(keys):
    """The account's vault keys go to keyd as placeholders (remote.json, the same place received grants live), so `lp run`, the
    agent and every child use them through keyd; values never come here. Only entries marked source=lpc-account are replaced."""
    p = os.path.join(_home(), "remote.json")
    try:
        with open(p, "rb") as f:
            remote = json.loads(f.read() or b"{}")
        if not isinstance(remote, dict):
            remote = {}
    except (OSError, ValueError):
        remote = {}
    new = {ph: r for ph, r in remote.items() if not (isinstance(r, dict) and r.get("source") == "lpc-account")}
    for k in keys:
        if k.get("status", "active") == "active":
            new[k["placeholder"]] = dict({f: k.get(f) for f in ("owner", "name", "grant", "hosts", "host_url", "exp")}, source="lpc-account")
    if new == remote:
        return
    if not new and not os.path.exists(p):
        return
    tmp = "%s.%d.tmp" % (p, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(new, f, indent=1)
    os.replace(tmp, p)
    try:
        from lp import keycmds
        keycmds._reload_keyd()
    except Exception:
        pass


# ------------------------------------------------------------------ credentials(): what every feature calls
def _api_known():
    if os.environ.get("LPC_API_OFF"):
        return False
    try:
        from . import api
        return api.available()
    except ImportError:
        try:
            with open(_cache_file(), "rb") as f:
                d = json.loads(f.read() or b"{}")
            if d.get("base") == api_base() and time.time() - float(d.get("checked") or 0) < 300:
                return bool(d.get("ok"))
        except (OSError, ValueError):
            pass
        return None


class Credentials:
    """What a feature may use right now. Attributes: feature, route ("own" | "credits" | "none"), why (plain text when "none"),
    signed_in, api (True/False/None = not known yet), handle, plan, credit_kind, credits_left (None = not known), credits (all),
    own ({vault name: placeholder} of own keys that serve this feature), account_keys ({name: placeholder} from the account),
    api_base, ai_base. The key itself: .key (property, read from the vault on first use)."""

    def __init__(self, feature, prefer=None):
        if feature not in FEATURES:
            raise ValueError("unknown feature %r (one of %s)" % (feature, ", ".join(sorted(FEATURES))))
        st = load()
        self.feature = feature
        self.credit_kind, own_names = FEATURES[feature]
        self.signed_in = signed_in()
        self.api = _api_known()
        self.handle = st.get("handle") if self.signed_in else None
        self.plan = st.get("plan") if self.signed_in else None
        self.credits = dict(st.get("credits") or {}) if self.signed_in else {}
        f = CREDIT_FIELDS.get(self.credit_kind)
        self.credits_left = self.credits.get(f) if f else None
        meta = _vault_meta()
        self.own = {n: (meta[n] or {}).get("placeholder") for n in own_names if n in meta}
        for n in own_names:
            if n in os.environ and n not in self.own and n != KEY:
                self.own[n] = None                     # in the env: the feature reads it there
        self.account_keys = {k["name"]: k["placeholder"] for k in (st.get("keys") or []) if self.signed_in}
        self.api_base = api_base()
        self.ai_base = ai_base(st)
        self._key = None
        credits_ok = self.signed_in and self.api is not False and (self.credits_left is None or self.credits_left > 0)
        prefer = prefer or os.environ.get("LPC_PREFER") or "auto"
        if prefer == "credits":
            self.route = "credits" if credits_ok else ("own" if self.own else "none")
        elif self.own:
            self.route = "own"
        elif credits_ok:
            self.route = "credits"
        else:
            self.route = "none"
        self.why = None if self.route != "none" else self._why()

    def _why(self):
        own = {"ai": "your own AI key (lpc keys add openai|anthropic|openrouter|google) or a local Ollama / LM Studio",
               "studio": "your own key (lpc keys add replicate|openai)", "gpu": "your own Vast key (lpc connect vast)"}.get(self.credit_kind)
        if not self.signed_in:
            return "Not signed in to LogicPacks: run `lpc login` for credits" + (", or use %s." % own if own else ".")
        if self.api is False:
            return "The LogicPacks API is not answering right now, so credits are off" + ("; %s keeps working." % own if own else ".")
        return "No %s credits left on @%s" % (self.credit_kind, self.handle or "your account") + (" (add credits, or use %s)." % own if own else ".")

    @property
    def key(self):
        """The LogicPacks key (SECRET) or None. Only for a header or a child's env; never print it."""
        if self._key is None and self.signed_in:
            self._key = lp_key()
        return self._key

    def headers(self):
        return {"Authorization": "Bearer " + self.key} if self.key else {}

    def env(self, target="lpws"):
        """Env for a child that calls the gateway on credits. {} unless route is "credits".
        lpws: LOGICPACKS_API_KEY, LOGICPACKS_BASE_URL, LP_AI_ACCOUNT;  m70: M70_LOGICPACKS_API_KEY, M70_LOGICPACKS_BASE_URL;
        openai: OPENAI_API_KEY, OPENAI_BASE_URL (any OpenAI SDK)."""
        if self.route != "credits" or not self.key:
            return {}
        if target == "lpws":
            e = {"LOGICPACKS_API_KEY": self.key, "LOGICPACKS_BASE_URL": self.ai_base}
            if self.handle:
                e["LP_AI_ACCOUNT"] = self.handle
            return e
        if target == "m70":
            return {"M70_LOGICPACKS_API_KEY": self.key, "M70_LOGICPACKS_BASE_URL": self.ai_base}
        if target == "openai":
            return {"OPENAI_API_KEY": self.key, "OPENAI_BASE_URL": self.ai_base}
        raise ValueError("unknown env target %r (lpws | m70 | openai)" % target)

    def status(self):
        """LP_AI_STATUS for a child with no key: signed_out | offline | no_credits | own (it uses own keys) | ok."""
        if self.route == "credits":
            return "ok"
        if self.route == "own":
            return "own"
        if not self.signed_in:
            return "signed_out"
        return "offline" if self.api is False else "no_credits"

    def write_ai_file(self, path):
        """The KEY=value file m70 reads for every call (<run>/ai); 0600, replaced atomically. Without credits it holds only
        LP_AI_STATUS, so the child says why."""
        lines = ["LP_AI_STATUS=" + self.status()]
        for k, v in self.env("lpws").items():
            lines.append("%s=%s" % (k, v))
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
        return path

    def to_dict(self):
        """Safe to print or send to a page: no key, only its masked hint."""
        return {"feature": self.feature, "route": self.route, "why": self.why, "signed_in": self.signed_in, "api": self.api,
                "handle": self.handle, "plan": self.plan, "credit_kind": self.credit_kind, "credits_left": self.credits_left,
                "credits": self.credits, "own": sorted(self.own), "account_keys": sorted(self.account_keys),
                "api_base": self.api_base, "ai_base": self.ai_base, "key_hint": load().get("key_hint") if self.signed_in else None}

    def __repr__(self):
        return "Credentials(%s)" % json.dumps({k: v for k, v in self.to_dict().items() if k in ("feature", "route", "handle", "api")})


def credentials(feature="chat", prefer=None):
    """The one call every lpc feature makes. prefer: None/"auto" (own key when there is one, else credits), "credits", "own"."""
    return Credentials(feature, prefer)


def summary():
    """{signed_in, handle, plan, credits, keys (names), api, api_base, checked, source}: no secrets. For whoami and the hub."""
    st = load()
    si = signed_in()
    return {"signed_in": si, "handle": st.get("handle") if si else None, "plan": st.get("plan") if si else None,
            "credits": st.get("credits") if si else None, "account_keys": [k["name"] for k in st.get("keys") or []] if si else [],
            "own_keys": sorted(n for n in _vault_meta() if n != KEY), "key_hint": st.get("key_hint") if si else None,
            "api": _api_known(), "api_base": api_base(), "ai_base": ai_base(st), "checked": st.get("checked") if si else None,
            "source": st.get("source") if si else None}


if __name__ == "__main__":
    print(json.dumps(credentials(sys.argv[1] if len(sys.argv) > 1 else "chat").to_dict(), indent=1))
