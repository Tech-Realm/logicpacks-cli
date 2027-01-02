"""One download helper for lpc (binaries manifest + files, cloudflared): short timeouts, a total cap, streaming sha256,
resume, and errors in plain words (never urllib's text).

Timeouts (seconds; env overrides for tests and slow links):
  connect      3   LPC_NET_CONNECT_S   TCP connect + TLS + a proxy's CONNECT answer
  first byte   5   LPC_NET_FIRST_S     from the request to the response headers (a server that accepts and never answers)
  read idle   10   LPC_NET_IDLE_S      no new byte for this long while the body is coming
  total       per call (read: 20, download: 900)  LPC_NET_TOTAL_S caps both
A slow download that keeps moving is never cut by the idle timeout; only the total cap stops it.

  read(url)                          -> bytes (small texts: the manifest); file paths and file:// work too
  download(url, dest, sha256, size)  -> dest, written only after size + sha256 match (atomic); a broken download keeps
                                        dest + ".part" and the next call resumes it with a Range request;
                                        progress(have, end) every PROGRESS_S while bytes come (end: None if not known)

Every failure is a NetError: .kind is one of offline | timeout | http | cap | proxy | tls | size | sha256 | local, .network is
True for the ones where a remote service could not be reached (lpc's exit 12 "network"), str(e) is one plain sentence.
Callers may pass opener(req, timeout=) (tests): it replaces urllib's opener, the timeouts then are the opener's business.
"""
import hashlib
import os
import socket
import time

CONNECT_S = 3.0
FIRST_BYTE_S = 5.0
IDLE_S = 10.0
CAP_SLACK_S = 0.1     # a socket timeout shrunk to the cap's end can fire a clock tick early (Windows: 15.6 ms)
READ_TOTAL_S = 20.0
DOWNLOAD_TOTAL_S = 900.0
CHUNK = 1 << 16
UA = "lpc"
NETWORK_KINDS = ("offline", "timeout", "http", "cap", "proxy", "tls")
LOCK_STALE_S = 900.0
PROGRESS_S = 5.0


class NetError(Exception):
    def __init__(self, kind, message, status=None, got=None):
        super().__init__(message)
        self.kind, self.status, self.got = kind, status, got

    @property
    def network(self):
        return self.kind in NETWORK_KINDS


def _env_s(name, default):
    try:
        v = float(os.environ.get(name) or default)
        return v if v > 0 else default
    except ValueError:
        return default


def timeouts():
    """(connect, first byte, idle) in seconds, env overrides applied."""
    return (_env_s("LPC_NET_CONNECT_S", CONNECT_S), _env_s("LPC_NET_FIRST_S", FIRST_BYTE_S), _env_s("LPC_NET_IDLE_S", IDLE_S))


def _total(default):
    t = os.environ.get("LPC_NET_TOTAL_S")
    return min(default, _env_s("LPC_NET_TOTAL_S", default)) if t else default


def _is_local(url):
    return "://" not in url or url.startswith("file://")


def _local_path(url):
    return url[7:] if url.startswith("file://") else url


def host_of(url):
    import urllib.parse
    try:
        p = urllib.parse.urlsplit(url)
        return p.hostname + (":%d" % p.port if p.port else "") if p.hostname else url
    except ValueError:
        return url


def _proxy_for(url):
    """host:port of the proxy urllib will use for `url`, or None."""
    import urllib.parse
    import urllib.request
    try:
        p = urllib.parse.urlsplit(url)
        if p.hostname and urllib.request.proxy_bypass(p.hostname):
            return None
        px = urllib.request.getproxies().get(p.scheme)
        return host_of(px if "://" in px else "http://" + px) if px else None
    except Exception:
        return None


# ---- urllib with per-phase timeouts ----

def _opener(holder):
    """A urllib opener whose connections use the connect timeout for connect/TLS/proxy, the first-byte timeout until the
    response headers, then the idle timeout. Proxies (env) and redirects work as in urllib. `holder` gets each connection."""
    import http.client
    import ssl
    import urllib.request
    con_s, first_s, idle_s = timeouts()

    class _Timed:
        def connect(self):
            super().connect()             # self.timeout (= connect timeout) covers TCP, the proxy CONNECT and TLS
            self._lpc_sock = self.sock
            self.sock.settimeout(first_s)
            holder.append(self)

        def getresponse(self):
            r = super().getresponse()
            if getattr(self, "_lpc_sock", None) is not None:
                self._lpc_sock.settimeout(idle_s)
            return r

    class _C(_Timed, http.client.HTTPConnection):
        pass

    class _S(_Timed, http.client.HTTPSConnection):
        pass

    class _H(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_C, req)

    class _HS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_S, req, context=ssl.create_default_context())

    return urllib.request.build_opener(_H(), _HS())


