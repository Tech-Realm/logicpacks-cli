"""`logicpacks stats`: count the tokens your AI coding agents used, from their LOCAL logs, and (only if you say so) push the
totals to the public LogicPacks board (`logicpacks stats board`; the site shows it at logicpacks.io/build#share).

  logicpacks stats                        totals on this machine (nothing is sent)
  logicpacks stats push [--yes]           preview exactly what would be sent, ask, then send
  logicpacks stats push --dry-run --json  the exact payload, not sent
  logicpacks stats project add <name> [--repo https://github.com/o/r] [--sdg N] [--dir PATH]
  logicpacks stats project ls | rm <name>
  logicpacks stats github [--gist URL]    prove your GitHub login with a public gist (uses your own gh; no token is sent)
  logicpacks stats board [--period week|month|all] [--by person|project] [--view default|reported]
  logicpacks stats delete [--yes]         delete everything you pushed

Read: the usage fields of Claude Code logs (~/.claude/projects/**/*.jsonl, or $CLAUDE_CONFIG_DIR) and Codex token_count
events (~/.codex/sessions and archived_sessions, .jsonl and .jsonl.zst, or $CODEX_HOME). The folder a session ran in is
read only to put its turns under a project you declared (`--dir`); it is never sent.
Sent (push only): per project/day/tool ADDITIONS of input, output, cache-write and cache-read token counts, the turn count,
and each turn's message id as a salted hash (hmac-sha256 with the public leaderboard salt, 20 hex chars) so the same turn is
never counted twice. Plus, for projects you declared: name, public repo URL, SDG number. Never prompts, code, file paths,
replies, model names or the raw message ids.
"""
import glob
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time

from . import util
from .util import LpError

SALT = "logicpacks-leaderboard-v1"
TOOLS = ("claude-code", "codex")
CHUNK = 40000
FIELDS = ("input", "output", "cache_write", "cache_read")
SITE = "https://logicpacks.io/build#share"     # the site moved the board here (/leaderboard is gone); `stats board` prints it


def salted(raw, salt=SALT):
    return hmac.new(salt.encode(), raw.encode(), hashlib.sha256).hexdigest()[:20]


def scan_home():
    return os.environ.get("LP_STATS_HOME") or os.path.expanduser("~")


# ------------------------------------------------------------------ readers
def _zst_lines(p):
    """Lines of a .zst file: Python 3.14 compression.zstd, the zstandard module, or the zstd command. None if none work."""
    try:
        from compression import zstd as _z   # Python 3.14+
        with _z.open(p, "rb") as f:
            return f.read().splitlines()
    except Exception:
        pass
    try:
        import zstandard   # noqa
        with open(p, "rb") as f:
            return zstandard.ZstdDecompressor().stream_reader(f).read().splitlines()
    except Exception:
        pass
    z = shutil.which("zstd")
    if z:
        try:
            return subprocess.run([z, "-dcq", p], capture_output=True, check=True, timeout=120).stdout.splitlines()
        except Exception:
            return None
    return None


def claude_roots(home):
    roots = []
    if os.environ.get("CLAUDE_CONFIG_DIR") and not os.environ.get("LP_STATS_HOME"):
        roots.append(os.environ["CLAUDE_CONFIG_DIR"])
    roots.append(os.path.join(home, ".claude"))
    out = []
    for r in roots:
        r = os.path.realpath(r)
        if r not in out and os.path.isdir(os.path.join(r, "projects")):
            out.append(r)
    return out


def codex_roots(home):
    roots = []
    if os.environ.get("CODEX_HOME") and not os.environ.get("LP_STATS_HOME"):
        roots.append(os.environ["CODEX_HOME"])
    roots.append(os.path.join(home, ".codex"))
    out = []
    for r in roots:
        r = os.path.realpath(r)
        if r not in out and os.path.isdir(r):
            out.append(r)
    return out


