"""`lp host up|down|status`: expose keyd's relay listener to teammates through a Cloudflare tunnel."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

from . import keyd, util
from .util import LpError

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def _health(url, timeout=5):
    try:
        from . import httpio
        u = urllib.parse.urlparse(url)
        st, _, _, b = httpio.upstream("GET", u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                      "/v1/health", [("User-Agent", "lp/1.0")], b"", timeout=timeout)
        return st == 200 and json.loads(b.decode()).get("ok")
    except Exception:
        return False


def start_quick_tunnel(relay_port, wait=60):
    cf = shutil.which("cloudflared")
    if not cf:
        raise LpError("cloudflared not found (mac: brew install cloudflared; windows: winget install Cloudflare.cloudflared)")
    logp = util.path("tunnel.log")
    log = open(logp, "wb")
    kw = {"start_new_session": True} if not util.IS_WIN else {"creationflags": 0x00000008 | 0x00000200}
    p = subprocess.Popen([cf, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:%d" % relay_port],
                         stdout=log, stderr=log, stdin=subprocess.DEVNULL, **kw)
    log.close()   # the child has its own handle; ours would keep the log locked on Windows
    t0 = time.time()
    url = None
    while time.time() - t0 < wait:
        with open(logp, "rb") as f:
            m = URL_RE.search(f.read().decode("utf-8", "replace"))
        if m:
            url = m.group(0)
            break
        if p.poll() is not None:
            raise LpError("cloudflared exited; see %s" % logp)
        time.sleep(0.5)
    if not url:
        p.terminate()
        raise LpError("no tunnel URL from cloudflared within %ds" % wait)
    # The hostname's DNS record exists only once the connector is registered; looking it up earlier gets a
    # negative answer that the OS resolver caches, so wait for registration before anyone resolves it.
    while time.time() - t0 < wait:
        with open(logp, "rb") as f:
            if b"Registered tunnel connection" in f.read():
                break
        time.sleep(0.5)
    time.sleep(3)
    return p.pid, url


def start_named_tunnel(token_file):
    cf = shutil.which("cloudflared")
    if not cf:
        raise LpError("cloudflared not found")
    with open(token_file, encoding="utf-8") as f:
        tok = f.read().strip()
    env = dict(os.environ, TUNNEL_TOKEN=tok)  # token via env, never argv
    log = open(util.path("tunnel.log"), "wb")
    kw = {"start_new_session": True} if not util.IS_WIN else {"creationflags": 0x00000008 | 0x00000200}
    p = subprocess.Popen([cf, "tunnel", "--no-autoupdate", "run"], env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL, **kw)
    log.close()
    return p.pid


def _kill(pid):
    try:
        if util.IS_WIN:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def host_up(url=None, named=None, wait_health=90, say=None):
    say = say or (lambda t: None)
    say("starting the key host (keyd, then a tunnel; this can take half a minute) ...")
    info = keyd.ensure_running()
    pid = None
    if named:
        if not url:
            raise LpError("--named needs --url https://<host>.keys.logicpacks.io (the tunnel's public hostname)")
        pid = start_named_tunnel(named)
    elif not url:
        pid, url = start_quick_tunnel(info["relay_port"])
    util.save_json(util.path("host.json"), {"pid": pid, "url": url, "relay_port": info["relay_port"], "started": util.now()})
    say("tunnel at %s; waiting for it to answer ..." % url)
    t0 = time.time()
    while not _health(url) and time.time() - t0 < wait_health:
        time.sleep(1)
    ok = _health(url)
    from . import client
    if client.have_identity():
        client.Registry().put("/v1/hosts", {"url": url})
    return url, ok


def host_down():
    h = util.load_json(util.path("host.json")) or {}
    if h.get("pid"):
        _kill(h["pid"])
    try:
        os.remove(util.path("host.json"))
    except OSError:
        pass
    try:
        from . import client
        if client.have_identity():
            client.Registry().put("/v1/hosts", {"url": ""})
    except LpError:
        pass
    return h


def cmd_host(a):
    if a.action == "up":
        url, ok = host_up(a.url, a.named, say=lambda t: print("lp: " + t, file=sys.stderr, flush=True))
        print("key host %s at %s (relay only: tickets + grants checked; keep this machine on)" % ("up" if ok else "starting", url))
        return 0
    if a.action == "down":
        h = host_down()
        print("key host down%s" % (" (%s)" % h.get("url") if h.get("url") else ""))
        return 0
    h = util.load_json(util.path("host.json")) or {}
    if not h:
        print("no key host (lp host up)")
        return 1
    print("%s %s" % (h.get("url"), "reachable" if _health(h["url"]) else "NOT reachable"))
    return 0
