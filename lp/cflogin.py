"""lp cloudflare login | status | logout | use: the user's OWN Cloudflare account, signed in with Cloudflare's own
wrangler OAuth (device code: a link and a code, no localhost callback, no API token to make).

The login lives where wrangler keeps it (this computer, or the user's machine). LogicPacks servers never see it.
lp reads a short-lived access token from `wrangler auth token` in-process when it calls the Cloudflare API for the user
(custom domains); it is never printed or stored by lp.

--json streams one JSON object per line (stable shape, for agents, the machine page and the Workspace):
  {"event": "login",     "state": "waiting",   "url": ..., "code": ..., "expires_in": 300, "message": ...}
  {"event": "status",    "state": "connected", "account": {"id": ..., "name": ...}, "accounts": [...], "email": ...}
  {"event": "status",    "state": "signed_out"}
  {"event": "progress",  "state": "starting",  "message": ...}
  {"event": "error",     "state": "failed",    "error": ..., "reason": ...}
reason is one of: node_missing (no Node/npx here), start_timeout (wrangler/npx printed nothing in LP_CF_START_TIMEOUT s,
default 60), link_timeout (no link in LP_CF_LINK_TIMEOUT s, default 180), timeout (another wrangler call took too long), failed.
Every error exits 1. npx runs in its own process group: on a timeout, Ctrl+C or an error lp ends npx and the npm/node it
started, and waits until they are gone.
The last line is always a "status" or "error" event (except `login --start`, which ends at "login").
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

from . import util
from .util import LpError

NODE_DIRS = ["/lpm/node/bin", os.path.expanduser("~/.logicpacks/node/bin")]   # /lpm/node: the machines' shared read-only Node + wrangler
STATE = "cloudflare-login.json"
URL_RE = re.compile(r"https://dash\.cloudflare\.com/oauth2/device/verify\S*")
CODE_RE = re.compile(r"enter the code:\s*\n\s*([A-Za-z0-9-]{4,})")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TTL = 300
START_TIMEOUT = 60    # s until wrangler (or npx, which first downloads it) prints anything; LP_CF_START_TIMEOUT overrides
LINK_TIMEOUT = 180    # s until the link and code are there; LP_CF_LINK_TIMEOUT overrides
NO_NODE = "Node.js is needed for the Cloudflare sign-in (wrangler): install Node 20+ (https://nodejs.org), then run this again"


class CfError(LpError):
    """An LpError with a stable reason for --json (node_missing, start_timeout, link_timeout, timeout, failed)."""
    def __init__(self, msg, reason="failed"):
        super().__init__(msg)
        self.reason = reason


def _secs(name, default):
    """A timeout in seconds from the environment (a positive number), else the default."""
    try:
        v = float(os.environ.get(name) or default)
    except ValueError:
        return default
    return v if v > 0 else default
URL_OK = re.compile(r"https://dash\.cloudflare\.com/oauth2/device/verify(\?[A-Za-z0-9_=&%.-]*)?")
CODE_OK = re.compile(r"[A-Za-z0-9-]{4,16}")
# --new: wrangler runs under this small helper, which hands lp the link and code through a pipe (nothing another program can write)
# and then keeps the sign-in going after lp has returned, copying wrangler's output into the log for `status`.
DRAIN = r"""
import json, os, re, signal, subprocess, sys
log, argv = sys.argv[1], sys.argv[2:]
p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
signal.signal(signal.SIGTERM, lambda *a: (p.terminate(), sys.exit(0))) if hasattr(signal, "SIGTERM") else None
ansi, txt, told = re.compile(r"\x1b\[[0-9;]*[A-Za-z]"), "", False
with open(log, "a") as f:
    for raw in iter(p.stdout.readline, b""):
        line = raw.decode("utf-8", "replace"); f.write(line); f.flush(); txt += ansi.sub("", line)
        u = re.search(r"https://dash\.cloudflare\.com/oauth2/device/verify\S*", txt)
        c = re.search(r"enter the code:\s*\n\s*([A-Za-z0-9-]{4,})", txt)
        if not told and u and c:
            try:
                sys.stdout.write(json.dumps({"url": u.group(0), "code": c.group(1)}) + "\n"); sys.stdout.flush(); sys.stdout.close()
            except OSError:
                pass
            told = True
