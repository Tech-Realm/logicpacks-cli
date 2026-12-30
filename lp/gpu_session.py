"""A GPU from Python and from notebooks: `from logicpacks import gpu`. Nothing else in lp imports this unless it is used.

    g = gpu.start("RTX 3060", minutes=30)   # price, the most it can cost and the data limit; starts after a typed yes
    g.run("nvidia-smi")                     # output live, returns the exit code
    g.python("train.py")                    # a file from here, or a string of code
    g.put("data"); g.get("out")             # up to 200 MB a call
    g.status(); g.cost(); g.stop()

In a notebook, %%gpu runs a cell on the GPU; variables stay from cell to cell.

What comes back from the machine is only ever shown or saved: text, JSON, PNG and JPEG pictures, and files. Nothing from it is run or
unpickled here. Our own messages never contain an address, a key or a token.
"""
import atexit
import base64
import hashlib
import json
import math
import os
import posixpath
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

from . import util
from .util import LpError

__all__ = ["start", "price", "prices", "current", "Gpu", "GpuError", "load_ipython_extension"]

POLL_S, WAIT_S, BEAT_S, RETRY_S = 3, 600, 15, 90
FILES = 200 << 20                   # bytes one put() or get() may move
LINE, SHOWN = 8 << 20, 12 << 20     # one event of the machine; and what one cell may show, whatever the machine sends
WORK = "work"                       # in the home folder of the machine
UNAVAILABLE = "Starting GPUs is briefly unavailable. Nothing was started or charged. Please try again later."
_active = None


class GpuError(Exception):
    """code: what went wrong, for programs. The text is one plain sentence for people."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code

    def _render_traceback_(self):    # IPython shows this instead of a traceback
        return ["GpuError (%s): %s" % (self.code, self)]


class Info(dict):
    """A plain dict that prints as one short text."""

    def __repr__(self):
        return self.get("text") or ", ".join("%s: %s" % (k, v) for k, v in self.items() if v not in (None, [], ""))

    __str__ = __repr__


# ------------------------------------------------------------------ talking to the person
def _shell():
    """The IPython shell when there is one; IPython is never imported for this."""
    m = sys.modules.get("IPython")
    try:
        return m.get_ipython() if m else None
    except Exception:
        return None


def _notebook():
    return getattr(_shell(), "kernel", None) is not None


def _say(text):
    """Our own words. In a notebook as normal text that wraps between words; everything in it is escaped, and only links to us can be clicked."""
    if _notebook():
        import html
        from IPython.display import display
        h = re.sub(r"https://(?:[a-z0-9-]+\.)?logicpacks\.io/[^\s<>&\"']*", lambda m: '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (m[0], m[0]), html.escape(text))
        return display({"text/plain": text, "text/html": "<div>%s</div>" % h.replace("\n", "<br>")}, raw=True)
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def _clean(text):
    """Server text for people, without the machine's address."""
    s = re.sub(r"\b[\w.-]+@[\w.:-]+", "(address)", str(text or ""))
    return re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "(address)", s).strip()


def _clock(t):
    return time.strftime("%H:%M UTC", time.gmtime(t))


