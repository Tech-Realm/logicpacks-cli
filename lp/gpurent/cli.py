"""lpc gpu: argv -> session/providers. main(argv) returns an exit code; `lpc gpu ...` (and python -m lp.gpurent) call it.

    lpc gpu RTX4090 [--provider vast|runpod|lambda|tensordock|modal|pool] [--max-price 0.6] [--hours 4] [--idle 30 | --no-idle-stop]
                    [--image pytorch|cuda|base] [--disk 30] [--yes] [--open] [--keep] [-- COMMAND...]
        (with -- COMMAND: runs it on the GPU, prints its output, then stops the GPU unless --keep)
    lpc gpu ls [--all] [--json]
    lpc gpu stop <id> | --all
    lpc gpu ssh <id> [--ask-stop]
    lpc gpu prices [<gpu>]
    lpc gpu connect vast|runpod|lambda|tensordock
"""
import argparse
import json
import subprocess
import sys

from .. import util
from ..util import LpError
from . import providers, records, session

SUBS = ("ls", "list", "stop", "ssh", "prices", "offers", "connect", "help")


def _p_start():
    ap = argparse.ArgumentParser(prog="lpc gpu", description="rent a GPU with your own provider key and open a terminal on it")
    ap.add_argument("gpu", nargs="?", default="any", help="RTX4090, 3090, A100, H100, ... or any (the cheapest)")
    ap.add_argument("--provider", choices=list(providers.ORDER), help="default: the cheapest ready one")
    ap.add_argument("--max-price", type=float, help="most $/h to pay (default: lp machine config max_price_usd_h)")
    ap.add_argument("--hours", type=float, help="it stops at the latest after this long (default: lp machine config max_hours)")
    ap.add_argument("--idle", type=int, default=30, metavar="MIN", help="stop after this many idle minutes (default 30; 0 = off)")
    ap.add_argument("--no-idle-stop", action="store_true", help="no idle auto-stop (it still stops at --hours)")
    ap.add_argument("--image", default="pytorch", help="pytorch (default), cuda, base, or a docker image")
    ap.add_argument("--disk", type=int, default=30, help="disk GB (default 30)")
    ap.add_argument("--yes", "-y", action="store_true", help="no confirm (scripts)")
    ap.add_argument("--open", action="store_true", help="show the terminal in the hub (lpc .) instead of here")
    ap.add_argument("--keep", action="store_true", help="with -- COMMAND or --json: leave it running afterwards")
    ap.add_argument("--json", action="store_true", help="one JSON object on stdout; no terminal (needs --yes)")
    return ap


def _info(rec):
    from . import keys
    rec = records.load(rec["id"])
    ssh = None
    if rec.get("conn") and rec.get("state") != "destroyed":
        ssh = " ".join(keys.opts(rec["conn"], rec["id"])).join(["ssh ", ""])
    return {"id": rec["id"], "provider": rec.get("provider"), "provider_id": rec.get("provider_id"), "gpu": rec.get("gpu"),
            "price_per_hour": rec.get("dph"), "state": rec.get("state"), "ssh": ssh, "stop": "lpc gpu stop %s" % rec["id"],
            "cost_so_far": round(records.cost(rec), 4), "deadline": rec.get("deadline"),
            "idle_stop_minutes": rec.get("idle_stop_minutes") or None, "end_reason": rec.get("end_reason")}


def cmd_start(argv, json_out=False, yes=False):
    remote = None
    if "--" in argv:
        i = argv.index("--")
        argv, remote = argv[:i], argv[i + 1:]
        if not remote:
            raise LpError("nothing after --: lpc gpu RTX4090 -- nvidia-smi", code=2)
    a = _p_start().parse_args(argv)
    json_out = json_out or a.json
    for flag, v in (("--hours", a.hours), ("--max-price", a.max_price)):
        if v is not None and not v > 0:        # also catches nan
            raise LpError("%s must be more than 0 (got %g)" % (flag, v), code=2)
    idle = 0 if a.no_idle_stop else max(0, int(a.idle))
    if 0 < idle < 5:
        raise LpError("--idle must be 0 (off) or at least 5 minutes", code=2)
    attach = not (json_out or remote)
    from ..machine import policy
    try:
        r = session.start(a.gpu, provider=a.provider, max_price=a.max_price, hours=a.hours, idle_minutes=idle, image=a.image,
                          disk_gb=a.disk, yes=a.yes or yes, open_hub=a.open, attach=attach)
    except policy.SpendRefused as e:      # lp machine's spend guard speaks of --max-hours; lpc gpu's flag is --hours
        raise LpError(str(e).replace("--max-hours", "--hours"), code=4)
    if r.get("state") == "declined":
        if json_out:
            print(json.dumps({"rented": False}))
        return 0
    if attach or a.open:
        if json_out:
            print(json.dumps(_info(r)))
        return 0 if r.get("state") in ("destroyed", "running") else 1
    rc = 0
    res = {}
    if remote:
        import shlex
        from . import keys
        cmd = " ".join(shlex.quote(x) for x in remote) if len(remote) > 1 else remote[0]
        p = subprocess.run(keys.ssh_cmd() + ["-T"] + keys.opts(r["conn"], r["id"], batch=True) + [cmd],
                           stdin=subprocess.DEVNULL, capture_output=json_out, text=True)
        res = {"remote_exit_code": p.returncode}
        if json_out:
            res["output"] = (p.stdout or "")[-20000:]
            sys.stderr.write(p.stderr or "")
        rc = 0 if p.returncode == 0 else 1
        if not a.keep:
            session.stop(r, reason="lpc gpu: command finished")
        else:
            session.remind(r)
    elif not a.keep and not json_out:
        session.remind(r)
    if json_out:
        print(json.dumps(dict(_info(r), **res)))
    return rc


