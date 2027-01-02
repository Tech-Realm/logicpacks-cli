"""lpc gpu <model>: pick -> price + one confirm -> rent -> live status -> interactive ssh -> "Stop the GPU?" (stop is the default).

Whatever happens after the provider was asked (Ctrl-C while it starts, ssh never answers, the guard is missing, the
terminal closes) the box is stopped, or the person is told in plain words that it still runs, what it costs and how to stop it.
"""
import os
import signal
import subprocess
import sys
import threading
import time

from .. import util
from ..util import LpError
from ..machine import policy, store
from . import keys, providers, records

START_TIMEOUT = int(os.environ.get("LPC_GPU_START_TIMEOUT") or 900)
SSH_TIMEOUT = int(os.environ.get("LPC_GPU_SSH_TIMEOUT") or 300)
POLL_S = float(os.environ.get("LPC_GPU_POLL_S") or 5)
HEARTBEAT_S = 60


class Hangup(BaseException):
    pass


def money(x):
    x = float(x or 0)
    return "$%.3f" % x if x < 1 else "$%.2f" % x


def dur(s):
    s = int(max(0, s))
    return "%d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60) if s >= 3600 else "%d:%02d" % (s // 60, s % 60)


def hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


class Status:
    """one live line on a terminal (rewritten in place); elsewhere a line per change"""

    def __init__(self, out=None):
        self.out = out or sys.stderr
        self.tty = hasattr(self.out, "isatty") and self.out.isatty()
        self.last = None
        self.n = 0

    def show(self, text):
        if self.tty:
            spin = "|/-\\"[self.n % 4]
            self.n += 1
            self.out.write("\r\033[K%s %s" % (spin, text))
            self.out.flush()
        else:
            key = text.split(" · ")[:2]
            if key != self.last:
                self.out.write("%s\n" % text)
                self.out.flush()
                self.last = key

    def done(self, text=None):
        if self.tty:
            self.out.write("\r\033[K")
        if text:
            self.out.write(text + "\n")
        self.out.flush()


def say(msg, out=None):
    (out or sys.stderr).write(msg + "\n")
    (out or sys.stderr).flush()


def _out():
    try:
        from ..lpc import out
        return out
    except ImportError:
        return None


def ask_yes(question, default=True, ask=None, kind="rent"):
    """one y/n question. Under lpc (lp/lpc/out.py): --yes answers yes; renting without a terminal needs --yes (exit 5,
    needs_confirm); the stop question without a terminal takes its default (stop), so nothing is left running by a script."""
    if ask:
        a = ask(question)
        a = (a or "").strip().lower()
        return default if not a else a in ("y", "yes")
    o = _out()
    if o is not None:
        q = question.replace(" [Y/n] ", "").replace(" [y/N] ", "")
        if o.yes():
            return True
        if not o.interactive():
            if kind == "stop":
                return default
            o.confirm(q, default)          # raises needs_confirm
        return o.confirm(q, default)
    if sys.stdin is None or not sys.stdin.isatty():
        return default
    try:
        a = input(question)
    except EOFError:
        return default
    a = (a or "").strip().lower()
    if not a:
        return default
    return a in ("y", "yes")


def no_provider_text(notes):
    lines = ["No GPU provider is set up yet. Connect your own Vast.ai account (the key stays in your local vault, never printed):",
             "  lpc connect vast",
             "Get a key at https://cloud.vast.ai/manage-keys/ (it needs credit on the account).",
             "Other providers with your own account: lpc connect runpod | lambda | tensordock; Modal: pip install modal, then modal token new."]
    for n, why in notes:
        if n == "pool":
            lines.append("LogicPacks credits: %s." % why.rstrip("."))
    return "\n".join(lines)


