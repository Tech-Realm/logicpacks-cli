"""Spaces and notes for lpc: the same ledgers `lp ledger` / `lp note` and the LogicPacks Mac app use (a space = a ledger).

Local first: a space lives in a folder on this computer (~/.logicpacks/ledgers/<owner>/<slug>/, or an adopted notes folder),
and everything here works with no LogicPacks API and without signing in (owner "local" until you sign in). Shared / synced
spaces sync through the LogicPacks API when it answers (short timeouts); when it does not, the local copy is used and the
answer says so (offline: true). Every write goes through lp's secret gate, so no secret-looking value lands in a note.

The functions return plain dicts (the --json shapes); lp/lpc/cmd_spaces.py, cmd_note.py and spaces_api.py print or serve them.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import time
import uuid

from lp import ledger, util
from lp.util import LpError

from . import notes_index

LOCAL_OWNER = "local"
REMOTE_TIMEOUT = float(os.environ.get("LPC_API_TIMEOUT") or 4)
REMOTE_CACHE_S = 60


class NotFound(LpError):
    pass


class Refused(LpError):
    pass


class NotSignedIn(LpError):
    pass


class ApiDown(LpError):
    pass


# ------------------------------------------------------------------------------------------------ who / where
def handle():
    return util.config().get("handle") or LOCAL_OWNER


def signed_in():
    return bool(util.config().get("handle"))


def offline():
    return os.environ.get("LPC_OFFLINE") == "1"


# ------------------------------------------------------------------------------------------------ identity (docs/dev/lpc-spaces-identity-contract.md)
def account_handle():
    """The LogicPacks account this computer is signed in to (lpc login / lp login), or None. Not the same thing as handle():
    spaces sign their sync calls with a per-computer ed25519 key registered for a handle (the claim)."""
    h = (util.config().get("login") or {}).get("handle")
    if not h:
        try:
            from . import account
            if account.signed_in():
                h = account.load().get("handle")
        except Exception:  # noqa: BLE001 (a broken account cache must not break local spaces)
            h = None
    h = str(h or "").strip().lstrip("@").lower()
    return h or None


def identity_state():
    """{handle, account, sync, hint}: who spaces act as here. sync: ready | claim_needed | mismatch | local."""
    from lp import client
    h = util.config().get("handle") or None
    acct = account_handle()
    key = client.have_identity()
    hint = None
    if h and key:
        state = "ready" if (not acct or acct == h) else "mismatch"
        if state == "mismatch":
            hint = ("spaces here sign as @%s but this computer is signed in to @%s; lpc spaces claim --handle %s --force switches "
                    "(the @%s spaces stay on this computer)" % (h, acct, acct, h))
    elif acct:
        state = "claim_needed"
        hint = "signed in as @%s; spaces sync needs this computer's signing key: lpc spaces claim" % acct
    else:
        state = "local"
        hint = "not signed in: local spaces only (lpc login, then lpc spaces claim, for synced and shared spaces)"
    return {"handle": h, "account": acct, "sync": state, "hint": hint}


def claim_handle(name=None, force=False):
    """Register this computer's spaces signing key for a handle (the account's handle by default), like `lp login --handle`
    without the prompts: POST /v1/users {handle, pubkey}, signed with that key. A handle whose key lives on another computer
    answers 409 with a code: approve it there (lp device approve CODE), then claim again here. Local spaces (owner local) are
    never renamed or uploaded by a claim."""
    from lp import client, keycmds
    acct = account_handle()
    h = str(name or acct or "").strip().lstrip("@").lower()
    if not h:
        try:
            from . import account
            keyed = account.signed_in()
        except Exception:  # noqa: BLE001
            keyed = False
        if keyed:          # signed in, but the account's handle comes from the API, which did not answer
            raise ApiDown("the LogicPacks API is not answering, so this account's handle is not known yet; try again in a "
                          "minute (or lpc spaces claim --handle NAME). Your spaces keep working locally")
        raise NotSignedIn("no LogicPacks account here to claim a handle for: lpc login (or lpc spaces claim --handle NAME)")
    if h == LOCAL_OWNER:
        raise Refused("'local' marks spaces that live only on this computer, so it cannot be a spaces handle")
    if not keycmds.HANDLE_RE.match(h):
        raise LpError("'%s' is not a handle: 3-30 characters, a-z first, then a-z 0-9 _" % h)
    cur = util.config().get("handle")
    if cur and client.have_identity():
        if cur == h:
            return {"ok": True, "handle": h, "account": acct, "claimed": False, "already": True}
        if not force:
            raise Refused("spaces on this computer already sign as @%s; lpc spaces claim --handle %s --force switches "
                          "(the @%s spaces stay here)" % (cur, h, cur))
    if offline():
        raise ApiDown("claiming a handle needs the LogicPacks API (offline is set); your spaces keep working locally")
    _, sk, pk = client.identity(create=True)
    try:
        client.Registry(timeout=REMOTE_TIMEOUT).request("POST", "/v1/users", {"handle": h, "pubkey": client.b64e(pk)},
                                                        sign_with=(h, sk))
    except LpError as e:
        m = str(e)
        if "unreachable" in m or "timed out" in m.lower() or re.search(r": 5\d\d ", m):
            raise ApiDown("the LogicPacks API did not answer, so @%s is not claimed yet; your spaces keep working locally "
                          "(lpc spaces claim again later)" % h)
        code = re.search(r"approve (\d{4}-\d{4})", m)
        if " 409 " in m and code:
            err = Refused("@%s already has a signing key on another computer. On that computer run: lp device approve %s "
                          "(within 15 minutes), then run lpc spaces claim here again" % (h, code.group(1)))
            err.code = code.group(1)
            raise err
        raise
    c = util.config()
    c["handle"] = h
    util.save_config(c)
    try:
        os.remove(_remote_cache_path())
    except OSError:
        pass
    left = sorted(sid for sid in local_spaces() if sid.split("/")[0] == LOCAL_OWNER)
    out = {"ok": True, "handle": h, "account": acct, "claimed": True, "already": False, "local_spaces": left}
    if acct and acct != h:
        out["note"] = "claimed @%s, which is not the signed-in account @%s" % (h, acct)
    elif left:
        out["note"] = ("spaces you made before signing in stay on this computer as %s (never uploaded by a claim)"
                       % ", ".join(left))
    return out


def is_local(sid):
    if sid.split("/")[0] == LOCAL_OWNER:
        return True
    return ledger.is_local(sid)


def space_dir(sid):
    return ledger.ldir(sid)


def author(via=None):
    """@handle for the person (at a terminal, or in the hub / Spaces page they opened with their pair token);
    agent:<name>@<handle> for an agent (LP_AGENT, or no terminal)."""
    h = handle()
    ag = os.environ.get("LP_AGENT")
    if via and via.startswith("agent:"):
        ag = via[6:]
    if ag:
        return "agent:%s@%s" % (re.sub(r"[^A-Za-z0-9_.-]", "", ag)[:40] or "agent", h)
    if via == "person":
        return "@" + h
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            return "@" + h
    except (OSError, ValueError):
        pass
    return "agent:cli@" + h


def _cfg():
    return util.config().get("ledgers") or {}


def config_lock():
    """Held around every read-modify-write of config.json here, so two lpc processes (spaces new, note new, the hub's
    Spaces page) never drop each other's entries. Re-entrant within a process."""
    return util.config_lock()


