"""`lp machine desktop <id> on|off`: watch / take over a machine's screen in a browser.

on:  noVNC (x11vnc + websockify) on the machine at 127.0.0.1:6080 -> a per-machine Cloudflare tunnel (connector runs on
     the machine, its token only opens that one tunnel) -> https://desk-<id>.<zone> behind a Cloudflare Access app that
     allows only the given email(s).
off: deletes the Access app, DNS record and tunnel (also done by lp machine down).
The Cloudflare API token stays in the lp vault; this process sees only a placeholder and talks through keyd.
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request

from ..util import LpError
from . import core, store



def _zone():
    """your Cloudflare zone for desktop links: lp machine config desktop.zone / desktop.zone_id / desktop.account_id"""
    d = store.config().get("desktop") or {}
    if not (d.get("zone") and d.get("zone_id") and d.get("account_id")):
        raise LpError("lp machine desktop needs a Cloudflare zone you own: lp machine config desktop.zone example.com; "
                      "lp machine config desktop.zone_id <id>; lp machine config desktop.account_id <id>")
    return d["account_id"], d["zone_id"], d["zone"]
BASE = "https://api.cloudflare.com/client/v4"

DESKTOP_SH = r"""
set -e
. /opt/lp/lib.sh
have x11vnc && have websockify && [ -d /usr/share/novnc ] || apt_install xvfb x11vnc novnc websockify openbox xterm
export DISPLAY=:99
pgrep -x Xvfb >/dev/null || setsid -f Xvfb :99 -screen 0 1920x1080x24 +extension GLX >/tmp/xvfb.log 2>&1 </dev/null
sleep 2
pgrep -x openbox >/dev/null || setsid -f openbox >/dev/null 2>&1 </dev/null
pgrep -x x11vnc >/dev/null || x11vnc -display :99 -localhost -forever -shared -nopw -bg -o /tmp/x11vnc.log >/dev/null 2>&1
ss -ltn | grep -q '127.0.0.1:6080 ' || setsid -f websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 >/tmp/novnc.log 2>&1 </dev/null
if ! have cloudflared; then
  curl -fsSL -o /usr/local/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
  chmod +x /usr/local/bin/cloudflared
