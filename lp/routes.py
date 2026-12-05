"""Free-first routes: a pack lists ways to do the job, free first; lp picks the first one whose needs are met.

pack.yaml
  routes:
    - id: codex                      # slug, unique
      cost: subscription             # free | subscription | local | paid (optional, used for free-first warnings)
      needs: {tools: [codex]}        # tools on PATH, env key NAMES (vault or active grant), machines (lp machine add)
      run: "codex exec ..."          # optional command for `lp run --pack` with no command
    - id: api
      cost: paid
      needs: {env: [OPENAI_API_KEY]}
"""
import os
import shutil

from . import util

COSTS = ("free", "subscription", "local", "paid")


def machines():
    return util.config().get("machines", [])


def route_needs(r):
    n = r.get("needs") if isinstance(r.get("needs"), dict) else {}
    m = n.get("machine")
    ms = n.get("machines") or ([m] if m else [])
    return n.get("tools") or [], n.get("env") or [], ms


def key_names():
    """Env NAMES usable right now (own vault keys with hosts + cached active grants). No values touched."""
    try:
        from . import vault
        own = {n for n, m in vault.Vault().meta().items()}
    except Exception:
        own = set()
    remote = util.load_json(util.path("remote.json"), {}) or {}
    return own | {r["name"] for r in remote.values() if r.get("exp", 0) > util.now()}


def route_status(r, keys=None):
    tools, env, ms = route_needs(r)
    keys = key_names() if keys is None else keys
    missing = ["tool %s" % t for t in tools if t not in ("lp", "logicpacks")   # lp itself is always there for its routes
               and not shutil.which(t) and not os.path.exists(os.path.expanduser(t))]
    missing += ["key %s" % e for e in env if e not in keys]
    have_m = set(machines())
    missing += ["machine %s" % m for m in ms if m not in have_m]
    return {"id": r.get("id"), "cost": r.get("cost") or ("paid" if env and not tools else None), "ready": not missing,
            "missing": missing, "needs": {"tools": tools, "env": env, "machines": ms}, "run": r.get("run")}


def pick(pack, override=None, keys=None):
    """Return (chosen route status or None, [all route statuses]). override = route id to force."""
    routes = pack.get("routes") or []
    sts = [route_status(r, keys) for r in routes if isinstance(r, dict)]
    if override:
        for s in sts:
            if s["id"] == override:
                return s, sts
        from .util import LpError
        raise LpError("no route %r (have: %s)" % (override, ", ".join(s["id"] for s in sts) or "none"))
    try:
        from . import prefs
        pol = prefs.route_policy()
    except Exception:
        pol = {}
    ready = [s for s in sts if s["ready"]]
    if pol.get("free_first"):   # the user's budget rule: free/local/subscription routes before paid ones, whatever the order
        ready.sort(key=lambda s: s["cost"] == "paid")
    if ready and pol.get("ask_paid") and ready[0]["cost"] == "paid":
        i = sts.index(ready[0])
        sts[i] = dict(sts[i], ready=False, missing=["your OK first (your preferences: ask before paid; to go ahead: --route %s)" % ready[0]["id"]])
        return None, sts
    return (ready[0] if ready else None), sts


def describe(pack, chosen, sts):
    if not sts:
        return None
    if chosen:
        msg = "runs %s via %s" % ("free" if chosen["cost"] in (None, "free", "subscription", "local") else "PAID", chosen["id"])
    else:
        msg = "no route ready"
    others = ["%s route needs %s" % (s["id"], ", ".join(s["missing"])) for s in sts if not s["ready"]]
    return msg + ("; " + "; ".join(others) if others else "")


def cmd_machine(a):
    c = util.config()
    ms = c.get("machines", [])
    if a.action == "add":
        if a.name not in ms:
            ms.append(a.name)
    elif a.action == "rm":
        ms = [m for m in ms if m != a.name]
    else:
        for m in ms:
            print(m)
        if not ms:
            print("no machines (lp machine add <name>, e.g. vast-comfyui, homelab-box1)")
        return 0
    c["machines"] = ms
    util.save_config(c)
    print("machines: %s" % (", ".join(ms) or "none"))
    return 0
