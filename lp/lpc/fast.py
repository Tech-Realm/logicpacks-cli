"""The reuse fast path of `lpc code DIR` / `lpc DIR`: when a healthy server already runs for the folder, open it with a fresh
pair link without importing anything heavy and without starting a process for the token.

Imports: os, sys, json, time, _socket, fcntl and the sha256 builtin only. The pair token goes straight into the server's
<state>/auth.json under flock(<state>/auth.lock), the format lpws documents as shared with python writers (auth.rs):
  {"pairings": [{"hash": sha256hex(token), "label", "created", "expires"}], "clients": [...]}
lpws sees the change at its next request (it stats the file each time). Returns None whenever anything is not as expected:
the caller then takes the full path (lp/lpc/folder.py), which also starts servers.
"""
import json
import os
import sys
import time

TOKEN_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"  # lp-scan: allow (not a secret)
PAIR_TTL = 300
LINK = "http://127.0.0.1:%d/pair#token=%s"


def _sha256hex(b):
    try:
        from _sha2 import sha256          # 3.12+: the builtin, without OpenSSL's start-up
    except ImportError:
        try:
            from _sha256 import sha256    # 3.9 - 3.11
        except ImportError:
            from hashlib import sha256
    return sha256(b).hexdigest()


def home():
    return os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")


def folder_of(path):
    return os.path.realpath(os.path.abspath(os.path.expanduser(path or ".")))


def key(folder, kind):
    """Same as registry.key (kept in step by tests/test_lpc.py)."""
    return _sha256hex((folder_of(folder) + "\0" + kind).encode("utf-8", "surrogateescape"))[:16]


def healthy(port, path="/healthz", timeout=0.3):
    import _socket
    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(("127.0.0.1", int(port)))
        s.sendall(("GET %s HTTP/1.0\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\n\r\n" % (path, int(port))).encode())
        head = s.recv(64)
    except (OSError, ValueError):
        return False
    finally:
        s.close()
    return head[9:12] == b"200"


def new_token(n=32):
    return "".join(TOKEN_ALPHABET[b & 63] for b in os.urandom(n))


def pair_into(state, label="owner", ttl=PAIR_TTL):
    """Mint a one-time pair token for the lpws whose state folder is `state` (POSIX: flock). The token, or None."""
    try:
        import fcntl
    except ImportError:
        return None
    if not os.path.isdir(state):
        return None
    tok = new_token()
    t = int(time.time())
    lk = os.open(os.path.join(state, "auth.lock"), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(lk, fcntl.LOCK_EX)
        f = os.path.join(state, "auth.json")
        try:
            with open(f, "rb") as fh:
                v = json.loads(fh.read() or b"{}")
        except FileNotFoundError:
            v = {}
        except (OSError, ValueError):
            return None                      # never overwrite a file we cannot read
        if not isinstance(v, dict):
            return None
        for k in ("pairings", "clients"):
            if not isinstance(v.get(k), list):
                v[k] = []
        v["pairings"] = [p for p in v["pairings"] if isinstance(p, dict) and int(p.get("expires") or 0) > t]
        v["pairings"].append({"hash": _sha256hex(tok.encode()), "label": label, "created": t, "expires": t + ttl})
        tmp = os.path.join(state, "auth.json.%d.tmp" % os.getpid())
        fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(v, out, indent=1)
        os.replace(tmp, f)
    finally:
        os.close(lk)                         # closing drops the flock
    return tok


def _on(name):
    return (os.environ.get(name) or "").strip().lower() not in ("", "0", "false", "no", "off")     # as out._on


def open_url(url):
    """Open the browser without the subprocess module (posix_spawn, new session). True when started."""
    if _on("LPC_NO_BROWSER") or not hasattr(os, "posix_spawn"):
        return False
    if sys.platform == "darwin":
        exe = "/usr/bin/open"
    else:
        exe = next((os.path.join(d, "xdg-open") for d in os.environ.get("PATH", "").split(os.pathsep)
                    if d and os.access(os.path.join(d, "xdg-open"), os.X_OK)), None)
    if not exe or not os.path.exists(exe):
        return False
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        try:
            os.posix_spawn(exe, [exe, url], os.environ, setsid=True,
                           file_actions=[(os.POSIX_SPAWN_DUP2, devnull, 0), (os.POSIX_SPAWN_DUP2, devnull, 1),
                                         (os.POSIX_SPAWN_DUP2, devnull, 2)])
        finally:
            os.close(devnull)
        return True
    except OSError:
        return False


def try_reuse(kind, argv, label=None):
    """The exit code when a live server of `kind` for the folder in `argv` was reused, else None (take the full path)."""
    if sys.platform.startswith("win"):
        return None
    t0 = time.perf_counter()
    # global flags arrive as env (out.strip_globals: LPC_JSON, LPC_NO_BROWSER); literal ones too when called directly
    folder, no_open, as_json = None, _on("LPC_NO_BROWSER"), _on("LPC_JSON")
    for a in argv:
        if a == "--no-open":
            no_open = True
        elif a == "--json":
            as_json = True
        elif a.startswith("-") or folder is not None:
            return None                      # anything else: the full path explains it
        else:
            folder = a
    folder = folder_of(folder or ".")
    try:
        with open(os.path.join(home(), "run", key(folder, kind) + ".json"), "rb") as f:
            e = json.loads(f.read())
        pid, port, state = int(e["pid"]), int(e["port"]), e["state"]
        if e.get("pair") not in (None, "auth.json"):
            return None
        if sys.platform.startswith("win"):            # not reached today (try_reuse returns early there); os.kill(pid, 0)
            from lp.util import pid_alive as _w       # is no probe on Windows (signal 0 is CTRL_C_EVENT)
            if not _w(pid):
                return None
        else:
            os.kill(pid, 0)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not healthy(port, e.get("health") or "/healthz"):
        return None
    tok = pair_into(state)
    if not tok:
        return None
    url = LINK % (port, tok)
    opened = False if no_open else open_url(url)
    ms = int((time.perf_counter() - t0) * 1000)
    if as_json:          # the same object open_folder emits; out.run adds command and exit_code
        sys.stdout.write(json.dumps({"ok": True, "kind": kind, "folder": folder, "url": url, "port": port, "pid": pid,
                                     "reused": True, "ms": ms, "opened": opened}, separators=(",", ":")) + "\n")
    else:
        print("%s %s: %s" % (label or kind, os.path.basename(folder) or folder, url))
        sys.stderr.write("(reused in %d ms%s)\n" % (ms, "" if opened else "; open the link above"))
    return 0
