"""`lp plan`: the plan at a glance, the same numbers as the web's Billing page, and its two changes.

    lp plan                                   hours used of the month's, build minutes, the balance left with what it is "up to",
                                              deploy credits, app slots, and which app is the included always-on one
    lp plan move --to gpu 30 [--yes]          move from this month's balance: 30 GPU minutes (or --to hours 10: workspace hours);
                                              the web's "Move to GPU or workspace hours". --units N moves pool units as they are
    lp plan always-on APP                     make APP the plan's included always-on app (the one that was sleeps when idle)

`lp billing move` and `lp deploy always-on` are the same commands. Print-free: status(), move(to, amount, units), always_on(app).
"""
import json
import re
import math
import sys

from .util import LpError

TARGETS = {"gpu": "gpu", "hours": "compute", "workspace": "compute", "compute": "compute"}


def _web(name, body=None):
    from . import webapi
    return webapi.call(name, body)


def pool():
    return _web("plan", {"action": "pool"})


def about(key, native, ab=None):
    """The web's "up to" line for one part of the balance (pAbout in the launcher page)."""
    ab = ab or {}
    if native <= 0:
        return "nothing here now"
    if key == "coding":
        d = native / float(ab.get("tokens_per_day") or 150000)
        return "about part of a day of coding" if d < 1 else "about %d days of coding" % round(d)
    if key == "creative":
        im, vd = int(native // (ab.get("credits_per_image") or 5)), int(native // (ab.get("credits_per_video") or 34))
        return "not enough for an image yet" if not im else ("about %d images, not enough for a short video yet" % im if not vd
                                                            else "about %d images or %d short videos" % (im, vd))
    if key == "gpu":
        h = native / float(ab.get("gpu_credits_per_hour") or 50)
        gpu = ab.get("gpu_name") or "RTX 4090"
        return "about %d min on an %s" % (max(1, round(h * 60)), gpu) if h < 1 else "about %s h on an %s" % (("%.1f" % h).rstrip("0").rstrip("."), gpu)
    return "about %d hours of a workspace" % int(native)


def _apps():
    from . import deploy as D
    return D.lpd("GET", "/v1/apps")


def status():
    """Every part degrades on its own: a part that can't be read says why in errors."""
    out, errors = {}, {}
    try:
        b = _web("billing")
        m = b.get("monthly") or {}
        out["account"] = {k: b.get(k) for k in ("handle", "tier", "plan") if b.get(k) is not None}
        if m:
            out["hours"] = {"used": m.get("active_h"), "of": m.get("active_limit_h"), "paused": m.get("paused"), "resets_at": m.get("resets_at")}
            out["build_minutes"] = {"used": m.get("build_min"), "of": m.get("build_limit_min")}
        out["pools"] = b.get("pools")
    except LpError as e:
        errors["billing"] = str(e)
    try:
        p = pool()
        ab = p.get("about") or {}
        out["balance"] = {"left_pct": p.get("left_pct"), "shared": p.get("shared"), "paid": p.get("paid"), "text": p.get("text"),
                          "parts": [{"key": x.get("key"), "name": x.get("name"), "left": x.get("left"), "unit": x.get("unit"),
                                     "units": x.get("units"), "up_to": about(x.get("key"), x.get("left") or 0, ab)} for x in p.get("buckets") or []]}
        if p.get("shared"):
            left = sum((x.get("left") or 0) for x in p.get("buckets") or [] if x.get("key") == "coding")
            per = {x.get("key"): x for x in p.get("buckets") or []}
            c = per.get("coding") or {}
            # what the unused AI share would be if moved: the same arithmetic as the web's dialog (units x per_unit)
            out["balance"]["or"] = [about(k, (c.get("units") or 0) * ((per.get(k) or {}).get("per_unit") or 0), ab)
                                    for k in ("gpu", "compute") if per.get(k)] if left else []
    except LpError as e:
        # the command-line door takes only some plan actions and answered with its own field check ("action: status, code or seen"):
        # not a sentence for a person (r5-keys-plan-raw-error)
        errors["balance"] = ("not readable from the command line yet: Billing on https://logicpacks.io/m shows it"
                             if re.search(r"^action: ", str(e).split(": ", 1)[-1]) or str(e).startswith("action:") else str(e))
    try:
        d = _apps()
        inc = [a["name"] for a in d.get("apps") or [] if a.get("always_on_included")]
        out["apps"] = {"used": d.get("used"), "of": d.get("max"), "always_on_included": inc[0] if inc else None,
                       "included_left": d.get("always_on_included")}
    except LpError as e:
        errors["apps"] = str(e)
    try:
        from . import deploy as D
        c = D.lpd("GET", "/v1/credits")
        out["deploy_credits"] = {k: c.get(k) for k in ("balance", "credits", "left", "monthly", "granted", "used") if k in c}
    except LpError as e:
        errors["deploy_credits"] = str(e)
    if errors:
        out["errors"] = errors
    return out


def plan_move(to, amount=None, units=None, p=None):
    """The split the web's dialog would send to move `amount` (GPU minutes, or workspace hours) or `units` out of the AI share."""
    key = TARGETS.get(str(to or "").lower())
    if not key:
        raise LpError("move --to gpu (minutes) or --to hours (workspace hours)")
    p = p or pool()
    bs = {b["key"]: b for b in p.get("buckets") or []}
    if key not in bs or "coding" not in bs:
        raise LpError("this plan has no %s part to move to" % ("GPU" if key == "gpu" else "workspace hours"))
    if bs[key].get("reachable") is False:
        raise LpError("%s can't be reached on this plan yet" % bs[key].get("name", key))
    keys = [k for k in ("coding", "creative", "gpu", "compute") if k in bs and not (p.get("shared") and k == "creative")]
    split = {k: int(bs[k].get("units") or 0) for k in keys}
    per = float(bs[key].get("per_unit") or 0)
    if units is None:
        if amount is None or per <= 0:
            raise LpError("how much? e.g. move --to gpu 30 (minutes) or --to hours 10")
        native = float(amount) * ((p.get("about") or {}).get("gpu_credits_per_hour") or 50) / 60.0 if key == "gpu" else float(amount)
        units = int(math.ceil(native / per - 1e-9))
    units = int(units)
    if units <= 0:
        raise LpError("nothing to move")
    if split["coding"] < units:
        raise LpError("only %d units are left to move (this needs %d)" % (split["coding"], units))
    split["coding"] -= units
    split[key] += units
    return {"to": key, "units": units, "split": split, "gets": about(key, units * per, p.get("about"))}


def move(to, amount=None, units=None):
    m = plan_move(to, amount, units)
    d = _web("plan", {"action": "rebalance", "split": m["split"]})
    return dict(m, done=True, answer=d)


def always_on(app):
    """APP becomes the included always-on app: the one that was goes to sleep-when-idle first (the server allows one)."""
    from . import deploy as D
    d = _apps()
    cur = [a["name"] for a in d.get("apps") or [] if a.get("always_on_included")]
    if app not in [a["name"] for a in d.get("apps") or []]:
        raise LpError("no app named %s (lp deploy ls)" % app)
    steps = []
    if cur and cur[0] != app:
        D.lpd("POST", "/v1/apps/%s/settings" % cur[0], {"always_on": False})
        steps.append("%s now sleeps when idle" % cur[0])
    if not cur or cur[0] != app:
        try:
            r = D.lpd("POST", "/v1/apps/%s/settings" % app, {"always_on": True})
        except LpError:
            if cur and cur[0] != app:    # put the old one back as it was
                D.lpd("POST", "/v1/apps/%s/settings" % cur[0], {"always_on": True})
            raise
        steps.append("%s is always-on%s" % (app, " (included in your plan)" if r.get("always_on_included") else ""))
    else:
        steps.append("%s already is the included always-on app" % app)
    return {"app": app, "was": cur[0] if cur else None, "steps": steps}


# ------------------------------------------------------------------ CLI
def _text(s):
    L = []
    if s.get("hours"):
        h = s["hours"]
        L.append("hours      %s of %s h this month%s" % (h.get("used"), h.get("of"), " (paused)" if h.get("paused") else ""))
    if s.get("build_minutes"):
        L.append("builds     %s of %s min" % (s["build_minutes"].get("used"), s["build_minutes"].get("of")))
    b = s.get("balance")
    if b:
        L.append("balance    %s%% left this month" % b.get("left_pct") if b.get("left_pct") is not None else "balance")
        for x in b.get("parts") or []:
            L.append("  %-22s %s %s  (%s)" % (x.get("name") or x.get("key"), x.get("left"), x.get("unit") or "", x.get("up_to")))
        if b.get("or"):
            L.append("  moved, the AI share would be: %s" % " or ".join(b["or"]))
    if s.get("deploy_credits"):
        L.append("deploy     %s" % ", ".join("%s %s" % kv for kv in s["deploy_credits"].items()))
    a = s.get("apps")
    if a:
        L.append("apps       %s of %s slots; included always-on: %s" % (a.get("used"), a.get("of"), a.get("always_on_included") or "none"))
    for k, e in (s.get("errors") or {}).items():
        L.append("(%s: %s)" % (k, e))
    return "\n".join(L) or "nothing to show"


def _ask(q):
    if not sys.stdin.isatty():
        raise LpError("pass --yes to move without asking (no terminal to ask in)")
    return input(q + " [y/N] ").strip().lower() in ("y", "yes")


def cmd(a):
    act = getattr(a, "plan_cmd", None) or "show"
    if act == "move":
        m = plan_move(a.to, a.amount, a.units)
        if not a.yes and not _ask("Move %d units of this month's AI share to %s (%s)? Only what you have not used moves."
                                  % (m["units"], "GPU" if m["to"] == "gpu" else "workspace hours", m["gets"])):
            print("nothing moved")
            return 1
        d = move(a.to, a.amount, a.units)
        print(json.dumps(d, indent=2) if a.json else "moved: %s" % d["gets"])
        return 0
    if act == "always-on":
        d = always_on(a.app)
        print(json.dumps(d, indent=2) if a.json else "\n".join(d["steps"]))
        return 0
    s = status()
    errs = s.get("errors") or {}
    if errs and not [k for k in s if k != "errors"]:      # nothing could be read: one reason, once, and not exit 0
        why = list(dict.fromkeys(errs.values()))
        if a.json:
            print(json.dumps(dict(s, ok=False), indent=2, default=str))
        else:
            print("lp: your plan could not be read: %s" % ("; ".join(why) if len(why) < len(errs) or len(why) == 1 else
                                                         "; ".join("%s: %s" % kv for kv in errs.items())), file=sys.stderr)
        return 1
    print(json.dumps(s, indent=2, default=str) if a.json else _text(s))
    # nothing could be read: not exit 0 with only bracketed errors (r4-billing-cli-exit0-topup-min)
    return 2 if s.get("errors") and not any(k != "errors" and v for k, v in s.items()) else 0


def _move_args(x):
    x.add_argument("--to", required=True, choices=["gpu", "hours"], help="gpu: GPU minutes; hours: workspace hours")
    x.add_argument("amount", nargs="?", type=float, help="GPU minutes, or workspace hours")
    x.add_argument("--units", type=int, help="pool units as they are, instead of an amount")
    x.add_argument("--yes", action="store_true", help="don't ask first")
    x.add_argument("--json", action="store_true")


def add_parsers(sub):
    x = sub.add_parser("plan", help="your plan: hours, build minutes, balance with what it is up to, app slots; plan move / always-on")
    x.add_argument("--json", action="store_true")
    ps = x.add_subparsers(dest="plan_cmd")
    m = ps.add_parser("move", help="move from this month's balance to GPU minutes or workspace hours (asks first)")
    _move_args(m)
    m.set_defaults(fn=cmd, plan_cmd="move")
    o = ps.add_parser("always-on", help="make APP the plan's included always-on app")
    o.add_argument("app")
    o.add_argument("--json", action="store_true")
    o.set_defaults(fn=cmd, plan_cmd="always-on")
    x.set_defaults(fn=cmd)
