"""Approvals: a person says yes before an AI agent does something that leaves this computer (M19; first scope: mail.attach).

Order, on every path (lpc mail send/draft/dry run, lpmail's own cli and Mail page agent, the hub agent through lpc):
  1. hard blocks first (mailguard / lpmail attach_policy): keys, the vault, .env, browser profiles ... exit 13, no code;
  2. a person at a terminal (no agent markers) needs no approval: their own send prompt is the confirm;
  3. an agent: a live "allow all for this session" grant, else a standing token in scope (lpc approvals token), else an
     approved single-use grant for exactly this action (hash of files' real paths + content + sizes, recipients,
     account), else a new pending code: exit 5 (needs_confirm) with {"needs_confirm": {...}, "code": "XXXX-XXXX"}.
  `lpc approve CODE` (a person, at a terminal, not from the asking agent's process tree) or the Mail page approves.

Store: LP_HOME/approvals/ (0700, files 0600), one file per record, so Python (lpc) and Rust (lpmail) share it without
locks: pending/<CODE>.json, granted/<CODE>.json (consume = rename to used/, one winner), denied/<CODE>.json,
sessions/<key>.json, tokens.json (only sha256 of the token secret), .key (HMAC of every record: a hand-made or edited
record shows as tampered and is not honoured). Audit: LP_HOME/logs/agent-audit.jsonl (shared with M18, events
"approval.*"; never file content, never a token secret).

Limit (stated in docs/lpc/approvals.md too): a program running as you on your own computer can read and write these
files like you can. This gate stops an agent that works through lpc, lpmail and their tools; it is not a sandbox.
"""
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import stat
import subprocess
import sys
import time

from . import out

V = 1
CODE_TTL = 600            # a code waits 10 minutes for a person
GRANT_TTL = 600           # an approved action must run within 10 minutes
DENY_TTL = 300
SESSION_TTL = 8 * 3600    # accept-all lasts at most 8 hours (or until the agent session ends)
TOKEN_MAX = 7 * 86400
TOKEN_DEFAULT = 2 * 3600
HASH_CAP = 64 * 1024 * 1024
ALPHA = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"          # Crockford base32
IS_WIN = sys.platform.startswith("win")

# env names that say "an AI agent runs this" (ours from M18's agentsess, plus common agent CLIs)
AGENT_ENV = ("LPC_AGENT_SESSION", "LPC_AGENT_KIND", "LPC_KEY_RELAY", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX",
             "CODEX_MANAGED_BY_NPM", "CURSOR_AGENT", "GEMINI_CLI", "AIDER_MODEL", "OPENCODE")
AGENT_NAMES = re.compile(r"^(claude|codex|cursor-agent|gemini|aider|opencode|goose|lpws|lpmail|amp|crush)(\.exe)?$", re.I)


class Scope:
    def __init__(self, name, title, constraints, summary):
        self.name, self.title, self.constraints, self.summary = name, title, constraints, summary


SCOPES = {}


def register(scope):
    SCOPES[scope.name] = scope


# follow-ups (not built): deploy.prod, git.push, fs.delete, gpu.rent (constraint max_price_per_hour)
register(Scope("mail.attach", "attach files to an email", ("folder",), lambda a: a))


# ------------------------------------------------------------------ store
def root():
    from . import paths
    d = os.path.join(paths.home(), "approvals")
    for s in ("", "pending", "granted", "used", "done", "denied", "sessions"):
        p = os.path.join(d, s)
        if not os.path.isdir(p):
            os.makedirs(p, exist_ok=True)
            if not IS_WIN:
                os.chmod(p, 0o700)
    return d


def _write(path, data):
    """Atomic, owner-only."""
    tmp = "%s.%s.tmp" % (path, secrets.token_hex(4))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data if isinstance(data, bytes) else data.encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _key():
    p = os.path.join(root(), ".key")
    try:
        with open(p, "rb") as f:
            k = f.read()
        if len(k) == 32:
            return k
    except OSError:
        pass
    k = secrets.token_bytes(32)
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, k)
        os.close(fd)
        return k
    except FileExistsError:
        with open(p, "rb") as f:
            return f.read()


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _mac(rec):
    body = {k: v for k, v in rec.items() if k != "mac"}
    return hmac.new(_key(), canon(body), hashlib.sha256).hexdigest()


