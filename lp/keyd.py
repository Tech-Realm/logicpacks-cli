"""keyd: the local key daemon.

Two listeners, both on 127.0.0.1:
  proxy  (default 7480)  HTTP forward proxy for `lp run` children. Swaps `lp_sealed_<id>` placeholders for real values
                          in the URL, headers and body, only for hosts the key's policy allows, and scrubs the value
                          back out of responses. HTTPS: CONNECT to an allowed host is intercepted with the local CA
                          (trusted only by the child); other CONNECTs are piped through untouched.
                          Also a control API under /_lp/ (needs the control secret in keyd.json).
  relay  (default 7481)  POST /v1/relay for teammates, exposed only through `lp host up` (Cloudflare tunnel).
                          Verifies the registry-signed ticket, the local grant list and the key policy, then injects.
                          POST /v1/relay?stream=1 (relay v2) streams the upstream body (SSE) instead of base64 JSON.
Overlay rules (lp/overlay/): a key with a policy file gets every call checked BEFORE the key is injected, on the relay
(who=@grantee) and on the proxy (who=self, so owners can guard their own agents too). Every call is written to the
call log (~/.logicpacks/calls/, metadata only).
"""
import base64
import fnmatch
import hashlib
import hmac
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
from .overlay import OVERLAY_VERSION
from .httpio import BadRequest
from .util import LpError

PH = re.compile(rb"lp_sealed_[a-z0-9]{12,40}")
PH_S = re.compile(r"lp_sealed_[a-z0-9]{12,40}")


# Two-label suffixes anybody can register names under (one list with lp's release lead, 29 Dec): "*.co.uk" is as wide as "*.com".
PUBLIC_SUFFIX2 = frozenset(("co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp", "com.br",
                            "com.cn", "com.mx", "co.in", "co.za", "com.tr", "com.sg", "com.hk", "github.io", "pages.dev",
                            "workers.dev", "vercel.app", "netlify.app", "herokuapp.com", "appspot.com", "cloudfront.net",
                            "azurewebsites.net"))


def wide_host(p):
    """Why a host pattern would let a sealed key go to hosts nobody chose ('*', '*.*', '.', '', '*.com', '*com', 'api.*'), or None.
    Allowed: a host name (api.openai.com) and a domain's own subdomains (*.googleapis.com, *.myshopify.com, api.*.example.com):
    the fixed part after the last wildcard must be a domain of two labels or more that is not a public suffix like co.uk.
    (r2-keys-policy-hosts-star-no-guard: '*' made keyd swap the real value in for ANY host.)"""
    p = str(p if p is not None else "").strip().lower().split(":")[0]
    if not p.strip("*?.[]!-"):
        return "matches every host"
    i = max(p.rfind(c) for c in "*?]")
    if i < 0:
        return None
    tail = p[i + 1:]
    labels = [x for x in tail.split(".") if x]
    if not tail.startswith(".") or len(labels) < 2 or ".".join(labels) in PUBLIC_SUFFIX2:
        return "matches hosts anybody can register"
    return None


def host_allowed(host, patterns):
    """May a sealed key go to host? Exact names and scoped wildcards only: a pattern wide_host() refuses never matches, even if it
    is stored (an older lp, a hand-edited vault, a synced policy). Mock routes use _host_match (any pattern)."""
    host = (host or "").lower().split(":")[0]
    if not host:
        return False
    for p in patterns or []:
        if not isinstance(p, str) or wide_host(p):
            continue
        if _host_match(host, p):
            return True
    return False


def _host_match(host, p):
    host, p = (host or "").lower().split(":")[0], p.lower().split(":")[0]
    return host == p or fnmatch.fnmatch(host, p)


def plain_http_refusal(scheme, host, name):
    """A sealed key never goes out in a cleartext request: only https, or this machine (127.0.0.1, localhost, ::1).
    (r4-packs-keyd-swaps-into-plain-http: keyd swapped the real value into http:// and anybody on the way could read it.)"""
    if str(scheme or "").lower() == "https" or (host or "").lower().strip("[]") in LOOPBACK:
        return None
    return ("the sealed key %s goes only over https, never in a plain http:// request (anybody on the network could read it). "
            "Nothing was sent. Use https://%s" % (name, host))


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


class StreamScrubber:
    """scrub() for a body that arrives in chunks: a value split across two chunks is still caught. Only the tail that could
    be the start of a value (or one of its encodings) is held back until the next chunk, so SSE events are not delayed."""

    def __init__(self, values):
        self.values = values
        self.forms = []
        for val, ph in values:
            vb = val.encode() if isinstance(val, str) else val
            if vb:
                self.forms += [f for f in (vb, urllib.parse.quote(vb, safe="").encode(), base64.b64encode(vb)) if len(f) >= 4]
        self.carry = b""

    def _hold(self, buf):
        best = 0
        for f in self.forms:
            for k in range(min(len(f) - 1, len(buf)), best, -1):
                if buf.endswith(f[:k]):
                    best = k
                    break
        return best

    def feed(self, chunk):
        buf = scrub(self.carry + chunk, self.values)
        k = self._hold(buf)
        self.carry = buf[len(buf) - k:] if k else b""
        return buf[:len(buf) - k] if k else buf

    def flush(self):
        out, self.carry = scrub(self.carry, self.values), b""
        return out


# ---------------------------------------------------------------- encoded responses
# scrub() works on plain bytes. An allowed host that compresses no matter what Accept-Encoding says (httpbin /gzip) and
# echoes the request would hand the value back inside the compressed body. So a response is decoded first (gzip, x-gzip,
# deflate, zstd and br when this Python has a decoder, stacked codings), scrubbed, and passed on plain without its
# Content-Encoding. Anything keyd cannot decode (an unknown coding, a transfer coding other than chunked, a corrupt,
# truncated or oversized stream) is refused: never passed on unchecked.
class Undecodable(Exception):
    pass


DECODE_LIMIT = 256 * 1024 * 1024   # decoded bytes per response: a compression bomb is refused, not expanded
_STEP = 1 << 20


def brotli_module():
    for name in ("brotli", "brotlicffi"):
        try:
            return __import__(name)
        except ImportError:
            pass
    return None


def _zstd_module():
    try:
        from compression import zstd   # Python 3.14+
        return zstd
    except ImportError:
        return None


class _Coding:
    """One content coding, decoded incrementally."""

    def __init__(self, name, budget):
        self.name, self.budget, self.d, self.pending, self.done = name, budget, None, b"", False
        if name in ("gzip", "x-gzip"):
            self.kind = "gzip"
        elif name == "deflate":
            self.kind = "deflate"
        elif name == "zstd" and _zstd_module():
            self.kind = "zstd"
        elif name == "br" and brotli_module():
            self.kind = "br"
        else:
            raise Undecodable("content coding %s" % name)

    def _new(self, first):
        import zlib
        if self.kind == "gzip":
            if not first.startswith(b"\x1f\x8b"):
                raise Undecodable("not gzip data")
            return zlib.decompressobj(31)
        if self.kind == "deflate":   # zlib-wrapped (RFC 9110) or, from some servers, raw deflate
            zl = len(first) >= 2 and first[0] & 0x0F == 8 and (first[0] * 256 + first[1]) % 31 == 0
            return zlib.decompressobj(15 if zl else -15)
        if self.kind == "zstd":
            return _zstd_module().ZstdDecompressor()
        b = brotli_module()
        return b.Decompressor()

    def _take(self, out):
        self.budget[0] -= len(out)
        if self.budget[0] < 0:
            raise Undecodable("decoded body too large")
        return out

    def _step(self, data):
        d, out = self.d, []
        if self.kind in ("gzip", "deflate"):
            o = d.decompress(data, _STEP)
            out.append(self._take(o))
            while (d.unconsumed_tail or len(o) == _STEP) and not d.eof:
                o = d.decompress(d.unconsumed_tail, _STEP)
                out.append(self._take(o))
                if not o and not d.unconsumed_tail:
                    break
            rest = d.unused_data if d.eof else b""
        elif self.kind == "zstd":
            o = d.decompress(data, _STEP)
            out.append(self._take(o))
            while not d.eof and not d.needs_input:
                o = d.decompress(b"", _STEP)
                out.append(self._take(o))
            rest = d.unused_data if d.eof else b""
        else:
            o = d.process(data) if hasattr(d, "process") else d.decompress(data)
            out.append(self._take(o))
            rest = b""
        return b"".join(out), rest

    def _eof(self):
        d = self.d
        if self.kind == "br":
            return d.is_finished()
        return d.eof

    def feed(self, data):
        try:
            buf, out = self.pending + data, []
            self.pending = b""
            while buf:
                if self.d is None:
                    if self.done and self.kind != "gzip" and self.kind != "zstd":
                        return b"".join(out)   # bytes after the end of the stream are dropped, never passed on
                    if len(buf) < 2:
                        self.pending = buf
                        break
                    if self.done and self.kind == "gzip" and not buf.startswith(b"\x1f\x8b"):
                        return b"".join(out)   # trailing padding after the last gzip member: dropped
                    self.d = self._new(buf)
                o, buf = self._step(buf)
                out.append(o)
                if self._eof():
                    self.d, self.done = None, True   # another gzip member / zstd frame may follow
            return b"".join(out)
        except Undecodable:
            raise
        except Exception as e:   # zlib.error, ZstdError, brotli.error, ...
            raise Undecodable("%s data: %s" % (self.name, type(e).__name__))

    def flush(self):
        if self.d is not None or (self.pending and not self.done):
            raise Undecodable("%s data is truncated" % self.name)
        return b""