def _span(s):
    s = int(s)
    return "%d s" % s if s < 60 else "%d min %d s" % (s // 60, s % 60) if s < 3600 else "%d h %d min" % (s // 3600, s % 3600 // 60)


def _yes(question):
    """A typed yes. Without a person at a keyboard the answer is no."""
    if not _notebook() and not (sys.stdin and sys.stdin.isatty()):
        raise GpuError("not_confirmed", "Nobody is here to say yes, so nothing was started. In a script, pass confirm=True and max_credits=N after the person has agreed to the price.")
    try:
        a = input(question)
    except (EOFError, NotImplementedError, RuntimeError):     # RuntimeError: a notebook that runs without a person
        a = ""
    return a.strip().lower() in ("y", "yes")


# ------------------------------------------------------------------ our server
def _api(method, path, body=None, auth=True):
    from . import gpu
    try:
        return gpu.send_launch(body, _say) if path == "/launch" and method == "POST" and not body.get("preview") else gpu.api(method, path, body, auth=auth)
    except LpError as e:
        if getattr(e, "gpu_code", None):
            x = GpuError(e.gpu_code, str(e))
            x.certain = True         # an answer was there: nothing was started
            raise x from None
        http, text = getattr(e, "http", None), _clean(re.sub(r"^LogicPacks (Deploy|GPU): ", "", str(e)))
        low = text.lower()
        code = {400: "bad_request", 401: "not_signed_in", 402: "no_credits", 403: "not_allowed", 404: "not_running", 409: "price_changed",
                429: "too_many_launches"}.get(http, "unavailable")
        if getattr(e, "kind", None) == "needs_yes":       # a workspace, and its owner can't say yes there yet: refused, nothing was started
            code = "not_confirmed"
        elif "not signed in" in low:
            code = "not_signed_in"
        elif http == 503 and re.search(r"\bno .+ is free\b", low):
            code = "none_free"
        x = GpuError(code, text[:1].upper() + text[1:])
        x.http = http
        raise x from None


def _can_preview():
    """Only a server that says so never rents on a preview; another one would start a GPU before the yes."""
    if _api("GET", "/config", auth=False).get("previews") is not True:
        raise GpuError("unavailable", UNAVAILABLE)


def _preview(body):
    _can_preview()
    d = _api("POST", "/launch", dict(body, preview=True))
    if d.get("preview") is not True:
        if d.get("id"):              # against its word: give it back at once
            _api("POST", "/launch/%s/stop" % d["id"])
        raise GpuError("unavailable", UNAVAILABLE)
    return Info({k: d.get(k) for k in ("gpu", "minutes", "max_credits", "credits_per_hour", "limit_gb", "balance", "at_limit")}, text=_clean(d.get("message")),
                **({"needs_yes": True} if d.get("needs_yes") is True else {}))


def _whole(name, v, low, high=None):
    if isinstance(v, bool) or not isinstance(v, int) or v < low or (high and v > high):
        raise GpuError("bad_request", "%s must be a whole number%s." % (name, " from %d to %d" % (low, high) if high else ", %d or more" % low))
    return v


def _body(gpu, minutes, max_credits, image, grant):
    b = {"gpu": str(gpu), "minutes": _whole("minutes", minutes, 5, 120), "ssh_key": _key()[1]}
    if max_credits is not None:
        b["max_credits"] = _whole("max_credits", max_credits, 1)
    b.update({k: v for k, v in (("image", image), ("grant", grant)) if v})
    return b


def price(gpu="RTX 3060", minutes=30, max_credits=None, image=None):
    """What a start would cost at most and include. Rents nothing."""
    return _preview(_body(gpu, minutes, max_credits, image, None))


def _credits(n):
    return "%s credit%s" % (n, "" if n == 1 else "s")


class Prices(list):
    """One dict for each kind of GPU; prints as a table."""
    note = ""

    def __repr__(self):
        return "\n".join(["%-12s %6s %12s" % ("GPU", "Memory", "Credits/hour")] + ["%-12s %3d GB %12.1f" % (r["gpu"], r["vram_gb"], r["credits_per_hour"]) for r in self] + [self.note])

    __str__ = __repr__

    def _repr_html_(self):
        import html
        rows = "".join("<tr><td>%s</td><td>%d GB</td><td>%.1f</td></tr>" % (html.escape(r["gpu"]), r["vram_gb"], r["credits_per_hour"]) for r in self)
        return "<table><tr><th>GPU</th><th>Memory</th><th>Credits per hour</th></tr>%s</table><div>%s</div>" % (rows, html.escape(self.note))


def prices():
    """The GPUs that can be started now, what they usually cost, and your credits. Rents nothing; works without signing in too."""
    from . import money
    d = _api("GET", "/prices", auth=False)
    out = Prices(Info(gpu=str(m["gpu"]), vram_gb=int(m.get("vram_gb") or 0), credits_per_hour=round(money.per_hour(m, "median"), 1))
                 for m in d.get("models") or [] if m.get("available") and m.get("grant_ok") and money.per_hour(m, "median"))
    out.sort(key=lambda r: r["credits_per_hour"])
    how = "Apply for GPU credits: https://logicpacks.io/gpu"
    try:
        n = _api("GET", "/credits").get("balance") or 0
        out.note = "You have %d credits." % n + ("" if n else " " + how)
    except GpuError as e:
        if e.code == "not_allowed":           # a key that may start GPUs but not read the account: the price before a launch shows the balance
            return out
        if e.code != "not_signed_in":
            raise
        out.note = "You are not signed in. Sign in at https://logicpacks.io/access, or run: logicpacks login. " + how
    return out


def _live():
    for d in _api("GET", "/launch").get("launches") or []:
        if d.get("state") in ("creating", "running"):
            return d
    return None


def current():
    """The GPU that is running on this account, also one from an earlier notebook, or None. Never starts one."""
    global _active
    d = _live()
    if not d:
        _active = None
        return None
    if not (_active and _active.id == d["id"]):
        _active = Gpu(d)
    _active._see(d)
    return _active


def attach(id, key=None, alive=True):
    """The GPU with this id, for `logicpacks gpu exec`, put and get. key: the private key file to use (--key).
    alive=False: also one that has ended (`gpu status --safe` shows its state)."""
    if not re.match(r"^gl_[a-z0-9]{6,20}$", id or ""):
        raise GpuError("bad_request", "That is not the id of a GPU on LogicPacks credits (gl_...); see logicpacks gpu status.")
    if key and not os.path.exists(os.path.expanduser(key[:-4] if key.endswith(".pub") else key)):
        raise GpuError("bad_request", "There is no key file %s (give the private key, or its .pub next to it)." % key)
    g = Gpu(_api("GET", "/launch/" + id), bye=False)
    g._keyfile = key
    if alive:
        g._alive()
    return g


def start(gpu="RTX 3060", minutes=30, max_credits=None, confirm=False, image=None, grant=None):
    """Shows the price, asks, starts a GPU and waits until it is ready. One that is already running is used again.

    confirm=True starts without the question, for scripts: only after the person agreed, and only with max_credits, the most it may cost."""
    global _active
    if confirm is True and max_credits is None:
        raise GpuError("not_confirmed", "confirm=True also needs max_credits, the most this GPU may cost. Nothing was started.")
    body = _body(gpu, minutes, max_credits, image, grant)
    g = current()
    if g:
        _say("%s is already %s on your account; using it, no second one is started." % (g.gpu, "running" if g._view["state"] == "running" else "starting"))
        return g._ready()
    _say("Checking the price ...")
    p = _preview(body)
    _say(str(p))
    if max_credits is not None and not (isinstance(p["max_credits"], int) and p["max_credits"] <= max_credits):
        raise GpuError("price_changed", "This GPU could cost more than %d credits. Nothing was started." % max_credits)
    if p.get("needs_yes"):
        pass                         # the owner of this workspace is asked in the browser: one question is enough
    elif confirm is not True and not _yes("Start it? Type yes: "):
        raise GpuError("not_confirmed", "Nothing was started.")
    if p["max_credits"]:
        body["max_credits"] = p["max_credits"]       # what was shown is the most it can cost, also when prices move
    if p["limit_gb"]:
        body["shown_limit_gb"] = p["limit_gb"]
    _say("Starting ...")
    try:
        d = _api("POST", "/launch", body)
    except GpuError as e:
        if getattr(e, "http", None) or getattr(e, "certain", False):
            raise
        d = _after_no_answer()
    if not d.get("id"):
        raise GpuError("unavailable", "The server's answer makes no sense, so nothing more was done. Check gpu.current().")
    remember(d["id"], _key()[0])
    _active = Gpu(d)
    return _active._ready()


def _after_no_answer():
    """The launch was sent, its answer was lost: it may well be running and costing credits."""
    try:
        d = _live()
    except GpuError:
        raise GpuError("connection_lost", "The connection was lost while starting. A GPU may be running: check gpu.current() and stop it with gpu.current().stop().") from None
    if not d:
        raise GpuError("unavailable", "The server could not be reached. No GPU is running.") from None
    return d


# ------------------------------------------------------------------ ssh
def _dir(*parts):
    p = os.path.join(util.home(), "gpu", *parts)
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    return p


def _key():
    """(private key file, public key): our own pair, made once. The person's ~/.ssh is not changed."""
    for t in ("ssh", "ssh-keygen"):
        if not shutil.which(t):
            raise GpuError("unavailable", "The program %s is missing on this computer (OpenSSH). Nothing was started." % t)
    k = _dir("id_ed25519")
    if not os.path.exists(k + ".pub") or not os.path.exists(k):
        tmp = tempfile.mkdtemp(dir=os.path.dirname(k))
        try:
            n = os.path.join(tmp, "k")
            if subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "logicpacks-gpu", "-f", n], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
                raise GpuError("unavailable", "No ssh key could be made on this computer. Nothing was started.")
            os.replace(n, k)
            os.replace(n + ".pub", k + ".pub")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    with open(k + ".pub", encoding="utf-8") as f:
        return k, f.read().strip()