def local_spaces():
    """{id: {...}} of the spaces with a config entry or a folder on this computer. No network."""
    out = {}
    for sid, v in _cfg().items():
        out[sid] = {"id": sid, "local": bool(v.get("local")) or sid.split("/")[0] == LOCAL_OWNER, "path": space_dir(sid)}
    base = os.path.join(util.home(), "ledgers")
    if os.path.isdir(base):
        for o in sorted(os.listdir(base)):
            od = os.path.join(base, o)
            if not os.path.isdir(od) or o.startswith("."):
                continue
            for sl in sorted(os.listdir(od)):
                sid = "%s/%s" % (o, sl)
                if os.path.isdir(os.path.join(od, sl)) and not sl.startswith(".") and sid not in out:
                    out[sid] = {"id": sid, "local": is_local(sid), "path": space_dir(sid)}
    return out


def _remote_cache_path():
    return util.path("cache", "spaces-remote.json")


def remote_spaces(refresh=False):
    """The registry's own/shared/public ledgers for this account, cached for a minute. None when the API does not answer
    (or we are not signed in / offline)."""
    if offline() or not signed_in():
        return None
    cp = _remote_cache_path()
    c = util.load_json(cp, {}) or {}
    if not refresh and c.get("handle") == handle() and c.get("registry") == util.registry_url() and \
            time.time() - (c.get("at") or 0) < REMOTE_CACHE_S:
        return c.get("data")
    try:
        r = ledger.reg(REMOTE_TIMEOUT).request("GET", "/v1/ledgers", auth=ledger._signed())
    except (LpError, OSError, ValueError):
        return None
    util.save_json(cp, {"at": time.time(), "handle": handle(), "registry": util.registry_url(), "data": r})
    return r


