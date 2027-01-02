#!/usr/bin/env python3
"""A fake `cloudflared` for tests (put first on PATH by tests/fakes/bins.py fake_bins()).

  cloudflared --version | version            "cloudflared version 2026.12.2 (built ...)"
  cloudflared tunnel [--url U] [...]          quick tunnel: logs a https://<words>.trycloudflare.com URL in the boxed form real
                                              cloudflared prints, then "Registered tunnel connection", and really proxies HTTP from
                                              a local port to the target (U, $TUNNEL_URL, default http://localhost:8080) with the
                                              Host header from --http-host-header / $TUNNEL_HTTP_HOST_HEADER. bins.FakeBins.resolve()
                                              maps the public URL to that local port.
  cloudflared tunnel login                    writes a fake cert.pem (named tunnels need it)
  cloudflared tunnel create NAME              "Created tunnel NAME with id UUID" + a credentials file
  cloudflared tunnel list [--output json]     the tunnels made here
  cloudflared tunnel route dns NAME HOST      "Added CNAME HOST which will route to this tunnel tunnelID=UUID"
  cloudflared tunnel token NAME               a run token (base64 JSON {a,t,s}, like Cloudflare's)
  cloudflared tunnel delete NAME
  cloudflared tunnel run [NAME] [--token T]   named tunnel ($TUNNEL_TOKEN / --token / NAME); proxies like a quick tunnel when a
                                              target URL is given, for every hostname routed to the tunnel
Logs go to stderr like the real binary. Every call and every named-tunnel event is appended to $FAKE_BINS_DIR/log.jsonl;
the tunnels live in state.json["cloudflared"]. Scenario keys: cloudflared_cert, quick_tunnel_fail, tunnel_register_delay.
"""
import base64
import http.client
import json
import os
import random
import signal
import sys
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import _fakecommon as C


class _QuickServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without HTTPServer.server_bind's socket.getfqdn() reverse lookup, which took 15-35 s on the
    macOS CI runners (a fake that never got to print its ready line)."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


VERSION = "2026.12.2"
VALUE_FLAGS = ("--config", "--url", "--http-host-header", "--loglevel", "--logfile", "--token", "--protocol", "--metrics",
               "--origincert", "--cred-file", "--credentials-file", "--name", "--hostname", "--edge-ip-version", "--region",
               "--output", "-o", "--transport-loglevel", "--pidfile", "--token-file")
WORDS = ("amber", "basin", "cedar", "delta", "ember", "fjord", "grove", "harbor", "island", "jade", "kelp", "lagoon",
         "meadow", "nectar", "orchid", "prairie", "quartz", "ridge", "summit", "tundra", "umber", "valley", "willow", "zephyr")
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
       "host", "content-length"}


def tag(secret):
    """What the log/state keep of a secret value (the Host header secret): a short hash, never the value."""
    import hashlib
    return None if not secret else "sha256:" + hashlib.sha256(secret.encode()).hexdigest()[:12]


def ts():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def inf(msg, lvl="INF"):
    C.say("%s %s %s" % (ts(), lvl, msg), err=True)


def cf_home():
    d = os.path.join(C.fake_dir(), "cloudflared-home")
    os.makedirs(d, exist_ok=True)
    return d


def cert_path():
    return os.environ.get("TUNNEL_ORIGIN_CERT") or os.path.join(cf_home(), "cert.pem")


def has_cert():
    return os.path.isfile(cert_path()) or bool(C.scen("cloudflared_cert", True))


def make_token(tid, account="0123456789abcdef0123456789abcdef"):
    raw = json.dumps({"a": account, "t": tid, "s": base64.b64encode(("secret-" + tid).encode()).decode()})
    return base64.b64encode(raw.encode()).decode()


def token_tunnel_id(tok):
    try:
        return json.loads(base64.b64decode(tok + "=" * (-len(tok) % 4)).decode())["t"]
    except Exception:   # any token is accepted; one that is not Cloudflare's shape gets a stable made-up id
        import hashlib
        return "token-" + hashlib.sha256(tok.encode()).hexdigest()[:12]


def find_tunnel(st, ref):
    for t in st.get("cloudflared", {}).get("tunnels", {}).values():
        if ref in (t["id"], t["name"]):
            return t
    return None


