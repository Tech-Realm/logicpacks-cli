import json
import os
import re
import sys
import time

DEFAULT_REGISTRY = "https://api.logicpacks.io"
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"


class LpError(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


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
