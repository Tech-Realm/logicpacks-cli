"""One Host/Origin guard for lpc's Python servers on this computer (lpc spaces serve, the Jupyter launcher, links the hub
hands out). The same policy as lpws (hub.rs host_ok + its change checks, lpmail http.rs host_ok):

  * Host must name this server's own address: 127.0.0.1:<port>, localhost:<port> or [::1]:<port> (the port it is bound to).
    A page on another name that resolves to 127.0.0.1 (DNS rebinding) sends its own name and is refused. No Host: refused.
  * Changes (anything but GET/HEAD/OPTIONS) and WebSocket upgrades: the Origin must be absent (curl, the hub's proxy, agents)
    or this same origin, http://<the Host above>. A foreign Origin, or "null" (sandboxed frames, file:// pages), is refused.
  * Tokens are compared in constant time (token_ok).

    from lp.lpc import localguard
    bad = localguard.check(handler)            # a BaseHTTPRequestHandler; None = fine
    if bad: return handler._send(bad[0], {"ok": False, "error": bad[1], "kind": "refused"})

check() never raises and never reads the body. The port comes from handler.server.server_address (pass port= to override,
e.g. when a proxy in front owns the address).
"""
import hmac

LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
BAD_HOST = "This server answers only on 127.0.0.1 (Host refused)."
BAD_ORIGIN = "refused: cross-site request (Origin)"


def _port_of(handler):
    try:
        return int(handler.server.server_address[1])
    except (AttributeError, IndexError, TypeError, ValueError):
        return 0


def _bound_host(handler):
    """The explicit address the server is bound to, when it is not loopback or a wildcard (LPC_SPACES_ANY_HOST setups)."""
    try:
        h = str(handler.server.server_address[0])
    except (AttributeError, IndexError, TypeError):
        return ""
    if h in ("", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost"):
        return ""
    return "[%s]" % h if ":" in h else h


def host_ok(host, port, extra=()):
    """True when the Host header names this server: a loopback name (or an explicit extra name) with exactly this port."""
    if not host or not port:
        return False
    h = str(host).strip().lower()
    names = LOOPBACK_NAMES + tuple(x.lower() for x in extra if x)
    return any(h == "%s:%d" % (n, int(port)) for n in names)


def origin_ok(origin, host):
    """Absent Origin, or exactly http://<host> (the Host already checked)."""
    if origin is None or origin == "":
        return True
    return origin.strip().lower() == "http://" + str(host).strip().lower()


def is_upgrade(headers):
    up = (headers.get("Upgrade") or "").strip().lower()
    conn = (headers.get("Connection") or "").lower()
    return up == "websocket" or (bool(up) and "upgrade" in conn)


def check(handler, port=None, method=None):
    """None when the request may go on, else (status, reason): 403 for a rebinding Host or a foreign Origin."""
    try:
        headers = handler.headers
        port = int(port or _port_of(handler))
        method = (method or getattr(handler, "command", "") or "").upper()
        host = headers.get("Host") or ""
        if not host_ok(host, port, extra=(_bound_host(handler),)):
            return 403, BAD_HOST
        if method not in SAFE_METHODS or is_upgrade(headers):
            if not origin_ok(headers.get("Origin"), host):
                return 403, BAD_ORIGIN
        return None
    except Exception:  # noqa: BLE001 (a malformed request is refused, never a crash in the server thread)
        return 400, "bad request"


def token_ok(got, expected):
    """Constant-time token compare; empty on either side is never a match."""
    if not got or not expected:
        return False
    g = got.encode("utf-8") if isinstance(got, str) else bytes(got)
    e = expected.encode("utf-8") if isinstance(expected, str) else bytes(expected)
    return hmac.compare_digest(g, e)


def token_from(headers, header="X-LPC-Token"):
    """The token a request carries: the named header, else Authorization: Bearer."""
    got = (headers.get(header) or "").strip()
    if not got:
        auth = headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    return got


def loopback_url(url, port=None):
    """True for an http:// link on this computer's loopback (and on `port` when given): what the hub may open in a tile."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(str(url or ""))
        p = u.port
    except ValueError:
        return False
    if u.scheme != "http" or u.username or u.password or not p:
        return False
    if port is not None and int(p) != int(port):
        return False
    host = (u.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def jupyter_args():
    """JupyterLab options for the same policy, for the Jupyter launcher (lp/jupyterlocal.py build_cmd, branch
    lpc/wf-uv-jupyter-bundle; not on release/lpc-1.1.0 yet: append these to its argv when it lands). Jupyter Server then
    refuses a non-local Host (its DNS-rebinding check) and keeps its own same-origin check on writes and WebSockets
    (allow_origin stays unset: no CORS); X-Forwarded-* headers are not trusted."""
    return ["--ServerApp.allow_remote_access=False", '--ServerApp.local_hostnames=["localhost"]', "--ServerApp.trust_xheaders=False"]
