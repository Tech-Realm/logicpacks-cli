"""A stand-in for cloudflared as `lpc share` runs it (lp/lpc/share.py start_cloudflared), for tests/lpc_e2e/test_e2e_share_named.py.

  fake_cloudflared.py tunnel --no-autoupdate --config EMPTY [run]

With TUNNEL_TOKEN (a named tunnel): hands the token to the test's fake Cloudflare (POST $FAKE_CF_CONTROL/_connect), which
accepts only a run token it minted for a tunnel that still exists, like the real edge. Without it: a quick tunnel, prints a
*.trycloudflare.com address. Either way it fetches TUNNEL_URL with the TUNNEL_HTTP_HOST_HEADER Host (what the real connector
forwards to), then prints "Registered tunnel connection" and runs until it is killed.
Writes what it was given to $FAKE_CLOUDFLARED_DIR/<pid>.json: argv, the URL, the Host header, and only a sha256 of the token.
FAKE_CLOUDFLARED_FAIL=1: exits 1 at once (cloudflared cannot connect).
"""
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request


def say(s):
    sys.stdout.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ") + s + "\n")
    sys.stdout.flush()


def main(argv):
    tok = os.environ.get("TUNNEL_TOKEN") or ""
    url, host = os.environ.get("TUNNEL_URL", ""), os.environ.get("TUNNEL_HTTP_HOST_HEADER", "")
    d = os.environ.get("FAKE_CLOUDFLARED_DIR")
    if d:
        with open(os.path.join(d, "%d.json" % os.getpid()), "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "url": url, "host": host, "named": bool(tok),
                       "token_sha256": hashlib.sha256(tok.encode()).hexdigest() if tok else None}, f)
    if argv[:1] != ["tunnel"]:
        say("ERR fake cloudflared: only `tunnel` is faked")
        return 2
    if os.environ.get("FAKE_CLOUDFLARED_FAIL"):
        say("ERR Failed to dial to the edge (fake: FAKE_CLOUDFLARED_FAIL)")
        return 1
    if tok:
        ctl = os.environ.get("FAKE_CF_CONTROL", "")
        req = urllib.request.Request(ctl + "/_connect", data=json.dumps({"token": tok}).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                tid = json.loads(r.read() or b"{}").get("tunnel")
        except (urllib.error.URLError, OSError, ValueError):
            tid = None
        if not tid:
            say("ERR Unauthorized: the tunnel token was refused")
            return 1
        say("INF Starting tunnel tunnelID=%s" % tid)
    else:
        say("INF Requesting new quick Tunnel on trycloudflare.com...")
        say("INF |  https://fake-e2e-%s.trycloudflare.com  |" % secrets.token_hex(4))
    try:
        req = urllib.request.Request(url + "/", headers={"Host": host})
        with urllib.request.urlopen(req, timeout=10) as r:
            say("INF origin answered %d" % r.status)
    except urllib.error.HTTPError as e:
        say("WRN origin answered %d" % e.code)
    except (urllib.error.URLError, OSError) as e:
        say("WRN origin unreachable: %s" % e)
    say("INF Registered tunnel connection connIndex=0 location=fake01 protocol=quic")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
