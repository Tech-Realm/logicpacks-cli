"""`lpc doctor [--json] [--timeout S] [--fetch]`: what lpc can use on this computer. Keys are reported present/absent, never shown.
--fetch first downloads the native parts this lpc pins (BIN_VERSION), sha256-checked: installers and the brew caveat use it.
Network checks (names, github.com, the LogicPacks API, local AI ports) run in parallel under one budget (lp/lpc/netprobe.py,
1.5 s default): offline, doctor still answers in about that time and says `dns: slow` or `dns: offline`."""
import json
import os
import shutil
import sys
import time
from urllib.parse import urlsplit

from . import api, binaries, netprobe, out, paths, registry

PROVIDER_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "VAST_API_KEY", "CLOUDFLARE_API_TOKEN", "GITHUB_TOKEN", "LOGICPACKS_API_KEY")
# How to add each key when it is missing (the provider names are lpc keys providers).
ADD_HINT = {"OPENAI_API_KEY": "lpc keys add openai", "ANTHROPIC_API_KEY": "lpc keys add anthropic",
            "OPENROUTER_API_KEY": "lpc keys add openrouter", "GEMINI_API_KEY": "lpc keys add google",
            "GOOGLE_API_KEY": "lpc keys add google", "VAST_API_KEY": "lpc keys add vast",
            "CLOUDFLARE_API_TOKEN": "lpc connect cloudflare", "GITHUB_TOKEN": "lpc connect github", "LOGICPACKS_API_KEY": "lpc login"}
TOOLS = ("wrangler", "gh", "cloudflared", "git", "uv", "node")
LOCAL_AI = (("ollama", 11434), ("lm studio", 1234))


def _vault_names():
    try:
        with open(os.path.join(paths.home(), "keys.json"), "rb") as f:
            m = json.loads(f.read() or b"{}")
        return set(m) if isinstance(m, dict) else set()
    except (OSError, ValueError):
        return set()


NET_HOST = "github.com"      # where lpc's binaries come from: stands in for "the internet" too


def _api_host():
    try:
        return urlsplit(api.base()).hostname or ""
    except ValueError:
        return ""


def _dns_row(d, budget):
    names = ", ".join(d["hosts"]) or "-"
    if d["state"] == "ok":
        return ("network", "dns", True, "ok: %s (%d ms)" % (names, d["ms"]))
    if d["state"] == "offline":
        why = next((h["detail"] for h in d["hosts"].values() if h["detail"]), "")
        return ("network", "dns", False, "offline: cannot resolve %s%s (no network or no DNS server)" %
                (names, " - " + why if why else ""))
    return ("network", "dns", False, "slow: no answer for %s in %.1f s (offline, or DNS is slow; lpc doctor --timeout S)" %
            (names, budget))