def remember(lid, private):
    """Which key file this GPU was started with: exec, put, get and the printed ssh command use that one first (28 Dec: a launch took
    ~/.ssh/id_ed25519.pub, another path tried lp's own key, and the login failed)."""
    if not (lid and private):
        return
    f = _dir("keys.json")
    try:
        with open(f, encoding="utf-8") as h:
            d = json.load(h)
    except (OSError, ValueError):
        d = {}
    d = dict(list((d if isinstance(d, dict) else {}).items())[-49:], **{lid: os.path.abspath(private)})
    util.save_json(f, d)


def remembered(lid):
    try:
        with open(_dir("keys.json"), encoding="utf-8") as h:
            k = json.load(h).get(lid)
        return k if k and os.path.exists(k) else None
    except (OSError, ValueError, AttributeError):
        return None


def _own_keys(lid=None, key=None):
    """The keys to try, in this order: the one asked for (--key, LP_GPU_KEY), the one this GPU was started with, lp's own, the person's own
    in ~/.ssh (`lp gpu launch` gives the machine one of those when there is one)."""
    ks = [key or os.environ.get("LP_GPU_KEY"), remembered(lid), _key()[0], os.path.join(util.home(), "gpu-runs", "id_ed25519")]
    ks += [os.path.join(os.path.expanduser("~"), ".ssh", n) for n in ("id_ed25519", "id_ecdsa", "id_rsa")]
    ks = [os.path.expanduser(k[:-4] if k.endswith(".pub") else k) for k in ks if k]
    return list(dict.fromkeys(k for k in ks if os.path.exists(k)))


def _opt(path):
    return '"%s"' % path.replace("\\", "/").replace("%", "%%")


MUX_S = 120     # one ssh connection kept open this long after the last command: exec/put/get then skip the handshake (seconds each to a far host)


def _mux(gid, port, user, host):
    """ssh options that share one connection between the calls of a command and of the commands that follow it. Not on Windows
    (its ssh has no ControlMaster). The socket is in a folder only this user can open, one per rental and address, so a new
    rental never goes through an older one's connection."""
    if util.IS_WIN or not MUX_S:
        return []
    d = os.path.dirname(_dir("cm", "x"))
    if len(d) > 70:          # a unix socket path has room for about 104 bytes
        d = "/tmp/lp-cm-%d" % os.getuid()
        os.makedirs(d, mode=0o700, exist_ok=True)
        st = os.stat(d)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            return []        # not ours alone: no shared connection rather than one others could use
    n = hashlib.sha256(("%s|%s|%s|%s" % (gid, port, user, host)).encode()).hexdigest()[:24]
    return ["-o", "ControlMaster=auto", "-o", 'ControlPath="%s/%s"' % (d.replace("\\", "/").replace("%", "%%"), n), "-o", "ControlPersist=%d" % MUX_S]


def _box_code():
    import pkgutil
    return pkgutil.get_data("lp", "gpu_box.py")      # also from inside lp.pyz


_NEW = {"creationflags": 0x200} if util.IS_WIN else {"start_new_session": True}     # Ctrl-C is for us, not for our ssh


class _Cut(Exception):
    """ssh ended without an answer"""


