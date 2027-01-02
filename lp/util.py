import json
import os
import re
import sys
import tempfile
import time

DEFAULT_REGISTRY = "https://api.logicpacks.io"
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
CMD_ENCODING = "oem" if IS_WIN else "utf-8"   # .cmd files: cmd.exe reads them in the console (OEM) code page


class LpError(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


# Text from a server, a provider or a custom endpoint is printed only through term_safe: escape sequences (CSI, OSC, other
# ESC forms), C0/C1 control characters and bidi overrides are removed, so nobody can retitle, clear or fake the terminal.
_ESC_SEQ = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x9b[0-?]*[ -/]*[@-~]|\x9d[^\x07\x9c]*[\x07\x9c]?|\x1b[@-_]?")
_CTL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def term_safe(text, lines=False):
    """`text` with escape sequences and control/bidi characters removed (tabs become spaces; newlines kept only with lines=True)."""
    s = _ESC_SEQ.sub("", str(text if text is not None else ""))
    s = s.replace("\t", " ")
    if not lines:
        s = s.replace("\r", " ").replace("\n", " ")
    return _CTL.sub("", s)


# Key material in provider error text: the whole key, any 6+ character piece of it, a provider's own mask of it
# (sk-qaFAK*****LL7Q, sk-...L7Q) and tokens that look like a key.
_MASKED = re.compile(r"[A-Za-z0-9_\-]*\*{3,}[A-Za-z0-9_\-]*|[A-Za-z0-9_\-]{2,}(?:\u2026|\.{3})[A-Za-z0-9_\-]{2,}")
_KEYLIKE = re.compile(r"\b(?:sk-(?:ant-|or-|proj-)?|gsk_|xai-|r8_|AIza)[A-Za-z0-9_\-]{6,}")
_TOKEN = re.compile(r"[A-Za-z0-9_\-.+/=]{6,}")


def scrub_keys(text, key=None):
    """`text` without key material: never print a provider's error with a piece of your key in it."""
    s = str(text if text is not None else "")
    k = str(key or "")
    if len(k) >= 6:
        s = s.replace(k, "(your key)")
    s = _MASKED.sub(lambda m: "(a key, hidden)" if re.search(r"[A-Za-z0-9]", m.group(0)) else m.group(0), s)
    if len(k) >= 6:
        pieces = {k[i:i + 6] for i in range(len(k) - 5)}
        s = _TOKEN.sub(lambda m: "(your key)" if any(p in m.group(0) for p in pieces) else m.group(0), s)
    return _KEYLIKE.sub("(a key, hidden)", s)


def home():
    h = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    os.makedirs(h, exist_ok=True)
    if not IS_WIN:
        try:
            os.chmod(h, 0o700)
        except OSError:
            pass
    return h


def path(*parts):
    p = os.path.join(home(), *parts)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


def _replace_retry(src, dst, tries=20, delay=0.02):
    """os.replace, retried on Windows while another process holds dst open."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not IS_WIN or i == tries - 1:
                raise
            time.sleep(min(delay * (2 ** i), 0.25))


_TEMP_MAX_AGE = 3600


def _sweep_temps(d, base):
    """Remove .<base>.XXXX.tmp files left by a writer that was killed between create and rename (older than an hour, so a
    write in progress elsewhere is never touched). Best effort."""
    pre = "." + base + "."
    try:
        names = [n for n in os.listdir(d) if n.startswith(pre) and n.endswith(".tmp")]
    except OSError:
        return
    now = time.time()
    for n in names:
        q = os.path.join(d, n)
        try:
            st = os.lstat(q)
            if now - st.st_mtime > _TEMP_MAX_AGE and not os.path.islink(q):
                os.unlink(q)
        except OSError:
            pass
_WIN_SID = []


def _win_user_sid():
    """The string SID of the user this process runs as (S-1-5-21-...), or None. Cached."""
    if _WIN_SID:
        return _WIN_SID[0]
    import ctypes
    from ctypes import wintypes
    a32 = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.LocalFree.argtypes = [wintypes.HLOCAL]
    a32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    a32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    a32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    tok = wintypes.HANDLE()
    if not a32.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):   # TOKEN_QUERY
        return None
    try:
        n = wintypes.DWORD()
        a32.GetTokenInformation(tok, 1, None, 0, ctypes.byref(n))                    # TokenUser: ask the size
        buf = ctypes.create_string_buffer(n.value or 256)
        if not a32.GetTokenInformation(tok, 1, buf, len(buf), ctypes.byref(n)):
            return None
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]                 # TOKEN_USER.User.Sid
        out = wintypes.LPWSTR()
        if not a32.ConvertSidToStringSidW(psid, ctypes.byref(out)):
            return None
        try:
            _WIN_SID.append(out.value)
        finally:
            k32.LocalFree(out)
    finally:
        k32.CloseHandle(tok)
    return _WIN_SID[0]


def win_make_private(p):
    """Windows: give file p a protected DACL (no inherited entries) that lets only this user and SYSTEM in, the
    Windows form of 0600. A file under a folder shared with other users (C:\\lp, a group share) otherwise inherits
    read access for them. True when set; False where it cannot be (no ACLs: FAT, some network drives)."""
    import ctypes
    from ctypes import wintypes
    try:
        sid = _win_user_sid()
        if not sid:
            return False
        a32 = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.LocalFree.argtypes = [wintypes.HLOCAL]
        a32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG)]
        a32.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        sd = ctypes.c_void_p()
        if not a32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                "D:P(A;;FA;;;%s)(A;;FA;;;SY)" % sid, 1, ctypes.byref(sd), None):   # SDDL_REVISION_1; FA: full access
            return False
        try:
            # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
            return bool(a32.SetFileSecurityW(os.path.abspath(p), 0x00000004 | 0x80000000, sd))
        finally:
            k32.LocalFree(sd)
    except (OSError, AttributeError, ValueError):
        return False


def write_private(p, data, mode="w"):
    """Atomically write a file readable only by the user (0600 on POSIX; on Windows a protected DACL: this user + SYSTEM).

    A unique temp file is made in the same directory with O_CREAT|O_EXCL
    (and O_NOFOLLOW where the OS has it) at 0600, so the secret is never in a
    world-readable file, a planted symlink or a temp file shared with another
    writer. It is written, flushed and fsynced, then renamed over p. The temp
    file is removed on any error. mode is "w" (text, UTF-8) or "wb" (bytes).
    """
    if mode not in ("w", "wb"):
        raise ValueError("write_private mode must be 'w' or 'wb', got %r" % (mode,))
    if isinstance(data, str):
        data = data.encode("utf-8")
    elif not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("write_private needs str or bytes")
    d, base = os.path.split(os.path.abspath(p))
    # mkstemp: O_RDWR|O_CREAT|O_EXCL|O_NOFOLLOW|O_BINARY, mode 0600, random name.
    fd, tmp = tempfile.mkstemp(prefix="." + base + ".", suffix=".tmp", dir=d)
    try:
        if sys.platform.startswith("win"):
            win_make_private(tmp)          # before a byte is written; the rename keeps it
        with os.fdopen(fd, "wb") as f:
            if not IS_WIN and hasattr(os, "fchmod"):
                os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _replace_retry(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _sweep_temps(d, base)
    if not IS_WIN:
        try:
            dfd = os.open(d, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dfd)
        except OSError:
            pass
        finally:
            os.close(dfd)


def load_json(p, default=None):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(p, obj):
    write_private(p, json.dumps(obj, indent=2, sort_keys=True))


# config.json is shared by every lp/lpc process (login, keys, identity, vault, spaces, the hub ...). Most writers do
# c = config(); c[...] = ...; save_config(c), and two processes doing that at once used to drop each other's change.
# So config() remembers what it read, and save_config() takes the config lock, reads the file again and writes a
# three-way merge: only the keys this caller changed (against what it read) are applied over what is on disk now.
_CFG_READ = {}          # id(dict returned by config()) -> (that dict, a deep copy of what was read)
_CFG_READ_MAX = 64
_CFG_MU = __import__("threading").Lock()


def config_lock(timeout=None):
    """The cross-process lock for config.json (re-entrant in one process). Raises filelock.LockTimeout when busy."""
    from lp.lpc.filelock import FileLock      # lazy: filelock imports LpError from here
    return FileLock(path("config.json.lock"), timeout=timeout)


def _remember(c):
    import copy
    snap = copy.deepcopy(c)
    with _CFG_MU:
        _CFG_READ.pop(id(c), None)
        while len(_CFG_READ) >= _CFG_READ_MAX:
            _CFG_READ.pop(next(iter(_CFG_READ)))
        _CFG_READ[id(c)] = (c, snap)


def config():
    c = load_json(path("config.json"), {}) or {}
    if isinstance(c, dict):
        _remember(c)
    return c


_GONE = object()


def merge3(base, mine, theirs):
    """What `mine` changed against `base`, applied over `theirs` (dicts merge key by key, recursively; anything else:
    the changed side wins, and `mine` wins when both changed). Returns a new object; inputs are not modified."""
    if not (isinstance(base, dict) and isinstance(mine, dict) and isinstance(theirs, dict)):
        return mine
    out = dict(theirs)
    for k in set(base) | set(mine):
        b, m = base.get(k, _GONE), mine.get(k, _GONE)
        if m == b:
            continue                                    # untouched here: keep what is on disk (even a delete)
        if m is _GONE:
            out.pop(k, None)                            # deleted here
            continue
        t = theirs.get(k, _GONE)
        if isinstance(m, dict) and isinstance(t, dict):
            out[k] = merge3(b if isinstance(b, dict) else {}, m, t)
        else:
            out[k] = m
    return out


def save_config(c):
    """Write config.json under the config lock, merged with what other processes wrote since c was read (see above).
    A dict that did not come from config() is written as it is. c is updated in place to what was written."""
    with config_lock():
        with _CFG_MU:
            seen = _CFG_READ.get(id(c))
        if seen is not None and seen[0] is c:
            cur = load_json(path("config.json"), {}) or {}
            merged = merge3(seen[1], c, cur if isinstance(cur, dict) else {})
        else:
            merged = c
        save_json(path("config.json"), merged)
    if merged is not c:
        c.clear()
        c.update(merged)
    _remember(c)


def update_config(fn):
    """Read-modify-write config.json under the config lock: fn(c) changes c in place. Returns c."""
    with config_lock():
        c = config()
        fn(c)
        save_config(c)
        return c


def registry_url():
    return (os.environ.get("LP_REGISTRY") or config().get("registry") or DEFAULT_REGISTRY).rstrip("/")


def parse_ttl(s):
    m = re.match(r"^(\d+)\s*([smhd]?)$", str(s).strip())
    if not m:
        raise LpError("bad ttl %r (use 30m, 12h, 7d)" % s)
    n = int(m.group(1))
    return n * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


CUT = "The connection was cut. Run the same command again."   # a transfer that broke off (a server restart, the network)


def pid_alive(pid):
    """True while process `pid` runs. os.kill(pid, 0) is a liveness probe on POSIX only: on Windows signal 0 is
    CTRL_C_EVENT, which would interrupt a console process group instead of probing it."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if IS_WIN:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5      # ERROR_ACCESS_DENIED: it exists, owned by someone else
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                 # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _win_no_syn_retries(sock):
    """Windows: a connect to a closed port is not refused at once. The RST to the SYN is taken as a maybe and the SYN is
    sent again (about 2 s on a loopback port). SIO_TCP_INITIAL_RTO with TCP_INITIAL_RTO_NO_SYN_RETRANSMISSIONS turns that
    off for this socket. Only used for loopback addresses, where a SYN is never lost. True when set."""
    try:
        import ctypes
        from ctypes import wintypes
        ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
        ws2.WSAIoctl.argtypes = [ctypes.c_size_t, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p]

        class RTO(ctypes.Structure):     # TCP_INITIAL_RTO_PARAMETERS
            _fields_ = [("Rtt", ctypes.c_ushort), ("MaxSynRetransmissions", ctypes.c_ubyte)]
        arg = RTO(0xFFFF, 0xFE)          # TCP_INITIAL_RTO_UNSPECIFIED_RTT, TCP_INITIAL_RTO_NO_SYN_RETRANSMISSIONS
        n = wintypes.DWORD()
        return ws2.WSAIoctl(sock.fileno(), 0x98000011, ctypes.byref(arg), ctypes.sizeof(arg), None, 0, ctypes.byref(n),
                            None, None) == 0   # SIO_TCP_INITIAL_RTO
    except (OSError, AttributeError, ValueError):
        return False


def connect_tcp(host, port, timeout=None):
    """socket.create_connection((host, port), timeout), except that on Windows a closed loopback port is refused at once
    (see _win_no_syn_retries) instead of after about 2 s. The connected socket, or OSError."""
    import socket
    if not IS_WIN:
        return socket.create_connection((host, port), timeout)
    import ipaddress
    last = None
    for fam, typ, proto, _cn, addr in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        s = socket.socket(fam, typ, proto)
        try:
            if timeout is not None:
                s.settimeout(timeout)
            try:
                loop = ipaddress.ip_address(addr[0].split("%", 1)[0]).is_loopback
            except ValueError:
                loop = False
            if loop:
                _win_no_syn_retries(s)
            s.connect(addr)
            return s
        except OSError as e:
            last = e
            s.close()
    raise last or OSError("getaddrinfo returned nothing for %s" % host)


def now():
    return int(time.time())


def log(msg):
    """Append to keyd.log. Callers must never pass key values; values are masked before logging."""
    line = "%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg)
    try:
        with open(path("keyd.log"), "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


ME_TTL = 30   # seconds: whoami-style account reads are reused this long (LP_NO_CACHE=1 turns it off)


def cached(name, ttl, fn):
    """fn()'s JSON answer from ~/.logicpacks/cache/<name>.json when it is younger than ttl seconds, else fn() (then stored).
    Errors are never cached. Only for reads that say who you are; never pass anything that holds a secret."""
    if os.environ.get("LP_NO_CACHE"):
        return fn()
    p = os.path.join(home(), "cache", name + ".json")
    d = load_json(p)
    if isinstance(d, dict) and 0 <= time.time() - d.get("t", 0) < ttl:
        return d.get("v")
    v = fn()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        save_json(p, {"t": time.time(), "v": v})
    except (OSError, TypeError, ValueError):
        pass
    return v


def uncache(prefix):
    d = os.path.join(home(), "cache")
    try:
        for n in os.listdir(d):
            if n.startswith(prefix) and n.endswith(".json"):
                os.remove(os.path.join(d, n))
    except OSError:
        pass


_CMD_NAME = []


def cmd_name():
    """The command to tell people to type. Run as `logicpacks` (all that pip/pipx install): "lp" only when `lp` on PATH is
    LogicPacks too (the curl installer's wrapper, lp's own shim), else "logicpacks": on macOS /usr/bin/lp is the printer
    command (CUPS), and "run `lp login --finish`" sent people to it (E2E r1, 28 Dec). Run any other way: "lp".
    LP_CMD_NAME=lp|logicpacks overrides."""
    if _CMD_NAME:
        return _CMD_NAME[0]
    name = os.environ.get("LP_CMD_NAME") or ""
    typed = os.path.basename(sys.argv[0] if sys.argv else "").lower()
    if name not in ("lp", "logicpacks") and not typed.startswith("logicpacks"):
        name = "lp"         # run as `lp`, `python -m lp` or lp.pyz: `lp` is this lp
    elif name not in ("lp", "logicpacks"):
        import shutil
        shim = os.path.realpath(path("shim-bin"))
        f, name = shutil.which("lp"), "logicpacks"
        if f:
            real = os.path.realpath(f)
            if os.path.dirname(real) == shim:
                name = "lp"
            else:
                try:
                    with open(real, "rb") as fh:
                        head = fh.read(4096)
                    if b"lp.cli" in head or b"lp.pyz" in head or b"logicpacks" in head.lower():
                        name = "lp"
                except OSError:
                    pass
    _CMD_NAME.append(name)
    return name


_CMD_RE = re.compile(r"(`|\b(?:usage:|run|Run|try|Try|then|Next:) )lp(?=[ `\n])")


def say_cmd(text):
    """`text` with each command to type written with cmd_name(): "`lp x`" -> "`logicpacks x`" where `lp` is not LogicPacks."""
    if cmd_name() == "lp" or "lp" not in text:
        return text
    return _CMD_RE.sub(r"\1logicpacks", text)


def lp_command():
    """argv prefix that runs this lp (pyz or package)."""
    main = sys.modules.get("__main__")
    f = getattr(main, "__file__", "") or ""
    if ".pyz" in f:
        return [sys.executable, f.split(".pyz")[0] + ".pyz"]
    if os.path.basename(f) == "lp-boot.py":      # started as `python3 -S lp-boot.py` (workspaces): the same way again
        return [sys.executable, "-S", f]
    return [sys.executable, "-m", "lp"]
