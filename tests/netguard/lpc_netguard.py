"""Socket guard for the test suite: no test may reach the network, only this computer.

install(log) patches the socket module in this process so that a connection (TCP connect, UDP sendto) or a name lookup
that would leave the computer is refused with OSError(ENETUNREACH) and written to `log` as one JSON line
{"pid", "argv", "what", "target", "test"}. Allowed: loopback (127.0.0.0/8, ::1, localhost), the unspecified address, this
computer's own addresses (a connect to its LAN address reaches itself), AF_UNIX, and the hosts in LPC_NETGUARD_ALLOW
(comma separated). A UDP connect() sends nothing, so it is allowed (tests use it to learn the LAN address).

It runs in the pytest process (tests/conftest.py) and in every Python child the tests start: tests/conftest.py puts this
folder first on PYTHONPATH, and sitecustomize.py here calls install() when LPC_NETGUARD_LOG is set. Children that are not
Python (git, a real lpws binary) are not covered. Stdlib only; safe to import twice.
"""
import os
import socket
import sys

# json, errno, threading and ipaddress are imported only when needed: a child that never goes off the computer must not
# load more modules than without the guard (tests/test_mdterm.py checks what `import lp.mdterm` pulls in)
_REAL = {}
_STATE = {"log": None, "own": None}


def _own_addrs():
    """This computer's addresses: the ones a UDP connect picks (no packet is sent). Not a lookup of the hostname: on the
    hosted macOS runners that name lookup stalls for longer than a test's whole budget (bare `lpc code` under the argv
    fuzz sat 15 s here before the guard refused github.com)."""
    if _STATE["own"] is None:
        own = set()
        for fam, probe in ((socket.AF_INET, ("10.255.255.255", 1)), (socket.AF_INET6, ("fd00::1", 1))):
            try:
                s = _REAL["socket"](fam, socket.SOCK_DGRAM)
                try:
                    _REAL["connect"](s, probe)
                    own.add(s.getsockname()[0])
                finally:
                    s.close()
            except OSError:
                pass
        _STATE["own"] = own
    return _STATE["own"]


def _allowed_host(host):
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    h = str(host).strip("[]").split("%", 1)[0].lower()
    if h in ("", "localhost", "localhost.", "0.0.0.0", "::", "::1", "ip6-localhost", "ip6-loopback") or h.startswith("127."):
        return True
    if h.endswith(".localhost") or h.startswith("::ffff:127."):
        return True
    extra = [x.strip().lower() for x in (os.environ.get("LPC_NETGUARD_ALLOW") or "").split(",") if x.strip()]
    if h in extra:
        return True
    try:
        if h == socket.gethostname().lower():
            return True
    except OSError:
        pass
    if not _ip_literal(h):         # a name is never one of the addresses below: refuse it without touching the network
        return False
    return h in _own_addrs()


def _ip_literal(h):
    for fam in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(fam, h)
            return True
        except (OSError, ValueError):
            pass
    return False


def _record(what, target):
    import errno
    import json
    log = _STATE["log"]
    line = json.dumps({"pid": os.getpid(), "argv": sys.argv[:6], "what": what, "target": str(target)[:200],
                       "test": os.environ.get("PYTEST_CURRENT_TEST", "")})   # pytest sets it; children inherit it
    if log:
        try:
            with open(log, "a") as f:            # one short append per line: whole lines, even from several processes
                f.write(line + "\n")
        except OSError:
            pass
    raise OSError(errno.ENETUNREACH, "netguard: the tests may not reach the network (%s %s)" % (what, target))


def _check_addr(sock, addr, what):
    fam = getattr(sock, "family", None)
    if fam not in (socket.AF_INET, socket.AF_INET6) or not isinstance(addr, tuple) or not addr:
        return
    if not _allowed_host(addr[0]):
        _record(what, "%s:%s" % (addr[0], addr[1] if len(addr) > 1 else ""))


def _connect(self, addr):
    if getattr(self, "type", None) != socket.SOCK_DGRAM:
        _check_addr(self, addr, "connect")
    return _REAL["connect"](self, addr)


def _connect_ex(self, addr):
    if getattr(self, "type", None) != socket.SOCK_DGRAM:
        _check_addr(self, addr, "connect")
    return _REAL["connect_ex"](self, addr)


def _sendto(self, data, *rest):
    addr = rest[-1] if rest else None
    _check_addr(self, addr, "sendto")
    return _REAL["sendto"](self, data, *rest)


def _literal(host):
    """An IP address written out: looking it up asks no server (the connect that follows is what gets checked)."""
    import ipaddress
    try:
        ipaddress.ip_address((host.decode() if isinstance(host, bytes) else str(host)).strip("[]").split("%", 1)[0])
        return True
    except (ValueError, UnicodeError):
        return False


def _getaddrinfo(host, *a, **k):
    if not _allowed_host(host) and not _literal(host):
        _record("lookup", host)
    return _REAL["getaddrinfo"](host, *a, **k)


def _gethostbyname(host):
    if not _allowed_host(host) and not _literal(host):
        _record("lookup", host)
    return _REAL["gethostbyname"](host)


def _gethostbyname_ex(host):
    if not _allowed_host(host):
        _record("lookup", host)
    return _REAL["gethostbyname_ex"](host)


def install(log=None):
    """Patch this process's socket module (once). `log`: the file blocked attempts go to."""
    _STATE["log"] = log or _STATE["log"]
    if _REAL:
        return
    _REAL.update(socket=socket.socket, connect=socket.socket.connect, connect_ex=socket.socket.connect_ex,
                 sendto=socket.socket.sendto, getaddrinfo=socket.getaddrinfo, gethostbyname=socket.gethostbyname,
                 gethostbyname_ex=socket.gethostbyname_ex)
    socket.socket.connect = _connect
    socket.socket.connect_ex = _connect_ex
    socket.socket.sendto = _sendto
    socket.getaddrinfo = _getaddrinfo
    socket.gethostbyname = _gethostbyname
    socket.gethostbyname_ex = _gethostbyname_ex


def uninstall():
    """Put the real socket functions back (a test class that installed the guard in-process calls this when it ends, so
    later tests in the same unittest run are not guarded)."""
    if not _REAL:
        return
    socket.socket.connect = _REAL["connect"]
    socket.socket.connect_ex = _REAL["connect_ex"]
    socket.socket.sendto = _REAL["sendto"]
    socket.getaddrinfo = _REAL["getaddrinfo"]
    socket.gethostbyname = _REAL["gethostbyname"]
    socket.gethostbyname_ex = _REAL["gethostbyname_ex"]
    _REAL.clear()


def installed():
    return bool(_REAL)


def read(log, start=0):
    """[(entry dict)] written to `log` from byte `start` on, and the new end offset."""
    import json
    try:
        with open(log, "rb") as f:
            f.seek(start)
            data = f.read()
    except OSError:
        return [], start
    out = []
    for ln in data.decode("utf-8", "replace").splitlines():
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out, start + len(data)
