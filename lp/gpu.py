"""logicpacks gpu: live GPU prices, GPU grants and GPU launches.

Three ways to get a GPU:
  1. Bring your own provider account: `logicpacks gpu launch --gpu 4090 --hours 1` rents on YOUR Vast.ai account with the
     key in your local LogicPacks vault (VAST_API_KEY; it never leaves this machine and is never sent to LogicPacks).
     Spend cap (--max-credits), a credits-per-hour ceiling, auto-stop at the hour limit (lp machine guard + reaper).
  2. Apply for a GPU grant: `logicpacks gpu grant apply --idea ... --github ...`. We aim to review within 24 hours. An
     approved grant adds GPU credits (default 60: a bit over an hour on an RTX 4090, longer on smaller cards) and
     `logicpacks gpu launch --grant <id> --gpu 3090` runs a box on our account through our server
     (our provider key stays on our server). Credits are used per started minute, rounded up to a whole credit at the end
     (at least 1 credit a run); the box stops at zero or the limit.
  3. No GPU needed: LogicPacks Deploy (CPU backends).

Accounts: grants use your LogicPacks account: sign in with `lp login` (no account yet: `logicpacks gpu login --email you@example.com` makes one).
Status of a grant: https://logicpacks.io/gpu/status?id=<id> and `logicpacks gpu grant status`; we also answer by email.

SSH key: `logicpacks gpu launch` gives the GPU one public key and prints which (key: ... SHA256:...). It takes --key FILE, else
LP_GPU_KEY, else ~/.ssh/id_ed25519 (then id_ecdsa, id_rsa), else lp's own key in ~/.logicpacks/gpu (made once, nothing to set up).
exec, put, get and the ssh line it prints use that same key. `logicpacks gpu doctor [gl_id]` checks the way in without renting.
"""
import argparse
import json
import os
import re
import shlex
import sys
import time

from . import deploy as D
from . import money
from .util import LpError


def _cr(n):
    """1 credit, 2 credits (a GPU run costs at least 1 credit: per started minute, rounded up to a whole credit at the end)."""
    return "%s credit%s" % (n, "" if n == 1 else "s")


IMAGES = {
    "pytorch": {"image": "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime", "recipe": "gpu"},
    "cuda": {"image": "nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04", "recipe": "gpu"},
    "comfyui": {"image": "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime", "recipe": "comfyui"},
    "ollama": {"image": "nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04", "recipe": None},   # grant boxes only for now
}
NAMES = {"3060": "RTX 3060", "3090": "RTX 3090", "4090": "RTX 4090", "a4000": "RTX A4000", "4060 ti": "RTX 4060 Ti", "4060ti": "RTX 4060 Ti",
         "a6000": "RTX A6000", "l40s": "L40S"}
TERMS = "https://logicpacks.io/gpu/terms"
DEFAULT_GPU = "3060"     # one default on our credits for run, price and launch, the cheapest card (as the server and the web's GPU tab)
# Same wording as logicpacks.io/gpu (landing src/gpu.js GPU_FREE_NOTICE); printed once, on the first launch on our account.
GPU_NOTICE = ("Grant GPUs run on independent GPU cloud hosts. Free compute comes with free risks: a host can "
              "fail to start or drop mid-run, and a box keeps nothing after it stops, so copy your results off as you go. "
              "Status: https://status.logicpacks.io")
# On a launch from paid GPU credits no grant and no free compute is used: the same risks, without those words (r3-gpu-credits-launch-grant-notice).
CREDITS_NOTICE = ("GPUs run on independent GPU cloud hosts: a host can fail to start or drop mid-run, and a box keeps nothing after it "
                  "stops, so copy your results off as you go. Status: https://status.logicpacks.io")
PAGE = "https://logicpacks.io/gpu"
CREDITS_NOTE = "GPU credits are GPU time: a bigger card uses them faster."


def _ssh_note(d):
    """What "ssh" in a launch is worth for a person. Only for --json: programs read the address there, and so does an AI that passes it on."""
    if d.get("connect_note"):
        return "Only works with the key this GPU was started with, not from other computers. How people get in is in connect_note."
    if d.get("connect") or not os.environ.get("LP_MACHINE"):      # the server says this address is the way in; or the person's own computer, with its own key
        return None
    return "Only works with the key this GPU was started with, not from other computers. People get in with GPU tab > Connect on https://logicpacks.io/m"


def _noted(obj):
    if not isinstance(obj, dict):
        return obj
    if isinstance(obj.get("grant_launches"), list):
        return dict(obj, grant_launches=[_noted(r) for r in obj["grant_launches"]])
    n = _ssh_note(obj) if obj.get("ssh") and str(obj.get("id")).startswith("gl_") else None
    return dict(obj, ssh_note=n) if n else obj


_SAID = [False]      # an error was already given as JSON (run(): not a second line)


def _out(obj, text=None):
    if isinstance(obj, dict) and obj.get("error") and D.OUT["json"]:
        _SAID[0] = True
    return D._out(money.scrub(_noted(obj)), text)   # --json: dollar fields become credit fields (lp/money.py)


def _tok():
    return D.secret(D.LPD_KEY, ["LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"])


def _signed_in():
    """Any sign-in api() can use, in the order D.lpd_token() picks it: a deploy token, else a LogicPacks key (LOGICPACKS_API_KEY, `lp login`).
    A GPU started with a key is listed with that key too."""
    return _tok() or D.secret("LOGICPACKS_API_KEY", ["LOGICPACKS_API_KEY"])


def api(method, path, body=None, auth=True):
    if auth:
        return D.lpd(method, "/v1/gpu" + path, body, timeout=120)
    t = _tok()
    h = {"Authorization": "Bearer " + t} if t else {}
    code, d = D.http(method, D.API + "/v1/gpu" + path, body, h, timeout=120)
    if code >= 300:
        why = D.offline_text(d) if d.get("error") == "origin_offline" else (d.get("error") or d)
        e = LpError("LogicPacks GPU: %s" % why, code=2)
        e.http, e.kind = code, d.get("kind")
        raise e
    return d


# ------------------------------------------------------------------ prices / config
VRAM_SIZES = (4, 6, 8, 10, 11, 12, 16, 20, 24, 32, 40, 48, 80, 94, 96, 141, 180, 192)


def vram_label(gb):
    """The card's marketed memory: hosts report what is usable (an L40S says 45, a 48 GB card), so a figure just under a known size
    (within 12%) is shown as that size."""
    try:
        gb = float(gb or 0)
    except (TypeError, ValueError):
        return 0
    for size in VRAM_SIZES:
        if gb <= size <= gb * 1.12:
            return size
    return int(round(gb))


def cmd_prices(a):
    d = api("GET", "/prices", auth=False)
    if D.OUT["json"]:
        return _out(d)
    u = money.usd()
    print("GPU prices: what hosts ask for one GPU now, updated %s, in %s per hour. A launch on our credits is billed at the host it gets,\n"
          "per started minute, rounded up to a whole credit at the end (at least 1 credit a run): `logicpacks gpu price --gpu 3060` "
          "gives the most it can cost before anything starts."
          % (d.get("updated_iso") or "-", "dollars" if u else "credits"))
    print("%-11s %5s %10s %10s %6s  %s" % ("GPU", "VRAM", "LOWEST/H", "MEDIAN/H", "AVAIL", "GRANT"))

    def h(r, which):
        c = money.per_hour(r, which)
        return "-" if c is None else ("$%.3f" % (c * money.CREDIT_USD)) if u else "%.1f" % c
    for r in d.get("models") or []:
        if not r.get("available"):
            print("%-11s %5s %10s %10s %6s" % (r["gpu"], "-", "-", "-", 0))
            continue
        print("%-11s %4dG %10s %10s %6d  %s" % (r["gpu"], vram_label(r.get("vram_gb")), h(r, "lowest"), h(r, "median"),
                                                r["available"], "yes" if r.get("grant_ok") else ""))
    print("(%s)" % d.get("filter", ""))
    return 0


# ------------------------------------------------------------------ account
def cmd_login(a):
    if _tok() and not a.email:
        me = D.lpd("GET", "/v1/me")
        return _out(me, "Signed in as @%s (LogicPacks account on this machine)." % me["handle"])
    handle = a.handle
    if not handle:
        handle = D.re.sub(r"[^a-z0-9-]", "", (os.environ.get("USER") or "me").lower())[:20] or "me"
    email = a.email or (input("Email (for this grant only): ").strip() if sys.stdin.isatty() else "")
    if not email:
        raise LpError("--email is needed")
    if not a.accept_terms:
        if not sys.stdin.isatty():
            raise LpError("read the terms at %s, then pass --accept-terms" % TERMS)
        if input("Accept the terms at %s? [y/N] " % TERMS).strip().lower() not in ("y", "yes"):
            raise LpError("terms not accepted")
    d = D.lpd("POST", "/v1/signup", {"handle": handle, "email": email, "accept_terms": True, "label": "cli-gpu", "purpose": "gpu"},
              auth=False)
    D.store_secret(D.LPD_KEY, d["token"], D.API.split("/")[2])
    d.pop("token")
    d["stored"] = D.LPD_KEY + " (local vault)"
    return _out(d, "Signed in as @%s." % d["handle"])