def _rows(show_all=False):
    notes = []
    p = providers.get("vast")
    if p.ready()[0]:
        try:        # one list call; adopt() and the gone-check below share it (a down Vast gives one plain note, not two)
            inst = p.api.instances()
        except LpError as e:
            inst = None
            why = getattr(e, "unreachable", None) or str(e)[:120]
            notes.append("Vast.ai did not answer (%s): these rows are this computer's records, not checked with Vast" % why)
        listed = None
        if inst is not None:
            notes += p.adopt(inst)
            listed = {str(i["id"]) for i in inst}
        if listed is not None:
            for r in records.live():
                if r.get("provider") == "vast" and r.get("provider_id") and str(r["provider_id"]) not in listed:
                    records.mark_ended(r, "ended on the box (idle auto-stop or deadline) or by Vast", on_its_own=True)
                    notes.append("%s has ended on its own (idle auto-stop, deadline or the provider)" % r["id"])
    notes += _bridged_rows()
    from ..machine import store
    recs = store.all_records() if show_all else records.live()
    if show_all:
        recs = [r for r in recs if records.mine(r) or r.get("dph")]
    return recs, notes


def _bridged_rows():
    """RunPod, Lambda, TensorDock, Modal (lp/gpuprov/bridge.py): find boxes this computer lost track of, stop what is past its
    deadline, and mark the rentals that ended on their own"""
    from ..gpuprov import bridge
    notes = []
    for n in bridge.NAMES:
        p = providers.get(n)
        if p.ready()[0]:
            notes += p.adopt()
    notes += bridge.reap(check_gone=True)
    return notes


def _deadlines():
    """cheap: no provider call unless a rental of RunPod/Lambda/TensorDock/Modal is past its deadline"""
    try:
        from ..gpuprov import bridge
        due = [r for r in records.live() if r.get("provider") in bridge.SPECS and r.get("deadline")
               and util.now() > int(r["deadline"]) + bridge.DEADLINE_SLACK]
        for n in bridge.reap(due) if due else []:
            sys.stderr.write("lpc: %s\n" % n)
    except Exception as e:
        sys.stderr.write("lpc: deadline check failed: %s\n" % util.term_safe(str(e))[:160])


def cmd_ls(argv, json_out=False, yes=False):
    ap = argparse.ArgumentParser(prog="lpc gpu ls")
    ap.add_argument("--all", action="store_true", help="also ended rentals")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    a.json = a.json or json_out
    recs, notes = _rows(a.all)
    out = [{"id": r["id"], "provider": r.get("provider"), "provider_id": r.get("provider_id"), "gpu": r.get("gpu"),
            "dph": r.get("dph"), "cost_usd": round(records.cost(r), 4), "state": r.get("state"),
            "started": r.get("billing_start") or r.get("created"), "deadline": r.get("deadline"),
            "idle_stop_minutes": r.get("idle_stop_minutes") or None, "end_reason": r.get("end_reason")} for r in recs]
    if a.json:
        print(json.dumps({"rentals": out, "notes": notes}, indent=1))
        return 0
    for n in notes:
        sys.stderr.write("lpc: %s\n" % n)
    if not out:
        print("No GPU is running." if not a.all else "No GPU rentals yet.")
        return 0
    print("%-14s %-9s %-12s %8s %9s %-10s %-9s %s" % ("ID", "PROVIDER", "GPU", "$/H", "COST", "STATE", "UP", "STOPS"))
    now = util.now()
    for o in out:
        up = session.dur(((records.load(o["id"]).get("ended") or now) - (o["started"] or now)))
        stops = ("idle %dm / %s" % (o["idle_stop_minutes"], session.hhmm(o["deadline"])) if o.get("idle_stop_minutes")
                 else session.hhmm(o["deadline"]) if o.get("deadline") else "-")
        if o["state"] == "destroyed":
            stops = (o.get("end_reason") or "")[:40]
        print("%-14s %-9s %-12s %8s %9s %-10s %-9s %s" % (o["id"], o["provider"], (o["gpu"] or "?")[:12], session.money(o["dph"] or 0),
                                                          session.money(o["cost_usd"]), o["state"], up, stops))
    return 0