class BodyDecoder:
    """Content-Encoding (codings in the order they were applied, e.g. "deflate, gzip") undone chunk by chunk."""

    def __init__(self, content_encoding, limit=DECODE_LIMIT):
        names = [t.strip().lower() for t in (content_encoding or "").split(",") if t.strip()]
        budget = [limit]
        self.layers = [_Coding(n, budget) for n in reversed(names) if n != "identity"]
        self.fed = False

    def feed(self, data):
        if data:
            self.fed = True
        for c in self.layers:
            data = c.feed(data)
        return data

    def flush(self):
        if not self.fed:
            return b""   # no body (HEAD, 204, 304)
        out = b""
        for c in self.layers:
            out = c.feed(out) if out else b""
            out += c.flush()
        return out


def content_coding(headers):
    """The response's content codings ('' for none or identity only)."""
    v = ", ".join(v for k, v in headers if k.lower() == "content-encoding")
    return "" if all(t.strip().lower() in ("", "identity") for t in v.split(",")) else v


def bad_transfer_coding(headers):
    """A transfer coding other than chunked (http.client reads those raw): keyd cannot look inside, so it refuses."""
    v = ", ".join(v for k, v in headers if k.lower() == "transfer-encoding")
    return v if any(t.strip().lower() not in ("", "chunked", "identity") for t in v.split(",")) else None


def check_codings(headers):
    """Raise Undecodable when the response uses a coding keyd cannot undo (before any of the body is read)."""
    te = bad_transfer_coding(headers)
    if te:
        raise Undecodable("transfer coding %s" % te)
    BodyDecoder(content_coding(headers))


def plain_headers(headers):
    """Headers for the decoded body: no Content-Encoding, no stale Content-Length."""
    return [(k, v) for k, v in headers if k.lower() not in ("content-encoding", "content-length")]


def decode_body(headers, body, limit=DECODE_LIMIT):
    """(headers, plain body) for a buffered response; raises Undecodable."""
    check_codings(headers)
    ce = content_coding(headers)
    if not ce:
        return headers, body
    d = BodyDecoder(ce, limit)
    return plain_headers(headers), d.feed(body or b"") + d.flush()


def decode_scrub_chunks(chunks, content_encoding, values, limit=DECODE_LIMIT):
    """A streamed body decoded, then scrubbed (a value split across chunks is still caught). Raises Undecodable."""
    dec = BodyDecoder(content_encoding, limit) if content_encoding else None
    sc = StreamScrubber(values)
    for c in chunks:
        out = sc.feed(dec.feed(c) if dec else c)
        if out:
            yield out
    out = (sc.feed(dec.flush()) if dec else b"") + sc.flush()
    if out:
        yield out


def encoded_refusal(host, why):
    util.log("encoded-response refused host=%s: %s" % (host, why))
    body = json.dumps({"error": {"type": "logicpacks_keyd", "code": "encoded_response",
                                 "message": "LogicPacks keyd: %s answered with an encoded body keyd cannot check for your key "
                                            "(%s), so it was not passed on. Ask for an uncompressed response "
                                            "(Accept-Encoding: identity)." % (host, why)}}).encode()
    return 502, "Bad Gateway", [("Content-Type", "application/json"), ("X-LogicPacks-Rule", "encoded-response")], body


def _now():
    """Clock for grant/ticket/rule expiry. LP_CLOCK_SKEW (seconds) exists for expiry tests and is honoured only in a
    non-default LP_HOME (a throwaway test home), never for the real ~/.logicpacks."""
    skew = os.environ.get("LP_CLOCK_SKEW")
    if not skew or is_default_home():
        return time.time()
    try:
        return time.time() + float(skew)
    except ValueError:
        return time.time()


class State:
    """Everything keyd knows; reloaded from disk on change (lp key add/kill, lp share/revoke write the files)."""

    def __init__(self):
        from . import keyhost, vault
        self.vault = keyhost.HostVault() if keyhost.active() else vault.Vault()   # a key host holds sealed blobs only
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
        self.policies = {}
        self._pol_mt = None
        self.qlock = threading.Lock()
        from .overlay import policy as _pol
        self.usage = _pol.Usage()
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

    # ------------------------------------------------------------ overlay policies
    def _pol_mtimes(self):
        from .overlay import policy as pol
        d = pol.pdir()
        try:
            return tuple(sorted((f, os.path.getmtime(os.path.join(d, f))) for f in os.listdir(d)
                                if f.endswith(".json") and not f.startswith("usage-")))
        except OSError:
            return ()

    def policy(self, name):
        """(policy dict, None) | (None, None) when the key has no policy | (None, "bad") when its signature fails."""
        from .overlay import policy as pol
        mt = self._pol_mtimes()
        if mt != self._pol_mt:
            loaded = {}
            from . import keyhost
            pubs = keyhost.pinned_owner_pub() if keyhost.active() else None   # a key host verifies with the owner's pinned keys
            if not pubs:
                try:
                    from . import client
                    pubs = [client.identity()[2]]
                except Exception:
                    pubs = []
            for key, p in pol.all_policies().items():
                loaded[key] = p if any(pol.verify(p, pk) for pk in pubs) else "bad"
                if loaded[key] == "bad":
                    util.log("overlay policy for %s does not verify: every call with it is refused" % key)
            with self.lock:
                self.policies = loaded
                self._pol_mt = mt
        p = self.policies.get(name)
        if p is None:
            return None, None
        if p == "bad":
            return None, "bad"
        return p, None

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
        from . import keyhost
        if keyhost.active():   # a key host decrypts only the key a call uses (scrub_set adds that one itself)
            return []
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


# A strict session (lpws makes one for a sandboxed person's jailed commands): a placeholder is swapped only where a
# credential goes: the Authorization header, or a header / query parameter the key's policy names (lp key policy NAME
# --header X-Api-Key --query key). Anywhere else (a body, the path, free URL text, other headers) the request is refused:
# a value put there could come back to them through an API that stores or echoes what it is sent.
PROVIDER_CRED = {"anthropic": {"header": ["x-api-key"]}, "gemini": {"header": ["x-goog-api-key"], "query": ["key"]},
                 "google": {"header": ["x-goog-api-key"], "query": ["key"]}}