# ------------------------------------------------------------------ choose
def find_offers(gpu, provider=None, disk_gb=30, limit=5):
    """(offers from every ready provider, cheapest first, notes)"""
    if provider:
        p = providers.get(provider)
        ok, why = p.ready()
        if not ok:
            e = LpError("%s: %s" % (p.title, why), code=5)
            e.lpc = getattr(p, "last_kind", None)      # the pool says why: not signed in, API down, no credits left
            raise e
        ready, notes = [(p, "")], []
    else:
        ready, notes = providers.ready_ones()
        if not ready:
            if providers.LAST_KINDS.get("pool") == "api_unavailable":    # credits are the route and the API is why (OFF-15: exit 4)
                e = LpError(providers.API_DOWN[0].upper() + providers.API_DOWN[1:] + ".", code=14)
                e.lpc = "api_unavailable"
                raise e
            raise LpError(no_provider_text(notes), code=5)
    offers, errs, kinds, down, lp_down = [], [], set(), 0, 0
    for p, _ in ready:
        try:
            offers += p.offers(gpu, disk_gb=disk_gb, limit=limit)
        except LpError as e:
            kinds.add(getattr(e, "lpc", None))
            why = getattr(e, "unreachable", None)
            if why:
                down += 1
                lp_down += bool(getattr(e, "lp_api", False))
                errs.append("%s did not answer (%s)" % (p.title, why))
            else:
                errs.append("%s: %s" % (p.title, str(e).splitlines()[0][:200]))
    offers.sort(key=lambda o: o["dph"])
    if not offers and errs:
        if lp_down == len(errs):  # only the LogicPacks credits pool was asked and its API is down (lpc exit 4, api_unavailable)
            e = LpError(providers.GPU_DOWN + ": nothing was rented. Your own Vast key still works without it (lpc connect vast).", code=14)
            e.lpc = "api_unavailable"
            raise e
        if down == len(errs):     # every provider is unreachable: a network problem (lpc exit 12), nothing was rented
            e = LpError("could not reach the GPU provider: nothing was rented.\n  " + "\n  ".join(errs)
                        + "\n  Check your network and try again (lpc gpu prices shows offers once it answers).", code=12)
            e.lpc = "network"
            raise e
        e = LpError("could not get GPU offers:\n  " + "\n  ".join(errs))
        if len(kinds) == 1:
            e.lpc = kinds.pop()   # the pool names lpc's kind itself (not signed in, API down, no credits left, conflict)
        raise e
    return offers, errs


def gpu_word(gpu):
    if not gpu or gpu in ("any", "gpu", "cheapest"):
        return "any GPU"
    from ..machine.vastapi import normalize_gpu
    return normalize_gpu(gpu)


