"""keyd: the local key daemon.

Two listeners, both on 127.0.0.1:
  proxy  (default 7480)  HTTP forward proxy for `lp run` children. Swaps `lp_sealed_<id>` placeholders for real values
                          in the URL, headers and body, only for hosts the key's policy allows, and scrubs the value
                          back out of responses. HTTPS: CONNECT to an allowed host is intercepted with the local CA
                          (trusted only by the child); other CONNECTs are piped through untouched.
                          Also a control API under /_lp/ (needs the control secret in keyd.json).
  relay  (default 7481)  POST /v1/relay for teammates, exposed only through `lp host up` (Cloudflare tunnel).
                          Verifies the registry-signed ticket, the local grant list and the key policy, then injects.
"""
import base64
import fnmatch
import hashlib
import shutil
import json
import os
import re
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse

from . import __version__, httpio, util
from .httpio import BadRequest
from .util import LpError

PH = re.compile(rb"lp_sealed_[a-z0-9]{12,40}")
PH_S = re.compile(r"lp_sealed_[a-z0-9]{12,40}")


def host_allowed(host, patterns):
    host = (host or "").lower().split(":")[0]
    for p in patterns or []:
        p = p.lower().split(":")[0]
        if host == p or fnmatch.fnmatch(host, p):
            return True
    return False


def scrub(data, values):
    """Replace any real value (and its common encodings) in data with its placeholder."""
    for val, ph in values:
        vb = val.encode() if isinstance(val, str) else val
        if not vb:
            continue
        for form in (vb, urllib.parse.quote(vb, safe="").encode(), base64.b64encode(vb)):
            if len(form) >= 4 and form in data:
                data = data.replace(form, ph.encode())
    return data


def scrub_set(own, sent=()):
    """Values to scrub from a response: every value swapped into THIS request (upstream may echo it), plus other own
    values only when they look like real secrets. A short or repetitive value (a PIN, "11111111") would otherwise be
    replaced inside unrelated data, e.g. the digits of a price in Vast's /bundles/ JSON, and corrupt it."""
    sent_v = {v for _, v in sent}
    out = list(sent)
    for val, ph in own:
        if val in sent_v:
            continue
        if len(val) >= 12 and len(set(val)) >= 6:
            out.append((val, ph))
    return out


def scrub_headers(headers, values):
    out = []
    for k, v in headers:
        out.append((k, scrub(v.encode("latin-1", "replace"), values).decode("latin-1")))
    return out


class State:
    """Everything keyd knows; reloaded from disk on change (lp key add/kill, lp share/revoke write the files)."""

    def __init__(self):
        from . import vault
        self.vault = vault.Vault()
        self.sessions = {}
        self.lock = threading.Lock()
        self.rate = {}
        self._mt = None
        self.meta = {}
        self.values = {}
        self.grants = {}
        self.remote = {}
        self.revoked_cache = (0, set())
        self.tickets = {}
        self.reload(force=True)

    def _mtimes(self):
        out = []
        for f in ("keys.json", "vault.bin", "grants.json", "remote.json"):
            try:
                out.append(os.path.getmtime(util.path(f)))
            except OSError:
                out.append(0)
        return tuple(out)

    def reload(self, force=False):
        mt = self._mtimes()
        if not force and mt == self._mt:
            return
        with self.lock:
            self.meta = self.vault.meta()
            self.values = self.vault.all_values() if os.path.exists(self.vault.file) else {}
            self.grants = util.load_json(util.path("grants.json"), {}) or {}
            self.remote = util.load_json(util.path("remote.json"), {}) or {}
            self._mt = mt

    def by_placeholder(self, ph):
        for name, m in self.meta.items():
            if m.get("placeholder") == ph:
                return ("own", name, m)
        r = self.remote.get(ph)
        if r:
            return ("remote", r["name"], r)
        return None

    def check_rate(self, name, limit):
        if not limit:
            return True
        now = time.time()
        with self.lock:
            q = [t for t in self.rate.get(name, []) if now - t < 60]
            if len(q) >= limit:
                self.rate[name] = q
                return False
            q.append(now)
            self.rate[name] = q
            return True

    def own_values(self):
        return [(self.values[n], m["placeholder"]) for n, m in self.meta.items() if n in self.values and m.get("placeholder")]


# ---------------------------------------------------------------- core swap logic
def find_placeholders(url, headers, body):
    found = set(PH_S.findall(url))
    for k, v in headers:
        found.update(PH_S.findall(v))
    found.update(x.decode() for x in PH.findall(body or b""))
    return found


def apply_swaps(url, headers, body, swaps):
    for ph, val in swaps:
        url = url.replace(ph, urllib.parse.quote(val, safe="-._~:@!$'()*+,;=/"))
        headers = [(k, v.replace(ph, val)) for k, v in headers]
        body = body.replace(ph.encode(), val.encode()) if body else body
    return url, headers, body