def cred_places(m):
    d = PROVIDER_CRED.get((m.get("provider") or "").lower(), {})
    hs = {"authorization"} | {h.lower() for h in (m.get("cred_headers") or []) + d.get("header", [])}
    qs = {q for q in (m.get("cred_query") or []) + d.get("query", [])}
    return hs, qs


def strict_misplaced(ph, m, url, headers, body):
    """Why this placeholder is in a place a strict session does not swap (None: only in credential places)."""
    hs, qs = cred_places(m)
    if body and ph.encode() in body:
        return "the request body"
    for k, v in headers:
        if ph in v and k.lower() not in hs:
            return "the %s header" % k
    path, _, q = url.partition("?")
    if ph in path:
        return "the URL path"
    for part in q.split("&") if q else []:
        k, _, v = part.partition("=")
        if ph in part and (urllib.parse.unquote(k) not in qs or urllib.parse.unquote_plus(v) != ph):
            return "the query (%s)" % urllib.parse.unquote(k)[:40]
    for k, v in headers:
        if ph in v and k.lower() in hs:
            # the whole value, or a scheme and the placeholder ("Bearer lp_sealed_..."): nothing else around it
            if not re.fullmatch(r"(?:[A-Za-z][A-Za-z0-9_-]{0,20} )?" + re.escape(ph), v.strip()):
                return "the %s header (with other text)" % k
    return None


def _pack_in_scope(scope, pack):
    """--packs check on one pack id: space/pack, @handle/pack, a bare name and the folder path of a pack all match it."""
    from . import packs
    return packs.scope_ok(scope, pack)


def local_policy_ok(st, name, m, host, pack):
    if not m.get("hosts"):
        return "key %s has no allowed hosts (lp key policy %s --hosts api.example.com)" % (name, name)
    if not host_allowed(host, m.get("hosts")):
        return None  # not allowed: placeholder is left as-is
    if m.get("packs") and not _pack_in_scope(m["packs"], pack):
        return "key %s is not allowed for pack %s" % (name, pack or "-")
    if not st.check_rate(name, m.get("rate") or 0):
        return "key %s rate limit (%d/min) reached" % (name, m.get("rate"))
    return True


def mock_target(session, host):
    """The local mock base URL this session routes `host` to (lp run --mock HOST=URL), or None."""
    for pat, base in ((session or {}).get("mocks") or {}).items():
        if _host_match(host, pat):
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


def overlay_gate(st, name, who, method, host, target, headers, body):
    """Check one call against the key's overlay policy. Returns None (no policy) or a decision dict; an allowed decision
    has its quota already reserved (see overlay_release)."""
    from .overlay import catalog, engine, policy as pol
    p, bad = st.policy(name)
    if bad:
        return {"decision": "deny", "status": 403, "rule": "policy-signature", "op": None, "path_tpl": None, "params": [],
                "groups": [], "tags": [], "canonical": None, "money": 0,
                "message": "the overlay policy for this key does not verify on the owner's machine; nothing is sent"}
    if p is None:
        return None
    cat = catalog.load(p.get("provider"))
    now = _now()
    day = pol.utc_day(now)
    with st.qlock:
        usage = st.usage.get(name, who, day)
        d = engine.evaluate(p, cat, who, engine.Req(method, target, headers, body, host), now, usage)
        if d["decision"] == "allow":
            st.usage.add(name, who, day, calls=1, money=d.get("money") or 0)
            d["_day"] = day
    return d


def overlay_release(st, name, who, d, status):
    """The provider refused a money-out call: give its amount back to the day's quota."""
    if d and d.get("_day") and d.get("money") and not (200 <= status < 300):
        st.usage.add(name, who, d["_day"], money=-d["money"])


def classify_call(st, name, method, host, target, headers, body):
    """path template, op, group, param names for the call log when a key has no policy (best effort, never raises)."""
    try:
        from .overlay import catalog, engine, policy as pol
        m = st.meta.get(name) or {}
        pid = (m.get("provider") or "").lower()
        cat = catalog.load(pid) if pid else None
        if cat is None:
            cat = catalog.load(catalog.for_host(host))
        n = engine.Norm(engine.Req(method, target, headers, body, host))
        op, tags, groups = engine.classify(cat, n)
        return {"op": op and op.get("op"), "path_tpl": engine.describe(n, op), "params": sorted(n.params), "groups": groups}
    except Exception:
        return {"op": None, "path_tpl": None, "params": [], "groups": []}


def cap_decision(c):
    """A spend/quota cap refusal (lp/caps.py) in the call log's decision shape."""
    return {"decision": "quota", "rule": c.rule_name, "op": None, "path_tpl": None, "params": [], "groups": []}


def log_call(st, name, who, method, host, d, status, req_bytes, resp_bytes, t0, grant=None, via=None, info=None):
    try:
        from .overlay import calllog
        d = d or {}
        info = info or {}
        groups = d.get("groups") if d else info.get("groups")
        calllog.record(key=name, grant=grant, who=who, via=via, method=method, host=(host or "").lower(),
                       op=d.get("op") if d else info.get("op"), group=(groups or [None])[0],
                       path_tpl=d.get("path_tpl") if d else info.get("path_tpl"),
                       params=d.get("params") if d else info.get("params"), status=status, req_bytes=req_bytes,
                       resp_bytes=resp_bytes, ms=int((time.time() - t0) * 1000),
                       decision=d["decision"] if d else ("error" if status == 502 else "allow"),
                       rule=d.get("rule") if d else None)
    except Exception as e:
        util.log("call log write failed: %s" % type(e).__name__)


MOCK_KEY = re.compile(r"(?:sk|rk)_test_lpmock_[A-Za-z0-9]+|sk-lpmock-[A-Za-z0-9]+|re_lpmock_[A-Za-z0-9]+|SG\.lpmock\.[A-Za-z0-9]+|lpmock_[a-z]+_[A-Za-z0-9]+")
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _mock_denied(rule, msg):
    body = json.dumps({"error": {"type": "logicpacks_mock_guard", "code": rule, "message": "LogicPacks keyd: " + msg}}).encode()
    return 403, "Forbidden", [("Content-Type", "application/json"), ("X-LogicPacks-Rule", rule)], body


def mock_route(session, host):
    """Port of the local mock this session routes `host` to (lp up / lp open with mocks), else None."""
    m = (session or {}).get("mock") or {}
    return m.get((host or "").lower().split(":")[0])


def mock_ports(st):
    out = set()
    for s in list(st.sessions.values()):
        out.update(int(p) for p in ((s.get("mock") or {}).values()))
    return out


MOCK_KEY_I = re.compile(MOCK_KEY.pattern, re.I)


def _mock_views(text):
    """The text plus its percent-decoded form (once and twice)."""
    t = text or ""
    out = [t]
    for _ in range(2):
        try:
            t = urllib.parse.unquote_plus(t)
        except Exception:
            break
        out.append(t)
    return out


def has_mock_key(path, headers, body):
    """A LogicPacks mock key anywhere in the request: as written, percent-encoded, any letter case, or inside
    Authorization: Basic base64(key:)."""
    for v in _mock_views(path):
        if MOCK_KEY_I.search(v):
            return True
    for k, v in headers:
        v = v or ""
        if any(MOCK_KEY_I.search(x) for x in _mock_views(v)):
            return True
        if k.lower() in ("authorization", "proxy-authorization") and v.lower().startswith("basic "):
            try:
                if MOCK_KEY_I.search(base64.b64decode(v.split(None, 1)[1] + "==").decode("latin-1")):
                    return True
            except Exception:
                pass
    if body:
        txt = body.decode("latin-1", "replace")
        return any(MOCK_KEY_I.search(x) for x in _mock_views(txt))
    return False


