"""`lp settings`: your LogicPacks preferences, the same ones as Settings on logicpacks.io/m (one copy per account,
kept by the launcher: GET/POST /v1/machines/web/settings). A change here shows on the web and the other way round.

    lp settings                                  all of them, and where each one comes from
    lp settings set model=gpt-oss-20b theme=dark approval=ask notifications=on telemetry=off day_credits=200
    lp settings set model=mistral-5-nano --here  this folder only (.logicpacks/settings.json), for lp agent/ask/chat/image/video
    lp settings unset day_credits [--here]

Fields: model (the default for lp agent, ask, chat, image and video; `lp models` lists them), approval (ask | auto | never-ask:
how lp agent asks before a command or a change), theme (system | dark | light), notifications (on | off), telemetry (off by
default; on sends anonymous usage counts), day_credits (a limit a day on what lp's own AI, image and video calls start; none =
no limit of your own).

Order for each field: the environment (LP_MODEL), this folder, your account, the last copy of your account seen here, the default.
Print-free functions (get, put, unset, effective, default_model) for the TUI and the SDK; the CLI prints on top of them.
"""
import json
import os
import re

from . import util
from .util import LpError

FIELDS = ("model", "approval", "theme", "notifications", "telemetry", "day_credits")
DEFAULTS = {"model": "gpt-oss-20b", "approval": "ask", "theme": "system", "notifications": True, "telemetry": False, "day_credits": None}
CHOICES = {"approval": ("ask", "auto", "never-ask"), "theme": ("system", "dark", "light")}
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,64}$")
FOLDER_FILE = os.path.join(".logicpacks", "settings.json")


def _cache_file():
    return util.path("settings.json")


def _bool(v):
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "on", "yes", "true", "y"):
        return True
    if s in ("0", "off", "no", "false", "n"):
        return False
    raise LpError("on or off, please (got %r)" % v)


def clean(changes):
    """Checked values, the same rules as the server. None removes a field (back to the default)."""
    out = {}
    for k, v in (changes or {}).items():
        if k not in FIELDS:
            raise LpError("unknown setting %r; settings: %s" % (k, ", ".join(FIELDS)))
        if v is None or v == "" or (isinstance(v, str) and v.lower() in ("none", "default")):
            out[k] = None
        elif k == "model":
            if not MODEL_RE.match(str(v)):
                raise LpError("a model id: letters, digits and . _ : / - (lp models lists them)")
            out[k] = str(v)
        elif k in CHOICES:
            if str(v).lower() not in CHOICES[k]:
                raise LpError("%s is one of: %s" % (k, ", ".join(CHOICES[k])))
            out[k] = str(v).lower()
        elif k in ("notifications", "telemetry"):
            out[k] = _bool(v)
        elif k == "day_credits":
            try:
                n = float(v)
            except (TypeError, ValueError):
                raise LpError("day_credits is a number of credits (or none)")
            if n < 0:
                raise LpError("day_credits can't be below 0")
            out[k] = int(n) if n == int(n) else n
    return out


def parse_pairs(pairs):
    """["model=x", "theme=dark"] -> {"model": "x", "theme": "dark"}."""
    d = {}
    for p in pairs or []:
        k, eq, v = p.partition("=")
        if not eq:
            raise LpError("write each one as name=value (e.g. theme=dark)")
        d[k.strip().replace("-", "_")] = v.strip()
    return clean(d)


# ------------------------------------------------------------------ the folder
def folder_file(cwd=None):
    """The nearest .logicpacks/settings.json at or above cwd (stops at the home folder), else the one cwd would get."""
    cur = os.path.abspath(cwd or os.getcwd())
    home = os.path.expanduser("~")
    while True:
        p = os.path.join(cur, FOLDER_FILE)
        if os.path.exists(p):
            return p
        up = os.path.dirname(cur)
        if up == cur or cur == home:
            return os.path.join(os.path.abspath(cwd or os.getcwd()), FOLDER_FILE)
        cur = up


def folder(cwd=None):
    d = util.load_json(folder_file(cwd), {}) or {}
    return {k: v for k, v in d.items() if k in FIELDS}


def _save_folder(d, cwd=None):
    p = folder_file(cwd)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    util.save_json(p, d)
    return p


# ------------------------------------------------------------------ the account (the launcher keeps it)
def _computer_file():
    return util.path("model.local.json")


def computer():
    """This computer's own default model: an own-key model (own:...) runs only where its key is, so it never goes to the account."""
    d = util.load_json(_computer_file(), {}) or {}
    return {"model": d["model"]} if d.get("model") else {}


def cached():
    return {k: v for k, v in (util.load_json(_cache_file(), {}) or {}).items() if k in FIELDS}


def _remember(d):
    try:
        util.save_json(_cache_file(), {k: d.get(k) for k in FIELDS if k in d})
    except OSError:
        pass


def account():
    """Your account's settings from the server (and remembered here for offline use)."""
    from . import webapi
    d = webapi.call("settings")
    prefs = d.get("settings") if isinstance(d.get("settings"), dict) else d
    prefs = {k: prefs.get(k) for k in FIELDS if k in prefs}
    _remember(prefs)
    return prefs