def list_spaces(refresh=False, counts=True):
    """All spaces: local ones always, plus the registry's when it answers. -> {"spaces": [...], "api": "online|offline|skipped"}"""
    out = local_spaces()
    r = remote_spaces(refresh)
    api = "skipped" if (offline() or not signed_in()) else ("online" if r is not None else "offline")
    if r:
        for grp in ("own", "shared", "public"):
            for lg in r.get(grp) or []:
                sid = lg["id"]
                out.setdefault(sid, {"id": sid, "local": False, "path": space_dir(sid)})
                out[sid].update(role=lg.get("role"), title=lg.get("title"), visibility=lg.get("visibility"), group=grp,
                                remote_notes=lg.get("notes"))
    me = handle()
    idx = notes_index.Index() if counts else None
    try:
        for sid, v in out.items():
            owner = sid.split("/")[0]
            v["owner"] = owner
            v["slug"] = sid.split("/", 1)[1] if "/" in sid else sid
            v.setdefault("group", "own" if owner in (me, LOCAL_OWNER) else "shared")
            v["synced"] = not v["local"]
            v["here"] = os.path.isdir(v["path"])
            if not v.get("role"):
                v["role"] = "owner" if owner in (me, LOCAL_OWNER) else None
            if r is not None and not v["local"] and v.get("remote_notes") is None and owner != me and v["here"]:
                v["removed"] = True     # a copy of someone else's space the registry no longer lists for us
            if idx and v["here"]:
                idx.refresh(sid, v["path"])
                v["notes"] = idx.count(sid)
            else:
                v["notes"] = v.get("remote_notes") or 0
            v.setdefault("title", v.get("title") or (v["slug"] if owner in (me, LOCAL_OWNER) else sid))
    finally:
        if idx:
            idx.close()
    order = {"own": 0, "shared": 1, "public": 2}
    sp = sorted(out.values(), key=lambda v: (order.get(v.get("group"), 3), v["slug"] != "main", v["id"]))
    ident = identity_state()
    out = {"spaces": sp, "api": api, "handle": me, "signed_in": signed_in(), "account": ident["account"], "sync": ident["sync"]}
    if ident["sync"] in ("claim_needed", "mismatch"):
        out["hint"] = ident["hint"]
    return out


def _safe_name(n, raw):
    """A space id becomes a folder (~/.logicpacks/ledgers/<owner>/<slug>): at most owner/slug, no '..', '.', empty or
    hidden part, no backslash or NUL. Otherwise `space: "../../x"` (the Spaces API, lpc note --space) would write notes and
    a git repo into any folder of the computer."""
    parts = n.split("/")
    bad = len(parts) > 2 or "\\" in n or "\x00" in n or re.match(r"^[A-Za-z]:", n) or \
        any(not p.lstrip("@") or p.lstrip("@").startswith(".") for p in parts)
    if bad:
        raise LpError("space name %r: use main, a slug (a-z 0-9 -) or owner/slug" % (raw,))


def resolve(name=None, must_exist=False):
    """main | core | slug | @owner/slug | owner/slug -> space id. A bare slug that is not yours but matches exactly one
    space shared with you resolves to that one."""
    n = (name or "main").strip().lstrip("@").lower()
    if n == "core":
        return ledger.CORE
    _safe_name(n, name)
    me = handle()
    if "/" in n:
        o, s = n.split("/", 1)
        return "%s/%s" % (o.lstrip("@"), s)
    mine = "%s/%s" % (me, n)
    loc = local_spaces()
    if mine in loc:
        return mine
    if "%s/%s" % (LOCAL_OWNER, n) in loc:      # made before you signed in (or claimed): it stays your default until <you>/<n> exists
        return "%s/%s" % (LOCAL_OWNER, n)
    if n == "main":
        return mine
    others = [sid for sid in loc if sid.split("/", 1)[1] == n]
    if len(others) == 1:
        return others[0]
    if must_exist:
        raise NotFound("no space %r here (lpc spaces ls; lpc spaces new %s)" % (name, n))
    return mine


