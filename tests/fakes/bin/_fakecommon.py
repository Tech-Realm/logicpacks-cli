"""Shared bits of the fake CLIs in this folder (cloudflared, wrangler, gh): state, scenario and the call log.

Everything lives in $FAKE_BINS_DIR (made by tests/fakes/bins.py fake_bins()):
  state.json   the scenario (what is signed in, what fails) plus what the fakes made (tunnels, repos, deploys, live proxies)
  log.jsonl    one line per call: tool, argv, cwd, pid, which secret env vars were SET (never their values)
Secrets are never written: only whether TUNNEL_TOKEN / CLOUDFLARE_API_TOKEN / GH_TOKEN were in the environment and whether a
token-looking value was on the command line, so tests can prove that secrets travel in the environment only. A secret is
found anywhere inside an argument (a token in a git URL, an "Authorization: token ..." header, --token=V), cut out of the
logged argument and flagged with secret_in_argv=True.
"""
import json
import os
import re
import subprocess
import sys
import time

SECRET_ENV = ("TUNNEL_TOKEN", "CLOUDFLARE_API_TOKEN", "CF_API_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
# env values that are secret but not reported in secret_env (the Host header secret of a share tunnel)
SECRET_VALUE_ENV = SECRET_ENV + ("TUNNEL_HTTP_HOST_HEADER",)


def fake_dir():
    d = os.environ.get("FAKE_BINS_DIR")
    if not d:
        sys.stderr.write("fake CLI: FAKE_BINS_DIR is not set (use tests/fakes/bins.py fake_bins())\n")
        sys.exit(97)
    return d


def _state_path(d=None):
    return os.path.join(d or fake_dir(), "state.json")


class _Lock:
    """A cross-process lock (mkdir is atomic on POSIX and Windows). d: the fake dir (default $FAKE_BINS_DIR)."""

    def __init__(self, d=None):
        self.d = d

    def __enter__(self):
        self.p = os.path.join(self.d or fake_dir(), "state.lock")
        t0 = time.time()
        while True:
            try:
                os.mkdir(self.p)
                return self
            except (FileExistsError, PermissionError):
                # PermissionError: Windows, the lock dir of the last holder is still being deleted (delete pending)
                if time.time() - t0 > 10:   # a fake killed while holding it: take it over
                    return self
                time.sleep(0.01)

    def __exit__(self, *a):
        try:
            os.rmdir(self.p)
        except OSError:
            pass


def load(d=None):
    for _ in range(100):
        try:
            with open(_state_path(d), encoding="utf-8") as f:
                return json.load(f)
        except PermissionError:   # Windows: state.json is being replaced this very moment; {} here would wipe it on save
            time.sleep(0.01)
        except (OSError, ValueError):
            return {}
    return {}


def _save(st, d=None):
    tmp = _state_path(d) + ".%d.%d.tmp" % (os.getpid(), id(st))
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    for _ in range(50):
        try:
            os.replace(tmp, _state_path(d))
            return
        except PermissionError:   # Windows: a reader has it open for a moment
            time.sleep(0.02)
    os.replace(tmp, _state_path(d))


def update(fn, d=None):
    """Read-modify-write the state under the lock: fn(state) changes it in place and may return a value.
    d: the fake dir (tests/fakes/bins.py passes its root; the fakes use $FAKE_BINS_DIR)."""
    with _Lock(d):
        st = load(d)
        r = fn(st)
        _save(st, d)
        return r


def scen(key, default=None):
    return load().get("scenario", {}).get(key, default)


# GitHub tokens anywhere in an argument (URL userinfo, auth header); Cloudflare run tokens (base64 JSON, start "eyJ")
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?:gh[opsu]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|eyJ[A-Za-z0-9+/=_.-]+)")
TOKEN_FLAGS = ("--token", "--api-token", "--http-host-header")   # every value after these is a secret
REDACTED = "<redacted>"


def _env_secrets():
    """Secret values from the environment, longest first (values under 6 chars would redact ordinary text)."""
    return sorted({os.environ[k] for k in SECRET_VALUE_ENV if len(os.environ.get(k) or "") >= 6}, key=len, reverse=True)


def redact(text, secrets=None):
    """text with every secret value / token-looking run replaced by <redacted>; (new_text, found)."""
    if not isinstance(text, str):
        return text, False
    out = text
    for v in (_env_secrets() if secrets is None else secrets):
        out = out.replace(v, REDACTED)
    out = TOKEN_RE.sub(REDACTED, out)
    return out, out != text


