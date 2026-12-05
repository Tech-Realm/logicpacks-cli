"""The call log: ~/.logicpacks/calls/<YYYY-MM-DD>.jsonl (UTC days) on the machine that holds the key.

One line per call: ts, key, grant, who, via, method, host, op, group, path_tpl (ids replaced by the template), params (NAMES only),
status, req_bytes, resp_bytes, ms, decision (allow|deny|refused|quota|error), rule. Never values, bodies, queries or
headers. Files older than LP_CALLS_KEEP_DAYS (default 90) are removed.
"""
import json
import os
import re
import threading
import time

from .. import util

FIELDS = ("ts", "key", "grant", "who", "via", "method", "host", "op", "group", "path_tpl", "params", "status", "req_bytes",
          "resp_bytes", "ms", "decision", "rule")
_LOCK = threading.Lock()
_PRUNED = {"day": None}
NAME_OK = re.compile(r"^[a-z0-9_.\-\[\]]{1,64}$")


def cdir():
    d = os.path.join(util.home(), "calls")
    os.makedirs(d, exist_ok=True)
    return d


def day_of(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def record(**e):
    e.setdefault("ts", round(time.time(), 3))
    row = {k: e.get(k) for k in FIELDS}
    # names only, and only name-shaped ones (a "name" that is really a value would be dropped here)
    row["params"] = sorted(p for p in (row.get("params") or []) if NAME_OK.match(p))
    line = json.dumps(row, sort_keys=True) + "\n"
    day = day_of(row["ts"])
    with _LOCK:
        p = os.path.join(cdir(), day + ".jsonl")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line)
        if _PRUNED["day"] != day:
            _PRUNED["day"] = day
            prune()
    return row


def prune(keep_days=None):
    keep = int(keep_days or os.environ.get("LP_CALLS_KEEP_DAYS") or 90)
    cutoff = day_of(time.time() - keep * 86400)
    for f in os.listdir(cdir()):
        if f.endswith(".jsonl") and f[:-6] < cutoff:
            try:
                os.remove(os.path.join(cdir(), f))
            except OSError:
                pass


def read(since_ts=0, who=None, key=None, denied=False, limit=None):
    out = []
    first = day_of(since_ts) if since_ts else "0000"
    try:
        files = sorted(f for f in os.listdir(cdir()) if f.endswith(".jsonl") and f[:-6] >= first)
    except OSError:
        files = []
    w = (who or "").lower()
    if w and w not in ("self", "*") and not w.startswith(("@", "~")):
        w = "@" + w
    for f in files:
        with open(os.path.join(cdir(), f), encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if str(r.get("who") or "").startswith("@~"):   # rows written before device principals were labelled right
                    r["who"] = r["who"][1:]
                if r.get("ts", 0) < since_ts:
                    continue
                if w and w != "*" and (r.get("who") or "").lower() != w:
                    continue
                if key and r.get("key") != key:
                    continue
                if denied and r.get("decision") == "allow":
                    continue
                out.append(r)
    if limit:
        out = out[-limit:]
    return out


def summarise(rows):
    """counts per (key, who, day): calls, denied, by_group (counts only)."""
    agg = {}
    for r in rows:
        k = (r.get("key"), r.get("who"), day_of(r.get("ts", 0)))
        a = agg.setdefault(k, {"key": k[0], "who": k[1], "day": k[2], "calls": 0, "denied": 0, "by_group": {}})
        a["calls"] += 1
        if r.get("decision") != "allow":
            a["denied"] += 1
        g = re.sub(r"[^a-z0-9_]", "_", (r.get("group") or "other").lower())[:40] or "other"
        a["by_group"][g] = a["by_group"].get(g, 0) + 1
    return sorted(agg.values(), key=lambda a: (a["day"], a["key"] or "", a["who"] or ""))
