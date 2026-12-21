"""logicpacks gpu: live GPU prices, GPU grants and GPU launches.

Three ways to get a GPU:
  1. Bring your own provider account: `logicpacks gpu launch --gpu 4090 --hours 1` rents on YOUR Vast.ai account with the
     key in your local LogicPacks vault (VAST_API_KEY; it never leaves this machine and is never sent to LogicPacks).
     Spend cap (--max-credits), a credits-per-hour ceiling, auto-stop at the hour limit (lp machine guard + reaper).
  2. Apply for a GPU grant: `logicpacks gpu grant apply --idea ... --github ...`. We aim to review within 24 hours. An
     approved grant adds GPU credits (default 60 = about 1 hour of a mid GPU) and
     `logicpacks gpu launch --grant <id> --gpu 3090` runs a box on the LogicPacks sponsor account through our server
     (our provider key stays on our server). Credits are used per started minute; the box stops at zero or the limit.
  3. No GPU needed: LogicPacks Deploy (CPU backends).

Accounts: grants use your LogicPacks Deploy account (`logicpacks gpu login --email you@example.com`, worldwide).
We never email or message applicants: status is on https://logicpacks.io/gpu/status?id=<id> and `logicpacks gpu grant status`.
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

IMAGES = {
    "pytorch": {"image": "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime", "recipe": "gpu"},
    "cuda": {"image": "nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04", "recipe": "gpu"},
    "comfyui": {"image": "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime", "recipe": "comfyui"},
    "ollama": {"image": "nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04", "recipe": None},   # grant boxes only for now
}
TERMS = "https://logicpacks.io/gpu/terms"
# Same wording as logicpacks.io/gpu (landing src/gpu.js GPU_FREE_NOTICE); printed once, on the first sponsored launch.
GPU_NOTICE = ("Grant GPUs run on community provider hosts (Vast.ai) that we sponsor. Free compute comes with free risks: a host can "
              "fail to start or drop mid-run, and a box keeps nothing after it stops, so copy your results off as you go. "
              "Status: https://status.logicpacks.io")
PAGE = "https://logicpacks.io/gpu"


def _out(obj, text=None):
    return D._out(money.scrub(obj), text)   # --json: dollar fields become credit fields (lp/money.py)


def _tok():
    return D.secret(D.LPD_KEY, ["LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"])


def api(method, path, body=None, auth=True):
    if auth:
        return D.lpd(method, "/v1/gpu" + path, body, timeout=120)
    t = _tok()
    h = {"Authorization": "Bearer " + t} if t else {}
    code, d = D.http(method, D.API + "/v1/gpu" + path, body, h, timeout=120)
    if code >= 300:
        raise LpError("LogicPacks GPU: %s" % (d.get("error") or d), code=2)
    return d


# ------------------------------------------------------------------ prices / config
def cmd_prices(a):
    d = api("GET", "/prices", auth=False)
    if D.OUT["json"]:
        return _out(d)
    u = money.usd()
    print("GPU prices, updated %s, in %s per hour." % (d.get("updated_iso") or "-", "dollars" if u else "credits"))
    print("%-11s %5s %10s %10s %6s  %s" % ("GPU", "VRAM", "LOWEST/H", "MEDIAN/H", "AVAIL", "GRANT"))

    def h(v):
        return ("$%.3f" % v) if u else ("%.1f" % money.credits(v))
    for r in d.get("models") or []:
        if not r.get("available"):
            print("%-11s %5s %10s %10s %6s" % (r["gpu"], "-", "-", "-", 0))
            continue
        print("%-11s %4dG %10s %10s %6d  %s" % (r["gpu"], r.get("vram_gb") or 0, h(r["lowest_usd_h"]), h(r["median_usd_h"]),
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
    email = a.email or (input("Email (stored only; we never email applicants): ").strip() if sys.stdin.isatty() else "")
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


def cmd_credits(a):
    d = api("GET", "/credits")
    if D.OUT["json"]:
        return _out(d)
    print("@%s: %d GPU credits" % (d["handle"], d["balance"]) + (" (= $%.2f)" % d["usd_equivalent"] if money.usd() else ""))
    for g, m in sorted((d.get("minutes_at_median") or {}).items()):
        print("  about %d min on %s at today's median price" % (m, g))
    for r in (d.get("ledger") or [])[:8]:
        print("  %s %+5d %-7s %s" % (time.strftime("%m-%d %H:%M", time.gmtime(r["ts"])), r["delta"], r["kind"], r.get("note") or r.get("ref") or ""))
    if not d["balance"]:
        print("No credits: apply for a grant (logicpacks gpu grant apply) or bring your own Vast account (logicpacks gpu launch --gpu 4090).")
    return 0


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
        d = api("POST", "/grants", body, auth=False)
        return _out(d, "Applied: %s (status: %s)\n%s\nStatus: logicpacks gpu grant status %s   or  %s" % (
            d["id"], d["status"], d.get("message", ""), d["id"], d["status_url"]))
    if g == "status":
        if a.id:
            d = api("GET", "/grants/" + a.id, auth=False)
            return _out(d, _grant_line(d))
        d = api("GET", "/grants")
        if D.OUT["json"]:
            return _out(d)
        if not d["grants"]:
            print("no grant applications on this account (logicpacks gpu grant apply)")
        for x in d["grants"]:
            print(_grant_line(x))
        return 0
    if g == "claim":
        d = api("POST", "/grants/%s/claim" % a.id)
        return _out(d, "%s\nBalance: %d GPU credits." % (_grant_line(d), d.get("balance", 0)))
    raise LpError("usage: logicpacks gpu grant apply|status|claim")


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
def _ssh_key(path):
    cands = [path] if path else [os.path.expanduser("~/.ssh/id_ed25519.pub"), os.path.expanduser("~/.ssh/id_ecdsa.pub"),
                                  os.path.expanduser("~/.ssh/id_rsa.pub")]
    for p in cands:
        if p and os.path.isfile(p):
            with open(p) as f:
                k = f.read().strip()
            if k.startswith(("ssh-", "ecdsa-", "sk-")) and "PRIVATE" not in k:
                return k
    raise LpError("no SSH public key found (ssh-keygen -t ed25519, or --ssh-key ~/.ssh/<key>.pub)")


def cmd_launch(a):
    if a.image and a.image not in IMAGES:
        raise LpError("--image must be one of: %s" % ", ".join(IMAGES))
    if a.grant or a.credits:
        return launch_credits(a)
    return launch_byo(a)


def _notice_once():
    from . import util
    mark = os.path.join(util.home(), "gpu-notice-seen")
    if os.path.exists(mark):
        return
    sys.stderr.write("Note: %s\n" % GPU_NOTICE)
    try:
        os.makedirs(os.path.dirname(mark), exist_ok=True)
        open(mark, "w").close()
    except OSError:
        pass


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
    _server_asks_first()
    body = {"gpu": a.gpu, "minutes": a.minutes, "ssh_key": _ssh_key(a.ssh_key), "preview": True}
    if a.image:
        body["image"] = a.image
    d = api("POST", "/launch", body)
    if d.get("preview") is not True:
        raise LpError("Starting GPUs is briefly unavailable. Please try again later.", code=2)
    return _out(d, "%s\nYou have %s credits. Nothing was started. When the person has agreed to this price, start it with:\n  logicpacks gpu launch --credits --gpu %s --hours %g%s --yes --max-credits %s"
                % ((d.get("message") or "").strip(), d.get("balance"), shlex.quote(a.gpu), round(a.minutes / 60.0, 4), " --image " + a.image if a.image else "", d.get("max_credits")))


def _launch_sponsored(a, body):
    """Shows the limit of the machine, asks at a terminal, then launches. shown_limit_gb tells the server that the person saw this
    limit and said yes ("y" or --yes); the machine must include at least that much. Without a yes it is never sent."""
    from . import net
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
        if ask:
            sys.stderr.write("Launch it? [y/N] ")
            sys.stderr.flush()
            if sys.stdin.readline().strip().lower() not in ("y", "yes"):
                raise LpError("not launched")
        net.close_all()   # a request on a reused connection is sent again when that connection drops: a launch must go out once
        sys.stderr.write("Starting ...\n")   # at once: the server's answer can take a while
        sys.stderr.flush()
        try:
            return api("POST", "/launch", dict(body, shown_limit_gb=p["limit_gb"]) if p.get("limit_gb") else body)
        except LpError as e:
            # 409: the machines left include less than was shown. Show the new limit and ask again; with --yes, stop.
            if not (again and ask and getattr(e, "http", None) == 409):
                raise
            sys.stderr.write("%s\n" % e)


def _traffic(d):
    """The warning of a running launch (from 50% of its traffic limit) and how to copy the files; empty before that."""
    t = d.get("traffic") or {}
    if not t.get("note"):
        return ""
    return "\n  " + t["note"] + ("\n  copy your files: " + t["copy"] if t.get("copy") and not t.get("saved") else "")


def _keep(d):
    """For a machine that runs: which files go when it ends, and how to copy them first."""
    m = re.match(r"^ssh -p (\d+) (root@[\w.:-]+)$", d.get("ssh") or "")
    t = d.get("traffic") or {}
    if not m or t.get("note"):                  # near the traffic limit the server says it itself
        return ""
    copy = "scp -r -P %s %s:/root/YOUR_FILES ." % m.groups()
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
    """What a launch that is still starting is doing, in the server's words; empty once it runs, and from a server that does not say."""
    if d.get("state") != "creating":
        return []
    p = d.get("progress")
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
    _notice_once()
    minutes = int(round(float(a.hours) * 60)) if a.hours else 60
    body = {"gpu": a.gpu or "3090", "minutes": minutes, "ssh_key": _ssh_key(a.ssh_key), "grant": a.grant}
    if a.image:                 # without a choice the server takes its standard setup, so a better one reaches people without a new version
        body["image"] = a.image
    d = _launch_sponsored(a, body)
    code, why = 0, None
    if a.wait and a.wait > 0:
        d, err = _wait(d, a.wait)
        code, why = _wait_result(d, a.wait, err)
        if why:
            d = dict(d, error=why)
    _out(d, "%s: %s %s at %s, up to %d min. %s%s" % (
        d["id"], d["state"], d["gpu"], money.money(d["dph"], "/h"), d["minutes"], "\n  ".join(_progress(d)) or (d.get("message") if d["state"] == "running" else "") or "",   # an ended launch is not "Starting ..." any more
        (("\n  " + d["ssh"]) if d.get("ssh") else "") + (("\n  ended: " + d["end_reason"]) if d.get("end_reason") and not why else "") + _keep(d) + _traffic(d)))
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
    if a.id and a.id.startswith("gl_"):
        d = api("GET", "/launch/" + a.id)
        return _out(d, "%s %s %s %s, %s min, billed %s credits%s%s" % (
            d["id"], d["state"], d["gpu"], money.money(d["dph"] or 0, "/h"), d.get("minutes"), d.get("billed"),
            ("\n  " + d["ssh"]) if d.get("ssh") else "", (("\n  ended: " + d["end_reason"]) if d.get("end_reason") else "") + "".join("\n  " + t for t in _progress(d)) + _keep(d) + _traffic(d)))
    out = {"grant_launches": [], "own_account": []}
    if _tok():
        try:
            out["grant_launches"] = api("GET", "/launch")["launches"]
        except LpError as e:
            out["grant_error"] = str(e)
    try:
        from .machine import store
        out["own_account"] = [{"id": r["id"], "gpu": r.get("gpu"), "dph": r.get("dph"), "state": r.get("state"),
                               "deadline": r.get("deadline")} for r in store.live_records() if r.get("provider") == "vast"]
    except Exception:
        pass
    if D.OUT["json"]:
        return _out(out)
    for r in out["grant_launches"][:10]:
        print("sponsored %s %-9s %-9s %s billed %s cr %s" % (r["id"], r["state"], r["gpu"], money.money(r["dph"] or 0, "/h"), r.get("billed"),
                                                               (r.get("ssh") or r.get("end_reason") or "") + "".join("\n  " + t for t in _progress(r)) + _keep(r) + _traffic(r)))
    for r in out["own_account"]:
        print("own acct  %s %-9s %-9s %s" % (r["id"], r["state"], r.get("gpu") or "-", money.money(r.get("dph") or 0, "/h")))
    if not out["grant_launches"] and not out["own_account"]:
        print("no GPUs (logicpacks gpu launch --gpu 4090 --hours 1)")
    return 0


