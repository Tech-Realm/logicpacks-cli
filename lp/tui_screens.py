"""Full-height screens inside `lp agent --tui`: /model, /keys and /settings.

They sit in the TUI's frame in place of the transcript and the input box (the status line stays). Each one draws "loading…"
at once and fetches in a background thread: nothing here waits on the network in the UI thread. Results come back through
App.post("call", fn), which runs fn in the UI thread.

The data and every change go through the CLI's own modules, so the TUI, `lp models`, `lp settings`, `lp keys own` and the web
settings agree:
  /model     lp/models.py (listing, use) and lp/settings.py (default per folder)
  /keys      lp/ownkeys.py (ls, test: masked by that module) and lp/accesskeys.py (list)
  /settings  lp/settings.py (effective, put, unset: the web's settings API)
Key values are never drawn: only the masked hint / last 4 that lp/ownkeys.py lets out, and names, ids and limits of access keys.
"""
import os

from .tui import ACC, AMBER, GREEN, GREY, RED, SEL_BG, B, D, S, row_of, short_path
from .mdterm import dw, _Lazy

threading = _Lazy("threading")

RULE = "38;5;238"
# the web's approval values -> the TUI's start mode ("plan" is used if the settings API ever offers it)
TUI_MODE = {"ask": "ask", "auto": "auto", "never-ask": "auto", "plan": "plan"}
LABELS = {"model": "Default model", "approval": "Approval mode", "theme": "Theme", "notifications": "Notifications",
          "telemetry": "Usage counts (telemetry)", "day_credits": "Credits a day (limit)"}
WHERE = {"env": "environment", "folder": "this folder", "account": "your account", "cached": "your account (last seen here)",
         "default": "default"}


def start_mode(cwd):
    """The approval setting (this folder, else the account as last seen here) as a TUI mode; no network."""
    from . import settings
    v = settings.effective(cwd, remote=False)["settings"].get("approval")
    return TUI_MODE.get(str(v or "").lower())


def chosen_model(cwd):
    """The default model someone picked (lp models use, lp settings, /model d|f, the web), or None: then the agent takes
    Smarter, else Default, whichever the account has. No network."""
    from . import settings
    e = settings.effective(cwd, remote=False)
    return e["settings"].get("model") if e["from"].get("model") not in (None, "default") else None


def para(text, colour, width):
    """A long sentence as several unselectable rows."""
    from .mdterm import wrap
    return [(r, False) for r in wrap([S(text, colour)], max(10, width - 4))] or [([], False)]


def credits_1m(c):
    """models.listing's credits per 1k -> "in / out credits per 1M"."""
    def n(x):
        x = round(float(x) * 1000, 2)
        return ("%d" % x) if x == int(x) else ("%.2f" % x).rstrip("0").rstrip(".")
    return "%s / %s credits per 1M" % (n(c.get("in_per_1k", 0)), n(c.get("out_per_1k", 0)))


def plain(e):
    s = str(e).strip() or type(e).__name__
    return s.splitlines()[0][:300]



def usable_listing():
    """models.listing("chat") cut to the models this account can use now (Gateway.usable_models, the same rule as the default
    model and the fallback after a refusal), and the ids left out. Everything listed when /check can't be read."""
    from . import aiapi, models
    rows = models.listing("chat")
    try:
        ok = set(aiapi.gateway().usable())
    except Exception:     # noqa: BLE001
        return rows, []
    if not ok:
        return rows, []
    keep = [r for r in rows if r["id"] in ok or str(r["id"]).startswith("own:")]
    return keep, [r["label"] or r["id"] for r in rows if r not in keep]