def _plain(e, url, phase):
    """Any exception from urllib/http.client/socket as a NetError with one plain sentence."""
    import http.client
    import ssl
    import urllib.error
    if isinstance(e, NetError):
        return e
    host = host_of(url)
    px = _proxy_for(url)
    via = " (through the proxy %s)" % px if px else ""
    if isinstance(e, urllib.error.HTTPError):
        code = e.code
        try:
            e.close()               # its body (a 503 page, JSON) is never read or shown
        except Exception:
            pass
        if code in (404, 410):
            return NetError("http", "%s has no such file (status %d)" % (host, code), status=code)
        if code in (401, 403):
            return NetError("http", "%s refused the download (status %d)" % (host, code), status=code)
        if code == 407:
            return NetError("proxy", "cannot reach %s: the proxy %s wants a sign-in (status 407)" % (host, px or "in your settings"), status=code)
        if code == 429:
            return NetError("http", "%s is rate-limiting downloads right now (status 429); try again in a minute" % host, status=code)
        if code >= 500:
            return NetError("http", "%s is not available right now (status %d)" % (host, code), status=code)
        return NetError("http", "%s answered with status %d" % (host, code), status=code)
    if isinstance(e, urllib.error.URLError) and not isinstance(e.reason, str):
        e = e.reason
    elif isinstance(e, urllib.error.URLError):
        e = OSError(e.reason)
    msg = str(e)
    if "Tunnel connection failed" in msg:
        st = "".join(c for c in msg.split(":", 1)[-1][:5] if c.isdigit())
        return NetError("proxy", "cannot reach %s: the proxy %s did not let the connection through%s"
                        % (host, px or "in your settings", " (status %s)" % st if st else ""))
    if isinstance(e, (socket.timeout, TimeoutError)):
        con_s, first_s, idle_s = timeouts()
        if phase == "connect":
            return NetError("timeout", "%s did not answer within %g s%s" % (host, con_s + first_s, via))
        return NetError("timeout", "the download from %s stalled (no data for %g s)" % (host, idle_s))
    if isinstance(e, socket.gaierror):
        return NetError("offline", "cannot reach %s: no DNS answer for it (is this computer offline?)" % host)
    if isinstance(e, ConnectionRefusedError):
        return NetError("offline", "%s is not answering (connection refused)%s" % (host, via))
    if isinstance(e, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, http.client.RemoteDisconnected,
                      http.client.IncompleteRead)):
        return NetError("offline", "the connection to %s broke off%s" % (host, " during the download" if phase == "body" else ""))
    if isinstance(e, ssl.SSLError):
        return NetError("tls", "the secure connection to %s failed (certificate or TLS problem; a proxy may be in the way)" % host)
    if isinstance(e, http.client.HTTPException):
        return NetError("offline", "%s sent an answer that is not HTTP%s" % (host, via))
    if isinstance(e, OSError):
        if getattr(e, "errno", None) in (50, 51, 65, 101, 113, 10050, 10051, 10065):       # network down / unreachable
            return NetError("offline", "cannot reach %s (no network route; is this computer offline?)" % host)
        return NetError("offline", "cannot reach %s%s" % (host, via))
    return NetError("offline", "cannot reach %s (%s)" % (host, type(e).__name__))


def _open(url, headers, opener, holder):
    import urllib.request
    req = urllib.request.Request(url, headers=dict({"User-Agent": UA}, **(headers or {})))
    con_s = timeouts()[0]
    try:
        return (opener or _opener(holder).open)(req, timeout=con_s)
    except Exception as e:
        raise _plain(e, url, "connect")


def _cap_sock(holder, left, idle_s):
    """Never wait past the total cap: the idle timeout shrinks to what is left of it."""
    c = holder[-1] if holder else None
    s = getattr(c, "_lpc_sock", None)
    if s is not None:
        try:
            s.settimeout(max(0.05, min(idle_s, left)))
        except OSError:
            pass