def _for_keys(path, hint):
    """api("GET"/"POST", path) on a route that refuses LogicPacks keys (403 not_for_keys; the server's allowlist): its words and code stay,
    plus where a key can see the same."""
    def call(method, body=None):
        try:
            return api(method, path, body)
        except LpError as e:
            if getattr(e, "kind", None) == "not_for_keys":
                e.args = ("%s\n%s" % (e, hint),) + e.args[1:]
            raise
    return call


def cmd_credits(a):
    d = _for_keys("/credits", "With a key, `logicpacks gpu price --gpu 3060` shows your GPU credits; logicpacks.io/gpu shows them too.")("GET")
    for k in ("usd_equivalent", "unit"):   # servers may still send a value in money: GPU credits are GPU time
        d.pop(k, None)
    if D.OUT["json"]:
        return _out(d)
    print("@%s: %d GPU credits" % (d["handle"], d["balance"]))
    print("  " + CREDITS_NOTE)
    if d["balance"]:              # with 0 credits, seven lines of "about 0 min" said nothing (r2-gpu-credits-burn-rows-confusing)
        for g, m in sorted((d.get("minutes_at_median") or {}).items()):
            print("  about %d min on %s at today's median price" % (m, g))
    for r in _ledger_rows(d.get("ledger") or [])[:8]:
        print("  %s %+5d %-7s %s" % (time.strftime("%m-%d %H:%M", time.gmtime(r["ts"])), r["delta"], r["kind"], r.get("note") or r.get("ref") or ""))
    if not d["balance"]:
        print("No credits: apply for a grant (logicpacks gpu grant apply) or bring your own Vast account (logicpacks gpu launch --gpu 4090).")
    return 0


def _ledger_rows(rows):
    """The ledger as a person reads it: the burns of one GPU run (one row per started minute that crossed a credit) are one row with the run's
    total, "RTX A6000, 6 min  -5", not four rows where "6 min  -1" read as 6 minutes for 1 credit (r2-gpu-credits-burn-rows-confusing)."""
    out, at = [], {}
    for r in rows:
        ref = r.get("ref")
        if r.get("kind") == "burn" and ref and ref in at:
            t = out[at[ref]]
            t["delta"] += r["delta"]
            continue
        out.append(dict(r))
        if r.get("kind") == "burn" and ref:
            at[ref] = len(out) - 1           # newest first: the first row of a run has its latest minutes in its note
    return out


# ------------------------------------------------------------------ grants
def cmd_grant(a):
    g = a.gcmd
    if g == "apply":
        idea = a.idea
        if a.idea_file:
            with open(a.idea_file) as f:
                idea = f.read()
        if not idea or not a.github:
            raise LpError("--idea (or --idea-file) and --github are needed")
        body = {"idea": idea, "github": a.github, "sdg": a.sdg, "gpu": a.gpu or "any", "minutes": a.minutes}
        if getattr(a, "email", None):         # as the web form: our answer by mail too, once confirmed (r2-gpu-grant-apply-cli-fields)
            body["email"] = a.email
        d = api("POST", "/grants", body, auth=False)
        return _out(d, "Applied: %s (status: %s)\n%s\nStatus: logicpacks gpu grant status %s   or  %s" % (
            d["id"], d["status"], d.get("message", ""), d["id"], d["status_url"]))
    if g == "status":
        if a.id:
            a.id = _grant_id(a.id)
            d = api("GET", "/grants/" + a.id, auth=False)
            return _out(d, _grant_line(d))
        d = _for_keys("/grants", "Your grants: https://logicpacks.io/gpu (signed in), or `logicpacks gpu grant status <id>` with a grant's id.")("GET")
        if D.OUT["json"]:
            return _out(d)
        if not d["grants"]:
            print("no grant applications on this account (logicpacks gpu grant apply)")
        for x in d["grants"]:
            print(_grant_line(x))
        return 0
    if g == "claim":
        a.id = _grant_id(a.id)
        d = _for_keys("/grants/%s/claim" % a.id, "Claim it on https://logicpacks.io/gpu/status?id=%s, signed in." % a.id)("POST")
        return _out(d, "%s\nBalance: %d GPU credits." % (_grant_line(d), d.get("balance", 0)))
    raise LpError("usage: logicpacks gpu grant apply|status|claim")


def _grant_id(v):
    """A grant's id as given, or taken out of the status link that the help and the site tell people to copy
    (https://logicpacks.io/gpu/status?id=gg_...; it was sent as the id and came back "not found": r2-gpu-grant-status-url-not-found)."""
    v = str(v or "").strip()
    m = re.search(r"[?&#]id=(gg_[A-Za-z0-9_-]+)", v) or re.search(r"/(gg_[A-Za-z0-9_-]+)/?$", v)
    if m:
        return m.group(1)
    if "://" in v or "/" in v:
        raise LpError("give the grant's id (gg_...) or its status link https://logicpacks.io/gpu/status?id=gg_...", code=2)
    return v


def _grant_line(d):
    s = "%s  %s" % (d["id"], d["status"])
    if d["status"] == "approved":
        s += "  %d GPU credits" % (d.get("credits") or 0)
    if d.get("note"):
        s += "  note: %s" % d["note"]
    if d["status"] == "pending":
        s += "  (we aim to review within 24 hours)"
    if d.get("next"):
        s += "\n  next: " + d["next"]
    return s


# ------------------------------------------------------------------ launch
def pick_key(path=None, make=True):
    """(private key file or None, public key) a GPU is started with: --key FILE (the private key or its .pub), else LP_GPU_KEY, else the
    first of ~/.ssh/id_ed25519, id_ecdsa, id_rsa that has its .pub, else lp's own key for GPUs (made once). One rule for launch, exec, put,
    get, the printed ssh line and gpu doctor (28 Dec: they could pick different files, and the login failed)."""
    path = path or os.environ.get("LP_GPU_KEY")
    if path:
        p = os.path.expanduser(path)
        pub, priv = (p, p[:-4]) if p.endswith(".pub") else (p + ".pub", p)
        if not os.path.isfile(pub):
            if os.path.isfile(priv):
                k = _derive_pub(priv)
                if k:
                    return priv, k
            raise LpError("There is no public key %s (make one: ssh-keygen -t ed25519 -f %s). Nothing was started." % (pub, priv), code=2)
        return (priv if os.path.isfile(priv) else None), _read_pub(pub)
    for n in ("id_ed25519", "id_ecdsa", "id_rsa"):
        priv = os.path.join(os.path.expanduser("~"), ".ssh", n)
        if os.path.isfile(priv + ".pub"):
            try:
                return (priv if os.path.isfile(priv) else None), _read_pub(priv + ".pub")
            except LpError:
                continue
    from . import gpu_session
    if not make:                 # gpu doctor writes nothing: lp's own key is made at the first launch (r2-gpu-cli-small-inconsistencies)
        k = os.path.join(util_home(), "gpu", "id_ed25519")
        if os.path.isfile(k) and os.path.isfile(k + ".pub"):
            return k, _read_pub(k + ".pub")
        return None, None
    try:
        return gpu_session._key()
    except gpu_session.GpuError as e:
        raise LpError(str(e), code=2)


def util_home():
    from . import util
    return util.home()


def _read_pub(p):
    with open(p, encoding="utf-8", errors="replace") as f:
        k = f.read().strip()
    if not k.startswith(("ssh-", "ecdsa-", "sk-")) or "PRIVATE" in k:
        raise LpError("%s is not an SSH public key. Nothing was started." % p, code=2)
    return k


def _derive_pub(priv):
    import subprocess
    try:
        r = subprocess.run(["ssh-keygen", "-y", "-f", priv], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.startswith(("ssh-", "ecdsa-", "sk-")) else None
    except (OSError, subprocess.SubprocessError):
        return None


def fingerprint(pub):
    """SHA256:... as ssh-keygen -l shows it, and as the server names a GPU's key (key_fingerprint)."""
    import base64
    import hashlib
    try:
        return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(pub.split()[1], validate=True)).digest()).decode().rstrip("=")
    except (IndexError, ValueError):
        return None


def _ssh_key(path):
    return pick_key(path)[1]


def _price_key(path):
    """The server wants a public key even for a price: the one a launch would take (pick_key). Nothing is started."""
    return _ssh_key(path)


MIN_MINUTES, MAX_MINUTES = 5, 120       # the server's limits for a GPU on our credits (deployd/gpu.py: minutes must be 5-120)


def _minutes(v):
    """--minutes: whole minutes (7.5 was an argparse 'invalid int value'; 0 and -5 a different message from 3: r4-gpu-minutes-limits-mismatch)."""
    try:
        f = float(v)
    except ValueError:
        raise argparse.ArgumentTypeError("--minutes is a number of minutes (%d-%d on GPU credits), not %r" % (MIN_MINUTES, MAX_MINUTES, v))
    if f != int(f):      # 0, -5 and 3 all get the one 5-120 sentence from _credit_minutes
        raise argparse.ArgumentTypeError("--minutes is whole minutes, %d-%d on GPU credits (got %s)" % (MIN_MINUTES, MAX_MINUTES, v))
    return int(f)