def forward_to_mock(st, session, port, method, host, path, headers, body):
    """A mocked host: the request goes to the project's local mock (X-LogicPacks-Mock-Host says which API). Real keys are
    never sent there: a request carrying a vault placeholder is refused."""
    phs = [p for p in find_placeholders(path, headers, body) if st.by_placeholder(p)]
    if phs:
        util.log("mock-guard real-key-to-mock host=%s" % host)
        return _mock_denied("real-key-to-mock", "%s is mocked in this session, so a real key is not sent; use the mock key "
                                                "(.logicpacks/.env.lp)" % host)
    h2 = [(k, v) for k, v in httpio.hdel(headers, "X-LogicPacks-Mock-Host")] + [("X-LogicPacks-Mock-Host", host)]
    try:
        s, r, h, b = httpio.upstream(method, "http", "127.0.0.1", int(port), path, h2, body)
    except Exception as e:
        return 502, "Bad Gateway", [("Content-Type", "text/plain")], ("lp keyd: local mock unreachable on port %s: %s\n" % (port, e)).encode()
    util.log("mock-route host=%s port=%s status=%s" % (host, port, s))
    return s, r, h, b


def handle_request(st, session, method, scheme, host, port, path, headers, body):
    """Process one proxied request. Returns (status, reason, headers, body)."""
    st.reload()
    mt = mock_target(session, host)
    if mt:
        util.log("mock host=%s -> %s" % (host, mt))
        return handle_mock(mt, method, path, headers, body)
    full = "%s://%s:%d%s" % (scheme, host, port, path)
    mport = mock_route(session, host)
    if mport:
        return forward_to_mock(st, session, mport, method, host, path, headers, body)
    if host.lower() not in LOOPBACK and has_mock_key(path, headers, body):
        util.log("mock-guard mock-key-to-real-host host=%s" % host)
        return _mock_denied("mock-key-real-host", "a LogicPacks mock key is never sent to the real %s; run the app with "
                                                  "`logicpacks up` (mocks) or enter a real key" % host)
    if host.lower() in LOOPBACK and port in mock_ports(st) and find_placeholders(path, headers, body):
        util.log("mock-guard real-key-to-mock port=%s" % port)
        return _mock_denied("real-key-to-mock", "real keys are never sent to the local mock")
    phs = find_placeholders(path, headers, body)
    local_swaps, remote = [], {}
    unknown = [ph for ph in phs if not st.by_placeholder(ph)]
    if unknown and session is not None and host.lower() not in LOOPBACK:
        # a key that was here (own or shared) is gone: never send its placeholder to a third-party host
        util.log("unknown-placeholder host=%s n=%d" % (host, len(unknown)))
        body_ = json.dumps({"error": {"type": "logicpacks_access", "code": "key_not_available",
                                      "message": "LogicPacks: this request carries a key placeholder this machine no longer "
                                                 "knows: the key was removed, or its owner revoked or ended your access. "
                                                 "Nothing was sent to %s. See `logicpacks keys`; run with mocks: "
                                                 "logicpacks up --keys mock" % host}}).encode()
        return 403, "Forbidden", [("Content-Type", "application/json"), ("X-LogicPacks-Rule", "key-not-available")], body_
    for ph in phs:
        hit = st.by_placeholder(ph)
        if not hit:
            continue
        kind, name, m = hit
        if session is None:
            return 407, "Proxy Authentication Required", [("Content-Type", "text/plain")], b"lp keyd: run this through `lp run`\n"
        if (session.get("keys") or session.get("strict")) and name not in (session.get("keys") or []):
            continue   # a strict session with no names swaps nothing
        if kind != "own" and session.get("strict"):
            continue   # a strict session swaps the owner's own keys only
        if kind == "own" and session.get("strict"):
            where = strict_misplaced(ph, m, path, headers, body)
            if where:
                util.log("strict-refused key=%s host=%s in=%s" % (name, host, where))
                return 403, "Forbidden", [("Content-Type", "text/plain"), ("X-LogicPacks-Rule", "sealed-key-place")], \
                    ("lp keyd: the sealed key %s goes only in the Authorization header%s, not in %s. Nothing was sent.\n"
                     % (name, " (or %s)" % ", ".join(sorted(cred_places(m)[0] - {"authorization"}) + ["?" + q for q in sorted(cred_places(m)[1])])
                        if cred_places(m)[0] - {"authorization"} or cred_places(m)[1] else "", where)).encode()
        if kind == "own":
            ok = local_policy_ok(st, name, m, host, session.get("pack"))
            if ok is None:
                util.log("deny-host key=%s host=%s (placeholder left in place)" % (name, host))
                continue
            if ok is not True:
                return 403, "Forbidden", [("Content-Type", "text/plain")], ("lp keyd: %s\n" % ok).encode()
            why = plain_http_refusal(scheme, host, name)
            if why:
                util.log("plain-http-refused key=%s host=%s" % (name, host))
                return 403, "Forbidden", [("Content-Type", "text/plain"), ("X-LogicPacks-Rule", "https-only")], ("lp keyd: %s\n" % why).encode()
            local_swaps.append((ph, st.values.get(name, "")))
        else:
            if not host_allowed(host, m.get("hosts")):
                util.log("deny-host shared key=%s/%s host=%s" % (m.get("owner"), name, host))
                continue
            why = plain_http_refusal(scheme, host, name)
            if why:
                util.log("plain-http-refused shared key=%s/%s host=%s" % (m.get("owner"), name, host))
                return 403, "Forbidden", [("Content-Type", "text/plain"), ("X-LogicPacks-Rule", "https-only")], ("lp keyd: %s\n" % why).encode()
            remote.setdefault(m["owner"], []).append((ph, m))
    if remote and local_swaps or len(remote) > 1:
        return 400, "Bad Request", [], b"lp keyd: one request cannot mix keys from different owners\n"
    if remote:
        owner, items = list(remote.items())[0]
        if len(items) > 1:
            return 400, "Bad Request", [], b"lp keyd: one shared key per request\n"
        return relay_out(st, session, items[0][1], method, full, headers, body)
    gates = []
    t0 = time.time()
    if local_swaps:
        from .overlay import engine
        for ph, _ in local_swaps:
            kname = st.by_placeholder(ph)[1]
            d = overlay_gate(st, kname, "self", method, host, path, headers, body)
            gates.append((kname, d))
            if d and d["decision"] != "allow":
                for k2, d2 in gates[:-1]:
                    if d2 and d2.get("_day"):
                        st.usage.add(k2, "self", d2["_day"], calls=-1, money=-(d2.get("money") or 0))
                log_call(st, kname, "self", method, host, d, d["status"], len(body or b""), 0, t0)
                util.log("overlay %s key=%s host=%s rule=%s" % (d["decision"], kname, host, d["rule"]))
                return engine.denial_response(d)
            if d and d.get("canonical"):
                path = d["canonical"]
    capt = []
    if local_swaps:
        from . import caps
        for ph, _ in local_swaps:
            kname = st.by_placeholder(ph)[1]
            c = caps.check(kname, "self", method, host, path, headers, body, owner=util.config().get("handle"))
            if c is not None and not c.allowed:
                for t in capt:
                    t.release()
                for k2, d2 in gates:
                    if d2 and d2.get("_day"):
                        st.usage.add(k2, "self", d2["_day"], calls=-1, money=-(d2.get("money") or 0))
                s_, r_, h_, b_ = c.response()
                log_call(st, kname, "self", method, host, cap_decision(c), s_, len(body or b""), len(b_), t0)
                util.log("cap-stop key=%s who=self rule=%s" % (c.key, c.rule_name))
                return s_, r_, h_, b_
            if c is not None:
                capt.append(c)
    vals = scrub_set(st.own_values(), [(v, p) for p, v in local_swaps])
    if local_swaps:
        path2, headers2, body2 = apply_swaps(path, headers, body, local_swaps)
        util.log("swap keys=%s host=%s pack=%s" % (",".join(sorted(st.by_placeholder(p)[1] for p, _ in local_swaps)), host,
                                                     session.get("pack") if session else "-"))
    else:
        path2, headers2, body2 = path, headers, body
    if vals:   # the answer is scrubbed: ask for it plain (it is decoded below if the host compresses anyway)
        headers2 = httpio.hdel(headers2, "Accept-Encoding") + [("Accept-Encoding", "identity")]
    try:
        s, r, h, b = httpio.upstream(method, scheme, host, port, path2, headers2, body2)
    except Exception as e:
        for kname, d in gates:
            log_call(st, kname, "self", method, host, d, 502, len(body or b""), 0, t0,
                     info=None if d else classify_call(st, kname, method, host, path, headers, body))
        for t in capt:
            t.release()
        return 502, "Bad Gateway", [("Content-Type", "text/plain")], ("lp keyd: upstream error: %s\n" % e).encode()
    raw_len, refused = len(b or b""), None
    if vals:
        try:
            h, b = decode_body(h, b)
        except Undecodable as e:
            refused = encoded_refusal(host, e)
    for kname, d in gates:
        overlay_release(st, kname, "self", d, s)
        log_call(st, kname, "self", method, host, d, s, len(body or b""), raw_len, t0,
                 info=None if d else classify_call(st, kname, method, host, path, headers, body))
    for t in capt:
        t.meter.feed(b or b"")   # decoded when it could be (usage in a compressed answer is now counted too)
        t.settle(s)
    if refused:
        return refused
    return s, r, scrub_headers(h, vals), scrub(b, vals)


