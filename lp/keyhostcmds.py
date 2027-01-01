"""`lp keys status | host ... | managed ... | cap ... | caps`: where each shared key is served from, and its caps.

Where a key is served from (one place per key, the simple honest rule):
  laptop     default. Guests' calls go through YOUR keyd (lp host up); when this machine is off they get 503.
  own host   `lp keys host install user@host` (cloud server, Pi, home server you control). Guests always go to that host.
  managed    `lp keys managed on KEY`: LogicPacks' managed host. Guests always go there. See logicpacks.io/managed.
  cloudflare `lp keys host cloudflare KEY`: a Worker in your own Cloudflare account. Guests always go there.
Your own runs (lp run on this machine) always use this machine's keyd.
"""
import argparse
import json
import sys
import time

from . import util
from .util import LpError


def _p(fmt, *a):
    print(fmt % a if a else fmt)


def build():
    p = argparse.ArgumentParser(prog="lp keys", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    x = sub.add_parser("status", help="every key: where it is served from, guests, caps and use today")
    x.add_argument("--json", action="store_true")
    x.add_argument("--no-pull", action="store_true", help="do not fetch call logs from key hosts")

    h = sub.add_parser("host", help="serve keys from an always-on machine you control (cloud server, Pi, home server)")
    hs = h.add_subparsers(dest="hcmd")
    x = hs.add_parser("install", help="one command: set up a key host over ssh and move keys there")
    x.add_argument("target", help="user@host (ssh key login)")
    x.add_argument("--name")
    x.add_argument("--keys", help="comma-separated keys to serve from it")
    x.add_argument("--url", help="the host's own public https URL (default: a Cloudflare quick tunnel it runs itself)")
    x.add_argument("--port", type=int, help="ssh port")
    x.add_argument("--relay-port", type=int, default=17481)
    x = hs.add_parser("init", help="(on the host) make this machine a key host for an owner")
    x.add_argument("--owner", required=True)
    x.add_argument("--owner-pubs", required=True, help="comma-separated owner identity keys (b64)")
    x.add_argument("--registry", default=None)
    x.add_argument("--registry-pub")
    x.add_argument("--name")
    x.add_argument("--json", action="store_true")
    x.add_argument("--mode", default="own", choices=["own", "managed"], help=argparse.SUPPRESS)
    x.add_argument("--x-pub", help=argparse.SUPPRESS)
    x.add_argument("--sealer-socket", help=argparse.SUPPRESS)
    x = hs.add_parser("serve", help="(on the host) run the key host: relay + tunnel + URL heartbeat")
    x.add_argument("--url")
    x = hs.add_parser("add", help="pair a key host you set up by hand (lp keys host init + serve on it)")
    x.add_argument("url")
    x.add_argument("--name")
    hs.add_parser("ls", help="your key hosts")
    x = hs.add_parser("on", help="serve these keys from a host (seals them to it and pushes)")
    x.add_argument("keys", nargs="+")
    x.add_argument("--host", help="host name or id (default: your only host)")
    x = hs.add_parser("off", help="stop serving these keys from their host: ciphertext deleted there, guests use your laptop again")
    x.add_argument("keys", nargs="+")
    x = hs.add_parser("sync", help="push grants, revocations, caps and rules to every host now")
    x = hs.add_parser("status", help="ask a host what it holds (names only)")
    x.add_argument("host", nargs="?")
    x.add_argument("--json", action="store_true")
    x = hs.add_parser("log", help="pull a host's call log into yours (lp calls / lp keys status show it)")
    x.add_argument("host", nargs="?")
    x = hs.add_parser("remove", help="delete everything on a host and forget it")
    x.add_argument("host")
    x = hs.add_parser("cloudflare", help="serve keys from a Worker in YOUR Cloudflare account (our servers never see them)")
    x.add_argument("keys", nargs="*")
    x.add_argument("--account", help="Cloudflare account id (default: the token's only account)")
    x.add_argument("--token-key", default="CLOUDFLARE_API_TOKEN",
                   help="vault key holding a Cloudflare API token with Workers Scripts:Edit (used through keyd, never printed)")
    x.add_argument("--name", default=None, help="Worker name (default lp-keyhost-<handle>)")
    x.add_argument("--off", action="store_true", help="take these keys off the Worker (secrets deleted)")

    m = sub.add_parser("managed", help="LogicPacks managed key host (opt-in per key; see logicpacks.io/managed)")
    ms = m.add_subparsers(dest="mcmd")
    x = ms.add_parser("on", help="seal these keys on this machine and move them to the managed host")
    x.add_argument("keys", nargs="+")
    x.add_argument("--yes", action="store_true", help="skip the one-line confirmation (agents: only after the owner said yes)")
    x = ms.add_parser("off", help="back to self-hosted: the ciphertext is deleted on the managed host")
    x.add_argument("keys", nargs="+")
    x = ms.add_parser("status", help="which keys are managed, and whether the managed host answers")
    x.add_argument("--json", action="store_true")
    ms.add_parser("log", help="pull the managed host's call log into yours (lp calls shows it)")

    x = sub.add_parser("cap", help="spend/quota cap: lp keys cap OPENAI_KEY @sara --usd 5   |   --say 'cap Sara at $5 a day'")
    x.add_argument("key")
    x.add_argument("who", nargs="?", default=None, help="@handle, self, * (each caller, default) or total")
    x.add_argument("--usd", type=float, help="$ budget per period (estimated from provider prices)")
    x.add_argument("--requests", type=int, help="request quota per period")
    x.add_argument("--month", action="store_true", help="per calendar month (UTC) instead of per day")
    x.add_argument("--say", help="plain words, e.g. 'cap Sara at $5 a day' or '200 calls a month for @dev'")
    x.add_argument("--rm", action="store_true", help="remove the cap(s) for who (and --month/day)")
    x.add_argument("--price-per-call", type=float, help="your own $ estimate per call for this key (APIs not in the table)")
    x.add_argument("--notify", help="notification channel for cap hits (lp channel ls)")
    x.add_argument("--json", action="store_true")
    x = sub.add_parser("caps", help="caps and use this period")
    x.add_argument("key", nargs="?")
    x.add_argument("--json", action="store_true")
    return p


def dispatch(argv):
    a = build().parse_args(argv)
    if a.cmd == "status":
        return cmd_status(a)
    if a.cmd == "host":
        return cmd_host(a)
    if a.cmd == "managed":
        return cmd_managed(a)
    if a.cmd == "cap":
        return cmd_cap(a)
    if a.cmd == "caps":
        return cmd_caps(a)
    build().print_help()
    return 2


# ------------------------------------------------------------------ status
def key_rows(pull=True):
    from . import caps, keyhost, vault
    meta = vault.Vault().meta()
    hosts = keyhost.my_hosts()
    given = []
    th = None
    if pull:   # the registry's grants list is read while the key hosts are refreshed (was one after the other)
        def _given():
            try:
                from . import client
                given.extend(client.Registry(timeout=10).get("/v1/grants", auth=True).get("given", []))
            except Exception:
                given.append(None)
        import threading
        th = threading.Thread(target=_given, daemon=True)
        th.start()
        keyhost.refresh_urls()
        hosts = keyhost.my_hosts()
        for hid, h in hosts.items():
            if h.get("keys"):
                try:
                    keyhost.pull_logs(hid, h)
                except Exception:
                    pass
        hosts = keyhost.my_hosts()
    grants = dict(util.load_json(util.path("grants.json"), {}) or {})
    if th is not None:   # grants accepted while this machine was off exist only at the registry (a key host adopts them itself)
        th.join(12)
        try:
            for g in list(given):
                if g and g["id"] not in grants and not g.get("revoked"):
                    grants[g["id"]] = {"key": g["key"], "grantee": g["grantee"], "exp": g["exp"]}
        except Exception:
            pass
    laptop = util.load_json(util.path("host.json")) or {}
    capst = {c["key"]: c for c in caps.status()}
    evs = caps.events(time.time() - 86400)
    rows = []
    for name in sorted(meta):
        hid, h = keyhost.host_of_key(name)
        if h:
            mode = h.get("mode")
            where = {"own": "own host %s" % h.get("name"), "managed": "LogicPacks managed host",
                     "cloudflare": "your Cloudflare Worker %s" % h.get("name")}.get(mode, mode)
            online = keyhost.reachable(h) if pull else None
            offline_ok = True
        else:
            mode, where = "laptop", "this machine (lp host up)"
            online = bool(laptop.get("url"))
            offline_ok = False
        now = util.now()
        g = [{"grantee": x["grantee"], "until": x["exp"], "id": gid} for gid, x in grants.items()
             if x.get("key") == name and not x.get("revoked") and x.get("exp", 0) > now]
        rows.append({"key": name, "served_from": mode, "where": where, "host_id": hid, "url": h.get("url") if h else laptop.get("url"),
                     "online": online, "works_when_laptop_off": offline_ok, "guests": g,
                     "caps": capst.get(name, {}).get("rules", []), "cap_hits_24h": [e for e in evs if e.get("key") == name]})
    return rows


def cmd_status(a):
    rows = key_rows(pull=not a.no_pull)
    if a.json:
        print(json.dumps({"keys": rows}, indent=2))
        return 0
    if not rows:
        _p("no keys yet (lp key add NAME)")
        return 0
    for r in rows:
        on = {True: "online", False: "OFFLINE", None: "?"}[r["online"]]
        _p("%-26s %-34s %-8s %s", r["key"], r["where"], on,
           "keeps working when this laptop is off" if r["works_when_laptop_off"] else "needs this machine on for guests")
        for g in r["guests"]:
            _p("    guest %-16s until %s", g["grantee"], time.strftime("%Y-%m-%d %H:%M", time.localtime(g["until"])))
        for c in r["caps"]:
            lim = []
            if c.get("requests") is not None:
                lim.append("%d/%d requests" % (c["used_requests"], c["requests"]))
            if c.get("usd") is not None:
                lim.append("$%.2f/$%.2f" % (c["used_usd"], c["usd"]))
            _p("    cap %-18s %s per %s", c["who"], ", ".join(lim), c["period"])
        for e in r["cap_hits_24h"][-3:]:
            _p("    CAP HIT %s %s (%s)", time.strftime("%H:%M", time.localtime(e["ts"])), e["rule"], e["who"])
    return 0


# ------------------------------------------------------------------ host
def _one_host(ref, modes=("own",)):
    from . import keyhost
    if ref:
        return keyhost.find_host(ref)
    hs = [(hid, h) for hid, h in keyhost.my_hosts().items() if h.get("mode") in modes]
    if len(hs) == 1:
        return hs[0]
    if not hs:
        raise LpError("no key host yet: lp keys host install user@host")
    raise LpError("several hosts: say which with --host (%s)" % ", ".join(h.get("name") for _, h in hs))


def cmd_host(a):
    from . import keyhost
    c = a.hcmd
    if c == "install":
        keys = [k.strip() for k in (a.keys or "").split(",") if k.strip()]
        hid, h, how, pushed = keyhost.install_over_ssh(a.target, name=a.name, keys=keys, url=a.url, port=a.port,
                                                       relay_port=a.relay_port)
        _p("key host %s ready at %s (%s)", h["name"], h["url"], how)
        _p("serving: %s", ", ".join(pushed.get("keys") or []) or "no keys yet (lp keys host on KEY)")
        _p("guests now reach these keys through the host, also when this machine is off. Check: lp keys status")
        return 0
    if c == "init":
        reg = a.registry or util.registry_url()
        info = keyhost.host_init(a.owner, [p for p in a.owner_pubs.split(",") if p], reg, name=a.name,
                                 registry_pub=a.registry_pub, mode=a.mode, x_pub=a.x_pub, sealer_socket=a.sealer_socket)
        if a.json:
            print(json.dumps(info))
        else:
            _p("this machine is a key host for @%s (host %s). Run: lp keys host serve [--url https://...]\n"
               "then on your laptop: lp keys host add <its URL>", info["owner"], info["host_id"])
        return 0
    if c == "serve":
        keyhost.serve_forever(url=a.url)
        return 0
    if c == "add":
        hid, h = keyhost.add_host(a.url, name=a.name, fixed_url=True)
        _p("paired key host %s (%s). Its sealing key: %s...  Move keys: lp keys host on KEY --host %s",
           h["name"], hid, h["x_pub"][:16], h["name"])
        return 0
    if c == "ls":
        hs = keyhost.my_hosts()
        if not hs:
            _p("no key hosts (lp keys host install user@host, or lp keys managed on KEY)")
        for hid, h in hs.items():
            _p("%-18s %-10s %-48s keys=%s", h.get("name"), h.get("mode"), h.get("url") or "-", ",".join(h.get("keys") or []) or "-")
        return 0
    if c == "on":
        hid, h = _one_host(a.host, modes=("own",))
        out = keyhost.set_keys(hid, a.keys, on=True)
        _p("%s now served from %s (sealed on this machine; the host stores ciphertext only)", ", ".join(a.keys), h["name"])
        return 0 if out.get("ok", True) else 1
    if c == "off":
        return _keys_off(a.keys)
    if c == "sync":
        for hid, r in keyhost.sync_all(quiet=True).items():
            _p("%s: %s", keyhost.my_hosts()[hid].get("name"), "error: %s" % r["error"] if r.get("error") else
               "keys=%s grants=%s" % (",".join(r.get("keys") or []) or "-", r.get("grants")))
        return 0
    if c == "status":
        hid, h = _one_host(a.host, modes=("own", "managed", "cloudflare"))
        if h.get("mode") == "cloudflare":
            from . import keyhost_cf
            out = keyhost_cf.status(hid, h)
        else:
            out = keyhost._signed("GET", h["url"].rstrip("/") + "/v1/host/status")
        print(json.dumps(out, indent=2) if a.json or True else out)
        return 0
    if c == "log":
        todo = [_one_host(a.host, modes=("own", "managed", "cloudflare"))] if a.host else list(keyhost.my_hosts().items())
        for hid, h in todo:       # no name: every host
            try:
                r = keyhost.pull_logs(hid, h)
            except LpError as e:
                _p("%s: %s", h.get("name"), e)
                continue
            _p("pulled %d call(s) and %d cap event(s) from %s into your call log", r["calls"], r["cap_events"], h.get("name"))
        return 0
    if c == "remove":
        hid, h = keyhost.find_host(a.host)
        r = keyhost.remove_host(hid)
        _p("host %s forgotten; %s", h.get("name"), "ciphertext deleted there: %s" % ", ".join(r.get("deleted") or []) if r and not r.get("error")
           else "could not reach it to delete (%s): delete %s on it by hand" % ((r or {}).get("error"), h.get("home") or "~/.logicpacks-host"))
        return 0
    if c == "cloudflare":
        from . import keyhost_cf
        return keyhost_cf.cmd(a)
    build().parse_args(["host", "--help"])
    return 2


def _keys_off(names):
    from . import keyhost
    by = {}
    for n in names:
        hid, h = keyhost.host_of_key(n)
        if not hid:
            _p("%s is not on any host (already self-hosted)", n)
            continue
        by.setdefault(hid, []).append(n)
    rc = 0
    for hid, ns in by.items():
        h = keyhost.my_hosts()[hid]
        if h.get("mode") == "managed" and not (set(h.get("keys") or []) - set(ns)):
            try:
                keyhost.pull_logs(hid, h)       # keep the call log: it is deleted on our side next
            except LpError:
                pass
        try:
            out = keyhost.set_keys(hid, ns, on=False)
            gone = set(out.get("deleted") or [])
            for n in ns:
                _p("%s: back to self-hosted (this machine). Ciphertext on %s: %s", n, h.get("name"),
                   "deleted" if n in gone or n not in (out.get("keys") or []) else "STILL THERE")
        except LpError as e:
            rc = 1
            _p("%s: NOT confirmed deleted on %s (%s). Guests no longer get routed there; run lp keys host off %s again",
               ",".join(ns), h.get("name"), e, " ".join(ns))
            continue
        h = keyhost.my_hosts().get(hid) or {}
        if h.get("mode") == "managed" and not h.get("keys"):
            try:        # no key left on managed: delete everything of ours there (call log, counters, grants), not just ciphertext
                keyhost._signed("POST", h["url"].rstrip("/") + "/v1/managed/leave", {})
                keyhost.remove_host(hid)
                _p("no keys left on managed: your data there is deleted (call log pulled first, see lp calls)")
            except LpError as e:
                _p("managed: could not delete the rest of your data there yet (%s); run lp keys managed off again", e)
    return rc


# ------------------------------------------------------------------ managed
def cmd_managed(a):
    from . import keyhost, managed
    if a.mcmd == "on":
        if not a.yes and sys.stdin.isatty():
            print("Managed: %s will be sealed on this machine and stored on LogicPacks' managed host as ciphertext only.\n"
                  "It is decrypted in memory, per call, while a guest uses it; our operators could in principle read it from a "
                  "running server's memory. Details: https://logicpacks.io/managed\nType yes to go on: " % ", ".join(a.keys), end="")
            if input().strip().lower() not in ("y", "yes"):
                _p("nothing changed")
                return 1
        hid, h = managed.enroll()
        keyhost.set_keys(hid, a.keys, on=True)
        _p("%s: managed (ciphertext on %s). Guests keep working when this machine is off. Off again: lp keys managed off %s",
           ", ".join(a.keys), h["url"], " ".join(a.keys))
        return 0
    if a.mcmd == "off":
        return _keys_off(a.keys)
    if a.mcmd == "status":
        rows = [r for r in key_rows(pull=True) if r["served_from"] == "managed"]
        hs = [h for h in keyhost.my_hosts().values() if h.get("mode") == "managed"]
        out = {"managed_keys": [r["key"] for r in rows], "host": hs[0]["url"] if hs else None,
               "reachable": keyhost.reachable(hs[0]) if hs else None, "keys": rows}
        if getattr(a, "json", False):
            print(json.dumps(out, indent=2))
        else:
            if not rows:
                _p("no managed keys. Every key is self-hosted (this machine) or on your own host.")
            for r in rows:
                _p("%-26s managed  %s  guests=%d", r["key"], "online" if r["online"] else "OFFLINE", len(r["guests"]))
        return 0
    if a.mcmd == "log":
        hosts = [(hid, h) for hid, h in keyhost.my_hosts().items() if h.get("mode") == "managed"]
        if not hosts:          # it printed nothing (r2-keys-keys-empty-output)
            _p("no managed keys, so there is no managed call log (lp keys managed on KEY). Your own calls: lp calls")
        for hid, h in hosts:
            r = keyhost.pull_logs(hid, h)
            _p("pulled %d managed call(s), %d cap event(s) into your call log", r["calls"], r["cap_events"])
        return 0
    build().parse_args(["managed", "--help"])
    return 2


# ------------------------------------------------------------------ caps
def cmd_cap(a):
    import os
    from . import caps, keyhost, vault
    say = (lambda *x: None) if a.json else _p
    by = "agent:%s" % os.environ["LP_AGENT"] if os.environ.get("LP_AGENT") else "user"
    if a.key not in vault.Vault().meta():
        raise LpError("no key %s in your vault" % a.key)
    if a.price_per_call is not None or a.notify is not None:
        caps.set_options(a.key, price_per_call=a.price_per_call, notify=a.notify)
    period = "month" if a.month else "day"
    if a.rm:
        doc, n = caps.remove_rule(a.key, a.who, period if (a.month or a.who) else None)
        say("removed %d cap(s) on %s", n, a.key)
    elif a.say or a.usd is not None or a.requests is not None:
        if a.say:
            r = caps.parse_phrase(a.say)
            who, usd, req, period = r["who"], r["usd"], r["requests"], r["period"]
        else:
            who, usd, req = a.who or "*", a.usd, a.requests
        doc = caps.set_rule(a.key, who, period, requests=req, usd=usd, created_by=by)
        r = [x for x in doc["rules"] if x["who"] == caps.norm_who(who) and x["period"] == period][0]
        say("cap on %s for %s: %s per %s (UTC). Hard stop; the caller gets a 'do not retry, ask the owner' error and you get notified.",
           a.key, {"*": "each caller", "total": "all callers together", "self": "your own runs"}.get(r["who"], r["who"]),
           ", ".join(x for x in ["%d requests" % r["requests"] if r.get("requests") is not None else "",
                                  "$%.2f" % r["usd"] if r.get("usd") is not None else ""] if x), period)
    hid, h = keyhost.host_of_key(a.key)
    if hid:
        try:
            keyhost.push(hid, h)
            say("pushed to %s: the same cap applies there", h.get("name"))
        except LpError as e:
            say("NOT yet on %s (%s): run lp keys host sync", h.get("name"), e)
    try:
        from . import keyd
        keyd.control("/_lp/reload", {})
    except Exception:
        pass
    if a.json:
        print(json.dumps(caps.status(a.key), indent=2))
    return 0


def cmd_caps(a):
    from . import caps
    st = caps.status(a.key)
    if a.json:
        print(json.dumps(st, indent=2))
        return 0
    if not st:
        _p("no caps (lp keys cap KEY @who --usd 5 | --requests 100 [--month])")
    for c in st:
        _p("%s%s", c["key"], "" if c["signed"] else "  (SIGNATURE BAD: every call refused until you re-save a cap)")
        for r in c["rules"]:
            _p("  %-18s %-6s %s%s", r["who"], r["period"],
               "%d/%d req " % (r["used_requests"], r["requests"]) if r.get("requests") is not None else "",
               "$%.4f/$%.2f" % (r["used_usd"], r["usd"]) if r.get("usd") is not None else "")
    return 0


# ------------------------------------------------------------------ MCP tools (the owner's agent)
def _s(props, req=()):
    return {"type": "object", "properties": props, "required": list(req), "additionalProperties": False}


KEYHOST_TOOLS = [
    {"name": "key_status", "annotations": {"readOnlyHint": True, "title": "Key hosting and caps"},
     "description": "For each of the user's keys: where guests' calls are served from (this machine, their own host, their "
                    "Cloudflare Worker, or LogicPacks managed), whether it works while the laptop is off, guests, caps with use "
                    "this period, and cap hits in the last 24 h. Names only, never values.", "inputSchema": _s({})},
    {"name": "set_cap", "annotations": {"readOnlyHint": False, "destructiveHint": False, "title": "Set a spend/quota cap"},
     "description": "Set a hard spend or request cap on one of the user's keys, in plain words, e.g. key OPENAI_API_KEY, "
                    "text 'cap Sara at $5 a day' or '200 calls a month for @dev' or 'everyone $1 a day'. Enforced on every "
                    "machine that serves the key. Use remove=true with text naming who (e.g. '@sara') to lift it.",
     "inputSchema": _s({"key": {"type": "string"}, "text": {"type": "string"}, "remove": {"type": "boolean"}}, ["key", "text"])},
]


def mcp_handlers(_json):
    def set_cap(a):
        if a.get("remove"):
            from . import caps
            return _json(["keys", "cap", a["key"], caps.norm_who(a["text"].split()[-1]), "--rm"])
        return _json(["keys", "cap", a["key"], "--say", a["text"]])
    return {"key_status": lambda a: _json(["keys", "status"]), "set_cap": set_cap}
