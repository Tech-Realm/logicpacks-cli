"""One server per folder per kind. ~/.logicpacks/run/<hash>.json holds {pid, port, kind, folder, url, state, bin,
started}; <hash> = sha256(realpath(folder) NUL kind)[:16]. A second `lpc code .` finds the file, checks the pid is alive
and GET /healthz answers, and reuses that server; otherwise it starts one under <hash>.lock (O_EXCL, stale after 30 s
or when its pid is gone), so two lpc runs at once still give one server.

Light on purpose: os/json/socket/time only on the reuse path.
"""
import hashlib
import json
import os
import socket
import time

from . import paths

LOCK_STALE = 30.0


def folder_of(path):
    return os.path.realpath(os.path.abspath(os.path.expanduser(path or ".")))


def key(folder, kind):
    return hashlib.sha256((folder_of(folder) + "\0" + kind).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def state_file(folder, kind):
    return os.path.join(paths.run_dir(), key(folder, kind) + ".json")


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if paths.IS_WIN:
        from lp.util import pid_alive as _w
        return _w(pid)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def http_get(port, path="/healthz", timeout=0.3, host="127.0.0.1"):
    """(status, body) of a plain GET on localhost, or (0, b'') — raw socket, so no http/urllib import."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(("GET %s HTTP/1.0\r\nHost: %s:%d\r\nConnection: close\r\n\r\n" % (path, host, int(port))).encode())
            buf = b""
            while len(buf) < 65536:
                b = s.recv(8192)
                if not b:
                    break
                buf += b
    except (OSError, ValueError):
        return 0, b""
    head, _, body = buf.partition(b"\r\n\r\n")
    try:
        return int(head.split(b" ", 2)[1]), body
    except (IndexError, ValueError):
        return 0, b""


def healthy(entry, timeout=0.3):
    if not isinstance(entry, dict) or not pid_alive(entry.get("pid")):
        return False
    st, _ = http_get(entry.get("port") or 0, entry.get("health") or "/healthz", timeout=timeout)
    return st == 200


def read(folder, kind):
    try:
        with open(state_file(folder, kind), "rb") as f:
            d = json.loads(f.read() or b"{}")
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def live(folder, kind, timeout=0.3):
    """The registry entry of a running, healthy server for (folder, kind), else None."""
    e = read(folder, kind)
    return e if e and healthy(e, timeout) else None


def write(folder, kind, entry):
    p = state_file(folder, kind)
    tmp = p + ".%d.tmp" % os.getpid()
    d = dict(entry, kind=kind, folder=folder_of(folder))
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    if not paths.IS_WIN:
        os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return d


def remove(folder, kind):
    try:
        os.remove(state_file(folder, kind))
    except OSError:
        pass


def entries():
    """Every registry entry on this computer (live or not)."""
    out = []
    d = paths.run_dir()
    for n in sorted(os.listdir(d)):
        if len(n) == 21 and n.endswith(".json"):
            try:
                with open(os.path.join(d, n), "rb") as f:
                    e = json.loads(f.read() or b"{}")
            except (OSError, ValueError):
                continue
            if isinstance(e, dict) and e.get("kind"):
                e["_file"] = os.path.join(d, n)
                out.append(e)
    return out


class Lock:
    """An exclusive lock file for (folder, kind); waits up to `wait` seconds, breaks a stale one."""

    def __init__(self, folder, kind, wait=15.0):
        self.path = os.path.join(paths.run_dir(), key(folder, kind) + ".lock")
        self.wait = wait

    def __enter__(self):
        t0 = time.time()
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                if self._stale():
                    try:
                        os.remove(self.path)
                    except OSError:
                        pass
                    continue
                if time.time() - t0 > self.wait:
                    raise TimeoutError("another lpc is starting this server (lock %s)" % self.path)
                time.sleep(0.02)
            except PermissionError:
                # Windows: creating a file that another process is still deleting (or has open while it is being
                # created) fails with EACCES, not EEXIST. It clears in milliseconds: wait like a held lock, and only a
                # lasting one is a real permission problem.
                if os.name != "nt" or time.time() - t0 > self.wait:
                    raise
                time.sleep(0.02)

    def _stale(self):
        try:
            age = time.time() - os.path.getmtime(self.path)
            with open(self.path) as f:
                pid = f.read().strip()
        except OSError:
            return False
        return age > LOCK_STALE or (pid.isdigit() and not pid_alive(pid))

    def __exit__(self, *a):
        # Windows: while another lpc reads the lock file (_stale), deleting it fails with a sharing violation
        # (PermissionError). Left behind, the lock would look held by a live pid until LOCK_STALE: retry briefly.
        t0 = time.time()
        while True:
            try:
                os.remove(self.path)
                return
            except PermissionError:
                if os.name != "nt" or time.time() - t0 > 2.0:
                    return
                time.sleep(0.01)
            except OSError:
                return


def free_port(host="127.0.0.1"):
    s = socket.socket()
    try:
        s.bind((host, 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _http(port, method, path, body=b"", cookie="", timeout=2.0):
    """(status, headers lower-cased, body) of one request to 127.0.0.1:port, or (0, {}, b'')."""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as s:
            s.settimeout(timeout)
            h = "%s %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: %d\r\n" % (
                method, path, int(port), len(body))
            if cookie:
                h += "Cookie: %s\r\n" % cookie
            s.sendall((h + "\r\n").encode() + body)
            buf = b""
            while len(buf) < 65536:
                c = s.recv(8192)
                if not c:
                    break
                buf += c
    except (OSError, ValueError):
        return 0, {}, b""
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    hd = {}
    for l in lines[1:]:
        k, _, v = l.partition(":")
        hd.setdefault(k.strip().lower(), []).append(v.strip())
    try:
        return int(lines[0].split(" ", 2)[1]), hd, rest
    except (IndexError, ValueError):
        return 0, {}, b""


def _owner_token(e):
    """A one-time owner pair token for the lpws of entry `e`, minted by its own binary (`lpws pair`: it takes the lock the
    server reads under, on Windows too), or None."""
    b, state = e.get("bin"), e.get("state")
    if not b or not state or not os.path.isdir(state) or not os.path.basename(str(b)).lower().startswith("lpws"):
        return None
    import subprocess
    try:
        r = subprocess.run([b, "pair", "--state", state, "--label", "owner", "--ttl", "60"], capture_output=True, timeout=5,
                           stdin=subprocess.DEVNULL, creationflags=0x08000000 if paths.IS_WIN else 0)   # CREATE_NO_WINDOW
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout.decode("utf-8", "replace").strip().splitlines() if r.returncode == 0 else []
    return out[-1].strip() if out and out[-1].strip() else None


def clean_stop(e, wait=3.0):
    """Ask the lpws of entry `e` to stop itself: pair as the owner, then POST /api/stop. lpws then ends its terminals and
    commands, saves them for the next start and removes its server.json, which a TerminateProcess (os.kill on Windows) skips.
    True when the process is gone within `wait` seconds."""
    pid, port = e.get("pid"), e.get("port")
    if not port:
        return False
    tok = _owner_token(e)
    if not tok:
        return False
    st, hd, _ = _http(port, "POST", "/api/pair", json.dumps({"token": tok}).encode())
    cookie = (hd.get("set-cookie") or [""])[0].split(";")[0]
    if st != 200 or not cookie:
        return False
    st, _, _ = _http(port, "POST", "/api/stop", b"{}", cookie=cookie)
    if st != 200:
        return False
    t0 = time.time()
    while pid_alive(pid) and time.time() - t0 < wait:
        if hasattr(os, "WNOHANG"):                    # POSIX: our own child stays 'alive' until reaped
            try:
                os.waitpid(int(pid), os.WNOHANG)
            except (ChildProcessError, OSError, ValueError):
                pass
        time.sleep(0.05)
    return not pid_alive(pid)


def _posix_term(pid, wait=3.0, group=False):
    """SIGTERM, wait up to `wait` s (reaping our own child), then SIGKILL. group=True signals the process group `pid` leads
    (what lpws hub starts its children as: the child and everything it started), when it does lead one."""
    import signal
    pid = int(pid)
    if group:
        try:
            group = os.getpgid(pid) == pid   # lpc-posix-ok: _posix_term runs only off Windows (kill_tree / stop_entry branch on paths.IS_WIN)
        except OSError:
            group = False
    send = (lambda sig: os.killpg(pid, sig)) if group else (lambda sig: os.kill(pid, sig))   # lpc-posix-ok: _posix_term runs only off Windows (kill_tree / stop_entry branch on paths.IS_WIN)
    send(signal.SIGTERM)
    t0 = time.time()
    while pid_alive(pid) and time.time() - t0 < wait:
        try:
            os.waitpid(pid, os.WNOHANG)      # lpc-posix-ok: off Windows only (_posix_term); our own child: reap it so it stops being 'alive'
        except ChildProcessError:
            pass
        time.sleep(0.02)
    if pid_alive(pid):
        send(signal.SIGKILL)   # lpc-posix-ok: _posix_term runs only off Windows (kill_tree / stop_entry branch on paths.IS_WIN)
    elif group:
        try:
            os.killpg(pid, signal.SIGKILL)   # lpc-posix-ok: off Windows only (_posix_term); what the group left behind
        except OSError:
            pass


def kill_tree(pid, wait=3.0, group=False):
    """End process `pid` and everything it started. True when it is gone.

    Windows: `taskkill /T /F /PID` (the whole tree: m70's ffmpeg, uv's jupyter, the hub's children), then
    TerminateProcess (os.kill) if it still runs. POSIX: SIGTERM, then SIGKILL after `wait` s (group=True: its process
    group, when it leads one)."""
    if not pid_alive(pid):
        return True
    try:
        if paths.IS_WIN:
            import subprocess
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, timeout=30,
                               stdin=subprocess.DEVNULL, creationflags=0x08000000)       # CREATE_NO_WINDOW
            except (OSError, ValueError, subprocess.TimeoutExpired):     # ValueError: no taskkill flags (a mocked nt)
                pass
            t0 = time.time()
            while pid_alive(pid) and time.time() - t0 < wait:
                time.sleep(0.05)
            if pid_alive(pid):
                import signal
                os.kill(int(pid), signal.SIGTERM)          # TerminateProcess: at least the process itself
        else:
            _posix_term(pid, wait, group)
    except (OSError, ValueError):
        pass
    t0 = time.time()
    while pid_alive(pid) and time.time() - t0 < 1.0:
        time.sleep(0.02)
    return not pid_alive(pid)


def norm_path(p):
    """A folder path for comparing: the Windows verbatim prefix (backslash backslash ? backslash, what Rust's canonicalize
    gives lpws and m70) dropped, then realpath + normcase."""
    p = str(p or "")
    if p.startswith("\\\\?\\UNC\\"):
        p = "\\\\" + p[8:]
    elif p.startswith("\\\\?\\"):
        p = p[4:]
    return os.path.normcase(folder_of(p)) if p else ""


def shown_path(p):
    """A folder path as lpc prints it (--json too): the Windows verbatim prefix Rust's canonicalize gives lpws and m70
    dropped, so every entry looks like the plain paths the registry keeps."""
    if p is None:
        return None
    p = str(p)
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def _parents_win():
    """{pid: parent pid} of every process (Toolhelp32 snapshot), or {}."""
    import ctypes
    from ctypes import wintypes

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32First.argtypes = k.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(PE)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x00000002, 0)          # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return {}
    out = {}
    try:
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k.Process32First(snap, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = int(e.th32ParentProcessID)
            ok = k.Process32Next(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return out


def _parents_posix():
    """{pid: parent pid} of every process (`ps -A -o pid=,ppid=`), or {}."""
    import subprocess
    try:
        r = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, timeout=5, stdin=subprocess.DEVNULL)   # lpc-posix-ok: the POSIX half of parents(); Windows uses the Toolhelp snapshot
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for line in r.stdout.decode("ascii", "replace").splitlines():
        w = line.split()
        if len(w) == 2 and w[0].isdigit() and w[1].isdigit():
            out[int(w[0])] = int(w[1])
    return out


def ancestors():
    """The pids whose process tree this lpc runs in: itself, its parent, and so on up (an agent's lpc inside a hub or lpws
    terminal has that server here). Stopping one of them as a tree (taskkill /T) would end this lpc halfway."""
    me = os.getpid()
    out = {me}
    try:
        parents = _parents_win() if paths.IS_WIN else _parents_posix()
    except Exception:                  # noqa: no ctypes / ps: the parent at least
        parents = {}
    if not parents and hasattr(os, "getppid"):
        parents = {me: os.getppid()}
    p = parents.get(me)
    while p and p not in out and len(out) < 256:
        out.add(p)
        p = parents.get(p)
    return out


def holds_me(pid, group=False, mine=None):
    """Would stopping `pid` (group=True: its process group, POSIX) end this lpc too?"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid in (mine if mine is not None else ancestors()):
        return True
    if group and not paths.IS_WIN:
        try:
            return os.getpgid(0) == pid
        except OSError:
            return False
    return False


def stop_entry(e, wait=3.0, drop_file=True):
    """Stop the server of registry entry `e` and drop its file. True when it was running. Windows: lpws is asked to stop
    itself first (clean_stop), then the process tree is ended (kill_tree: taskkill /T); POSIX: SIGTERM, then SIGKILL."""
    pid = e.get("pid")
    was = pid_alive(pid)
    if was:
        try:
            if paths.IS_WIN:
                # Windows has no SIGTERM: os.kill is TerminateProcess, which ends lpws without its clean stop. Ask it first.
                if not clean_stop(e, wait) and pid_alive(pid):
                    kill_tree(pid, wait)
            else:
                _posix_term(pid, wait)
        except (OSError, ValueError):
            pass
    if not drop_file:
        return was
    f = e.get("_file") or state_file(e.get("folder") or ".", e.get("kind") or "")
    try:
        os.remove(f)
    except OSError:
        pass
    return was