def cmd_stop(a):
    if a.id.startswith("gl_"):
        d = api("POST", "/launch/%s/stop" % a.id)
        return _out(d, "%s %s (billed %s credits)%s" % (d["id"], d["state"], d.get("billed"), _gone(d)))
    from .machine import core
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
            print("%s %-9s @%-14s %-9s %s billed %s cr cost %s %s" % (r["id"], r["state"], r["handle"], r["gpu"], money.money(r["dph"] or 0, "/h"),
                                                                    r.get("billed"), money.money(r.get("cost_usd") or 0), r.get("end_reason") or ""))
        print("today:", money.scrub(d["today"]), "caps:", money.scrub(d["caps"]))
        return 0
    raise LpError("usage: logicpacks gpu admin grants|approve|reject|launches")


def run(a):
    D.OUT["json"] = bool(getattr(a, "json", False))
    return {"prices": cmd_prices, "login": cmd_login, "credits": cmd_credits, "grant": cmd_grant, "launch": cmd_launch, "price": cmd_price,
            "status": cmd_status, "stop": cmd_stop, "admin": cmd_admin}.get(a.gcmd0 or "prices")(a)


def add_parsers(sub):
    x = sub.add_parser("gpu", help="GPU prices, grants and launches: bring your own Vast account or apply for a GPU grant",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=run, gcmd0=None)
    s = x.add_subparsers(dest="gcmd0")
    c = argparse.ArgumentParser(add_help=False)
    c.add_argument("--json", action="store_true")
    s.add_parser("prices", parents=[c], help="live hourly GPU prices in credits per hour")
    y = s.add_parser("login", parents=[c], help="LogicPacks account for grants (worldwide; email stored only)")
    y.add_argument("--email")
    y.add_argument("--handle")
    y.add_argument("--accept-terms", action="store_true")
    s.add_parser("credits", parents=[c], help="your GPU credit balance")
    y = s.add_parser("grant", parents=[c], help="grant apply | status [id] | claim <id>")
    gs = y.add_subparsers(dest="gcmd")
    z = gs.add_parser("apply", parents=[c], help="apply for a GPU grant (we aim to review within 24 hours)")
    z.add_argument("--idea", help="what you will build (30-2000 chars)")
    z.add_argument("--idea-file")
    z.add_argument("--github", help="https://github.com/<you>[/<repo>]")
    z.add_argument("--sdg", help="optional UN SDG number 1-17")
    z.add_argument("--gpu", help="RTX 3090, RTX 4090, ... or any")
    z.add_argument("--minutes", type=int, default=60, help="15-60 (default 60)")
    z = gs.add_parser("status", parents=[c], help="status of one grant (id) or all of yours")
    z.add_argument("id", nargs="?")
    z = gs.add_parser("claim", parents=[c], help="attach a grant you applied for on the web to this account")
    z.add_argument("id")
    y = s.add_parser("launch", parents=[c], help="start a GPU: your own Vast account (default) or --grant <id> / --credits")
    y.add_argument("--gpu", help="4090, 3090, a6000, l40s ... (default 4090 own account, 3090 sponsored)")
    y.add_argument("--hours", type=float, default=1.0, help="auto-stop after this many hours (default 1)")
    y.add_argument("--image", help="pytorch, cuda, comfyui or ollama (ollama: sponsored only); without it: the standard setup with PyTorch")
    y.add_argument("--grant", help="run on the LogicPacks sponsor account, paid from your grant's GPU credits")
    y.add_argument("--credits", action="store_true", help="run on the sponsor account from your GPU credit balance")
    y.add_argument("--ssh-key", help="public key for the sponsored box (default ~/.ssh/id_ed25519.pub)")
    y.add_argument("--yes", action="store_true", help="sponsored: start without the question, only after the person agreed to the price and the download and upload limit (lp gpu price shows both)")
    y.add_argument("--max-credits-h", help="own account: highest credits per hour to rent")
    y.add_argument("--max-credits", help="the most this launch may cost. On our credits: above it nothing starts (needed with --json). Own account: spend cap (price x hours)")
    y.add_argument("--max-price", help=argparse.SUPPRESS)   # older: dollars per hour
    y.add_argument("--max-spend", help=argparse.SUPPRESS)   # older: dollars for this launch
    y.add_argument("--wait", type=int, default=0, metavar="N", help="sponsored: wait up to N x 10 s until it is ready. Exit code 0: ready; "
                   "1: it ended before that; 3: still starting (it may still come up and be billed)")
    y = s.add_parser("price", parents=[c], help="what a launch on our credits would cost at most and include; never starts anything")
    y.add_argument("--gpu", default="3090", help="3060, 3090, 4090 ... (default 3090, as gpu launch)")
    y.add_argument("--minutes", type=int, default=60, help="default 60")
    y.add_argument("--image", help="as for gpu launch")
    y.add_argument("--ssh-key", help=argparse.SUPPRESS)
    y = s.add_parser("status", parents=[c], help="your GPUs (sponsored and own account) or one launch")
    y.add_argument("id", nargs="?")
    y = s.add_parser("stop", parents=[c], help="stop a GPU now (gl_... sponsored, or an lp machine id). Files that are only on a rented GPU are deleted: copy them first")
    y.add_argument("id")
    y = s.add_parser("admin", parents=[c], help="operators: grants [--status] | approve <id> [--credits N] | reject <id> | launches "
                                               "(--usd: dollars)")
    y.add_argument("acmd", choices=["grants", "approve", "reject", "launches"])
    y.add_argument("id", nargs="?")
    y.add_argument("--status", help="pending (default) | approved | rejected | all")
    y.add_argument("--credits", help="approve: GPU credits (default 60)")
    y.add_argument("--note", help="shown on the status page")
    y.add_argument("--usd", action="store_true", help="operators: show our costs in dollars (also LP_MONEY=usd)")
    for sp in list(s.choices.values()) + list(gs.choices.values()):
        sp.set_defaults(fn=run)


