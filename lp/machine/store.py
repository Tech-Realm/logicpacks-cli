"""Machine records, compute config (spend caps) and the SPEND ledger.

Everything lives under ~/.logicpacks/machines/ (LP_HOME respected):
  config.json      caps and provider settings (only a person at a terminal may loosen caps)
  m/<id>.json      one record per machine (provider, image, price, deadline, state)
  spend.jsonl      append-only ledger: every rent / destroy / reap with $/h and cost
  SPEND.md         human view of the ledger, rewritten on every change
"""
import json
import os
import sys
import time

from .. import util
from ..util import LpError

DEFAULTS = {
    "daily_cap_usd": 20.0,         # sum of all paid machines' worst-case cost per UTC day
    "credit_floor_usd": 5.0,       # never rent if Vast credit minus the new machine's worst case drops below this
    "max_price_usd_h": 1.0,        # default per-machine $/h ceiling (--max-price overrides downwards or upwards up to hard_max)
    "hard_max_price_usd_h": 3.0,   # an agent can never pass --max-price above this
    "max_hours": 4.0,              # default per-machine lifetime; the box destroys itself at the deadline
    "hard_max_hours": 12.0,        # --max-hours can never exceed this
    "idle_minutes": 15,            # no CPU/GPU/network activity, or no lp heartbeat, for this long -> destroy
    "allow_rent": False,           # bring your own compute first: rented GPUs (Vast) only after the owner opts in
    "local": {"mode": "auto"},     # auto | container | bare (bare = no container engine; Apple Silicon GPU work)
    "vast": {
        "on_demand": True,         # interruptible ("spot") only with --spot
        "min_reliability": 0.98,
        "min_inet_down": 300,
        "verified": True,
        "exclude_countries": ["CN"],
        "disk_gb": 40,
    },
    # Proxmox hosts you own (lp machine add NAME --proxmox root@host ...). Empty by default: nothing private in code.
    "proxmox": {
        "nodes": [],               # [{"name", "ssh", "remote_ssh"?, "storage", "bridge", "ostemplate", "gw"?}]
        "vmid_min": 7600,          # lp machines: 7600-7689, templates 7690-7699
        "vmid_max": 7689,
        "tpl_vmid_min": 7690,
        "emulator_node": None,     # node that runs Android emulators (needs KVM); default: the first node
    },
    # sandbox VM on one of your Proxmox nodes (lp machine add NAME --proxmox USER@HOST --sandbox-host)
    "sandbox": {
        "node": None,              # Proxmox node name that hosts the sandbox VM
        "sandbox_vmid": 7699,
        "sandbox_ip": None,        # filled by `lp machine sandbox-host up`
        "lan_cidr": None,          # LAN to scan for the VM's DHCP address, e.g. "10.0.0.0/24" (default: the node's /24)
    },
    # lp machine desktop: a Cloudflare zone you own (lp machine config desktop.zone example.com ...)
    "desktop": {"zone": None, "zone_id": None, "account_id": None},
    # android provider: an emulator runtime image + Android SDK already on the emulator node
    "android": {"base_image": None, "sdk_src": None},
}

# caps an agent may tighten but only a person at a terminal may loosen
LOOSEN_GUARDED = {
    "daily_cap_usd": "up", "hard_max_price_usd_h": "up", "hard_max_hours": "up", "max_price_usd_h": "up",
    "max_hours": "up", "idle_minutes": "up", "credit_floor_usd": "down", "allow_rent": "up",
}


def mdir(*parts):
    d = os.path.join(util.home(), "machines", *parts)
    os.makedirs(d, exist_ok=True)
    return d