# ------------------------------------------------------------------ one GPU
class Gpu:
    """A rented GPU. Made by gpu.start() and gpu.current()."""

    def __init__(self, view, bye=True):
        self.id, self.gpu = view["id"], view.get("gpu") or "GPU"
        self._view, self._steps, self._box, self._max = dict(view), [], None, view.get("max_credits")
        self._over = view.get("state") not in ("creating", "running")
        if bye:
            atexit.register(self._bye)

    # ---- state
    def _see(self, d):
        self._view = dict(self._view, **d)
        if self._view.get("state") not in ("creating", "running"):
            self._over = True
        return self._view

    def _end(self):
        v = self._view
        if v.get("state") not in ("creating", "running"):
            return v.get("ended")
        if v.get("started"):
            return v.get("deadline") or v["started"] + 60 * (v.get("minutes") or 0)

    def _most(self):
        v = self._view
        return self._max or (math.ceil(v["credits_per_hour"] * v["minutes"] / 60.0) if v.get("credits_per_hour") and v.get("minutes") else None)

    def _until(self):
        return " It ends by itself at %s." % _clock(self._end()) if self._end() else " It ends by itself at its time limit."

    def _bye(self):
        if not self._over and not (self._end() and time.time() > self._end()):
            try:
                _say("%s is still running and costs credits.%s Stop it now: logicpacks gpu stop %s" % (self.gpu, self._until(), self.id))
            except Exception:
                pass

    def __repr__(self):
        return "<%s, %s>" % (self.gpu, "ended" if self._over else "starting" if self._view.get("state") == "creating" else "running until %s" % _clock(self._end()) if self._end() else "running")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()

    def status(self, job=False):
        """State, step, time left, credits and data. One request to our server. job=True also asks the machine what it is doing."""
        v = self._see(_api("GET", "/launch/" + self.id))
        state = {"creating": "starting", "running": "running"}.get(v.get("state"), "ended")
        t, end = v.get("traffic") or {}, self._end()
        p = v.get("progress") if isinstance(v.get("progress"), dict) else {}
        step = _clean(p.get("text") or v.get("message")) if state == "starting" else _clean(p.get("text")) if state == "running" and p.get("loading") else ""
        if step and step not in self._steps:
            self._steps.append(step)
        s = Info(id=self.id, gpu=self.gpu, state=state, step=step or None, steps=list(self._steps),
                 ends_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end)) if end and state != "ended" else None,
                 seconds_left=max(0, int(end - time.time())) if end and state == "running" else None,
                 credits_used=v.get("billed") or 0, max_credits=self._most(), data_gb=t.get("gb"), limit_gb=t.get("limit_gb"),
                 end_reason=_clean(v.get("end_reason")) or None if state == "ended" else None)
        s.update({k: _clean(v[k]) for k in ("started_by", "workspace", "project") if v.get(k)})
        if job:
            s["job"] = self._job() if state == "running" else {"running": False, "seconds": None, "text": None}
        s["text"] = "%s: %s%s, %s used%s" % (
            self.gpu, state, ", %s left (until %s)" % (_span(s["seconds_left"]), _clock(end)) if s["seconds_left"] is not None else ", " + step if step else
            ", " + s["end_reason"] if s["end_reason"] else "", _credits(s["credits_used"]), " of at most %s" % s["max_credits"] if s["max_credits"] else "")
        if step and state == "running":
            s["text"] += ". " + step.rstrip(".")
        if t.get("level") and state == "running" and t.get("limit_gb"):
            s["text"] += ". %s of %s GB of downloads and uploads used; at the limit it ends, so get your results" % (t.get("gb"), t["limit_gb"])
        return s

    def cost(self):
        s = self.status()
        left = self._view.get("balance")
        c = Info(credits_used=s["credits_used"], credits_left=left, max_credits=s["max_credits"], credits_per_hour=self._view.get("credits_per_hour"))
        c["text"] = "%s used%s%s" % (_credits(c["credits_used"]), " of at most %s" % c["max_credits"] if c["max_credits"] else "", ", %s left on your account" % left if left is not None else "")
        return c

    def stop(self):
        """Stops the GPU and the cost. Everything on it is deleted. Calling it again does nothing."""
        if not self._over:
            for i in range(3):
                try:
                    v = self._see(_api("POST", "/launch/%s/stop" % self.id))
                    break
                except GpuError as e:
                    if i == 2 or getattr(e, "http", None):
                        raise GpuError("connection_lost", "It could not be stopped from here (%s).%s" % (str(e).rstrip("."), self._until())) from None
                    time.sleep(1 + i)
            self._over = True
            _say("Stopped. %s used." % _credits(v.get("billed") or 0))

    def _ready(self):
        """Wait for the machine, with every step as the server says it."""
        t0, shown, fails = time.time(), None, 0
        try:
            while self._view.get("state") == "creating":
                try:
                    s, fails = self.status(), 0
                    if s["step"] and s["step"] != shown:
                        shown = s["step"]
                        _say(shown)
                except GpuError:
                    fails += 1       # a failed look ends nothing: the machine goes on starting
                if self._view.get("state") == "creating":
                    if time.time() - t0 > WAIT_S:
                        raise GpuError("start_timeout", "It is still starting after %d minutes%s. It may still come up and cost credits then. Stop it: gpu.current().stop()"
                                       % (WAIT_S // 60, " and the server does not answer" if fails else ""))
                    time.sleep(POLL_S)
        except KeyboardInterrupt:
            _say("It goes on starting and costs credits once it is ready. Stop it: gpu.current().stop()")
            raise
        if self._over and not self._view.get("started"):
            raise GpuError("start_failed", "The GPU did not start: %s" % (_clean(self._view.get("end_reason")) or "try again in a few minutes"))
        self._alive()
        most = self._most()
        _say("%s is ready.%s%s Stop it earlier with stop()." % (self.gpu, self._until(), " This machine costs at most %s for the whole time." % _credits(most) if most else ""))
        return self

    def _alive(self):
        """Raises when the GPU is over, and says why."""
        if not self._over:
            return
        r = _clean(self._view.get("end_reason"))
        low = r.lower()
        if "by the user" in low or "stopping" in low:
            raise GpuError("not_running", "This GPU was stopped. Start a new one with gpu.start(); it asks first.")
        if re.search(r"credit|time limit|traffic|download|deadline", low):
            raise GpuError("limit_reached", "The GPU ended at its limit: %s." % r.rstrip("."))
        raise GpuError("machine_lost", "The machine is gone%s. Files that were only on it are lost." % (": " + r.rstrip(".") if r else ""))

    # ---- ssh
    def _argv(self):
        m = re.match(r"^ssh -p (\d{1,5}) ([a-z_][\w-]*)@([A-Za-z0-9][A-Za-z0-9.:-]*)$", self._view.get("ssh") or "")
        if not m:
            self._see(_api("GET", "/launch/" + self.id))
            self._alive()
            m = re.match(r"^ssh -p (\d{1,5}) ([a-z_][\w-]*)@([A-Za-z0-9][A-Za-z0-9.:-]*)$", self._view.get("ssh") or "")
            if not m:
                raise GpuError("not_running", "The GPU is not ready yet.")
        a = ["ssh", "-F", "none", "-T"]
        for k in _own_keys(self.id, getattr(self, "_keyfile", None)):
            a += ["-i", k]
        # The machine's key is kept in a file of this rental: taken on the first connection, and any other one is refused from then on.
        for o in ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=accept-new", "UserKnownHostsFile=" + _opt(_dir("hosts", self.id)),
                  "GlobalKnownHostsFile=" + os.devnull, "HostKeyAlias=" + self.id, "CheckHostIP=no", "UpdateHostKeys=no", "ForwardAgent=no", "ClearAllForwardings=yes",
                  "PermitLocalCommand=no", "ConnectTimeout=15", "ServerAliveInterval=10", "ServerAliveCountMax=3", "LogLevel=ERROR"):
            a += ["-o", o]
        return a + _mux(self.id, m.group(1), m.group(2), m.group(3)) + ["-p", m.group(1), "%s@%s" % m.group(2, 3)]

    def _why(self, code, err):
        """ssh or our program on the machine ended badly. Raises what is certain; _Cut: perhaps only the line."""
        if "IDENTIFICATION HAS CHANGED" in err or "Host key verification failed" in err:
            raise GpuError("host_key_changed", "The machine's identity changed during the rental, so this computer does not connect to it. Stop it with stop() and start a new one.")
        if code == 255 and "Permission denied" in err:
            raise GpuError("no_access", "This GPU was started from another computer, and this one has no key for it. You can still stop it with stop().")
        if code == 97:
            raise GpuError("unavailable", "This machine has no Python 3, which this needs. Start one without a special image.")
        raise _Cut()

    def _ssh(self, cmd, src=None, out=None, limit=1 << 20, timeout=60):
        """One command; returns (exit code, output bytes unless `out` is a file). Never more than `limit` bytes of output."""
        with tempfile.TemporaryFile() as err:
            p = subprocess.Popen(self._argv() + [cmd], stdin=src or subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, **_NEW)
            late = threading.Timer(timeout, p.kill)
            late.daemon = True
            late.start()
            n, got = 0, []
            try:
                while True:
                    b = p.stdout.read(65536)
                    if not b:
                        break
                    n += len(b)
                    if n > limit:
                        raise GpuError("too_big", "The machine sent more than was agreed, so the copy was ended.")
                    out.write(b) if out else got.append(b)
                code = p.wait()
            finally:
                late.cancel()
                if p.poll() is None:
                    p.kill()
                    p.wait()
                p.stdout.close()
            err.seek(0)
            if code in (255, 97) or code < 0 or (code and util.IS_WIN and code > 255):
                self._why(code, err.read(20000).decode("utf-8", "replace"))
            return code, b"".join(got)

    def _tries(self, fn):
        """fn() again when only the line broke; everything that uses this can be repeated safely."""
        t0, n = time.time(), 0
        while True:
            try:
                return fn()
            except _Cut:
                n = self._again(t0, n)

    def _again(self, t0, n):
        """After a broken line: is the GPU still there, and is it worth another try?"""
        try:
            self._see(_api("GET", "/launch/" + self.id))
        except GpuError:
            pass                     # then it is our own connection
        self._alive()
        if time.time() - t0 > RETRY_S:
            raise GpuError("connection_lost", "The GPU cannot be reached. What runs there goes on, and so does the cost.%s Stop it: gpu.current().stop()" % self._until()) from None
        if not n:
            _say("The connection broke off; trying again. The work goes on on the GPU.")
        time.sleep(min(10, 1 + 2 * n))
        return n + 1

    def _program(self):
        """Our small program on the machine, sent once."""
        if not self._box:
            code = _box_code()
            p = ".lp-gpu/box-%s.py" % hashlib.sha256(code).hexdigest()[:12]

            def send():
                with tempfile.TemporaryFile() as f:
                    f.write(code)
                    f.seek(0)
                    return self._ssh("command -v python3 >/dev/null || exit 97; cd && umask 077 && mkdir -p .lp-gpu %s && cat >%s.$$ && mv %s.$$ %s" % (WORK, p, p, p), src=f)[0]
            if self._tries(send):
                raise GpuError("unavailable", "The machine could not be prepared (is its disk full?).")
            self._box = "cd && exec python3 %s " % p
        return self._box

    def _job(self):
        code, out = self._tries(lambda: self._ssh(self._program() + "job"))
        try:
            d = json.loads(out)
            return {"running": d.get("running") is True, "seconds": d["seconds"] if isinstance(d.get("seconds"), int) else None,
                    "text": re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(d.get("text") or "")).strip()[:120] or None}
        except (ValueError, AttributeError):
            return {"running": False, "seconds": None, "text": None}

    # ---- work
    def run(self, cmd, check=False, _sink=None):
        """A shell command in ~/work on the machine. Output live; returns its exit code (check=True raises when it is not 0)."""
        return self._checked(self._work({"kind": "command", "cmd": cmd if isinstance(cmd, str) else " ".join(shlex.quote(str(x)) for x in cmd)}, _sink), check)

    def python(self, code, args=(), check=False, _sink=None):
        """A .py file from this computer, or a string of code, in a new Python on the machine. Files it needs: put() them first."""
        if "\n" not in code and code.rstrip().endswith(".py"):
            try:
                with open(os.path.expanduser(code), encoding="utf-8") as f:
                    code = f.read()
            except OSError:
                raise GpuError("bad_request", "There is no file %s here." % code) from None
        return self._checked(self._work({"kind": "python", "code": code, "args": [str(x) for x in args]}, _sink), check)

    @staticmethod
    def _checked(end, check):
        if check and end["code"]:
            raise GpuError("command_failed", "The command ended with exit code %d." % end["code"])
        return end["code"]

    def cell(self, code):
        """What %%gpu does."""
        end = self._work({"kind": "cell", "code": code}, None, timed=True)
        if end["code"]:
            raise GpuError("cell_failed", "The cell was interrupted." if end["code"] == 130 else "%s." % end["error"] if end["code"] == 137 and end.get("error") else "The cell ended with an error%s." % (" (%s)" % end["error"] if end.get("error") else ""))

    def restart(self):
        """Ends the Python of the %%gpu cells; its variables are gone, files stay."""
        self._tries(lambda: self._ssh(self._program() + "restart"))
        _say("The Python on the GPU was restarted; its variables are gone.")

    def _work(self, spec, sink, timed=False):
        self._alive()
        box, jid, sink = self._program(), secrets.token_hex(8), sink or _Screen()
        src = json.dumps(spec).encode()
        st = {"at": 0, "end": None, "stops": 0}
        clock = _Clock(self) if timed or sink.live else None
        t0, n = None, 0
        try:
            while st["end"] is None:
                before = st["at"], st.get("seen")
                try:
                    self._follow(box, jid, src, st, sink, clock)
                except _Cut:
                    if t0 is None or (st["at"], st.get("seen")) != before:
                        t0, n = time.time(), 0       # it got somewhere in between
                    n = self._again(t0, n)
        finally:
            if clock:
                clock.done()
        if st["end"].get("lost"):
            _say("[%s of output were too much even for the machine to keep; write them to a file instead]" % _size(st["end"]["lost"]))
        return st["end"]

    def _follow(self, box, jid, src, st, sink, clock):
        """Read the job's events until its end. Starting it twice is harmless: the machine knows the id."""
        with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as inp:
            inp.write(src)
            inp.seek(0)
            prog = box.replace("exec ", "", 1)
            p = subprocess.Popen(self._argv() + ["%sstart %s && %s tail %s %d" % (prog, jid, prog.partition("&& ")[2], jid, st["at"])],
                                 stdin=inp, stdout=subprocess.PIPE, stderr=err, **_NEW)
            q = queue.Queue(64)
            stop = threading.Event()

            def read():
                with p.stdout:
                    while not stop.is_set():
                        b = p.stdout.readline(LINE)
                        while not stop.is_set():
                            try:
                                q.put(b, timeout=1)
                                break
                            except queue.Full:
                                pass
                        if not b:
                            return
            threading.Thread(target=read, daemon=True).start()
            try:
                while True:
                    try:
                        b = q.get(timeout=1)
                        if not b or not b.endswith(b"\n"):
                            break
                        self._event(b, st, sink)
                        if st["end"]:
                            return
                    except queue.Empty:
                        pass
                    except KeyboardInterrupt:
                        self._interrupt(box, jid, st)
                    if clock:
                        clock.tick()
                try:
                    code = p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    code = 255
                err.seek(0)
                self._why(code, err.read(20000).decode("utf-8", "replace"))
            finally:
                stop.set()
                if p.poll() is None:
                    p.kill()
                p.wait()

    def _interrupt(self, box, jid, st):
        st["stops"] += 1
        if st["stops"] > 1:
            _say("Not waiting any longer. It may still be running on the GPU, and the GPU still costs credits.%s" % self._until())
            raise KeyboardInterrupt
        _say("Stopping it on the GPU ... (again: stop waiting)")
        try:
            self._ssh(box + "interrupt " + jid, timeout=20)
        except (_Cut, GpuError):
            pass

    def _event(self, raw, st, sink):
        try:
            e = json.loads(raw)
            t = e["t"]
            if t == "skip":
                sink.text("err", "\n[... %s left out ...]\n" % _size(int(e["bytes"])))
                st["at"] = int(e["to"])
                return
            if t == "beat":
                st["seen"] = time.time()
                return
            if t == "gone":
                st["end"] = {"code": 137, "error": "the Python on the GPU ended, perhaps it ran out of memory; its variables are gone"}
                return
            st["at"] += len(raw)
            if t == "end":
                st["end"] = {"code": int(e["code"]), "error": re.sub(r"[^\w. ]", "", str(e.get("error") or ""))[:80], "lost": int(e.get("lost") or 0)}
            elif st.setdefault("shown", 0) < SHOWN:
                st["shown"] += len(raw)
                if t in ("out", "err"):
                    sink.text(t, str(e["s"]))
                elif t == "img":
                    sink.image(e.get("mime"), base64.b64decode(e["b64"], validate=True))
        except (ValueError, KeyError, TypeError, AttributeError):
            pass                     # not something we know: never shown, never run

    # ---- files
    def put(self, path, to=None):
        """Copies a file or folder into ~/work (or the folder `to` there)."""
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(path):
            raise GpuError("bad_request", "There is no file or folder %s here." % path)
        n = [0, 0]

        def pick(m):
            if not (m.isfile() or m.isdir()):
                return None          # links and devices stay here
            n[0] += m.isfile()
            n[1] += m.size
            if n[1] > FILES:
                raise GpuError("too_big", "That is more than %s. Let the GPU download it, or copy it in parts." % _size(FILES))
            m.uid = m.gid = 0
            m.uname = m.gname = ""
            return m
        with tempfile.TemporaryFile() as f:
            with tarfile.open(fileobj=f, mode="w:gz", compresslevel=1) as t:
                t.add(path, os.path.basename(path), filter=pick)
            dest = shlex.quote(posixpath.join(WORK, to or "."))

            def send():
                f.seek(0)
                return self._ssh("cd && mkdir -p -- %s && tar --no-same-owner -xzf - -C %s" % (dest, dest), src=f, timeout=1800)[0]
            self._alive()
            if self._tries(send):
                raise GpuError("unavailable", "The files could not be written on the GPU (is its disk full?).")
        _say("Sent %d file%s (%s)." % (n[0], "" if n[0] == 1 else "s", _size(n[1])))

    def get(self, path, to=".", overwrite=False):
        """Copies a file or folder from ~/work on the machine into the folder `to` here. Returns the paths of the files."""
        path = posixpath.normpath(path)
        top = posixpath.basename(path)
        if top in ("", ".", ".."):
            raise GpuError("bad_request", "Name a file or a folder, for example get(\"out\").")
        self._alive()
        with tempfile.TemporaryFile() as f:
            def fetch():
                f.seek(0)
                f.truncate()
                return self._ssh(self._program() + "pack %d %s" % (FILES, shlex.quote(path)), out=f, limit=FILES + (64 << 20), timeout=1800)[0]
            code = self._tries(fetch)
            if code == 3:
                raise GpuError("too_big", "%s is larger than %s. Copy it in parts." % (path, _size(FILES)))
            if code:
                raise GpuError("bad_request", "There is no %s on the GPU (paths start in ~/%s)." % (path, WORK) if code == 4 else "The files could not be read on the GPU.")
            f.seek(0)
            return _unpack(f, top, to, overwrite)

    def results(self):
        """The results that LogicPacks saved for this job. Only for accounts with the file store."""
        return [Info(name=x["name"], size=x["size"], deleted_at=x.get("deleted_at"), text="%s (%s)" % (_clean(x["name"]), _size(x["size"]))) for x in self._stored()]

    def _stored(self):
        try:
            return _api("GET", "/files?job=%s" % (self._view.get("job") or self.id)).get("files") or []
        except GpuError as e:
            if getattr(e, "http", None) == 503:
                raise GpuError("unavailable", "Your account has no file store. Copy results with get() while the GPU runs.") from None
            raise

    def download(self, name, to=".", overwrite=False):
        """Copies one saved result into the folder `to` here; works also after the GPU ended. Returns its path."""
        import urllib.parse
        import urllib.request
        from . import deploy
        x = next((x for x in self._stored() if x["name"] == name), None)
        if not x:
            raise GpuError("bad_request", "There is no saved result with that name; see results().")
        url, home = urllib.parse.urlsplit(x["download"]), urllib.parse.urlsplit(deploy.API)
        if (url.scheme, url.netloc) != (home.scheme, home.netloc):
            raise GpuError("unavailable", "The server's link is not one of ours, so it was not opened.")
        dest = _place(os.path.realpath(os.path.expanduser(to)), name)
        if os.path.lexists(dest) and not overwrite:
            raise GpuError("file_exists", "%s exists here already. Pass overwrite=True to replace it." % dest)
        try:
            with urllib.request.urlopen(urllib.request.Request(x["download"], headers={"User-Agent": "logicpacks"}), timeout=120) as r:
                _write(dest, r, x["size"])
        except OSError:
            raise GpuError("connection_lost", "The download broke off. Call download() again.") from None
        return dest


