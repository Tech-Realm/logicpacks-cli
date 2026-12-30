import json
import os
import re
import sys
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


def write_private(p, data, mode="w"):
    """Write a file readable only by the user (0600 on POSIX)."""
    tmp = p + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)
    os.replace(tmp, p)
    if not IS_WIN:
        os.chmod(p, 0o600)


def load_json(p, default=None):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(p, obj):
    write_private(p, json.dumps(obj, indent=2, sort_keys=True))


def config():
    return load_json(path("config.json"), {}) or {}


def save_config(c):
    save_json(path("config.json"), c)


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