def effective(cwd=None, remote=True):
    """{"settings": {...}, "from": {field: env|folder|account|cached|default}, "synced": bool, "error"?: str}."""
    acc, err, synced = {}, None, False
    if remote:
        try:
            acc, synced = account(), True
        except LpError as e:
            err = str(e)
    if not synced:
        acc = cached()
    fol = folder(cwd)
    out, src = {}, {}
    for k in FIELDS:
        if k == "model" and (os.environ.get("LP_MODEL") or os.environ.get("LP_AGENT_MODEL")):
            out[k], src[k] = os.environ.get("LP_MODEL") or os.environ.get("LP_AGENT_MODEL"), "env"
        elif k == "day_credits" and fol.get(k) is not None and acc.get(k) is not None:
            # a folder file (maybe from a cloned repo) can only lower the account's limit, never raise it
            out[k], src[k] = (fol[k], "folder") if fol[k] <= acc[k] else (acc[k], "account" if synced else "cached")
        elif fol.get(k) is not None:
            out[k], src[k] = fol[k], "folder"
        elif k == "model" and computer().get("model"):
            out[k], src[k] = computer()["model"], "computer"
        elif acc.get(k) is not None:
            out[k], src[k] = acc[k], "account" if synced else "cached"
        else:
            out[k], src[k] = DEFAULTS[k], "default"
    res = {"settings": out, "from": src, "synced": synced, "folder_file": folder_file(cwd) if fol else None}
    if err:
        res["error"] = err
    return res


def get(cwd=None, remote=True):
    return effective(cwd, remote)


def put(changes, here=False, cwd=None):
    """Save changes: to the account (the server; the web sees them) or, here=True, to this folder only."""
    ch = clean(changes)
    if here:
        cur = folder(cwd)
        cur.update(ch)
        cur = {k: v for k, v in cur.items() if v is not None}
        return {"saved": "folder", "file": _save_folder(cur, cwd), "settings": cur}
    if "model" in ch:     # an own-key model stays on this computer; any other choice (or unset) replaces it
        m = ch.get("model")
        if isinstance(m, str) and m.startswith("own:"):
            util.save_json(_computer_file(), {"model": m})
            ch.pop("model")
            if not ch:
                return {"saved": "computer", "file": _computer_file(), "settings": {"model": m}}
        elif os.path.exists(_computer_file()):
            os.remove(_computer_file())
    from . import webapi
    d = webapi.call("settings", ch)
    prefs = d.get("settings") if isinstance(d.get("settings"), dict) else d
    prefs = {k: prefs.get(k) for k in FIELDS if k in prefs}
    _remember(prefs)
    return {"saved": "account", "settings": prefs}


def unset(names, here=False, cwd=None):
    return put({n.replace("-", "_"): None for n in names}, here=here, cwd=cwd)


def default_model(cwd=None, kind="chat"):
    """The chat model lp agent / ask / chat use when none is given: env, folder, account (as last seen here), else Default.
    Never a network call (lp ask stays fast). A DeepSeek model is used only when someone picked it."""
    if kind != "chat":
        return None
    e = effective(cwd, remote=False)
    return e["settings"]["model"] or DEFAULTS["model"]


def day_credits(cwd=None):
    return effective(cwd, remote=False)["settings"].get("day_credits")


def model_note(cwd=None):
    """A line to show when the model comes from a folder file (.logicpacks/settings.json, maybe from a cloned repo), else None."""
    e = effective(cwd, remote=False)
    if e["from"].get("model") == "folder":
        return "model %s from %s (lp settings unset model --here to drop it)" % (e["settings"]["model"], e.get("folder_file"))
    return None


# ------------------------------------------------------------------ the day's spend, counted here (credits)
def _spent_file():
    from . import util
    return util.path("spent_today.json")


def spent_today():
    from . import util
    import time
    d = util.load_json(_spent_file()) or {}
    return float(d.get("credits") or 0) if d.get("day") == time.strftime("%Y-%m-%d") else 0.0


def add_spent(credits):
    """Count what this computer spent today (lp image / video / ask / chat), for the day_credits limit."""
    from . import util
    import time
    if not isinstance(credits, (int, float)) or credits <= 0:
        return
    try:
        util.save_json(_spent_file(), {"day": time.strftime("%Y-%m-%d"), "credits": round(spent_today() + credits, 4)})
    except OSError:
        pass


def check_day(credits_max, what="this"):
    """Raise LpError if spending credits_max more would pass day_credits (what is already spent today counts)."""
    lim = day_credits()
    if lim is None or not isinstance(credits_max, (int, float)):
        return
    left = lim - spent_today()
    if credits_max > left:
        raise LpError("%s could cost up to %.1f credits; %.1f of your %s a day are left (lp settings set day_credits=...)"
                      % (what, credits_max, max(left, 0), lim))


# ------------------------------------------------------------------ CLI
def _show(v):
    if v is True:
        return "on"
    if v is False:
        return "off"
    return "none" if v is None else str(v)


def cmd_settings(a):
    act = getattr(a, "action", None) or "show"
    if act == "show":
        d = effective()
    elif act == "set":
        d = put(parse_pairs(a.pairs), here=a.here)
    elif act == "unset":
        d = unset(a.pairs, here=a.here)
    else:
        raise LpError("lp settings [set name=value ... | unset name ...] [--here]")
    if getattr(a, "json", False):
        print(json.dumps(d, indent=2))
        return 0
    if act != "show":
        where = "this folder (%s)" % d.get("file") if d["saved"] == "folder" else "your account (the web shows it too)"
        print("saved to %s" % where)
        d = effective(remote=d["saved"] != "folder")
    for k in FIELDS:
        print("%-14s %-20s %s" % (k, _show(d["settings"][k]), d["from"][k]))
    if d.get("error"):
        print("(your account's copy could not be read: %s)" % d["error"])
    return 0


def add_parsers(sub):
    s = sub.add_parser("settings", help="your preferences (default model, approval, theme, notifications, telemetry, credits a day), "
                                        "in sync with the web's Settings: settings | settings set k=v ... [--here] | settings unset k")
    s.add_argument("action", nargs="?", choices=["show", "set", "unset"], default="show")
    s.add_argument("pairs", nargs="*", help="name=value (set) or names (unset)")
    s.add_argument("--here", action="store_true", help="this folder only (.logicpacks/settings.json)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_settings)