def collect(home=None):
    """{hash: [day, tool, input, output, cache_write, cache_read, cwd]} + info. First sighting of a turn wins."""
    home = home or scan_home()
    turns, info = {}, {"claude_files": 0, "codex_files": 0, "unreadable": 0}

    def add(raw, ts, tool, row, cwd):
        if not ts or not isinstance(ts, str) or not re.match(r"^20\d\d-\d\d-\d\d", ts):
            return
        if not any(row):
            return   # zero-usage records (synthetic or interrupted) are not turns
        h = salted(raw)
        if h not in turns:
            turns[h] = [ts[:10], tool] + [int(x or 0) for x in row] + [cwd or ""]

    for root in claude_roots(home):
        files = glob.glob(os.path.join(root, "projects", "**", "*.jsonl"), recursive=True)
        info["claude_files"] += len(files)
        for p in files:
            try:
                f = open(p, "rb")
            except OSError:
                info["unreadable"] += 1
                continue
            with f:
                for line in f:
                    if b'"usage"' not in line or b'"assistant"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    m = d.get("message") if isinstance(d, dict) else None
                    u = m.get("usage") if isinstance(m, dict) else None
                    if not isinstance(u, dict):
                        continue
                    mid = m.get("id") or d.get("requestId") or d.get("uuid")
                    if not mid:
                        continue
                    add("c|%s" % mid, d.get("timestamp"), "claude-code",
                        [u.get("input_tokens"), u.get("output_tokens"), u.get("cache_creation_input_tokens"),
                         u.get("cache_read_input_tokens")], d.get("cwd"))
    for root in codex_roots(home):
        files = [p for sub in ("sessions", "archived_sessions")
                 for p in glob.glob(os.path.join(root, sub, "**", "*.jsonl*"), recursive=True)]
        files = [p for p in files if p.endswith(".jsonl") or p.endswith(".jsonl.zst")]
        info["codex_files"] += len(files)
        for p in files:
            if p.endswith(".zst"):
                lines = _zst_lines(p)
            else:
                try:
                    with open(p, "rb") as f:
                        lines = f.read().splitlines()
                except OSError:
                    lines = None
            if lines is None:
                info["unreadable"] += 1
                continue
            prev, cwd = None, ""
            for line in lines:
                if b'"session_meta"' in line or b'"turn_context"' in line:
                    try:
                        d = json.loads(line)
                        cwd = (d.get("payload") or {}).get("cwd") or cwd
                    except (ValueError, AttributeError):
                        pass
                    continue
                if b'"token_count"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                pl = d.get("payload") if isinstance(d, dict) else None
                if not (isinstance(pl, dict) and pl.get("type") == "token_count" and pl.get("info")):
                    continue
                t, la = pl["info"].get("total_token_usage") or {}, pl["info"].get("last_token_usage") or {}
                if t == prev:   # the same turn reported twice
                    continue
                prev = t
                inp, cached = int(la.get("input_tokens") or 0), int(la.get("cached_input_tokens") or 0)
                # Codex input_tokens include the cached part; reasoning tokens are part of output_tokens.
                add("x|%s|%s|%s" % (d.get("timestamp"), t.get("total_tokens"), la.get("total_tokens")), d.get("timestamp"),
                    "codex", [max(inp - cached, 0), la.get("output_tokens"), la.get("cache_write_input_tokens"), cached], cwd)
    return turns, info


# ------------------------------------------------------------------ local state
def _state_path():
    return util.path("stats", "state.json")


def load_state():
    st = util.load_json(_state_path(), {}) or {}
    if not re.match(r"^[0-9a-f]{16}$", str(st.get("source") or "")):
        st["source"] = secrets.token_hex(8)
    st.setdefault("sent", {})       # bucket key "project|day|tool" -> [hashes]
    st.setdefault("dropped", [])    # hashes the registry already had (another machine or account)
    st.setdefault("projects", [])   # [{slug, name, repo, sdg, dirs}]
    return st


def save_state(st):
    util.write_private(_state_path(), json.dumps(st, separators=(",", ":")))


def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48]
    if not s:
        raise LpError("project name needs letters or digits")
    return s