class Screen:
    title = ""
    hints = "esc close"

    def __init__(self, app):
        self.app = app
        self.sel = 0
        self.top = 0
        self.msg = None                     # (text, colour)
        self.loading = True
        self.busy = None                    # a sentence while a change is being saved
        self.closed = False

    # -- threads
    def bg(self, fn, done):
        def run():
            try:
                r, e = fn(), None
            except Exception as x:     # noqa: BLE001  (shown as a plain sentence)
                r, e = None, x
            self.app.post("call", lambda: None if self.closed else done(r, e))
        threading.Thread(target=run, daemon=True).start()

    def say(self, text, colour=GREY):
        self.msg = (text, colour)
        self.app.dirty = True

    def close(self):
        self.closed = True
        if self.app.screen is self:
            self.app.screen = None
        self.app.dirty = True

    # -- content: [(spans, selectable)]
    def body(self, width):
        return []

    def act(self, k, item):
        return False

    def selectable(self, items):
        return [i for i, (_, ok) in enumerate(items) if ok]

    def key(self, k):
        """True when the screen used the key; False lets the TUI have it (Ctrl-D, Shift-Tab, redraw)."""
        if k in ("shift-tab", "redraw", "ctrl-d"):
            return False
        if k in ("esc", "ctrl-c") or k == ("text", "q"):
            self.close()
            return True
        items = self.body(self.app.term.cols - 2)
        idx = self.selectable(items)
        if k in ("up", "down", "wheel-up", "wheel-down", "pgup", "pgdn", "home", "end") and idx:
            pos = idx.index(self.sel) if self.sel in idx else 0
            step = {"up": -1, "wheel-up": -1, "down": 1, "wheel-down": 1, "pgup": -10, "pgdn": 10, "home": -10 ** 6, "end": 10 ** 6}[k]
            self.sel = idx[max(0, min(len(idx) - 1, pos + step))]
            return True
        sel = self.sel if self.sel in idx else (idx[0] if idx else None)
        self.act(k, sel)
        return True

    # -- drawing
    def rows(self, W, H):
        """Exactly H rows (and a cursor or None)."""
        head = [row_of([(" " + self.title + " ", B, ACC), S("─" * max(0, W - dw(self.title) - 2), RULE)], W)]
        foot = []
        if self.busy:
            foot.append(row_of([S(" " + self.busy, GREY)], W))
        elif self.msg:
            foot.append(row_of([S(" " + self.msg[0], self.msg[1])], W))
        foot.append(row_of([S("─" * W, RULE)], W))
        foot.append(row_of([(" " + self.hints, D, None)], W))
        room = max(1, H - len(head) - len(foot))
        if self.loading:
            items = [([S("loading…", GREY)], False)]
        else:
            items = self.body(W - 2)
        idx = self.selectable(items)
        if idx and self.sel not in idx:
            self.sel = idx[0]
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + room:
            self.top = self.sel - room + 1
        self.top = max(0, min(self.top, max(0, len(items) - room)))
        if idx and self.sel == idx[0] and self.sel < room:
            self.top = 0                    # the first choice: show the headings above it too
        out = []
        for i in range(self.top, min(len(items), self.top + room)):
            spans, ok = items[i]
            on = ok and i == self.sel
            out.append(row_of([S(" ▸ " if on else "   ", ACC)] + spans, W, SEL_BG if on else None))
        out += [""] * (room - len(out))
        rows = head + out + foot
        return rows[:H] + [""] * (H - len(rows)), self.cursor(W, H, len(head), room)

    def cursor(self, W, H, head, room):
        return None


def pad(t, n):
    t = str(t)
    w = dw(t)
    return t + " " * (n - w) if w < n else t[:n - 1] + "…" if w > n else t