p.wait()
"""


def _home():
    return os.environ.get("LP_HOME") or os.path.expanduser("~/.logicpacks")


def _state_path():
    return os.path.join(_home(), STATE)


# wrangler keeps its sign-in for the whole computer (~/.config/.wrangler), not per LogicPacks home. lp uses it in one LogicPacks home only
# after a yes in that home: `lp cloudflare login` (also when wrangler is already signed in), the machine page's Cloudflare card,
# or LP_CLOUDFLARE_WRANGLER=1. Without it two LogicPacks accounts on one computer would share one Cloudflare account
# (r2-deploy-cloudflare-wrangler-fallback-no-optin). An API token in CLOUDFLARE_API_TOKEN is its own yes.
USE = "cloudflare-use.json"
NOT_HERE = ("this computer has a Cloudflare sign-in (wrangler), but this LogicPacks home has not been allowed to use it: "
            "run `lp cloudflare login` to use it here")


def _use_path():
    return os.path.join(_home(), USE)


def allowed():
    """True when this LogicPacks home may use wrangler's sign-in on this computer."""
    if os.environ.get("CLOUDFLARE_API_TOKEN"):
        return True
    if (os.environ.get("LP_CLOUDFLARE_WRANGLER") or "").strip().lower() in ("1", "yes", "true", "on"):
        return True
    return os.path.isfile(_use_path())


def allow(how):
    try:
        _write(_use_path(), {"t": time.time(), "how": how})
    except OSError:
        pass


def _held_back():
    """wrangler is signed in on this computer, but this home has no yes for it."""
    return not allowed() and bool(wrangler_config())


def _not_here():
    return {"event": "status", "state": "signed_out", "wrangler_here": True, "message": NOT_HERE}


def env():
    e = dict(os.environ, WRANGLER_SEND_METRICS="false", WRANGLER_HIDE_BANNER="true", NO_COLOR="1", FORCE_COLOR="0")
    path = e.get("PATH", "")
    for d in NODE_DIRS:
        if os.path.isdir(d) and d not in path.split(os.pathsep):
            path = path + os.pathsep + d
    e["PATH"] = path
    return e


_WR = None


def wrangler():
    """The wrangler command: LP_WRANGLER, the machines' shared copy, one on PATH that knows --device, else npx wrangler@4."""
    global _WR
    if _WR:
        return _WR
    e = env()
    cands = []
    if os.environ.get("LP_WRANGLER"):
        cands.append(os.environ["LP_WRANGLER"].split())
    for d in NODE_DIRS:
        if os.path.exists(os.path.join(d, "wrangler")):   # our own copy: known to have --device, no probe (slow machines)
            _WR = [os.path.join(d, "wrangler")]
            return _WR
    w = shutil.which("wrangler", path=e["PATH"])
    if w:
        cands.append([w])
    for c in cands:
        try:
            rc, o, er = _call(c + ["login", "--help"], 60)
            if "--device" in o + er:
                _WR = c
                return c
        except LpError:
            continue
    npx = shutil.which("npx", path=e["PATH"]) or shutil.which("npx.cmd", path=e["PATH"])
    if npx:
        _WR = [npx, "--yes", "wrangler@4"]
        return _WR
    raise CfError(NO_NODE, "node_missing")


def _group_kw():
    """Popen options for a child that leads its own process group, so npx and the npm/node it starts end together."""
    return {"creationflags": 0x00000200} if util.IS_WIN else {"start_new_session": True}   # CREATE_NEW_PROCESS_GROUP


def _popen(cmd, **kw):
    try:
        return subprocess.Popen(cmd, env=env(), stdin=subprocess.DEVNULL, **kw)
    except OSError as e:   # npx/node (or LP_WRANGLER) missing, or not runnable
        raise CfError("%s (%s: %s)" % (NO_NODE, os.path.basename(cmd[0]), e.strerror or e), "node_missing")


def _call(cmd, timeout):
    """Run cmd in its own process group; on a timeout, Ctrl+C or an error the whole group is ended and waited on."""
    p = _popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace", **_group_kw())
    try:   # wrangler writes UTF-8 (also emoji), whatever the code page of this computer is
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(p.pid, p)
        raise CfError("wrangler %s took too long (over %d s); stopped it and what it started" % (" ".join(cmd[-2:]), timeout), "timeout")
    except BaseException:
        _kill_tree(p.pid, p)
        raise
    return p.returncode, out, err


