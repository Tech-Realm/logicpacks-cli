"""GPU-ACCESS.md + .lpc/gpu.json in the folder. Owner: M17-note. Never a secret: the ssh KEY PATH only.

GPU-ACCESS.md is for a person (and an agent that reads markdown); .lpc/gpu.json is the stable, versioned form for agents and
`lpc gpu sync`. Both are written atomically (temp file + rename, 0600) and never leave this computer: SYNC_IGNORES lists them
for filesel's default ignores, and a folder that has its own .lpcignore gets them appended there.

gpu.json schema (v 1; new keys may be added, none is renamed or removed while v is 1):
  v                 1
  kind              "lpc-gpu"
  id                rental id (gpu-<hex>)
  state             "running" | "stopped"
  mode              "terminal" | "sync" | "note" | "move"
  provider, gpu     strings
  price_per_hour    dollars per hour (number)
  started           epoch seconds (UTC) the box was ready (else billed / created)
  deadline          epoch seconds: it stops at the latest then
  idle_stop_minutes minutes idle before it stops itself, or null (off)
  ended, cost_usd   null while running; set by mark_stopped
  started_utc, deadline_utc, ended_utc   the same times as ISO 8601 (Z)
  host, port, user  the box's ssh address (kept after the stop for the record; ssh is what says it can be used)
  ssh               the full ssh command line while running, null once stopped
  ssh_key_path      path of the private key on THIS computer (the key itself is never written anywhere)
  remote_dir        the folder on the box (~/<folder name> unless given)
  sync              SyncLoop.status() (scalars only) or null
  stop              "lpc gpu stop ID"
  sync_cmd          {"push": "lpc gpu sync ID --push", "pull": "lpc gpu sync ID --pull", "both": "lpc gpu sync ID"}
  terminal          "lpc gpu ssh ID"
  note              "GPU-ACCESS.md"
  updated           epoch seconds of the last write
read() adds "root" (the folder it was found in); it is never written.
Any string that the no-secrets scanner (lp.scan) flags is dropped (null) before it is written, so a provider that put a token
into the connection info cannot leak it into the folder.
"""
import datetime
import json
import os
import re
import shlex
import stat
import subprocess
import tempfile

from ... import scan, util

NOTE = "GPU-ACCESS.md"
STATE = ".lpc/gpu.json"
VERSION = 1
KIND = "lpc-gpu"
SYNC_IGNORES = (NOTE, ".lpc/")           # for filesel's default ignores (and .lpcignore when the folder has one)

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-:]{0,252}$")       # DNS name, IPv4 or IPv6 (no brackets, no '@', no spaces)
_USER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,31}$")


# ------------------------------------------------------------------ cleaning
def _safe_str(v, limit=400):
    if v is None:
        return None
    s = str(v)
    if not s or len(s) > limit or "\n" in s or "\r" in s or "\x00" in s or scan.contains_secret(s):
        return None
    return s