def _credit_minutes(m):
    """A launch or price on our credits: the server's 5-120 minutes, said before anything is sent (--hours 3 came back as 'minutes must be 5-120')."""
    if not MIN_MINUTES <= m <= MAX_MINUTES:
        raise LpError("a GPU on credits runs %d-%d minutes (2 hours at most); %d minutes was asked for. Nothing was started." % (MIN_MINUTES, MAX_MINUTES, m), code=2)
    return m


def cmd_launch(a):
    if getattr(a, "minutes", None) is not None:
        a.hours = a.minutes / 60.0
    if a.image and a.image not in IMAGES:
        raise LpError("--image must be one of: %s" % ", ".join(IMAGES))
    if a.grant or a.credits:
        return launch_credits(a)
    return launch_byo(a)


def _notice_once(grant=True):
    from . import util
    mark = os.path.join(util.home(), "gpu-notice-seen")
    if os.path.exists(mark):
        return
    sys.stderr.write("Note: %s\n" % (GPU_NOTICE if grant else CREDITS_NOTICE))
    try:
        os.makedirs(os.path.dirname(mark), exist_ok=True)
        open(mark, "w").close()
    except OSError:
        pass


YES_MAX_S = 930      # the server ends a question after 15 minutes at the latest


def open_yes(url):
    """The page with the question, in the browser of a person who sits at this computer. Never inside a workspace, in CI or over ssh."""
    if os.environ.get("LP_MACHINE") or os.path.exists("/etc/lpm/env") or any(os.environ.get(k) for k in ("CI", "SSH_CONNECTION", "SSH_TTY")):
        return False
    if not (sys.stdin and sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    import webbrowser
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def send_launch(body, say, call=None, over=None):
    """POST /launch, once. In a workspace the server can first want a yes from its owner, given in the browser on our launcher; then this
    shows where to click and waits. The server starts the GPU when the yes is clicked, with exactly these values. over: says that the one who asked doesn't want it any more."""
    import urllib.parse
    call = call or api
    from . import net, util
    claim = {k: " ".join(os.environ[e].split())[:60] for k, e in (("asked_by", "LP_ASKED_BY"), ("project", "LP_PROJECT")) if os.environ.get(e, "").strip()}
    net.close_all()   # a request on a reused connection is sent again when that connection drops: a launch must go out once
    try:
        d = call("POST", "/launch", dict(body, can_wait=True, **claim))
    except LpError as e:
        if getattr(e, "http", None) == 426 and "shown_limit_gb" in str(e) and not body.get("shown_limit_gb"):      # the server's words there are for API users
            e.args, e.gpu_code = ("The download and upload limit for GPUs was switched on just now, after you saw the price. Nothing was rented or charged. "
                                  "Do the same again: it shows the limit first.",), "price_changed"
        raise
    if d.get("state") != "waiting_for_yes":
        if d.get("approved_by") == "daily_amount":
            say("Started within the daily amount that the owner of this workspace allows.")
        return d
    rid, url = str(d.get("request_id") or ""), str(d.get("confirm_url") or "")
    u = urllib.parse.urlsplit(url)
    if not re.match(r"^gy_[A-Za-z0-9_-]{6,60}$", rid) or u.scheme != "https" or not re.match(r"^([a-z0-9-]+\.)?logicpacks\.io$", u.netloc) or re.search(r"[\x00-\x20\x7f]", url):
        raise _no_yes("The server's answer makes no sense, so this does not wait for a yes. Nothing was started.")
    if os.environ.get("LP_GPU_ASK_FILE"):      # the workspace shows a card in the room; it asks the server for the values itself
        try:
            util.write_private(os.environ["LP_GPU_ASK_FILE"], rid)
        except OSError:
            pass
    until = float(d.get("expires_at") or 0)
    left = until - time.time()
    if not 0 < left <= YES_MAX_S:    # no time given, or this computer's clock is wrong: the server ends the question, this only stops a wait without end
        left = YES_MAX_S
    end = time.time() + left
    # the link stands alone on its line: notebooks and the workspace turn exactly that into a button
    say("The owner has to say yes to this GPU: %s, %s min, at most %s. Waiting until %s.\n%s"
        % (d.get("gpu"), d.get("minutes"), _cr(d.get("max_credits")), time.strftime("%H:%M UTC", time.gmtime(until or end)), url))
    open_yes(url)
    path = "/launch-request/" + rid
    try:
        while True:
            time.sleep(3)            # the server ends a request that nobody has asked about for 15 s
            if over and over():
                gl = _cancel(path, call)
                raise _no_yes(RUNS % gl if gl else "Stopped. No GPU is running for this.", "unavailable" if gl else "not_confirmed")
            try:
                r = call("GET", path)
            except LpError as e:
                if getattr(e, "http", None) in (403, 404):
                    raise
                r = {"state": "waiting_for_yes"}           # no answer decides nothing
            s = r.get("state")
            if s == "approved" and isinstance(r.get("launch"), dict) and r["launch"].get("id"):
                say("The owner said yes.")
                return r["launch"]
            if s == "declined":
                raise _no_yes("The owner said no. Nothing was started.")
            if s == "failed":
                raise _no_yes("The owner said yes, but no GPU could be started: %s" % (r.get("error") or "try again later"), "unavailable")
            if s != "waiting_for_yes" and s != "approved":
                raise _no_yes("Nobody said yes in time. Nothing was started.")
            if time.time() > end + 30:
                gl = _cancel(path, call)
                raise LpError(RUNS % gl if gl else "No answer from the server. If the owner clicked yes, a GPU may be running: check logicpacks gpu status", code=3)
    except KeyboardInterrupt:
        gl = _cancel(path, call)     # a late click must not start a GPU that nobody waits for
        if gl:
            say(RUNS % gl)
        raise


def _cancel(path, call):
    """Withdraws the question. When the owner's click came first the server has started a GPU, which nobody here waits for: stop it.
    The launch that still runs because it could not be stopped, else None."""
    try:
        r = call("DELETE", path) or {}
    except LpError:
        return None                  # the server ends a question that nobody asks about any more
    gl = r["launch"].get("id") if r.get("state") == "approved" and isinstance(r.get("launch"), dict) else None
    if not gl:
        return None
    for i in range(3):
        try:
            call("POST", "/launch/%s/stop" % gl)
            return None
        except LpError:
            time.sleep(1 + i)
    return gl


RUNS = "The owner's yes came first and a GPU was started, and it could not be stopped from here: logicpacks gpu stop %s"


def _no_yes(text, why="not_confirmed"):
    e = LpError(text, code=2)
    e.gpu_code = why                 # for gpu_session
    return e


def _server_asks_first():
    """Stops unless the server says that its previews never rent: one that doesn't know them takes a preview for a launch,
    before the person said yes. Read each time: the server can be set back to an older version."""
    if api("GET", "/config", auth=False).get("previews") is not True:
        raise LpError("Starting GPUs is briefly unavailable. Nothing was started or charged. Please try again later.", code=2)


def _preview(body):
    """What this launch would cost and include; rents nothing. The price, the traffic limit and what happens at it go to stderr."""
    sys.stderr.write("Checking the price ...\n")   # at once: the search for a machine can take a while
    sys.stderr.flush()
    _server_asks_first()
    d = api("POST", "/launch", dict(body, preview=True))
    if d.get("preview") is True:
        text = d.get("message") or "Downloads and uploads together: up to %s GB. %s" % (d.get("limit_gb"), d.get("at_limit") or "")
        sys.stderr.write(text.strip() + "\n")
    return d


def cmd_price(a):
    """The price of a launch on our credits. Sends only a preview, and only to a server whose previews never rent."""
    if a.image and a.image not in IMAGES:
        raise LpError("--image must be one of: %s" % ", ".join(IMAGES))
    if getattr(a, "hours", None) is not None:
        a.minutes = int(round(a.hours * 60))
    _credit_minutes(a.minutes)
    _server_asks_first()
    body = {"gpu": a.gpu, "minutes": a.minutes, "ssh_key": _price_key(a.ssh_key), "preview": True}
    if a.image:
        body["image"] = a.image
    d = api("POST", "/launch", body)
    if d.get("preview") is not True:
        raise LpError("Starting GPUs is briefly unavailable. Please try again later.", code=2)
    # the command carries the minutes that were priced (the credits may pay for fewer than asked: r2-gpu-price-cmd-hours-mismatch), in minutes
    # (--hours 0.0833 for 5 minutes: r4-gpu-minutes-limits-mismatch); words for whoever reads it, the person too (r4-gpu-price-text-agent-voice-grammar)
    m = d.get("minutes")
    mins = m if isinstance(m, int) and not isinstance(m, bool) and 0 < m < a.minutes else a.minutes
    said = re.sub(r"\b1 credits\b", "1 credit", (d.get("message") or "").strip())
    return _out(d, "%s\nYou have %s. Nothing was started. After a yes to this price, start it with:\n  logicpacks gpu launch --credits --gpu %s --minutes %d%s --yes --max-credits %s"
                % (said, D._cr(d.get("balance")), shlex.quote(a.gpu), mins, " --image " + a.image if a.image else "", d.get("max_credits")))


def _launch_sponsored(a, body):
    """Shows the limit of the machine, asks at a terminal, then launches. shown_limit_gb tells the server that the person saw this
    limit and said yes ("y" or --yes); the machine must include at least that much. Without a yes it is never sent."""
    ask = sys.stdin.isatty() and sys.stderr.isatty() and not a.yes and not D.OUT["json"]
    if not (ask or a.yes):
        raise LpError("Nothing was started: see the price with `logicpacks gpu price`, then launch with --yes, which accepts that price and the "
                      "download and upload limit for the person who pays.", code=2)
    most = getattr(a, "max_credits", None)
    if most is not None:
        if not re.match(r"^[1-9]\d{0,6}$", str(most)):
            raise LpError("--max-credits must be a whole number, 1 or more. Nothing was started.", code=2)
        most = int(most)
    elif D.OUT["json"]:
        raise LpError("Nothing was started: with --json, also pass --max-credits N, the most that the person agreed to (`logicpacks gpu price` shows it).", code=2)
    for again in (True, False):
        p = _preview(body)
        if p.get("preview") is not True:
            return p   # it launched although it says that previews never do: never launch twice
        if most is not None:
            if not isinstance(p.get("max_credits"), int) or p["max_credits"] > most:
                raise LpError("Nothing was started: this could now cost %s credits, more than the %d agreed to." % (p.get("max_credits"), most), code=2)
            body = dict(body, max_credits=most)      # the server's hard limit too, if the price moves in this moment
        if ask and p.get("needs_yes") is not True:   # else the owner of this workspace is asked in the browser: one question is enough
            sys.stderr.write("Launch it? [y/N] ")
            sys.stderr.flush()
            if sys.stdin.readline().strip().lower() not in ("y", "yes"):
                raise LpError("not launched")
        sys.stderr.write("Starting ...\n")   # at once: the server's answer can take a while
        sys.stderr.flush()
        try:
            return send_launch(dict(body, shown_limit_gb=p["limit_gb"]) if p.get("limit_gb") else body, lambda t: (sys.stderr.write(t + "\n"), sys.stderr.flush()))
        except LpError as e:
            # 409: the machines left include less than was shown. Show the new limit and ask again; with --yes, stop.
            if not (again and ask and getattr(e, "http", None) == 409):
                raise
            sys.stderr.write("%s\n" % e)


def _rate(d):
    """The per-hour rate of a launch on our credits: the server's credits_per_hour, the figure it quotes and bills (the host's price, rounded
    up to whole credits). The host's price (dph) only from a server that does not send it, and in dollars for LP_MONEY=usd (operators)."""
    c = d.get("credits_per_hour")
    if c is None or isinstance(c, bool) or money.usd():
        return money.money(d.get("dph") or 0, "/h")
    return money.cr(float(c) * money.CREDIT_USD, "/h")


def _traffic(d):
    """The warning of a running launch (from 50% of its traffic limit) and how to copy the files; empty before that."""
    t = d.get("traffic") or {}
    if not t.get("note"):
        return ""
    return "\n  " + t["note"] + ("\n  copy your files: " + t["copy"] if t.get("copy") and not t.get("saved") else "")


def _way_in(d):
    """How a person gets in. A GPU started in a workspace knows only that workspace's key: the server then names the one command for their own
    computer (connect_note), and its bare address is not shown as if it were a way in."""
    if not d.get("ssh"):
        return ""
    return "\n  " + (d.get("connect_note") or _with_key(d))


def _with_key(d):
    """The ssh line with the key this GPU was started with on this computer (ssh's own default may be another key)."""
    from . import gpu_session
    k = d.get("key_file") or (gpu_session.remembered(d["id"]) if str(d.get("id", "")).startswith("gl_") else None)
    m = re.match(r"^ssh (-p \d+ .+)$", d["ssh"])
    return "ssh -i %s %s" % (shlex.quote(k), m.group(1)) if k and m else d["ssh"]


def _keep(d):
    """For a machine that runs: which files go when it ends, and how to copy them first."""
    m = re.match(r"^ssh -p (\d+) (root@[\w.:-]+)$", d.get("ssh") or "")
    t = d.get("traffic") or {}
    if not m or t.get("note"):                  # near the traffic limit the server says it itself
        return ""
    copy = "lpm-gpu get YOUR_FILES   (in the workspace)" if "lpm-gpu" in (d.get("connect_note") or "") else "scp -r -P %s %s:/root/YOUR_FILES ." % m.groups()
    if t.get("saved"):                          # lp-save is at work there now
        return "\n  the results of its job are being saved to your file store; other files on it are deleted when it ends. Copy those first: " + copy
    if d.get("file_store"):
        return "\n  when it ends, its files are deleted, except results that a job saved to your file store. Copy the others first: " + copy
    return "\n  its files are deleted when it ends; copy them first: " + copy


def _gone(d):
    """After a stop. Nothing for a machine that never ran, and no "deleted" while the provider has not confirmed the end."""
    if not d.get("started"):
        return ""
    return ". Files that were only on it are deleted" if d.get("state") == "destroyed" else ". Files that are only on it are deleted when it ends"


def _progress(d):
    """What a launch that is still starting is doing, in the server's words. Once it runs: only while tools are still loading."""
    p = d.get("progress")
    if d.get("state") == "running" and isinstance(p, dict) and p.get("loading") and p.get("text"):
        return [p["text"]]
    if d.get("state") != "creating":
        return []
    said = [d.get("message"), p.get("text") if isinstance(p, dict) else None]
    return [t for i, t in enumerate(said) if t and t not in said[:i]]


def _wait(d, polls):
    """Follow a launch until it is ready, ended, or `polls` x 10 s are over. Returns (launch, error of the last poll or None).
    A poll that fails ends nothing: the machine was launched and may still come up, so ask again."""
    shown, err = [], None
    for _ in range(polls):
        if d.get("state") != "creating":
            break
        for t in _progress(d):
            if t not in shown and not D.OUT["json"]:
                sys.stderr.write("%s\n" % t)
                sys.stderr.flush()
        shown = _progress(d)
        time.sleep(10)
        try:
            d, err = api("GET", "/launch/" + d["id"]), None
        except LpError as e:
            err = e
    return d, err


def _wait_result(d, polls, err):
    """(exit code, error) of launch --wait: 0 it was ready, 1 it ended before that, 3 it is still starting (nothing is decided yet)."""
    if d.get("state") == "creating":
        return 3, "%s is still starting after %d s%s. It may still come up, and it is billed from then on. Check it: logicpacks gpu status %s   Stop it: logicpacks gpu stop %s" % (
            d["id"], polls * 10, " (last check failed: %s)" % err if err else "", d["id"], d["id"])
    if d.get("state") == "running" or d.get("started"):   # started: it was ready, and a short job can be over by the next poll
        return 0, None
    return 1, "%s ended before it was ready: %s" % (d["id"], d.get("end_reason") or d.get("state"))


def launch_credits(a):
    minutes = _credit_minutes(int(round(float(a.hours) * 60)) if a.hours else 60)
    # Before any note, key or "see the price": signed out, the person was told to see a price that then said "not signed in", and a grant that
    # does not exist got the same text (r5-gpu-launch-signed-out-message).
    if not _signed_in():
        raise LpError("not signed in to LogicPacks on this computer: run `logicpacks login` (opens the browser), or set LOGICPACKS_API_KEY to a key "
                      "that can use GPUs. Nothing was started.", code=2)
    if a.grant:
        a.grant = _grant_id(a.grant)
        try:
            g = api("GET", "/grants/" + a.grant, auth=False)
        except LpError as e:
            if getattr(e, "http", None) != 404:
                g = {}       # not readable now: the launch itself says what the server thinks
            else:
                raise LpError("there is no grant %s (logicpacks gpu grant status %s). Nothing was started." % (a.grant, a.grant), code=2)
        if g.get("status") not in (None, "approved"):
            raise LpError("grant %s is %s, not approved: nothing was started (logicpacks gpu grant status %s)" % (a.grant, g.get("status"), a.grant), code=2)
    _notice_once(grant=bool(a.grant))
    priv, pub = pick_key(a.ssh_key)
    body = {"gpu": a.gpu or DEFAULT_GPU, "minutes": minutes, "ssh_key": pub, "grant": a.grant}
    if a.image:                 # without a choice the server takes its standard setup, so a better one reaches people without a new version
        body["image"] = a.image
    if not D.OUT["json"]:
        sys.stderr.write("key: %s (%s)\n" % (priv or "the public key you gave", fingerprint(pub)))
    d = _launch_sponsored(a, body)
    if d.get("id"):
        from . import gpu_session
        gpu_session.remember(d["id"], priv)
        d = dict(d, key_file=priv)
    code, why = 0, None
    ended = d.get("state") in ("destroyed", "failed")    # the launch answer itself: stopped before it started, in the server's words
    if a.wait and a.wait > 0:
        d, err = _wait(d, a.wait)
        code, why = _wait_result(d, a.wait, err)
        if why:
            d = dict(d, error=why)
    _out(d, "%s: %s %s at %s, up to %d min. %s%s" % (
        d["id"], d["state"], d["gpu"], _rate(d), d["minutes"], "\n  ".join(_progress(d)) or (d.get("message") if (d["state"] == "running" and not d.get("connect_note")) or ended else "") or "",   # an ended launch is not "Starting ..." any more
        _way_in(d) + (("\n  ended: " + d["end_reason"]) if d.get("end_reason") and not why else "") + _keep(d) + _traffic(d)))
    if why:
        sys.stdout.flush()
        sys.stderr.write("lp: %s\n" % why)
    return code


def launch_byo(a):
    from .machine import core, store, policy
    hours = float(a.hours or 1)
    info = IMAGES[a.image or "pytorch"]
    if not info["recipe"]:
        raise LpError("--image %s is on grant boxes only for now; on your own account use pytorch, cuda or comfyui" % a.image)
    cfg = store.config()
    mp = float(a.max_price) if a.max_price else float(cfg["max_price_usd_h"])
    if getattr(a, "max_credits_h", None):
        mp = float(a.max_credits_h) * money.CREDIT_USD
    spend = float(a.max_credits) * money.CREDIT_USD if getattr(a, "max_credits", None) else (float(a.max_spend) if a.max_spend else None)
    if spend:
        mp = min(mp, spend / hours)
        if mp <= 0.01:
            raise LpError("a cap of %s for %.1f h leaves no GPU under %s" % (money.money(spend), hours, money.money(0.01, "/h")))
    policy.limits(mp, hours, cfg)
    if not cfg.get("allow_rent"):
        raise LpError("Renting on your own Vast account is opt-in. At a terminal run:\n"
                      "  logicpacks key add VAST_API_KEY --provider vast --hosts console.vast.ai   (your key, local vault only)\n"
                      "  logicpacks machine config allow_rent true\n"
                      "Daily cap: %s a day (change: logicpacks machine config daily_cap_credits <n>). Or apply for a grant: "
                      "logicpacks gpu grant apply" % money.money(float(cfg["daily_cap_usd"])), code=3)
    rec = core.up(info["recipe"], gpu=a.gpu or "4090", max_price=mp, max_hours=hours, provider="vast", label=None,
                  quiet=D.OUT["json"], allow_rent=True, vast_image=info["image"] if info["recipe"] == "gpu" else None)
    out = {"id": rec["id"], "provider": "vast (your account)", "gpu": rec.get("gpu"), "dph": rec.get("dph"), "max_hours": hours,
           "worst_case_usd": round(float(rec.get("dph") or 0) * hours, 3), "deadline": rec.get("deadline"),
           "ssh": "logicpacks machine ssh %s" % rec["id"], "stop": "logicpacks machine down %s" % rec["id"]}
    return _out(out, "%s ready on your own GPU account: %s at %s, auto-stop after %.1f h (at most %s).\n  ssh: %s\n  stop: %s"
                % (out["id"], out["gpu"], money.money(out["dph"] or 0, "/h"), hours, money.money(out["worst_case_usd"]), out["ssh"], out["stop"]))


def cmd_status(a):
    if getattr(a, "safe", False):        # for a screen that others can see: no address, no id, nothing new by accident
        if not a.id:
            raise LpError("--safe needs the id of a GPU", code=2)
        st = _session(a, lambda g: g.status(), alive=False)   # a stopped GPU says so (ended), not the SDK's "start a new one"
        return _out({k: st.get(k) for k in SAFE}, str(st))
    if a.id and a.id.startswith("gl_"):
        d = api("GET", "/launch/" + a.id)
        return _out(d, "%s %s %s %s, %s min, billed %s%s%s" % (
            d["id"], d["state"], d["gpu"], _rate(d), d.get("minutes"), _cr(d.get("billed")),
            _way_in(d), (("\n  ended: " + d["end_reason"]) if d.get("end_reason") else "") + "".join("\n  " + t for t in _progress(d)) + _keep(d) + _traffic(d)))
    out = {"grant_launches": [], "own_account": []}
    try:
        # the same sign-ins `gpu launch` and `gpu credits` use: a deploy token, the lp login key or LOGICPACKS_API_KEY
        signed = bool(_tok() or D.lpd_token())
    except LpError as e:
        signed, out["signed_in"], why = False, False, str(e)
    if signed:
        try:
            out["grant_launches"] = api("GET", "/launch")["launches"]
        except LpError as e:
            out["grant_error"] = str(e)
    else:
        out["signed_in"] = False
    try:
        from .machine import store
        out["own_account"] = [{"id": r["id"], "gpu": r.get("gpu"), "dph": r.get("dph"), "state": r.get("state"),
                               "deadline": r.get("deadline")} for r in store.live_records() if r.get("provider") == "vast"]
    except Exception:
        pass
    if not signed and not out["own_account"]:   # nothing to list here, and the server was not asked: say why, not "no GPUs"
        if D.OUT["json"]:
            _out(dict(out, error=why))
        raise LpError(why)
    if D.OUT["json"]:
        _out(out)
        return 2 if out.get("grant_error") else 0
    live = [r for r in out["grant_launches"] if r.get("state") in ("creating", "running")]      # every live one, however long the list
    for r in live + [r for r in out["grant_launches"] if r not in live][:max(0, 10 - len(live))]:
        print("logicpacks %s %-9s %-9s %s billed %s cr %s" % (r["id"], r["state"], r["gpu"], _rate(r), r.get("billed"),
                                                               ((_way_in(r) or "") if r.get("ssh") else r.get("end_reason") or "") + "".join("\n  " + t for t in _progress(r)) + _keep(r) + _traffic(r)))
    for r in out["own_account"]:
        print("own acct  %s %-9s %-9s %s" % (r["id"], r["state"], r.get("gpu") or "-", money.money(r.get("dph") or 0, "/h")))
    if out.get("grant_error"):      # never "no GPUs" when we could not ask: one may be running and billing
        print("lp: could not list your LogicPacks GPUs: %s" % out["grant_error"], file=sys.stderr)
        return 2
    if not out["grant_launches"] and not out["own_account"]:
        print("no GPUs (logicpacks gpu launch --gpu 4090 --hours 1)")
    if not signed:      # only GPUs of your own provider account were listed
        print("  Not signed in here, so GPUs started on logicpacks.io or with a key are not listed: run `lp login` or set LOGICPACKS_API_KEY.")
    return 0


SAFE = ("gpu", "state", "step", "steps", "ends_at", "seconds_left", "data_gb", "limit_gb", "credits_used", "max_credits")


def _cli_words(msg, gid):
    """gpu_session's errors name the Python calls (gpu.start(), gpu.current().stop()); here they are the commands."""
    return (str(msg).replace("gpu.current().stop()", "logicpacks gpu stop %s" % gid)
            .replace("gpu.current()", "logicpacks gpu status")
            .replace("gpu.start()", "logicpacks gpu launch --credits"))


def _session(a, fn, alive=True):
    """fn(the running GPU a.id) with gpu_session's errors as ours."""
    from . import gpu_session as S
    try:
        return fn(S.attach(a.id, key=getattr(a, "key", None), alive=alive))
    except S.GpuError as e:
        msg = _cli_words(e, a.id)
        if D.OUT["json"]:
            _out({"error": msg, "code": e.code})
        raise LpError(msg, code=3 if e.code == "connection_lost" else 2)


class _Keep:
    """The output of a command as text, for --json."""
    live = False

    def __init__(self):
        self.got = {"out": [], "err": []}

    def text(self, t, s):
        self.got[t].append(s)

    def image(self, mime, raw):
        pass


def cmd_exec(a):
    cmd = a.cmd
    if cmd[:1] == ["--key"] and len(cmd) > 1:      # `gpu exec gl_x --key FILE -- cmd`: after the id everything else is the command
        a.key, cmd = cmd[1], cmd[2:]
    cmd = cmd[1:] if cmd[:1] == ["--"] else cmd
    if not cmd:
        raise LpError("what should run there? logicpacks gpu exec %s -- nvidia-smi" % a.id, code=2)
    keep = _Keep() if D.OUT["json"] else None
    code = _session(a, lambda g: g.run(cmd[0] if len(cmd) == 1 else cmd, _sink=keep))
    if keep:
        _out({"exit_code": code, "stdout": "".join(keep.got["out"]), "stderr": "".join(keep.got["err"])})
    return code


def cmd_put(a):
    _session(a, lambda g: g.put(a.path, to=a.to))
    return _out({"ok": True}) if D.OUT["json"] else 0


def cmd_get(a):
    got = _session(a, lambda g: g.get(a.path, to=a.to or ".", overwrite=a.overwrite))
    return _out({"files": got}) if D.OUT["json"] else 0


SIGN_IN = "sign in with `lp login`, or set LOGICPACKS_API_KEY to a key that can use GPUs (logicpacks.io/access?tab=keys)"


def _one_way(why):
    """A server reason without its own '(logicpacks gpu login)' hint: the doctor names one way to sign in (lp login), not two."""
    return re.sub(r"\s*\((?:logicpacks|lp) gpu login[^)]*\)", "", why)


def _signed_in_check():
    """(ok, text) of the doctor's sign-in step. /credits refuses LogicPacks keys (403 not_for_keys) although they start GPUs: for a key
    the list of its own GPUs is asked instead, a route keys may use and that only reads. Not a price: an older server rents on one."""
    try:
        c = api("GET", "/credits")
        return True, "signed in; %s GPU credits" % c.get("balance", c.get("gpu", "?"))
    except LpError as e:
        why = _one_way(str(e).splitlines()[0])
        if getattr(e, "kind", None) != "not_for_keys":
            return False, why if "login" in why else "%s (%s)" % (why, SIGN_IN)       # one way to sign in per line (r4-gpu-bad-token-deploy-message)
    try:
        api("GET", "/launch")
        return True, "signed in with a LogicPacks key that can use GPUs (`logicpacks gpu price` shows its credits)"
    except LpError as e:
        return False, "%s (%s)" % (str(e).splitlines()[0], SIGN_IN)


class _NoKeyYet(Exception):
    pass


def cmd_doctor(a):
    """The way to a GPU, step by step, without renting one: nothing is started or charged. With a running GPU's id: also its address and the
    login with the key that would be used. Exit code 0 when every step works."""
    import shutil
    import socket
    import subprocess
    from urllib.parse import urlparse
    from . import gpu_session as S
    rows = []

    def step(name, ok, said):
        rows.append({"check": name, "ok": bool(ok), "detail": said})
        return ok
    u = urlparse(D.API)
    host, port = u.hostname or D.API, u.port or (80 if u.scheme == "http" else 443)
    try:
        step("dns", True, "%s is %s" % (host, socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)[0][4][0]))
    except OSError as e:
        step("dns", False, "%s does not resolve here (%s). This computer needs DNS for it, or a workspace (logicpacks.io) where it works" % (host, e))
    try:
        socket.create_connection((host, port), timeout=10).close()
        step("api", True, "a connection to %s port %d works" % (host, port))
    except OSError as e:
        step("api", False, "no connection to %s port %d (%s)" % (host, port, e))
    step("sign-in", *_signed_in_check())
    for t in ("ssh", "ssh-keygen"):
        step(t, shutil.which(t), "%s is %s" % (t, shutil.which(t) or "missing: install the OpenSSH client"))
    key = getattr(a, "key", None)
    try:
        priv, pub = pick_key(key, make=False)
        if pub is None:
            raise _NoKeyYet()
        fp = fingerprint(pub)
        mine = _derive_pub(priv) if priv and shutil.which("ssh-keygen") else None
        step("key", priv and (mine is None or mine.split()[:2] == pub.split()[:2]),
             "a new GPU takes %s (%s)%s" % (priv or "a public key without its private key here", fp,
                                            "" if priv and (mine is None or mine.split()[:2] == pub.split()[:2]) else ": its private key is missing or does not belong to it"))
    except _NoKeyYet:
        priv, fp = None, None
        step("key", True, "no ssh key here yet: the first launch makes lp's own (%s), your ~/.ssh is not changed" % os.path.join(util_home(), "gpu", "id_ed25519"))
    except LpError as e:
        priv, fp = None, None
        step("key", False, str(e))
    if a.id:
        try:
            d = api("GET", "/launch/" + a.id)
        except LpError as e:
            step("gpu", False, str(e))
            d = {}
        m = re.match(r"^ssh -p (\d+) \S+@(\S+)$", d.get("ssh") or "")
        if d and not m:
            step("gpu", False, "%s is %s, not running: nothing to connect to" % (a.id, d.get("state")))
        if m:
            port, h = int(m.group(1)), m.group(2)
            want = d.get("key_fingerprint")
            ks = S._own_keys(a.id, key)
            fps = {k: fingerprint(_derive_pub(k) or "") for k in ks}
            hit = [k for k, f in fps.items() if want and f == want]
            step("gpu key", hit or not want, ("%s opens it (%s)" % (hit[0], want)) if hit else
                 ("it takes %s, and no key here matches it (%s)" % (want, ", ".join("%s %s" % kv for kv in fps.items()) or "none")) if want else
                 "this server does not name the key yet; trying %s" % ", ".join(ks))
            try:
                socket.create_connection((h, port), timeout=10).close()
                step("network", True, "TCP to %s port %d works" % (h, port))
                g = S.attach(a.id, key=hit[0] if hit else key)
                r = subprocess.run(g._argv() + ["true"], capture_output=True, text=True, timeout=40, stdin=subprocess.DEVNULL)
                step("login", r.returncode == 0, "ssh login works" if r.returncode == 0 else "ssh login failed: %s" % (r.stderr.strip().splitlines() or ["exit %d" % r.returncode])[-1])
            except (OSError, subprocess.SubprocessError, S.GpuError) as e:
                step("network", False, "no TCP connection to %s port %d (%s): this network blocks it; use a LogicPacks workspace, where it works" % (h, port, e))
    ok = all(r["ok"] for r in rows)
    _out({"ok": ok, "checks": rows}, "\n".join("%s %-8s %s" % ("ok " if r["ok"] else "NO ", r["check"], r["detail"]) for r in rows) +
         ("\nNothing was started or charged." + ("" if a.id else " With a running GPU: logicpacks gpu doctor gl_...")))
    return 0 if ok else 1


