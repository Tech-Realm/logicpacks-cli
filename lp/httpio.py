"""Minimal HTTP/1.1 message reading/writing for keyd (stdlib only)."""
import http.client
import os
import socket
import ssl
import time

HOP = {"connection", "proxy-connection", "keep-alive", "proxy-authorization", "proxy-authenticate", "te", "trailer",
       "transfer-encoding", "upgrade"}
MAX_BODY = 64 * 1024 * 1024


class BadRequest(Exception):
    pass


def read_line(f, limit=65536):
    line = f.readline(limit + 1)
    if len(line) > limit:
        raise BadRequest("line too long")
    return line


def read_headers(f):
    headers = []
    while True:
        line = read_line(f)
        if not line:
            raise BadRequest("eof in headers")
        if line in (b"\r\n", b"\n"):
            return headers
        if b":" not in line:
            raise BadRequest("bad header")
        k, v = line.decode("latin-1").split(":", 1)
        headers.append((k.strip(), v.strip()))
        if len(headers) > 200:
            raise BadRequest("too many headers")


def hget(headers, name, default=None):
    name = name.lower()
    for k, v in headers:
        if k.lower() == name:
            return v
    return default


def hdel(headers, name):
    name = name.lower()
    return [(k, v) for k, v in headers if k.lower() != name]


def read_body(f, headers):
    te = (hget(headers, "Transfer-Encoding") or "").lower()
    if "chunked" in te:
        out = bytearray()
        while True:
            size = int(read_line(f).split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while read_line(f) not in (b"\r\n", b"\n", b""):
                    pass
                return bytes(out)
            out += f.read(size)
            f.read(2)
            if len(out) > MAX_BODY:
                raise BadRequest("body too large")
    n = int(hget(headers, "Content-Length") or 0)
    if n > MAX_BODY:
        raise BadRequest("body too large")
    return f.read(n) if n else b""


def read_request(f):
    """Return (method, target, version, headers) or None at EOF."""
    line = read_line(f)
    while line in (b"\r\n", b"\n"):
        line = read_line(f)
    if not line:
        return None
    parts = line.decode("latin-1").strip().split(" ")
    if len(parts) != 3:
        raise BadRequest("bad request line")
    return parts[0].upper(), parts[1], parts[2], read_headers(f)


def write_response(w, status, reason, headers, body):
    """body: bytes (sent with Content-Length) or an iterator of bytes (sent chunked, flushed per chunk: SSE streams)."""
    out = ["HTTP/1.1 %d %s" % (status, reason)]
    for k, v in headers:
        if k.lower() in HOP or k.lower() == "content-length":
            continue
        out.append("%s: %s" % (k, v))
    if isinstance(body, (bytes, bytearray)):
        out.append("Content-Length: %d" % len(body))
        w.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + body)
        w.flush()
        return
    out.append("Transfer-Encoding: chunked")
    w.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
    w.flush()
    try:
        for chunk in body:
            if chunk:
                w.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                w.flush()
        w.write(b"0\r\n\r\n")
        w.flush()
    finally:
        close = getattr(body, "close", None)
        if close:
            close()


def simple(w, status, reason, msg, extra=()):
    write_response(w, status, reason, [("Content-Type", "text/plain; charset=utf-8")] + list(extra), (msg + "\n").encode())


_DOH_CACHE = {}


def doh_resolve(host, timeout=8):
    """A record via Cloudflare DNS-over-HTTPS (used only when the system resolver fails, e.g. a brand-new
    trycloudflare.com hostname that the OS cached as NXDOMAIN)."""
    if host in _DOH_CACHE and _DOH_CACHE[host][1] > time.time():
        return _DOH_CACHE[host][0]
    import json as _json
    ctx = ssl.create_default_context()
    c = http.client.HTTPSConnection("1.1.1.1", 443, timeout=timeout, context=ctx)
    try:
        c.request("GET", "/dns-query?name=%s&type=A" % host, headers={"accept": "application/dns-json", "User-Agent": "lp/1.0"})
        d = _json.loads(c.getresponse().read().decode())
    finally:
        c.close()
    ips = [a["data"] for a in d.get("Answer") or [] if a.get("type") == 1]
    if not ips:
        raise OSError("no A record for %s" % host)
    _DOH_CACHE[host] = (ips[0], time.time() + 120)
    return ips[0]


class _FallbackHTTPS(http.client.HTTPSConnection):
    def connect(self):
        try:
            sock = socket.create_connection((self.host, self.port), self.timeout)
        except socket.gaierror:
            sock = socket.create_connection((doh_resolve(self.host), self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def upstream(method, scheme, host, port, path, headers, body, timeout=60):
    """Send one request upstream; return (status, reason, headers, body). Upstream TLS is verified normally."""
    conn, r = upstream_open(method, scheme, host, port, path, headers, body, timeout)
    try:
        data = r.read()
        return r.status, r.reason, list(r.getheaders()), data
    finally:
        conn.close()


def iter_body(conn, r, size=65536):
    """Yield the response body as it arrives (read1: whatever is there, so SSE events are not held back); closes conn."""
    try:
        while True:
            b = r.read1(size)
            if not b:
                return
            yield b
    finally:
        conn.close()


def upstream_open(method, scheme, host, port, path, headers, body, timeout=60):
    """Send one request upstream; return (conn, response) with the body still unread. Caller closes conn."""
    if scheme == "https":
        ctx = ssl.create_default_context(cafile=os.environ.get("LP_UPSTREAM_CAFILE") or None)
        conn = _FallbackHTTPS(host, port, timeout=timeout, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        has_host = False
        for k, v in headers:
            if k.lower() in HOP or k.lower() == "content-length":
                continue
            if k.lower() == "host":
                has_host = True
            conn.putheader(k, v)
        if not has_host:
            default = 443 if scheme == "https" else 80
            conn.putheader("Host", host if port == default else "%s:%d" % (host, port))
        if body or method in ("POST", "PUT", "PATCH"):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body or None)
        return conn, conn.getresponse()
    except Exception:
        conn.close()
        raise


def pipe(a, b):
    """Bidirectional raw byte pipe between two sockets until either closes."""
    import select
    socks = [a, b]
    try:
        while True:
            r, _, x = select.select(socks, [], socks, 300)
            if x or not r:
                return
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except (OSError, socket.error):
        return