def local_policy_ok(st, name, m, host, pack):
    if not m.get("hosts"):
        return "key %s has no allowed hosts (lp key policy %s --hosts api.example.com)" % (name, name)
    if not host_allowed(host, m.get("hosts")):
        return None  # not allowed: placeholder is left as-is
    if m.get("packs") and pack not in m["packs"]:
        return "key %s is not allowed for pack %s" % (name, pack or "-")
    if not st.check_rate(name, m.get("rate") or 0):
        return "key %s rate limit (%d/min) reached" % (name, m.get("rate"))
    return True


def mock_target(session, host):
    """The local mock base URL this session routes `host` to (lp run --mock HOST=URL), or None."""
    for pat, base in ((session or {}).get("mocks") or {}).items():
        if host_allowed(host, [pat]):
            return base
    return None


def handle_mock(base, method, path, headers, body):
    u = urllib.parse.urlsplit(base)
    if u.hostname not in ("127.0.0.1", "localhost", "::1"):
        return 403, "Forbidden", [("Content-Type", "text/plain")], b"lp keyd: mock routes must point at this machine\n"
    try:
        return httpio.upstream(method, "http", u.hostname, u.port or 80, (u.path or "").rstrip("/") + path, headers, body)
    except Exception as e:
        return 502, "Bad Gateway", [("Content-Type", "text/plain")], ("lp keyd: local mock not reachable (start it: ./lp-mock.sh): %s\n" % e).encode()


def handle_request(st, session, method, scheme, host, port, path, headers, body):
    """Process one proxied request. Returns (status, reason, headers, body)."""
    st.reload()
    mt = mock_target(session, host)
    if mt:
        util.log("mock host=%s -> %s" % (host, mt))
        return handle_mock(mt, method, path, headers, body)
    full = "%s://%s:%d%s" % (scheme, host, port, path)
    phs = find_placeholders(path, headers, body)
    local_swaps, remote = [], {}
    for ph in phs:
        hit = st.by_placeholder(ph)
        if not hit:
            continue
        kind, name, m = hit
        if session is None:
            return 407, "Proxy Authentication Required", [("Content-Type", "text/plain")], b"lp keyd: run this through `lp run`\n"
        if session.get("keys") and name not in session["keys"]:
            continue
        if kind == "own":
            ok = local_policy_ok(st, name, m, host, session.get("pack"))
            if ok is None:
                util.log("deny-host key=%s host=%s (placeholder left in place)" % (name, host))
                continue
            if ok is not True:
                return 403, "Forbidden", [("Content-Type", "text/plain")], ("lp keyd: %s\n" % ok).encode()
            local_swaps.append((ph, st.values.get(name, "")))
        else:
            if not host_allowed(host, m.get("hosts")):
                util.log("deny-host shared key=%s/%s host=%s" % (m.get("owner"), name, host))
                continue
            remote.setdefault(m["owner"], []).append((ph, m))
    if remote and local_swaps or len(remote) > 1:
        return 400, "Bad Request", [], b"lp keyd: one request cannot mix keys from different owners\n"
    if remote:
        owner, items = list(remote.items())[0]
        if len(items) > 1:
            return 400, "Bad Request", [], b"lp keyd: one shared key per request\n"
        return relay_out(st, session, items[0][1], method, full, headers, body)
    if local_swaps:
        path2, headers2, body2 = apply_swaps(path, headers, body, local_swaps)
        headers2 = httpio.hdel(headers2, "Accept-Encoding") + [("Accept-Encoding", "identity")]
        util.log("swap keys=%s host=%s pack=%s" % (",".join(sorted(st.by_placeholder(p)[1] for p, _ in local_swaps)), host,
                                                     session.get("pack") if session else "-"))
    else:
        path2, headers2, body2 = path, headers, body
    try:
        s, r, h, b = httpio.upstream(method, scheme, host, port, path2, headers2, body2)
    except Exception as e:
        return 502, "Bad Gateway", [("Content-Type", "text/plain")], ("lp keyd: upstream error: %s\n" % e).encode()
    vals = scrub_set(st.own_values(), [(v, p) for p, v in local_swaps])
    return s, r, scrub_headers(h, vals), scrub(b, vals)