def relay_out(st, session, m, method, url, headers, body):
    """Teammate side: get a ticket from the registry and send the request through the owner's tunnel. Asks for relay v2
    (streamed body); an older owner keyd answers v1 (base64 JSON) and that still works."""
    from . import client
    host_url = m.get("host_url")
    if not host_url:
        return 503, "Service Unavailable", [], ("lp keyd: %s has no key host online (ask them to run lp host up). Shared keys "
                                                "work only while the owner's machine is on.\n" % m["owner"]).encode()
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
    t0 = time.time()
    try:
        conn, resp = httpio.upstream_open("POST", u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                          "/v1/relay?stream=1", [("Content-Type", "application/json"),
                                                                 ("User-Agent", "lp-keyd/1.0")], payload, timeout=90)
    except Exception as e:
        return 502, "Bad Gateway", [], ("lp keyd: owner's key host unreachable: %s\n" % e).encode()
    ctype = (resp.getheader("Content-Type") or "").lower()
    try:
        if resp.status == 200 and ctype.startswith(RELAY_STREAM_TYPE):
            buf = b""
            while b"\n" not in buf and len(buf) < 1024 * 1024:
                c = resp.read1(65536)
                if not c:
                    break
                buf += c
            head, _, rest = buf.partition(b"\n")
            meta = json.loads(head.decode())
            status, reason, hdrs = meta["status"], meta.get("reason", ""), [tuple(x) for x in meta["headers"]]
            _mirror(m, method, url, status, hdrs, t0)
            util.log("relay-out key=%s/%s status=%s stream" % (m["owner"], m["name"], status))

            def body_iter():
                if rest:
                    yield rest
                for c in httpio.iter_body(conn, resp):
                    yield c
            return status, reason, hdrs, body_iter()
        b = resp.read()
    except Exception:
        conn.close()
        return 502, "Bad Gateway", [], b"lp keyd: bad relay response\n"
    conn.close()
    if resp.status != 200:
        return relay_refusal(m, resp.status, resp.reason, b)
    try:
        out = json.loads(b.decode())
        util.log("relay-out key=%s/%s status=%s" % (m["owner"], m["name"], out["status"]))
        hdrs = [tuple(x) for x in out["headers"]]
        _mirror(m, method, url, out["status"], hdrs, t0)
        return out["status"], out.get("reason", ""), hdrs, base64.b64decode(out["body"])
    except Exception:
        return 502, "Bad Gateway", [], b"lp keyd: bad relay response\n"


def relay_refusal(m, status, reason, b):
    """The owner's keyd refused before the call (grant expired/revoked, bad ticket): a provider-shaped JSON error the
    dev's agent can read, with a plain next step."""
    try:
        err = json.loads(b.decode() or "{}")
    except Exception:
        err = {"error": b.decode("utf-8", "replace").strip()[:300]}
    msg = err.get("error") if isinstance(err.get("error"), str) else ((err.get("error") or {}).get("message") or "refused")
    code = err.get("code") or ("grant_expired" if "expired" in msg else ("grant_revoked" if "revoked" in msg else "relay_refused"))
    hint = {"grant_expired": "your access to %s from @%s has expired; ask them for a new link, or run with mocks (logicpacks up --keys mock)",
            "grant_revoked": "@%s revoked your access to %s; ask them if that is a mistake, or run with mocks (logicpacks up --keys mock)"}
    if code == "grant_expired":
        text = hint[code] % (m["name"], m["owner"])
    elif code == "grant_revoked":
        text = hint[code] % (m["owner"], m["name"])
    else:
        text = "@%s's key host refused the call: %s" % (m["owner"], msg)
    body = json.dumps({"error": {"type": "logicpacks_access", "code": code, "message": "LogicPacks: " + text}}).encode()
    return status, reason, [("Content-Type", "application/json"), ("X-LogicPacks-Rule", code.replace("_", "-"))], body


def _mirror(m, method, url, status, hdrs, t0):
    """Dev side: my own copy of the calls I made with someone else's key (same shape as the owner's log, who=self)."""
    try:
        from .overlay import calllog, catalog, engine
        u = urllib.parse.urlsplit(url)
        n = engine.Norm(engine.Req(method, (u.path or "/") + ("?" + u.query if u.query else ""), [], b"", u.hostname))
        cat = catalog.load(catalog.for_host(u.hostname))
        op, tags, groups = engine.classify(cat, n)
        rule = httpio.hget(hdrs, "X-LogicPacks-Rule")
        calllog.record(key=m["name"], who="self", via="@%s" % m["owner"], method=method, host=(u.hostname or "").lower(),
                       op=op and op.get("op"), group=(groups or [None])[0], path_tpl=engine.describe(n, op), params=[],
                       status=status, ms=int((time.time() - t0) * 1000),
                       decision=("deny" if rule and status >= 400 else "allow"), rule=rule)
    except Exception:
        pass


RELAY_STREAM_TYPE = "application/x-lp-relay-stream"


def revoked_set(st):
    """Registry revocations for my grants (cached 15 s). Local grants.json is the primary, immediate source."""
    ts, s = st.revoked_cache
    if time.time() - ts < 15:
        return s
    from . import keyhost
    if keyhost.active():   # a key host cannot sign as the owner: ask the registry per grant id (public status, cached)
        s = {gid for gid in st.grants if keyhost.host_revoked(gid)}
        st.revoked_cache = (time.time(), s)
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
    from . import client, ed25519, keyhost, simple
    if keyhost.active():
        rec = keyhost.host_adopt(gid)
        if rec:
            st.reload(force=True)
        return rec
    try:
        given = client.Registry(timeout=10).get("/v1/grants", auth=True).get("given", [])
    except Exception:
        return None
    g = next((x for x in given if x["id"] == gid), None)
    if g and not g.get("revoked") and g.get("link") and g.get("link_sig"):
        from . import identity as idn   # a grant made when someone redeemed my key link: needs MY pre-signature on the link
        return idn.adopt_link_grant(st, gid, g)
    if not g or g.get("revoked") or not g.get("invite") or not g.get("owner_sig"):
        return None
    from . import keycmds
    if keycmds.sent_invite_revoked(g["invite"]):   # I revoked this key for them before they accepted (e2e r2)
        util.log("refused grant %s: invite %s was revoked by the owner" % (gid, g["invite"]))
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


class RelayResp:
    """A relayed upstream response: status, reason, headers and the body as an iterator of (already scrubbed) chunks."""

    def __init__(self, status, reason, headers, chunks):
        self.status, self.reason, self.headers, self.chunks = status, reason, headers, chunks

    def v1(self):
        try:
            body = b"".join(self.chunks)
        except Undecodable as e:
            s, r, h, body = encoded_refusal("upstream", e)
            return {"status": s, "reason": r, "headers": h, "body": base64.b64encode(body).decode()}
        return {"status": self.status, "reason": self.reason, "headers": self.headers,
                "body": base64.b64encode(body).decode()}