def ensure_space(sid, title=None):
    """A local space folder exists for sid (made local-only when it is yours and new)."""
    root = space_dir(sid)
    if sid not in _cfg() and sid.split("/")[0] in (handle(), LOCAL_OWNER) and not os.path.isdir(root):
        with config_lock():
            c = util.config()       # read again under the lock: another process may have written it meanwhile
            if sid not in (c.get("ledgers") or {}) and not os.path.isdir(space_dir(sid)):
                c.setdefault("ledgers", {})[sid] = {"local": True}
                if title:
                    c["ledgers"][sid]["title"] = title
                util.save_config(c)
        root = space_dir(sid)
    if not os.path.isdir(root):
        os.makedirs(root, exist_ok=True)
        try:
            subprocess.run(["git", "-C", root, "init", "-q"], capture_output=True, timeout=10)
            with open(os.path.join(root, ".gitignore"), "w", encoding="utf-8") as f:
                f.write(".ledger/\n")
        except (OSError, subprocess.SubprocessError):
            pass   # no git on this computer: a plain folder works the same
    return root


# ------------------------------------------------------------------------------------------------ sync
def try_sync(sid, force=False):
    """Sync a shared space when the API answers. -> None (local-only space), {"ok": True, ...} or {"offline": True, "error"}"""
    if is_local(sid):
        return None
    if offline():
        return {"offline": True, "error": "LPC_OFFLINE=1"}
    if not signed_in():
        return {"offline": True, "error": "not signed in (lpc login)"}
    try:
        r = ledger.sync(sid, quiet=True, timeout=REMOTE_TIMEOUT)
        return dict(r, ok=True)
    except (LpError, OSError, ValueError) as e:
        msg = str(e)
        if (" 404 " in msg or " 403 " in msg) and sid.split("/")[0] != handle():
            return {"offline": False, "removed": True, "error": "you no longer have access; local copy only"}
        return {"offline": True, "error": msg[:200]}


def _need_role(sid, want):
    """Refuse a write the registry would refuse (shared spaces). Offline: allowed, the registry checks again on sync."""
    if is_local(sid) or sid.split("/")[0] == handle() or offline() or not signed_in():
        return
    try:
        info = ledger.reg(REMOTE_TIMEOUT).request("GET", "/v1/ledgers/" + sid, auth=ledger._signed())
    except LpError as e:
        if " 404 " in str(e) or " 403 " in str(e):
            raise Refused("no access to space %s (not shared with you, or removed)" % sid)
        return
    except (OSError, ValueError):
        return
    rank = {"read": 1, "comment": 2, "write": 3, "owner": 4}
    if rank.get(info.get("role"), 0) < rank[want]:
        raise Refused("%s access to %s needed; you have %s" % (want, sid, info.get("role")))