# ------------------------------------------------------------------ zones (M13)
def zones_check(gpu_type):
    """A shared person's terminal inside a workspace carries LPC_ZONES_URL (that lpws) + LPC_ZONES_TOKEN (their sign-in there):
    lpws answers whether this GPU type is part of what was shared with them (a refusal is counted there as a blocked try).
    Unset = the owner's own terminal: always allowed. Set but not answering = refused (it fails closed)."""
    import json
    import urllib.error
    import urllib.parse
    import urllib.request
    base = (os.environ.get("LPC_ZONES_URL") or "").rstrip("/")
    if not base:
        return
    url = base + "/api/zones/check?" + urllib.parse.urlencode({"area": "gpu", "type": gpu_type or ""})
    r = urllib.request.Request(url, headers={"Authorization": "Bearer " + (os.environ.get("LPC_ZONES_TOKEN") or ""),
                                             "Accept": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            if resp.status == 200:
                return
            why = ""
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            why = json.loads(raw).get("error") or raw
        except ValueError:
            why = raw
    except (urllib.error.URLError, OSError) as e:
        why = "this workspace did not answer whether GPUs were shared with you (%s)" % e
    from .. import scan      # the workspace's text must not repeat the zones token (or any key)
    why = scan.redact(str(why or ""), [os.environ.get("LPC_ZONES_TOKEN") or ""])
    raise LpError(util.term_safe(why or "GPUs are not part of what was shared with you")[:400], code=3)


# ------------------------------------------------------------------ start
MOVE_MIN_HOURS = 0.5


def start(gpu, provider=None, max_price=None, hours=None, idle_minutes=30, image="pytorch", disk_gb=30, yes=False,
          open_hub=False, out=None, ask=None, attach=True, mode="terminal", link_opts=None, root=None, json_out=False):
    """mode: terminal (today's flow, the default for Python callers), sync, note, move, or None = choose (lpc gpu without a mode
    flag: the menu on a terminal, note without one or with --json). link_opts: lp.gpurent.link.modes.Opts."""
    out = out or sys.stderr
    cfg = store.config()
    mp, mh = policy.limits(max_price, hours, cfg)
    if mode == "move" and mh < MOVE_MIN_HOURS:
        # --move installs lpc on the box first; a slow image start (seen: 5:48 on a Vast pytorch host) must not eat the deadline
        say("--move needs at least %g h: using --hours %g." % (MOVE_MIN_HOURS, MOVE_MIN_HOURS), out)
        mh = MOVE_MIN_HOURS
    if os.environ.get("LP_AGENT") and not cfg.get("allow_rent"):
        raise LpError("an agent cannot rent a GPU unless the owner opted in at a terminal (lp machine config allow_rent true)", code=3)
    o = _out()
    if o is not None and o.yes():
        yes = True
    if not yes and not ask and not (o.interactive() if o is not None else (sys.stdin is not None and sys.stdin.isatty())):
        if o is not None:
            raise o.Fail("needs_confirm", "renting a GPU costs money: confirm at a terminal", hint="rerun with --yes to confirm")
        raise LpError("renting a GPU costs money: run this at a terminal to confirm, or pass --yes", code=3)
    _, pub = keys.ensure_key()
    offers, errs = find_offers(gpu, provider, disk_gb=disk_gb)
    fits = [o for o in offers if o["dph"] <= mp + 1e-9]
    if not fits:
        if offers:
            o = offers[0]
            raise LpError("no %s under %s/h. Cheapest now: %s at %s/h on %s. Allow it with --max-price %.2f"
                          % (gpu_word(gpu), money(mp), o["gpu"], money(o["dph"]), o["provider"], min(o["dph"] * 1.1, float(cfg["hard_max_price_usd_h"]))), code=4)
        raise LpError("no %s offer right now%s" % (gpu_word(gpu), (" (" + "; ".join(errs) + ")") if errs else ""), code=4)
    o = fits[0]
    zones_check(o["gpu"])
    p = providers.get(o["provider"])
    idle_txt = ("auto-stop after %d min idle, and at the latest at %s (%g h)" % (idle_minutes, hhmm(time.time() + mh * 3600), mh)
                if idle_minutes else "idle auto-stop OFF; it stops at the latest at %s (%g h)" % (hhmm(time.time() + mh * 3600), mh))
    box_idle = getattr(p, "idle_stop", True)      # RunPod, Lambda, TensorDock: no idle auto-stop on the box (lp/gpuprov/bridge.py)
    if not box_idle and hasattr(p, "stop_text"):
        idle_txt = p.stop_text(idle_minutes, hhmm(time.time() + mh * 3600), mh) or idle_txt
    say("%s on %s: %s/h%s%s" % (o["gpu"], p.title, money(o["dph"]),
                                ("  ·  " + o["where"]) if o.get("where") else "",
                                ("  ·  reliability %.1f%%" % (float(o["reliability"]) * 100)) if o.get("reliability") else ""), out)
    say("  %s; at most %s if it runs that long." % (idle_txt, money(o["dph"] * mh)), out)
    if not yes and not ask_yes("Rent it? [Y/n] ", True, ask):
        say("Nothing rented.", out)
        return {"state": "declined"}
    now = util.now()
    rec = {"id": records.new_id(), "image": records.IMAGE, "lpc": True, "provider": p.name, "state": "creating", "created": now,
           "max_price": mp, "max_hours": mh, "deadline": now + int(mh * 3600),
           "idle_minutes": idle_minutes or int(mh * 60), "idle_stop_minutes": idle_minutes if box_idle else None, "gpu_request": gpu,
           "label": None}
    records.save(rec)
    opts = {"max_price": mp, "hours": mh, "idle_minutes": idle_minutes, "image": image}
    st = Status(out)
    t0 = time.time()
    try:
        tried = 0
        for cand in [x for x in fits if x["provider"] == p.name][:5]:
            try:
                p.rent(rec, cand, pub, opts)
                break
            except providers.OfferTaken:
                tried += 1
                st.show("offer %s was just taken, trying the next one" % cand["id"])
        else:
            raise LpError("every offer was taken while renting; nothing was rented. Try again.")
        rec = wait_ready(rec, p, st, t0)
        rec["state"] = "running"
        rec["ready_at"] = util.now()
        rec["last_heartbeat"] = util.now()
        rec.setdefault("timings", {})["ready_s"] = round(time.time() - t0, 1)
        records.save(rec)
        st.done("%s is ready (%s, %s/h) after %s." % (rec["id"], rec.get("gpu"), money(rec.get("dph")), dur(time.time() - t0)))
    except BaseException as e:
        st.done()
        why = "Ctrl-C" if isinstance(e, KeyboardInterrupt) else (str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
        r2 = records.load(rec["id"])
        if r2.get("provider_id"):
            say("Stopping it (%s)..." % why, out)
            try:
                stop(r2, reason="start failed: %s" % why, out=out)
            except Exception as e2:
                say("COULD NOT STOP %s: %s\n  It may still bill. Run: lpc gpu stop %s" % (r2["id"], e2, r2["id"]), out)
        else:
            records.mark_ended(r2, "never rented: %s" % why)
        raise
    if open_hub:
        return hand_to_hub(rec, out)
    return _run_mode(rec, mode, link_opts, root, out, ask, attach, json_out, yes)


def _can_prompt(ask):
    if ask:
        return True
    o = _out()
    if o is not None:
        return o.interactive()
    return sys.stdin is not None and sys.stdin.isatty()


def _run_mode(rec, mode, lo, root, out, ask, attach, json_out, yes):
    """M17: after the rental is ready. Any error here stops the rental unless --keep; a failed copy (SyncError, exit 1) leaves it
    running and its message says how to retry and how to stop."""
    from .link import modes
    lo = modes._o(lo)
    if lo.out is None:
        lo.out = out
    root = os.path.abspath(root or os.getcwd())
    try:
        if mode is None:
            if json_out or not _can_prompt(ask):
                mode = modes.choose(None, tty=False, json_out=json_out)       # note: never a prompt
            elif not attach or (yes and not ask):   # -- COMMAND at a terminal, or --yes there: no menu, today's flow
                mode = "terminal"
            else:
                mode = modes.choose(None, tty=True, json_out=False, ask=ask, root=root, out=out)
        warning = modes.proxy_only(records.load(rec["id"])) if mode in ("sync", "note", "move") else None
        if warning:
            say("lpc gpu: " + warning + ".", out)
            mode = "terminal"
        lo.live = bool(attach and mode == "sync")
        lo.live_move = bool(attach)
        res = modes.start(mode, rec, root, lo)
        if warning:
            res["warning"] = warning
    except modes.SyncError:
        raise
    except BaseException as e:
        why = "Ctrl-C" if isinstance(e, KeyboardInterrupt) else (str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
        if lo.keep:
            say("lpc gpu: setting up %s failed (%s); --keep: the GPU keeps running." % (mode or "the mode", why), out)
            remind(rec, out)
        else:
            say("Stopping it (%s)..." % why, out)
            try:
                stop(rec, reason="lpc gpu: %s failed: %s" % (mode or "mode", why), out=out, bring_back=False)
            except Exception as e2:
                say("COULD NOT STOP %s: %s\n  It may still bill. Run: lpc gpu stop %s" % (rec["id"], e2, rec["id"]), out)
        raise
    if attach and mode in ("terminal", "sync", "move"):
        r = session(rec, ask_stop=True, out=out, ask=ask, bring_back=lo.bring_back)
    else:
        r = records.load(rec["id"])
        if mode == "note" and attach and not json_out:
            if res.get("note_path"):
                say("Wrote %s (ssh, price, when it stops, how to stop) for you and your agents." % res["note_path"], out)
            remind(r, out)
    r["link_result"] = res
    return r


def wait_ready(rec, p, st, t0):
    last = {"state": "loading", "msg": "asking %s" % p.name}
    while True:
        el = time.time() - t0
        if el > START_TIMEOUT:
            raise LpError("%s did not start within %d min" % (rec.get("gpu") or "the GPU", START_TIMEOUT // 60))
        try:
            last = p.poll(rec)
        except LpError as e:
            last = {"state": "loading", "msg": "provider did not answer (%s)" % str(e)[:60], "conn": None}
        if last["state"] == "gone":
            raise LpError("the provider ended it while it started: %s" % last.get("msg"))
        st.show("%s · %s · %s · %s · %s so far" % (rec.get("gpu"), "%s %s" % (p.name, rec.get("provider_id")), last.get("msg") or "starting",
                                                   dur(el), money(records.cost(records.load(rec["id"])))))
        if last["state"] == "running" and last.get("conn"):
            break
        time.sleep(POLL_S)
    rec = records.load(rec["id"])
    rec["conn"] = last["conn"]
    records.save(rec)
    t1 = time.time()
    while not keys.reachable(rec["conn"], rec["id"]):
        if time.time() - t1 > SSH_TIMEOUT:
            raise LpError("%s runs but ssh did not answer within %d s" % (rec.get("gpu"), SSH_TIMEOUT))
        if hasattr(p, "reattach"):
            p.reattach(rec)
        st.show("%s · %s %s · waiting for ssh · %s" % (rec.get("gpu"), p.name, rec.get("provider_id"), dur(time.time() - t0)))
        time.sleep(POLL_S)
    p.after_ssh(rec, lambda cmd: keys.run(rec["conn"], rec["id"], cmd))
    return rec


# ------------------------------------------------------------------ session
def _heartbeat(rid, stop_ev):
    while not stop_ev.wait(HEARTBEAT_S):
        try:
            r = records.load(rid)
            if r.get("state") == "destroyed":
                return
            r["last_heartbeat"] = util.now()
            records.save(r)
        except Exception:
            pass


def live_rec(rid):
    r = records.load(rid)
    if r.get("state") == "destroyed":
        raise LpError("%s has ended (%s)" % (r["id"], r.get("end_reason") or "stopped"), code=2)
    if not r.get("conn"):
        raise LpError("%s is not ready yet (state %s)" % (r["id"], r.get("state")), code=2)
    return r


def _session_argv(rec):
    argv = keys.interactive_argv(rec["conn"], rec["id"])
    if (rec.get("link") or {}).get("mode") in ("sync", "move"):     # M17: the shell starts in the synced folder
        from .link import modes
        argv = argv[:-1] + [modes.session_cmd(argv[-1], rec)]
    return argv


def session(rec, ask_stop=True, out=None, ask=None, bring_back=None):
    """interactive ssh with a pty; afterwards: "Stop the GPU?" (stop is the default) or a plain reminder"""
    out = out or sys.stderr
    rec = live_rec(rec["id"])
    argv = _session_argv(rec)
    say("Opening a terminal on %s (%s). Ctrl-D or `exit` to leave.%s" % (
        rec.get("gpu"), rec["id"], (" Idle auto-stop: %d min." % rec["idle_stop_minutes"]) if rec.get("idle_stop_minutes") else ""), out)
    ev = threading.Event()
    th = threading.Thread(target=_heartbeat, args=(rec["id"], ev), daemon=True)
    th.start()
    old = {}
    hung = False

    def on_hup(*_):
        raise Hangup()
    try:
        if hasattr(signal, "SIGHUP"):
            old["hup"] = signal.signal(signal.SIGHUP, on_hup)
        old["int"] = signal.signal(signal.SIGINT, signal.SIG_IGN)   # Ctrl-C belongs to the remote shell
        try:
            rc = subprocess.call(argv)
        except Hangup:
            rc, hung = None, True
    finally:
        ev.set()
        if "int" in old:
            signal.signal(signal.SIGINT, old["int"])
        if "hup" in old:
            signal.signal(signal.SIGHUP, old["hup"])
    rec = records.load(rec["id"])
    p = providers.get(rec["provider"])
    try:
        gone = p.gone(rec)
    except LpError:
        gone = False
    if gone:
        records.mark_ended(rec, "ended on the box (idle auto-stop or deadline) or by the provider", on_its_own=True)
        keys.forget_host(rec["id"])
        rec = records.load(rec["id"])
        say("The GPU has already stopped (%s). Final cost: %s." % (rec["end_reason"], money(records.cost(rec))), out)
        _after_stop(rec, out)
        return rec
    if hung:     # the terminal closed: nobody can answer, so stop it (and bring the changes back: the safe default)
        return stop(rec, reason="terminal closed", out=out, bring_back=True if bring_back is None else bring_back)
    if rc == 255:
        say("The connection to the GPU dropped.", out)
    if not ask_stop:
        return _keep_running(rec, out)
    if ask_yes("Stop the GPU? (cost so far %s) [Y/n] " % money(records.cost(rec)), True, ask, kind="stop"):
        return stop(rec, reason="lpc gpu: stopped after the session", out=out, ask=ask, bring_back=bring_back)
    return _keep_running(rec, out)


def _keep_running(rec, out):
    if rec.get("link"):
        from .link import modes
        modes.detach(rec)       # the live sync ends with this terminal, after one last round both ways
    return remind(rec, out)


def _after_stop(rec, out):
    if rec.get("link"):
        from .link import modes
        modes.after_stop(rec, modes.Opts(out=out))


def remind(rec, out=None):
    rec = records.load(rec["id"])
    idle = ("It stops itself after %d min idle, at the latest at %s." % (rec["idle_stop_minutes"], hhmm(rec["deadline"]))
            if rec.get("idle_stop_minutes") else "Idle auto-stop is off; it stops at %s." % hhmm(rec["deadline"]))
    say("Still running: %s at %s/h, %s so far. %s\n  back in: lpc gpu ssh %s\n  stop:    lpc gpu stop %s"
        % (rec.get("gpu"), money(rec.get("dph")), money(records.cost(rec)), idle, rec["id"], rec["id"]), out)
    if (rec.get("link") or {}).get("mode") in ("sync", "move"):
        say("  sync:    lpc gpu sync %s [--push|--pull]" % rec["id"], out)
    return rec


def stop(rec, reason="lpc gpu stop", out=None, ask=None, bring_back=None):
    """M17: a rental with a mode (rec["link"]) first runs modes.on_stop (sync: "Bring changes back?", move: files + state back);
    a failed bring-back raises SyncError and nothing is stopped. After the stop the note is marked stopped with the cost."""
    rec = records.load(rec["id"])
    if rec.get("state") == "destroyed":
        say("%s had already ended (%s). Cost: %s." % (rec["id"], rec.get("end_reason"), money(records.cost(rec))), out)
        _after_stop(rec, out)
        return rec
    link = rec.get("link")
    if link:
        from .link import modes
        try:
            modes.on_stop(link.get("mode"), rec, link.get("root"), modes.Opts(bring_back=bring_back, out=out,
                                                                                 with_secrets=tuple(link.get("with_secrets") or ())), ask)
        except modes.SyncError:
            raise
        except KeyboardInterrupt:
            say("Bringing changes back was interrupted; stopping anyway.", out)
        except Exception as e:
            say("lpc gpu: finishing %s before the stop failed (%s); stopping anyway." % (link.get("mode"), str(e)[:200]), out)
        rec = records.load(rec["id"])
    p = providers.get(rec["provider"]) if rec.get("lpc") or rec["provider"] in ("pool",) else None
    if p is None:      # an lp machine (not rented by lpc): lp's own down path
        from ..machine import core
        rec = core.down(rec["id"], reason=reason)
    else:
        p.stop(rec)    # returns only once the provider no longer lists it
        rec = records.mark_ended(rec, reason)
    keys.forget_host(rec["id"])
    ran = (rec.get("ended") or util.now()) - (rec.get("billing_start") or rec.get("created") or util.now())
    say("Stopped %s: %s ran %s, cost %s (gone at %s)." % (rec["id"], rec.get("gpu") or "GPU", dur(ran), money(records.cost(rec)),
                                                          rec.get("provider")), out)
    _after_stop(rec, out)
    return rec


# ------------------------------------------------------------------ hub
def hand_to_hub(rec, out=None):
    path = records.hub_publish(rec)
    url_file = os.path.join(util.home(), "hub", "url")
    opened = False
    try:
        with open(url_file, encoding="utf-8") as f:
            url = f.read().strip()
        if url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:"):
            import webbrowser
            opened = webbrowser.open(url + ("&" if "?" in url else "?") + "tile=terminal&gpu=" + rec["id"])
    except OSError:
        pass
    say("%s is in the hub: Terminal tile > %s.%s\n  The tile asks \"Stop the GPU?\" when its terminal ends. Not opened there, it stops "
        "itself after %s.\n  stop: lpc gpu stop %s"
        % (rec["id"], rec.get("gpu"), "" if opened else " (hub not running: lpc .)",
           ("%d min idle" % rec["idle_stop_minutes"]) if rec.get("idle_stop_minutes") else hhmm(rec["deadline"]), rec["id"]), out)
    rec["hub_file"] = path
    return rec
