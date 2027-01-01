"""The launcher's web features from the CLI: GET|POST <launcher>/v1/machines/web/<name> (deployd/mcli.py).

The launcher answers with the same handler, the same JSON and the same errors as the web page's /api/<name>, so a change made
here shows on logicpacks.io/m and the other way round. It takes this computer's own key (`lp login`) or an account
token; a workspace's own token or key is refused there (sharing, zones, keys and settings belong to the person).

Print-free: every function returns the JSON answer or raises LpError with the server's own sentence.
"""
import os
import re
import urllib.parse

from .util import LpError

NOT_YET = ("this needs the next LogicPacks update on the server (it is not on for your account yet). "
           "The same thing works on https://logicpacks.io/m meanwhile.")


class WebError(LpError):
    def __init__(self, msg, status, body=None):
        LpError.__init__(self, msg, code=2)
        self.status, self.body = status, body or {}


def base():
    from .machine import hosted
    return hosted.api_base() + "/web/"


_door = {}


WEB = "https://logicpacks.io/m"
RELOGIN = ("this computer's sign-in can't manage your account yet: run `lp login` again and approve it in your browser "
           "(keys made for CI or apps never can)")


KEY_CANT = ("a LogicPacks key can't %s your account's settings: run `lp login` on this computer for that. A folder's own default "
            "works with a key too: lp models use NAME --here")


def launcher_only_text(err, method="POST"):
    """The server's 'from inside a workspace' refusal, said once: a read never says 'nothing was changed', and the web link once."""
    t = str(err or "not from a terminal").strip()
    if method == "GET":
        t = re.sub(r",? so nothing was changed", "", t).replace("this can't be done", "this can't be read").replace(
            "Do it on", "See it on")
    return t if WEB in t else "%s (this one is done on the web: %s)" % (t, WEB)


def _door_here(tok):
    """Is the launcher's web door there at all? (one GET of `me`, remembered for this run)"""
    if "here" not in _door:
        from . import deploy as D
        try:
            code, _ = D.http("GET", base() + "me", None, {"Authorization": "Bearer " + tok}, timeout=15)
        except Exception:
            code = 0
        _door["here"] = code not in (404, 0)
    return _door["here"]


def call(name, body=None, query=None, method=None, timeout=60):
    """One call. method: GET without a body, POST with one (body {} for a POST without fields)."""
    from . import deploy as D
    method = method or ("GET" if body is None else "POST")
    q = "?" + urllib.parse.urlencode({k: v for k, v in (query or {}).items() if v is not None}) if query else ""
    tok = D.lpd_token()
    code, d = D.http(method, base() + name + q, body, {"Authorization": "Bearer " + tok}, timeout=timeout)
    if code == 401 and D.workspace_token(tok):
        code, d = D.http(method, base() + name + q, body, {"Authorization": "Bearer " + D.workspace_token(tok)}, timeout=timeout)
    d = d if isinstance(d, dict) else {"data": d}
    if code == 404 and str(d.get("error") or "") in ("not here", "not found", "no route") and not os.environ.get("LP_WEBAPI_RAW") \
            and name != "me" and not _door_here(tok):
        raise WebError(NOT_YET, code, d)     # the server has no door yet; a 404 from a door that is there is a real "not found"
    if code == 403 and d.get("kind") in ("account_scope", "launcher_only"):
        raise WebError(RELOGIN if d.get("kind") == "account_scope" else launcher_only_text(d.get("error"), method), code, d)
    if code == 403 and d.get("kind") == "not_for_keys" and name == "settings":   # not the list of what keys can do
        raise WebError(KEY_CANT % ("read" if method == "GET" else "change"), code, d)
    if code >= 300:
        raise WebError(str(d.get("error") or d.get("message") or "the server said %d" % code), code, d)
    return d