def _commit(sid, msg):
    root = space_dir(sid)
    if not os.path.isdir(os.path.join(root, ".git")):
        return
    h = handle()
    try:
        subprocess.run(["git", "-C", root, "add", "-A"], capture_output=True, timeout=20)
        subprocess.run(["git", "-C", root, "-c", "user.name=%s" % h, "-c", "user.email=%s@users.logicpacks.io" % h,
                        "commit", "-q", "-m", msg], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass


def _after_write(sid, msg, out):
    _commit(sid, msg)
    ledger._rebuild(sid)
    s = try_sync(sid)
    if s is not None:
        out["sync"] = "ok" if s.get("ok") else "later"
        if s.get("set_aside"):     # lp/ledger.py kept edits it may not send in .ledger/drafts/: say so, never drop it silently
            out["set_aside"] = s["set_aside"]
            out["sync"] = "set_aside"
        if not s.get("ok"):
            out["note_sync"] = "saved here; it syncs when the LogicPacks API answers (%s)" % s.get("error", "")
    reindex(sid)
    return out


def reindex(sid):
    idx = notes_index.Index()
    try:
        idx.refresh(sid, space_dir(sid))
    finally:
        idx.close()


# ------------------------------------------------------------------------------------------------ spaces
def new_space(name, title=None, path=None, sync=False):
    slug = (name or "").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", slug):
        raise LpError("space name: a-z 0-9 and -, up to 40 characters (e.g. main, acme)")
    if sync:
        if offline():
            raise ApiDown("a synced space needs the LogicPacks API (offline is set); make it local now: lpc spaces new %s" % slug)
        claimed = None
        if not signed_in():
            if not account_handle():
                raise NotSignedIn("a synced space needs your LogicPacks account: lpc login (or make it local: lpc spaces new %s)" % slug)
            claimed = claim_handle()       # signed in to the account but no spaces key here yet: claim the account's handle
        import argparse
        import contextlib
        import io
        buf = io.StringIO()
        a = argparse.Namespace(action="new", name=slug, title=title, path=path, local=False, sync=True, core=False, json=True)
        try:
            # No config lock held here: ledger new makes a registry call, and holding the lock across it would make every
            # other lpc that touches config.json wait on the network. Its own config write goes through
            # util.save_config, which locks and merges by itself.
            with contextlib.redirect_stdout(buf):
                ledger.cmd_ledger(a)
        except LpError as e:
            m = str(e)
            if "could not reach" in m.lower() or "connection" in m.lower() or "timed out" in m.lower() or "unreachable" in m.lower():
                raise ApiDown("the LogicPacks API did not answer (%s); make it local now: lpc spaces new %s" % (m[:160], slug))
            raise
        res = json.loads(buf.getvalue())
        sid = res["id"]
        reindex(sid)
        r = {"ok": True, "space": sid, "path": res["path"], "local": False, "synced": True, "notes": res.get("notes", 0)}
        if claimed and claimed.get("claimed"):
            r["claimed"] = claimed["handle"]
        return r
    sid = "%s/%s" % (handle(), slug)
    with config_lock():
        c = util.config()
        led = c.setdefault("ledgers", {})
        existed = sid in led or os.path.isdir(space_dir(sid))
        entry = led.get(sid) or {}
        if path:
            p = os.path.abspath(os.path.expanduser(path))
            if not os.path.isdir(p):
                raise LpError("no folder %s" % p)
            entry["path"] = p     # adopt: the folder is used as it is, nothing in it is rewritten
        entry["local"] = True
        if title:
            entry["title"] = title
        led[sid] = entry
        util.save_config(c)
    root = ensure_space(sid) if not path else space_dir(sid)
    reindex(sid)
    idx = notes_index.Index()
    try:
        n = idx.count(sid)
    finally:
        idx.close()
    return {"ok": True, "space": sid, "path": root, "local": True, "synced": False, "existed": existed, "notes": n}


def open_space(name, category=None, limit=50, sync=True):
    """A space's summary: notes (newest first), categories, where it lives, and its sync state."""
    sid = resolve(name, must_exist=False)
    s = try_sync(sid) if sync else None
    root = space_dir(sid)
    if not os.path.isdir(root):
        if sid == "%s/main" % handle():
            root = ensure_space(sid)
        else:
            raise NotFound("no space %r here (lpc spaces ls)" % (name or "main"))
    idx = notes_index.Index()
    try:
        idx.refresh(sid, root)
        out = {"ok": True, "space": sid, "path": root, "local": is_local(sid), "notes": idx.notes(sid, category=category, limit=limit),
               "total": idx.count(sid), "runs": idx.count(sid, runs=True), "categories": idx.categories(sid)}
    finally:
        idx.close()
    if s is not None:
        out["offline"] = bool(s.get("offline"))
        if s.get("removed"):
            out["removed"] = True
        if s.get("error"):
            out["sync_error"] = s["error"]
    return out


# ------------------------------------------------------------------------------------------------ notes
def split_ref(target, space=None):
    """'owner/slug:note' or 'slug:note' or 'note' (+ --space) -> (space id, note name)."""
    t = (target or "").strip()
    if ":" in t and not re.match(r"^[A-Za-z]:[\\/]", t):
        sp, note = t.split(":", 1)
        if sp and re.match(r"^@?[\w.-]+(/[\w.-]+)?$", sp):
            return resolve(sp), note.strip()
    return resolve(space), t


def find_note(sid, name):
    name = (name or "").strip()
    if not name:
        raise LpError("which note? (lpc note ls)")
    root = space_dir(sid)
    idx = notes_index.Index()
    try:
        idx.refresh(sid, root)
        ns = idx.notes(sid) + idx.notes(sid, runs=True)
    finally:
        idx.close()
    low = name.lower()
    if low.endswith(".md"):
        low = low[:-3]
    for key in ("note", "title"):
        for n in ns:
            if n[key].lower() == low:
                return n
    s = ledger.slugify(name)
    for n in ns:
        if ledger.slugify(n["note"]) == s or ledger.slugify(n["title"]) == s or ledger.slugify(n["note"].split("/")[-1]) == s:
            return n
    raise NotFound("no note %r in %s (lpc note search ...)" % (name, sid))


def list_notes(space=None, category=None, limit=50, runs=False, sync=True):
    sid = resolve(space)
    s = try_sync(sid) if sync else None
    root = space_dir(sid)
    idx = notes_index.Index()
    try:
        idx.refresh(sid, root)
        out = {"ok": True, "space": sid, "categories": idx.categories(sid), "runs": idx.count(sid, runs=True),
               "notes": idx.notes(sid, category=category, runs=runs, limit=limit)}
    finally:
        idx.close()
    if s is not None and s.get("offline"):
        out["offline"] = True
    return out


def read_note(target, space=None, sync=True):
    sid, name = split_ref(target, space)
    s = try_sync(sid) if sync else None
    n = find_note(sid, name)
    p = os.path.join(space_dir(sid), *n["path"].split("/"))
    with open(p, encoding="utf-8", errors="replace") as f:
        text = f.read()
    fm, body = notes_index.parse(text)
    out = {"ok": True, "space": sid, "note": n["note"], "ref": "%s:%s" % (sid, n["note"]), "title": n["title"], "category": n["category"],
           "tags": n["tags"], "author": n["author"], "path": p, "mtime": n["mtime"], "frontmatter": fm, "body": body, "text": text,
           "comments": ledger.comments_of(sid, n["note"])}
    if s is not None and s.get("offline"):
        out["offline"] = True
    return out


def new_note(title, body="", space=None, category=None, tags=None, link=None, via=None):
    title = (title or "").strip()
    body = body or ""
    if not title and body.strip():
        title, body = body.strip(), ""
    if not title:
        raise LpError('usage: lpc note new "Title" [--body TEXT | --file F | stdin] [--space S] [--category C]')
    if not body.strip() and (len(title) > 70 or "\n" in title):
        body = title
        first = title.strip().splitlines()[0]
        title = first if len(first) <= 70 else first[:67].rsplit(" ", 1)[0] + "..."
    ledger.no_secrets(title + "\n" + body, "the note")
    sid = resolve(space)
    _need_role(sid, "write")
    if not is_local(sid):
        try_sync(sid)      # first, like edit/comment: a role that changed (read -> write) is recorded before the new note exists,
        #                    so the sync after the write does not set the new note aside as an edit made under the old role
    root = ensure_space(sid)
    name = ledger.slugify(title)
    p = os.path.join(root, name + ".md")
    i = 2
    while os.path.exists(p):
        p = os.path.join(root, "%s-%d.md" % (name, i))
        i += 1
    now = datetime.datetime.now().replace(microsecond=0).isoformat()
    cat = _canon_category(sid, category or "Inbox")
    fm = {"title": title, "category": cat, "tags": tags or "", "author": author(via), "links": link or "", "created": now}
    ledger._write(p, ledger.render(fm, "# %s\n\n%s\n" % (title, body.strip()) if not body.lstrip().startswith("#") else body))
    note = os.path.relpath(p, root)[:-3].replace(os.sep, "/")
    out = {"ok": True, "space": sid, "note": note, "ref": "%s:%s" % (sid, note), "path": p, "title": title, "category": cat}
    return _after_write(sid, "note add: %s" % title, out)


def edit_note(target, space=None, body=None, append=None, title=None, category=None, tags=None, via=None):
    sid, name = split_ref(target, space)
    _need_role(sid, "write")
    if not is_local(sid):
        try_sync(sid)
    n = find_note(sid, name)
    p = os.path.join(space_dir(sid), *n["path"].split("/"))
    with open(p, encoding="utf-8", errors="replace") as f:
        old = f.read()
    if body is None and not append and not title and not category and tags is None:
        return {"ok": True, "space": sid, "note": n["note"], "ref": "%s:%s" % (sid, n["note"]), "path": p, "changed": False}
    fm, cur = notes_index.parse(old)
    had_fm = old.startswith("---")
    if body is not None and body.startswith("---\n") and append is None and title is None and category is None:
        text = body     # the whole file, frontmatter included (the hub editor sends what it showed)
    else:
        if append:
            cur = cur.rstrip() + "\n\n" + append.strip() + "\n"
        elif body is not None:
            cur = body
        if title:
            fm["title"] = title
        if category:
            fm["category"] = _canon_category(sid, category)
        if tags is not None:
            fm["tags"] = tags
        if had_fm or title or category or tags is not None:
            fm["updated"] = datetime.datetime.now().replace(microsecond=0).isoformat()
            text = ledger.render(fm, cur)
        else:
            text = cur
    ledger.no_secrets(text, "the note")
    if text == old:
        return {"ok": True, "space": sid, "note": n["note"], "ref": "%s:%s" % (sid, n["note"]), "path": p, "changed": False}
    ledger._write(p, text)
    out = {"ok": True, "space": sid, "note": n["note"], "ref": "%s:%s" % (sid, n["note"]), "path": p, "changed": True}
    return _after_write(sid, "note edit: %s" % n["note"], out)


def add_comment(target, text, space=None, kind="comment", via=None):
    body = (text or "").strip()
    if len(body) < 3:
        raise LpError('usage: lpc note comment <note> "text" [--kind comment|issue|fix|run]')
    ledger.no_secrets(body, "the comment")
    sid, name = split_ref(target, space)
    _need_role(sid, "comment")
    if not is_local(sid):
        try_sync(sid)
    n = find_note(sid, name)
    kind = kind or "comment"
    env = ledger.env_info() if kind in ("issue", "run", "fix") else {}
    cid = "%s-%s" % (datetime.datetime.now().strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:6])
    fm = {"author": author(via), "kind": kind, "target": n["note"], "created": datetime.datetime.now().replace(microsecond=0).isoformat(),
          "env": json.dumps(env) if env else "", "id": cid}
    p = os.path.join(space_dir(sid), "comments", n["note"].replace("/", "--"), cid + ".md")
    ledger._write(p, ledger.render(fm, body + "\n"))
    out = {"ok": True, "space": sid, "note": n["note"], "ref": "%s:%s" % (sid, n["note"]), "id": cid, "kind": kind}
    return _after_write(sid, "%s on %s" % (kind, n["note"]), out)