# ------------------------------------------------------------------ the proxy (what makes a test able to fetch "through" it)
def proxy_server(target, host_header):
    u = urllib.parse.urlparse(target if "://" in target else "http://" + target)
    scheme, thost, tport = u.scheme or "http", u.hostname or "localhost", u.port or (443 if u.scheme == "https" else 80)

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
            hdrs["Host"] = host_header or ("%s:%d" % (thost, tport))
            hdrs["Cf-Connecting-Ip"] = self.client_address[0]
            hdrs["X-Forwarded-Proto"] = "https"
            hdrs["Cf-Ray"] = "%016x-FAKE" % random.getrandbits(64)
            conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
            try:
                c = conn_cls(thost, tport, timeout=30)
                c.request(self.command, self.path, body=body, headers=hdrs)
                r = c.getresponse()
                data = r.read()
                status, rh = r.status, r.getheaders()
                c.close()
            except OSError as e:
                data = ("fake cloudflared: origin %s unreachable: %s" % (target, e)).encode()
                status, rh = 502, [("Content-Type", "text/plain")]
            self.send_response(status)
            for k, v in rh:
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _do

    srv = _QuickServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    return srv


def serve(hosts, target, host_header, mode, tid=None):
    """Start the proxy, record it in state (live) for each public host, log Registered, serve until SIGTERM/SIGINT."""
    srv = proxy_server(target, host_header) if target else None
    local = "http://127.0.0.1:%d" % srv.server_address[1] if srv else None
    ident = C.proc_ident(C.my_pid())   # bins.FakeBins.stop_all signals this pid only while it still names this process

    def add(st):
        live = st.setdefault("cloudflared", {}).setdefault("live", {})
        for h in hosts:
            live[h] = {"proxy": local, "target": target, "host_header": tag(host_header), "pid": C.my_pid(), "mode": mode, "tunnel_id": tid}
        st.setdefault("pids", []).append(C.my_pid())
        st.setdefault("procs", {})[str(C.my_pid())] = {"ident": ident, "tool": "cloudflared"}
    C.update(add)
    return srv, local


def unserve(hosts):
    def rm(st):
        live = st.setdefault("cloudflared", {}).setdefault("live", {})
        for h in hosts:
            if live.get(h, {}).get("pid") == C.my_pid():
                del live[h]
        if C.my_pid() in st.get("pids", []):
            st["pids"].remove(C.my_pid())
        st.get("procs", {}).pop(str(C.my_pid()), None)
    C.update(rm)


def run_forever(srv, hosts):
    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, stop)
    try:
        if srv:
            srv.serve_forever(poll_interval=0.1)
        else:
            while True:
                time.sleep(0.2)
    except (SystemExit, KeyboardInterrupt):
        inf("Initiated graceful shutdown")
    finally:
        unserve(hosts)
        inf("Tunnel server stopped")
    return 0


def registered(delay):
    if delay:
        time.sleep(delay)
    inf("Registered tunnel connection connIndex=0 connection=%s event=0 ip=198.41.192.7 location=fra08 protocol=quic" % uuid.uuid4())


# ------------------------------------------------------------------ commands
def quick(argv):
    target = C.opt(argv, "--url") or os.environ.get("TUNNEL_URL") or "http://localhost:8080"
    hh = C.opt(argv, "--http-host-header") or os.environ.get("TUNNEL_HTTP_HOST_HEADER")
    inf("Thank you for trying Cloudflare Tunnel. Doing so, without a Cloudflare account, is a quick way to experiment and try it "
        "out. However, be aware that these account-less Tunnels have no uptime guarantee.")
    inf("Requesting new quick Tunnel on trycloudflare.com...")
    if C.scen("quick_tunnel_fail"):
        inf('Error unmarshaling QuickTunnel response: error code: 1015 error="invalid character \'e\' looking for beginning of '
            'value" status_code="429 Too Many Requests"', "ERR")
        inf("failed to request quick Tunnel: 429 Too Many Requests", "ERR")
        return 1
    host = "%s-%s-%s-%04x.trycloudflare.com" % (random.choice(WORDS), random.choice(WORDS), random.choice(WORDS), random.getrandbits(16))
    srv, local = serve([host], target, hh, "quick")
    C.log("cloudflared", FULL, event="quick_tunnel", url="https://" + host, target=target, host_header=tag(hh), proxy=local)
    box = "+%s+" % ("-" * 92)
    inf(box)
    inf("|  %-88s  |" % "Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):")
    inf("|  %-88s  |" % ("https://" + host))
    inf(box)
    inf("Version %s (Checksum fake)" % VERSION)
    inf("Starting metrics server on 127.0.0.1:20241/metrics")
    registered(float(C.scen("tunnel_register_delay", 0) or 0))
    return run_forever(srv, [host])


