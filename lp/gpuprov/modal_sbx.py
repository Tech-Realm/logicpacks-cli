"""Modal GPU sandboxes as ssh boxes, on the user's own Modal account (own token), duck-typed to
lp.gpurent.providers.RentalProvider.

Modal has no ssh boxes. This adapter makes one: a Modal Sandbox with the chosen GPU, an image with openssh-server, the
user's public key in /root/.ssh/authorized_keys, sshd on port 22 behind Modal's unencrypted TCP tunnel, and Modal's own
sandbox timeout as the hard deadline (it ends the box even if this computer is off).

    p = ModalSandboxRental()           # drives the optional `modal` package (pip install modal; modal token new)
    p.ready()                          -> (True, "") or (False, how to fix it)
    p.offers("H100", disk_gb=30)       -> [offer], cheapest first; LIST prices from the table below, billed per second by Modal.
                                          A GPU Modal does not have (RTX4090) gives [] and p.note names the nearest Modal GPUs.
    p.rent(rec, offer, pub, opts)      -> creates the sandbox, tagged at creation (lpc=1, lpc_id, lpc_owner, lpc_gpu,
                                          lpc_start, lpc_deadline); sets rec["provider_id"]; writes a rent event to the
                                          spend ledger. opts["idle_minutes"] > 0 starts an idle guard in the sandbox: no
                                          signed-in ssh session for that long ends sshd, and with it the sandbox.
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)              -> checks the idle guard is alive (raises LpError if not, so the session stops it)
    p.stop(rec)                        -> terminates; returns only once Modal says the sandbox has ended (raises otherwise)
    p.gone(rec)                        -> True when the sandbox has ended or Modal no longer knows it
    p.adopt()                          -> notes; puts sandboxes tagged lpc (this computer's owner id) that no record knows back
                                          into the records, merged into the record of that id when it still exists
Every failure is an LpError with plain words (Modal down: "Modal did not answer: ..."), never a raw modal exception.

Fail fast when Modal is down (the modal package alone retries for about 56 s per call):
  - before the first call (and again after REACH_OK_S) a plain TCP connect to Modal's server (MODAL_SERVER_URL, else
    the profile's server_url, else api.modal.com:443) must answer within CONNECT_TIMEOUT_S (3 s, DNS included);
  - every call has a deadline (CALL_DEADLINE_S; CREATE_DEADLINE_S for create, which may build the image first);
  - an unreachable server, a connection error or a missed deadline opens a circuit breaker for BREAKER_S (60 s), kept
    in LP_HOME/gpuprov-modal-down.json so the next lpc command also fails at once instead of waiting again;
    a call that answers closes it. All of these raise ModalUnreachable ("Modal unreachable: ..."), exit code 12
    (network, lpc's exit table). Env overrides: LPC_MODAL_CONNECT_TIMEOUT_S, LPC_MODAL_CALL_DEADLINE_S,
    LPC_MODAL_CREATE_DEADLINE_S, LPC_MODAL_BREAKER_S.

Every Modal call goes through ModalApi (a thin wrapper); tests pass a fake one. The `modal` package is imported lazily
and is NOT a dependency of logicpacks. The Modal token stays in Modal's own config (~/.modal.toml or MODAL_TOKEN_ID /
MODAL_TOKEN_SECRET): this module never reads or prints it.
Read-only CLI for agents and checks:  python -m lp.gpuprov.modal_sbx ready|offers [GPU]|ping|status SANDBOX_ID
                                      [--limit N] [--json]
Exit codes: 0 ok, 1 not ready / error, 2 bad input (a GPU Modal does not have), 6 no such sandbox,
12 Modal unreachable (network).
"""
import json
import math
import os
import re
import shlex
import socket
import sys
import threading
import time
from urllib.parse import urlparse

from .. import util
from ..util import LpError

NAME = "modal"
APP = "lpc-gpu"
MAX_TIMEOUT_S = 24 * 3600        # Modal's longest sandbox lifetime
MIN_TIMEOUT_S = 60               # shortest Modal timeout we ask for (the session deadline decides the rest)
GUARD_INTERVAL_S = 30            # the idle guard looks for ssh sessions this often
GUARD_GRACE_S = 10 * 60          # the first ssh session may take this long to arrive (image start), if idle is shorter
GUARD_PID = "/run/lpc-guard.pid"
GUARD_CHECK = 'P=$(cat %s 2>/dev/null) && kill -0 "$P" && echo guard-ok' % GUARD_PID
CPU_CORES = 2.0                  # the container next to the GPU (Modal bills it too)
MEMORY_MB = 8192
SSH_PORT = 22
INSTALL_HELP = "pip install modal and run modal token new"
TOKEN_HELP = "Modal is installed but has no token here: run modal token new"
BILLING = "billed per second by Modal"
DEFAULT_SERVER = "https://api.modal.com,https://api.modal2.com"     # modal.config.DEFAULT_SERVER_URL (failover list)
CONNECT_TIMEOUT_S = 3.0          # TCP connect to Modal's server, DNS included
CALL_DEADLINE_S = 15.0           # any one Modal call (lookup, status, list, terminate, tunnel)
CREATE_DEADLINE_S = 300.0        # Sandbox.create: the first one may build the openssh image
BREAKER_S = 60.0                 # after Modal was unreachable, calls fail at once for this long
REACH_OK_S = 30.0                # a good TCP check is trusted this long
EXIT_NOT_FOUND = 6               # lpc exit table (lp/lpc/out.py EXIT)
EXIT_MISSING = 9                 # missing_dependency
EXIT_NETWORK = 12