# ---------------------------------------------------------------- /model
class ModelScreen(Screen):
    title = "Model"
    hints = "↑↓ move · enter use now · d default for you · f default for this folder · esc close"

    def __init__(self, app):
        super().__init__(app)
        self.rows_ = []
        self.notes = {}
        self.err = None
        self.default = None
        self.default_from = None
        self.load()

    def load(self):
        cwd = self.app.cwd

        def fetch():
            from . import aiapi, settings
            rows, hidden = usable_listing()
            try:
                why = aiapi.why_locked()
            except Exception:     # noqa: BLE001
                why = {}
            e = settings.effective(cwd, remote=False)
            picked = e["from"].get("model") not in (None, "default")
            why = dict(why or {}, hidden=hidden)
            return rows, why, e["settings"].get("model") if picked else None, e["from"].get("model")

        def done(r, e):
            self.loading = False
            if e:
                self.err = plain(e)
                return
            self.rows_, self.notes, self.default, self.default_from = r
            cur = self.current()
            self.sel = next((i for i, m in enumerate(self.rows_) if m["id"] == cur), 0)
        self.bg(fetch, done)

    def current(self):
        ag = self.app.agent
        return ag.s.get("model") if ag else self.app.o.get("session", {}).get("model")

    def body(self, width):
        if self.err:
            return para("could not list models: " + self.err, AMBER, width)
        if not self.rows_:
            return [([S("no chat models are open for this key", AMBER)], False)]
        cur = self.current()
        idw = min(28, max(dw(m["id"]) for m in self.rows_) + 1)
        tags = []
        for m in self.rows_:
            t = ([m["label"]] if m["label"] else []) + [b for b in m["badges"] if b != m["label"]]
            if m["id"] == self.default or (m["label"] and m["label"] == self.default):
                t.insert(1 if m["label"] else 0, "your default" + (" here" if self.default_from == "folder" else ""))
            tags.append(t)
        bw = min(46, max(sum(dw(x) + 3 for x in t) for t in tags))
        out = []
        for m, t in zip(self.rows_, tags):
            price = credits_1m(m["credits"]) if m.get("credits") else m["price"]
            spans = [S(("●" if m["id"] == cur else " ") + " ", ACC), (pad(m["label"], 10), B, None), S(pad(m["id"], idw), GREY if m["label"] else None)]
            used = 0
            for x in t:
                col = {"Default": ACC, "Smarter": ACC, "Priority": "38;5;141"}.get(x, GREEN if x.startswith("your default") else
                                                                                    AMBER if x.startswith("not available") else GREY)
                spans.append(S("[" + x + "] ", col))
                used += dw(x) + 3
            spans.append(S(" " * max(0, bw - used) + " " + price, None if m["available"] else GREY))
            out.append((spans, True))
        w = self.notes or {}
        if w.get("ai_locked") or w.get("chat_locked"):
            out.append(([], False))
            out.append(([S("Default and Smarter come with a plan: %s" % (w.get("upgrade_url") or "https://logicpacks.io/access"), GREY)], False))
        if w.get("hidden"):
            out.append(([], False))
            out.append(([S("not usable on this account now: %s (a plan or credits; lp ai check says why)" % ", ".join(w["hidden"]), GREY)], False))
        out.append(([], False))
        out.append(([S("● this session   prices are LogicPacks credits (1 credit = 0.01)", GREY)], False))
        if not self.default:
            out.append(([S("no default picked: new sessions take Smarter, else Default, whichever your account has", GREY)], False))
        return out

    def act(self, k, i):
        if i is None or i >= len(self.rows_) or self.busy:
            return
        m = self.rows_[i]
        if k in ("enter", ("text", " ")):
            if not m["available"]:
                return self.say("%s is not available right now" % m["id"], AMBER)
            set_session_model(self.app, m["id"])
            self.close()
            return
        if k in (("text", "d"), ("text", "f")):
            here = k == ("text", "f")
            cwd = self.app.cwd
            self.busy = "saving…"

            def save():
                from . import models, settings
                if not here or os.path.abspath(os.getcwd()) == cwd:
                    return models.use(m["id"], here)
                from . import aiapi
                return settings.put({"model": aiapi.resolve(m["id"], "chat")}, here=True, cwd=cwd)

            def done(r, e):
                self.busy = None
                if e:
                    return self.say(plain(e), RED)
                self.default, self.default_from = m["id"], "folder" if here else "account"
                self.say("saved: %s is the default %s" % (m["label"] or m["id"], "in %s" % short_path(cwd) if here else
                                                          "for your account (the web shows it too)"), GREEN)
            self.bg(save, done)


def set_session_model(app, mid):
    from .tui import NoteBlock
    if app.agent:
        app.agent.s["model"], app.agent.s["model_auto"] = mid, False      # picked by the person: a refusal says so, no switch
        try:
            app.A.save_session(app.agent.s)
        except Exception:     # noqa: BLE001
            pass
    else:
        app.o.setdefault("session", {}).update(model=mid, model_auto=False)
    app.model_label = app.label_of(mid)
    app.add(NoteBlock("model: %s (this session)" % app.model_label))


# ---------------------------------------------------------------- /keys
def key_text(k):
    """The masked form exactly as lp/ownkeys.py shows it (its hint, else ...last4), never more."""
    h = k.get("hint")
    if isinstance(h, str) and 0 < len(h) <= 24:
        return h
    l4 = k.get("last4")
    return "..." + str(l4)[-4:] if l4 else "(saved)"


