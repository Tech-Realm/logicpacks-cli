"""Local record of rentals + the hub hand-off.

Rentals are lp machine records (~/.logicpacks/machines/m/<id>.json, image "lpc-gpu"): lp's ledger, daily cap and reaper
already cover them, `lp machine ls` lists them, and `lpc gpu ls` finds them after a crash. A record is written BEFORE the
provider is asked to rent, so a box can never exist without one here.

Hub hand-off (for `lpc gpu --open`; the hub's Terminal tile reads these):
  ~/.logicpacks/hub/sessions/<id>.json  (ids are gpu-<hex>)  {"v": 1, "kind": "gpu-ssh", "id", "title", "provider", "gpu", "dph",
      "argv": [...command that opens the terminal and asks "Stop the GPU?" when it ends...],
      "stop": [...command that stops it...], "created", "state": "running"}
  The file is removed when the rental ends.
"""
import json
import os
import sys

from .. import util
from ..machine import store

IMAGE = "lpc-gpu"


def new_id():
    return store.new_id("gpu")


def save(rec):
    return store.save(rec)


def load(rid):
    return store.load(rid)


def mine(rec):
    return rec.get("image") == IMAGE or rec.get("lpc")


def live():
    """live rentals: lpc's own, plus any paid lp machine (so nothing that bills is hidden from `lpc gpu ls`)"""
    return [r for r in store.live_records() if mine(r) or r.get("dph")]


def cost(rec):
    return store.cost_of(rec)


def mark_ended(rec, reason, on_its_own=False):
    """on_its_own: the provider no longer lists the box and lpc did not stop it (the guard's idle stop or deadline, or the
    provider). lp-guard ends the box at the latest at its deadline, so when lpc only notices later (laptop asleep, next
    `lpc gpu ls`) the end is the deadline, not now: the cost never goes past price x --hours and the daily cap is not charged
    for hours that were never billed."""
    rec = store.load(rec["id"])
    if rec.get("state") != "destroyed":
        now = util.now()
        ended = rec.get("ended") or now
        dl = rec.get("deadline")
        if on_its_own and dl and ended > dl:
            ended = max(int(dl), int(rec.get("billing_start") or rec.get("created") or dl))
            rec["noticed_ended"] = now
        rec.update({"state": "destroyed", "ended": ended, "end_reason": reason})
        store.save(rec)
        store.log_event({"event": "destroy", "id": rec["id"], "provider": rec.get("provider"),
                         "provider_id": rec.get("provider_id"), "reason": reason, "dph": rec.get("dph"),
                         "cost_usd": round(store.cost_of(rec), 4)})
    hub_forget(rec["id"])
    return rec


# ------------------------------------------------------------------ hub hand-off
def hub_dir():
    d = os.path.join(util.home(), "hub", "sessions")
    os.makedirs(d, exist_ok=True)
    return d


def hub_path(rid):
    return os.path.join(hub_dir(), "%s.json" % rid)     # ids are gpu-<hex>


def hub_publish(rec):
    py = sys.executable or "python3"
    info = {"v": 1, "kind": "gpu-ssh", "id": rec["id"], "provider": rec.get("provider"), "gpu": rec.get("gpu"),
            "dph": rec.get("dph"), "title": "%s (%s)" % (rec.get("gpu") or "GPU", rec.get("provider")),
            "argv": [py, "-m", "lp.gpurent", "ssh", rec["id"], "--ask-stop"],
            "stop": [py, "-m", "lp.gpurent", "stop", rec["id"]],
            "created": util.now(), "state": "running", "deadline": rec.get("deadline"),
            "idle_minutes": rec.get("idle_stop_minutes")}
    util.write_private(hub_path(rec["id"]), json.dumps(info, indent=1))
    return hub_path(rec["id"])


def hub_forget(rid):
    try:
        os.remove(hub_path(rid))
    except OSError:
        pass