def relay_out(st, session, m, method, url, headers, body):
    """Teammate side: get a ticket from the registry and send the request through the owner's tunnel."""
    from . import client
    host_url = m.get("host_url")
    if not host_url:
        return 503, "Service Unavailable", [], ("lp keyd: %s has no key host online (ask them to run lp host up)\n" % m["owner"]).encode()
    ck = (m["owner"], m["name"], session.get("pack"))
    t = st.tickets.get(ck)
    if not t or t["exp"] - 60 < time.time():
        try:
            r = client.Registry().post("/v1/tickets", {"owner": m["owner"], "key": m["name"], "grant": m.get("grant"),
                                                       "space": session.get("space"), "pack": session.get("pack"),
                                                       "host": urllib.parse.urlsplit(url).hostname})
        except LpError as e:
            return 403, "Forbidden", [], ("lp keyd: no ticket: %s\n" % e).encode()
        t = {"ticket": r["ticket"], "exp": r["claims"]["exp"]}
        st.tickets[ck] = t
    payload = json.dumps({"ticket": t["ticket"], "method": method, "url": url,
                          "headers": [[k, v] for k, v in headers if k.lower() not in httpio.HOP],
                          "body": base64.b64encode(body or b"").decode()}).encode()
    u = urllib.parse.urlsplit(host_url)
    try:
        s, r, h, b = httpio.upstream("POST", u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                     "/v1/relay", [("Content-Type", "application/json"), ("User-Agent", "lp-keyd/1.0")], payload,
                                     timeout=90)
    except Exception as e:
        return 502, "Bad Gateway", [], ("lp keyd: owner's key host unreachable: %s\n" % e).encode()
    if s != 200:
        return s, r, [("Content-Type", "text/plain")], b
    try:
        resp = json.loads(b.decode())
        util.log("relay-out key=%s/%s status=%s" % (m["owner"], m["name"], resp["status"]))
        return resp["status"], resp.get("reason", ""), [tuple(x) for x in resp["headers"]], base64.b64decode(resp["body"])
    except Exception:
        return 502, "Bad Gateway", [], b"lp keyd: bad relay response\n"


def revoked_set(st):
    """Registry revocations for my grants (cached 15 s). Local grants.json is the primary, immediate source."""
    ts, s = st.revoked_cache
    if time.time() - ts < 15:
        return s
    try:
        from . import client
        r = client.Registry(timeout=5).get("/v1/revocations", auth=True)
        s = {x["grant_id"] for x in r.get("revocations", [])}
    except Exception:
        pass
    st.revoked_cache = (time.time(), s)
    return s


def adopt_grant(st, gid):
    """A grant created when a teammate accepted my key invite: take it only if the invite carries MY signature."""
    from . import client, ed25519, simple
    try:
        given = client.Registry(timeout=10).get("/v1/grants", auth=True).get("given", [])
    except Exception:
        return None
    g = next((x for x in given if x["id"] == gid), None)
    if not g or g.get("revoked") or not g.get("invite") or not g.get("owner_sig"):
        return None
    _, _, pk = client.identity()
    if not ed25519.verify(pk, simple.invite_canon(g["invite"], g["key"], g["grantee"], g["invite_ttl"]), client.b64d(g["owner_sig"])):
        util.log("refused unsigned grant %s" % gid)
        return None
    if g["exp"] > g["created"] + int(g["invite_ttl"]) + 120:
        return None
    rec = {"key": g["key"], "grantee": g["grantee"], "exp": g["exp"], "space": g.get("space"), "pack": g.get("pack"),
           "created": g["created"], "invite": g["invite"]}
    gp = util.path("grants.json")
    grants = util.load_json(gp, {}) or {}
    if gid in grants:
        return grants[gid]
    grants[gid] = rec
    util.save_json(gp, grants)
    st.reload(force=True)
    util.log("grant adopted %s key=%s grantee=%s (invite %s, owner-signed)" % (gid, g["key"], g["grantee"], g["invite"]))
    return rec