class KeysScreen(Screen):
    title = "Keys"
    hints = "↑↓ move · t or enter test the key · r reload · esc close · values are never shown"

    def __init__(self, app):
        super().__init__(app)
        self.own = None        # ownkeys view, or ("error", text)
        self.acc = None        # access keys list, or ("error", text)
        self.load()

    def load(self):
        self.own = self.acc = None
        self.loading = False

        def own():
            from . import ownkeys
            return ownkeys.ls()

        def acc():
            from . import accesskeys
            d = accesskeys.call("list")
            return {"keys": [{k: x.get(k) for k in ("id", "name", "services", "limits", "used", "expires", "revoked")}
                             for x in d.get("keys") or []],
                    "off": [{k: s.get(k) for k in ("name", "why")} for s in d.get("services") or [] if not s.get("ready")]}

        self.bg(own, lambda r, e: setattr(self, "own", ("error", plain(e)) if e else r))
        self.bg(acc, lambda r, e: setattr(self, "acc", ("error", plain(e)) if e else r))

    def parts(self):
        v = self.own
        return v["parts"] if isinstance(v, dict) and v.get("open") else []

    def body(self, width):
        out = [([("Your own keys (BYOK)", B, None)], False)]
        v = self.own
        if v is None:
            out.append(([S("loading…", GREY)], False))
        elif isinstance(v, tuple):
            out += para("could not read them: " + v[1], AMBER, width)
        elif v.get("server_error") and not v.get("open"):        # ownkeys.ls never raises: the server's answer comes in here
            out += para("could not read them: " + plain(v["server_error"]), AMBER, width)
        elif not v.get("open"):
            out.append(([S(v.get("note") or "not open for this account", GREY)], False))
        else:
            for p in v["parts"]:
                what = "coding tokens" if p["kind"] == "coding" else "images, video"
                k = p["key"]
                if k:
                    st = k.get("state") or ("ok" if k.get("ok") else "failed" if k.get("ok") is False else "")
                    spans = [S(pad(what, 15)), (pad(k.get("provider") or "?", 12), B, None), S(pad(key_text(k), 16), GREY),
                             S(pad(st, 9), GREEN if st in ("ok", "working") else AMBER if st else GREY),
                             S("pays: %s" % ("your key" if p["pays"] == "own" else "credits" if p["pays"] else "-"), GREY)]
                    if p["off"]:
                        spans.append(S("  switched off", AMBER))
                    if k.get("error"):
                        spans.append(S("  " + str(k["error"])[:80], AMBER))
                    out.append((spans, True))
                else:
                    out.append(([S(pad(what, 15)), S("no key saved · pays: LogicPacks credits", GREY)], False))
                for w in p["workspaces"][:8]:
                    out.append(([S("   workspace %s: %s" % (w.get("name"), "uses it" if w.get("on") else "not used"), GREY)], False))
        out.append(([S("add or change one in a shell: lp keys own add <provider> (asked for hidden, never typed here)", GREY)], False))
        out.append(([], False))
        out.append(([("LogicPacks access keys", B, None)], False))
        a = self.acc
        if a is None:
            out.append(([S("loading…", GREY)], False))
        elif isinstance(a, tuple):
            out += para("could not read them: " + a[1], AMBER, width)
        else:
            if not a["keys"]:
                out.append(([S("none yet: lp access-keys create <name> --services models", GREY)], False))
            for k in a["keys"]:
                lim, used = k.get("limits") or {}, k.get("used") or {}
                day = "day %s/%s cr" % (_cr(used.get("day_usd", 0)), _cr(lim["day_usd"]) if lim.get("day_usd") is not None else "-")
                exp = lim.get("expires") or k.get("expires")
                spans = [(pad(k.get("name") or "", 18), B, None), S(pad(k.get("id") or "", 15), GREY),
                         S(pad(",".join(k.get("services") or []), 20)), S(pad(day, 20), GREY), S("expires " + _day(exp), GREY)]
                if k.get("revoked"):
                    spans.append(S("  revoked", RED))
                out.append((spans, False))
            for s in a["off"]:
                out.append(([S("not on your account: %s (%s)" % (s.get("name"), s.get("why")), GREY)], False))
        return out

    def act(self, k, i):
        if k == ("text", "r"):
            self.msg = None
            return self.load()
        if k not in (("text", "t"), "enter") or i is None or self.busy:
            return
        # the i-th selectable row is the i-th part with a key
        items = self.body(self.app.term.cols - 2)
        n = self.selectable(items).index(i) if i in self.selectable(items) else -1
        withkey = [p for p in self.parts() if p["key"]]
        if not 0 <= n < len(withkey):
            return
        kind = withkey[n]["kind"]
        self.busy = "testing your %s key (one free call to the provider)…" % withkey[n]["key"].get("provider", "")

        def test():
            from . import ownkeys
            return ownkeys.test(kind)

        def done(r, e):
            self.busy = None
            if e:
                return self.say("test failed: " + plain(e), RED)
            self.own = r
            p = next((x for x in r.get("parts") or [] if x["kind"] == kind), None)
            kk = (p or {}).get("key") or {}
            if kk.get("error") or kk.get("ok") is False:
                self.say("test failed: %s" % (kk.get("error") or kk.get("state") or "the provider said no"), RED)
            else:
                self.say("test passed: the provider answered", GREEN)
        self.bg(test, done)