PRICES_AS_OF = "2026-12-29"
# LIST prices from modal.com/pricing on PRICES_AS_OF (Modal has no price API; your Modal bill is the truth).
# name -> (usd per second for the GPU, VRAM GB)
GPUS = {
    "T4": (0.000150, 16),
    "L4": (0.000206, 24),
    "A10": (0.000275, 24),
    "L40S": (0.000553, 48),
    "A100-40GB": (0.000608, 40),
    "A100-80GB": (0.000747, 80),
    "RTX-PRO-6000": (0.000942, 96),
    "H100": (0.001192, 80),
    "H200": (0.001386, 141),
    "B200": (0.002081, 180),
    "B300": (0.002497, 288),
}
CPU_USD_S = 0.0000131            # per physical core, list price
MEM_USD_S = 0.00000222           # per GiB, list price
ALIASES = {"a10g": "A10", "a100": "A100-40GB", "a10040": "A100-40GB", "a10040g": "A100-40GB", "a10080": "A100-80GB",
           "a10080g": "A100-80GB", "h10080gb": "H100", "h100sxm": "H100", "rtxpro6000blackwell": "RTX-PRO-6000",
           "pro6000": "RTX-PRO-6000", "rtx6000pro": "RTX-PRO-6000", "6000pro": "RTX-PRO-6000",
           "rtx6000problackwell": "RTX-PRO-6000", "rtxpro6000": "RTX-PRO-6000", "a10040gb": "A100-40GB",
           "a10080gb": "A100-80GB", "h100sxm5": "H100", "h100pcie": "H100", "h200141gb": "H200",
           "h200sxm": "H200"}   # modal.com/pricing says "H200 SXM" (scripts/qa/gpu_provider_probe.py, 1 Jan 2027)
# VRAM of GPUs people type that Modal does not rent, so "nearest" means something
OTHER_VRAM = {"rtx3060": 12, "rtx3070": 8, "rtx3080": 10, "rtx3090": 24, "rtx3090ti": 24, "rtx4060": 8, "rtx4070": 12,
              "rtx4080": 16, "rtx4090": 24, "rtx5080": 16, "rtx5090": 32, "rtxa4000": 16, "rtxa5000": 24, "rtxa6000": 48,
              "a4000": 16, "a5000": 24, "a6000": 48, "rtx6000ada": 48, "a40": 48, "l40": 48, "v100": 16, "p100": 16,
              "a800": 80, "h800": 80, "gh200": 96, "mi300x": 192}
ANY = ("", "any", "gpu", "cheapest")
# the comment may hold spaces and any printable ASCII: the key reaches the sandbox's sh only through shlex.quote
PUB_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|"
                    r"sk-ecdsa-sha2-nistp256@openssh\.com) [A-Za-z0-9+/]+={0,3}( [\x21-\x7e][\x20-\x7e]{0,199})?$", re.ASCII)


class SandboxGone(LpError):
    """Modal does not know that sandbox (any more)"""


class ModalDown(LpError):
    """Modal did not answer (network, auth, its API): plain words instead of a raw modal exception"""


class ModalUnreachable(ModalDown):
    """Modal's server cannot be reached (refused, no route, silent, past the deadline): exit code 12 (network)"""

    def __init__(self, msg, code=EXIT_NETWORK):
        super().__init__(msg, code=code)


def _oneline(e):
    return re.sub(r"\s+", " ", str(e) or e.__class__.__name__).strip()[:200]


def _plain(e, what):
    return ModalDown("Modal did not answer (%s): %s" % (what, _oneline(e)))


# words of the modal package / grpc / OS errors that mean "could not reach Modal" (these open the breaker)
_NET_WORDS = ("could not connect", "connection refused", "connection reset", "deadline exceeded", "unavailable", "no route", "network is unreachable", "name or service not known",
              "nodename nor servname", "temporary failure in name resolution", "stream terminated", "connection closed",
              "failed to establish")


def _is_net(e):
    if isinstance(e, OSError):          # refused, reset, no route, socket timeouts, DNS
        return True
    if e.__class__.__name__ in ("ConnectionError", "StreamTerminatedError"):   # modal.exception / grpclib
        return True
    low = str(e).lower()
    return any(w in low for w in _NET_WORDS)


def _env_f(name, default):
    try:
        v = float(os.environ.get(name) or default)
    except ValueError:
        return default
    return v if math.isfinite(v) and v > 0 else default


def server_addrs(cfg_path=None):
    """[(host, port)] of Modal's API servers, as the modal package picks them: MODAL_SERVER_URL, else server_url in the
    active profile of ~/.modal.toml, else DEFAULT_SERVER (a comma list means failover: any one answering is enough)"""
    url = os.environ.get("MODAL_SERVER_URL")
    if not url:
        p = cfg_path or os.environ.get("MODAL_CONFIG_PATH") or os.path.join(os.path.expanduser("~"), ".modal.toml")
        try:
            with open(p, encoding="utf-8") as f:
                prof = active_profile(parse_toml(f.read()))
            url = str((prof or {}).get("server_url") or "") if isinstance(prof, dict) else ""
        except (OSError, ValueError):
            url = ""
    out = []
    for one in (url or DEFAULT_SERVER).split(","):
        one = one.strip()
        if not one:
            continue
        u = urlparse(one if "://" in one else "https://" + one)
        try:
            port = u.port
        except ValueError:
            port = None
        if u.hostname:
            out.append((u.hostname, int(port or (80 if u.scheme in ("http", "grpc") else 443))))
    return out or [("api.modal.com", 443)]


