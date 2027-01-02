"""Ledgers: notebooks that people and their agents read, write, dump into and comment on together (LEDGERS-SPEC.md).

  logicpacks ledger ls | new | share | unshare | invites | accept | reject | sync | forget | delete <yours> --yes
  logicpacks note add | edit | read | search | dump | ls | rm     [--ledger L] [--category C]
  logicpacks comment add <note | space/pack@ver> --kind comment|issue|fix|run [--closes ID]
  logicpacks inbox

Ledger refs: `main` (yours), `@ben/acme` or `ben/acme`, `core` (logicpacks/core).
Local copies: ~/.logicpacks/ledgers/<owner>/<slug>/ (a git repo), or the folder the ledger was adopted from (`ledger new main
--path ~/notes`). Notes are markdown with frontmatter; comments are append-only files comments/<note>/<ts>-<id>.md.
Shared ledgers sync through the registry. A ledger made with --local (the default for `main`) never leaves this machine.
No secrets in any ledger: every write is scanned; keep values in the vault and write {{key:NAME}} in the note.
"""
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import uuid

from . import __version__, scan, util
from .util import LpError

CORE = "logicpacks/core"
CHERRY_SHIM = """#!/bin/sh
# "add this to cherry" habit -> your LogicPacks main ledger (logicpacks note ...). Installed by: logicpacks ledger cherry-alias
here="$(cd "$(dirname "$0")" && pwd)"
lpbin="$here/logicpacks"; [ -x "$lpbin" ] || lpbin=logicpacks
cmd="${1:-ls}"; [ $# -gt 0 ] && shift
case "$cmd" in
  add|edit|read|search|dump|ls) exec "$lpbin" note "$cmd" "$@" ;;
  inbox) exec "$lpbin" inbox "$@" ;;
  comment) exec "$lpbin" comment add "$@" ;;
  *) exec "$lpbin" note add "$cmd" "$@" ;;
esac
"""
TEXT_EXT = (".md", ".txt", ".json", ".log", ".yaml", ".yml", ".csv")
SKIP_DIRS = {".git", ".ledger", "node_modules", "__pycache__", ".obsidian", ".trash"}


# ------------------------------------------------------------------------------------------------ basics
DEFAULT_SHARE_ROLE = "read"     # ledger share without --role: read, the least access (pack share invites as read too)


def me():
    h = util.config().get("handle")
    if not h:
        raise LpError("sign in first: logicpacks login (pick a @handle)")
    return h


def _n_notes(n):
    return "1 note" if n == 1 else "%d notes" % n


def ref(name=None):
    """main | core | @owner/slug | owner/slug -> 'owner/slug'."""
    n = (name or "main").strip().lstrip("@").lower()
    if n == "core":
        return CORE
    if "/" not in n:
        return "%s/%s" % (me(), n)
    o, s = n.split("/", 1)
    return "%s/%s" % (o.lstrip("@"), s)


def _cfg():
    return util.config().get("ledgers") or {}


def _save_cfg(d):
    c = util.config()
    c["ledgers"] = d
    util.save_config(c)


def ldir(lid):
    p = (_cfg().get(lid) or {}).get("path")
    return os.path.expanduser(p) if p else util.path("ledgers", *lid.split("/"))


def is_local(lid):
    c = _cfg().get(lid)
    if c is None:   # your main ledger stays on this machine unless you made it with --sync
        return lid.endswith("/main") and lid.split("/")[0] == util.config().get("handle")
    return bool(c.get("local"))


def _state(lid):
    return util.load_json(os.path.join(ldir(lid), ".ledger", "state.json"), {}) or {}


def _save_state(lid, st):
    d = os.path.join(ldir(lid), ".ledger")
    os.makedirs(d, exist_ok=True)
    util.save_json(os.path.join(d, "state.json"), st)


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return s[:60] or "note"


def reg(timeout=None):
    from . import client
    return client.Registry(timeout=timeout) if timeout else client.Registry()


def author():
    """@handle for a person at a terminal; agent:<name>@<handle> for an agent (LP_AGENT, or no terminal)."""
    h = me()
    ag = os.environ.get("LP_AGENT")
    if ag:
        return "agent:%s@%s" % (re.sub(r"[^A-Za-z0-9_.-]", "", ag)[:40] or "agent", h)
    from .verify import has_tty
    if has_tty():
        return "@" + h
    from .appcaller import from_signed_app
    if from_signed_app():   # the person, in the signed LogicPacks app (LP_AS_USER=1, checked against the OS)
        return "@" + h
    if os.environ.get("LP_AS_USER") == "1":
        sys.stderr.write("note: LP_AS_USER=1 is honoured only when lp is started directly by the signed LogicPacks app; "
                         "recorded as an agent\n")
    return "agent:cli@" + h


def env_info():
    return {"os": platform.system().lower(), "arch": platform.machine().lower(), "lp": __version__,
            "python": platform.python_version()}


def no_secrets(text, what):
    bad = scan.find_secrets(text or "")
    if bad:
        raise LpError("refused: %s contains a secret-looking value (%s on line %d). Put the value in the vault "
                      "(logicpacks key add NAME) and write {{key:NAME}} in the note instead." % (what, bad[0]["rule"], bad[0]["line"]))


def frontmatter(text):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text or "", re.S)
    fm = {}
    if m:
        for line in m.group(1).splitlines():
            k, sep, v = line.partition(":")
            if sep and re.match(r"^[A-Za-z_][\w-]*$", k.strip()):
                fm[k.strip()] = v.strip().strip('"').strip("'")
        body = text[m.end():]
    else:
        body = text or ""
    if "title" not in fm:
        h = re.search(r"(?m)^#\s+(.+)$", body)
        if h:
            fm["title"] = h.group(1).strip()
    return fm, body


def _one_line(v):
    """A frontmatter value stays on its line: a newline in a title/category/tags would add keys of its own (a forged
    author: line) or end the frontmatter early ("---")."""
    return re.sub(r"[\r\n\u2028\u2029\x85]+", " ", str(v)).strip()


def render(fm, body):
    lines = ["---"]
    for k in ("title", "category", "tags", "author", "links", "created", "updated"):
        if fm.get(k):
            lines.append("%s: %s" % (k, _one_line(fm[k])))
    for k, v in fm.items():
        if k not in ("title", "category", "tags", "author", "links", "created", "updated") and v not in (None, ""):
            lines.append("%s: %s" % (_one_line(k), _one_line(v)))
    lines.append("---")
    return "\n".join(lines) + "\n" + body.lstrip("\n")