# ------------------------------------------------------------------ files that come from the machine
def _size(n):
    return "%.1f GB" % (n / 1e9) if n >= 1e9 else "%.1f MB" % (n / 1e6) if n >= 1e6 else "%d KB" % max(1, n // 1000)


def _place(root, name):
    """Where a file named by the machine goes: inside root, whatever its name says and whatever links lie there."""
    parts = name.split("/")
    if any(p in ("", ".", "..") or re.search(r'[\\\x00-\x1f]' if not util.IS_WIN else r'[\\:*?"<>|\x00-\x1f]|[. ]$', p) for p in parts):
        raise GpuError("bad_request", "The machine sent a file name that is not safe here, so nothing was saved from it.")
    dest = os.path.join(root, *parts)
    if os.path.commonpath([root, os.path.realpath(os.path.dirname(dest))]) != root:
        raise GpuError("bad_request", "A link in the target folder leads out of it, so nothing was saved there.")
    return dest


def _write(dest, src, size):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".lp-")
    try:
        left = size
        with os.fdopen(fd, "wb") as f:
            while left:
                b = src.read(min(left, 1 << 20))
                if not b:
                    raise OSError("short")
                f.write(b)
                left -= len(b)
        os.chmod(tmp, 0o644)         # never executable
        os.replace(tmp, dest)
    except BaseException:
        os.unlink(tmp)
        raise