def addrs_text(addrs):
    return ", ".join("%s:%d" % a for a in addrs)


def reach_any(addrs, timeout, connect=None):
    """None when any of `addrs` takes a TCP connection within `timeout` seconds in total (all tried at once), else
    the reasons (str)"""
    connect = connect or tcp_connect
    if len(addrs) == 1:
        return connect(addrs[0][0], addrs[0][1], timeout)
    res, done = {}, threading.Event()

    def go(a):
        res[a] = connect(a[0], a[1], timeout)
        if res[a] is None or len(res) == len(addrs):
            done.set()
    for a in addrs:
        threading.Thread(target=go, args=(a,), name="lpc-modal-reach", daemon=True).start()
    done.wait(timeout + 0.2)
    if any(res.get(a, "x") is None for a in addrs):
        return None
    return "; ".join("%s:%d %s" % (a[0], a[1], res.get(a) or "no answer in %g s" % timeout) for a in addrs)


def tcp_connect(host, port, timeout):
    """plain TCP connect (DNS included) that gives up after `timeout` seconds in total, even when DNS hangs.
    Returns None when it connects, else the reason (str)."""
    box = {}

    def go():
        try:
            s = util.connect_tcp(host, port, timeout)      # Windows: a closed loopback port refused at once
            s.close()
            box["ok"] = True
        except Exception as e:
            box["err"] = e
    t = threading.Thread(target=go, name="lpc-modal-reach", daemon=True)
    t.start()
    t.join(timeout)
    if box.get("ok"):
        return None
    if "err" in box:
        return _oneline(box["err"])
    return "no answer in %g s" % timeout


def run_with_deadline(fn, deadline):
    """fn() in a daemon thread; (True, result) / re-raises its exception / (False, None) when it is still running
    after `deadline` seconds (it is left to finish in the background)"""
    box = {}

    def go():
        try:
            box["v"] = fn()
        except BaseException as e:   # noqa: B902 - handed back to the caller
            box["e"] = e
    t = threading.Thread(target=go, name="lpc-modal-call", daemon=True)
    t.start()
    t.join(deadline)
    if "e" in box:
        raise box["e"]
    if "v" in box or not t.is_alive():
        return True, box.get("v")
    return False, None


class Breaker:
    """'Modal is down' remembered for BREAKER_S seconds, in memory and in LP_HOME/gpuprov-modal-down.json (so the next
    command fails at once too). Never raises on a broken or unwritable file."""

    def __init__(self, seconds=None, path=None, clock=time.time):
        self.seconds = float(seconds if seconds is not None else _env_f("LPC_MODAL_BREAKER_S", BREAKER_S))
        self._path = path
        self.clock = clock
        self.mem = None

    def path(self):
        if self._path:
            return self._path
        home = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
        return os.path.join(home, "gpuprov-modal-down.json")

    def state(self):
        """{"since", "until", "why"} while open, else None"""
        now = self.clock()
        st = self.mem
        if not st or st.get("until", 0) <= now:
            try:
                with open(self.path(), encoding="utf-8") as f:
                    st = json.load(f)
            except (OSError, ValueError):
                st = None
        if not isinstance(st, dict):
            return None
        try:
            until, since = float(st.get("until")), float(st.get("since"))
        except (TypeError, ValueError):
            return None
        # a file from the future (clock change) or longer than the breaker is ignored
        if until <= now or since > now + 5 or until - since > self.seconds + 5:
            return None
        return {"since": since, "until": until, "why": str(st.get("why") or "")[:200]}

    def trip(self, why):
        now = self.clock()
        self.mem = {"since": now, "until": now + self.seconds, "why": str(why)[:200]}
        p = self.path()
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = "%s.%d.tmp" % (p, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.mem, f)
            os.replace(tmp, p)
        except OSError:
            pass

    def reset(self):
        self.mem = None
        try:
            os.remove(self.path())
        except OSError:
            pass


# ------------------------------------------------------------------ GPU names and list prices
def norm(s):
    s = re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    for w in ("nvidia", "geforce", "tesla"):
        s = s.replace(w, "")
    if s.isdigit() and len(s) == 4:
        s = "rtx" + s
    return s


def usd_h(gpu):
    """all-in list $/h of one sandbox: GPU + CPU_CORES + MEMORY_MB"""
    per_s = GPUS[gpu][0] + CPU_CORES * CPU_USD_S + MEMORY_MB / 1024.0 * MEM_USD_S
    return round(per_s * 3600, 4)


def map_gpu(name):
    """(Modal GPU name, None) when Modal rents it; (None, [nearest Modal names]) when it does not"""
    n = norm(name)
    for g in GPUS:
        if norm(g) == n:
            return g, None
    if n in ALIASES:
        return ALIASES[n], None
    return None, nearest(name)


def nearest(name, k=3):
    """the k Modal GPUs closest in VRAM to `name` (cheapest first on ties); the cheapest k when its VRAM is unknown"""
    want = OTHER_VRAM.get(norm(name))
    names = sorted(GPUS, key=lambda g: GPUS[g][0])
    if want is None:
        return names[:k]
    return sorted(names, key=lambda g: (abs(GPUS[g][1] - want), GPUS[g][0]))[:k]