def seal(rec):
    rec = dict(rec, v=V)
    rec["mac"] = _mac(rec)
    return rec


def sealed_ok(rec):
    return isinstance(rec, dict) and isinstance(rec.get("mac"), str) and hmac.compare_digest(rec["mac"], _mac(rec))


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _put(kind, name, rec):
    _write(os.path.join(root(), kind, name + ".json"), canon(seal(rec)))


def _get(kind, name):
    """A sealed record, or None (missing, tampered: tampered ones are logged)."""
    if not re.fullmatch(r"[A-Za-z0-9:_.-]{1,80}", name or ""):
        return None
    rec = _read(os.path.join(root(), kind, name + ".json"))
    if rec is None:
        return None
    if not sealed_ok(rec):
        audit("approval.tampered", file="%s/%s" % (kind, name))
        return None
    return rec


# ------------------------------------------------------------------ audit (M18's agentsess.log when present)
def audit(event, **meta):
    try:
        from . import agentsess
        return agentsess.log(event, **meta)
    except (ImportError, AttributeError):
        pass
    from . import paths
    d = os.path.join(paths.home(), "logs")
    os.makedirs(d, exist_ok=True)
    who = agent_info()
    line = {"ts": round(time.time(), 3), "v": 1, "src": "lpc", "event": event, "sid": who.get("sid"), "kind": who.get("kind"),
            "pid": os.getpid()}
    line.update(meta)
    data = json.dumps(line, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(data) > 4000:
        line.pop("files", None)
        line["truncated"] = True
        data = json.dumps(line, separators=(",", ":"), ensure_ascii=False, default=str)[:4000]
    fd = os.open(os.path.join(d, "agent-audit.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (data + "\n").encode("utf-8"))
    finally:
        os.close(fd)


# ------------------------------------------------------------------ who is asking
def agent_markers(env=None):
    env = os.environ if env is None else env
    return [k for k in AGENT_ENV if env.get(k)]


def agent_info():
    """{sid, kind, label} of the agent running this, or {} for a person."""
    try:
        from . import agentsess
        cur = agentsess.current()
        if cur:
            return dict(cur)
    except (ImportError, AttributeError):
        pass
    env = os.environ
    if env.get("LPC_AGENT_SESSION"):
        return {"sid": env["LPC_AGENT_SESSION"], "kind": env.get("LPC_AGENT_KIND") or "agent",
                "label": env.get("LPC_AGENT_LABEL") or env.get("LPC_AGENT_KIND") or "an agent"}
    m = agent_markers(env)
    if m:
        label = {"CLAUDECODE": "claude-code", "CLAUDE_CODE_ENTRYPOINT": "claude-code", "CODEX_SANDBOX": "codex",
                 "CODEX_MANAGED_BY_NPM": "codex", "CURSOR_AGENT": "cursor", "GEMINI_CLI": "gemini",
                 "AIDER_MODEL": "aider", "OPENCODE": "opencode"}.get(m[0], "agent")
        return {"sid": None, "kind": label, "label": label}
    return {}


def is_person():
    """A person typing in a terminal: interactive and no agent markers."""
    return out.interactive() and not agent_markers()


# ------------------------------------------------------------------ process chains (who may approve)
def _ps_table():
    """{pid: (ppid, start, name)} of every process (best effort)."""
    t = {}
    if sys.platform.startswith("linux"):
        for p in os.listdir("/proc"):
            if not p.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % p) as f:
                    s = f.read()
                name = s[s.index("(") + 1:s.rindex(")")]
                rest = s[s.rindex(")") + 2:].split()
                t[int(p)] = (int(rest[1]), rest[19], name)
            except (OSError, ValueError, IndexError):
                pass
        return t
    if IS_WIN:
        return _win_table()
    try:
        o = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,lstart=,comm="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=5).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return t
    for line in o.splitlines():
        f = line.split()
        if len(f) >= 8 and f[0].isdigit() and f[1].isdigit():
            t[int(f[0])] = (int(f[1]), " ".join(f[2:7]), os.path.basename(" ".join(f[7:])))
    return t


def _win_table():
    t = {}
    try:
        import ctypes
        from ctypes import wintypes

        class PE(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_char * 260)]
        k = ctypes.windll.kernel32
        snap = k.CreateToolhelp32Snapshot(2, 0)
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k.Process32First(snap, ctypes.byref(e))
        while ok:
            t[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), "", e.szExeFile.decode("mbcs", "replace"))
            ok = k.Process32Next(snap, ctypes.byref(e))
        k.CloseHandle(snap)
    except Exception:
        pass
    return t