def read(url, max_bytes=4 << 20, total=READ_TOTAL_S, headers=None, opener=None):
    """The body of `url` (a file path / file:// too), at most max_bytes, within the timeouts and `total` seconds."""
    if _is_local(url):
        try:
            with open(_local_path(url), "rb") as f:
                return f.read(max_bytes + 1)[:max_bytes + 1]
        except OSError as e:
            raise NetError("local", "cannot read %s (%s)" % (_local_path(url), e.strerror or type(e).__name__))
    total = _total(total)
    t_end = time.monotonic() + total
    holder = []
    idle_s = timeouts()[2]
    r = _open(url, headers, opener, holder)
    buf = bytearray()
    try:
        with r:
            while True:
                left = t_end - time.monotonic()
                if left <= 0:
                    raise NetError("cap", "%s is too slow: gave up after %g s" % (host_of(url), total))
                _cap_sock(holder, left, idle_s)
                try:
                    b = _read1(r)
                except Exception as e:
                    if time.monotonic() >= t_end - CAP_SLACK_S:
                        raise NetError("cap", "%s is too slow: gave up after %g s" % (host_of(url), total))
                    raise _plain(e, url, "body")
                if not b:
                    break
                buf += b
                if len(buf) > max_bytes:
                    raise NetError("size", "%s sent more than %d bytes" % (host_of(url), max_bytes))
    finally:
        _close(holder)
    return bytes(buf)


def _read1(r):
    """What has arrived (up to CHUNK), not CHUNK bytes: a slow server then moves the idle clock and the total cap check."""
    f = getattr(r, "read1", None)
    return f(CHUNK) if f else r.read(CHUNK)


def _expected_end(r, have):
    """The byte count the file reaches when this response is complete (Content-Length after the resume point), or None."""
    try:
        n = int(r.headers.get("Content-Length"))
    except (TypeError, ValueError, AttributeError):
        return None
    return have + n


def _close(holder):
    for c in holder:
        try:
            c.close()
        except Exception:
            pass