def not_offered_text(name, choices):
    vram = OTHER_VRAM.get(norm(name))
    return ("Modal has no %s%s. Nearest on Modal: %s. All Modal GPUs: %s" % (
        str(name).strip() or "such GPU", " (%d GB)" % vram if vram else "",
        ", ".join("%s (%d GB, $%.2f/h list)" % (g, GPUS[g][1], usd_h(g)) for g in choices), ", ".join(GPUS)))


def gpu_or_raise(name):
    g, choices = map_gpu(name)
    if not g:
        raise LpError(not_offered_text(name, choices), code=2)
    return g


# ------------------------------------------------------------------ the thin wrapper around the modal package
class ModalApi:
    """Every call into the `modal` package lives here, so tests swap in a fake with the same methods. Every method
    raises only LpError: SandboxGone when Modal does not know the sandbox, ModalDown for anything else."""

    def __init__(self, app_name=APP, connect_timeout=None, deadline=None, create_deadline=None, breaker=None,
                 connect=None, server=None, clock=time.time):
        self.app_name = app_name
        self._mod = None
        self.connect_timeout = float(connect_timeout or _env_f("LPC_MODAL_CONNECT_TIMEOUT_S", CONNECT_TIMEOUT_S))
        self.deadline = float(deadline or _env_f("LPC_MODAL_CALL_DEADLINE_S", CALL_DEADLINE_S))
        self.create_deadline = float(create_deadline or _env_f("LPC_MODAL_CREATE_DEADLINE_S", CREATE_DEADLINE_S))
        self.breaker = breaker or Breaker(clock=clock)
        self._connect = connect or tcp_connect
        self._server = server
        self.clock = clock
        self._reach_ok = None          # clock() of the last good TCP check

    def _modal(self):
        if self._mod is None:
            import modal          # optional: not a logicpacks dependency
            self._mod = modal
        return self._mod

    def installed(self):
        try:
            self._modal()
            return True
        except Exception:         # not installed, or installed but broken (a protobuf/grpc mismatch on import)
            return False

    def broken(self):
        """why `import modal` fails, or "" (for ready()'s text)"""
        try:
            self._modal()
            return ""
        except ImportError:
            return ""
        except Exception as e:
            return "%s: %s" % (e.__class__.__name__, str(e)[:120])

    def has_token(self):
        if os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET"):
            return True
        p = os.environ.get("MODAL_CONFIG_PATH") or os.path.join(os.path.expanduser("~"), ".modal.toml")
        try:
            with open(p, encoding="utf-8") as f:
                cfg = parse_toml(f.read())
        except (OSError, ValueError):
            return False
        prof = active_profile(cfg)
        return bool(isinstance(prof, dict) and str(prof.get("token_id") or "").strip()
                    and str(prof.get("token_secret") or "").strip())

    def server(self):
        """[(host, port)] of Modal's API servers"""
        if self._server is None:
            self._server = server_addrs()
        return self._server

    def _down(self, what, why):
        self.breaker.trip(why)
        return ModalUnreachable("Modal unreachable (%s, %s): %s. Calls to Modal fail at once for the next %d s; "
                                "check your network or status.modal.com" % (what, addrs_text(self.server()), why,
                                                                           self.breaker.seconds))

    def reach(self, force=False):
        """raises ModalUnreachable (at once while the breaker is open, else after at most connect_timeout) unless
        Modal's server takes a TCP connection; a good check is trusted for REACH_OK_S"""
        now = self.clock()
        if not force:
            st = self.breaker.state()
            if st:
                raise ModalUnreachable("Modal unreachable (%s, %d s ago: %s). Not retried for another %d s; check your "
                                       "network or status.modal.com" % (addrs_text(self.server()), max(0, now - st["since"]),
                                                                       st["why"], max(1, math.ceil(st["until"] - now))))
            if self._reach_ok is not None and now - self._reach_ok < REACH_OK_S:
                return
        why = reach_any(self.server(), self.connect_timeout, self._connect)
        if why:
            self._reach_ok = None
            raise self._down("connect", "no TCP connection in %g s: %s" % (self.connect_timeout, why))
        self._reach_ok = self.clock()

    def _call(self, what, fn, sid=None, deadline=None):
        self.reach()
        dl = self.deadline if deadline is None else deadline
        try:
            done, v = run_with_deadline(fn, dl)
        except LpError:
            raise
        except Exception as e:
            if sid is not None and self._gone(e):
                self.breaker.reset()
                raise SandboxGone("Modal does not know sandbox %s" % sid)
            if _is_net(e):
                self._reach_ok = None
                raise self._down(what, _oneline(e))
            raise _plain(e, what)
        if not done:
            self._reach_ok = None
            extra = ("; if the sandbox starts anyway, it is tagged lpc and lpc gpu finds it (adopt) so you can stop it"
                     if what == "create" else "")
            raise self._down(what, "no answer in %g s%s" % (dl, extra))
        self.breaker.reset()
        return v

    def _app(self):
        m = self._imp()
        return self._call("app lookup", lambda: m.App.lookup(self.app_name, create_if_missing=True))

    def _gone(self, e):
        try:
            nf = getattr(getattr(self._modal(), "exception", None), "NotFoundError", None)
        except Exception:
            nf = None
        return (nf is not None and isinstance(e, nf)) or "not found" in str(e).lower()

    def _sb(self, sid):
        m = self._imp()           # importing modal takes a second or two: not inside the call deadline
        return self._call("sandbox lookup", lambda: m.Sandbox.from_id(sid), sid)

    def _imp(self):
        """import modal, after the reach check (a dead Modal fails before this 1-2 s import) and outside any call
        deadline. Not installed: LpError exit 9 (missing dependency); broken install: a plain ModalDown."""
        self.reach()
        try:
            return self._modal()
        except ImportError:
            raise LpError("the modal package is not installed: " + INSTALL_HELP, code=EXIT_MISSING)
        except Exception as e:
            raise _plain(e, "import")

    def create(self, gpu, cmd, timeout_s, tags):
        """starts the sandbox with its tags set in the same call (no untagged window); returns its id"""
        m = self._imp()
        app = self._app()

        def go():
            image = m.Image.debian_slim().apt_install("openssh-server")
            return m.Sandbox.create("sh", "-c", cmd, app=app, image=image, gpu=gpu, timeout=int(timeout_s),
                                    unencrypted_ports=[SSH_PORT], cpu=CPU_CORES, memory=MEMORY_MB,
                                    tags={str(k): str(v) for k, v in tags.items()})
        return self._call("create", go, deadline=self.create_deadline).object_id

    def tunnel(self, sid, port=SSH_PORT, wait_s=5):
        """(host, port) of the unencrypted tunnel, or None while Modal is still setting it up"""
        sb = self._sb(sid)

        def get():
            try:
                return sb.tunnels(timeout=wait_s).get(port)
            except Exception as e:
                if self._gone(e):
                    raise SandboxGone("Modal does not know sandbox %s" % sid)
                if _is_net(e):
                    raise
                return None       # Modal is still setting the tunnel up
        t = self._call("tunnel", get, sid, deadline=self.deadline + wait_s)
        if not t or not getattr(t, "unencrypted_host", None):
            return None
        return t.unencrypted_host, int(t.unencrypted_port)

    def status(self, sid):
        """None while it runs, else its exit code (raises SandboxGone when Modal does not know it)"""
        sb = self._sb(sid)
        return self._call("status", sb.poll, sid)

    def terminate(self, sid):
        sb = self._sb(sid)
        self._call("terminate", sb.terminate, sid)

    def list(self, tags):
        """[{"id", "tags"}] of this app's running sandboxes carrying all of `tags`"""
        m = self._imp()
        app = self._app()

        def go():
            out = []
            for sb in m.Sandbox.list(app_id=app.app_id, tags=tags):
                try:
                    t = sb.get_tags()
                except Exception:
                    t = dict(tags)
                out.append({"id": sb.object_id, "tags": t})
            return out
        return self._call("list", go)