def need_cert():
    if not has_cert():
        inf("Cannot determine default origin certificate path. No file cert.pem in [~/.cloudflared ~/.cloudflare-warp "
            "~/cloudflare-warp /etc/cloudflared /usr/local/etc/cloudflared]. You need to specify the origin certificate path by "
            "specifying the origincert option in the configuration file, or set TUNNEL_ORIGIN_CERT environment variable", "ERR")
        sys.exit(1)


def tunnel(argv):
    pos = C.positional(argv, VALUE_FLAGS)
    sub = pos[0] if pos else None
    token = C.opt(argv, "--token") or os.environ.get("TUNNEL_TOKEN")
    if sub is None and token:
        sub = "run"
    if sub is None:
        return quick(argv)
    if sub == "login":
        with open(cert_path(), "w", encoding="utf-8") as f:
            f.write("-----BEGIN ARGO TUNNEL TOKEN-----\nfake\n-----END ARGO TUNNEL TOKEN-----\n")
        C.log("cloudflared", FULL, event="login")
        C.say("You have successfully logged in.\nIf you wish to copy your credentials to a server, they have been saved to:\n%s" % cert_path())
        return 0
    if sub == "create":
        need_cert()
        if len(pos) < 2:
            inf('"cloudflared tunnel create" requires exactly 1 argument, the name of tunnel to create.', "ERR")
            return 1
        name = pos[1]

        def mk(st):
            ts_ = st.setdefault("cloudflared", {}).setdefault("tunnels", {})
            if any(t["name"] == name for t in ts_.values()):
                return None
            tid = str(uuid.uuid4())
            ts_[tid] = {"id": tid, "name": name, "created_at": ts(), "routes": [], "deleted": False}
            return tid
        tid = C.update(mk)
        if not tid:
            C.log("cloudflared", FULL, event="create_failed", name=name)
            inf("failed to create tunnel: Create Tunnel API call failed: tunnel with name already exists", "ERR")
            return 1
        cred = C.opt(argv, "--cred-file", "--credentials-file") or os.path.join(cf_home(), tid + ".json")
        with open(cred, "w", encoding="utf-8") as f:
            json.dump({"AccountTag": "0123456789abcdef0123456789abcdef", "TunnelSecret": "ZmFrZQ==", "TunnelID": tid}, f)
        C.log("cloudflared", FULL, event="create", name=name, tunnel_id=tid, credentials_file=cred)
        C.say("Tunnel credentials written to %s. cloudflared chose this file based on where your origin certificate was found. "
              "Keep this file secret. To revoke these credentials, delete the tunnel.\n\nCreated tunnel %s with id %s" % (cred, name, tid))
        return 0
    if sub == "list":
        need_cert()
        ts_ = [t for t in C.load().get("cloudflared", {}).get("tunnels", {}).values() if not t.get("deleted")]
        C.log("cloudflared", FULL, event="list")
        if (C.opt(argv, "--output", "-o") or "") == "json":
            C.say(json.dumps([{"id": t["id"], "name": t["name"], "created_at": t["created_at"], "deleted_at": "0001-01-01T00:00:00Z",
                               "connections": []} for t in ts_]))
        else:
            C.say("You can obtain more detailed information for each tunnel with `cloudflared tunnel info <name/uuid>`")
            C.say("ID                                   NAME CREATED CONNECTIONS")
            for t in ts_:
                C.say("%s %s %s " % (t["id"], t["name"], t["created_at"]))
        return 0
    if sub == "route":
        need_cert()
        if len(pos) < 4 or pos[1] != "dns":
            inf("usage: cloudflared tunnel route dns <tunnel> <hostname>", "ERR")
            return 1
        ref, host = pos[2], pos[3].lower()
        overwrite = "--overwrite-dns" in argv or "-f" in argv

        def route(st):
            t = find_tunnel(st, ref)
            if not t or t.get("deleted"):
                return "missing", None
            dns = st["cloudflared"].setdefault("dns", {})
            if host in dns and dns[host] != t["id"] and not overwrite:
                return "exists", t["id"]
            dns[host] = t["id"]
            if host not in t["routes"]:
                t["routes"].append(host)
            return "ok", t["id"]
        res, tid = C.update(route)
        C.log("cloudflared", FULL, event="route_dns", tunnel=ref, hostname=host, result=res, tunnel_id=tid)
        if res == "missing":
            inf("%s is neither the ID nor the name of any of your tunnels" % ref, "ERR")
            return 1
        if res == "exists":
            inf("Failed to add route: code: 1003, reason: Failed to create record %s with err An A, AAAA, or CNAME record with that "
                "host already exists." % host, "ERR")
            return 1
        inf("Added CNAME %s which will route to this tunnel tunnelID=%s" % (host, tid))
        return 0
    if sub == "token":
        need_cert()
        t = find_tunnel(C.load(), pos[1] if len(pos) > 1 else "")
        C.log("cloudflared", FULL, event="token", tunnel=pos[1:2])
        if not t:
            inf("tunnel not found", "ERR")
            return 1
        C.say(make_token(t["id"]))
        return 0
    if sub == "delete":
        need_cert()
        ref = pos[1] if len(pos) > 1 else ""

        def rm(st):
            t = find_tunnel(st, ref)
            if not t:
                return None
            t["deleted"] = True
            for h in list(st["cloudflared"].get("dns", {})):
                if st["cloudflared"]["dns"][h] == t["id"]:
                    del st["cloudflared"]["dns"][h]
            return t["id"]
        tid = C.update(rm)
        C.log("cloudflared", FULL, event="delete", tunnel=ref, tunnel_id=tid)
        if not tid:
            inf("%s is neither the ID nor the name of any of your tunnels" % ref, "ERR")
            return 1
        inf("Deleted tunnel %s" % ref)
        return 0
    if sub == "run":
        ref = pos[1] if len(pos) > 1 else None
        st = C.load()
        if token:
            tid = token_tunnel_id(token)
        elif ref:
            need_cert()
            t = find_tunnel(st, ref)
            if not t or t.get("deleted"):
                inf("%s is neither the ID nor the name of any of your tunnels" % ref, "ERR")
                return 1
            tid = t["id"]
        else:
            inf('"cloudflared tunnel run" requires the ID or name of the tunnel to run as the last command line argument or in '
                'the configuration file.', "ERR")
            return 1
        target = C.opt(argv, "--url") or os.environ.get("TUNNEL_URL")
        hh = C.opt(argv, "--http-host-header") or os.environ.get("TUNNEL_HTTP_HOST_HEADER")
        t = find_tunnel(st, tid) or {}
        hosts = list(t.get("routes") or []) + ["%s.cfargotunnel.com" % tid]
        srv, local = serve(hosts, target, hh, "named", tid)
        C.log("cloudflared", FULL, event="run", tunnel_id=tid, via="token" if token else "name",
              token_from="argv" if C.opt(argv, "--token") else ("env" if token else None), target=target, host_header=tag(hh),
              hostnames=hosts, proxy=local)
        inf("Starting tunnel tunnelID=%s" % tid)
        inf("Version %s (Checksum fake)" % VERSION)
        registered(float(C.scen("tunnel_register_delay", 0) or 0))
        return run_forever(srv, hosts)
    C.log("cloudflared", FULL, event="unknown")
    inf("fake cloudflared: unknown tunnel subcommand %r" % sub, "ERR")
    return 2


FULL = []


def main(argv):
    FULL[:] = argv
    C.utf8_stdio()
    if not argv or argv[0] in ("--version", "-v", "-V", "version"):
        C.log("cloudflared", FULL, event="version")
        C.say("cloudflared version %s (built 2026-12-10-1200 UTC)" % VERSION)
        return 0
    if argv[0] == "tunnel":
        return tunnel(argv[1:])
    if argv[0] == "update":
        C.log("cloudflared", FULL, event="update")
        C.say("cloudflared is up to date")   # never touches anything
        return 0
    C.log("cloudflared", FULL, event="unknown")
    C.say("fake cloudflared: unknown command %r" % argv[0], err=True)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