def handle_relay(st, data, stream=False):
    """See _handle_relay. On a key host the call's ticket travels with it to the sealer (managed: no ticket, no data key)."""
    from . import keyhost
    keyhost.CALL.ticket = data.get("ticket")
    try:
        return _handle_relay(st, data, stream)
    finally:
        keyhost.CALL.ticket = None


def _handle_relay(st, data, stream=False):
    """Owner side: verify the ticket + local grant + policy + overlay rules, inject the key, forward, scrub.
    Returns (code, dict) for refusals; (200, dict) relay v1; (200, RelayResp) when stream=True."""
    from . import client
    from .overlay import engine
    st.reload()
    claims = client.verify_ticket(data.get("ticket", ""), client.registry_pub())
    if not claims:
        return 403, {"error": "bad ticket signature"}
    me = util.config().get("handle")
    if claims.get("owner") != me:
        return 403, {"error": "ticket is for another owner"}
    now = _now()
    g = st.grants.get(claims.get("grant"))
    if not g:
        g = adopt_grant(st, claims.get("grant"))
    if not g or g.get("revoked"):
        _log_refusal(st, claims, data, "grant-revoked")
        return 403, {"error": "grant revoked or unknown on the owner's machine", "code": "grant_revoked"}
    if g.get("exp", 0) <= now:
        _log_refusal(st, claims, data, "grant-expired")
        return 403, {"error": "grant expired", "code": "grant_expired"}
    if claims.get("exp", 0) <= now:
        return 403, {"error": "ticket expired"}
    if g.get("grantee") not in [claims.get("grantee")] + list(claims.get("devices") or []) or g.get("key") != claims.get("key"):
        return 403, {"error": "ticket does not match the grant"}
    if g.get("pack") and claims.get("pack") != g["pack"]:
        return 403, {"error": "grant is limited to pack %s" % g["pack"]}
    if claims.get("grant") in revoked_set(st):
        _log_refusal(st, claims, data, "grant-revoked")
        return 403, {"error": "grant revoked", "code": "grant_revoked"}
    name = claims["key"]
    m = st.meta.get(name)
    if not m or name not in st.values:
        return 410, {"error": "key %s no longer exists" % name}
    u = urllib.parse.urlsplit(data.get("url", ""))
    if u.scheme not in ("http", "https") or not u.hostname:
        return 400, {"error": "bad url"}
    if not host_allowed(u.hostname, m.get("hosts")):
        return 403, {"error": "host %s not allowed for %s" % (u.hostname, name)}
    why = plain_http_refusal(u.scheme, u.hostname, name)
    if why:      # an older teammate's keyd may still relay http://: the owner's side refuses it too
        _log_refusal(st, claims, data, "https-only")
        return 403, {"error": why, "code": "https_only"}
    if m.get("packs") and not _pack_in_scope(m["packs"], claims.get("pack")):
        return 403, {"error": "pack not allowed for %s" % name}
    if not st.check_rate(name, m.get("rate") or 0):
        return 429, {"error": "rate limit"}
    headers = [(k, v) for k, v in data.get("headers") or []]
    try:
        body = base64.b64decode(data.get("body") or "")
    except Exception:
        return 400, {"error": "bad body"}
    method = str(data.get("method") or "GET").upper()
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    phs = find_placeholders(path, headers, body)
    if phs - {m["placeholder"]}:
        return 403, {"error": "request carries placeholders the ticket does not cover"}
    from . import identity as idn
    who = grantee_who(claims["grantee"])
    t0 = time.time()
    deny = idn.overlay_gate(g, method, u, claims, m, headers=headers, body=body, target=path)
    if deny:
        rule = (deny.get("error") or {}).get("rule") or "profile"
        info = classify_call(st, name, method, u.hostname, path, headers, body)
        b = json.dumps(deny).encode()
        log_call(st, name, who, method, u.hostname, dict(info, decision="deny", rule=rule), 403, len(body), len(b), t0,
                 grant=claims.get("grant"))
        resp = RelayResp(403, "Forbidden", [("Content-Type", "application/json"), ("X-LogicPacks-Rule", rule)], iter([b]))
        return 200, (resp if stream else resp.v1())
    d = overlay_gate(st, name, who, method, u.hostname, path, headers, body)
    info = None if d else classify_call(st, name, method, u.hostname, path, headers, body)
    if d and d["decision"] != "allow":
        s, r, h, b = engine.denial_response(d, owner=me)
        log_call(st, name, who, method, u.hostname, d, s, len(body), len(b), t0, grant=claims.get("grant"))
        util.log("relay-in overlay %s key=%s grantee=%s rule=%s ticket=%s" % (d["decision"], name, claims["grantee"], d["rule"],
                                                                              claims["id"]))
        resp = RelayResp(s, r, h, iter([b]))
        return 200, (resp if stream else resp.v1())
    from . import caps
    cap = caps.check(name, who, method, u.hostname, path, headers, body, owner=me)
    if cap is not None and not cap.allowed:
        overlay_release(st, name, who, d, 429)
        if d and d.get("_day"):
            st.usage.add(name, who, d["_day"], calls=-1)
        s, r, h, b = cap.response()
        log_call(st, name, who, method, u.hostname, cap_decision(cap), s, len(body), len(b), t0, grant=claims.get("grant"))
        util.log("cap-stop key=%s grantee=%s rule=%s ticket=%s" % (name, claims["grantee"], cap.rule_name, claims["id"]))
        resp = RelayResp(s, r, h, iter([b]))
        return 200, (resp if stream else resp.v1())
    if d and d.get("canonical"):
        path = d["canonical"]
    path, headers, body2 = apply_swaps(path, headers, body, [(m["placeholder"], st.values[name])])
    headers = httpio.hdel(headers, "Accept-Encoding") + [("Accept-Encoding", "identity")]
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        conn, up = httpio.upstream_open(method, u.scheme, u.hostname, port, path, headers, body2)
    except Exception as e:
        overlay_release(st, name, who, d, 502)
        if cap is not None:
            cap.release()
        log_call(st, name, who, method, u.hostname, d, 502, len(body), 0, t0, grant=claims.get("grant"), info=info)
        return 502, {"error": "upstream: %s" % str(e).replace(st.values[name], m["placeholder"])}
    del body2
    vals = scrub_set(st.own_values(), [(st.values[name], m["placeholder"])])
    s, r, h = up.status, up.reason, scrub_headers(list(up.getheaders()), vals)
    overlay_release(st, name, who, d, s)
    ce = content_coding(h)
    try:
        check_codings(h)
    except Undecodable as e:   # nothing of this body goes to the grantee
        conn.close()
        if cap is not None:
            cap.settle(s)
        log_call(st, name, who, method, u.hostname, d, s, len(body), 0, t0, grant=claims.get("grant"), info=info)
        rs, rr, rh, rb = encoded_refusal(u.hostname, e)
        resp = RelayResp(rs, rr, rh, iter([rb]))
        return 200, (resp if stream else resp.v1())
    if ce:
        h = plain_headers(h)
    util.log("relay-in key=%s grantee=%s host=%s status=%d ticket=%s" % (name, claims["grantee"], u.hostname, s, claims["id"]))
    counter = {"n": 0}

    def raw():
        for c in httpio.iter_body(conn, up):
            counter["n"] += len(c)
            if cap is not None:
                cap.meter.feed(c)
            yield c

    def chunks():
        try:
            for out in decode_scrub_chunks(raw(), ce, vals):
                yield out
        except Undecodable as e:   # corrupt mid-stream: the rest is not sent; v1 answers 502, a stream is cut off
            util.log("encoded-response cut host=%s: %s" % (u.hostname, e))
            raise
        finally:
            conn.close()
            if cap is not None:
                cap.settle(s)
            log_call(st, name, who, method, u.hostname, d, s, len(body), counter["n"], t0, grant=claims.get("grant"), info=info)
    resp = RelayResp(s, r, h, chunks())
    return 200, (resp if stream else resp.v1())