def checks(budget=None, info=None):
    """The rows; `info` (a dict) gets the network summary for --json: {"dns": state, "budget_s", "ms"}."""
    budget = netprobe.BUDGET if budget is None else budget
    t0 = time.monotonic()
    deadline = t0 + budget
    # start every network check now, in parallel; the local checks below run while they go
    hosts = [h for h in dict.fromkeys([_api_host(), NET_HOST]) if h]
    for h in hosts:
        netprobe.start_resolve(h)
    net = netprobe.start_tcp(NET_HOST, 443, timeout=budget)
    local = [(n, port, netprobe.start_tcp("127.0.0.1", port, timeout=0.15)) for n, port in LOCAL_AI]
    api_box = {}

    def _api():
        api_box["s"] = api.state(wait=True)
        return api_box["s"]
    import threading
    api_t = threading.Thread(target=_api, name="lpc-net-api", daemon=True)
    api_t.start()

    rows = []      # (group, name, ok, detail)
    o, a = binaries.os_arch()
    rows.append(("system", "platform", True, "%s-%s, python %d.%d" % (o, a, *sys.version_info[:2])))
    for n in ("lpws", "m70", "cloudflared"):
        ok, d = binaries.verify_cached(n)
        if not ok and n == "cloudflared" and shutil.which("cloudflared"):
            ok, d = True, "on PATH: " + shutil.which("cloudflared")
        rows.append(("binaries", n, ok, d if ok else d + (" (lpc fetches it on first use)" if d == "not installed" else "")))
    rows.append(("binaries", "version", True, binaries.version() + (" (LPC_BIN_DIR)" if os.environ.get("LPC_BIN_DIR") else
                                                             " (baked: LPC_BIN_BAKED)" if os.environ.get("LPC_BIN_BAKED") else "")))
    vault = _vault_names()
    for k in PROVIDER_KEYS:
        where = "env" if os.environ.get(k) else "vault" if k in vault else ""
        rows.append(("keys", k, bool(where), ("set (%s)" % where) if where else
                     "not set" + (" (%s)" % ADD_HINT[k] if k in ADD_HINT else "")))
    for t in TOOLS:
        p = shutil.which(t)
        rows.append(("tools", t, bool(p), p or "not found"))
    for n, port, j in local:
        rows.append(("local ai", n, j.wait(max(deadline, time.monotonic() + 0.3))[1], "127.0.0.1:%d" % port))
    try:
        port = registry.free_port()
        rows.append(("ports", "127.0.0.1", True, "can listen (e.g. %d)" % port))
    except OSError as e:
        rows.append(("ports", "127.0.0.1", False, "cannot listen: %s" % e))
    for e in registry.entries():
        ok = registry.healthy(e)
        rows.append(("servers", "%s %s" % (e.get("kind"), e.get("folder")), ok,
                     "pid %s port %s%s" % (e.get("pid"), e.get("port"), "" if ok else " (not answering; lpc stop cleans it)")))
    d = netprobe.dns(hosts, deadline=deadline)
    rows.append(_dns_row(d, budget))
    done, ok, detail, ms = net.wait(deadline)
    rows.append(("network", "%s:443" % NET_HOST, ok, ("connects (%d ms)" % ms) if ok else
                 detail if done else "no answer in %.1f s" % budget))
    api_t.join(max(0.0, deadline - time.monotonic()))
    s = api_box.get("s")
    if s is None:        # still waiting on the network: report it down without waiting more
        s = {"api": None, "signed_in": api.signed_in(), "base": api.base()}
        api_txt = "not answering (no answer in %.1f s): own keys and local models only" % budget
    else:
        api_txt = "answers: credits on" if s["api"] else "not answering: own keys and local models only"
    rows.append(("logicpacks", "api", bool(s["api"]), "%s %s" % (s["base"], api_txt)))
    rows.append(("logicpacks", "signed in", s["signed_in"], "yes" if s["signed_in"] else "no (lpc login)"))
    if info is not None:
        info.update(dns=d["state"], budget_s=budget, ms=int((time.monotonic() - t0) * 1000))
    return rows


def _args(argv):
    """(json, budget, fetch) from argv; out.Fail(usage) on anything else."""
    js, budget, fetch, i = False, None, False, 0
    while i < len(argv):
        a = argv[i]
        v = None
        if a == "--json":
            js = True
        elif a == "--fetch":
            fetch = True
        elif a == "--timeout" or a.startswith("--timeout="):
            if "=" in a:
                v = a.split("=", 1)[1]
            elif i + 1 < len(argv):
                i += 1
                v = argv[i]
            try:
                budget = netprobe.parse_budget(v)
            except (TypeError, ValueError):
                raise out.Fail("usage", "--timeout wants seconds, a number above 0 and at most %d" % netprobe.MAX_BUDGET,
                               hint="lpc doctor --timeout 3")
        else:
            raise out.Fail("usage", "unknown option %s" % out.shown_arg(a), hint="lpc doctor [--json] [--timeout S] [--fetch]")
        i += 1
    return js, budget, fetch


def run(argv):
    js, budget, fetch = _args(argv)
    if fetch:
        try:
            binaries.update(ver=binaries.BIN_VERSION)
        except binaries.BinError as e:
            raise out.Fail("network", str(e), hint="lpc tries again on first run")
    info = {}
    rows = checks(budget, info)
    if js or out.json_mode():
        res = {"checks": [{"group": g, "name": n, "ok": ok, "detail": d} for g, n, ok, d in rows], "network": info}
        if out.json_mode():
            out.emit(res)
        else:
            print(json.dumps(dict(res, ok=True)))
        return 0
    last = None
    for g, n, ok, d in rows:
        if g != last:
            print(g)
            last = g
        print("  %s %-22s %s" % ("ok" if ok else "--", n, d))
    return 0