def _cr(usd):
    try:
        x = round(float(usd) / 0.01, 2)
    except (TypeError, ValueError):
        return "-"
    return ("%d" % x) if x == int(x) else "%.2f" % x


def _day(t):
    import time
    return time.strftime("%Y-%m-%d", time.localtime(t)) if isinstance(t, (int, float)) and t else "never"


# ---------------------------------------------------------------- /settings
class SettingsScreen(Screen):
    title = "Settings"

    def __init__(self, app):
        super().__init__(app)
        self.e = None
        self.sync = "syncing with your account…"
        self.here = False                   # save to this folder (True) or the account
        self.synced = False                 # the account answered: its copy here is current
        self.edit = None                    # day_credits being typed
        self.fresh = False
        self.models = None                  # the model list while picking one
        self.msel = 0
        self.load(remote=False)
        self.load(remote=True)

    @property
    def hints(self):
        if self.edit is not None:
            return "type a number of credits (empty = no limit) · enter save · esc cancel"
        if self.models is not None:
            return "↑↓ move · enter make it the default · esc back"
        return "↑↓ move · enter/space change · x back to default · tab save to: %s · esc close" % (
            "this folder" if self.here else "your account")

    def load(self, remote):
        cwd = self.app.cwd

        def fetch():
            from . import settings
            return settings.effective(cwd, remote=remote)

        def done(r, e):
            if e and not remote:
                self.loading = False
                return self.say(plain(e), RED)
            if e:
                self.sync = "could not reach your account: %s" % plain(e)
                return
            if not remote and self.synced:     # the account answered first: a slower read of the copy here must not replace it
                return
            if remote and self.e is not None and not r.get("synced"):
                self.sync = "your account could not be read (%s); showing the copy last seen here" % (r.get("error") or "offline")
                return
            self.e = r
            self.loading = False
            self.synced = self.synced or bool(r.get("synced"))
            if remote:
                self.sync = "in sync with your account (the web's Settings)" if r.get("synced") else \
                    "your account could not be read (%s); showing the copy last seen here" % (r.get("error") or "offline")
        self.bg(fetch, done)

    def fields(self):
        from . import settings
        return settings.FIELDS

    def show(self, k, v):
        if k == "day_credits":
            return "no limit" if v is None else "%s credits" % v
        if k == "model" and self.e and self.e["from"].get("model") == "default":
            return "automatic"
        if v is True:
            return "on"
        if v is False:
            return "off"
        return "-" if v is None else str(v)

    def body(self, width):
        if self.models is not None:
            return self.model_body()
        if not self.e:
            return [([S("loading…", GREY)], False)]
        s, src = self.e["settings"], self.e["from"]
        out = []
        for k in self.fields():
            if k == "day_credits" and self.edit is not None:
                val = [(self.edit, B, None), S(" " * max(1, 22 - dw(self.edit)))]
            else:
                val = [(pad(self.show(k, s.get(k)), 22), B, None)]
            w = "account" if src.get(k) == "cached" and self.synced else src.get(k)
            out.append(([S(pad(LABELS.get(k, k), 26))] + val + [S("  " + WHERE.get(w, w or ""), GREY)], True))
        out.append(([], False))
        col = AMBER if self.sync.startswith(("could", "your account could")) else GREY
        out += para(self.sync, col, width)
        if self.e.get("folder_file"):
            out.append(([S("this folder's own settings: %s" % short_path(self.e["folder_file"]), GREY)], False))
        return out

    def model_body(self):
        if self.models == "loading":
            return [([S("loading…", GREY)], False)]
        if isinstance(self.models, tuple):
            return para("could not list models: " + self.models[1], AMBER, self.app.term.cols - 2)
        cur = (self.e or {}).get("settings", {}).get("model") if (self.e or {}).get("from", {}).get("model") != "default" else None
        out = [([S("Default model for lp agent, ask and chat (x in the list before: back to automatic)", GREY)], False)]
        for m in self.models:
            price = credits_1m(m["credits"]) if m.get("credits") else m["price"]
            out.append(([S("● " if m["id"] == cur else "  ", ACC), (pad(m["label"], 12), B, None), S(pad(m["id"], 24), GREY),
                         S(", ".join(b for b in m["badges"] if b != m["label"])[:28] + "  " + price, GREY)], True))
        return out

    def key(self, k):
        if self.edit is not None:
            if k == "esc":
                self.edit = None
            elif k == "enter":
                v, self.edit = self.edit.strip(), None
                self.save({"day_credits": v or None})
            elif k == "backspace":
                self.edit = "" if self.fresh else self.edit[:-1]
            elif isinstance(k, tuple) and k[0] in ("text", "paste"):
                typed = "".join(c for c in k[1] if c.isdigit() or c == ".")
                self.edit = ((("" if self.fresh else self.edit) + typed)[:9]) if typed else self.edit
            elif k == "ctrl-c":
                self.edit = None
            self.fresh = False
            return True
        if self.models is not None:
            if k in ("esc", "ctrl-c", ("text", "q")):
                self.models = None
                self.sel = 0
                return True
            if k == "enter" and isinstance(self.models, list):
                i = self.sel - 1
                if 0 <= i < len(self.models):
                    mid = self.models[i]["id"]
                    self.models = None
                    self.sel = 0
                    self.save({"model": mid})
                return True
            return Screen.key(self, k)
        if k == "tab":
            self.here = not self.here
            self.say("changes now go to %s" % ("this folder (%s)" % short_path(self.app.cwd) if self.here else
                                                  "your account (the web's Settings shows them)"))
            return True
        return Screen.key(self, k)

    def act(self, k, i):
        if self.e is None or i is None or self.busy:
            return
        f = self.fields()
        if i >= len(f):
            return
        name = f[i]
        cur = self.e["settings"].get(name)
        if k == ("text", "x"):
            return self.save({name: None})
        if k not in ("enter", ("text", " ")):
            return
        from . import settings
        if name in settings.CHOICES:
            ch = settings.CHOICES[name]
            nxt = ch[(ch.index(cur) + 1) % len(ch)] if cur in ch else ch[0]
            return self.save({name: nxt})
        if name in ("notifications", "telemetry"):
            return self.save({name: not bool(cur)})
        if name == "day_credits":
            self.edit = "" if cur is None else str(cur)
            self.fresh = True                # the first digit typed replaces the old number
            return
        if name == "model":
            self.models = "loading"
            self.sel = 1

            def fetch():
                return usable_listing()[0]

            def done(r, e):
                if self.models != "loading":
                    return
                self.models = ("error", plain(e)) if e else r
                if not e:
                    self.sel = 1 + next((j for j, m in enumerate(r) if m["id"] == cur), 0)
            self.bg(fetch, done)

    def save(self, ch):
        here, cwd = self.here, self.app.cwd
        self.busy = "saving…"

        def put():
            from . import settings
            settings.put(ch, here=here, cwd=cwd)
            return settings.effective(cwd, remote=False)

        def done(r, e):
            self.busy = None
            if e:
                return self.say(plain(e), RED)
            self.e = r
            self.synced = self.synced or not here
            name, v = next(iter(ch.items()))
            self.say("saved%s: %s %s" % (" to this folder" if here else "", LABELS.get(name, name).lower(),
                                         self.show(name, r["settings"].get(name))), GREEN)
            if name == "approval" and v and TUI_MODE.get(str(v)):
                self.app.set_mode(TUI_MODE[str(v)])
        self.bg(put, done)

    def cursor(self, W, H, head, room):
        if self.edit is None or self.e is None:
            return None
        i = list(self.fields()).index("day_credits")
        r = i - self.top
        if not 0 <= r < room:
            return None
        return (head + r + 1, 3 + 26 + dw(self.edit) + 1)


SCREENS = {"model": ModelScreen, "keys": KeysScreen, "settings": SettingsScreen}


def open_screen(app, name):
    app.screen = SCREENS[name](app)
    app.popup = None
    app.dirty = True
    return app.screen