def files(lid):
    """Relative paths of the ledger's text files (notes + comments), skipping .git/.ledger and conflict copies."""
    root = ldir(lid)
    out = []
    for d, dirs, fs in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith("."))
        for f in sorted(fs):
            if f.startswith(".") or not f.lower().endswith(TEXT_EXT):
                continue
            out.append(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/"))
    return out


RUN_RE = re.compile(r"-run-[\d-]+\.md$")   # agent run logs (Cherry: <task>-run-<date>-<time>.md) are Runs, not notes


def notes(lid, runs=False):
    """Notes of a ledger; with runs=True only the agent run logs instead."""
    root = ldir(lid)
    out = []
    for p in files(lid):
        if p.startswith(("comments/", "skills/")) or not p.endswith(".md") or p in ("INDEX.md", "README.md"):
            continue
        if bool(RUN_RE.search(p)) != runs:
            continue
        try:
            with open(os.path.join(root, p), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        fm, body = frontmatter(text)
        out.append({"note": p[:-3], "path": p, "title": fm.get("title") or p[:-3], "category": fm.get("category") or ("Runs" if runs else "General"),
                    "tags": fm.get("tags") or "", "author": fm.get("author") or "", "mtime": os.path.getmtime(os.path.join(root, p)),
                    "_text": text, "_body": body})
    return out


def categories(lid):
    """Merged by case/spacing (How-to = How-To = how to); the most used spelling wins."""
    cats = {}
    for n in notes(lid):
        if n["category"]:
            k = re.sub(r"[\s_-]+", "-", n["category"].strip().lower())
            cats.setdefault(k, {}).setdefault(n["category"], 0)
            cats[k][n["category"]] += 1
    return sorted(({"key": k, "name": max(v.items(), key=lambda x: (x[1], x[0]))[0], "notes": sum(v.values())} for k, v in cats.items()),
                  key=lambda x: -x["notes"])


def canon_category(lid, c):
    if not c:
        return c
    k = re.sub(r"[\s_-]+", "-", c.strip().lower())
    for x in categories(lid):
        if x["key"] == k:
            return x["name"]
    return c.strip()


def _git_commit(lid, msg):
    root = ldir(lid)
    if not os.path.isdir(os.path.join(root, ".git")):
        return
    subprocess.run(["git", "-C", root, "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", root, "-c", "user.name=%s" % me(), "-c", "user.email=%s@users.logicpacks.io" % me(),
                    "commit", "-q", "-m", msg], capture_output=True)


def ensure_local(lid):
    """A ledger we know about: owned or shared with us. Creates the mirror folder for shared ones."""
    root = ldir(lid)
    if not os.path.isdir(root):
        os.makedirs(root, exist_ok=True)
        subprocess.run(["git", "-C", root, "init", "-q"], capture_output=True)
        with open(os.path.join(root, ".gitignore"), "w", encoding="utf-8") as f:
            f.write(".ledger/\n")
    return root


# ------------------------------------------------------------------------------------------------ sync
def sync(lid, quiet=False, timeout=None):
    """Two-way sync with the registry: pull changes since the last sync, then push local changes (base = last synced sha).
    Both sides changed: local stays, the server copy lands next to it as <note>.theirs-<seq>.md. Files with secrets never leave."""
    if is_local(lid):
        return {"ledger": lid, "local": True}
    root = ensure_local(lid)
    st = _state(lid)
    shas = st.get("shas") or {}
    r = reg(timeout)
    got = r.request("GET", "/v1/ledgers/%s/files" % lid, params={"since": st.get("seq") or 0}, auth=_signed())
    aside = _set_aside(lid, root, r, shas, got.get("role"), st.get("role"))
    pulled, conflicts = [], []
    for f in got.get("files") or []:
        p = os.path.join(root, *f["path"].split("/"))
        local = _read(p)
        local_changed = local is not None and sha(local) != shas.get(f["path"])
        if f["deleted"]:
            if local is not None and not local_changed:
                os.remove(p)
            shas.pop(f["path"], None)
            continue
        if local is not None and local_changed and sha(local) != f["sha"]:
            alt = p[:-3] + ".theirs-%d.md" % f["seq"] if p.endswith(".md") else p + ".theirs-%d" % f["seq"]
            _write(alt, f["text"])
            conflicts.append(f["path"])
            shas[f["path"]] = f["sha"]
            continue
        _write(p, f["text"])
        shas[f["path"]] = f["sha"]
        pulled.append(f["path"])
    st["seq"] = max(st.get("seq") or 0, got.get("seq") or 0)
    role = got.get("role")
    pushed, skipped = [], []
    if role in ("owner", "write", "comment"):
        up, dels = [], []
        for rel in files(lid):
            if ".theirs-" in rel or (role == "comment" and not rel.startswith("comments/")):
                continue
            text = _read(os.path.join(root, *rel.split("/")))
            if text is None or sha(text) == shas.get(rel):
                continue
            if scan.find_secrets(text):
                skipped.append(rel)
                continue
            up.append({"path": rel, "text": text, "base": shas.get(rel)})
        if role != "comment":
            present = set(files(lid))
            dels = [{"path": rel, "base": s} for rel, s in shas.items() if rel not in present]
        for i in range(0, len(up) + len(dels), 200):
            chunk = up[i:i + 200]
            dchunk = dels[max(0, i - len(up)):max(0, i + 200 - len(up))] if i + 200 > len(up) else []
            res = r.request("PUT", "/v1/ledgers/%s/files" % lid, {"files": chunk, "delete": dchunk}, auth=True)
            for w in res.get("written") or []:
                if w.get("deleted"):
                    shas.pop(w["path"], None)
                else:
                    shas[w["path"]] = w["sha"]
                pushed.append(w["path"])
            conflicts += [c["path"] for c in res.get("conflicts") or []]
            st["seq"] = max(st["seq"], res.get("seq") or 0)
    st["shas"] = shas
    st["id"] = lid
    if role:
        st["role"] = role
    _save_state(lid, st)
    if pulled or pushed:
        _git_commit(lid, "sync %s: %d in, %d out" % (lid, len(pulled), len(pushed)))
    if pulled:
        _rebuild(lid)
    out = {"ledger": lid, "pulled": pulled, "pushed": pushed, "conflicts": conflicts, "skipped_secrets": skipped, "role": role}
    if aside:
        out["set_aside"] = aside
    if not quiet:
        print("%s: %d in, %d out%s%s" % (lid, len(pulled), len(pushed),
                                         ("; CONFLICTS kept both: " + ", ".join(conflicts)) if conflicts else "",
                                         ("; NOT synced (secret-looking values, move them to the vault): " + ", ".join(skipped)) if skipped else ""))
    return out


def _blocked(rel, role):
    """A local change this role may not send: read sends nothing, comment only comments/."""
    return role == "read" or (role == "comment" and not rel.startswith("comments/"))


def _set_aside(lid, root, r, shas, role, prev):
    """Local edits that may not be sent never stay in the shared copy, and never go out later by surprise
    (r2-packs-ledger-comment-edits-published-on-upgrade, r4-packs-readonly-ledger-edits-win). With read or comment access, a
    changed, new or deleted note goes to .ledger/drafts/ and the shared version comes back. After an upgrade to write, the
    edits made under the old role are set aside the same way instead of being published: copying a draft back is the publish.
    -> [{"path", "draft"}] (draft None: a deleted note that came back)."""
    g = role if role in ("read", "comment") else prev if prev in ("read", "comment") and role in ("owner", "write") else None
    if not g:
        return []
    present = files(lid)
    changed = []
    for rel in present:
        if ".theirs-" in rel or not _blocked(rel, g):
            continue
        text = _read(os.path.join(root, *rel.split("/")))
        if text is not None and sha(text) != shas.get(rel):
            changed.append(rel)
    gone = [rel for rel in shas if rel not in set(present) and _blocked(rel, g)]
    if not changed and not gone:
        return []
    theirs = {f["path"]: f["text"] for f in r.request("GET", "/v1/ledgers/%s/files" % lid, params={"since": 0}, auth=_signed()).get("files") or []
              if not f.get("deleted")}
    out, drafts = [], os.path.join(root, ".ledger", "drafts")
    for rel in changed:
        src = os.path.join(root, *rel.split("/"))
        dst = os.path.join(drafts, *rel.split("/"))
        n = 1
        while os.path.exists(dst):
            n += 1
            dst = os.path.join(drafts, *rel.split("/")) + ".%d" % n
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        if rel in theirs:
            _write(src, theirs[rel])
            shas[rel] = sha(theirs[rel])
        else:
            shas.pop(rel, None)
        out.append({"path": rel, "draft": dst})
    for rel in gone:
        if rel in theirs:
            _write(os.path.join(root, *rel.split("/")), theirs[rel])
            shas[rel] = sha(theirs[rel])
        else:
            shas.pop(rel, None)
        out.append({"path": rel, "draft": None})
    why = ("you have %s access, so local edits are not sent" % g if g == role else
           "they were made while you had %s access, so they were not published now that you have %s" % (g, role))
    sys.stderr.write("%s: %s. Set aside, the shared version is back: %s.%s\n" % (
        lid, why, ", ".join(x["path"] + ("" if x["draft"] else " (deleted here, back now)") for x in out),
        " Your text is kept in %s; copy back what you want to publish%s." % (drafts, "" if g != role else " once you have write access")
        if any(x["draft"] for x in out) else ""))
    return out


def _signed():
    from . import client
    return client.have_identity()


def _read(p):
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def _write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def known():
    """Ledgers to work with: local config + (when online) registry own/shared."""
    out = {lid: {"id": lid, "local": bool(v.get("local")), "path": ldir(lid)} for lid, v in _cfg().items()}
    base = util.path("ledgers")
    if os.path.isdir(base):
        for o in sorted(os.listdir(base)):
            if os.path.isdir(os.path.join(base, o)):
                for sl in sorted(os.listdir(os.path.join(base, o))):
                    lid = "%s/%s" % (o, sl)
                    if os.path.isdir(os.path.join(base, o, sl)) and lid not in out:
                        out[lid] = {"id": lid, "local": is_local(lid), "path": ldir(lid)}
    try:
        r = reg().request("GET", "/v1/ledgers", auth=_signed())
        for grp in ("own", "shared", "public"):
            for lg in r.get(grp) or []:
                out.setdefault(lg["id"], {"id": lg["id"], "local": False, "path": ldir(lg["id"])})
                out[lg["id"]].update(role=lg["role"], title=lg["title"], visibility=lg["visibility"], group=grp, remote_notes=lg["notes"])
    except LpError:
        return out
    mine = util.config().get("handle")
    own_listed = {lg["id"] for lg in r.get("own") or []}
    for lid, v in out.items():
        if not v.get("local") and lid.split("/")[0] == mine and lid not in own_listed and "role" not in v:
            v["not_created"] = True   # a create the registry refused (older lp kept the folder and config entry)
        # a copy of someone else's ledger that the registry no longer lists for us: we were removed (or it was deleted)
        if not v.get("local") and "role" not in v and lid.split("/")[0] != mine and os.path.isdir(v["path"]):
            v["removed"] = True
    return out


NOT_CREATED = "not on the registry (its create was refused); clear it: logicpacks ledger forget %s"
REMOVED = "removed: you no longer have access; local copy only (delete it: logicpacks ledger forget %s)"


def need_role(lid, want="write"):
    """Refuse before writing anything locally when the registry says we may not (shared / core ledgers)."""
    if is_local(lid) or lid.split("/")[0] == util.config().get("handle"):
        return
    try:
        info = reg().request("GET", "/v1/ledgers/" + lid, auth=_signed())
    except LpError as e:
        if " 404 " in str(e) or " 403 " in str(e):
            raise LpError("no access to ledger %s (not shared with you, or removed)" % lid)
        return   # offline: write locally, the registry checks again on sync
    rank = {"read": 1, "comment": 2, "write": 3, "owner": 4}
    if rank.get(info.get("role"), 0) < rank[want]:
        raise LpError("%s access to %s needed; you have %s%s" % (want, lid, info.get("role"),
                                                                 " (you can comment: logicpacks comment add ...)" if info.get("role") == "comment" else ""))


def _rebuild(lid):
    """A notes folder with its own rebuild.sh (the Cherry notes mirror) gets it run after each change, in the background."""
    sh = os.path.join(ldir(lid), "rebuild.sh")
    if os.path.isfile(sh) and os.access(sh, os.X_OK) and not util.IS_WIN and not os.environ.get("LP_NO_REBUILD"):
        try:
            subprocess.Popen([sh], cwd=ldir(lid), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError:
            pass


def _after_write(lid, msg):
    _git_commit(lid, msg)
    _rebuild(lid)
    if not is_local(lid):
        try:
            sync(lid, quiet=True)
        except LpError as e:
            sys.stderr.write("logicpacks: saved locally; sync failed (%s). It syncs next time.\n" % e)


# ------------------------------------------------------------------------------------------------ ledger commands
def _undo_new(lid, had_entry, prev_entry, made_dir):
    """`ledger new` whose registry create failed: drop the config entry and folder this run made."""
    cfg = _cfg()
    if had_entry:
        cfg[lid] = prev_entry
    else:
        cfg.pop(lid, None)
    _save_cfg(cfg)
    if made_dir:
        shutil.rmtree(util.path("ledgers", *lid.split("/")), ignore_errors=True)


def _never_created(lid):
    """A ledger of yours, not local-only, that the registry says does not exist (a create that failed with lp <= 1.0.38).
    Offline or any other answer: False (keep it)."""
    if is_local(lid) or lid.split("/")[0] != util.config().get("handle"):
        return False
    try:
        reg().request("GET", "/v1/ledgers/" + lid, auth=_signed())
        return False
    except LpError as e:
        return " 404 " in str(e) or "no ledger" in str(e)


def cmd_ledger(a):
    act = a.action
    if act in (None, "ls"):
        k = known()
        if a.json:
            print(json.dumps({"ledgers": list(k.values())}, indent=2))
            return 0
        if not k:
            print("no ledgers yet: logicpacks ledger new main --local (or --path ~/your/notes)")
        for lid, v in sorted(k.items()):
            n = len(notes(lid)) if os.path.isdir(ldir(lid)) else v.get("remote_notes", 0)
            print("%-28s %-8s %4d notes  %s" % (lid, v.get("role") or ("local" if v.get("local") else "-"), n,
                                                REMOVED % lid if v.get("removed") else
                                                NOT_CREATED % lid if v.get("not_created") else
                                                "local only" if v.get("local") else (v.get("visibility") or "")))
        return 0
    if act == "new":
        slug = (a.name or "").lower()
        if a.core:
            lid = CORE
        else:
            if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", slug):
                raise LpError("ledger name: a-z 0-9 and -, up to 40 characters (e.g. main, acme)")
            lid = "%s/%s" % (me(), slug)
        local = a.local or (slug == "main" and not a.sync and not a.core)
        cfg = _cfg()
        had_entry, prev_entry = lid in cfg, dict(cfg.get(lid) or {})
        made_dir = not a.path and not os.path.exists(ldir(lid))
        entry = cfg.get(lid) or {}
        if a.path:
            p = os.path.abspath(os.path.expanduser(a.path))
            if not os.path.isdir(p):
                raise LpError("no folder %s" % p)
            entry["path"] = p
        entry["local"] = bool(local)
        cfg[lid] = entry
        _save_cfg(cfg)
        root = ldir(lid)
        if not a.path:
            ensure_local(lid)
        res = {"id": lid, "path": root, "local": bool(local), "notes": len(notes(lid))}
        if not local:
            body = {"slug": lid.split("/")[1], "title": a.title or lid}
            if a.core:
                body.update(owner="logicpacks", visibility="public", allow_comments=True)
            try:
                res["registry"] = reg().post("/v1/ledgers", body)
            except LpError:
                _undo_new(lid, had_entry, prev_entry, made_dir)   # refused or offline: nothing is left behind
                raise
            res["sync"] = sync(lid, quiet=True)
        if a.json:
            print(json.dumps(res, indent=2, default=str))
        else:
            print("ledger %s at %s (%s)%s" % (lid, root, _n_notes(res["notes"]),
                                                     "; local only (never uploaded)" if local else "; synced with the registry"))
        return 0
    if act == "share":
        lid = ref(a.name)
        if is_local(lid):
            raise LpError("%s is local only; it is never uploaded, so it cannot be shared. Make a shared ledger: "
                          "logicpacks ledger new <name>" % lid)
        found = scan.scan_paths([ldir(lid)]) if os.path.isdir(ldir(lid)) else []
        found = [f for f in found if "/.git/" not in f["path"] and "/.ledger/" not in f["path"]]
        if found:
            raise LpError("refused: %s still has secret-looking values; move them to the vault (logicpacks key add NAME) and "
                          "write {{key:NAME}}:\n  %s" % (lid, "\n  ".join("%s:%d %s %s" % (os.path.relpath(f["path"], ldir(lid)), f["line"],
                                                                                      f["rule"], f["masked"]) for f in found[:10])))
        sync(lid, quiet=True)
        to = (a.to or "").lstrip("@").lower()
        if not to:
            raise LpError("usage: logicpacks ledger share <ledger> --to @handle [--role read|comment|write]")
        # the least access unless the owner says more, as pack share (r4-packs-ledger-share-default-write)
        r = reg().post("/v1/invites", {"to": to, "kind": "ledger", "target": lid, "role": a.role or DEFAULT_SHARE_ROLE})
        print(json.dumps(r) if a.json else "Invited @%s to ledger %s (%s). Nothing is shared until they accept." % (to, lid, r.get("role")))
        return 0
    if act == "unshare":
        lid = ref(a.name)
        frm = (a.frm or a.to or "").lstrip("@").lower()
        r = reg().post("/v1/unshare", {"from": frm, "kind": "ledger", "target": lid})
        print(json.dumps(r) if a.json else "Removed @%s from %s (%d pending invite(s) cancelled)." % (frm, lid, r.get("cancelled_invites", 0)))
        return 0
    if act == "invites":
        allin = reg().get("/v1/invites", auth=True).get("incoming") or []
        from . import simple
        simple._cache_count(len(allin), allin)
        inv = [i for i in allin if i["kind"] == "ledger"]
        if a.json:
            print(json.dumps({"incoming": inv, "invites": inv}, indent=2))   # same shape as `logicpacks invites --json`
        elif not inv:
            print("no ledger invites")
        for i in inv if not a.json else []:
            print("%s  @%s invites you to ledger %s (%s)  ->  logicpacks ledger accept %s" % (i["id"], i["sender"], i["target"], i["role"], i["id"]))
        return 0
    if act == "forget":
        lid = ref(a.name)
        if lid.split("/")[0] == me() or lid in _cfg():
            if not _never_created(lid):
                raise LpError("forget only drops a local copy of someone else's ledger; %s is yours" % lid)
            cfg = _cfg()
            own_folder = (cfg.get(lid) or {}).get("path")   # a notes folder you pointed it at (--path) is never deleted
            root = ldir(lid)
            if cfg.pop(lid, None) is not None:
                _save_cfg(cfg)
            if os.path.isdir(root) and not own_folder:
                shutil.rmtree(root)
            print(json.dumps({"forgot": lid}) if a.json else
                  "Forgot %s (the registry never had it)%s." % (lid, "" if own_folder else "; its local folder is deleted"))
            return 0
        if not os.path.isdir(ldir(lid)):
            raise LpError("no local copy of %s" % lid)
        shutil.rmtree(ldir(lid))
        print(json.dumps({"forgot": lid}) if a.json else "Deleted the local copy of %s." % lid)
        return 0
    if act == "delete":
        return _delete_ledger(a)
    if act in ("accept", "reject"):
        if not a.name:
            raise LpError("usage: logicpacks ledger %s <invite id>  (see: logicpacks ledger invites)" % act)
        r = reg().post("/v1/invites/%s/%s" % (a.name, act), {})
        from . import simple
        simple._cache_count(None)      # the "N invites" line before each command: asked again, not shown from the old count
        if act == "accept" and r.get("kind") == "ledger":
            res = sync(r["target"], quiet=True)
            print(json.dumps(dict(r, sync=res)) if a.json else "Joined ledger %s (%s). %s at %s" % (
                r["target"], r["role"], _n_notes(len(notes(r["target"]))), ldir(r["target"])))
        else:
            print(json.dumps(r) if a.json else "Invite %s %sed." % (a.name, act))
        return 0
    if act == "cherry-alias":
        b = util.path("bin")
        os.makedirs(b, exist_ok=True)
        p = os.path.join(b, "cherry")
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(CHERRY_SHIM)
        os.chmod(p, 0o755)
        print("installed %s: `cherry add \"text\"`, `cherry search <words>`, `cherry read <note>`, `cherry dump < file`, `cherry ls` "
              "now go to your main ledger (logicpacks note ...)" % p)
        return 0
    if act == "sync":
        ids = list(known()) if (a.all or not a.name) else [ref(a.name)]
        out = [sync(lid, quiet=a.json) for lid in ids if not is_local(lid)]
        if a.json:
            print(json.dumps({"synced": out}, indent=2))
        return 0
    raise LpError("ledger: ls | new | share | unshare | invites | accept | reject | sync | forget | delete")


def _delete_ledger(a):
    """Your own ledger, for good: off the registry (notes, members, pending invites) and its copy here. A folder that was adopted
    with --path is the person's own notes folder: it is only unlinked, never deleted."""
    if not a.name:
        raise LpError("usage: logicpacks ledger delete <ledger> --yes")
    lid = ref(a.name)
    if lid.split("/")[0] != me():
        raise LpError("only the owner deletes a ledger; %s is someone else's (drop your copy: logicpacks ledger forget %s)" % (lid, lid))
    if not getattr(a, "yes", False):
        raise LpError("this deletes %s and all its notes%s. Run again with --yes" % (lid, "" if is_local(lid) else " for everyone it is shared with"), code=2)
    out = {"deleted": lid, "registry": False, "local_copy": None}
    if not is_local(lid):
        try:
            reg().request("DELETE", "/v1/ledgers/" + lid, auth=True)
            out["registry"] = True
        except LpError as e:
            if "404" not in str(e):   # already gone there: still tidy up here
                raise
    cfg = _cfg()
    root, adopted = ldir(lid), bool((cfg.get(lid) or {}).get("path"))
    mine = os.path.realpath(util.path("ledgers"))
    if os.path.isdir(root) and not adopted and os.path.realpath(root).startswith(mine + os.sep):
        shutil.rmtree(root)
        out["local_copy"] = "deleted"
    elif os.path.isdir(root):
        out["local_copy"] = "kept (your own folder): " + root
    if lid in cfg:
        cfg.pop(lid)
        _save_cfg(cfg)
    if a.json:
        print(json.dumps(out))
    else:
        print("Deleted ledger %s%s.%s" % (lid, " from the registry" if out["registry"] else "",
                                         (" Local folder %s" % out["local_copy"]) if out["local_copy"] and out["local_copy"] != "deleted" else ""))
    return 0


# ------------------------------------------------------------------------------------------------ notes
def find_note(lid, name):
    name = (name or "").strip()
    ns = notes(lid)
    for key in ("note", "title"):
        for n in ns:
            if n[key].lower() == name.lower() or n[key].lower() == name.lower().rstrip(".md"):
                return n
    s = slugify(name)
    for n in ns:
        if slugify(n["note"]) == s or slugify(n["title"]) == s:
            return n
    raise LpError("no note %r in %s (logicpacks note search ...)" % (name, lid))


def comments_of(lid, target):
    d = os.path.join(ldir(lid), "comments", target.replace("/", "--"))
    out = []
    if os.path.isdir(d):
        for f in sorted(os.listdir(d)):
            text = _read(os.path.join(d, f))
            if text is None:
                continue
            fm, body = frontmatter(text)
            out.append(dict(fm, body=body.strip(), file=f))
    return out


def _stdin(wait):
    """Piped-in text. Never blocks on a stdin nobody writes to (agents often have an open, empty one)."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        if os.name != "nt":
            import select
            r, _, _ = select.select([sys.stdin], [], [], wait)
            if not r:
                return ""
        return sys.stdin.read()
    except (OSError, ValueError):
        return ""


def _body_arg(a, wait=0.3):
    if getattr(a, "body", None) is not None:
        return a.body
    if getattr(a, "file", None):
        with open(os.path.expanduser(a.file), encoding="utf-8", errors="replace") as f:
            return f.read()
    return _stdin(wait)


def cmd_note(a):
    act = a.action
    lid = ref(a.ledger)
    if act in (None, "ls"):
        if not is_local(lid) and not os.path.isdir(ldir(lid)):
            sync(lid, quiet=True)
        ns = notes(lid, runs=a.runs)
        if a.category:
            k = re.sub(r"[\s_-]+", "-", a.category.strip().lower())
            ns = [n for n in ns if re.sub(r"[\s_-]+", "-", n["category"].strip().lower()) == k]
        ns.sort(key=lambda n: -n["mtime"])
        if a.json:
            print(json.dumps({"ledger": lid, "categories": categories(lid), "runs": len(notes(lid, runs=True)),
                              "notes": [{k: v for k, v in n.items() if not k.startswith("_")} for n in ns[:a.limit]]}, indent=2))
            return 0
        for n in ns[:a.limit]:
            print("%-40s %-16s %s" % (n["note"][:40], n["category"][:16], n["title"][:60]))
        return 0
    if act == "search":
        q = " ".join(a.args)
        words = [w for w in re.findall(r"[a-z0-9]+", q.lower()) if len(w) > 1]
        kn = known()
        lids = [lid] if a.ledger else [l for l in kn if os.path.isdir(ldir(l))]
        hits = []
        for l in lids:
            gone = bool((kn.get(l) or {}).get("removed"))
            for n in notes(l, runs=a.runs):
                hay_t = (n["title"] + " " + n["note"]).lower()
                hay_m = (n["tags"] + " " + n["category"]).lower()
                hay_b = n["_body"].lower()
                sc = sum(5 * (w in hay_t) + 3 * (w in hay_m) + min(hay_b.count(w), 5) for w in words)
                if sc and (not a.category or n["category"].lower() == a.category.lower()):
                    i = max(0, min([hay_b.find(w) for w in words if w in hay_b] or [0]) - 60)
                    hits.append({"ledger": l, "note": n["note"], "title": n["title"], "category": n["category"], "score": sc,
                                 "snippet": re.sub(r"\s+", " ", n["_body"][i:i + 200]).strip()})
                    if gone:
                        hits[-1]["removed"] = True
        hits.sort(key=lambda h: -h["score"])
        hits = hits[:a.limit]
        if a.json:
            print(json.dumps({"query": q, "results": hits}, indent=2))
            return 0
        if not hits:
            print("no notes match %r" % q)
        for h in hits:
            print("%s:%s  %s%s\n    %s" % (h["ledger"], h["note"], h["title"],
                                           "  [removed: local copy only]" if h.get("removed") else "", h["snippet"][:160]))
        return 0
    if act == "read":
        what = " ".join(a.args)
        if ":" in what and "/" in what.split(":", 1)[0]:     # 'owner/slug:note', as note add and note search print it
            lname, what = what.split(":", 1)
            lid = ref(lname)
        if not is_local(lid):
            try:
                sync(lid, quiet=True)
            except LpError as e:
                if (" 404 " in str(e) or " 403 " in str(e)) and lid.split("/")[0] != me():
                    sys.stderr.write("lp: " + REMOVED % lid + "\n")
        n = find_note(lid, what)
        cs = comments_of(lid, n["note"])
        if a.json:
            print(json.dumps({"ledger": lid, "note": n["note"], "title": n["title"], "category": n["category"], "text": n["_text"],
                              "comments": cs}, indent=2))
            return 0
        print(n["_text"].rstrip())
        for c in cs:
            print("\n-- %s %s (%s)%s\n%s" % (c.get("kind", "comment"), c.get("author", ""), c.get("created", ""),
                                            (" env " + c["env"]) if c.get("env") else "", c["body"]))
        return 0
    if act == "add":
        title = " ".join(a.args).strip()
        body = _body_arg(a)
        if not title and body.strip():
            title, body = body.strip(), ""
        if not title:
            raise LpError('usage: logicpacks note add "text" (or "Title" --body TEXT | --file F | stdin) [--ledger L] [--category C]')
        if not body.strip() and (len(title) > 70 or "\n" in title):
            # one blob of text: the first line (shortened) is the title, all of it is the body
            body = title
            first = title.strip().splitlines()[0]
            title = first if len(first) <= 70 else first[:67].rsplit(" ", 1)[0] + "..."
        if not a.category:
            a.category = "Inbox"   # quick adds land in the inbox; an agent tidies them into categories later
        no_secrets(title + "\n" + body, "the note")
        need_role(lid, "write")
        root = ensure_local(lid) if not os.path.isdir(ldir(lid)) else ldir(lid)
        name = slugify(title)
        p = os.path.join(root, name + ".md")
        i = 2
        while os.path.exists(p):
            p = os.path.join(root, "%s-%d.md" % (name, i))
            i += 1
        now = datetime.datetime.now().replace(microsecond=0).isoformat()
        fm = {"title": title, "category": canon_category(lid, a.category) or "", "tags": a.tags or "", "author": author(),
              "links": a.link or "", "created": now}
        _write(p, render(fm, "# %s\n\n%s\n" % (title, body.strip()) if not body.lstrip().startswith("#") else body))
        _after_write(lid, "note add: %s" % title)
        out = {"ledger": lid, "note": os.path.relpath(p, root)[:-3], "path": p}
        print(json.dumps(out) if a.json else "Added %s:%s" % (lid, out["note"]))
        return 0
    if act == "edit":
        need_role(lid, "write")
        n = find_note(lid, " ".join(a.args))
        p = os.path.join(ldir(lid), n["path"])
        fm, body = frontmatter(n["_text"])
        new = _body_arg(a)
        if a.append:
            body = body.rstrip() + "\n\n" + a.append.strip() + "\n"
        elif new:
            body = new
        elif sys.stdin.isatty() and not a.title and not a.category:
            subprocess.call([os.environ.get("EDITOR", "vi"), p])
            text = _read(p) or ""
            no_secrets(text, "the note")
            _after_write(lid, "note edit: %s" % n["note"])
            return 0
        if a.title:
            fm["title"] = a.title
        if a.category:
            fm["category"] = canon_category(lid, a.category)
        fm["updated"] = datetime.datetime.now().replace(microsecond=0).isoformat()
        text = render(fm, body) if n["_text"].startswith("---") else body
        no_secrets(text, "the note")
        _write(p, text)
        _after_write(lid, "note edit: %s" % n["note"])
        print(json.dumps({"ledger": lid, "note": n["note"]}) if a.json else "Updated %s:%s" % (lid, n["note"]))
        return 0
    if act == "dump":
        text = " ".join(a.args) if a.args else _body_arg(a, wait=30)
        if not text.strip():
            raise LpError("usage: logicpacks note dump <text> (or --file F, or pipe it in)")
        no_secrets(text, "the dump")
        need_role(lid, "write")
        root = ensure_local(lid) if not os.path.isdir(ldir(lid)) else ldir(lid)
        day = datetime.date.today().isoformat()
        p = os.path.join(root, "inbox-%s.md" % day)
        cur = _read(p)
        if cur is None:
            cur = render({"title": "Inbox %s" % day, "category": canon_category(lid, "Inbox"), "tags": "dump", "author": author()},
                         "# Inbox %s\n\nRaw dumps to tidy into notes.\n" % day)
        stamp = datetime.datetime.now().strftime("%H:%M")
        block = text.strip()
        if "\n" in block or len(block) > 300:
            block = "```\n%s\n```" % block[:200000]
        _write(p, cur.rstrip() + "\n\n## %s %s\n\n%s\n" % (stamp, author(), block))
        _after_write(lid, "dump into inbox")
        print(json.dumps({"ledger": lid, "note": "inbox-%s" % day}) if a.json else "Dumped into %s:inbox-%s" % (lid, day))
        return 0
    if act == "rm":
        need_role(lid, "write")
        if not is_local(lid):
            sync(lid, quiet=True)      # the newest copy first, so the delete goes against what the registry has
        n = find_note(lid, " ".join(a.args))
        os.remove(os.path.join(ldir(lid), n["path"]))
        _after_write(lid, "note rm: %s" % n["note"])     # a shared ledger: the sync sends the delete
        print(json.dumps({"ledger": lid, "deleted": n["note"]}) if a.json else "Deleted %s:%s" % (lid, n["note"]))
        return 0
    raise LpError("note: add | edit | read | search | dump | ls | rm")


# ------------------------------------------------------------------------------------------------ comments
def _is_pack_ref(t):
    return "@" in t or (t.count("/") == 1 and ":" not in t and not os.path.exists(t))


def cmd_comment(a):
    act = a.action
    if act == "add":
        target, body = a.target, a.body if a.body is not None else " ".join(a.text or [])
        if not body:
            body = _stdin(0.3)
        body = (body or "").strip()
        if len(body) < 3:
            raise LpError('usage: logicpacks comment add <note | space/pack@ver> "text" --kind comment|issue|fix|run')
        no_secrets(body, "the comment")
        kind = a.kind or "comment"
        env = env_info() if kind in ("issue", "run", "fix") else {}
        refs = [x for x in (a.ref or [])] + (["run:" + a.run] if a.run else [])
        if ":" in target and "/" in target.split(":", 1)[0] or (a.ledger and not _is_pack_ref(target)) or not _is_pack_ref(target):
            # ---- comment on a note
            if ":" in target and "/" in target.split(":", 1)[0]:
                lname, note = target.split(":", 1)
                lid = ref(lname)
            else:
                lid, note = ref(a.ledger), target
            need_role(lid, "comment")
            if not is_local(lid):
                sync(lid, quiet=True)
            n = find_note(lid, note)
            cid = "%s-%s" % (datetime.datetime.now().strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:6])
            fm = {"author": author(), "kind": kind, "target": n["note"], "created": datetime.datetime.now().replace(microsecond=0).isoformat(),
                  "env": json.dumps(env) if env else "", "refs": json.dumps(refs) if refs else "", "id": cid}
            p = os.path.join(ldir(lid), "comments", n["note"].replace("/", "--"), cid + ".md")
            _write(p, render(fm, body + "\n"))
            _after_write(lid, "%s on %s" % (kind, n["note"]))
            out = {"ledger": lid, "note": n["note"], "id": cid, "kind": kind}
            print(json.dumps(out) if a.json else "%s added on %s:%s (%s)" % (kind, lid, n["note"], cid))
            return 0
        # ---- comment on a pack
        pref, _, ver = target.partition("@")
        sid, pk = pref.split("/", 1)
        closes = a.closes or []
        r = reg().post("/v1/packs/%s/%s/comments" % (sid, pk), {"kind": kind, "body": body, "version": ver, "env": env, "refs": refs,
                                                                "closes": closes, "agent": os.environ.get("LP_AGENT") or ""})
        out = dict(r)
        if kind == "fix":
            out["release"] = release_fix(sid, pk, [r["id"]], body, closes)
        if a.json:
            print(json.dumps(out, indent=2))
        else:
            line = "%s %s on %s/%s" % (kind, r["id"], sid, pk)
            rel = out.get("release") or {}
            if rel.get("version"):
                line += "; pushed %s/%s v%s with changelog line '%s'" % (sid, pk, rel["version"], rel["line"])
            elif kind == "fix":
                line += "; pending: it goes into the changelog of the next `logicpacks push` of this pack"
            print(line)
        return 0
    if act in ("ls", None):
        target = a.target
        if _is_pack_ref(target) and ":" not in target:
            sid, pk = target.split("@")[0].split("/", 1)
            r = reg().get("/v1/packs/%s/%s/comments" % (sid, pk), auth=_signed())
            if a.json:
                print(json.dumps(r, indent=2))
                return 0
            for c in r["comments"]:
                st = (" [%s]" % c["status"]) if c["kind"] == "issue" else ((" [released %s]" % c["released_in"]) if c["released_in"] else "")
                print("%s %-6s @%s%s%s: %s" % (c["id"], c["kind"], c["author"], (" (" + c["agent"] + ")") if c["agent"] else "", st,
                                               c["body"].splitlines()[0][:120]))
            return 0
        lname, note = target.split(":", 1) if ":" in target else (a.ledger, target)
        lid = ref(lname)
        if not is_local(lid):   # like note read: members' new comments are on the registry, not in the local copy yet
            try:
                sync(lid, quiet=True, timeout=8)
            except LpError as e:
                sys.stderr.write("lp: showing the local copy (sync failed: %s)\n" % str(e)[:160])
        n = find_note(lid, note)
        cs = comments_of(lid, n["note"])
        print(json.dumps({"ledger": lid, "note": n["note"], "comments": cs}, indent=2) if a.json else
              "\n".join("%s %s %s: %s" % (c.get("id", ""), c.get("kind", ""), c.get("author", ""), c["body"].splitlines()[0][:120] if c["body"] else "")
                        for c in cs) or "no comments")
        return 0
    raise LpError("comment: add | ls")


def pending_fixes(sid, pk):
    try:
        r = reg().get("/v1/packs/%s/%s/comments" % (sid, pk), auth=True)
    except LpError:
        return []
    return [c for c in r.get("comments") or [] if c["kind"] == "fix" and not c["released_in"] and c["author"] == me()]


def release_fix(sid, pk, ids, body, closes):
    """A fix on our own pack: push the local changes now (version bump + changelog line), then mark the fix released.
    Nothing changed locally yet: the fix stays pending and the next push picks it up."""
    from . import simple
    if sid != simple.default_space_id() and not os.path.isdir(simple._space_dir_for(sid)):
        return {"pending": True}
    pdir = os.path.join(simple._space_dir_for(sid), pk)
    if not os.path.isdir(pdir):
        return {"pending": True, "why": "no local copy of %s/%s" % (sid, pk)}
    st = simple._state(simple._space_dir_for(sid)).get(pk) or {}
    if simple.files_hash(pdir) == st.get("hash"):
        return {"pending": True, "why": "no local changes yet"}
    res = simple.push(pdir, space=sid, quiet=True)   # push collects pending fixes (this one included) into the changelog
    return {"version": res.get("version"), "line": res.get("fix_line") or "", "checks": (res.get("checks") or {}).get("ok")}


def fix_lines(sid, pk):
    """For push: changelog lines from our pending fixes of this pack, and their ids."""
    fx = pending_fixes(sid, pk)
    lines = []
    for f in fx:
        closes = json.loads(f.get("closes") or "[]") if isinstance(f.get("closes"), str) else (f.get("closes") or [])
        lines.append("fix: %s%s" % (f["body"].splitlines()[0][:160], (" (closes %s)" % ", ".join(closes)) if closes else ""))
    return lines, [f["id"] for f in fx]


# ------------------------------------------------------------------------------------------------ inbox
def cmd_inbox(a):
    r = reg().request("GET", "/v1/inbox", params={"all": "1" if a.all else None}, auth=True)
    if a.read:
        reg().post("/v1/inbox/read", {"all": True})
    if a.json:
        print(json.dumps(r, indent=2))
        return 0
    items = r.get("notifications") or []
    if not items and not r.get("invites"):
        print("inbox empty")
    for i in r.get("invites") or []:
        print("invite  @%s: %s %s (%s)  ->  logicpacks %s accept %s" % (i["sender"], i["kind"], i["target"], i["role"],
                                                                      "ledger" if i["kind"] == "ledger" else "invite", i["id"]))
    for n in items:
        when = datetime.datetime.fromtimestamp(n["created"]).strftime("%m-%d %H:%M")
        print("%s %s %-6s @%s %s%s" % (when, " " if n["read"] else "*", n["kind"], n["actor"], n["text"],
                                       ("  [%s]" % (n["ledger"] + ":" + n["ref"] if n["ledger"] else n["ref"])) if n["ref"] else ""))
    return 0


def add_parsers(sub):
    x = sub.add_parser("ledger", help="ledgers: shared notebooks for people and their agents (ls | new | share | unshare | invites | "
                                      "accept | reject | sync | forget | delete)")
    x.add_argument("action", nargs="?", choices=["ls", "new", "share", "unshare", "invites", "accept", "reject", "sync", "cherry-alias", "forget",
                                                 "delete"])
    x.add_argument("name", nargs="?", help="ledger (main | core | @owner/slug) or invite id")
    x.add_argument("--to", help="share: @handle")
    x.add_argument("--from", dest="frm", help="unshare: @handle")
    x.add_argument("--role", choices=["read", "comment", "write"], help="share: what they (and their agents) may do (default read)")
    x.add_argument("--title")
    x.add_argument("--path", help="new: adopt an existing notes folder as this ledger's local copy")
    x.add_argument("--local", action="store_true", help="new: never upload (the default for main)")
    x.add_argument("--sync", action="store_true", help="new main: sync it through the registry too")
    x.add_argument("--core", action="store_true", help="new: create the public core ledger logicpacks/core (admins)")
    x.add_argument("--all", action="store_true")
    x.add_argument("--yes", action="store_true", help="delete: yes, delete this ledger of yours and its notes")
    x.add_argument("--json", action="store_true")
    for act in x._actions:       # cherry-alias still works, but the public help does not list a personal helper
        if act.dest == "action" and act.choices:
            act.metavar = "{%s}" % ",".join(c for c in act.choices if c != "cherry-alias")
    x.set_defaults(fn=cmd_ledger)
    x = sub.add_parser("note", help="notes in a ledger: add | edit | read | search | dump | ls | rm")
    x.add_argument("action", nargs="?", choices=["add", "edit", "read", "search", "dump", "ls", "rm"])
    x.add_argument("args", nargs="*", help="title, note name, query or dump text")
    x.add_argument("--ledger", help="main (default) | core | @owner/slug")
    x.add_argument("--category")
    x.add_argument("--tags")
    x.add_argument("--link", help="pack or space this note is about (space/pack)")
    x.add_argument("--body")
    x.add_argument("--file")
    x.add_argument("--append", help="edit: add this text at the end")
    x.add_argument("--title", help="edit: new title")
    x.add_argument("--limit", type=int, default=30)
    x.add_argument("--runs", action="store_true", help="ls/search: agent run logs (*-run-<n>.md) instead of notes")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_note)
    x = sub.add_parser("comment", help="comment on a note or a pack: comment add <note | space/pack@ver> \"text\" --kind ...")
    x.add_argument("action", choices=["add", "ls"])
    x.add_argument("target", help="note (with --ledger), owner/slug:note, or space/pack[@version]")
    x.add_argument("text", nargs="*")
    x.add_argument("--body")
    x.add_argument("--kind", choices=["comment", "issue", "fix", "run"])
    x.add_argument("--closes", action="append", help="fix: the issue id it closes")
    x.add_argument("--ref", action="append", help="pack@version, run id or link this is about")
    x.add_argument("--run", help="run id")
    x.add_argument("--ledger")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_comment)
    x = sub.add_parser("inbox", help="new comments, issues, fixes and invites for you")
    x.add_argument("--all", action="store_true", help="include read ones")
    x.add_argument("--read", action="store_true", help="mark everything read")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_inbox)


# ------------------------------------------------------------------------------------------------ MCP tool definitions
# Shared by the local server (`lp mcp`) and the remote one (mcp.logicpacks.io). Ledger refs: main | core | @owner/slug.
_S = {"type": "string"}
_LED = dict(_S, description="ledger: main (default, yours) | core | @owner/slug (shared)")
_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_WR = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
LEDGER_TOOLS = [
    {"name": "ledger_list", "annotations": dict(_RO, title="List ledgers"),
     "description": "The user's ledgers (notebooks shared by people and their agents): their own (main), ones shared with them, and "
                    "the public core ledger, with role and note counts. Read-only.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "note_search", "annotations": dict(_RO, title="Search notes"),
     "description": "Search the user's notes across their ledgers (or one ledger) in plain words: 'what do my notes say about X'. "
                    "Returns ledger, note name, title, category and a snippet. Read-only. Use before answering from memory.",
     "inputSchema": {"type": "object", "properties": {"query": _S, "ledger": _LED, "category": _S}, "required": ["query"]}},
    {"name": "note_read", "annotations": dict(_RO, title="Read note"),
     "description": "Read one note (markdown) with its comment thread. Read-only.",
     "inputSchema": {"type": "object", "properties": {"note": dict(_S, description="note name or title (from note_search)"),
                                                      "ledger": _LED}, "required": ["note"]}},
    {"name": "note_add", "annotations": dict(_WR, title="Add note"),
     "description": "Add a note to a ledger ('add this to my ledger'). Text only, never secrets: key values are refused; write "
                    "{{key:NAME}} instead. Without a category it lands in Inbox. Default ledger: the user's main.",
     "inputSchema": {"type": "object", "properties": {"title": _S, "body": dict(_S, description="markdown"), "ledger": _LED,
                                                      "category": _S, "tags": dict(_S, description="comma separated")},
                     "required": ["title"]}},
    {"name": "note_dump", "annotations": dict(_WR, title="Dump into inbox"),
     "description": "Quick append of raw text, a log or command output into the ledger's inbox note for today, to tidy into notes "
                    "later. Secrets are refused.",
     "inputSchema": {"type": "object", "properties": {"text": _S, "ledger": _LED}, "required": ["text"]}},
    {"name": "comment_add", "annotations": dict(_WR, title="Comment"),
     "description": "Comment on a note or a pack. kind: comment | issue (something is broken; env info is attached) | fix (on your "
                    "own pack: closes issues and goes into its next version's changelog) | run (a run result). Targets: a note name "
                    "(with ledger) or a pack ref space/pack@version. 'Leave a note for @ben's agent that ...' = comment on a "
                    "note in a ledger shared with them.",
     "inputSchema": {"type": "object", "properties": {"target": _S, "text": _S, "kind": {"type": "string", "enum": ["comment", "issue", "fix", "run"]},
                                                      "ledger": _LED, "closes": dict(_S, description="fix: issue id it closes")},
                     "required": ["target", "text"]}},
    {"name": "inbox", "annotations": dict(_RO, title="Inbox"),
     "description": "New comments, issues, fixes, notes and invites for the user ('any new comments for me?'). Read-only.",
     "inputSchema": {"type": "object", "properties": {"all": {"type": "boolean", "description": "include ones already read"}}}},
    {"name": "ledger_share", "annotations": dict(_WR, title="Share ledger"),
     "description": "INVITES @someone (and their agents) to one of the user's ledgers with read | comment | write access (default read). Nothing is "
                    "shared until they accept. Refused while the ledger holds secret-looking values. Confirm with the user first.",
     "inputSchema": {"type": "object", "properties": {"ledger": _LED, "user": _S, "role": {"type": "string", "enum": ["read", "comment", "write"]}},
                     "required": ["ledger", "user"]}},
]
