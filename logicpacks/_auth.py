"""Sign-in for the SDK: the same key as `lp login` (one per computer), LOGICPACKS_API_KEY, or a workspace's own key."""
import os
import threading
import time

from ._base import STATE, Error, Info, lp_call, mocked, notebook, say, show_html

KEY = "LOGICPACKS_API_KEY"


class Login:
    """A browser sign-in in progress. It finishes in the background; nothing waits for typed input.

    .url and .code: what to open and check.  .done: True once allowed.  .wait(timeout): block until then (optional)."""

    def __init__(self, d=None, handle=None, source=None):
        self.url, self.code = (d or {}).get("verify_url"), (d or {}).get("user_code")
        self.handle, self.source, self.error = handle, source, None
        self._ev = threading.Event()
        if d is None:
            self._ev.set()

    @property
    def done(self):
        return self._ev.is_set() and not self.error

    def wait(self, timeout=600):
        """Block until the browser said Allow (or timeout seconds). Returns self."""
        self._ev.wait(timeout)
        if self.error:
            raise Error(self.error)
        if not self._ev.is_set():
            raise Error("still waiting for the browser: open %s and click Allow (code %s)" % (self.url, self.code))
        return self

    def __repr__(self):
        if self.error:
            return "<LogicPacks sign-in failed: %s>" % self.error
        if self._ev.is_set():
            return "<signed in to LogicPacks%s (%s)>" % (" as @" + self.handle if self.handle else "", self.source)
        return "<LogicPacks sign-in waiting: open %s and check the code %s>" % (self.url, self.code)

    def _repr_html_(self):
        import html
        if not self._ev.is_set():
            return ("<div>Sign in to LogicPacks: <a href='%s' target='_blank'>%s</a> and check the code <b><code>%s</code></b>, then click Allow. "
                    "This cell does not wait; run the next one when you have allowed it.</div>" % (html.escape(self.url), html.escape(self.url),
                                                                                                   html.escape(self.code)))
        return "<div>%s</div>" % html.escape(repr(self))


def _fresh():
    from lp import aiapi
    aiapi.gateway(fresh=True)
    aiapi._models.update(at=0, rows=None)


def login(api_key=None, browser=None, wait=None, force=False):
    """Sign in. In order: api_key=..., the LOGICPACKS_API_KEY environment variable, this workspace's own key, the key `lp login`
    saved on this computer; otherwise the browser device flow (a link and a code).

    In Jupyter the device flow prints the link and the code and returns at once; the sign-in finishes in the background
    (lpc.login().wait() blocks if you want). In a terminal it waits, unless wait=False. Nothing reads typed input.
    force=True starts a new browser sign-in even when a key is already there."""
    if mocked():
        return Login(handle="mock-user", source="mock mode")
    if api_key:
        os.environ[KEY] = api_key
        _fresh()
        return Login(source="api_key (this Python session only)")
    from lp import lplogin
    if not force:
        if os.environ.get(KEY):
            return Login(source="LOGICPACKS_API_KEY")
        if lplogin.in_machine():
            return Login(handle=os.environ.get("LP_HANDLE"), source="this workspace's own key")
        if lplogin.stored_key():
            from lp import util
            return Login(handle=(util.config().get("login") or {}).get("handle"), source="lp login on this computer")
    d = lp_call(lplogin.start)
    h = Login(d)
    if browser is None:
        browser = not notebook() and lplogin._can_open_browser()
    if browser:
        try:
            import webbrowser
            webbrowser.open(d["verify_url"])
        except Exception:
            pass

    def bg():
        try:
            r = lplogin.wait(d, quiet=True)
            h.handle, h.source = r.get("handle"), "lp login on this computer (browser sign-in)"
            _fresh()
        except Exception as e:      # noqa: BLE001 - shown on the handle
            h.error = str(e)
        finally:
            h._ev.set()
    threading.Thread(target=bg, daemon=True).start()
    show_html(h._repr_html_(), "Sign in to LogicPacks: open %s and check the code %s, then click Allow." % (d["verify_url"], d["user_code"]))
    if wait is None:
        wait = not notebook()
    if wait:
        say("Waiting for the browser ...")
        return h.wait()
    return h


def logout():
    """Forget this computer's LogicPacks key (the same as `lp logout`)."""
    if mocked():
        return None
    from ._base import run_cli
    run_cli(["logout"])
    _fresh()


def whoami():
    """Who this computer acts as: {handle, source, signin}. Makes no paid call."""
    if mocked():
        return Info(handle="mock-user", source="mock mode")
    from lp import lplogin
    d = lp_call(lplogin.account, check=False)
    return Info({k: v for k, v in d.items() if k in ("handle", "source", "machine", "key", "services", "signin")})


def default_model(name=None):
    """The chat model used when a call names none. Starts as "auto": Smarter, else Default, else the first chat model your account
    can use (a refused one moves on to the next usable model). default_model("auto") goes back to that."""
    if name:
        STATE["chat_model"] = None if str(name).strip().lower() == "auto" else name
    return STATE["chat_model"] or "auto"


def _now():
    return time.time()