def _holder_gone(lk):
    """True when the lpc that wrote the lock file is no longer running (killed mid-download: its part is resumable)."""
    try:
        with open(lk, encoding="ascii") as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False                     # own pid: another thread of this lpc may be downloading it right now
    if os.name == "nt":
        return False                     # no cheap liveness check without handles: the age rule below applies
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _lock(part):
    """An exclusive claim on `part` (another lpc downloading the same file): True when we hold it."""
    lk = part + ".lock"
    for _ in range(2):
        try:
            fd = os.open(lk, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if _holder_gone(lk) or time.time() - os.path.getmtime(lk) > LOCK_STALE_S:
                    os.remove(lk)
                    continue
            except OSError:
                continue
            return False
        except OSError:
            return False
    return False


def _rm(p):
    try:
        os.remove(p)
    except OSError:
        pass


def _hash_file(p, h):
    n = 0
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
            n += len(b)
    return n


def download(url, dest, sha256, size=None, total=DOWNLOAD_TOTAL_S, resume=True, opener=None, mode=None, tries=3,
             progress=None):
    """Download `url` to `dest`: refused (nothing written at dest, the partial file deleted) unless the size (when given)
    and sha256 match. A network break keeps dest.part so the next try (in this call, or the next call) resumes it.
    mode: chmod before the move (e.g. 0o755). progress(have, end): see the module text. Returns dest."""
    want = str(sha256 or "").lower()
    if len(want) != 64:
        raise NetError("local", "no sha256 to check the download against")
    d = os.path.dirname(os.path.abspath(dest))
    os.makedirs(d, exist_ok=True)
    locked = _lock(dest + ".part")
    part = dest + ".part" if locked else dest + ".%d.part" % os.getpid()
    if not (resume and locked):
        _rm(part)
    name = os.path.basename(dest)
    try:
        h = hashlib.sha256()
        have = _hash_file(part, h) if os.path.isfile(part) else 0
        if size is not None and have > size:
            _rm(part)
            h, have = hashlib.sha256(), 0
        if _is_local(url):
            h, have = hashlib.sha256(), 0
            try:
                src = open(_local_path(url), "rb")
            except OSError as e:
                raise NetError("local", "cannot read %s (%s)" % (_local_path(url), e.strerror or type(e).__name__))
            with src, open(part, "wb") as f:
                have = _copy(src, f, h, have, size, name, None, None, None)
        else:
            h, have = _fetch(url, part, h, have, size, name, _total(total), opener, tries, _Progress(progress, size))
        if size is not None and have != size:
            _rm(part)
            raise NetError("size", "refused %s: %d bytes, the manifest says %d" % (name, have, size), got=have)
        got = h.hexdigest()
        if got != want:
            _rm(part)
            raise NetError("sha256", "refused %s: sha256 does not match (download tampered or broken); nothing installed"
                           % name, got=got)
        if mode is not None and os.name != "nt":
            os.chmod(part, mode)
        os.replace(part, dest)
        return dest
    except NetError as e:
        if not (e.network and locked and resume):
            _rm(part)
        raise
    except BaseException:
        if not locked:
            _rm(part)
        raise
    finally:
        if locked:
            _rm(dest + ".part.lock")


class _Progress:
    """Calls fn(have, end) at most every PROGRESS_S (a slow download shows it is moving; never raises into the download)."""
    def __init__(self, fn, end):
        self.fn, self.end, self.last = fn, end, time.monotonic()

    def __call__(self, have):
        if self.fn is None or time.monotonic() - self.last < PROGRESS_S:
            return
        self.last = time.monotonic()
        try:
            self.fn(have, self.end)
        except Exception:
            pass


def _copy(src, f, h, have, size, name, holder, t_end, on_err, tick=None):
    idle_s = timeouts()[2]
    while True:
        if t_end is not None:
            left = t_end - time.monotonic()
            if left <= 0:
                raise NetError("cap", "cap")
            _cap_sock(holder, left, idle_s)
        try:
            b = _read1(src)
        except Exception as e:
            if on_err is None:
                raise NetError("local", "cannot read the source of %s (%s)" % (name, type(e).__name__))
            raise on_err(e, have)
        if not b:
            return have
        have += len(b)
        if size is not None and have > size:
            raise NetError("size", "refused %s: larger than the manifest says (%d bytes)" % (name, size), got=have)
        h.update(b)
        f.write(b)
        if tick is not None:
            tick(have)


class _Broke(Exception):
    def __init__(self, err, have):
        self.err, self.have = err, have


def _fetch(url, part, h, have, size, name, total, opener, tries, tick=None):
    t_end = time.monotonic() + total
    last = None
    for _ in range(max(1, tries)):
        if time.monotonic() >= t_end:
            break
        holder = []
        start = have
        try:
            r = _open(url, {"Range": "bytes=%d-" % have} if have else None, opener, holder)
        except NetError as e:
            if not (have and e.status == 416):
                raise
            h, have, start = hashlib.sha256(), 0, 0            # the kept part does not fit the file any more: start over
            r = _open(url, None, opener, holder)
        try:
            with r:
                status = getattr(r, "status", None) or getattr(r, "code", None) or 200
                if have and not (status == 206 and str(r.headers.get("Content-Range", "")).startswith("bytes %d-" % have)):
                    h, have, start = hashlib.sha256(), 0, 0        # the server sent the whole file: start over
                end = _expected_end(r, have)
                if tick is not None and tick.end is None:
                    tick.end = end
                with open(part, "ab" if have else "wb") as f:
                    have = _copy(r, f, h, have, size, name, holder, t_end, lambda e, n: _Broke(e, n), tick)
                if end is not None and have < end:      # the server closed before the end it announced
                    raise _Broke(ConnectionResetError("short body"), have)
            return h, have
        except _Broke as b:
            have = b.have
            last = NetError("cap", "%s is too slow: gave up after %g s" % (host_of(url), total)) \
                if time.monotonic() >= t_end - CAP_SLACK_S else _plain(b.err, url, "body")
            if have <= start:               # no progress this round: do not hammer a dead server
                raise last
        except NetError as e:
            if e.kind == "cap":
                raise NetError("cap", "%s is too slow: gave up after %g s" % (host_of(url), total))
            raise
        finally:
            _close(holder)
    raise last or NetError("cap", "%s is too slow: gave up after %g s" % (host_of(url), total))