def handle_relay(st, data):
    """Owner side: verify the ticket + local grant + policy, inject the key, forward, scrub. Returns (code, dict)."""
    from . import client
    st.reload()
    claims = client.verify_ticket(data.get("ticket", ""), client.registry_pub())
    if not claims:
        return 403, {"error": "bad ticket signature"}
    me = util.config().get("handle")
    if claims.get("owner") != me:
        return 403, {"error": "ticket is for another owner"}
    if claims.get("exp", 0) <= time.time():
        return 403, {"error": "ticket expired"}
    g = st.grants.get(claims.get("grant"))
    if not g:
        g = adopt_grant(st, claims.get("grant"))
    if not g or g.get("revoked"):
        return 403, {"error": "grant revoked or unknown on the owner's machine"}
    if g.get("exp", 0) <= time.time():
        return 403, {"error": "grant expired"}
    if g.get("grantee") != claims.get("grantee") or g.get("key") != claims.get("key"):
        return 403, {"error": "ticket does not match the grant"}
    if g.get("pack") and claims.get("pack") != g["pack"]:
        return 403, {"error": "grant is limited to pack %s" % g["pack"]}
    if claims.get("grant") in revoked_set(st):
        return 403, {"error": "grant revoked"}
    name = claims["key"]
    m = st.meta.get(name)
    if not m or name not in st.values:
        return 410, {"error": "key %s no longer exists" % name}
    u = urllib.parse.urlsplit(data.get("url", ""))
    if u.scheme not in ("http", "https") or not u.hostname:
        return 400, {"error": "bad url"}
    if not host_allowed(u.hostname, m.get("hosts")):
        return 403, {"error": "host %s not allowed for %s" % (u.hostname, name)}
    if m.get("packs") and claims.get("pack") not in m["packs"]:
        return 403, {"error": "pack not allowed for %s" % name}
    if not st.check_rate(name, m.get("rate") or 0):
        return 429, {"error": "rate limit"}
    headers = [(k, v) for k, v in data.get("headers") or []]
    body = base64.b64decode(data.get("body") or "")
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    phs = find_placeholders(path, headers, body)
    if phs - {m["placeholder"]}:
        return 403, {"error": "request carries placeholders the ticket does not cover"}
    path, headers, body = apply_swaps(path, headers, body, [(m["placeholder"], st.values[name])])
    headers = httpio.hdel(headers, "Accept-Encoding") + [("Accept-Encoding", "identity")]
    try:
        s, r, h, b = httpio.upstream(data.get("method", "GET"), u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                     path, headers, body)
    except Exception as e:
        return 502, {"error": "upstream: %s" % e}
    vals = scrub_set(st.own_values(), [(st.values[name], m["placeholder"])])
    util.log("relay-in key=%s grantee=%s host=%s status=%d ticket=%s" % (name, claims["grantee"], u.hostname, s, claims["id"]))
    return 200, {"status": s, "reason": r, "headers": scrub_headers(h, vals),
                 "body": base64.b64encode(scrub(b, vals)).decode()}


def send_webhook(st, name, payload):
    """Key value is a webhook URL (Discord/Slack). keyd posts to it; only the status goes back."""
    st.reload()
    m = st.meta.get(name)
    val = st.values.get(name)
    if not m or not val:
        return {"ok": False, "error": "no key %s" % name}
    u = urllib.parse.urlsplit(val)
    if u.scheme not in ("http", "https") or not u.hostname:
        return {"ok": False, "error": "key %s is not a webhook URL" % name}
    if not host_allowed(u.hostname, m.get("hosts")):
        return {"ok": False, "error": "webhook host not in %s's allowed hosts" % name}
    if not st.check_rate(name, m.get("rate") or 0):
        return {"ok": False, "error": "rate limit"}
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    try:
        s, r, h, b = httpio.upstream("POST", u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80), path,
                                     [("Content-Type", "application/json"), ("User-Agent", "lp-keyd/1.0")],
                                     json.dumps(payload).encode())
    except Exception as e:
        return {"ok": False, "error": "upstream: %s" % str(e).replace(val, "<webhook>")}
    util.log("webhook key=%s host=%s status=%d" % (name, u.hostname, s))
    return {"ok": 200 <= s < 300, "status": s, "error": None if 200 <= s < 300 else "status %d" % s}