def _deep(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep(out[k], v)
        else:
            out[k] = v
    return out


def migrate_config(c):
    """configs written before the provider rename keep working: old top-level keys move to the new names"""
    from .providers import LEGACY
    for old, new in LEGACY.items():
        if isinstance(c.get(old), dict):
            c[new] = _deep(c.pop(old), c.get(new) or {})
    return c


def config():
    return _deep(DEFAULTS, raw_config())


def config_path():
    return os.path.join(mdir(), "config.json")


def raw_config():
    return migrate_config(util.load_json(os.path.join(mdir(), "config.json"), {}) or {})


def set_config(key, value, interactive=None):
    """Set a top-level numeric cap (or dotted key). Loosening a cap needs a person at a TTY.
    daily_cap_credits / max_credits_h set daily_cap_usd / max_price_usd_h in credits (1 credit = 0.01)."""
    if key in ("daily_cap_credits", "max_credits_h"):
        try:
            value = float(value) / 100.0
        except ValueError:
            raise LpError("%s needs a number" % key)
        key = {"daily_cap_credits": "daily_cap_usd", "max_credits_h": "max_price_usd_h"}[key]
    cfg = config()
    raw = raw_config()
    parts = key.split(".")
    cur = cfg
    for p in parts[:-1]:
        cur = cur.get(p)
        if not isinstance(cur, dict):
            raise LpError("unknown config key %s" % key)
    last = parts[-1]
    if last not in cur:
        raise LpError("unknown config key %s (see lp machine config)" % key)
    old = cur[last]
    if isinstance(old, bool):
        value = str(value).lower() in ("1", "true", "yes", "on")
    elif isinstance(old, (int, float)):
        try:
            value = float(value) if isinstance(old, float) or "." in str(value) else int(value)
        except ValueError:
            raise LpError("%s needs a number" % key)
    elif isinstance(old, list):
        value = [x.strip() for x in str(value).split(",") if x.strip()]
    direction = LOOSEN_GUARDED.get(key)
    loosens = (direction == "up" and value > old) or (direction == "down" and value < old)
    if loosens:
        tty = sys.stdin.isatty() if interactive is None else interactive
        if not tty or os.environ.get("LP_AGENT"):
            raise LpError("refused: raising %s (%s -> %s) loosens a spend cap; only the owner can do that, at a terminal"
                          % (key, old, value), code=3)
    node = raw
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[last] = value
    util.save_json(os.path.join(mdir(), "config.json"), raw)
    log_event({"event": "config", "key": key, "old": old, "new": value})
    return old, value


# ------------------------------------------------------------------ records
def rec_path(mid):
    return os.path.join(mdir("m"), "%s.json" % mid)


def save(rec):
    rec["updated"] = util.now()
    util.save_json(rec_path(rec["id"]), rec)
    return rec


def _canon_rec(rec):
    if rec and rec.get("provider"):
        from .providers import canon
        rec["provider"] = canon(rec["provider"])
    return rec


def load(mid):
    rec = _canon_rec(util.load_json(rec_path(mid)))
    if not rec:
        # allow a unique prefix
        hits = [r for r in all_records() if r["id"].startswith(mid)]
        if len(hits) == 1:
            return hits[0]
        raise LpError("no machine %s (lp machine ls)" % mid)
    return rec


def all_records():
    out = []
    d = mdir("m")
    for f in sorted(os.listdir(d)):
        if f.endswith(".json"):
            r = _canon_rec(util.load_json(os.path.join(d, f)))
            if r:
                out.append(r)
    return out


def live_records():
    return [r for r in all_records() if r.get("state") not in ("destroyed", "failed-destroyed")]


def owner_id():
    """Random id of this ledger (this LP_HOME). It goes into the labels of rented boxes, so that only the ledger that
    rented a box treats it as its own. Not derived from the computer, the person or any key."""
    import secrets
    p = os.path.join(mdir(), "owner-id")
    for _ in range(50):
        try:
            with open(p, encoding="ascii") as f:
                v = f.read().strip()
            if len(v) == 12 and all(c in "0123456789abcdef" for c in v):
                return v
        except OSError:
            pass
        try:   # two lp processes at once: exactly one creates the file, complete (link is atomic), the other reads it
            tmp = "%s.%s" % (p, secrets.token_hex(4))
            util.write_private(tmp, secrets.token_hex(6))
            try:
                os.link(tmp, p)
            except FileExistsError:
                pass
            except OSError:      # no hard links here
                if not os.path.exists(p):
                    os.replace(tmp, p)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        except OSError:
            time.sleep(0.05)
    raise LpError("cannot write %s; nothing was rented" % p)


def new_id(image):
    import secrets
    return "%s-%s" % (image.replace("_", "-")[:12], secrets.token_hex(3))


# ------------------------------------------------------------------ ledger
def ledger_path():
    return os.path.join(mdir(), "spend.jsonl")


def log_event(ev):
    ev = dict(ev)
    ev.setdefault("ts", util.now())
    ev.setdefault("iso", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ev["ts"])))
    with open(ledger_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, sort_keys=True) + "\n")
    try:
        render_spend_md()
    except Exception:
        pass
    return ev