# ------------------------------------------------------------------ helpers
def parse_toml(txt):
    """~/.modal.toml as {profile: {key: value}} (tomllib when there is one; a small reader of [section] key = value
    lines otherwise, which is all Modal writes). Raises ValueError on a file it cannot read."""
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            return tomllib.loads(txt)
        except Exception as e:
            raise ValueError(str(e))
    out, cur = {}, None
    for line in txt.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.fullmatch(r"\[\s*\"?([^\]\"]+)\"?\s*\]", line)
        if m:
            cur = out.setdefault(m.group(1).strip(), {})
            continue
        m = re.fullmatch(r"([A-Za-z0-9_-]+)\s*=\s*(\"([^\"]*)\"|'([^']*)'|true|false)\s*(#.*)?", line)
        if not m:
            raise ValueError("cannot read line in modal config")
        v = m.group(3) if m.group(3) is not None else m.group(4) if m.group(4) is not None else (m.group(2) == "true")
        (cur if cur is not None else out)[m.group(1)] = v
    return out


def active_profile(cfg):
    """the profile Modal itself uses: MODAL_PROFILE, else the one marked active = true, else "default\""""
    name = os.environ.get("MODAL_PROFILE")
    if not name:
        name = next((k for k, v in cfg.items() if isinstance(v, dict) and v.get("active") is True), "default")
    return cfg.get(name)


def _store():
    from ..machine import store
    return store


def _owner_id():
    try:
        return _store().owner_id()
    except Exception:
        pass
    import secrets
    home = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    p = os.path.join(home, "gpuprov-owner-id")
    try:
        with open(p, encoding="ascii") as f:
            v = f.read().strip()
        if re.fullmatch(r"[0-9a-f]{12}", v):
            return v
    except OSError:
        pass
    v = secrets.token_hex(6)
    os.makedirs(home, exist_ok=True)
    with open(p, "w", encoding="ascii") as f:
        f.write(v)
    return v


def _known_ids():
    try:
        return {str(r.get("provider_id")) for r in _store().all_records() if r.get("provider_id")}
    except Exception:
        return set()


def _store_save(rec):
    try:
        st = _store()
    except Exception as e:
        raise LpError("cannot write the local GPU record (%s); nothing was rented" % e)
    return st.save(rec)


def _store_load(mid):
    """the record with exactly this id, or None"""
    try:
        rec = _store().load(mid)
    except Exception:
        return None
    return rec if rec and rec.get("id") == mid else None


def _store_log(ev):
    return _store().log_event(ev)