def _run(args, timeout=90):
    return _call(wrangler() + args, timeout)


def _json_out(txt):
    i = txt.find("{")
    if i < 0:
        return None
    try:
        return json.loads(txt[i:txt.rfind("}") + 1])
    except ValueError:
        return None


def _alive(pid):
    if pid in _PROCS:   # started by this lp: poll() also reaps it when it ended
        return _PROCS[pid].poll() is None
    if not util.pid_alive(pid):   # not os.kill(pid, 0): on Windows signal 0 is CTRL_C_EVENT and interrupts lp itself
        return False
    try:   # a finished child that nobody reaped is a zombie: count it as gone
        with open("/proc/%d/stat" % pid) as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def _bg_kw():
    """Popen options for a process that outlives lp (Windows: no console window, and Ctrl+C in lp does not reach it)."""
    return {"creationflags": 0x08000000 | 0x00000200} if util.IS_WIN else {"start_new_session": True}


_PROCS = {}   # pid -> Popen of the sign-ins started by this lp (reaped when they are stopped)


def _kill_tree(pid, proc=None, grace=3.0):
    """End pid and everything it started (npx -> npm -> node; on Windows wrangler is a .cmd that starts node) and wait
    until they are gone: TERM to the process group, KILL after grace s. pid must lead its own group (_group_kw/_bg_kw)."""
    proc = proc or _PROCS.get(pid)
    with _quiet_signals():   # a second Ctrl-C or a SIGTERM while the kill runs must not leave the group half-killed
        try:
            _kill_group(pid, proc, grace)
        finally:
            _close_later(proc)


def _close_later(proc):
    """Close the child's pipes without ever waiting: a reader thread blocked in readline() holds the file's lock, and a
    process that left the group (setsid, a daemon) can keep the pipe open for minutes, so close() would wait that long.
    The close runs in a daemon thread and happens as soon as the reader lets go (never os.close(fd): the number could be
    reused while the reader is still blocked on it)."""
    fs = [f for f in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)) if f is not None]
    if not fs:
        return

    def close():
        for f in fs:
            try:
                f.close()
            except (OSError, ValueError):
                pass
    import threading
    threading.Thread(target=close, daemon=True, name="lp-close-pipes").start()


class _quiet_signals:
    """Ignore SIGINT/SIGTERM/SIGHUP while a process group is being ended (main thread only; elsewhere a no-op), then put
    the handlers back. lp is already stopping: a signal that comes in meanwhile changes nothing."""
    SIGS = ("SIGINT", "SIGTERM", "SIGHUP")

    def __enter__(self):
        self.old = {}
        import threading
        if threading.current_thread() is not threading.main_thread():
            return self
        for n in self.SIGS:
            sig = getattr(signal, n, None)
            if sig is None:
                continue
            try:
                self.old[sig] = signal.signal(sig, signal.SIG_IGN)
            except (OSError, ValueError, TypeError):
                pass
        return self

    def __exit__(self, *exc):
        for sig, h in self.old.items():
            try:
                signal.signal(sig, h if h is not None else signal.SIG_DFL)
            except (OSError, ValueError, TypeError):
                pass
        return False


def _kill_group(pid, proc, grace):
    if util.IS_WIN:
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            if proc:
                proc.wait(10)
        except subprocess.TimeoutExpired:
            pass
        _PROCS.pop(pid, None)
        return

    def gone():
        try:   # reap the leader if it is our child: an unreaped zombie keeps its group alive
            if proc is not None:
                proc.poll()
            else:
                os.waitpid(pid, os.WNOHANG)
        except OSError:
            pass
        try:
            os.killpg(pid, 0)
            return False
        except ProcessLookupError:
            return True
        except OSError:
            return True

    try:
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(pid, sig)
            except ProcessLookupError:   # the group is gone (never signal a bare pid: it may belong to someone else now)
                return
            except OSError:
                pass
            end = time.time() + wait
            while time.time() < end:
                if gone():
                    return
                time.sleep(0.05)
    finally:
        if proc is not None:
            try:
                proc.wait(1)
            except subprocess.TimeoutExpired:
                pass
        _PROCS.pop(pid, None)


def _stop(pid):
    """End the sign-in and what it started."""
    _kill_tree(pid)


def _read(p, default=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(p, d):
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, p)


def _rm(*ps):
    for p in ps:
        try:
            if p:
                os.remove(p)
        except OSError:
            pass