def events():
    out = []
    try:
        with open(ledger_path(), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out


def cost_of(rec, until=None):
    """Accrued cost of a machine so far (or until its end)."""
    if not rec.get("dph"):
        return 0.0
    start = rec.get("billing_start") or rec.get("created") or util.now()
    end = rec.get("ended") or until or util.now()
    return max(0.0, (end - start) / 3600.0 * float(rec["dph"]))


def day_start(ts=None):
    t = time.gmtime(ts if ts is not None else util.now())
    import calendar
    return calendar.timegm((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0))


def spent_today(now=None):
    """Accrued cost inside the current UTC day, all paid machines (live and ended)."""
    now = now or util.now()
    d0 = day_start(now)
    total = 0.0
    for r in all_records():
        if not r.get("dph"):
            continue
        s = max(r.get("billing_start") or r.get("created") or now, d0)
        e = min(r.get("ended") or now, now)
        if e > s:
            total += (e - s) / 3600.0 * float(r["dph"])
    return total


def committed_today(now=None):
    """Worst case still to come today from live paid machines (until their deadline or midnight)."""
    now = now or util.now()
    d1 = day_start(now) + 86400
    total = 0.0
    for r in live_records():
        if not r.get("dph"):
            continue
        end = min(r.get("deadline") or d1, d1)
        if end > now:
            total += (end - now) / 3600.0 * float(r["dph"])
    return total


def summary():
    recs = all_records()
    paid = [r for r in recs if r.get("dph")]
    return {
        "today_spent_usd": round(spent_today(), 4),
        "today_committed_usd": round(committed_today(), 4),
        "daily_cap_usd": config()["daily_cap_usd"],
        "total_spent_usd": round(sum(cost_of(r) for r in paid), 4),
        "machines": [{"id": r["id"], "provider": r["provider"], "image": r["image"], "state": r.get("state"),
                      "gpu": r.get("gpu"), "dph": r.get("dph"), "cost_usd": round(cost_of(r), 4),
                      "created": r.get("created"), "ended": r.get("ended"), "end_reason": r.get("end_reason"),
                      "provider_id": r.get("provider_id")} for r in recs],
    }


def render_spend_md():
    s = summary()
    lines = ["# SPEND (lp machine)", "",
             "Generated by `lp machine spend`. Ledger: `spend.jsonl` next to this file.", "",
             "- Today (UTC): $%.4f spent, $%.4f worst case still committed, cap $%.2f"
             % (s["today_spent_usd"], s["today_committed_usd"], s["daily_cap_usd"]),
             "- All time (paid machines): $%.4f" % s["total_spent_usd"], "",
             "| machine | provider | image | gpu | $/h | cost | state | started (UTC) | ended | reason |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for m in s["machines"]:
        ts = lambda t: time.strftime("%m-%d %H:%M", time.gmtime(t)) if t else ""
        lines.append("| %s | %s | %s | %s | %s | $%.4f | %s | %s | %s | %s |" % (
            m["id"], m["provider"], m["image"], m.get("gpu") or "", m.get("dph") or 0, m["cost_usd"],
            m.get("state"), ts(m.get("created")), ts(m.get("ended")), m.get("end_reason") or ""))
    util.write_private(os.path.join(mdir(), "SPEND.md"), "\n".join(lines) + "\n")