def _canon_category(sid, c):
    if not c:
        return c
    k = re.sub(r"[\s_-]+", "-", c.strip().lower())
    idx = notes_index.Index()
    try:
        for x in idx.categories(sid):
            if x["key"] == k:
                return x["name"]
    finally:
        idx.close()
    return c.strip()


# ------------------------------------------------------------------------------------------------ search
def search(query, space=None, limit=20, category=None, runs=False, sync=False):
    """Ranked hits over every space here (or one): {space, note, ref, title, category, file, path, score, snippet}."""
    q = (query or "").strip()
    if not q:
        raise LpError("usage: lpc note search WORDS [--space S] [--limit N]")
    loc = local_spaces()
    if space:
        sids = [resolve(space)]
    else:
        sids = [sid for sid, v in loc.items() if os.path.isdir(v["path"])]
    synced = {}
    if sync:
        for sid in sids:
            s = try_sync(sid)
            if s is not None:
                synced[sid] = "ok" if s.get("ok") else "offline"
    t0 = time.time()
    idx = notes_index.Index()
    try:
        for sid in sids:
            idx.refresh(sid, space_dir(sid))
        if not space:
            idx.drop_others(sids)
        hits = idx.search(q, spaces=sids, limit=limit, category=category, runs=runs)
    finally:
        idx.close()
    for h in hits:
        h["path"] = os.path.join(space_dir(h["space"]), *h["file"].split("/"))
    out = {"ok": True, "query": q, "spaces": sids, "results": hits, "ms": int((time.time() - t0) * 1000)}
    if synced:
        out["sync"] = synced
    return out