def guard_script(idle_s, grace_s=GUARD_GRACE_S, interval_s=GUARD_INTERVAL_S, proc="/proc", pidfile=GUARD_PID):
    """sh that starts the idle guard in the background, for the start of the sandbox command (before `exec sshd`).
    Every interval_s it looks for a signed-in ssh session (an sshd process titled "sshd: user@..." or
    "sshd-session: user@..."); none for idle_s (grace_s before the first one) sends sshd TERM, then KILL, and the
    sandbox ends with it; it also ends itself once sshd is gone. Needs only cat, tr, grep, date, sleep and kill (all in
    debian-slim)."""
    idle_s, grace_s, interval_s = int(idle_s), max(int(grace_s), int(idle_s)), max(1, int(interval_s))
    return ("P=$$; ( set +e; start=$(date +%%s); last=$start; "
            "while sleep %d; do kill -0 \"$P\" 2>/dev/null || exit 0; now=$(date +%%s); "
            "if cat %s/[0-9]*/cmdline 2>/dev/null | tr '\\000' '\\n' | grep -Eq '^sshd(-session)?: [^ ]+@'; "
            "then last=$now; fi; "
            "lim=%d; if [ \"$last\" -eq \"$start\" ]; then lim=%d; fi; "
            "if [ $((now - last)) -ge \"$lim\" ]; then echo 'lpc: no ssh session for a while, stopping (idle auto-stop)' >&2; "
            "kill -TERM \"$P\"; i=0; while kill -0 \"$P\" 2>/dev/null && [ $i -lt 15 ]; do sleep 1; i=$((i + 1)); done; "
            "kill -KILL \"$P\" 2>/dev/null; exit 0; fi; done ) & "
            "echo $! > %s; " % (interval_s, shlex.quote(proc), idle_s, grace_s, shlex.quote(pidfile)))


def ssh_cmd(pub, idle_s=0, **guard_kw):
    """the sandbox's command: put the key in place, start the idle guard when idle_s > 0, and run sshd in the
    foreground (keys only, root by key only)"""
    pub = (pub or "").strip()
    if not PUB_RE.match(pub):
        raise LpError("that is not an ssh public key (one line: type, base64, optional comment)", code=2)
    guard = guard_script(idle_s, **guard_kw) if idle_s and idle_s > 0 else ""
    return ("set -e; mkdir -p /run/sshd /root/.ssh; chmod 700 /root/.ssh; "
            "printf '%%s\\n' %s > /root/.ssh/authorized_keys; chmod 600 /root/.ssh/authorized_keys; ssh-keygen -A; "
            "%sexec /usr/sbin/sshd -D -e -p %d -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no "
            "-o PermitRootLogin=prohibit-password" % (shlex.quote(pub), guard, SSH_PORT))


def _num(v, what, lo=None):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise LpError("%s must be a number, not %r" % (what, v), code=2)
    if not math.isfinite(f) or (lo is not None and f < lo):
        raise LpError("%s must be a finite number%s, not %r" % (what, " >= %g" % lo if lo is not None else "", v), code=2)
    return f


def timeout_for(opts, rec=None, now=None):
    """Modal's hard timeout in seconds: up to the session's deadline when the record has one (so Modal ends the box
    when lpc would), else opts["hours"]; clamped to [MIN_TIMEOUT_S, MAX_TIMEOUT_S]."""
    raw = (opts or {}).get("hours")
    hours = 1.0 if raw in (None, "") else _num(raw, "hours", 0)
    if hours <= 0:
        raise LpError("hours must be more than 0", code=2)
    want = hours * 3600
    dl = (rec or {}).get("deadline")
    if dl and now is not None:
        want = min(want, _num(dl, "deadline") - now)
    return int(max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, round(want))))


# ------------------------------------------------------------------ the provider
def _wrap(e, what):
    return e if isinstance(e, LpError) else _plain(e, what)