def redact_argv(argv):
    """(argv with secrets cut out, found): values after --token/--api-token/--http-host-header (also --flag=V) are dropped
    whole; env secret values and token-looking runs are cut out wherever they appear inside an argument."""
    secrets = _env_secrets()
    out, found = [], False
    for i, a in enumerate(argv):
        if i and argv[i - 1] in TOKEN_FLAGS:
            out.append(REDACTED)
            found = True
            continue
        flag = next((f for f in TOKEN_FLAGS if a.startswith(f + "=")), None)
        if flag:
            out.append(flag + "=" + REDACTED)
            found = True
            continue
        r, hit = redact(a, secrets)
        out.append(r)
        found = found or hit
    return out, found


def _scrub(v, secrets):
    if isinstance(v, str):
        return redact(v, secrets)[0]
    if isinstance(v, list):
        return [_scrub(x, secrets) for x in v]
    if isinstance(v, dict):
        return {k: _scrub(x, secrets) for k, x in v.items()}
    return v


def log(tool, argv, **extra):
    """One line in log.jsonl. Secrets in argv are cut out (and flagged: secret_in_argv); extra string fields are scrubbed
    the same way. Secret values are never written."""
    clean, found = redact_argv(argv)
    secrets = _env_secrets()
    rec = {"tool": tool, "argv": clean, "cwd": redact(os.getcwd(), secrets)[0], "pid": os.getpid(), "t": round(time.time(), 3),
           "secret_env": sorted(k for k in SECRET_ENV if os.environ.get(k)), "secret_in_argv": found}
    rec.update({k: _scrub(v, secrets) for k, v in extra.items()})
    line = json.dumps(rec, sort_keys=True) + "\n"
    with open(os.path.join(fake_dir(), "log.jsonl"), "a", encoding="utf-8") as f:
        f.write(line)


# ------------------------------------------------------------------ process identity (so cleanup never signals a reused pid)
def adopt_launcher(exe):
    """Called by the __main__.py inside <tool>.exe: when this Python's parent is that very .exe (the launcher, Windows), the
    pid callers hold is the parent's (my_pid). Run as `python tool.exe` the parent is someone else: nothing changes."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        ppid = os.getppid()
        h = k32.OpenProcess(0x1000, False, ppid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return
        try:
            buf = ctypes.create_unicode_buffer(32768)
            n = wintypes.DWORD(len(buf))
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return
        finally:
            k32.CloseHandle(h)
        # by name: paths differ in spelling (8.3 short names like RUNNER~1, \\?\ prefixes); a parent called
        # <tool>.exe that runs this very fake is its launcher
        if os.path.basename(buf.value).lower() == os.path.basename(exe).lower():
            sys.fakebins_launcher_pid = ppid
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
        return


def my_pid():
    """The pid a caller holds for this fake: os.getpid(), or on Windows under a <tool>.exe launcher (bins.build_exe_launchers)
    the launcher's, which runs this Python as its child (like the real cloudflared.exe, it is the pid lp kills; killing the
    launcher ends the fake through its job object)."""
    return getattr(sys, "fakebins_launcher_pid", None) or os.getpid()


def alive(pid):
    if sys.platform.startswith("win"):
        return proc_ident(pid) is not None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:   # exists but is not ours: certainly not a fake we started
        return False
    except OSError:
        return False
    return True


def _win_start_time(pid):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
            return None
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
            return None
        return "win:%d" % ((c.dwHighDateTime << 32) | c.dwLowDateTime)
    finally:
        k32.CloseHandle(h)


def proc_ident(pid):
    """A string that names this exact process (pid + start time), or None when it is gone / a zombie / unreadable.
    Linux: /proc start ticks; macOS/BSD: ps lstart; Windows: process creation FILETIME."""
    try:
        if sys.platform.startswith("win"):
            return _win_start_time(pid)
        if os.path.isfile("/proc/%d/stat" % pid):
            with open("/proc/%d/stat" % pid) as f:
                rest = f.read().rsplit(")", 1)[1].split()
            if rest[0] in ("Z", "X"):
                return None
            return "linux:%s" % rest[19]   # field 22: starttime
        p = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        out = p.stdout.strip()
        if p.returncode != 0 or not out or out.startswith("Z"):
            return None
        return "ps:" + " ".join(out.split()[1:])
    except Exception:
        return None


def opt(argv, *names, default=None):
    """Value of --name V or --name=V (first of names found)."""
    for i, a in enumerate(argv):
        for n in names:
            if a == n and i + 1 < len(argv):
                return argv[i + 1]
            if a.startswith(n + "="):
                return a.split("=", 1)[1]
    return default


def positional(argv, takes_value=()):
    """argv without flags (and without the values of the flags listed in takes_value)."""
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
            continue
        if a.startswith("-"):
            if a in takes_value:
                skip = True
            continue
        out.append(a)
    return out


def say(txt, err=False):
    s = sys.stderr if err else sys.stdout
    s.write(txt if txt.endswith("\n") else txt + "\n")
    s.flush()


def utf8_stdio():
    """Real wrangler/gh print emoji; keep that from crashing on a Windows code page."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