def _unpack(f, top, to, overwrite):
    root, out, total = os.path.realpath(os.path.expanduser(to)), [], 0
    try:
        with tarfile.open(fileobj=f, mode="r:gz") as t:
            files = []
            for m in t:
                total += m.size
                if total > FILES or len(files) > 100000:
                    raise GpuError("too_big", "That is more than %s. Copy it in parts." % _size(FILES))
                if m.isfile():       # folders come with their files; links and devices are left out
                    if m.name != top and not m.name.startswith(top + "/"):
                        raise GpuError("bad_request", "The machine sent files that were not asked for, so nothing was saved.")
                    files.append((m, _place(root, m.name)))
            old = [d for _, d in files if os.path.lexists(d)]
            if old and not overwrite:
                raise GpuError("file_exists", "%s%s here already. Pass overwrite=True to replace." % (old[0], " exists" if len(old) == 1 else " and %d more files exist" % (len(old) - 1)))
            for m, d in files:
                _place(root, m.name)
                _write(d, t.extractfile(m), m.size)
                out.append(d)
    except (tarfile.TarError, OSError, EOFError) as e:
        if isinstance(e, OSError) and e.errno:
            raise GpuError("bad_request", "The files could not be saved here: %s." % e.strerror) from None
        raise GpuError("connection_lost", "The copy arrived incomplete. Call get() again.") from None
    _say("Got %d file%s (%s)." % (len(out), "" if len(out) == 1 else "s", _size(total)))
    return out