def cmd_stop(a):
    if a.id.startswith("gl_"):
        d = api("POST", "/launch/%s/stop" % a.id)
        return _out(d, "%s %s (billed %s)%s" % (d["id"], d["state"], _cr(d.get("billed")), _gone(d)))
    from .machine import core
    from .machine import store
    try:
        mine = {r["id"] for r in store.live_records()}
    except Exception:
        mine = None
    if mine is not None and a.id not in mine:      # 'gpu stop banana' said "no machine banana (lp machine ls)" (r2-gpu-cli-small-inconsistencies)
        raise LpError("no GPU %s: a GPU on our credits is gl_..., one on your own account is listed by logicpacks gpu status" % a.id, code=2)
    core.down(a.id, reason="logicpacks gpu stop")
    return _out({"id": a.id, "state": "destroyed"}, "%s destroyed" % a.id)


# ------------------------------------------------------------------ operator
def cmd_admin(a):
    if getattr(a, "usd", False):
        os.environ["LP_MONEY"] = "usd"
    c = a.acmd
    if c == "grants":
        d = api("GET", "/admin/grants?status=" + (a.status or "pending"))
        if D.OUT["json"]:
            return _out(d)
        if not d["grants"]:
            print("no %s grants" % (a.status or "pending"))
        for g in d["grants"]:
            print("%s  %-8s @%-14s %-9s %s min  sdg %s  %s\n    %s\n    %s\n" % (
                g["id"], g["status"], g.get("handle") or "(unclaimed)", g["gpu"], g["minutes"], g.get("sdg") or "-",
                time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(g["created"])), g["github"], (g.get("idea") or "").replace("\n", " ")[:400]))
        return 0
    if c in ("approve", "reject"):
        body = {"decision": c, "note": a.note}
        if c == "approve" and a.credits:
            body["credits"] = int(a.credits)
        d = api("POST", "/admin/grants/" + a.id, body)
        return _out(d, _grant_line(d))
    if c == "launches":
        d = api("GET", "/admin/launches")
        if D.OUT["json"]:
            return _out(d)
        for r in d["launches"][:30]:
            print("%s %-9s @%-14s %-9s %s billed %s cr cost %s %s" % (r["id"], r["state"], r["handle"], r["gpu"], _rate(r),
                                                                    r.get("billed"), money.money(r.get("cost_usd") or 0), r.get("end_reason") or ""))
        print("today:", money.scrub(d["today"]), "caps:", money.scrub(d["caps"]))
        return 0
    raise LpError("usage: logicpacks gpu admin grants|approve|reject|launches")