def _cache_path():
    return os.path.join(_home(), "cloudflare-account.json")


def _out_marker():
    return os.path.join(_home(), "cloudflare-logout.pid")


def _logtxt(s):
    try:
        with open(s["log"], encoding="utf-8", errors="replace") as f:
            return ANSI.sub("", f.read())
    except (OSError, KeyError, TypeError):
        return ""


def _sane(url, code):
    """Only a Cloudflare device page and a code of the expected form are ever shown or passed on."""
    return isinstance(url, str) and isinstance(code, str) and bool(URL_OK.fullmatch(url)) and bool(CODE_OK.fullmatch(code))


def _pending():
    """The sign-in started here and still running: {pid, log, started, expires, url?, code?} (url/code read from its log).
    A file whose link or code is not Cloudflare's own form is thrown away (nothing is stopped for it)."""
    s = _read(_state_path())
    if not isinstance(s, dict) or not isinstance(s.get("pid"), int) or not _alive(s["pid"]) or time.time() > s.get("expires", 0):
        return None
    if s.get("code") or s.get("url"):
        if not _sane(s.get("url"), s.get("code")):
            _drop_pending(kill=False)
            return None
        return s
    txt = _logtxt(s)
    u, c = URL_RE.search(txt), CODE_RE.search(txt)
    if u and c and _sane(u.group(0), c.group(1)):
        s.update(url=u.group(0), code=c.group(1), expires=time.time() + TTL)
        _write(_state_path(), s)
    return s


