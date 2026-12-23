"""One keep-alive HTTP(S) connection per host for the whole lp run (stdlib only).

urllib.request opens a new TCP + TLS connection for every request and builds a new TLS context each time (loading the CA
store); two calls to the same host paid ~70-120 ms each for that alone. `urlopen(req, timeout)` here takes the same
urllib.request.Request and raises the same urllib.error.HTTPError / URLError, so call sites keep their error handling.
It falls back to urllib when a proxy is configured (env) or on a redirect, so nothing that worked before stops working.
"""
import os
import threading
from urllib.parse import urlsplit

_LOCK = threading.Lock()
_POOL = {}       # (scheme, host, port) -> [idle connections]
_CTX = []        # one TLS context per process
_ATEXIT = []


def _ctx():
    if not _CTX:
        import ssl
        _CTX.append(ssl.create_default_context())
    return _CTX[0]


def _proxied(scheme, host):
    for k in (scheme + "_proxy", scheme.upper() + "_PROXY", "all_proxy", "ALL_PROXY"):
        if os.environ.get(k):
            np = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
            return not any(x.strip() and (host == x.strip().lstrip(".") or host.endswith("." + x.strip().lstrip(".")) or x.strip() == "*")
                           for x in np.split(","))
    return False


class _Resp:
    """What urllib's response offers that lp uses: read(), status, getcode(), headers, getheader(), context manager."""

    def __init__(self, r, url, release):
        self._r, self.url, self._release = r, url, release
        self.status = self.code = r.status
        self.headers = r.headers
        self.reason = r.reason
        self._body = None

    def read(self, n=None):
        if self._body is None:
            self._body = self._r.read()
            self._release()
        if n is None:
            b, self._body = self._body, b""
            return b
        b, self._body = self._body[:n], self._body[n:]
        return b

    def getcode(self):
        return self.status

    def getheader(self, k, default=None):
        return self.headers.get(k, default)

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def close(self):
        if self._body is None:
            self.read()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _get_conn(key, timeout):
    with _LOCK:
        idle = _POOL.get(key) or []
        while idle:
            c = idle.pop()
            c.timeout = timeout
            if c.sock is not None:
                c.sock.settimeout(timeout)
            return c, True
    import http.client
    scheme, host, port = key
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=_ctx()), False
    return http.client.HTTPConnection(host, port, timeout=timeout), False


def close_all():
    """Close the idle connections (at exit, and in tests)."""
    with _LOCK:
        conns = [c for v in _POOL.values() for c in v]
        _POOL.clear()
    for c in conns:
        try:
            c.close()
        except Exception:
            pass


def _put_conn(key, c):
    with _LOCK:
        if not _ATEXIT:
            import atexit
            atexit.register(close_all)
            _ATEXIT.append(1)
        _POOL.setdefault(key, []).append(c)


def urlopen(req, timeout=60):
    """urllib.request.urlopen(req, timeout=...) with connection reuse. `req` is a urllib.request.Request or a URL."""
    import http.client
    import socket
    import urllib.error
    import urllib.request
    if isinstance(req, str):
        req = urllib.request.Request(req)
    url = req.full_url
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or _proxied(u.scheme, u.hostname or "") or os.environ.get("LP_NO_KEEPALIVE"):
        return urllib.request.urlopen(req, timeout=timeout)
    key = (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80))
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    method = req.get_method()
    headers = dict(req.header_items())
    headers.setdefault("Host", u.netloc)
    headers.setdefault("Accept-Encoding", "identity")
    if not any(k.lower() == "user-agent" for k in headers):      # urllib writes it "User-agent": one name, not two
        headers["User-Agent"] = "Python-urllib"
    data = req.data
    if data is not None and not isinstance(data, (bytes, bytearray)):
        data = bytes(data)
    for attempt in (0, 1):
        c, reused = _get_conn(key, timeout)
        try:
            c.request(method, path, body=data, headers=headers)
            r = c.getresponse()
        except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError, http.client.BadStatusLine) as e:
            c.close()
            if reused and attempt == 0:   # the server closed an idle keep-alive connection: one fresh try
                continue
            raise urllib.error.URLError(e)
        except socket.timeout as e:
            c.close()
            raise urllib.error.URLError(e)
        except (OSError, http.client.HTTPException) as e:
            c.close()
            raise urllib.error.URLError(e)
        break
    if r.status in (301, 302, 303, 307, 308):   # rare for lp's APIs: let urllib follow it exactly as before
        r.read()
        c.close()
        return urllib.request.urlopen(req, timeout=timeout)

    def release():
        if r.will_close:
            c.close()
        else:
            _put_conn(key, c)
    resp = _Resp(r, url, release)
    if r.status >= 400:
        import io
        body = resp.read()
        raise urllib.error.HTTPError(url, r.status, r.reason, r.headers, io.BytesIO(body))
    return resp