def grantee_who(grantee):
    """'@handle' for an account, '~id' for a device principal (never '@~id')."""
    g = str(grantee or "").strip().lower()
    return g if g.startswith("~") else "@" + g.lstrip("@")


def _log_refusal(st, claims, data, rule):
    """A relay call refused before the overlay ran (expired or revoked grant): still one row in the owner's call log."""
    try:
        name = claims.get("key")
        if not name or name not in st.meta:
            return
        u = urllib.parse.urlsplit(data.get("url", ""))
        target = (u.path or "/") + ("?" + u.query if u.query else "")
        try:
            body = base64.b64decode(data.get("body") or "")
        except Exception:
            body = b""
        method = str(data.get("method") or "GET").upper()
        info = classify_call(st, name, method, u.hostname or "", target, [tuple(x) for x in data.get("headers") or []], body)
        log_call(st, name, grantee_who(claims.get("grantee")), method, u.hostname, dict(info, decision="deny", rule=rule),
                 403, len(body), 0, time.time(), grant=claims.get("grant"))
    except Exception:
        pass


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
    if plain_http_refusal(u.scheme, u.hostname, name):     # the URL is the secret: never in cleartext
        return {"ok": False, "error": "webhook %s is not https: keyd sends it over https only" % name}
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


def internal_error(e):
    util.log("proxy internal error %s" % type(e).__name__)
    body = json.dumps({"error": {"type": "logicpacks_keyd_error", "code": "keyd_internal",
                                 "message": "LogicPacks keyd could not handle this request (%s); see logicpacks doctor and "
                                            "~/.logicpacks/keyd.log" % type(e).__name__}}).encode()
    return 502, "Bad Gateway", [("Content-Type", "application/json")], body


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
            if target.split("?")[0] == "/_lp/ui" or target.startswith("/_lp/ui/"):
                from .overlay import ui
                code, h, b = ui.handle(method, target, headers, self.server.server_address[1])
                return httpio.write_response(self.wfile, code, "OK" if code < 400 else "Error", h, b)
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
            try:
                s, r, h, b = handle_request(st, sess, method, "http", u.hostname, u.port or 80, path, httpio.hdel(headers, "Proxy-Authorization"), body)
            except (BadRequest, OSError, socket.timeout):
                raise
            except Exception as e:   # never drop the connection silently: the agent gets a readable error
                s, r, h, b = internal_error(e)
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
        intercept = False
        if sess is not None and (mock_target(sess, host) or mock_route(sess, host)
                                 or host.lower() in [h.lower() for h in sess.get("mock_guard") or []]):
            intercept = True
        elif sess is not None:
            for name in (sess.get("keys") if sess.get("keys") or sess.get("strict") else list(st.meta) + [r["name"] for r in st.remote.values()]):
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
                    if (u.hostname or "").lower() != host.lower():
                        httpio.simple(wf, 421, "Misdirected Request", "lp keyd: this connection is for %s only" % host)
                        break
                    target2 = (u.path or "/") + ("?" + u.query if u.query else "")
                elif not target2.startswith("/"):
                    httpio.simple(wf, 400, "Bad Request", "lp keyd: origin-form target expected")
                    break
                # the Host is the one the connection was opened (and its keys checked) for: a request inside it never goes
                # to another host on the same address (shared front doors route by Host)
                hh = [v for k, v in h2 if k.lower() == "host"]
                want = {host.lower(), "%s:%d" % (host.lower(), port)}
                if len(hh) > 1 or hh and hh[0].strip().lower() not in want:
                    util.log("host-mismatch connect=%s host=%s" % (host, hh[:2]))
                    httpio.simple(wf, 421, "Misdirected Request", "lp keyd: this connection is for %s only" % host)
                    break
                h2 = [(k, v) for k, v in h2 if k.lower() != "host"] + [("Host", host if port == 443 else "%s:%d" % (host, port))]
                try:
                    s, r, h, b = handle_request(st, sess, method, "https", host, port, target2, h2, body)
                except (BadRequest, OSError, socket.timeout):
                    raise
                except Exception as e:
                    s, r, h, b = internal_error(e)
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
        if not hmac.compare_digest(str(httpio.hget(headers, "X-LP-Control") or "").encode(), self.server.control.encode()):
            try:   # drain the request first: on Windows, closing with unread data resets the connection before the 403 arrives
                httpio.read_body(self.rfile, headers)
            except (BadRequest, OSError, ValueError):
                pass
            return httpio.simple(self.wfile, 403, "Forbidden", "lp keyd: control secret required")
        body = httpio.read_body(self.rfile, headers)
        data = json.loads(body.decode() or "{}") if body else {}
        path = target.split("?")[0]
        out = {}
        if path == "/_lp/status":
            st.reload()
            out = {"ok": True, "pid": os.getpid(), "keys": sorted(st.meta), "shared_in": len(st.remote),
                   "grants_out": len(st.grants), "sessions": len(st.sessions), "version": __version__,
                   "overlay": OVERLAY_VERSION, "relay": 2, "strict": 1,
                   "idle_secs": int(time.time() - getattr(st, "last_activity", time.time()))}
        elif path == "/_lp/session" and method == "POST":
            sid = secrets.token_hex(16)
            st.sessions[sid] = {"keys": data.get("keys") or [], "pack": data.get("pack"), "space": data.get("space"),
                                "mocks": {str(k): str(v) for k, v in (data.get("mocks") or {}).items()}, "created": time.time(),
                                "mock": {str(h).lower(): int(p) for h, p in (data.get("mock") or {}).items()},
                                "mock_guard": [str(h).lower() for h in data.get("mock_guard") or []],
                                "strict": bool(data.get("strict"))}
            if data.get("strict"):   # no mocks, packs or shared keys in a strict session: only the owner's keys it names
                st.sessions[sid].update(mocks={}, mock={}, mock_guard=[], pack=None)
            out = {"session": sid, "strict": bool(data.get("strict"))}
        elif path == "/_lp/session" and method == "DELETE":
            st.sessions.pop(data.get("session"), None)
            out = {"ok": True}
        elif path == "/_lp/reload":
            st.reload(force=True)
            st.tickets.clear()
            out = {"ok": True}
        elif path == "/_lp/ui-token" and method == "POST":
            from .overlay import ui
            out = {"token": ui.new_token(), "port": self.server.server_address[1]}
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
            from . import keyhost
            route, _, qs = target.partition("?")
            stream = "stream=1" in qs.split("&")
            if route.startswith("/v1/host/") and keyhost.active():
                code, out = keyhost.handle_control(method, target, headers, body)
            elif route == "/v1/health":
                code, out = 200, {"ok": True, "service": "lp-keyd-relay", "owner": util.config().get("handle"), "relay": 2}
            elif method == "POST" and route == "/v1/relay":
                try:
                    code, out = handle_relay(st, json.loads(body.decode()), stream=stream)
                except ValueError:
                    code, out = 400, {"error": "bad json"}
            else:
                code, out = 404, {"error": "not found"}
            if isinstance(out, RelayResp):
                head = json.dumps({"status": out.status, "reason": out.reason, "headers": out.headers}).encode() + b"\n"

                def body_iter():
                    try:
                        yield head
                        for c in out.chunks:
                            yield c
                    finally:
                        close = getattr(out.chunks, "close", None)
                        if close:
                            close()
                try:
                    httpio.write_response(self.wfile, 200, "OK", [("Content-Type", RELAY_STREAM_TYPE),
                                                                  ("Cache-Control", "no-store, no-transform"),
                                                                  ("X-Accel-Buffering", "no")], body_iter())
                except Undecodable:
                    self.connection.close()   # no closing chunk: the grantee sees a cut stream, not a complete one
                return
            httpio.write_response(self.wfile, code, "OK" if code == 200 else "Error", [("Content-Type", "application/json")],
                                  json.dumps(out).encode())
        except (BadRequest, OSError):
            pass