def chain(pid=None, table=None):
    """[[pid, start, name], ...] from pid up to the top."""
    table = _ps_table() if table is None else table
    pid = os.getpid() if pid is None else pid
    got, seen = [], set()
    while pid and pid not in seen and len(got) < 64:
        seen.add(pid)
        e = table.get(pid)
        if not e:
            break
        got.append([pid, e[1], e[2]])
        pid = e[0]
    return got


def _getsid(pid=0):
    try:
        return os.getsid(pid)
    except (AttributeError, OSError):
        return None


def _env_of(pid):
    """Another process's environment names with values (same user; best effort; {} when unknown)."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/%d/environ" % pid, "rb") as f:
                return dict(x.split("=", 1) for x in f.read().decode("utf-8", "replace").split("\0") if "=" in x)
        if sys.platform == "darwin":
            o = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=3).stdout.decode("utf-8", "replace")
            return {k: "1" for k in AGENT_ENV if re.search(r"(?:^|\s)%s=" % k, o)}
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return {}


def requester():
    table = _ps_table()
    c = chain(os.getpid(), table)
    who = agent_info()
    return {"pid": os.getpid(), "ppid": os.getppid(), "sid": _getsid(), "chain": c,
            "agent_session": who.get("sid"), "agent": who.get("label") or "agent"}


def approver_problem(req, table=None):
    """Why this process may not approve `req` (a pending record's requester), or None. This process must be a person
    at a terminal and must not come from the asking agent's process tree."""
    if out.json_mode() or out.yes() or os.environ.get("LPC_NO_INPUT"):
        return "approving is never done with --json, --yes or --no-input"
    if not out.stdin_tty() or not _tty_ok():
        return "approving needs a person at a terminal"
    m = agent_markers()
    if m:
        return ("this terminal runs under an AI agent or a LogicPacks workspace (%s): approve on the Mail page, or in a "
                "terminal of your own computer (not one opened by lpc)" % m[0])
    table = _ps_table() if table is None else table
    mine = chain(os.getpid(), table)
    rq = (req or {}).get("chain") or []
    rpid = (req or {}).get("pid")
    rsid = (req or {}).get("sid")
    my_ids = {(p, s) for p, s, _n in mine}
    if rpid and any(p == rpid for p, _s, _n in mine):
        return "the asking process cannot approve itself"
    if rsid and _getsid() == rsid:
        return "the asking terminal session cannot approve its own request"
    leader = None
    for i, (p, s, n) in enumerate(rq):
        if rsid and p == rsid:
            leader = i
    for i, (p, s, n) in enumerate(rq):
        if p <= 1 or (p, s) not in my_ids:
            continue
        # a shared ancestor: fine only above the asker's session leader and when it is neither an agent nor its parents
        if i <= 2 or (leader is not None and i <= leader) or AGENT_NAMES.match(n or "") or agent_markers(_env_of(p)):
            return "approving from inside the asking agent's process tree is refused (%s)" % (n or p)
    for p, s, n in mine[1:]:
        if p > 1 and (AGENT_NAMES.match(n or "") or agent_markers(_env_of(p))):
            return "this terminal runs under an AI agent (%s)" % (n or p)
    return None


def _tty_ok():
    if IS_WIN:
        return True
    try:
        fd = os.open("/dev/tty", os.O_RDONLY)
        os.close(fd)
        return True
    except OSError:
        return False


def read_tty(prompt):
    """A typed answer from the terminal itself (not stdin)."""
    if IS_WIN:
        sys.stderr.write(prompt)
        sys.stderr.flush()
        try:
            with open("CONIN$") as f:
                return (f.readline() or "").strip()
        except OSError:
            return (sys.stdin.readline() or "").strip()
    with open("/dev/tty", "r+") as t:
        t.write(prompt)
        t.flush()
        return (t.readline() or "").strip()


# ------------------------------------------------------------------ codes
def new_code():
    return "".join(secrets.choice(ALPHA) for _ in range(8))


def norm_code(c):
    c = (c or "").strip().upper().replace("-", "").replace(" ", "")
    c = c.translate(str.maketrans("ILO", "110"))
    return c if re.fullmatch(r"[%s]{8}" % ALPHA, c) else None


def show_code(c):
    return c[:4] + "-" + c[4:]


# ------------------------------------------------------------------ mail.attach actions
_ADDR = re.compile(r"<([^<>]+)>")


def recipients(values):
    """to/cc/bcc flag values -> sorted unique lowercased addresses (the same rule lpmail uses for the hash)."""
    got = set()
    for v in values or ():
        for part in str(v).split(","):
            m = _ADDR.search(part)
            a = (m.group(1) if m else part).strip().lower()
            if a:
                got.add(a)
    return sorted(got)


def file_facts(path):
    real = os.path.realpath(path)
    st = os.stat(real)
    h = hashlib.sha256()
    n = 0
    with open(real, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            n += len(b)
            if n > HASH_CAP:
                raise out.Fail("usage", "%s is too big to attach" % path)
            h.update(b)
    return {"path": real, "name": os.path.basename(real), "size": st.st_size, "sha256": h.hexdigest(),
            "type": mimetypes.guess_type(real)[0] or "application/octet-stream"}


def mail_action(files, to=(), cc=(), bcc=(), account=""):
    facts = sorted((file_facts(p) for p in files), key=lambda x: x["path"])
    return {"account": (account or "").strip().lower(), "files": facts,
            "recipients": recipients(list(to) + list(cc) + list(bcc))}


def action_hash(scope, action):
    if scope == "mail.attach":
        body = {"v": V, "scope": scope, "account": action["account"],
                "files": [{"path": f["path"], "sha256": f["sha256"], "size": f["size"]} for f in action["files"]],
                "recipients": action["recipients"]}
    else:
        body = {"v": V, "scope": scope, "action": action}
    return hashlib.sha256(canon(body)).hexdigest()


def summary(scope, action, who):
    if scope == "mail.attach":
        return {"scope": scope, "files": [{k: f[k] for k in ("name", "path", "size", "type")} for f in action["files"]],
                "recipients": action["recipients"], "agent": who.get("label") or "agent"}
    return {"scope": scope, "action": action, "agent": who.get("label") or "agent"}


def _audit_files(action):
    return [{"name": f["name"], "path": f["path"], "size": f["size"]} for f in action.get("files") or []]


# ------------------------------------------------------------------ tokens
def _tokens_path():
    return os.path.join(root(), "tokens.json")


def tokens(include_bad=False):
    raw = _read(_tokens_path()) or []
    got = []
    for t in raw if isinstance(raw, list) else []:
        ok = sealed_ok(t)
        if ok or include_bad:
            got.append(dict(t, tampered=not ok))
    return got


def _save_tokens(lst):
    _write(_tokens_path(), canon([seal({k: v for k, v in t.items() if k not in ("tampered", "mac", "v")}) for t in lst
                                  if not t.get("tampered")]))


def parse_duration(s):
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", s or "")
    if not m:
        raise out.Fail("usage", "--expires takes 30m, 2h or 1d")
    n = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}[m.group(2)]
    if n <= 0 or n > TOKEN_MAX:
        raise out.Fail("usage", "--expires must be between 1 minute and 7 days")
    return n


def create_token(scope, folder, seconds, by):
    if scope not in SCOPES:
        raise out.Fail("usage", "unknown scope %s (known: %s)" % (out.shown_arg(scope), ", ".join(sorted(SCOPES))))
    real = os.path.realpath(os.path.abspath(os.path.expanduser(folder)))
    if not os.path.isdir(real):
        raise out.Fail("not_found", "no such folder: %s" % folder)
    from . import mailguard
    why = mailguard.name_reason(real) or mailguard.name_reason(os.path.join(real, "x"))
    if why:
        raise out.Fail("forbidden", "a token cannot cover %s (%s)" % (folder, why))
    home = os.path.realpath(os.path.expanduser("~"))
    if mailguard._rel(home, real) is not None or mailguard._norm(real) == mailguard._norm(os.path.abspath(os.sep)):
        raise out.Fail("forbidden", "a token cannot cover your whole home folder or the disk; pick the folder the agent works in")
    tid = secrets.token_hex(3)
    secret = "".join(secrets.choice("abcdefghijkmnpqrstuvwxyz23456789") for _ in range(32))
    now = int(time.time())
    t = {"id": tid, "scope": scope, "folder": real, "hash": hashlib.sha256(secret.encode()).hexdigest(), "tail4": secret[-4:],
         "created": now, "expires": now + seconds, "by": by, "revoked": False}
    lst = [x for x in tokens() if x["expires"] > now - 86400 or not x.get("revoked")]
    lst.append(t)
    _save_tokens(lst)
    audit("approval.token_created", scope=scope, token_id=tid, folder=real, expires=t["expires"], by=by)
    return "lpat_%s_%s" % (tid, secret), t


def shown(t):
    return "lpat_%s_…%s" % (t["id"], t.get("tail4", ""))


def revoke(tid):
    lst = tokens()
    hit = [t for t in lst if tid == "all" or t["id"] == tid]
    for t in hit:
        t["revoked"] = True
    _save_tokens(lst)
    for t in hit:
        audit("approval.token_revoked", token_id=t["id"], scope=t["scope"])
    return [t["id"] for t in hit]


def _token_check(scope, action, raw):
    """(token, None) when the token covers the action, else (None, reason)."""
    m = re.fullmatch(r"lpat_([0-9a-f]{6})_([a-z2-9]{32})", (raw or "").strip())
    if not m:
        return None, "not an lpc approval token"
    want = hashlib.sha256(m.group(2).encode()).hexdigest()
    now = time.time()
    for t in tokens():
        if t["id"] != m.group(1) or not hmac.compare_digest(t["hash"], want):
            continue
        if t.get("revoked"):
            return None, "token revoked"
        if t["expires"] <= now:
            return None, "token expired"
        if t["scope"] != scope:
            return None, "token is for %s" % t["scope"]
        from . import mailguard
        for f in action.get("files") or []:
            if mailguard._rel(f["path"], t["folder"]) is None:
                return None, "%s is outside the token's folder" % f["path"]
        return t, None
    return None, "unknown token"


# ------------------------------------------------------------------ sessions (accept-all)
def session_key(who=None, req=None):
    """The agent session an accept-all is bound to: M18's session id, else the asking agent process (name+pid+start)."""
    who = agent_info() if who is None else who
    if who.get("sid"):
        return re.sub(r"[^A-Za-z0-9_.-]", "_", str(who["sid"]))[:64]
    c = (req or {}).get("chain") or chain()
    for p, s, n in c:
        if AGENT_NAMES.match(n or ""):
            return "proc_%d_%s" % (p, hashlib.sha256(("%s" % s).encode()).hexdigest()[:8])
    rs = (req or {}).get("sid") or _getsid()
    return "tty_%s" % rs


def _session_live(rec):
    if not rec or rec.get("expires", 0) <= time.time():
        return False
    sid = rec.get("sid", "")
    if not sid.startswith(("proc_", "tty_", "page_")):
        try:
            from . import agentsess
            return bool(agentsess.alive(sid))
        except (ImportError, AttributeError):
            return _alive_fallback(sid)
    return True


def _alive_fallback(sid):
    """M18's agentsess.alive until it is on this branch: the session's run file exists and its relay or owner lives."""
    if not re.fullmatch(r"[0-9a-f]{32}", sid or ""):
        return False
    from . import paths
    d = _read(os.path.join(paths.home(), "run", "sess", sid, "session.json")) or {}
    for k in ("relay_pid", "owner_pid"):
        try:
            pid = int(d.get(k) or 0)
            if pid > 0 and IS_WIN:
                if pid in _win_table():       # os.kill(pid, 0) would end the process on Windows
                    return True
            elif pid > 0:
                os.kill(pid, 0)   # lpc-posix-ok: POSIX only (the Windows branch above asks the process table)
                return True
        except PermissionError:
            return True
        except (OSError, ValueError, TypeError):
            pass
    return False


# ------------------------------------------------------------------ the gate
def require(scope, action, grant=None, token=None):
    """Allow `action` for an agent, or raise. Returns {"how": "person"|"session"|"token"|"once", ...}.
    The caller ran the hard blocks first."""
    if is_person():
        return {"how": "person"}
    _prune()
    who = agent_info()
    h = action_hash(scope, action)
    files = _audit_files(action)
    rec = _get("sessions", session_key(who))
    if rec and rec.get("scope") == scope and _session_live(rec):
        audit("approval.used_session", scope=scope, hash=h, files=files, recipients=action.get("recipients"), session=rec["sid"])
        return {"how": "session", "code": _handoff(scope, h, "session")}
    token = token or os.environ.get("LPC_APPROVAL_TOKEN")
    if token:
        t, why = _token_check(scope, action, token)
        if t:
            audit("approval.used_token", scope=scope, hash=h, files=files, recipients=action.get("recipients"), token_id=t["id"])
            return {"how": "token", "token_id": t["id"], "code": _handoff(scope, h, "token")}
        audit("approval.token_refused", scope=scope, hash=h, reason=why)
    # an approved grant for this exact action (by code, or any approved one with this hash)
    d = root()
    names = [norm_code(grant)] if grant and norm_code(grant) else \
        [n[:-5] for n in os.listdir(os.path.join(d, "granted")) if n.endswith(".json")]
    now = time.time()
    for c in names:
        g = _get("granted", c)
        if not g or g.get("hash") != h or g.get("scope") != scope:
            continue
        if g.get("expires", 0) <= now:
            _rm("granted", c)
            continue
        try:
            os.rename(os.path.join(d, "granted", c + ".json"), os.path.join(d, "used", c + ".json"))
        except OSError:
            continue                       # another run took it first
        audit("approval.used_once", scope=scope, code=c, hash=h, files=files, recipients=action.get("recipients"))
        return {"how": "once", "code": c}
    for n in os.listdir(os.path.join(d, "denied")):
        g = _get("denied", n[:-5]) if n.endswith(".json") else None
        if g and g.get("hash") == h and g.get("expires", 0) > now:
            raise out.Fail("forbidden", "a person denied this (%s); it was not done" % show_code(g["code"]),
                           hint="ask the person; do not retry the same action", code=show_code(g["code"]), denied=True)
    # reuse a live pending code for the same action (an agent retrying does not pile up cards)
    for n in os.listdir(os.path.join(d, "pending")):
        p = _get("pending", n[:-5]) if n.endswith(".json") else None
        if p and p.get("hash") == h and p.get("expires", 0) > now:
            _needs(p)
    c = new_code()
    req = requester()
    req["session_key"] = session_key(who, req)      # what "Allow all for this session" binds to (page or lpc approve)
    p = {"code": c, "scope": scope, "hash": h, "summary": summary(scope, action, who), "requester": req,
         "created": int(now), "expires": int(now) + CODE_TTL}
    _put("pending", c, p)
    audit("approval.requested", scope=scope, code=c, hash=h, files=files, recipients=action.get("recipients"),
          agent=p["summary"]["agent"])
    _needs(p)


def _prune(age=86400):
    """Records older than a day in used/ done/ denied/ granted/ (all long expired) go."""
    d, cut = root(), time.time() - age
    for kind in ("used", "done", "denied", "granted"):
        try:
            for n in os.listdir(os.path.join(d, kind)):
                p = os.path.join(d, kind, n)
                try:
                    if os.lstat(p).st_mtime < cut:
                        os.unlink(p)
                except OSError:
                    pass
        except OSError:
            pass


def _handoff(scope, h, how):
    """A used grant for this exact action, for lpmail (0.1.2+) to take once more with --approval-grant CODE: lpc already
    allowed it (session or token), lpmail checks the same action hash and moves used/CODE to done/ (one use)."""
    c = new_code()
    now = int(time.time())
    _put("used", c, {"code": c, "scope": scope, "hash": h, "by": how, "at": now, "expires": now + 120})
    return c


def _needs(p):
    s = p["summary"]
    n = len(s.get("files") or [])
    what = "attaching %d file%s" % (n, "" if n == 1 else "s") if p["scope"] == "mail.attach" else SCOPES[p["scope"]].title
    code = show_code(p["code"])
    out.warn("A person must allow %s. Code %s (expires in %d min): lpc approve %s in your own terminal, or on the Mail page."
             % (what, code, max(1, int((p["expires"] - time.time()) // 60)), code))
    raise out.Fail("needs_confirm", "a person must allow %s" % what, hint="lpc approve %s" % code,
                   needs_confirm=s, code=code, expires=p["expires"],
                   approve="lpc approve %s (a person, in a terminal) or the Mail page" % code)


def _rm(kind, name):
    try:
        os.unlink(os.path.join(root(), kind, name + ".json"))
    except OSError:
        pass


def pending():
    now = time.time()
    got = []
    d = os.path.join(root(), "pending")
    for n in sorted(os.listdir(d)):
        if not n.endswith(".json"):
            continue
        p = _get("pending", n[:-5])
        if not p:
            continue
        if p.get("expires", 0) <= now:
            _rm("pending", n[:-5])
            audit("approval.expired", scope=p.get("scope"), code=p.get("code"))
            continue
        got.append(p)
    return got


def decide(code, decision, by):
    """decision: once | deny | session. The caller checked who is deciding."""
    if decision not in ("once", "deny", "session"):
        raise out.Fail("usage", "decision is once, deny or session")
    c = norm_code(code)
    p = _get("pending", c) if c else None
    if not p or p.get("expires", 0) <= time.time():
        raise out.Fail("not_found", "no such code waiting (wrong, used or expired): %s" % out.shown_arg(code or ""),
                       hint="lpc approvals pending")
    try:
        os.unlink(os.path.join(root(), "pending", c + ".json"))     # one decision per code
    except OSError:
        raise out.Fail("not_found", "that code was just decided")
    now = int(time.time())
    base = {"code": c, "scope": p["scope"], "hash": p["hash"], "by": by, "at": now}
    if decision == "deny":
        _put("denied", c, dict(base, expires=now + DENY_TTL))
        audit("approval.denied", scope=p["scope"], code=c, hash=p["hash"], by=by)
        return {"code": show_code(c), "decision": "deny"}
    _put("granted", c, dict(base, expires=now + GRANT_TTL))
    res = {"code": show_code(c), "decision": decision}
    if decision == "session":
        key = p["requester"].get("session_key") or session_key({"sid": p["requester"].get("agent_session")}, p["requester"])
        _put("sessions", key, {"sid": key, "scope": p["scope"], "by": by, "at": now, "expires": now + SESSION_TTL})
        res["session"] = key
    audit("approval.approved", scope=p["scope"], code=c, hash=p["hash"], by=by, decision=decision,
          files=p["summary"].get("files"), recipients=p["summary"].get("recipients"))
    return res


def session_grants():
    got = []
    d = os.path.join(root(), "sessions")
    for n in sorted(os.listdir(d)):
        if n.endswith(".json"):
            r = _get("sessions", n[:-5])
            if r and _session_live(r):
                got.append({k: r[k] for k in ("sid", "scope", "by", "at", "expires")})
    return got


def end_session(key):
    _rm("sessions", key)
    audit("approval.session_ended", session=key)