# ---------------------------------------------------------------- servers
class ProxyHandler(socketserver.StreamRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(300)

    def session(self, headers):
        pa = httpio.hget(headers, "Proxy-Authorization")
        if not pa or not pa.lower().startswith("basic "):
            return None
        try:
            user, _, sid = base64.b64decode(pa.split(None, 1)[1]).decode().partition(":")
        except Exception:
            return None
        return self.server.st.sessions.get(sid)

    def handle(self):
        st = self.server.st
        try:
            req = httpio.read_request(self.rfile)
            if not req:
                return
            method, target, _, headers = req
            if method == "CONNECT":
                return self.connect(target, headers)
            if target.startswith("/_lp/"):
                return self.control(method, target, headers)
            u = urllib.parse.urlsplit(target)
            if u.scheme not in ("http",) or not u.hostname:
                return httpio.simple(self.wfile, 400, "Bad Request", "lp keyd: absolute http:// URL expected")
            if httpio.hget(headers, "Expect", "").lower() == "100-continue":
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                self.wfile.flush()
            body = httpio.read_body(self.rfile, headers)
            path = u.path or "/"
            if u.query:
                path += "?" + u.query
            sess = self.session(headers)
            s, r, h, b = handle_request(st, sess, method, "http", u.hostname, u.port or 80, path, httpio.hdel(headers, "Proxy-Authorization"), body)
            httpio.write_response(self.wfile, s, r, h, b)
        except BadRequest as e:
            try:
                httpio.simple(self.wfile, 400, "Bad Request", "lp keyd: %s" % e)
            except OSError:
                pass
        except (OSError, socket.timeout):
            pass

    def connect(self, target, headers):
        st = self.server.st
        st.reload()
        host, _, port = target.rpartition(":")
        port = int(port or 443)
        sess = self.session(headers)
        intercept = bool(mock_target(sess, host))
        if sess is not None and not intercept:
            for name in (sess.get("keys") or list(st.meta) + [r["name"] for r in st.remote.values()]):
                m = st.meta.get(name)
                hosts = m.get("hosts") if m else next((r.get("hosts") for r in st.remote.values() if r["name"] == name), [])
                if host_allowed(host, hosts):
                    intercept = True
                    break
        if not intercept:
            try:
                up = socket.create_connection((host, port), timeout=30)
            except OSError as e:
                return httpio.simple(self.wfile, 502, "Bad Gateway", "lp keyd: %s" % e)
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            httpio.pipe(self.connection, up)
            up.close()
            return
        from . import ca
        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.wfile.flush()
        try:
            tls = ca.server_context(host).wrap_socket(self.connection, server_side=True)
        except Exception as e:
            util.log("tls-intercept failed host=%s: %s" % (host, e))
            return
        rf, wf = tls.makefile("rb"), tls.makefile("wb")
        try:
            while True:
                req = httpio.read_request(rf)
                if not req:
                    break
                method, target2, _, h2 = req
                if httpio.hget(h2, "Expect", "").lower() == "100-continue":
                    wf.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                    wf.flush()
                body = httpio.read_body(rf, h2)
                if target2.startswith("http"):
                    u = urllib.parse.urlsplit(target2)
                    target2 = (u.path or "/") + ("?" + u.query if u.query else "")
                s, r, h, b = handle_request(st, sess, method, "https", host, port, target2, h2, body)
                httpio.write_response(wf, s, r, h, b)
                if (httpio.hget(h2, "Connection") or "").lower() == "close":
                    break
        except (BadRequest, OSError, socket.timeout):
            pass
        finally:
            try:
                tls.close()
            except OSError:
                pass

    def control(self, method, target, headers):
        st = self.server.st
        if httpio.hget(headers, "X-LP-Control") != self.server.control:
            return httpio.simple(self.wfile, 403, "Forbidden", "lp keyd: control secret required")
        body = httpio.read_body(self.rfile, headers)
        data = json.loads(body.decode() or "{}") if body else {}
        path = target.split("?")[0]
        out = {}
        if path == "/_lp/status":
            st.reload()
            out = {"ok": True, "pid": os.getpid(), "keys": sorted(st.meta), "shared_in": len(st.remote),
                   "grants_out": len(st.grants), "sessions": len(st.sessions), "version": __version__,
                   "idle_secs": int(time.time() - getattr(st, "last_activity", time.time()))}
        elif path == "/_lp/session" and method == "POST":
            sid = secrets.token_hex(16)
            st.sessions[sid] = {"keys": data.get("keys") or [], "pack": data.get("pack"), "space": data.get("space"),
                                "mocks": {str(k): str(v) for k, v in (data.get("mocks") or {}).items()}, "created": time.time()}
            out = {"session": sid}
        elif path == "/_lp/session" and method == "DELETE":
            st.sessions.pop(data.get("session"), None)
            out = {"ok": True}
        elif path == "/_lp/reload":
            st.reload(force=True)
            st.tickets.clear()
            out = {"ok": True}
        elif path == "/_lp/webhook" and method == "POST":
            out = send_webhook(st, data.get("key"), data.get("payload") or {})
        elif path == "/_lp/stop":
            out = {"ok": True}
            threading.Thread(target=self.server.lp_shutdown, daemon=True).start()
        else:
            return httpio.simple(self.wfile, 404, "Not Found", "no such control path")
        b = json.dumps(out).encode()
        httpio.write_response(self.wfile, 200, "OK", [("Content-Type", "application/json")], b)


class RelayHandler(socketserver.StreamRequestHandler):
    def handle(self):
        st = self.server.st
        try:
            req = httpio.read_request(self.rfile)
            if not req:
                return
            method, target, _, headers = req
            body = httpio.read_body(self.rfile, headers)
            if target.split("?")[0] == "/v1/health":
                code, out = 200, {"ok": True, "service": "lp-keyd-relay", "owner": util.config().get("handle")}
            elif method == "POST" and target.split("?")[0] == "/v1/relay":
                try:
                    code, out = handle_relay(st, json.loads(body.decode()))
                except ValueError:
                    code, out = 400, {"error": "bad json"}
            else:
                code, out = 404, {"error": "not found"}
            httpio.write_response(self.wfile, code, "OK" if code == 200 else "Error", [("Content-Type", "application/json")],
                                  json.dumps(out).encode())
        except (BadRequest, OSError):
            pass


class TServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = not util.IS_WIN

    def process_request(self, request, client_address):
        try:
            self.st.last_activity = time.time()
        except AttributeError:
            pass
        return super().process_request(request, client_address)


def _host_active():
    h = util.load_json(util.path("host.json")) or {}
    pid = h.get("pid")
    if not h:
        return False
    if not pid:
        return True   # a named tunnel run elsewhere: keep serving
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


DEFAULT_PROXY_PORT, DEFAULT_RELAY_PORT = 7480, 7481


def is_default_home():
    return os.path.realpath(util.home()) == os.path.realpath(os.path.join(os.path.expanduser("~"), ".logicpacks"))


def home_tag():
    """'' for the default ~/.logicpacks, else a short stable id of this LP_HOME (service names, labels)."""
    if is_default_home():
        return ""
    return hashlib.sha256(os.path.realpath(util.home()).encode()).hexdigest()[:10]


def port_in_use(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    finally:
        s.close()


def ports():
    return (int(os.environ.get("LP_KEYD_PORT", DEFAULT_PROXY_PORT)), int(os.environ.get("LP_RELAY_PORT", DEFAULT_RELAY_PORT)))


def guard_ports(pp, rp):
    """A throwaway/test LP_HOME must never take over (or be confused with) the real keyd on the default ports."""
    if is_default_home():
        return
    for port, default, var in ((pp, DEFAULT_PROXY_PORT, "LP_KEYD_PORT"), (rp, DEFAULT_RELAY_PORT, "LP_RELAY_PORT")):
        if port == default and port_in_use(port):
            raise LpError("LP_HOME=%s is not the default home, and port %d is already used by another keyd (most likely the real "
                          "~/.logicpacks one). Refusing to start. Set LP_KEYD_PORT and LP_RELAY_PORT to free ports for this home."
                          % (util.home(), port))


def serve(proxy_port=None, relay_port=None, block=True):
    st = State()
    dpp, drp = ports()
    pp = int(proxy_port if proxy_port is not None else dpp)
    rp = int(relay_port if relay_port is not None else drp)
    if running():
        cur = util.load_json(util.path("keyd.json")) or {}
        raise LpError("keyd for %s is already running (pid %s); not starting a second one" % (util.home(), cur.get("pid")))
    guard_ports(pp, rp)
    proxy = TServer(("127.0.0.1", pp), ProxyHandler)
    relay = TServer(("127.0.0.1", rp), RelayHandler)
    control = secrets.token_hex(16)
    for s in (proxy, relay):
        s.st = st
    proxy.control = control

    def shutdown():
        proxy.shutdown()
        relay.shutdown()
    proxy.lp_shutdown = shutdown
    info = {"pid": os.getpid(), "proxy_port": proxy.server_address[1], "relay_port": relay.server_address[1],
            "control": control, "started": util.now(), "home": os.path.realpath(util.home()), "version": __version__}
    util.save_json(util.path("keyd.json"), info)
    util.log("keyd start pid=%d proxy=%d relay=%d" % (os.getpid(), info["proxy_port"], info["relay_port"]))
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    idle = float(os.environ.get("LP_KEYD_IDLE") or 0)
    if idle > 0:
        # on-demand keyd (started by a run that needed keys): exits after `idle` seconds with no requests, unless this
        # machine is hosting keys for others (lp host up). A login service (keyd install --at-login) never sets this.
        st.last_activity = time.time()

        def watchdog():
            while True:
                time.sleep(min(30, idle / 3))
                if time.time() - st.last_activity > idle and not _host_active():
                    util.log("keyd idle %ds: stopping (on-demand)" % idle)
                    shutdown()
                    return
        threading.Thread(target=watchdog, daemon=True).start()
    if block:
        try:
            proxy.serve_forever()
        finally:
            try:
                if (util.load_json(util.path("keyd.json")) or {}).get("control") == control:
                    os.remove(util.path("keyd.json"))
            except OSError:
                pass
    else:
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
    return proxy, relay, info


# ---------------------------------------------------------------- client side helpers
def info():
    return util.load_json(util.path("keyd.json"))


def control(path, body=None, method=None, timeout=5):
    import urllib.request
    i = info()
    if not i:
        raise LpError("keyd is not running")
    if i.get("home") and i["home"] != os.path.realpath(util.home()):
        raise LpError("keyd.json in %s belongs to another home (%s); run lp keyd start" % (util.home(), i["home"]))
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (i["proxy_port"], path), data=data,
                                 method=method or ("POST" if data else "GET"),
                                 headers={"X-LP-Control": i["control"], "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def running():
    try:
        return control("/_lp/status").get("ok")
    except Exception:
        return False


def lp_command():
    """argv prefix that runs this lp (pyz or package)."""
    main = sys.modules.get("__main__")
    f = getattr(main, "__file__", "") or ""
    if ".pyz" in f:
        return [sys.executable, f.split(".pyz")[0] + ".pyz"]
    return [sys.executable, "-m", "lp"]


def _pkg_env():
    env = dict(os.environ)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if ".pyz" not in root:
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def start_background(wait=10):
    if running():
        return info()
    guard_ports(*ports())
    out = open(util.path("keyd.out"), "ab")
    kw = {}
    if util.IS_WIN:
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    env = _pkg_env()
    env.setdefault("LP_KEYD_IDLE", os.environ.get("LP_KEYD_IDLE") or "900")   # on-demand: stops after 15 idle minutes
    subprocess.Popen(lp_command() + ["keyd", "run"], stdout=out, stderr=out, stdin=subprocess.DEVNULL, env=env, **kw)
    t0 = time.time()
    while time.time() - t0 < wait:
        if running():
            return info()
        time.sleep(0.1)
    try:
        tail = open(util.path("keyd.out"), encoding="utf-8", errors="replace").read()[-400:]
    except OSError:
        tail = ""
    if "Address already in use" in tail:
        raise LpError("keyd did not start: port %s or %s is taken (another lp home's keyd?). Set LP_KEYD_PORT / LP_RELAY_PORT "
                      "for this LP_HOME, or stop the other one" % (os.environ.get("LP_KEYD_PORT", "7480"),
                                                                    os.environ.get("LP_RELAY_PORT", "7481")))
    raise LpError("keyd did not start; see %s" % util.path("keyd.out"))


def restart_if_stale(quiet=False):
    """After an update: a keyd still running the old code is restarted when nothing is using it right now (no live sessions,
    idle for 60 s); otherwise it says so (`lp keyd restart` later). A login service is restarted by its manager."""
    i = info() or {}
    if not running() or i.get("version") == __version__:
        return None
    try:
        s = control("/_lp/status")
    except Exception:
        return None
    if s.get("sessions") and s.get("idle_secs", 0) < 60:
        return "keyd is busy and still runs lp %s: restart it when your runs finish: lp keyd restart" % (s.get("version") or "older")
    restart()
    return "keyd restarted on lp %s" % __version__


def restart():
    try:
        kind, p, _, _ = service_files()
    except Exception:
        kind, p = None, None
    try:
        control("/_lp/stop", {})
    except Exception:
        pass
    t0 = time.time()
    while running() and time.time() - t0 < 10:
        time.sleep(0.2)
    if kind == "launchd" and p and os.path.exists(p):
        subprocess.run(["launchctl", "kickstart", "-k", "gui/%d/%s" % (os.getuid(), service_names()[0])], capture_output=True)
        t0 = time.time()
        while not running() and time.time() - t0 < 10:
            time.sleep(0.2)
        if running():
            return info()
    return start_background()


def ensure_running():
    return info() if running() else start_background()


# ---------------------------------------------------------------- service install
LAUNCHD = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>%s</string>
<key>ProgramArguments</key><array>%s</array>
<key>EnvironmentVariables</key><dict>%s</dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
<key>StandardOutPath</key><string>%s</string><key>StandardErrorPath</key><string>%s</string>
</dict></plist>
"""


def service_names():
    """(launchd label, Windows task name, systemd unit) for THIS LP_HOME; the default home keeps the plain names."""
    t = home_tag()
    if not t:
        return "io.logicpacks.keyd", "LogicPacks keyd", "lp-keyd"
    return "io.logicpacks.keyd.%s" % t, "LogicPacks keyd %s" % t, "lp-keyd-%s" % t


def service_env():
    env = {k: v for k, v in _pkg_env().items() if k in ("PYTHONPATH", "LP_REGISTRY", "LP_KEYD_PORT", "LP_RELAY_PORT",
                                                        "LP_MASTER_BACKEND")}
    env["LP_HOME"] = os.path.realpath(util.home())  # always explicit: the service must never fall back to another home
    return env


def service_files():
    cmd = lp_command() + ["keyd", "run"]
    env = service_env()
    label, task, unit = service_names()
    if util.IS_MAC:
        from xml.sax.saxutils import escape
        p = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % label)
        body = LAUNCHD % (escape(label), "".join("<string>%s</string>" % escape(c) for c in cmd),
                          "".join("<key>%s</key><string>%s</string>" % (k, escape(v)) for k, v in sorted(env.items())),
                          escape(util.path("keyd.out")), escape(util.path("keyd.out")))
        return "launchd", p, body, cmd
    if util.IS_WIN:
        return "schtasks", None, None, cmd
    p = os.path.expanduser("~/.config/systemd/user/%s.service" % unit)
    envl = "".join('Environment="%s=%s"\n' % (k, v) for k, v in sorted(env.items()))
    body = "[Unit]\nDescription=LogicPacks keyd (%s)\n\n[Service]\n%sExecStart=%s\nRestart=on-failure\n\n[Install]\nWantedBy=default.target\n" % (
        env["LP_HOME"], envl, " ".join(cmd))
    return "systemd", p, body, cmd


def windows_task_cmd(cmd, env=None):
    exe = cmd[0]
    if exe.lower().endswith("python.exe"):
        exe = exe[:-10] + "pythonw.exe" if os.path.exists(exe[:-10] + "pythonw.exe") else exe
    tr = subprocess.list2cmdline([exe] + cmd[1:])
    env = env if env is not None else service_env()
    if not is_default_home() or any(k != "LP_HOME" for k in env):
        # a non-default home (or ports) must reach keyd: run through cmd /c with the variables set
        sets = " && ".join("set %s=%s" % (k, v) for k, v in sorted(env.items()))
        tr = 'cmd /c "%s && %s"' % (sets, tr)
    return ["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/RL", "LIMITED", "/TN", service_names()[1], "/TR", tr]


def stop_running(wait=10):
    if not running():
        return False
    try:
        control("/_lp/stop", {})
    except Exception:
        pass
    t0 = time.time()
    while running() and time.time() - t0 < wait:
        time.sleep(0.2)
    return True


def install_service():
    """Returns (kind, path_or_None, note_or_None)."""
    kind, p, body, cmd = service_files()
    label, task, unit = service_names()
    stop_running()  # a keyd started by hand for this home would block the service's keyd
    if kind == "launchd":
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(body)
        subprocess.run(["launchctl", "unload", p], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", p], check=True)
        return kind, p, None
    if kind == "schtasks":
        subprocess.run(windows_task_cmd(cmd), check=True)
        subprocess.run(["schtasks", "/Run", "/TN", task], check=False)
        return kind, None, None
    note = None
    if not shutil.which("systemctl"):
        note = "no systemctl on this machine: started keyd in the background now; it will not start at login by itself"
    else:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(body)
        r1 = subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True)
        r2 = subprocess.run(["systemctl", "--user", "enable", "--now", unit], capture_output=True, text=True)
        if r1.returncode or r2.returncode:
            why = ((r2.stderr or r1.stderr or "").strip().splitlines()[-1:] or ["no user session"])[0]
            note = ("systemctl --user is not available here (%s): started keyd in the background now; unit written to %s"
                    % (why, p))
        else:
            return kind, p, None
    start_background()
    return "background", p if note and shutil.which("systemctl") else None, note


def uninstall_service():
    kind, p, body, cmd = service_files()
    label, task, unit = service_names()
    if kind == "launchd":
        subprocess.run(["launchctl", "unload", "-w", p], capture_output=True)
        if os.path.exists(p):
            os.remove(p)
    elif kind == "schtasks":
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", task], check=False)
    else:
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now", unit], capture_output=True)
        if os.path.exists(p):
            os.remove(p)
    return kind


def cmd_keyd(a):
    if a.action == "run":
        try:
            serve()
        except LpError as e:
            # deliberate refusal (already running / port guard): exit 0 so a login service does not respawn-loop
            sys.stderr.write("keyd: %s\n" % e)
            util.log("keyd refused to start: %s" % e)
            return 0
        return 0
    if a.action == "start":
        i = start_background()
        print("keyd running: proxy 127.0.0.1:%d, relay 127.0.0.1:%d" % (i["proxy_port"], i["relay_port"]))
        return 0
    if a.action == "restart-if-stale":
        msg = restart_if_stale()
        if msg:
            print(msg)
        return 0
    if a.action == "restart":
        i = restart()
        print("keyd restarted (lp %s): proxy 127.0.0.1:%d, relay 127.0.0.1:%d" % (__version__, i["proxy_port"], i["relay_port"]))
        return 0
    if a.action == "stop":
        try:
            control("/_lp/stop", {})
            print("keyd stopped")
        except Exception:
            print("keyd was not running")
        return 0
    if a.action == "status":
        try:
            print(json.dumps(control("/_lp/status"), indent=2))
            return 0
        except Exception:
            print("keyd not running (it starts on demand when a run needs keys; or: lp keyd start)")
            return 1
    if a.action == "install":
        if not getattr(a, "at_login", False):
            print("keyd runs on demand: lp starts it when a run needs keys and it stops after 15 idle minutes. Nothing to install.\n"
                  "To keep it running from every login instead (needed only to host keys for others): logicpacks keyd install --at-login")
            return 0
        kind, p, note = install_service()
        if note:
            print("keyd: %s" % note)
        else:
            print("keyd installed as %s service%s for %s" % (kind, (" (%s)" % p) if p else "", util.home()))
        return 0
    if a.action == "uninstall":
        print("removed %s service" % uninstall_service())
        return 0
    return 2