def _ours(pid):
    """True only for a process that is really a wrangler sign-in (or lp's helper for it) of this user: a pid in a file is not enough."""
    if util.IS_WIN:
        return pid in _STARTED
    try:
        r = subprocess.run(["ps", "-o", "uid=,args=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    uid, _, args = r.stdout.strip().partition(" ")
    return r.returncode == 0 and uid.strip() == str(os.getuid()) and "wrangler" in args and "login" in args


_STARTED = set()


def _drop_pending(kill=True):
    s = _read(_state_path())
    s = s if isinstance(s, dict) else {}
    if kill and isinstance(s.get("pid"), int) and _alive(s["pid"]) and _ours(s["pid"]):
        _stop(s["pid"])
    log = s.get("log")
    _rm(_state_path(), log if isinstance(log, str) and os.path.dirname(os.path.abspath(log)) == os.path.abspath(_home()) else None)


def wrangler_config():
    """wrangler's own sign-in file (it holds the user's OAuth tokens; lp only checks that it is there)."""
    h = os.path.expanduser("~")
    xdg = os.environ.get("XDG_CONFIG_HOME") or (
        os.path.join(os.environ.get("APPDATA") or os.path.join(h, "AppData", "Roaming"), "xdg.config") if util.IS_WIN else os.path.join(h, ".config"))
    for p in (os.path.join(xdg, ".wrangler", "config", "default.toml"),
              os.path.join(h, "Library", "Preferences", ".wrangler", "config", "default.toml"),
              os.path.join(h, ".wrangler", "config", "default.toml")):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                if "refresh_token" in f.read():
                    return p
        except OSError:
            continue
    return None


def account_pick(accounts):
    want = util.config().get("cloudflare_account")
    for a in accounts:
        if want and want in (a.get("id"), a.get("name")):
            return a
    return accounts[0] if accounts else None


def whoami():
    """Ask wrangler (slow on small machines: 10-30 s). {"state": "connected", account, accounts, email} or signed_out.
    Caches the answer for the fast status. Not in a LogicPacks home without a yes for wrangler's sign-in (allowed())."""
    if not allowed():
        _rm(_cache_path())
        return _not_here() if wrangler_config() else {"event": "status", "state": "signed_out"}
    code, out, err = _run(["whoami", "--json"], timeout=120)
    d = _json_out(out) or {}
    if not d.get("loggedIn"):
        _rm(_cache_path())
        return {"event": "status", "state": "signed_out"}
    accs = [{"id": a.get("id"), "name": a.get("name")} for a in d.get("accounts") or []]
    src = "api token in the environment" if d.get("authType") and "OAuth" not in d["authType"] else "wrangler login"
    st = {"event": "status", "state": "connected", "account": account_pick(accs), "accounts": accs, "email": d.get("email"), "source": src}
    _write(_cache_path(), dict(st, checked=time.time()))
    return st


def _refresh_bg():
    """Refresh the cached account in the background (one at a time)."""
    lock = os.path.join(_home(), "cloudflare-refresh.pid")
    old = _read(lock, {})
    if old.get("pid") and _alive(old["pid"]) and time.time() - old.get("t", 0) < 180:
        return
    f = os.path.abspath(__file__)
    e = dict(os.environ)
    argv = list(util.lp_command())   # the zipapp itself (also when it runs from its unpacked copy), or python -m lp
    if argv[-2:] == ["-m", "lp"]:
        e["PYTHONPATH"] = os.path.dirname(os.path.dirname(f)) + os.pathsep + e.get("PYTHONPATH", "")
    argv += ["cloudflare", "status", "--refresh", "--json"]
    try:
        pr = subprocess.Popen(argv, env=e, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              close_fds=True, **_bg_kw())
        _write(lock, {"pid": pr.pid, "t": time.time()})
    except OSError:
        pass


def _waiting(p):
    if not p.get("code"):
        return {"event": "progress", "state": "starting", "message": "starting the Cloudflare sign-in", "elapsed": int(time.time() - p["started"])}
    return {"event": "login", "state": "waiting", "url": p["url"], "code": p["code"], "url_complete": _complete(p["url"], p["code"]),
            "expires_in": max(0, int(p["expires"] - time.time())), "message": _ask(p["url"], p["code"])}


def _complete(url, code):
    return "%s?user_code=%s" % (url, code)


def status(refresh=False):
    """Fast: from files only (no wrangler). refresh=True asks wrangler (and updates the cache)."""
    p = _pending()
    if p:
        return _waiting(p)
    s, ok = _read(_state_path()), False
    if s:   # a sign-in that ended: approved, or not
        txt = _logtxt(s)
        _rm(_state_path(), s.get("log"))
        ok = "Successfully logged in" in txt
        if ok:
            allow("lp cloudflare login")      # the sign-in started from this home: its yes
        if not ok and not wrangler_config():
            why = "the code expired before it was approved" if time.time() > s.get("expires", 0) else \
                (re.sub(r"\s+", " ", txt.strip())[-300:] or "the sign-in did not finish")
            return {"event": "error", "state": "failed", "error": why}
        _rm(_cache_path())
    lo = _read(_out_marker(), {})
    if lo.get("pid") and _alive(lo["pid"]):
        return {"event": "status", "state": "signed_out"}
    if _held_back():
        _rm(_cache_path())
        return _not_here()
    if refresh:
        return whoami()
    if ok or os.environ.get("CLOUDFLARE_API_TOKEN") or wrangler_config():
        c = _read(_cache_path())
        if c and time.time() - c.get("checked", 0) < 6 * 3600:
            c.pop("checked", None)
            return c
        _refresh_bg()
        if c:
            c.pop("checked", None)
            return c
        return {"event": "status", "state": "connected", "account": None, "accounts": [], "checking": True,
                "message": "connected; reading the account name"}
    return {"event": "status", "state": "signed_out"}


def _fresh_oauth():
    """The access token wrangler itself saved (its config file) while it has more than 2 minutes left, else None.
    Saves starting wrangler (1-10 s, more on a small workspace) for every Cloudflare call."""
    if os.environ.get("CLOUDFLARE_API_TOKEN"):
        return None
    p = wrangler_config()
    if not p:
        return None
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            txt = f.read()
        tok = re.search(r'^\s*oauth_token\s*=\s*"([^"]+)"', txt, re.M)
        exp = re.search(r'^\s*expiration_time\s*=\s*"([^"]+)"', txt, re.M)
        if not tok or not exp:
            return None
        import calendar
        t = calendar.timegm(time.strptime(exp.group(1).split(".")[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S"))
        return tok.group(1) if t - time.time() > 120 else None
    except (OSError, ValueError):
        return None


def token():
    """A short-lived Cloudflare access token from the user's wrangler login (refreshed by wrangler). Never printed."""
    if not allowed():
        raise LpError(NOT_HERE if wrangler_config() else "not signed in to Cloudflare: run `lp cloudflare login`")
    t = _fresh_oauth()
    if t:
        return t
    code, out, err = _run(["auth", "token", "--json"], timeout=120)
    d = _json_out(out) or {}
    if not d.get("token"):
        raise LpError("not signed in to Cloudflare: run `lp cloudflare login`")
    return d["token"]


ASK = ("Ask the user to open %s (the code %s is filled in), press Continue, then Authorize on the Cloudflare page "
       "(Cloudflare sign-in, 5 minutes).")


def _ask(url, code):
    return ASK % (_complete(url, code), code)


class Out:
    def __init__(self, as_json):
        self.json = as_json

    def __call__(self, ev, text=None):
        if self.json:
            sys.stdout.write(json.dumps(ev) + "\n")
        else:
            t = text if text is not None else _text(ev)
            if t:
                sys.stdout.write(t + "\n")
        sys.stdout.flush()


def _text(ev):
    s = ev.get("state")
    if ev.get("event") == "login":
        return ("Ask the user to open this link and approve: %s\n  code: %s (filled in; they press Continue, then Authorize; "
                "expires in %d min)" % (ev.get("url_complete") or ev["url"], ev["code"], max(1, ev.get("expires_in", 300) // 60)))
    if s == "connected":
        a = ev.get("account") or {}
        if not a:
            return "Cloudflare: connected (account name not read yet)"
        more = "" if len(ev.get("accounts") or []) < 2 else "   (%d accounts; pick one: lp cloudflare use <id or name>)" % len(ev["accounts"])
        return "Cloudflare: connected, account %s (%s)%s" % (a.get("name"), a.get("id"), more)
    if s == "signed_out":
        return "Cloudflare: not connected here (%s)" % ("this computer has a wrangler sign-in; `lp cloudflare login` uses it for this "
                                                     "LogicPacks home" if ev.get("wrangler_here") else "lp cloudflare login")
    if s == "failed":
        return "Cloudflare: %s" % ev.get("error")
    return ev.get("message")


def spawn_login():
    """Start a device-code sign-in in the background and return at once (the pending file has url/code once wrangler printed them)."""
    p = _pending()
    if p:
        return p
    _drop_pending()
    _rm(_out_marker())
    os.makedirs(_home(), mode=0o700, exist_ok=True)
    log = os.path.join(_home(), "cloudflare-login.log")
    cmd = wrangler() + ["login", "--device", "--browser=false"]
    lf = open(log, "w")
    try:
        pr = _popen(cmd, stdout=lf, stderr=subprocess.STDOUT, close_fds=True, **_bg_kw())
    finally:
        lf.close()
    _PROCS[pr.pid] = pr
    _STARTED.add(pr.pid)
    s = {"pid": pr.pid, "log": log, "started": time.time(), "expires": time.time() + TTL + _link_timeout()}   # + time to print the link
    _write(_state_path(), s)
    return s


def _link_timeout():
    return max(_secs("LP_CF_LINK_TIMEOUT", LINK_TIMEOUT), _secs("LP_CF_START_TIMEOUT", START_TIMEOUT))


def _log_size(log):
    try:
        return os.path.getsize(log)
    except OSError:
        return 0


def _too_slow(s, t0):
    """None while the sign-in may still print its link, else the CfError for the wait that ran out."""
    el, first = time.time() - t0, _secs("LP_CF_START_TIMEOUT", START_TIMEOUT)
    if el > first and not _log_size(s.get("log")):
        return CfError("wrangler printed nothing in %d s (a first run downloads wrangler with npx: is npm's registry reachable?); "
                       "stopped npx and what it started. To wait longer: LP_CF_START_TIMEOUT=<seconds>" % first, "start_timeout")
    if el > _link_timeout():
        return CfError("wrangler login gave no Cloudflare link in %d s; stopped it and what it started. To wait longer: "
                       "LP_CF_LINK_TIMEOUT=<seconds>. Its output: %s" % (_link_timeout(), _logtxt(s).strip()[-600:]), "link_timeout")
    return None


def _abort(s, proc=None):
    """The sign-in being started here failed or was interrupted: end it with everything it started, forget it."""
    _kill_tree(s["pid"], proc)
    _drop_pending(kill=False)


def spawn_new(out):
    """A new sign-in that never takes over a waiting one: link and code come only through a pipe from the wrangler process
    started here (via the DRAIN helper), never from a file."""
    _drop_pending()
    _rm(_out_marker())
    os.makedirs(_home(), mode=0o700, exist_ok=True)
    log = os.path.join(_home(), "cloudflare-login.log")
    _rm(log)
    cmd = wrangler()
    # the helper leads a new process group; wrangler, npx and the npm/node they start stay in it, so one kill ends them all
    pr = _popen([sys.executable, "-c", DRAIN, log] + cmd + ["login", "--device", "--browser=false"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True, **_bg_kw())
    _STARTED.add(pr.pid)
    _PROCS[pr.pid] = pr
    s = {"pid": pr.pid, "log": log, "started": time.time(), "expires": time.time() + TTL + _link_timeout()}
    try:
        _write(_state_path(), s)
        import threading
        got = []
        th = threading.Thread(target=lambda: got.append(pr.stdout.readline()), daemon=True)
        th.start()
        t0, said = time.time(), False
        while th.is_alive():      # a first npx run downloads wrangler first
            err = _too_slow(s, t0)
            if err:
                raise err
            if not said and time.time() - t0 > 4:
                out({"event": "progress", "state": "starting", "message": "starting the Cloudflare sign-in (a first run downloads wrangler)"})
                said = True
            th.join(0.3)
        try:
            d = json.loads(got[0]) if got and got[0] else {}
        except ValueError:
            d = {}
        if not _sane(d.get("url"), d.get("code")):
            raise CfError("wrangler login gave no Cloudflare link: %s" % (_logtxt(s).strip()[-600:] or "it ended without output"))
    except BaseException:
        _abort(s, pr)
        raise
    s.update(url=d["url"], code=d["code"], expires=time.time() + TTL)
    _write(_state_path(), s)
    return s


def start_login(out, new=False):
    """Start (or, without new, reuse) the sign-in and wait until wrangler printed the link and code."""
    if new:
        return spawn_new(out)
    p = spawn_login()
    if p.get("code"):
        return p
    t0, said = p.get("started") or time.time(), False
    try:
        while True:   # a first npx run downloads wrangler first
            p2 = _pending()
            if p2 and p2.get("code"):
                return p2
            if not p2:
                raise CfError("wrangler login ended before it gave a link: %s" % (_logtxt(p).strip()[-600:] or "no output"))
            err = _too_slow(p, t0)
            if err:
                raise err
            if not said and time.time() - t0 > 4:
                out({"event": "progress", "state": "starting", "message": "starting the Cloudflare sign-in (a first run downloads wrangler)"})
                said = True
            time.sleep(0.3)
    except BaseException:
        if _alive(p["pid"]) and (p["pid"] in _STARTED or _ours(p["pid"])):
            _abort(p)
        else:
            _drop_pending(kill=False)
        raise


def wait_login(out, p):
    while _alive(p["pid"]) and time.time() < p["expires"] + 5:
        time.sleep(1)
    st = status()
    if st["state"] == "connected" and not st.get("account"):
        st = whoami()
    return st


def ensure(out, wait=True):
    """For deploy/domain commands: connected status, or start the sign-in, print the link and wait for it. wrangler's sign-in on
    this computer is never taken over quietly: without a yes in this home it stops and says how."""
    st = status()
    if st.get("wrangler_here"):
        raise LpError(NOT_HERE)
    if st["state"] == "connected" and st.get("account"):
        return st
    if st["state"] == "connected":
        st = whoami()
        if st["state"] == "connected":
            return st
    p = start_login(out)
    out(_waiting(p))
    if not wait:
        raise LpError("Cloudflare sign-in started; run the command again after the user approved", code=3)
    st = wait_login(out, p)
    if st["state"] != "connected":
        raise LpError("Cloudflare: %s" % st.get("error"))
    out(st)
    return st


def logout(bg=False):
    """Sign out here: stop a pending sign-in, revoke wrangler's token (wrangler logout) and forget the cached account.
    bg=True returns at once (the machine page); wrangler logout finishes in the background."""
    _drop_pending()
    _rm(_cache_path(), _use_path())
    cfg = util.config()
    if cfg.pop("cloudflare_account", None):
        util.save_config(cfg)
    if not wrangler_config():
        return
    if bg:
        try:
            pr = subprocess.Popen(wrangler() + ["logout"], env=env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, close_fds=True, **_bg_kw())
            _write(_out_marker(), {"pid": pr.pid, "t": time.time()})
        except (OSError, LpError):
            pass
    else:
        _run(["logout"], timeout=120)
        _rm(_out_marker())


def card(action):
    """The machine page's Cloudflare card: one JSON line, never waits on wrangler (status from files, login and logout
    start in the background). Called as: python3 -c "...cflogin.card('<action>')" with the lp zipapp on sys.path."""
    try:
        if action == "login":
            if wrangler_config():
                allow("machine page")        # the person pressed Connect on this machine's Cloudflare card
            st = status()
            if st["state"] not in ("connected",):
                spawn_login()
                st = status()
        elif action == "logout":
            logout(bg=True)
            st = {"event": "status", "state": "signed_out"}
        else:
            st = status()
    except LpError as e:
        st = {"event": "error", "state": "failed", "error": str(e), "reason": getattr(e, "reason", "failed")}
    st.pop("email", None)
    sys.stdout.write(json.dumps(st) + "\n")
    sys.stdout.flush()


def cmd(a):
    out = Out(getattr(a, "json", False))
    c = a.cfcmd or "status"
    try:
        if c == "status":
            out(status(refresh=getattr(a, "refresh", False)))
            return 0
        if c == "logout":
            logout()
            out({"event": "status", "state": "signed_out"}, "Cloudflare: signed out here (wrangler logout)")
            return 0
        if c == "use":
            st = whoami()
            if st["state"] != "connected":
                raise LpError(NOT_HERE if st.get("wrangler_here") else "not signed in to Cloudflare: run `lp cloudflare login`")
            hit = [x for x in st["accounts"] if a.account in (x["id"], x["name"])]
            if not hit:
                raise LpError("no account %r; you have: %s" % (a.account, ", ".join("%s (%s)" % (x["name"], x["id"]) for x in st["accounts"])))
            cfg = util.config()
            cfg["cloudflare_account"] = hit[0]["id"]
            util.save_config(cfg)
            st["account"] = hit[0]
            _write(_cache_path(), dict(st, checked=time.time()))
            out(st)
            return 0
        # login: an explicit yes for this home to use wrangler's sign-in on this computer (already there, or the one started now)
        if not a.wait_only and not a.force and not getattr(a, "new", False) and wrangler_config():
            allow("lp cloudflare login")
        if a.wait_only:
            p = _pending()
            if not p:
                st = status()
                if st["state"] == "connected" and not st.get("account"):
                    st = whoami()
                out(st)
                return 0 if st["state"] in ("connected", "signed_out") else 1
        else:
            new = getattr(a, "new", False)
            if a.force:
                _drop_pending()
            elif not new:
                st = status()
                if st["state"] == "connected":
                    out(st if st.get("account") else whoami())
                    return 0
            p = start_login(out, new=new or a.force)
            out(_waiting(p))
            if a.start:
                return 0
        st = wait_login(out, p)
        out(st)
        return 0 if st["state"] == "connected" else 1
    except LpError as e:
        out({"event": "error", "state": "failed", "error": str(e), "reason": getattr(e, "reason", "failed")})
        return 1


def add_parsers(sub):
    x = sub.add_parser("cloudflare", help="your own Cloudflare account (wrangler sign-in: a link and a code, no token): "
                                          "login | status | logout | use <account>",
                       description=__doc__, formatter_class=__import__("argparse").RawDescriptionHelpFormatter)
    x.set_defaults(fn=cmd, cfcmd=None, json=False)
    s = x.add_subparsers(dest="cfcmd")
    for n, h in (("login", "print a Cloudflare link + code for the user, wait until they approve"),
                 ("status", "connected account (or the pending link)"), ("logout", "sign out here (wrangler logout)"),
                 ("use", "pick the account lp uses when you have several")):
        y = s.add_parser(n, help=h)
        y.add_argument("--json", action="store_true", help="one JSON event per line")
        y.set_defaults(fn=cmd)
        if n == "status":
            y.add_argument("--refresh", action="store_true", help="ask Cloudflare now (slow on small workspaces) instead of the cached answer")
        if n == "login":
            y.add_argument("--start", action="store_true", help="print the link and return; the sign-in keeps waiting in the background")
            y.add_argument("--wait", dest="wait_only", action="store_true", help="wait for a sign-in started with --start")
            y.add_argument("--force", action="store_true", help="sign in again even when connected (implies --new)")
            y.add_argument("--new", action="store_true", help="always a new sign-in: never shows the link of one that is already waiting; "
                                                              "the link and code come straight from the sign-in started now")
        if n == "use":
            y.add_argument("account", help="account id or name")
