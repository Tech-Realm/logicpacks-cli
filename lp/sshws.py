"""ssh to LogicPacks Machines over the fast route: the ssh byte stream inside a WebSocket (TLS, port 443).

This file is two things, and has no imports outside the standard library on purpose:
  - the ProxyCommand that the system `ssh` runs (`lp ssh --proxy`, or this file run directly by the one-line connect
    script): stdin/stdout <-> binary WebSocket frames. ssh stays end to end between the user's ssh client and the
    LogicPacks front door (same host key, same key auth); the WebSocket is only transport, entering the network at the
    edge closest to the user. If the fast endpoint cannot be reached it carries the same bytes over the direct route
    (plain TCP to the ssh port) and says so in one line.
  - a small RFC 6455 client: handshake, masked binary frames, ping/pong, clean close. One thread owns the socket
    (select), a second one reads stdin (stdin is not selectable on Windows); nothing polls.

Python 3.6+.
"""
import base64
import hashlib
import os
import queue
import select
import socket
import ssl
import sys
import threading
import time

URL = os.environ.get("LP_SSH_URL") or "wss://ssh.logicpacks.io/"
DIRECT = os.environ.get("LP_SSH_DIRECT") or "m.logicpacks.io:2200"
SSH_HOST, SSH_PORT = "m.logicpacks.io", 2200
CONNECT_TIMEOUT = 6
RACE = int(os.environ.get("LP_SSH_RACE") or 3)   # connections opened at once; the first to answer carries the session
DEAD_AFTER = 90           # the server pings every 25 s: this long with nothing at all means the path is gone
MAX_FRAME = 32 * 1024     # the server accepts 64 KiB
CUT_MIN = 64 * 1024       # bytes carried before a lost connection is worth a line here: less is a sign-in that ssh explains
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class Refused(Exception):
    """The endpoint answered, and the answer was no (a limit or a ban): do not route around it."""


def _split(url):
    scheme, _, rest = url.partition("://")
    hostport, _, path = rest.partition("/")
    host, _, port = hostport.partition(":")
    tls = scheme in ("wss", "https")
    return tls, host, int(port or (443 if tls else 80)), "/" + path


def ws_connect(url=None, timeout=CONNECT_TIMEOUT, extra=()):
    """Open the WebSocket (extra: more request header lines). Returns (socket, bytes already read past the handshake)."""
    tls, host, port, path = _split(url or URL)
    s = socket.create_connection((host, port), timeout=timeout)
    try:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if tls:
            ctx = ssl.create_default_context()
            try:
                ctx.set_alpn_protocols(["http/1.1"])
            except NotImplementedError:
                pass
            s = ctx.wrap_socket(s, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nUser-Agent: lp-ssh/1\r\n%s\r\n"
                   % (path, host, key, "".join(h + "\r\n" for h in extra))).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = s.recv(4096)
            if not d:
                raise OSError("closed during the handshake")
            buf += d
            if len(buf) > 65536:
                raise OSError("handshake answer too long")
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        code = (lines[0].split(" ") + ["", ""])[1]
        if code in ("403", "429"):
            raise Refused(rest.decode("utf-8", "replace").strip()[:200] or "refused (%s)" % code)
        if code != "101":
            raise OSError("no websocket here (%s)" % lines[0][:60])
        hdr = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        want = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        if hdr.get("sec-websocket-accept") != want:
            raise OSError("bad websocket accept")
        return s, rest
    except BaseException:
        s.close()
        raise


def ws_fastest(url=None, n=None, timeout=CONNECT_TIMEOUT):
    """Open n connections at once and keep the one whose upgrade answered first; the others are closed before any
    ssh byte. Why: the edge reaches our servers over several paths of very different length (one near, one far),
    and a connection stays on the path it was given. The first answer is the short path."""
    n = n or RACE
    if n <= 1:
        return ws_connect(url, timeout)
    results = queue.Queue()

    def one():
        try:
            results.put(ws_connect(url, timeout))
        except BaseException as e:       # noqa: B902 - reported to the caller below
            results.put(e)

    for _ in range(n):
        threading.Thread(target=one, daemon=True).start()

    def drop_rest(left):
        for _ in range(left):
            r = results.get()
            if isinstance(r, tuple):
                try:
                    r[0].sendall(frame(8, b"\x03\xe8"))
                    r[0].close()
                except OSError:
                    pass

    err = None
    for i in range(n):
        r = results.get()
        if isinstance(r, tuple):
            if n - i - 1:
                threading.Thread(target=drop_rest, args=(n - i - 1,), daemon=True).start()
            return r
        if err is None or isinstance(r, Refused):
            err = r
    raise err