fi
echo desktop-ready
"""


class CF:
    def __init__(self, key_name=None):
        ACCOUNT, ZONE_ID, ZONE = _zone()
        from .. import keyd, runner, ca
        cands = [key_name] if key_name else (["CLOUDFLARE_API_TOKEN"] + ["CLOUDFLARE_API_TOKEN_%d" % i for i in range(2, 12)])
        phs = runner._available(cands)
        if not phs:
            raise LpError("no Cloudflare token in the vault (lp key add CLOUDFLARE_API_TOKEN --hosts api.cloudflare.com)")
        info = keyd.ensure_running()
        self.sess = keyd.control("/_lp/session", {"keys": sorted(phs), "pack": "compute/desktop"})["session"]
        proxy = "http://lp:%s@127.0.0.1:%d" % (self.sess, info["proxy_port"])
        self.op = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy}),
                                              urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca.ca_pem_path())))
        self.tok = None
        want = store.config().get("desktop_cf_key")
        order = [want] if want in phs else []
        order += [n for n in cands if n in phs and n not in order]
        for n in order:
            self.tok = phs[n]
            try:
                self.req("GET", "/accounts/%s/cfd_tunnel?per_page=1" % ACCOUNT)
                self.req("GET", "/zones/%s/dns_records?per_page=1" % ZONE_ID)
                self.req("GET", "/accounts/%s/access/apps?per_page=1" % ACCOUNT)
                self.key_name = n
                return
            except LpError:
                continue
        raise LpError("none of the vault's Cloudflare tokens can manage tunnels + DNS + Access for %s" % ZONE)

    def req(self, method, path, body=None):
        r = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Authorization": "Bearer " + self.tok, "Content-Type": "application/json"})
        try:
            with self.op.open(r, timeout=60) as resp:
                d = json.load(resp)
        except urllib.error.HTTPError as e:
            from .. import scan      # Cloudflare's text can echo the token: never shown
            raise LpError("cloudflare %s %s: %d %s" % (method, path.split("?")[0], e.code,
                                                       scan.redact(e.read()[:300].decode("utf-8", "replace"), [self.tok] if self.tok else [])))
        if not d.get("success", True):
            from .. import scan
            raise LpError("cloudflare %s: %s" % (path, scan.redact(d.get("errors"), [self.tok] if self.tok else [])))
        return d.get("result")

    def close(self):
        from .. import keyd
        try:
            keyd.control("/_lp/session", {"session": self.sess}, method="DELETE")
        except Exception:
            pass


def on(mid, emails):
    ACCOUNT, ZONE_ID, ZONE = _zone()
    rec = core.live(mid)
    from . import providers
    prov = providers.get(rec["provider"])
    if rec["provider"] not in ("vast", "proxmox", "sandbox"):
        raise LpError("desktop is for vast/proxmox/sandbox machines")
    if not emails:
        raise LpError("--email is required: who may open the desktop")
    if rec.get("desktop"):
        off(rec["id"], quiet=True)  # never leave an older tunnel/DNS/Access app behind
        rec = store.load(rec["id"])
    prov.run(rec, DESKTOP_SH, timeout=900)
    host = "desk-%s.%s" % (rec["id"], ZONE)
    cf = CF()
    try:
        t = cf.req("POST", "/accounts/%s/cfd_tunnel" % ACCOUNT, {"name": "lp-desk-%s" % rec["id"], "config_src": "cloudflare"})
        tid = t["id"]
        rec["desktop"] = {"tunnel": tid, "host": host}
        store.save(rec)
        cf.req("PUT", "/accounts/%s/cfd_tunnel/%s/configurations" % (ACCOUNT, tid),
               {"config": {"ingress": [{"hostname": host, "service": "http://127.0.0.1:6080"}, {"service": "http_status:404"}]}})
        d = cf.req("POST", "/zones/%s/dns_records" % ZONE_ID, {"type": "CNAME", "name": host, "content": "%s.cfargotunnel.com" % tid,
                                                               "proxied": True, "comment": "lp machine desktop %s" % rec["id"]})
        rec["desktop"]["dns"] = d["id"]
        store.save(rec)
        app = cf.req("POST", "/accounts/%s/access/apps" % ACCOUNT, {
            "name": "lp desktop %s" % rec["id"], "domain": host, "type": "self_hosted", "session_duration": "8h",
            "policies": [{"name": "allowed people", "decision": "allow", "include": [{"email": {"email": e}} for e in emails]}]})
        rec["desktop"]["access_app"] = app["id"]
        rec["desktop"]["emails"] = emails
        store.save(rec)
        token = cf.req("GET", "/accounts/%s/cfd_tunnel/%s/token" % (ACCOUNT, tid))
        # the connector token opens only this tunnel; it lives in a root-only file and dies with the tunnel at `off`/`down`
        prov.run(rec, "umask 077; cat > /run/lp/cf-desk.token; pkill -x cloudflared || true; "
                      "setsid -f cloudflared tunnel --no-autoupdate run --token-file /run/lp/cf-desk.token >/tmp/cloudflared.log 2>&1 </dev/null",
                 input=token if isinstance(token, str) else json.dumps(token))
    finally:
        cf.close()
    store.log_event({"event": "desktop-on", "id": rec["id"], "host": host, "emails": emails})
    print("https://%s/vnc.html  (Cloudflare Access: %s; live in ~1 min)" % (host, ", ".join(emails)))
    return 0


def off(mid, quiet=False):
    ACCOUNT, ZONE_ID, ZONE = _zone()
    rec = store.load(mid)
    d = rec.get("desktop")
    if not d:
        if not quiet:
            print("no desktop on %s" % mid)
        return 0
    cf = CF()
    try:
        if d.get("access_app"):
            try:
                cf.req("DELETE", "/accounts/%s/access/apps/%s" % (ACCOUNT, d["access_app"]))
            except LpError as e:
                sys.stderr.write("lp: %s\n" % e)
        if d.get("dns"):
            try:
                cf.req("DELETE", "/zones/%s/dns_records/%s" % (ZONE_ID, d["dns"]))
            except LpError as e:
                sys.stderr.write("lp: %s\n" % e)
        if d.get("tunnel"):
            try:
                cf.req("DELETE", "/accounts/%s/cfd_tunnel/%s/connections" % (ACCOUNT, d["tunnel"]))
            except LpError:
                pass
            cf.req("DELETE", "/accounts/%s/cfd_tunnel/%s?cascade=true" % (ACCOUNT, d["tunnel"]))
    finally:
        cf.close()
    rec.pop("desktop", None)
    store.save(rec)
    store.log_event({"event": "desktop-off", "id": rec["id"], "host": d.get("host")})
    if not quiet:
        print("desktop for %s removed (%s)" % (mid, d.get("host")))
    return 0


def cmd(a):
    if a.action == "off":
        return off(a.id)
    emails = [e.strip() for e in (a.email or "").split(",") if e.strip()]
    return on(a.id, emails)
