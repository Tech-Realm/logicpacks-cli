"""`lpc doctor [--json] [--fetch]`: what lpc can use on this computer. Keys are reported present/absent, never shown.
--fetch first downloads the native parts this lpc pins (BIN_VERSION), sha256-checked: installers and the brew caveat use it."""
import json
import os
import shutil
import socket
import sys

from . import api, binaries, out, paths, registry

PROVIDER_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "VAST_API_KEY", "CLOUDFLARE_API_TOKEN", "GITHUB_TOKEN", "LOGICPACKS_API_KEY")
TOOLS = ("wrangler", "gh", "cloudflared", "git", "uv", "node")
LOCAL_AI = (("ollama", 11434), ("lm studio", 1234))


def _vault_names():
    try:
        with open(os.path.join(paths.home(), "keys.json"), "rb") as f:
            m = json.loads(f.read() or b"{}")
        return set(m) if isinstance(m, dict) else set()
    except (OSError, ValueError):
        return set()


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.15):
            return True
    except OSError:
        return False


def checks():
    rows = []      # (group, name, ok, detail)
    o, a = binaries.os_arch()
    rows.append(("system", "platform", True, "%s-%s, python %d.%d" % (o, a, *sys.version_info[:2])))
    for n in ("lpws", "m70", "cloudflared"):
        ok, d = binaries.verify_cached(n)
        if not ok and n == "cloudflared" and shutil.which("cloudflared"):
            ok, d = True, "on PATH: " + shutil.which("cloudflared")
        rows.append(("binaries", n, ok, d if ok else d + (" (lpc fetches it on first use)" if d == "not installed" else "")))
    rows.append(("binaries", "version", True, binaries.version() + (" (LPC_BIN_DIR)" if os.environ.get("LPC_BIN_DIR") else "")))
    vault = _vault_names()
    for k in PROVIDER_KEYS:
        where = "env" if os.environ.get(k) else "vault" if k in vault else ""
        rows.append(("keys", k, bool(where), ("set (%s)" % where) if where else "not set"))
    for t in TOOLS:
        p = shutil.which(t)
        rows.append(("tools", t, bool(p), p or "not found"))
    for n, port in LOCAL_AI:
        rows.append(("local ai", n, _port_open(port), "127.0.0.1:%d" % port))
    try:
        port = registry.free_port()
        rows.append(("ports", "127.0.0.1", True, "can listen (e.g. %d)" % port))
    except OSError as e:
        rows.append(("ports", "127.0.0.1", False, "cannot listen: %s" % e))
    for e in registry.entries():
        ok = registry.healthy(e)
        rows.append(("servers", "%s %s" % (e.get("kind"), e.get("folder")), ok,
                     "pid %s port %s%s" % (e.get("pid"), e.get("port"), "" if ok else " (not answering; lpc stop cleans it)")))
    s = api.state(wait=True)
    rows.append(("logicpacks", "api", bool(s["api"]), "%s %s" % (s["base"], "answers: credits on" if s["api"] else
                                                                  "not answering: own keys and local models only")))
    rows.append(("logicpacks", "signed in", s["signed_in"], "yes" if s["signed_in"] else "no (lpc login)"))
    return rows


def run(argv):
    bad = [a for a in argv if a not in ("--json", "--fetch")]
    if bad:
        raise out.Fail("usage", "unknown option %s" % out.shown_arg(bad[0]), hint="lpc doctor [--json] [--fetch]")
    if "--fetch" in argv:
        try:
            binaries.update(ver=binaries.BIN_VERSION)
        except binaries.BinError as e:
            raise out.Fail("network", str(e), hint="lpc tries again on first run")
    rows = checks()
    if "--json" in argv or out.json_mode():
        res = {"checks": [{"group": g, "name": n, "ok": ok, "detail": d} for g, n, ok, d in rows]}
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