def cmd_stop(argv, json_out=False, yes=False):
    ap = argparse.ArgumentParser(prog="lpc gpu stop")
    ap.add_argument("id", nargs="?")
    ap.add_argument("--all", action="store_true", help="stop every GPU this computer rented")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    json_out = json_out or a.json
    if not a.id and not a.all:
        raise LpError("lpc gpu stop <id> or --all (lpc gpu ls shows the ids)", code=2)
    if a.all:
        recs, _ = _rows()
    else:
        recs = [records.load(a.id)]
    if not recs:
        print(json.dumps({"stopped": []}) if json_out else "No GPU is running.")
        return 0
    bad = 0
    total = 0.0
    done = []
    for r in recs:
        try:
            r = session.stop(r, reason="lpc gpu stop", out=sys.stderr if json_out else sys.stdout)
            total += records.cost(r)
            done.append(_info(r))
        except LpError as e:
            bad += 1
            sys.stderr.write("lpc: could not stop %s: %s\n  it may still bill; run lpc gpu stop %s again\n" % (r["id"], e, r["id"]))
    if json_out:
        print(json.dumps({"stopped": done, "failed": bad, "total_cost": round(total, 4)}))
    elif len(recs) > 1:
        print("Stopped %d, total cost %s." % (len(recs) - bad, session.money(total)))
    return 1 if bad else 0


def cmd_ssh(argv, json_out=False, yes=False):
    ap = argparse.ArgumentParser(prog="lpc gpu ssh")
    ap.add_argument("id")
    ap.add_argument("--ask-stop", action="store_true", help="ask \"Stop the GPU?\" when the terminal ends (the hub tile uses this)")
    a = ap.parse_args(argv)
    if json_out:
        raise LpError("lpc gpu ssh opens a terminal; for agents: lpc gpu ls --json gives the ssh command", code=2)
    rec = session.live_rec(records.load(a.id)["id"])
    session.session(rec, ask_stop=a.ask_stop)
    return 0


def cmd_prices(argv, json_out=False, yes=False):
    ap = argparse.ArgumentParser(prog="lpc gpu prices")
    ap.add_argument("gpu", nargs="?", default="any")
    ap.add_argument("--provider", choices=list(providers.ORDER))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    a.json = a.json or json_out
    offers, errs = session.find_offers(a.gpu, a.provider, limit=8)
    if a.json:
        print(json.dumps({"offers": offers, "errors": errs}, indent=1))
        return 0
    for e in errs:
        sys.stderr.write("lpc: %s\n" % e)
    if not offers:
        print("No %s offer right now." % session.gpu_word(a.gpu))
        return 0
    print("%-12s %8s %5s  %-9s %s" % ("GPU", "$/H", "VRAM", "PROVIDER", "WHERE"))
    for o in offers:
        print("%-12s %8s %4sG  %-9s %s" % ((o["gpu"] or "?")[:12], session.money(o["dph"]), o.get("vram_gb") or "?", o["provider"], o.get("where") or ""))
    return 0


def dispatch(argv, json_out=False, yes=False):
    """argv after `lpc gpu` -> exit code; errors raise (LpError). lp.lpc.cmd_gpu maps them to lpc's exit codes."""
    argv = list(argv)
    if argv and argv[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__.split("\n", 2)[2])
        return 0
    sub = argv[0] if argv and argv[0] in SUBS else None
    rest = argv[1:] if sub else argv
    if sub == "connect":
        from . import connect
        return connect.main(rest)
    if sub in (None, "prices", "offers", "ls", "list"):
        _deadlines()
    fn = {"ls": cmd_ls, "list": cmd_ls, "stop": cmd_stop, "ssh": cmd_ssh, "prices": cmd_prices, "offers": cmd_prices}.get(sub, cmd_start)
    return fn(rest, json_out=json_out, yes=yes)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        return dispatch(argv)
    except LpError as e:
        sys.stderr.write("lpc gpu: %s\n" % e)
        return getattr(e, "code", 1) or 1
    except KeyboardInterrupt:
        sys.stderr.write("\n")
        return 130
    except Exception as e:      # lpc's out.Fail when lp/lpc is there (needs_confirm ...)
        if type(e).__name__ == "Fail" and hasattr(e, "exit_code"):
            sys.stderr.write("lpc gpu: %s%s\n" % (e, ("\n  hint: %s" % e.hint) if getattr(e, "hint", None) else ""))
            return e.exit_code
        raise