class ModalSandboxRental:
    name = NAME
    title = "Modal (your token)"
    supports_idle_stop = True

    def __init__(self, api=None, owner_id=None, known_ids=None, save=None, load=None, log_event=None, stop_tries=24,
                 stop_interval=5.0, clock=time.time, sleep=time.sleep):
        """api: a ModalApi (tests: a fake); owner_id: getter for this computer's ledger id; known_ids: getter for the
        provider ids the records already know; save(rec) / load(id) -> rec or None / log_event(ev): the local records
        and spend ledger (default lp.machine.store, the same files lpc gpu uses)."""
        self.api = api or ModalApi()
        self._owner = owner_id or _owner_id
        self._known = known_ids or _known_ids
        self._save = save or _store_save
        self._load = load or _store_load
        self._log = log_event or _store_log
        self.stop_tries = stop_tries
        self.stop_interval = stop_interval
        self.clock = clock
        self.sleep = sleep
        self.note = ""

    def ready(self):
        if not self.api.installed():
            why = getattr(self.api, "broken", lambda: "")()
            if why:
                return False, "the modal package is installed but does not load (%s): pip install -U modal" % why
            return False, INSTALL_HELP
        if not self.api.has_token():
            return False, TOKEN_HELP
        return True, ""

    def offers(self, gpu, disk_gb=30, limit=5):
        self.note = ""
        if norm(gpu) in ANY:
            names = list(GPUS)
        else:
            g, choices = map_gpu(gpu)
            if not g:
                self.note = not_offered_text(gpu, choices)
                return []
            names = [g]
        out = [{"provider": NAME, "id": g, "gpu": g, "dph": usd_h(g), "gpu_dph": round(GPUS[g][0] * 3600, 4),
                "where": "Modal (%s)" % BILLING, "reliability": None, "vram_gb": GPUS[g][1], "disk_gb": disk_gb,
                "list_price": True, "price_note": "Modal list price as of %s (GPU + %g CPU cores + %d GiB), %s"
                % (PRICES_AS_OF, CPU_CORES, MEMORY_MB // 1024, BILLING)} for g in names]
        out.sort(key=lambda o: o["dph"])
        return out[:max(0, int(limit))]

    def rent(self, rec, offer, pub, opts):
        opts = opts or {}
        gpu = gpu_or_raise(offer.get("gpu") or offer.get("id"))
        idle_min = _num(opts.get("idle_minutes") or 0, "idle_minutes", 0)
        cmd = ssh_cmd(pub, int(idle_min * 60))
        now = int(self.clock())
        timeout_s = timeout_for(opts, rec, now)
        rec.update({"provider": NAME, "gpu": gpu, "dph": offer.get("dph") or usd_h(gpu), "timeout_s": timeout_s,
                    "idle_guard": bool(idle_min > 0)})
        self._save(rec)
        tags = {"lpc": "1", "lpc_id": str(rec.get("id") or ""), "lpc_owner": self._owner(), "lpc_gpu": gpu,
                "lpc_start": str(now), "lpc_deadline": str(now + timeout_s)}
        try:
            sid = self.api.create(gpu, cmd, timeout_s, tags)
        except Exception as e:
            raise _wrap(e, "create")
        now = int(self.clock())
        rec.update({"provider_id": sid, "billing_start": now, "modal_deadline": now + timeout_s})
        if rec.get("deadline") and now + timeout_s > int(rec["deadline"]):
            # Modal ends it later than the session asked (its shortest timeout, or time spent before create): the record
            # and the daily cap count the real worst case
            rec["deadline_requested"] = rec["deadline"]
            rec["deadline"] = now + timeout_s
        self._save(rec)
        self._log({"event": "rent", "id": rec.get("id"), "provider": NAME, "provider_id": sid, "gpu": gpu,
                   "dph": rec["dph"], "max_hours": round(timeout_s / 3600.0, 4), "deadline": rec.get("deadline") or now + timeout_s,
                   "modal_deadline": rec["modal_deadline"], "idle_minutes": idle_min or None, "list_price": True,
                   "image": rec.get("image"), "via": "lpc gpu"})

    def poll(self, rec):
        sid = rec.get("provider_id")
        if not sid:
            return {"state": "gone", "msg": "no Modal sandbox id in the record", "conn": None}
        try:
            code = self.api.status(sid)
            if code is not None:
                return {"state": "gone", "msg": "the sandbox ended (exit %s)" % code, "conn": None}
            t = self.api.tunnel(sid)
        except SandboxGone:
            return {"state": "gone", "msg": "Modal no longer knows the sandbox", "conn": None}
        except Exception as e:
            raise _wrap(e, "poll")
        if not t:
            return {"state": "loading", "msg": "waiting for Modal's ssh tunnel", "conn": None}
        return {"state": "running", "msg": "starting ssh", "conn": {"host": t[0], "port": int(t[1]), "user": "root"}}

    def after_ssh(self, rec, run):
        if not rec.get("idle_guard"):
            return      # idle auto-stop off: Modal's sandbox timeout (rec["modal_deadline"]) is the only auto-stop
        try:
            p = run(GUARD_CHECK)
            out = getattr(p, "stdout", p) or ""
        except Exception as e:
            out = "error: %s" % e
        if "guard-ok" not in str(out):
            raise LpError("the idle auto-stop is not running in Modal sandbox %s, so it is stopped now" % rec.get("provider_id"))

    def gone(self, rec):
        sid = rec.get("provider_id")
        if not sid:
            return True
        try:
            return self.api.status(sid) is not None
        except SandboxGone:
            return True
        except Exception as e:
            raise _wrap(e, "status")

    def stop(self, rec):
        sid = rec.get("provider_id")
        if not sid:
            return
        try:
            self.api.terminate(sid)
        except SandboxGone:
            return
        except Exception as e:
            raise LpError("could not stop Modal sandbox %s (%s); run lpc gpu stop %s again or stop it at modal.com"
                          % (sid, _wrap(e, "terminate"), rec.get("id") or sid))
        last = ""
        for i in range(self.stop_tries):
            try:
                if self.gone(rec):
                    return
            except LpError as e:          # a blip while confirming: keep asking
                last = " (last answer: %s)" % e
            if i < self.stop_tries - 1:
                self.sleep(self.stop_interval)
        raise LpError("Modal sandbox %s still runs after terminate%s; run lpc gpu stop %s again or stop it at modal.com"
                      % (sid, last, rec.get("id") or sid))

    def adopt(self):
        """sandboxes tagged lpc with this computer's owner id that no record knows (a crash between create and save):
        merged into the record of that id when it exists, else a new record; billing from the sandbox's tags"""
        try:
            owner = self._owner()
            listed = self.api.list({"lpc": "1", "lpc_owner": owner})
            known = {str(x) for x in self._known()}
        except Exception as e:
            return ["modal list failed: %s" % str(e)[:160]]
        notes = []
        for sb in listed:
            t = sb.get("tags") or {}
            if str(sb["id"]) in known or t.get("lpc") != "1" or t.get("lpc_owner") != owner:
                continue
            mid = t.get("lpc_id") or ("gpu-modal-" + str(sb["id"])[-8:])
            now = int(self.clock())

            def tag_int(k):
                try:
                    return int(t.get(k))
                except (TypeError, ValueError):
                    return None
            start, deadline = tag_int("lpc_start"), tag_int("lpc_deadline")
            gpu = t.get("lpc_gpu") if t.get("lpc_gpu") in GPUS else None
            rec = self._load(mid) or {"id": mid, "image": "lpc-gpu", "lpc": True, "created": start or now}
            gpu = gpu or (rec.get("gpu") if rec.get("gpu") in GPUS else None)
            rec.update({"provider": NAME, "provider_id": sb["id"], "state": "running", "end_reason": None, "ended": None,
                        "adopted": True,
                        # lpc_start is taken just before create, so it never counts less than Modal bills
                        "billing_start": rec.get("billing_start") or start or now})
            if gpu:
                rec["gpu"] = gpu
                rec["dph"] = rec.get("dph") or usd_h(gpu)
            if deadline:
                rec["modal_deadline"] = deadline
                rec["deadline"] = max(int(rec.get("deadline") or 0), deadline)
                if start:
                    rec.setdefault("timeout_s", deadline - start)
                    rec.setdefault("max_hours", round((deadline - start) / 3600.0, 2))
            try:
                self._save(rec)
            except Exception as e:
                notes.append("found %s (modal %s) but could not save its record: %s" % (mid, sb["id"], str(e)[:120]))
                continue
            notes.append("found %s (modal %s) that this computer rented and lost track of" % (mid, sb["id"]))
        return notes


# ------------------------------------------------------------------ read-only CLI
def main(argv=None, api=None, out=None):
    import argparse
    out = out or sys.stdout
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv

    class Parser(argparse.ArgumentParser):
        def error(self, message):           # usage errors: exit 2, as JSON on stdout when --json was asked
            if as_json:
                out.write(json.dumps({"provider": NAME, "error": message, "code": 2}) + "\n")
            else:
                self.print_usage(sys.stderr)
                sys.stderr.write("%s: error: %s\n" % (self.prog, message))
            raise SystemExit(2)

    ap = Parser(prog="python -m lp.gpuprov.modal_sbx", description="Modal GPU sandboxes (read-only checks)")
    ap.add_argument("what", choices=("ready", "offers", "ping", "status"))
    ap.add_argument("gpu", nargs="*", help="offers: GPU name, may be several words (A100 80GB); default: all. "
                                           "status: the sandbox id")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--disk", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    try:
        a = ap.parse_args(argv)
        if a.limit < 1:
            ap.error("--limit must be 1 or more")
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    if a.what in ("ping", "status"):
        return _net_cmd(a, api, out)
    p = ModalSandboxRental(api=api)
    if a.what == "ready":
        ok, why = p.ready()
        if a.json:
            out.write(json.dumps({"provider": NAME, "ready": ok, "why": why}) + "\n")
        else:
            out.write(("modal: ready\n" if ok else "modal: not ready: %s\n" % why))
        return 0 if ok else 1
    gpu = " ".join(a.gpu) or "any"
    rows = p.offers(gpu, disk_gb=a.disk, limit=a.limit)
    if a.json:
        out.write(json.dumps({"provider": NAME, "offers": rows, "note": p.note, "prices_as_of": PRICES_AS_OF}) + "\n")
    elif rows:
        out.write("Modal GPUs (list prices as of %s, %s):\n" % (PRICES_AS_OF, BILLING))
        for o in rows:
            out.write("  %-13s %4d GB  $%.2f/h\n" % (o["gpu"], o["vram_gb"], o["dph"]))
    else:
        out.write(p.note + "\n")
    return 0 if rows else 2


def _fail_obj(code, msg, hint, exit_code):
    return {"ok": False, "provider": NAME, "error": {"code": code, "message": msg, "hint": hint}, "exit_code": exit_code}


def _net_cmd(a, api, out):
    """ping: can Modal's server be reached (TCP, at most the connect timeout; always probes, so it also closes the
    breaker when Modal is back). status SANDBOX_ID: one real Modal call, under the fail-fast rules."""
    api = api or ModalApi()
    t0 = time.time()
    res = {"ok": True, "provider": NAME, "server": addrs_text(api.server())}
    code = 0
    try:
        if a.what == "ping":
            api.reach(force=True)
            api.breaker.reset()
            res["reachable"] = True
        else:
            if len(a.gpu) != 1:
                msg = "status needs exactly one sandbox id"
                out.write((json.dumps(_fail_obj("usage", msg, "python -m lp.gpuprov.modal_sbx status sb-...", 2))
                           if a.json else "modal: " + msg) + "\n")
                return 2
            sid = a.gpu[0]
            st = api.status(sid)
            res.update({"id": sid, "state": "running" if st is None else "ended", "exit": st})
    except SandboxGone as e:
        res = _fail_obj("not_found", str(e), "lpc gpu ls", EXIT_NOT_FOUND)
        code = EXIT_NOT_FOUND
    except ModalUnreachable as e:
        res = _fail_obj("network", str(e), "check your network or status.modal.com; retry in a minute", EXIT_NETWORK)
        res["reachable"] = False
        code = EXIT_NETWORK
    except LpError as e:
        code = e.code if e.code == EXIT_MISSING else 1
        res = _fail_obj("missing_dependency" if code == EXIT_MISSING else "error", str(e),
                        INSTALL_HELP if code == EXIT_MISSING or "import" in str(e) else "", code)
    res["ms"] = int((time.time() - t0) * 1000)
    if a.json:
        out.write(json.dumps(res) + "\n")
    elif code == 0:
        out.write("modal: reachable (%s, %d ms)\n" % (res["server"], res["ms"]) if a.what == "ping" else
                  "modal: sandbox %s %s\n" % (res["id"], res["state"]))
    else:
        out.write("modal: %s\n" % res["error"]["message"])
    return code


if __name__ == "__main__":
    sys.exit(main())