def run(a):
    D.OUT["json"] = bool(getattr(a, "json", False))
    fn = _cmd(a)
    if not D.OUT["json"]:
        return fn(a)
    _SAID[0] = False
    try:
        return fn(a)
    except LpError as e:     # --json: the error is a JSON line on stdout too (r3-gpu-json-errors-run-key-403-rights); the text still goes to stderr
        if not _SAID[0]:
            sys.stdout.write(json.dumps({"ok": False, "error": str(e), "code": getattr(e, "gpu_code", None) or getattr(e, "kind", None)}) + "\n")
            sys.stdout.flush()
        raise


def _cmd(a):
    return {"prices": cmd_prices, "login": cmd_login, "credits": cmd_credits, "grant": cmd_grant, "launch": cmd_launch, "price": cmd_price, "exec": cmd_exec, "put": cmd_put, "get": cmd_get,
            "status": cmd_status, "stop": cmd_stop, "run": cmd_run, "job": cmd_job, "admin": cmd_admin, "doctor": cmd_doctor}.get(a.gcmd0 or "prices")


def cmd_run(a):
    from . import gpurun
    return gpurun.cmd_run(a, api, NAMES)


def cmd_job(a):
    from . import gpurun
    return gpurun.cmd_job(a, api)


def ready_made():
    """In a workspace, the first line of `lp gpu --help`: where the tested jobs are."""
    d = os.environ.get("LP_GPU_JOBS") or "/lpm/gpu-jobs"
    if not os.path.isfile(d + "/README.md"):
        return ""
    return ("Ready-made, tested jobs for pictures and video (Wan), fine-tuning (LoRA), Gaussian splats and Blender: read %s/README.md first, "
            "and write an own script only for what they cannot do.\n\n" % d)