# ------------------------------------------------------------------ MCP
_S = {"type": "string"}
_I = {"type": "integer"}
_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
MCP_TOOLS = [
    {"name": "gpu_prices", "annotations": dict(_RO, title="GPU prices"),
     "description": "Live hourly GPU prices: lowest and median credits per hour by model for verified, reliable hosts, VRAM "
                    "and how many are available.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "gpu_grant_apply", "annotations": dict(_ACT, title="Apply for a GPU grant"),
     "description": "Apply for a LogicPacks GPU grant (GPU credits, default about 1 hour of a mid GPU). Ask the user for the project "
                    "idea and their GitHub link; do not invent them. We aim to review within 24 hours; nobody is emailed; the "
                    "status link is returned.",
     "inputSchema": {"type": "object", "required": ["idea", "github"], "properties": {"idea": _S, "github": _S, "sdg": _S, "gpu": _S,
                                                                                     "minutes": _I}}},
    {"name": "gpu_grant_status", "annotations": dict(_RO, title="GPU grant status"),
     "description": "Status of a GPU grant by id (or all of the user's grants without an id).",
     "inputSchema": {"type": "object", "properties": {"id": _S}}},
    {"name": "gpu_credits", "annotations": dict(_RO, title="GPU credits"),
     "description": "The user's GPU credit balance, recent ledger and launches.",
     "inputSchema": {"type": "object", "properties": {}}},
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
    return {"gpu_prices": prices, "gpu_grant_apply": apply_, "gpu_grant_status": status, "gpu_credits": credits}