_BUSY = threading.Lock()


class TServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Counts the requests in flight (st.busy): an on-demand keyd stops only when none is running, and waits for the ones
    accepted just before it stopped (their threads are daemon threads: the process exit would cut them off mid-answer)."""
    daemon_threads = True
    allow_reuse_address = not util.IS_WIN

    def _count(self, n):
        st = getattr(self, "st", None)
        if st is None:
            return
        with _BUSY:
            st.busy = getattr(st, "busy", 0) + n
            st.last_activity = time.time()

    def process_request(self, request, client_address):
        self._count(1)
        try:
            return super().process_request(request, client_address)
        except BaseException:
            self._count(-1)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._count(-1)      # a long call (a stream longer than the idle time) counts as activity until it ends


def idle_due(st, idle, now=None):
    """True when an on-demand keyd may stop: nothing in flight and no request for `idle` seconds."""
    now = time.time() if now is None else now
    return not getattr(st, "busy", 0) and now - st.last_activity > idle


def drain(st, secs=30.0, clock=time.time, sleep=time.sleep):
    """Wait (up to secs) until the requests already accepted have been answered; True when none is left."""
    end = clock() + secs
    while getattr(st, "busy", 0) > 0:
        if clock() >= end:
            return False
        sleep(0.05)
    return True


def close_listeners(*servers):
    """Stop accepting and close the listening sockets (the calls already accepted keep their own sockets). Without this
    a stopping keyd held its ports while it drained: a new keyd could not bind them and a connect hung unanswered."""
    for s in servers:
        try:
            s.shutdown()         # returns at once when its loop already ended
        except Exception:
            pass
    for s in servers:            # closed only once none accepts any more, in the order given (the proxy last: clients
        try:                     # probe it, so when it refuses the relay's port is free too)
            s.server_close()
        except Exception:
            pass


def _host_active():
    h = util.load_json(util.path("host.json")) or {}
    pid = h.get("pid")
    if not h:
        return False
    if not pid:
        return True   # a named tunnel run elsewhere: keep serving
    return util.pid_alive(pid)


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
    """(proxy, relay). The default home uses 7480/7481. Another LP_HOME without LP_KEYD_PORT/LP_RELAY_PORT gets its own
    stable pair (derived from the home path), so a second home never takes the real keyd's ports or refuses to start."""
    pe, re_ = os.environ.get("LP_KEYD_PORT"), os.environ.get("LP_RELAY_PORT")
    if pe or re_ or is_default_home():
        return (int(pe or DEFAULT_PROXY_PORT), int(re_ or DEFAULT_RELAY_PORT))
    base = 20000 + (int(hashlib.sha256(os.path.realpath(util.home()).encode()).hexdigest(), 16) % 10000) * 2
    return (base, base + 1)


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
                if idle_due(st, idle) and not _host_active():
                    util.log("keyd idle %ds: stopping (on-demand)" % idle)
                    shutdown()
                    return
        threading.Thread(target=watchdog, daemon=True).start()
    if block:
        interrupted = False
        try:
            proxy.serve_forever()
        except KeyboardInterrupt:
            interrupted = True   # Ctrl+C on a foreground `lp keyd run`: exit now, do not wait for open connections
            raise
        finally:
            close_listeners(relay, proxy)   # free both ports first: a new keyd (restart, update) can bind them at once
            if not interrupted:
                drain(st)    # answer the calls accepted before the stop, then exit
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
    return util.lp_command()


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
    try:
        subprocess.Popen(lp_command() + ["keyd", "run"], stdout=out, stderr=out, stdin=subprocess.DEVNULL, env=env, **kw)
    finally:
        out.close()   # the child has its own handle; ours would keep keyd.out locked on Windows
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


WIN_LAUNCHER = """# written by `logicpacks keyd install --at-login`; the scheduled task (or Startup entry) runs it with pythonw.exe: no window
import os
import sys
os.environ.update(%(env)r)
sys.path[:0] = %(path)r
from lp.cli import main
sys.exit(main(["keyd", "run"]))
"""


def _pythonw(exe):
    """pythonw.exe next to python.exe (no console window at login), else the same interpreter."""
    import ntpath   # Windows paths, also when this runs under test elsewhere
    d, f = ntpath.split(exe)
    if f.lower() == "python.exe" and os.path.exists(ntpath.join(d, "pythonw.exe")):
        return ntpath.join(d, "pythonw.exe")
    return exe


def windows_launcher(cmd, env=None):
    """Body of keyd-task.pyw: the environment (LP_HOME, ports, PYTHONPATH) lives in the file, so the task's command line
    stays short (schtasks /TR is limited to 261 characters) and never goes through cmd.exe quoting."""
    env = dict(env if env is not None else service_env())
    if len(cmd) > 1 and cmd[1] != "-m":   # lp.pyz: import lp from the zip
        path = [cmd[1]]
    else:
        path = [x for x in (env.get("PYTHONPATH") or "").split(os.pathsep) if x]
    return WIN_LAUNCHER % {"env": env, "path": path}


def windows_startup_file():
    """Fallback when Task Scheduler refuses (some locked-down machines): a per-user Startup folder entry."""
    appdata = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "%s.cmd" % service_names()[1])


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
        return "schtasks", util.path("keyd-task.pyw"), windows_launcher(cmd, env), cmd
    p = os.path.expanduser("~/.config/systemd/user/%s.service" % unit)
    envl = "".join('Environment="%s=%s"\n' % (k, v) for k, v in sorted(env.items()))
    body = "[Unit]\nDescription=LogicPacks keyd (%s)\n\n[Service]\n%sExecStart=%s\nRestart=on-failure\n\n[Install]\nWantedBy=default.target\n" % (
        env["LP_HOME"], envl, " ".join(cmd))
    return "systemd", p, body, cmd


def windows_task_cmd(cmd, launcher=None):
    """schtasks arguments: a per-user logon task (this user only, normal rights) that runs keyd-task.pyw with pythonw."""
    launcher = launcher or util.path("keyd-task.pyw")
    tr = subprocess.list2cmdline([_pythonw(cmd[0]), launcher])
    user = os.environ.get("USERNAME")
    if user and os.environ.get("USERDOMAIN"):
        user = "%s\\%s" % (os.environ["USERDOMAIN"], user)
    ru = ["/RU", user, "/IT"] if user else []   # interactive-only, as this user: no password stored, no admin needed
    return ["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/RL", "LIMITED"] + ru + ["/TN", service_names()[1], "/TR", tr]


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
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        subprocess.run(["launchctl", "unload", p], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", p], check=True)
        return kind, p, None
    if kind == "schtasks":
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        try:   # stdin closed: a password prompt fails at once instead of hanging
            r = subprocess.run(windows_task_cmd(cmd, p), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            r = subprocess.CompletedProcess([], 1, "", str(e))
        if r.returncode == 0:
            subprocess.run(["schtasks", "/Run", "/TN", task], capture_output=True)
            return kind, p, None
        sf = windows_startup_file()   # Task Scheduler refused: start from the user's Startup folder instead
        os.makedirs(os.path.dirname(sf), exist_ok=True)
        with open(sf, "w", encoding=util.CMD_ENCODING, errors="replace", newline="\r\n") as f:
            f.write('@echo off\nstart "" %s\n' % subprocess.list2cmdline([_pythonw(cmd[0]), p]))
        start_background()
        why = ((r.stderr or r.stdout or "").strip().splitlines() or ["refused"])[-1]
        return "startup", sf, "Task Scheduler refused (%s): keyd starts from your Startup folder at login (%s) and runs now" % (why, sf)
    note = None
    if not shutil.which("systemctl"):
        note = "no systemctl on this machine: started keyd in the background now; it will not start at login by itself"
    else:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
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
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", task], capture_output=True)
        for f in (p, windows_startup_file()):
            if os.path.exists(f):
                os.remove(f)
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