def add_job_parsers(s, common):
    """gpu run and gpu job; their code (gpurun) is loaded only when one of them is used."""
    y = s.add_parser("run", parents=[common], help="a whole job on a new GPU: price, start, run, results, stop")
    y.add_argument("--gpu", default=DEFAULT_GPU, help="3060, 4060 ti, a4000, 3090, 4090, a6000, l40s (default %s, as gpu price and gpu launch)" % DEFAULT_GPU)
    y.add_argument("--tools", help="ready-made tools the job needs, with commas: blender, splat (gsplat, COLMAP), ml (transformers, diffusers, peft), comfyui")
    y.add_argument("--image", help="pytorch, cuda, comfyui, ollama (default: the standard PyTorch machine)")
    y.add_argument("--minutes", type=int, default=30, help="the GPU stops after this many minutes at the latest (5-120)")
    y.add_argument("--up", action="append", metavar="PATH", help="file or folder to send along (repeat)")
    y.add_argument("--expect", action="append", metavar="NAME", help="a file the job must make in ./out, for example film.mp4 or 'frames/*.png' (repeat). Without it the job counts as failed")
    y.add_argument("--out", help="where results go: a new or empty folder (default ./gpu-out/<id>)")
    y.add_argument("--yes", action="store_true", help="start it, with --max-credits. Only after the person has seen this price (run it without --yes first) and answered yes: asking for the job is not that yes, and each new try needs its own")
    y.add_argument("--max-credits", type=int, metavar="N", help="the most credits the person agreed to; the GPU stops before it costs more")
    y.add_argument("cmd", nargs="...", help="-- the command, run in the folder with your uploads; write results to ./out")
    y = s.add_parser("job", parents=[common], help="your GPU jobs: progress, results, stop")
    y.add_argument("id", nargs="?")
    y.add_argument("--wait", type=int, default=0, metavar="S", help="wait up to S seconds for the next stage or the end")
    y.add_argument("--lines", type=int, default=8)
    y.add_argument("--fetch", nargs="*", action="extend", metavar="NAME", help="copy results from your file store to here: the named ones (* works), or all")
    y.add_argument("--stop", action="store_true")
    y.add_argument("--work", action="store_true", help="(internal) the background part")