# ------------------------------------------------------------------ the screen
class _Screen:
    """Where output goes: the terminal, or the notebook's cell. Pictures only as PNG or JPEG, and only if they are."""

    def __init__(self):
        self.live = _notebook() or bool(sys.stderr and sys.stderr.isatty())

    def text(self, t, s):
        f = sys.stdout if t == "out" else sys.stderr
        try:
            f.write(s)
        except UnicodeEncodeError:   # a Windows console with an old code page
            f.write(s.encode(f.encoding or "ascii", "replace").decode(f.encoding or "ascii"))
        f.flush()

    def image(self, mime, raw):
        if not (mime == "image/png" and raw[:8] == b"\x89PNG\r\n\x1a\n" or mime == "image/jpeg" and raw[:3] == b"\xff\xd8\xff"):
            return
        if _notebook():
            from IPython.display import display
            display({mime: base64.b64encode(raw).decode()}, raw=True)
        else:
            self.text("out", "[a picture; notebooks show it]\n")


class _Clock:
    """Elapsed time and credits of a long cell, at most every BEAT_S seconds: one line that is replaced in a notebook."""

    def __init__(self, g):
        v = g._view
        self.t0 = self.last = time.time()
        self.rate, self.since, self.most, self.id = v.get("credits_per_hour"), v.get("started"), g._most(), None

    def line(self):
        s = _span(time.time() - self.t0)
        if self.rate and self.since:
            used = math.ceil(self.rate * max(0, time.time() - self.since) / 3600.0)
            s += ", about %s used since the GPU started" % _credits(int(min(used, self.most) if self.most else used))
        return s

    def tick(self):
        if time.time() - self.last >= BEAT_S:
            self.last = time.time()
            self.show("Running for " + self.line())

    def show(self, s):
        if not _notebook():
            return _say("[%s]" % s)
        from IPython.display import display
        new = self.id is None
        self.id = self.id or "lp-" + secrets.token_hex(6)
        display({"text/plain": s}, raw=True, display_id=self.id, update=not new)

    def done(self):
        if self.id:
            self.show("Ran for " + self.line())


# ------------------------------------------------------------------ notebooks
def _magic(line, cell=None):
    """%%gpu runs the cell on the GPU that is running; it never starts one. %%gpu --restart clears the variables first."""
    words = line.split()
    if words not in ([], ["--restart"]):
        raise GpuError("bad_request", "%%gpu knows only --restart. Start a GPU with gpu.start().")
    g = _active if _active and not _active._over else current()
    if not g:
        raise GpuError("not_running", "No GPU is running. Start one with gpu.start(); it shows the price and asks first.")
    if words:
        g.restart()
    if (cell or "").strip():
        g.cell(cell)


def load_ipython_extension(ip):
    ip.register_magic_function(_magic, "line_cell", "gpu")


if _shell():
    load_ipython_extension(_shell())