def norm_repo(repo):
    if not repo:
        return None
    r = repo.strip().rstrip("/")
    r = re.sub(r"\.git$", "", r)
    r = re.sub(r"^(git@github\.com:|ssh://git@github\.com/|http://github\.com/|github\.com/)", "https://github.com/", r)
    if not re.match(r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$", r):
        raise LpError("--repo must be a public GitHub repo: https://github.com/<owner>/<repo>")
    return r


def project_of(cwd, projects):
    if not cwd:
        return ""
    c = os.path.realpath(cwd)
    best = ("", -1)
    for p in projects:
        for d in p.get("dirs") or []:
            d = os.path.realpath(d)
            if (c == d or c.startswith(d.rstrip(os.sep) + os.sep)) and len(d) > best[1]:
                best = (p["slug"], len(d))
    return best[0]


# ------------------------------------------------------------------ building a submission
def plan(turns, st, since=None, tools=None):
    """New (unsent) turns grouped into bucket additions. A turn that was sent before keeps its bucket forever."""
    sent_of = {}
    for k, hs in st["sent"].items():
        for h in hs:
            sent_of[h] = k
    dropped = set(st["dropped"])
    buckets = {}
    for h, row in turns.items():
        day, tool = row[0], row[1]
        if h in sent_of or h in dropped:
            continue
        if since and day < since:
            continue
        if tools and tool not in tools:
            continue
        key = "%s|%s|%s" % (project_of(row[6], st["projects"]), day, tool)
        b = buckets.setdefault(key, {"key": key, "project": key.split("|")[0], "day": day, "tool": tool,
                                     "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "turns": 0, "hashes": []})
        for i, f in enumerate(FIELDS):
            b[f] += row[2 + i]
        b["turns"] += 1
        b["hashes"].append(h)
    out = sorted(buckets.values(), key=lambda b: (b["day"], b["tool"], b["project"]))
    for b in out:
        b["hashes"].sort()
    return out


def chunks(buckets, size=CHUNK):
    """Split into submissions of at most `size` hashes; a bucket larger than that is split into several additions."""
    cur, n = [], 0
    for b in buckets:
        hs = b["hashes"]
        while hs:
            room = size - n
            if room <= 0:
                yield cur
                cur, n = [], 0
                room = size
            part = hs[:room]
            hs = hs[room:]
            cur.append(dict(b, hashes=part, _part=len(part) != len(b["hashes"])))
            n += len(part)
    if cur:
        yield cur


def totals(buckets_or_turns):
    t = {tool: dict({f: 0 for f in FIELDS}, turns=0, days=set()) for tool in TOOLS}
    for b in buckets_or_turns:
        x = t[b["tool"]]
        for f in FIELDS:
            x[f] += b[f]
        x["turns"] += b["turns"]
        x["days"].add(b["day"])
    for x in t.values():
        x["no_cache"] = x["input"] + x["output"] + x["cache_write"]
        x["with_cache"] = x["no_cache"] + x["cache_read"]
        x["first"], x["last"] = (min(x["days"]), max(x["days"])) if x["days"] else (None, None)
        x["days"] = len(x["days"])
    return t


def turn_buckets(turns):
    for row in turns.values():
        yield {"day": row[0], "tool": row[1], "input": row[2], "output": row[3], "cache_write": row[4], "cache_read": row[5],
               "turns": 1}


def fmt(n):
    for unit, d in (("B", 10 ** 9), ("M", 10 ** 6), ("k", 10 ** 3)):
        if n >= d:
            return "%.2f%s" % (n / d, unit)
    return str(n)


def table(t):
    lines = ["  %-12s %8s %6s %10s %10s %12s %12s %14s %14s" % ("tool", "turns", "days", "input", "output", "cache write",
                                                                "cache read", "w/o cache rd", "with cache rd")]
    for tool in TOOLS:
        x = t[tool]
        if not x["turns"]:
            continue
        lines.append("  %-12s %8d %6d %10s %10s %12s %12s %14s %14s" % (tool, x["turns"], x["days"], fmt(x["input"]), fmt(x["output"]),
                                                                       fmt(x["cache_write"]), fmt(x["cache_read"]),
                                                                       fmt(x["no_cache"]), fmt(x["with_cache"])))
    return "\n".join(lines)


def payload(buckets, st, nonce=None):
    used = {b["project"] for b in buckets if b["project"]}
    projects = [{"slug": p["slug"], "name": p["name"], "repo": p.get("repo"), "sdg": p.get("sdg")}
                for p in st["projects"] if p["slug"] in used or p.get("announce")]
    from . import __version__
    return {"nonce": nonce or secrets.token_hex(16), "source": st["source"], "client": "logicpacks/%s" % __version__,
            "projects": projects,
            "buckets": [{k: b[k] for k in ("key", "project", "day", "tool", "input", "output", "cache_write", "cache_read",
                                           "turns", "hashes")} for b in buckets]}


def preview_text(buckets, st, info):
    t = totals(buckets)
    n_hash = sum(len(b["hashes"]) for b in buckets)
    sample = payload(buckets[:1], st, nonce="0" * 32)
    for b in sample["buckets"]:
        b["hashes"] = b["hashes"][:3] + (["... %d more" % (len(b["hashes"]) - 3)] if len(b["hashes"]) > 3 else [])
    size = len(json.dumps(payload(buckets, st)).encode()) if buckets else 0
    lines = [
        "What `logicpacks stats push` would send to %s (public at %s):" % (util.registry_url(), SITE),
        "",
        table(t),
        "",
        "  %d bucket(s) = one per project/day/tool, %d salted turn hash(es), about %s, in %d request(s)."
        % (len(buckets), n_hash, fmt(size) + " bytes" if size >= 1000 else "%d bytes" % size, max(1, -(-n_hash // CHUNK)) if buckets else 0),
        "  Projects: %s" % (", ".join("%s%s%s" % (p["name"], " (%s)" % p["repo"] if p.get("repo") else "",
                                                 " SDG %s" % p["sdg"] if p.get("sdg") else "") for p in payload(buckets, st)["projects"])
                            or "none (all turns go to your personal total)"),
        "  Sent per bucket: project slug, UTC day, tool, input/output/cache-write/cache-read counts, turn count, and the",
        "  turns' message ids as salted hashes (only to stop double counting). Signed with this machine's LogicPacks key.",
        "  NOT sent: prompts, code, replies, file or folder paths, model names, raw message ids.",
        "  Ranking uses tokens WITHOUT cache reads; your entry shows as 'Reported' until you link GitHub",
        "  (`logicpacks stats github`) and a declared public repo has your commits on the same days ('Linked repo').",
        "",
        "  The first bucket, exactly as it would be sent (hashes shortened here):",
        "  " + json.dumps(sample["buckets"][0] if sample["buckets"] else {}, separators=(", ", ": ")),
    ]
    if info.get("unreadable"):
        lines.append("  Note: %d log file(s) could not be read (for .zst Codex logs install `zstd`)." % info["unreadable"])
    return "\n".join(lines)


# ------------------------------------------------------------------ commands
def _need_account():
    c = util.config()
    from . import client
    if not (c.get("handle") and client.have_identity()):
        raise LpError("the leaderboard needs a LogicPacks account: logicpacks login --handle <name> (free), then run this again")
    return c["handle"]


def _send(buckets, st, reg):
    """Send in chunks; when the registry says some turns were already counted, drop them and resend that bucket once."""
    acc = {"accepted": 0, "held": 0, "rejected": 0, "dropped_turns": 0, "other_account_turns": 0, "reasons": [], "linked_buckets": 0}
    for part in chunks(buckets):
        todo, tries = part, 0
        while todo and tries < 2:
            tries += 1
            r = reg.post("/v1/leaderboard/submit", payload(todo, st))
            retry = []
            for res in r.get("results") or []:
                b = todo[res["i"]]
                if res["status"] in ("accepted", "held"):
                    acc[res["status"]] += 1
                    st["sent"].setdefault(b["key"], []).extend(b["hashes"])
                    if res["status"] == "held":
                        acc["reasons"].append("%s held: %s" % (b["key"], ", ".join(res.get("flags") or [])))
                elif res.get("duplicates"):
                    dup = set(res["duplicates"])
                    st["dropped"].extend(sorted(dup))
                    acc["dropped_turns"] += len(dup)
                    acc["other_account_turns"] += res.get("other_account") or 0
                    keep = [h for h in b["hashes"] if h not in dup]
                    if keep:
                        retry.append((b, keep))
                else:
                    acc["rejected"] += 1
                    acc["reasons"].append("%s rejected: %s" % (b["key"], res.get("reason")))
            acc["linked_buckets"] = r.get("linked_buckets") or acc["linked_buckets"]
            save_state(st)
            todo = []
            if retry:
                turns = _LAST_TURNS
                for b, keep in retry:
                    nb = dict(b, hashes=keep, turns=len(keep))
                    for i, f in enumerate(FIELDS):
                        nb[f] = sum(turns[h][2 + i] for h in keep)
                    todo.append(nb)
    return acc


_LAST_TURNS = {}


def build(a):
    global _LAST_TURNS
    st = load_state()
    turns, info = collect()
    _LAST_TURNS = turns
    tools = [a.tool] if getattr(a, "tool", None) else None
    return st, turns, info, plan(turns, st, since=getattr(a, "since", None), tools=tools)


def cmd_show(a):
    st, turns, info, buckets = build(a)
    t = totals(list(turn_buckets(turns)))
    if a.json:
        return _out(a, {"machine": {k: {kk: vv for kk, vv in v.items()} for k, v in t.items()}, "files": info,
                        "unsent_buckets": len(buckets), "unsent_turns": sum(b["turns"] for b in buckets)}, "")
    print("Tokens used by AI coding agents on this machine (from local logs; nothing is sent):\n")
    print(table(t))
    print("\n  Ranked on the leaderboard by tokens without cache reads (cache reads inflate totals about 30x).")
    print("  Files read: %d Claude Code, %d Codex%s." % (info["claude_files"], info["codex_files"],
                                                       ", %d unreadable" % info["unreadable"] if info["unreadable"] else ""))
    print("  Not pushed yet: %d turn(s). Preview and push: logicpacks stats push" % sum(b["turns"] for b in buckets))
    return 0


def _out(a, data, text):
    if getattr(a, "json", False):
        sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")
    elif text:
        print(text)
    return 0


def cmd_push(a):
    st, turns, info, buckets = build(a)
    if not buckets:
        return _out(a, {"sent": False, "reason": "nothing new to send"}, "Nothing new to send (every turn in your logs was pushed before).")
    if a.dry_run:
        if a.json:
            sys.stdout.write(json.dumps(payload(buckets, st), indent=1) + "\n")
        else:
            print(preview_text(buckets, st, info))
            print("\nDry run: nothing was sent.")
        return 0
    _need_account()
    if not a.yes:
        print(preview_text(buckets, st, info), file=sys.stderr if a.json else sys.stdout)
        if not sys.stdin.isatty():
            sys.stderr.write("\nlp: not sent. Show the preview above to the person; send only after they agree: logicpacks stats push --yes\n")
            return 3
        ans = input("\nSend these totals to the public leaderboard? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("Not sent.")
            return 0
    from . import client
    acc = _send(buckets, st, client.Registry(timeout=120))
    st["last_push"] = int(time.time())
    save_state(st)
    txt = ("Pushed: %d bucket(s) accepted, %d held for review, %d rejected; %d turn(s) skipped as already counted%s.\n"
           "See it: logicpacks stats board (or %s; Reported view until GitHub + a repo are linked: logicpacks stats github)"
           % (acc["accepted"], acc["held"], acc["rejected"], acc["dropped_turns"],
              " (%d by another account)" % acc["other_account_turns"] if acc["other_account_turns"] else "", SITE))
    if acc["reasons"]:
        txt += "\n" + "\n".join("  " + r for r in acc["reasons"][:20])
    return _out(a, dict(acc, sent=True), txt)


def cmd_project(a):
    st = load_state()
    if a.action == "ls":
        return _out(a, {"projects": st["projects"]}, "\n".join(
            "%s  %s%s%s  dirs: %s" % (p["slug"], p["name"], "  " + p["repo"] if p.get("repo") else "",
                                      "  SDG %s" % p["sdg"] if p.get("sdg") else "", ", ".join(p.get("dirs") or []) or "-")
            for p in st["projects"]) or "No projects. Add one: logicpacks stats project add <name> --repo <github url> --dir <folder>")
    if not a.name:
        raise LpError("logicpacks stats project %s <name>" % a.action)
    slug = slugify(a.name)
    if a.action == "rm":
        n = len(st["projects"])
        st["projects"] = [p for p in st["projects"] if p["slug"] != slug]
        save_state(st)
        return _out(a, {"removed": n != len(st["projects"])}, "removed %s (turns already pushed stay where they were counted)" % slug)
    if a.sdg is not None and not 1 <= a.sdg <= 17:
        raise LpError("--sdg must be 1-17 (see https://logicpacks.io/build)")
    repo = norm_repo(a.repo)
    d = os.path.realpath(a.dir or os.getcwd())
    p = next((x for x in st["projects"] if x["slug"] == slug), None)
    if not p:
        p = {"slug": slug, "name": a.name, "repo": None, "sdg": None, "dirs": []}
        st["projects"].append(p)
    p.update(name=a.name, announce=True)
    if repo:
        p["repo"] = repo
    if a.sdg is not None:
        p["sdg"] = a.sdg
    if d not in p["dirs"]:
        p["dirs"].append(d)
    save_state(st)
    return _out(a, {"project": p}, "project %s: %s%s; turns of agent sessions run in %s count toward it from the next push"
                % (slug, a.name, " (%s)" % repo if repo else "", d))


def cmd_github(a):
    h = _need_account()
    from . import client, ed25519
    reg = client.Registry()
    if a.gist:   # a gist the person made from the text printed by an earlier `logicpacks stats github` (challenge valid 30 min)
        r = reg.post("/v1/leaderboard/github/verify", {"gist": a.gist})
        return _out(a, r, "GitHub login %s is now linked to @%s (%s bucket(s) linked to repo commits). Only the login is stored; "
                          "you can delete the gist." % (r["github"], r["handle"], r.get("linked_buckets") or 0))
    ch = reg.post("/v1/leaderboard/github/challenge", {})
    _, sk, _ = client.identity()
    sig = client.b64e(ed25519.sign(sk, ch["challenge"].encode()))
    body = "%s\nsignature: %s\n\nThis public gist proves that this GitHub user owns LogicPacks account @%s (leaderboard). " \
           "It can be deleted after verification.\n" % (ch["challenge"], sig, h)
    gh = shutil.which("gh")
    if not gh:
        print("Create a PUBLIC gist at https://gist.github.com (file name %s) with exactly this text, then within 30 minutes run:\n"
              "  logicpacks stats github --gist <gist url>\n\n%s" % (ch["file"], body))
        return 3
    p = subprocess.run([gh, "gist", "create", "--public", "-f", ch["file"], "-d", "LogicPacks leaderboard proof", "-"],
                       input=body, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise LpError("gh gist create failed (is `gh auth login` done?): %s" % (p.stderr.strip() or p.stdout.strip())[:300])
    gist = p.stdout.strip().splitlines()[-1].strip()
    try:
        r = reg.post("/v1/leaderboard/github/verify", {"gist": gist})
    finally:
        if not a.keep_gist:
            subprocess.run([gh, "gist", "delete", gist.rstrip("/").split("/")[-1], "--yes"], capture_output=True, text=True, timeout=60)
    return _out(a, r, "GitHub login %s is now linked to @%s (%s bucket(s) linked to repo commits). Only the login is stored%s."
                % (r["github"], r["handle"], r.get("linked_buckets") or 0, "" if a.keep_gist else "; the proof gist was deleted"))


def cmd_board(a):
    from . import client
    r = client.Registry().get("/v1/leaderboard", params={"period": a.period, "by": a.by, "view": a.view})
    if a.json:
        return _out(a, r, "")
    print("LogicPacks leaderboard: %s, by %s, %s view (ranked by tokens without cache reads)\n" % (a.period, a.by, a.view))
    for x in r.get("reference") or []:
        print("  reference  %-24s %12s  (%s)" % (x["display"] or x["handle"], fmt(x["tokens"]), x["label"]))
    for x in r["rows"][:a.limit]:
        name = ("%s/%s" % (x["handle"], x["project"]["name"])) if x.get("project") else "@" + x["handle"]
        print("  %4d  %-30s %12s  %-9s %14s with cache reads" % (x["rank"], name, fmt(x["tokens"]), x["badge"], fmt(x["tokens_with_cache"])))
    if not r["rows"]:
        print("  (no entries in this view yet)")
    print("\n%s" % SITE)
    return 0


def cmd_delete(a):
    h = _need_account()
    if not a.yes:
        if not sys.stdin.isatty():
            raise LpError("this deletes everything @%s pushed to the leaderboard; run again with --yes after the person agrees" % h)
        if input("Delete all leaderboard data of @%s? [y/N] " % h).strip().lower() not in ("y", "yes"):
            print("Nothing deleted.")
            return 0
    from . import client
    r = client.Registry().delete("/v1/leaderboard/me")
    st = load_state()
    st["sent"], st["dropped"] = {}, []
    save_state(st)
    return _out(a, r, "Deleted @%s from the leaderboard (%d bucket(s))." % (h, r.get("buckets") or 0))


def add_parsers(sub):
    s = sub.add_parser("stats", help="tokens your AI agents used (local logs); push totals to the LogicPacks board (opt-in, preview first)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--since", help="only days from YYYY-MM-DD (UTC)")
    s.add_argument("--tool", choices=TOOLS)
    s.set_defaults(fn=cmd_show)
    ss = s.add_subparsers(dest="stats_cmd")
    x = ss.add_parser("show", help="totals on this machine (nothing is sent)")
    x.add_argument("--json", action="store_true")
    x.add_argument("--since")
    x.add_argument("--tool", choices=TOOLS)
    x.set_defaults(fn=cmd_show)
    x = ss.add_parser("push", help="preview exactly what would be sent, ask, then push the totals (aggregates + salted hashes only)")
    x.add_argument("--yes", action="store_true", help="send without asking (only after the person saw the preview and agreed)")
    x.add_argument("--dry-run", action="store_true", help="print the preview (or with --json the exact payload) and send nothing")
    x.add_argument("--json", action="store_true")
    x.add_argument("--since")
    x.add_argument("--tool", choices=TOOLS)
    x.set_defaults(fn=cmd_push)
    x = ss.add_parser("project", help="add | ls | rm: name the work in a folder, with an optional public repo and UN SDG number")
    x.add_argument("action", choices=("add", "ls", "rm"))
    x.add_argument("name", nargs="?")
    x.add_argument("--repo", help="public GitHub repo URL (needed for the Linked repo tier)")
    x.add_argument("--sdg", type=int, help="UN Sustainable Development Goal number 1-17 (logicpacks.io/build)")
    x.add_argument("--dir", help="folder whose agent sessions count toward this project (default: current folder)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_project)
    x = ss.add_parser("github", help="prove your GitHub login with a public gist signed by this machine's key (your own gh; no token sent)")
    x.add_argument("--gist", help="a public gist you made yourself with the challenge text")
    x.add_argument("--keep-gist", action="store_true", help="keep the proof gist (default: deleted after verification)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_github)
    x = ss.add_parser("board", help="show the leaderboard")
    x.add_argument("--period", choices=("week", "month", "all"), default="week")
    x.add_argument("--by", choices=("person", "project"), default="person")
    x.add_argument("--view", choices=("default", "reported"), default="default")
    x.add_argument("--limit", type=int, default=20)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_board)
    x = ss.add_parser("delete", help="delete everything you pushed to the leaderboard")
    x.add_argument("--yes", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_delete)


# ------------------------------------------------------------------ MCP
_O = {"type": "object"}
MCP_TOOLS = [
    {"name": "push_stats", "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True, "title": "Push token stats"},
     "description": "Count the tokens this machine's AI coding agents used (Claude Code and Codex LOCAL logs) and push the totals to "
                    "the public leaderboard at logicpacks.io/leaderboard. Opt-in: call WITHOUT confirm first; it returns the exact "
                    "preview of what would be sent (per project/day/tool token counts and salted turn hashes; never prompts, code, "
                    "paths or replies). Show that preview to the person and call again with confirm=true ONLY after they agree. "
                    "Needs a LogicPacks account (logicpacks login --handle <name>).",
     "inputSchema": {"type": "object", "properties": {"confirm": {"type": "boolean"}, "since": {"type": "string"},
                                                      "tool": {"type": "string", "enum": list(TOOLS)}}}},
]


def mcp_push_stats(args):
    class A:
        pass
    a = A()
    a.since, a.tool = args.get("since"), args.get("tool")
    st, turns, info, buckets = build(a)
    if not buckets:
        return {"sent": False, "reason": "nothing new to send"}
    if not args.get("confirm"):
        return {"sent": False, "preview": preview_text(buckets, st, info),
                "next": "Show this preview to the person. Only if they agree, call push_stats again with confirm=true."}
    _need_account()
    from . import client
    return dict(_send(buckets, st, client.Registry(timeout=120)), sent=True, board=SITE)


def mcp_handlers():
    return {"push_stats": mcp_push_stats}