def add_parsers(sub):
    x = sub.add_parser("gpu", help="GPUs on your GPU credits or a grant (prices, launches, whole jobs with gpu run), or your own Vast account",
                       description=ready_made() + __doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=run, gcmd0=None)
    s = x.add_subparsers(dest="gcmd0")
    c = argparse.ArgumentParser(add_help=False)
    # SUPPRESS: `gpu --json status` keeps the --json given before the subcommand (a subcommand default False overwrote it, text came out)
    c.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    s.add_parser("prices", parents=[c], help="live hourly GPU prices in credits per hour")
    y = s.add_parser("login", parents=[c], help="LogicPacks account for grants (worldwide; email stored only)")
    y.add_argument("--email")
    y.add_argument("--handle")
    y.add_argument("--accept-terms", action="store_true")
    s.add_parser("credits", parents=[c], help="your GPU credit balance. " + CREDITS_NOTE)
    y = s.add_parser("grant", parents=[c], help="grant apply | status [id] | claim <id>")
    gs = y.add_subparsers(dest="gcmd")
    z = gs.add_parser("apply", parents=[c], help="apply for a GPU grant (we aim to review within 24 hours)")
    z.add_argument("--idea", help="what you will build (30-2000 chars); a link to your LinkedIn profile in it helps, as on the web form")
    z.add_argument("--idea-file")
    z.add_argument("--github", help="https://github.com/<you>[/<repo>]")
    z.add_argument("--sdg", help="optional UN SDG number 1-17")
    z.add_argument("--gpu", help="RTX 3090, RTX 4090, ... or any")
    z.add_argument("--minutes", type=int, default=60, help="15-60 (default 60)")
    z.add_argument("--email", help="optional: we also mail you our answer, once you confirm this email (requests with an email have a better chance)")
    z = gs.add_parser("status", parents=[c], help="status of one grant (id) or all of yours")
    z.add_argument("id", nargs="?")
    z = gs.add_parser("claim", parents=[c], help="attach a grant you applied for on the web to this account")
    z.add_argument("id")
    y = s.add_parser("launch", parents=[c], help="start a GPU: your own Vast account (default) or --grant <id> / --credits")
    y.add_argument("--gpu", help="3060, 3090, 4090, a6000, l40s ... (default %s with a grant or credits, as gpu run and gpu price; 4090 on your own account)" % DEFAULT_GPU)
    t = y.add_mutually_exclusive_group()
    t.add_argument("--hours", type=float, default=1.0, help="auto-stop after this many hours (default 1; on credits or a grant at most 2)")
    t.add_argument("--minutes", type=_minutes, help="the same in minutes (on credits or a grant 5-120)")
    y.add_argument("--image", help="pytorch, cuda, comfyui or ollama (ollama: with a grant or credits only); without it: the standard setup with PyTorch")
    y.add_argument("--grant", help="run on our account, paid from your grant's GPU credits")
    y.add_argument("--credits", action="store_true", help="run on our account from your GPU credit balance")
    y.add_argument("--key", "--ssh-key", dest="ssh_key", metavar="FILE", help="the SSH key for this GPU: the private key file or its .pub "
                   "(default: LP_GPU_KEY, else ~/.ssh/id_ed25519, id_ecdsa or id_rsa, else lp's own key). It is printed at the start")
    y.add_argument("--yes", action="store_true", help="with a grant or credits: start without the question, only after the person agreed to the price and the download and upload limit (lp gpu price shows both)")
    y.add_argument("--max-credits-h", help="own account: highest credits per hour to rent")
    y.add_argument("--max-credits", help="the most this launch may cost. On our credits: above it nothing starts (needed with --json). Own account: spend cap (price x hours)")
    y.add_argument("--max-price", help=argparse.SUPPRESS)   # older: dollars per hour
    y.add_argument("--max-spend", help=argparse.SUPPRESS)   # older: dollars for this launch
    y.add_argument("--wait", type=int, default=0, metavar="N", help="with a grant or credits: wait up to N x 10 s until it is ready. Exit code 0: ready; "
                   "1: it ended before that; 3: still starting (it may still come up and be billed)")
    y = s.add_parser("price", parents=[c], help="what a launch on our credits would cost at most and include; never starts anything")
    y.add_argument("--gpu", default=DEFAULT_GPU, help="3060, 3090, 4090 ... (default %s, as gpu launch and gpu run)" % DEFAULT_GPU)
    t = y.add_mutually_exclusive_group()
    t.add_argument("--minutes", type=_minutes, default=60, help="5-120, default 60")
    t.add_argument("--hours", type=float, help="the same in hours (at most 2)")
    y.add_argument("--image", help="as for gpu launch")
    y.add_argument("--key", "--ssh-key", dest="ssh_key", metavar="FILE", help="as for gpu launch")
    y = s.add_parser("status", parents=[c], help="your GPUs (through LogicPacks and on your own account) or one launch")
    y.add_argument("id", nargs="?")
    y.add_argument("--safe", action="store_true", help="only what everybody may see: no address, no id")
    k = argparse.ArgumentParser(add_help=False)
    k.add_argument("--key", metavar="FILE", help="the private SSH key to log in with (default: the one this GPU was started with here)")
    y = s.add_parser("exec", parents=[c, k], help="one command on a GPU that is already running (a whole job on a new GPU: gpu run)")
    y.add_argument("id")
    y.add_argument("cmd", nargs="...", help="-- the command; it runs in ~/work there, output is live, and its exit code is returned")
    y = s.add_parser("put", parents=[c, k], help="copy a file or folder to a running GPU (~/work there, up to 200 MB)")
    y.add_argument("id")
    y.add_argument("path")
    y.add_argument("to", nargs="?", help="folder there, below ~/work")
    y = s.add_parser("get", parents=[c, k], help="copy a file or folder from a running GPU (up to 200 MB)")
    y.add_argument("id")
    y.add_argument("path", help="below ~/work there")
    y.add_argument("to", nargs="?", help="folder here (default: this one)")
    y.add_argument("--overwrite", action="store_true", help="replace files that exist here")
    y = s.add_parser("doctor", parents=[c, k], help="check the way to a GPU without renting one: DNS, the API, your sign-in, ssh and the key; "
                     "with a running GPU's id also the network path and the login")
    y.add_argument("id", nargs="?", help="a running GPU (gl_...): also checks the connection and the login to it")
    y = s.add_parser("stop", parents=[c], help="stop a GPU now (gl_..., or an lp machine id). Files that are only on a rented GPU are deleted: copy them first")
    y.add_argument("id")
    add_job_parsers(s, c)
    y = s.add_parser("admin", parents=[c], help="operators: grants [--status] | approve <id> [--credits N] | reject <id> | launches "
                                               "(--usd: dollars)")
    y.add_argument("acmd", choices=["grants", "approve", "reject", "launches"])
    y.add_argument("id", nargs="?")
    y.add_argument("--status", help="pending (default) | approved | rejected | all")
    y.add_argument("--credits", help="approve: GPU credits (default 60)")
    y.add_argument("--note", help="shown on the status page")
    y.add_argument("--usd", action="store_true", help="operators: show dollars (also LP_MONEY=usd)")
    for sp in list(s.choices.values()) + list(gs.choices.values()):
        sp.set_defaults(fn=run)