def _safe_num(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return int(f) if isinstance(v, int) else f


def _safe_tree(v, depth=0):
    """JSON scalars / lists / dicts (3 levels), every string through the scanner; anything else dropped."""
    if depth > 3:
        return None
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return _safe_num(v)
    if isinstance(v, str):
        return _safe_str(v)
    if isinstance(v, (list, tuple)):
        return [x for x in (_safe_tree(i, depth + 1) for i in list(v)[:50]) if x is not None]
    if isinstance(v, dict):
        out = {}
        for k, x in list(v.items())[:50]:
            k = _safe_str(k, 64)
            if k is None:
                continue
            x = _safe_tree(x, depth + 1)
            if x is not None:
                out[k] = x
        return out
    return None


def _match(rx, v):
    s = _safe_str(v, 253)
    return s if s and rx.match(s) else None


def _iso(ts):
    if ts is None:
        return None
    try:
        return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _scrub(info):
    """Last gate on a whole info dict (also what read() returns): every string field the scanner flags becomes null."""
    return {k: _safe_tree(v) if not isinstance(v, str) else _safe_str(v, 2000) for k, v in info.items()}


# ------------------------------------------------------------------ building
def _conn(rec):
    c = rec.get("conn") if isinstance(rec.get("conn"), dict) else {}
    host = _match(_HOST, c.get("host"))
    user = _match(_USER, c.get("user") or "root")
    port = _safe_num(c.get("port"))
    port = int(port) if port and 0 < port < 65536 and port == int(port) else None
    return host, port, user


def _ssh(rid, host, port, user):
    """(command line, key path) from keys.opts on the cleaned address only (so nothing else from conn reaches it)."""
    from .. import keys
    conn = {"host": host, "user": user}
    if port:
        conn["port"] = port
    o = keys.opts(conn, rid)
    key = o[o.index("-i") + 1] if "-i" in o else None
    argv = ["ssh"] + o
    line = subprocess.list2cmdline(argv) if os.name == "nt" else " ".join(shlex.quote(x) for x in argv)
    return line, key


def info_from(rec, mode, remote_dir=None, sync=None):
    """dict for gpu.json: id, provider, gpu, price_per_hour, started, deadline, idle_stop_minutes, ssh (command), ssh_key_path,
    host, port, user, remote_dir, mode, sync (SyncLoop.status() or None), stop ("lpc gpu stop ID"), sync_cmd, state.
    Whitelisted fields only; every string goes through the no-secrets scanner and is dropped (None) if it flags."""
    rid = _match(_ID, rec.get("id"))
    if not rid:
        raise ValueError("rental record without a usable id")
    stopped = rec.get("state") in ("destroyed", "stopped")
    host, port, user = _conn(rec)
    ssh = key = None
    if host and not stopped:
        ssh, key = _ssh(rid, host, port, user)
    elif host:
        from .. import keys
        key = os.path.join(keys.ssh_dir(), "id_ed25519")
    started = _safe_num(rec.get("ready_at") or rec.get("billing_start") or rec.get("created"))
    deadline = _safe_num(rec.get("deadline"))
    ended = _safe_num(rec.get("ended")) if stopped else None
    cost = None
    if stopped:
        from ...machine import store
        cost = round(store.cost_of(rec), 4)
    info = {
        "v": VERSION, "kind": KIND, "id": rid, "state": "stopped" if stopped else "running",
        "mode": _safe_str(mode, 16), "provider": _safe_str(rec.get("provider"), 64), "gpu": _safe_str(rec.get("gpu"), 80),
        "price_per_hour": _safe_num(rec.get("dph")), "started": started, "deadline": deadline,
        "idle_stop_minutes": _safe_num(rec.get("idle_stop_minutes")) or None, "ended": ended, "cost_usd": cost,
        "started_utc": _iso(started), "deadline_utc": _iso(deadline), "ended_utc": _iso(ended),
        "host": host, "port": port, "user": user, "ssh": ssh, "ssh_key_path": key,
        "remote_dir": _safe_str(remote_dir, 256), "sync": _safe_tree(sync) if sync is not None else None,
        "stop": "lpc gpu stop %s" % rid, "terminal": "lpc gpu ssh %s" % rid,
        "sync_cmd": {"push": "lpc gpu sync %s --push" % rid, "pull": "lpc gpu sync %s --pull" % rid, "both": "lpc gpu sync %s" % rid},
        "note": NOTE,
    }
    return _scrub(info)


# ------------------------------------------------------------------ rendering
def _cell(v, fmt="%s"):
    if v is None or v == "":
        return "-"
    return (fmt % v).replace("|", "\\|")


def _when(ts):
    if not ts:
        return "-"
    try:
        local = datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return "-"
    return "%s (%s)" % (local, _iso(ts))


def _money(v):
    return "-" if v is None else "$%.2f" % v if v >= 0.1 else "$%.3f" % v


def render(info):
    rid = info["id"]
    gpu = info.get("gpu") or "GPU"
    running = info.get("state") == "running"
    if running:
        status = "**Running** since %s. It costs money until it stops." % _when(info.get("started"))
    else:
        status = "**Stopped** at %s. Final cost: %s." % (_when(info.get("ended")), _money(info.get("cost_usd")))
    idle = info.get("idle_stop_minutes")
    rows = [("GPU", _cell(gpu)), ("Provider", _cell(info.get("provider"))),
            ("Price/hr", _cell(_money(info.get("price_per_hour")))), ("Started", _cell(_when(info.get("started")))),
            ("Idle stop", _cell("after %d min idle" % idle if idle else "off")),
            ("Stops at the latest", _cell(_when(info.get("deadline")))), ("Rental id", "`%s`" % rid)]
    if not running:
        rows.append(("Cost", _cell(_money(info.get("cost_usd")))))
    out = ["# GPU access: %s (%s)" % (gpu, rid), "", status, "", "| | |", "|---|---|"]
    out += ["| %s | %s |" % r for r in rows]
    rd = info.get("remote_dir") or "~"
    out += ["", "## Connect", ""]
    if running and info.get("ssh"):
        out += ["Easiest: `%s`. Or plain ssh:" % info["terminal"], "", "```sh", info["ssh"], "```", "",
                "The key is the file `%s` on this computer (it never leaves it)." % (info.get("ssh_key_path") or "-")]
    else:
        out += ["The GPU has stopped; there is nothing to connect to. Rent another with `lpc gpu %s`." % (gpu if gpu != "GPU" else "RTX4090")]
    out += ["", "## Files", "", "This folder on the GPU: `%s`." % rd, ""]
    if running:
        sc = info.get("sync_cmd") or {}
        out += ["```sh", "%s   # this folder -> GPU" % sc.get("push"), "%s   # GPU -> this folder" % sc.get("pull"),
                "%s        # both ways" % sc.get("both"), "```", "",
                "Secrets (.env, keys, tokens) are never copied up. This note and `.lpc/` stay here too."]
    else:
        out += ["Changes were brought back when it stopped (if you chose to)."]
    out += ["", "## Stop", ""]
    if running:
        out += ["```sh", info["stop"], "```", "",
                ("It also stops itself after %d min idle, " % idle if idle else "It ") + "at the latest at %s." % _when(info.get("deadline"))]
    else:
        out += ["Already stopped."]
    out += ["", "## For agents", "",
            "Read `.lpc/gpu.json` (versioned: `v`, `state`, `ssh`, `host`, `port`, `user`, `remote_dir`, `stop`, `sync_cmd`).",
            "Check `state` is `running` before using `ssh`. Stop the GPU with the `stop` command when the work is done.", ""]
    return "\n".join(out)


# ------------------------------------------------------------------ files
def _paths(root):
    root = os.path.abspath(root)
    return os.path.join(root, NOTE), os.path.join(root, *STATE.split("/"))


def _inside(root, p):
    """True when p (made of no symlinks from root down, the last part may not exist yet) resolves inside root."""
    root_r = os.path.realpath(root)
    rel = os.path.relpath(os.path.abspath(p), os.path.abspath(root))
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return False
    cur = os.path.abspath(root)
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return False
    r = os.path.realpath(p)
    return r == root_r or r.startswith(root_r.rstrip(os.sep) + os.sep)


def _guard(root):
    """Refuse when .lpc, .lpc/gpu.json or GPU-ACCESS.md is a symlink or lands outside the folder (a cloned repo with
    `.lpc -> ~/.ssh` must not make lpc write there). Nothing is written or changed then."""
    note, state = _paths(root)
    for p in (os.path.dirname(state), state, note):
        if os.path.lexists(p) and not _inside(root, p):
            raise util.LpError("%s is a link or points outside this folder; lpc will not write the GPU note through it. "
                               "Remove it (or make it a real %s) and try again." % (os.path.relpath(p, root),
                                                                                  "folder" if p.endswith(".lpc") else "file"))
    if os.path.lexists(os.path.dirname(state)) and not os.path.isdir(os.path.dirname(state)):
        raise util.LpError(".lpc is not a folder; lpc will not write the GPU note.")


def _atomic(p, text, keep_mode=0o644):
    """temp file in the same folder + rename; the file keeps its current mode (new files: keep_mode)."""
    try:
        mode = stat.S_IMODE(os.stat(p).st_mode)
    except OSError:
        mode = keep_mode
    d, base = os.path.split(os.path.abspath(p))
    fd, tmp = tempfile.mkstemp(prefix="." + base + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            if os.name != "nt":
                os.fchmod(f.fileno(), mode)
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _append_ignores(p, header):
    """Append the SYNC_IGNORES that p lacks (no duplicates). p must be an existing regular file (not a link)."""
    try:
        with open(p, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return False
    have = {ln.strip().lstrip("/").rstrip("/") for ln in text.splitlines()}
    need = [x for x in SYNC_IGNORES if x.rstrip("/") not in have]
    if not need:
        return False
    _atomic(p, text + ("" if not text or text.endswith("\n") else "\n") + header + "".join(x + "\n" for x in need))
    return True


def _ensure_ignored(root):
    """Append SYNC_IGNORES to the folder's .lpcignore, only if the folder already has one (never create it). A linked or
    outside .lpcignore is left alone."""
    p = os.path.join(os.path.abspath(root), ".lpcignore")
    if not os.path.isfile(p) or not _inside(root, p):
        return False
    return _append_ignores(p, "# lpc gpu: never synced to the GPU\n")


def _git_dir(root):
    """The folder's git dir whose info/exclude git reads, or None (not a repo, or anything odd: then nothing is done).
    .git dir (not a link) -> it. .git file (worktree / submodule) -> its gitdir; a worktree's commondir is where info/
    exclude lives. The dir must look like a git dir (HEAD + objects, or commondir)."""
    root = os.path.abspath(root)
    g = os.path.join(root, ".git")
    if os.path.islink(g):
        return None
    if os.path.isdir(g):
        gd = g
    elif os.path.isfile(g):
        try:
            with open(g, encoding="utf-8") as f:
                line = f.read(4096).strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not line.startswith("gitdir:"):
            return None
        gd = line[len("gitdir:"):].strip()
        gd = os.path.normpath(gd if os.path.isabs(gd) else os.path.join(root, gd))
        cd = os.path.join(gd, "commondir")
        if os.path.isfile(cd):
            try:
                with open(cd, encoding="utf-8") as f:
                    c = f.read(4096).strip()
            except (OSError, UnicodeDecodeError):
                return None
            gd = os.path.normpath(c if os.path.isabs(c) else os.path.join(gd, c))
    else:
        return None
    if not (os.path.isfile(os.path.join(gd, "HEAD")) and os.path.isdir(os.path.join(gd, "objects"))):
        return None
    return gd


def _ensure_git_excluded(root):
    """git repo: GPU-ACCESS.md and .lpc/ go into .git/info/exclude (never the user's .gitignore). No-op outside git.
    info/ or info/exclude being a link: left alone."""
    gd = _git_dir(root)
    if not gd:
        return False
    info = os.path.join(gd, "info")
    ex = os.path.join(info, "exclude")
    if os.path.islink(info) or os.path.islink(ex) or (os.path.exists(info) and not os.path.isdir(info)):
        return False
    if os.path.exists(ex) and not os.path.isfile(ex):
        return False
    try:
        os.makedirs(info, exist_ok=True)
        if not os.path.exists(ex):
            _atomic(ex, "")
        return _append_ignores(ex, "# lpc gpu: this computer only (GPU-ACCESS.md, .lpc/)\n")
    except OSError:
        return False


def _write_both(root, info):
    _guard(root)
    note, state = _paths(root)
    os.makedirs(os.path.dirname(state), exist_ok=True)
    _guard(root)                                  # again: nothing swapped in while the folder was made
    info = dict(_scrub(info), updated=util.now())
    info.pop("root", None)
    util.write_private(state, json.dumps(info, indent=1, sort_keys=True) + "\n")
    util.write_private(note, render(info))
    return note


def write(root, info):
    """Write both files; returns the note path. Adds GPU-ACCESS.md and .lpc/ to the folder's .lpcignore (only if it has one)
    and, in a git repo, to .git/info/exclude (never .gitignore). filesel's default ignores carry SYNC_IGNORES too.
    Raises LpError (writes nothing) when .lpc / the note is a link or points outside the folder."""
    _guard(root)
    _ensure_ignored(root)
    _ensure_git_excluded(root)
    if not info.get("remote_dir"):                 # the sync/move default: ~/<folder name>
        info = dict(info, remote_dir=_safe_str("~/" + os.path.basename(os.path.abspath(root)), 256))
    return _write_both(root, info)


def mark_stopped(root, cost, ended=None):
    """Rewrite both as stopped (state, ended, cost). Keep the files. Returns the note path, or None if there was no gpu.json."""
    info = read(root)
    if info is None:
        return None
    ended = _safe_num(ended) or util.now()
    info.update({"state": "stopped", "ended": int(ended), "ended_utc": _iso(ended), "cost_usd": round(float(cost or 0), 4),
                 "ssh": None, "sync": None})
    return _write_both(root, info)


def _load(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read(root, walk_up=False):
    """The gpu.json dict, or None. walk_up: also look in the parent folders (an agent in a subfolder finds the rental).
    The answer goes through the same secret gate as a write."""
    d = os.path.abspath(root)
    while True:
        p = _paths(d)[1]
        if os.path.lexists(os.path.dirname(p)) and not _inside(d, p):
            data = None                           # a linked .lpc or gpu.json is not this folder's rental
        else:
            data = _load(p)
        if isinstance(data, dict) and data.get("kind") == KIND and data.get("id"):
            out = _scrub(data)
            out["root"] = d
            return out
        parent = os.path.dirname(d)
        if not walk_up or parent == d:
            return None
        d = parent