def frame(op, data=b""):
    """One masked client frame (FIN set)."""
    n = len(data)
    if n < 126:
        head = bytes([0x80 | op, 0x80 | n])
    elif n < 65536:
        head = bytes([0x80 | op, 0x80 | 126]) + n.to_bytes(2, "big")
    else:
        head = bytes([0x80 | op, 0x80 | 127]) + n.to_bytes(8, "big")
    mask = os.urandom(4)
    if n:
        m = (mask * (n // 4 + 1))[:n]
        data = (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
    return head + mask + data


class Parser:
    """Server frames -> (opcode, payload) pairs. Servers do not mask; fragments are passed on as they come."""

    def __init__(self, first=b""):
        self.buf = bytearray(first)

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            b = self.buf
            if len(b) < 2:
                break
            n, at = b[1] & 0x7f, 2
            if n == 126:
                if len(b) < 4:
                    break
                n, at = int.from_bytes(b[2:4], "big"), 4
            elif n == 127:
                if len(b) < 10:
                    break
                n, at = int.from_bytes(b[2:10], "big"), 10
            masked = b[1] & 0x80
            if masked:
                at += 4
            if len(b) < at + n:
                break
            payload = bytes(b[at:at + n])
            if masked:
                m = (bytes(b[at - 4:at]) * (n // 4 + 1))[:n]
                payload = (int.from_bytes(payload, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big") if n else b""
            out.append((b[0] & 0x0f, payload))
            del b[:at + n]
        return out


def _binary_stdio():
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)
        msvcrt.setmode(1, os.O_BINARY)


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def bridge(sock, first=b"", framed=True, rfd=0, wfd=1):
    """Carry rfd -> sock and sock -> wfd until either side ends. Returns the exit code for ssh."""
    q = queue.Queue(maxsize=32)           # stdin chunks waiting for the socket (bounded: back-pressure for uploads)
    wake_r, wake_w = socket.socketpair()

    def pump():
        try:
            while True:
                d = os.read(rfd, MAX_FRAME)
                q.put(d)
                wake_w.send(b"x")
                if not d:
                    return
        except OSError:
            try:
                q.put(b"")
                wake_w.send(b"x")
            except OSError:
                pass

    threading.Thread(target=pump, daemon=True).start()
    sock.setblocking(False)
    parser = Parser() if framed else None
    out = bytearray()
    last_seen = time.time()
    eof_in = False
    half_closed = False
    code = 0
    carried = 0
    told = local_gone = lost = False      # told: the reason is on stderr already; local_gone: ssh itself ended

    def to_ssh(data):
        nonlocal local_gone, carried
        carried += len(data)
        try:
            _write_all(wfd, data)
        except OSError:
            local_gone = True
            raise

    def incoming(data):
        nonlocal out, told
        if not framed:
            to_ssh(data)
            return True
        for op, payload in parser.feed(data):
            if op in (0, 2):
                to_ssh(payload)
            elif op == 9:
                out += frame(10, payload)
            elif op == 8:
                if payload[:2] in (b"\x03\xf5", b"\x03\xf0"):   # 1013 try again later, 1008 policy
                    sys.stderr.write("lp ssh: LogicPacks is busy or your address is limited right now, try again in a minute\n")
                    told = True
                out += frame(8, payload[:2])
                return False
        return True

    if first and not incoming(first):
        eof_in = True
    try:
        while True:
            want_stdin = not eof_in and len(out) < 4 * MAX_FRAME
            rl = [sock] + ([wake_r] if want_stdin else [])
            r, w, _ = select.select(rl, [sock] if out else [], [], 30)
            now = time.time()
            if wake_r in r:
                wake_r.recv(1)
                d = q.get()
                if d:
                    carried += len(d)
                    out += frame(2, d) if framed else d
                else:
                    eof_in = True         # ssh closed our stdin: finish what is queued, then close
                    if framed:
                        out += frame(8, b"\x03\xe8")
            if sock in r:
                closed = False
                while True:               # drain: TLS may hold more decrypted bytes than select can see
                    try:
                        data = sock.recv(65536)
                    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                        break
                    if data == b"" or not incoming(data):
                        closed = True
                        break
                    last_seen = now
                if closed:
                    lost = True           # the other side ended first (ssh always ends a finished session itself)
                    _flush(sock, out)
                    break
            if out:
                try:
                    n = sock.send(out)
                    del out[:n]
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                    pass
            if eof_in and not out and not framed and not half_closed:
                half_closed = True        # direct route: our side is done, keep reading until the server closes
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    break
            if framed and now - last_seen > DEAD_AFTER:
                sys.stderr.write("lp ssh: the connection went quiet, closing\n")
                code = 1
                lost = True
                break
    except (OSError, ssl.SSLError):
        code = 1
        lost = True
    finally:
        try:
            sock.close()
        except OSError:
            pass
    if lost and not (told or local_gone or eof_in or b"" in list(q.queue)) and carried >= CUT_MIN:
        sys.stderr.write("lp ssh: The connection was cut. Run the same command again.\n")
    return code


def _flush(sock, out, secs=2):
    end = time.time() + secs
    while out and time.time() < end:
        try:
            n = sock.send(out)
            del out[:n]
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
            select.select([], [sock], [], 0.2)
        except OSError:
            return


def proxy(route=None):
    """The ProxyCommand: fast route first, direct route when the fast endpoint is unreachable."""
    route = route or os.environ.get("LP_SSH_ROUTE") or "auto"
    _binary_stdio()
    if route != "direct":
        try:
            s, rest = ws_fastest()
            return bridge(s, rest, framed=True)
        except Refused as e:
            sys.stderr.write("lp ssh: %s\n" % e)
            return 1
        except (OSError, ssl.SSLError) as e:
            if route == "fast":
                sys.stderr.write("lp ssh: fast route unavailable (%s)\n" % e)
                return 1
            sys.stderr.write("lp ssh: fast route unavailable, using the direct route\n")
    host, _, port = DIRECT.rpartition(":")
    try:
        s = socket.create_connection((host, int(port)), timeout=15)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as e:
        sys.stderr.write("lp ssh: cannot reach %s (%s)\n" % (DIRECT, e))
        return 1
    return bridge(s, framed=False)


if __name__ == "__main__":
    try:
        sys.exit(proxy(sys.argv[1] if len(sys.argv) > 1 else None))
    except KeyboardInterrupt:
        sys.exit(130)