# ------------------------------------------------------------------ MCP
_S = {"type": "string"}
_I = {"type": "integer"}
_B = {"type": "boolean"}
_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
MCP_TOOLS = [
    {"name": "gpu_prices", "annotations": dict(_RO, title="GPU prices"),
     "description": "Live hourly GPU prices: lowest and median credits per hour by model for verified, reliable hosts, VRAM "
                    "and how many are available.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "gpu_grant_apply", "annotations": dict(_ACT, title="Apply for a GPU grant"),
     "description": "Apply for a LogicPacks GPU grant (default 60 GPU credits: a bit over an hour on an RTX 4090, longer on smaller cards). Ask the user for the project "
                    "idea and their GitHub link; do not invent them. We aim to review within 24 hours; nobody is emailed; the "
                    "status link is returned.",
     "inputSchema": {"type": "object", "required": ["idea", "github"], "properties": {"idea": _S, "github": _S, "sdg": _S, "gpu": _S,
                                                                                     "minutes": _I}}},
    {"name": "gpu_grant_status", "annotations": dict(_RO, title="GPU grant status"),
     "description": "Status of a GPU grant by id (or all of the user's grants without an id).",
     "inputSchema": {"type": "object", "properties": {"id": _S}}},
    {"name": "gpu_credits", "annotations": dict(_RO, title="GPU credits"),
     "description": "The user's GPU credit balance, recent ledger and launches. " + CREDITS_NOTE,
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "gpu_price", "annotations": dict(_RO, title="Price of a GPU"),
     "description": "First step before renting a GPU: the most it can cost in credits and what it includes. Never starts anything. Tell the user "
                    "max_credits and wait for their yes.",
     "inputSchema": {"type": "object", "required": ["gpu", "minutes"], "properties": {"gpu": _S, "minutes": _I, "image": _S}}},
    {"name": "gpu_launch", "annotations": dict(_ACT, title="Start a GPU (costs credits)"),
     "description": "Starts a rented GPU on the user's credits and waits until it is ready. Only after the user saw max_credits from gpu_price and said "
                    "yes: pass that number as agreed_credits. Never choose it yourself; if the price is above it now, nothing starts. In a LogicPacks "
                    "workspace its owner is also asked in the browser, and this waits for the answer. Then: gpu_put, gpu_run, gpu_get, and gpu_stop.",
     "inputSchema": {"type": "object", "required": ["gpu", "minutes", "agreed_credits"],
                     "properties": {"gpu": _S, "minutes": _I, "agreed_credits": _I, "image": _S}}},
    {"name": "gpu_run", "annotations": dict(_ACT, title="Run a command on a GPU"),
     "description": "Runs one shell command in ~/work on a GPU that is already running and returns exit_code, stdout and stderr. For work of more than "
                    "about 10 minutes start it in the background there (nohup ... > log &) and look at the log with further calls.",
     "inputSchema": {"type": "object", "required": ["id", "command"], "properties": {"id": _S, "command": _S}}},
    {"name": "gpu_put", "annotations": dict(_ACT, title="Copy to a GPU"),
     "description": "Copies a file or folder to ~/work on a running GPU (up to 200 MB). path is absolute; to is a folder below ~/work.",
     "inputSchema": {"type": "object", "required": ["id", "path"], "properties": {"id": _S, "path": _S, "to": _S}}},
    {"name": "gpu_get", "annotations": dict(_ACT, title="Copy from a GPU"),
     "description": "Copies a file or folder below ~/work from a running GPU into the folder to (absolute, up to 200 MB). Files that exist here are "
                    "replaced only with overwrite. Files that are only on the GPU are deleted when it ends: fetch results before gpu_stop.",
     "inputSchema": {"type": "object", "required": ["id", "path", "to"], "properties": {"id": _S, "path": _S, "to": _S, "overwrite": _B}}},
    {"name": "gpu_status", "annotations": dict(_RO, title="GPU status"),
     "description": "One GPU of the user: state, credits used and time left. Without an id: their GPUs.",
     "inputSchema": {"type": "object", "properties": {"id": _S}}},
    {"name": "gpu_doctor", "annotations": dict(_RO, title="Check the way to a GPU"),
     "description": "Checks DNS, the API, the sign-in, ssh and the key without renting anything (with id: also the network path and the login "
                    "to that running GPU). Nothing is started or charged.",
     "inputSchema": {"type": "object", "properties": {"id": _S}}},
    {"name": "gpu_job", "annotations": dict(_RO, title="GPU job progress"),
     "description": "A GPU job started with `logicpacks gpu run` (gr_... id): its stage, credits used and the last log lines. Without an id: the jobs.",
     "inputSchema": {"type": "object", "properties": {"id": _S}}},
    {"name": "gpu_stop", "annotations": dict(_ACT, destructiveHint=True, title="Stop a GPU"),
     "description": "Stops a GPU now and ends its cost. Files that are only there are deleted: use gpu_get first.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": _S}}},
]


def mcp_handlers(M):
    def prices(a):
        return M._json(["gpu", "prices"])

    def apply_(a):
        args = ["gpu", "grant", "apply", "--idea", a["idea"], "--github", a["github"]]
        for k in ("sdg", "gpu", "minutes"):
            if a.get(k):
                args += ["--" + k, str(a[k])]
        return M._json(args)

    def status(a):
        return M._json(["gpu", "grant", "status"] + ([a["id"]] if a.get("id") else []))

    def credits(a):
        return M._json(["gpu", "credits"])

    def price(a):
        return M._json(["gpu", "price", "--gpu", a["gpu"], "--minutes", str(_int(a, "minutes"))] + (["--image", a["image"]] if a.get("image") else []))

    def launch(a):
        most, minutes = _int(a, "agreed_credits"), _int(a, "minutes")
        rc, out, err = M._lp(["gpu", "launch", "--credits", "--gpu", a["gpu"], "--hours", "%.4f" % (minutes / 60.0), "--max-credits", str(most), "--yes", "--wait", "60"]
                             + (["--image", a["image"]] if a.get("image") else []) + ["--json"])
        return answer(rc, out, err)        # 1 and 3: it ended early or is still starting, with the launch in the answer

    def run_(a):
        return answer(*M._lp(["gpu", "exec", "--json", gid(a), "--", a["command"]]))

    def put_(a):
        return M._json(["gpu", "put", gid(a), path(a, "path")] + ([a["to"]] if a.get("to") else []))

    def get_(a):
        if str(a["path"]).startswith("-"):
            raise M.ToolError("path must not start with a dash")
        return M._json(["gpu", "get", gid(a), a["path"], path(a, "to")] + (["--overwrite"] if a.get("overwrite") is True else []))

    def status_(a):
        return M._json(["gpu", "status"] + ([gid(a)] if a.get("id") else []))

    def stop_(a):
        return M._json(["gpu", "stop", gid(a)])

    def doctor_(a):
        return answer(*M._lp(["gpu", "doctor", "--json"] + ([gid(a)] if a.get("id") else [])))     # exit 1: a step failed, still an answer

    def job_(a):
        if a.get("id") and not re.match(r"^gr_[A-Za-z0-9]+$", str(a["id"])):
            raise M.ToolError("id is the gr_... id that gpu run printed")
        rc, out, err = M._lp(["gpu", "job"] + ([a["id"]] if a.get("id") else []))
        if rc:
            raise M.ToolError((err or out).strip()[-2000:] or "exit code %d" % rc)
        return {"text": out.strip()[-6000:]}

    def _int(a, k):
        v = a.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise M.ToolError("%s must be a whole number, 1 or more%s" % (k, ": the number the user agreed to. Nothing was started" if k == "agreed_credits" else ""))
        return v

    def gid(a):
        if not re.match(r"^gl_[A-Za-z0-9]+$", str(a.get("id") or "")):
            raise M.ToolError("id is the gl_... id from gpu_launch or gpu_status")
        return a["id"]

    def path(a, k):
        if not os.path.isabs(str(a.get(k) or "")):
            raise M.ToolError("%s must be an absolute path on this computer" % k)
        return a[k]

    def answer(rc, out, err):
        try:
            d = json.loads(out.strip().splitlines()[-1] if out.strip() else out)
        except ValueError:
            raise M.ToolError((err or out).strip()[-2000:] or "exit code %d" % rc)
        if rc and isinstance(d, dict) and d.get("ok") is False and d.get("error"):     # lp's own refusal (--json error line), not the GPU's answer
            raise M.ToolError((err or d["error"]).strip()[-2000:])
        return d
    return {"gpu_prices": prices, "gpu_grant_apply": apply_, "gpu_grant_status": status, "gpu_credits": credits, "gpu_price": price, "gpu_launch": launch,
            "gpu_run": run_, "gpu_put": put_, "gpu_get": get_, "gpu_status": status_, "gpu_stop": stop_, "gpu_doctor": doctor_, "gpu_job": job_}
