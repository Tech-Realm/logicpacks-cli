"""JupyterLab on demand for one folder: what the lpc hub's Jupyter tile calls.

    python -m lp.jupyterlocal start  [DIR | --root DIR] [--port N|0] [--hub-origin URL] [--uv PATH] [--base-url /x/]
                                     [--timeout S] [--json]
    python -m lp.jupyterlocal status [DIR | --root DIR] [--json]
    python -m lp.jupyterlocal stop   [DIR | --root DIR] [--json]

start() runs `uv tool run --from jupyterlab jupyter-lab` (the same command lpws hub uses for its jupyter kind; `uvx
--from jupyterlab jupyter-lab` when only uvx is there) for the folder, bound to 127.0.0.1 only, on a free port (--port 0
or no --port), with a fresh token, --no-browser, notebook dir = the folder. The JSON answer carries url and token.

Framing (the hub's Jupyter tile shows JupyterLab in an iframe): every response carries
    Content-Security-Policy: frame-ancestors 'self' <hub origin>
set through ServerApp.tornado_settings headers, and no X-Frame-Options, so only the hub page (and JupyterLab's own
nested frames: the HTML/PDF viewers of files/) may frame it; any other site is refused by the browser. The hub origin
comes from --hub-origin, else $LPC_HUB_ORIGIN, else the address the running hub wrote to <LP_HOME>/hub/url. With none
known the policy is Jupyter's own default (frame-ancestors 'self'). A live server whose policy differs from the asked
one (the hub restarted on another port) is restarted, not reused. The
token goes to Jupyter through the JUPYTER_TOKEN environment variable, never on the command line, and Jupyter is told
to print a display URL without it, so neither `ps` nor the log file shows it. State lives in
~/.logicpacks/jupyter/<hash of folder>.json (mode 0600; LP_HOME moves ~/.logicpacks). A second start for the same
folder reuses the live server. stop() kills only the process this module started: the pid's command line must still
be the jupyter command for the recorded port. Stdlib only; Windows-safe (no killpg/os.kill(pid, 0) there).

Exit codes: 0 ok (status: running), 1 error (status: not running), 2 usage, 3 uv missing (JSON: "need": "uv"; the
hub then offers `python -m lp.uvboot ensure --json`, the pinned sha256-checked uv install).
uv is looked for in: the uv argument, $LP_UV, PATH, ~/.logicpacks/bin (where lp.uvboot puts it), ~/.logicpacks/uv.
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

WIN = os.name == "nt"
EXE = ".exe" if WIN else ""
DEFAULT_TIMEOUT = 120.0            # the first run may download jupyterlab through uv
UV_MISSING = "uv not found: install uv or run lpc doctor"

EXIT_OK, EXIT_ERR, EXIT_USAGE, EXIT_NO_UV = 0, 1, 2, 3
_children = []                     # Popen objects we started: kept so a long-lived caller (the hub) can reap them


class JupyterError(RuntimeError):
    code = EXIT_ERR


class UvMissing(JupyterError):
    code = EXIT_NO_UV


# ---------------------------------------------------------------- paths and state

def _home():
    return os.path.expanduser(os.environ.get("LP_HOME") or "~/.logicpacks")


def state_dir():
    return os.path.join(_home(), "jupyter")


def _norm(folder):
    p = os.path.realpath(os.path.abspath(os.path.expanduser(str(folder))))
    return os.path.normcase(p) if WIN else p


def folder_key(folder):
    return hashlib.sha256(_norm(folder).encode("utf-8")).hexdigest()[:16]


def state_path(folder):
    return os.path.join(state_dir(), folder_key(folder) + ".json")


def log_path(folder):
    return os.path.join(state_dir(), folder_key(folder) + ".log")


def _private_dir():
    d = state_dir()
    os.makedirs(d, exist_ok=True)
    if not WIN:
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def _write_private(path, text):
    _private_dir()
    tmp = path + ".tmp%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _read_state(folder):
    try:
        with open(state_path(folder), encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) and st.get("pid") and st.get("port") else None
    except (OSError, ValueError):
        return None


def _drop_state(folder):
    try:
        os.remove(state_path(folder))
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------- uv

def find_uv(uv=None):
    """(path, kind) with kind 'uv' or 'uvx'; raises UvMissing."""
    if uv:
        if os.path.isfile(uv):
            return uv, ("uvx" if os.path.basename(uv).lower().startswith("uvx") else "uv")
        raise UvMissing("uv not found at %s: install uv or run lpc doctor" % uv)
    env = os.environ.get("LP_UV")
    if env and os.path.isfile(env):
        return env, ("uvx" if os.path.basename(env).lower().startswith("uvx") else "uv")
    home = _home()
    for name in ("uv", "uvx"):
        cands = [shutil.which(name), os.path.join(home, "bin", name + EXE), os.path.join(home, "uv", name + EXE)]
        for p in cands:
            if p and os.path.isfile(p):
                return p, name
    raise UvMissing(UV_MISSING)


def _norm_base(base_url):
    b = (base_url or os.environ.get("LP_JUPYTER_BASE_URL") or "/").strip()
    if not b.startswith("/"):
        b = "/" + b
    if not b.endswith("/"):
        b += "/"
    return b


# ---------------------------------------------------------------- framing (hub iframe)

_ORIGIN = re.compile(r"^https?://(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")


def normalize_origin(origin):
    """'http://127.0.0.1:4821' from 'http://127.0.0.1:4821/' (a trailing slash and surrounding space are dropped).

    Anything that is not exactly scheme://host[:port] (a path, a query, quotes, ';', spaces, '*') raises ValueError:
    it goes into a CSP header, so it must not be able to add sources or directives."""
    o = (origin or "").strip()
    if o.endswith("/"):
        o = o[:-1]
    if not _ORIGIN.match(o):
        raise ValueError("not an origin (scheme://host[:port]): %r" % origin)
    return o.lower()


def hub_origin(explicit=None):
    """The hub page's origin: explicit, else $LPC_HUB_ORIGIN, else <LP_HOME>/hub/url (written by the running hub).

    None when nothing names one. An explicit or env value that is not an origin raises ValueError; a broken hub/url
    file is ignored (the hub may be half way through writing it)."""
    for v in (explicit, os.environ.get("LPC_HUB_ORIGIN")):
        if v:
            return normalize_origin(v)
    try:
        with open(os.path.join(_home(), "hub", "url"), encoding="utf-8") as f:
            line = f.read().strip().splitlines()[0]
        m = re.match(r"^(https?://[^/\s]+)", line)
        return normalize_origin(m.group(1)) if m else None
    except (OSError, IndexError, ValueError):
        return None


def frame_csp(origin):
    """The Content-Security-Policy every JupyterLab response carries: only the hub (and Jupyter itself) may frame it."""
    return "frame-ancestors 'self'" + (" " + origin if origin else "")


def frame_args(origin):
    """Jupyter options for frame_csp(origin); [] when no hub origin is known (Jupyter's own default applies)."""
    if not origin:
        return []
    return ["--ServerApp.tornado_settings=" + json.dumps({"headers": {"Content-Security-Policy": frame_csp(origin)}})]


def build_cmd(uv, kind, folder, port, base_url, extra_args=(), origin=None):
    if kind == "uvx":
        head = [uv, "--from", "jupyterlab", "jupyter-lab"]
    else:   # what lpws hub runs for its jupyter kind (src/hub.rs): a cached tool env, never the folder's own project
        head = [uv, "tool", "run", "--from", "jupyterlab", "jupyter-lab"]
    return head + [
        "--ip=127.0.0.1", "--port=%d" % port, "--ServerApp.port_retries=0", "--no-browser",
        "--ServerApp.root_dir=%s" % folder, "--ServerApp.base_url=%s" % base_url,
        # the startup banner shows this instead of the URL with ?token=..., so the log never holds the token
        "--ServerApp.custom_display_url=http://127.0.0.1:%d%slab" % (port, base_url),
    ] + frame_args(origin) + list(extra_args)


# ---------------------------------------------------------------- processes (POSIX + Windows)

def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def pid_alive(pid):
    pid = int(pid)
    if pid <= 0:
        return False
    if WIN:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                   # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                              # a zombie child of this very process counts as gone
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return False
    except ChildProcessError:
        pass
    return True


def pid_cmdline(pid):
    """The process's command line as one string, or None when it can't be read."""
    pid = int(pid)
    if WIN:
        # bytes, decoded here: a folder like "my notebooks \u00e9" comes back in the console code page (0x82 in cp850),
        # which text=True (UTF-8) cannot decode; its reader thread then dies and the stop took a live lab for stale
        for cmd in (["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                     "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % pid],
                    ["wmic", "process", "where", "ProcessId=%d" % pid, "get", "CommandLine", "/value"]):
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=20,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                continue
            raw = r.stdout or b""
            try:
                out = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                import locale
                out = raw.decode(locale.getpreferredencoding(False) or "utf-8", "replace").strip()
            if r.returncode == 0 and out:
                return out[len("CommandLine="):] if out.startswith("CommandLine=") else out
        return None
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            raw = f.read()
        if raw:
            return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    ps = shutil.which("ps") or ("/bin/ps" if os.path.exists("/bin/ps") else None)
    if not ps:
        return None
    try:
        r = subprocess.run([ps, "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "").strip()
    return out or None


def is_ours(st):
    """True only when the recorded pid is alive and still runs our jupyter command for the recorded port."""
    try:
        pid, port = int(st["pid"]), int(st["port"])
    except (KeyError, TypeError, ValueError):
        return False
    if not pid_alive(pid):
        return False
    cl = pid_cmdline(pid)
    if not cl:
        return False
    return "jupyter" in cl and ("--port=%d" % port) in cl and (st.get("marker") or "") in cl


def _reap():
    for c in list(_children):
        if c.poll() is not None:
            _children.remove(c)


def _kill_tree(pid, grace=5.0):
    try:
        _kill_tree_(int(pid), grace)
    finally:
        _reap()


def _kill_tree_(pid, grace):
    if WIN:
        tk = shutil.which("taskkill") or "taskkill"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run([tk, "/PID", str(pid), "/T"], capture_output=True, creationflags=flags)
        end = time.time() + grace
        while time.time() < end and pid_alive(pid):
            time.sleep(0.1)
        if pid_alive(pid):
            subprocess.run([tk, "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=flags)
        return
    group = None
    try:
        if os.getpgid(pid) == pid:                     # we started it as its own session leader
            group = pid
    except OSError:
        return

    def send(sig):
        try:
            if group:
                os.killpg(group, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            pass

    send(signal.SIGTERM)
    end = time.time() + grace
    while time.time() < end and pid_alive(pid):
        time.sleep(0.1)
    send(signal.SIGKILL)                                # also catches grandchildren left in the group
    end = time.time() + 2
    while time.time() < end and pid_alive(pid):
        time.sleep(0.05)


# ---------------------------------------------------------------- HTTP

def _base_http(st):
    return "http://127.0.0.1:%d%s" % (int(st["port"]), st.get("base_url") or "/")


def probe(st, timeout=2.0):
    """True when /api/status answers 200 with the token."""
    req = urllib.request.Request(_base_http(st) + "api/status",
                                 headers={"Authorization": "token " + st["token"]})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never through a proxy
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _info(st, reused=False):
    return {"url": _base_http(st) + "lab?token=" + st["token"], "port": int(st["port"]), "pid": int(st["pid"]),
            "token": st["token"], "base_url": st.get("base_url") or "/", "folder": st.get("folder"),
            "log": st.get("log"), "reused": reused, "hub_origin": st.get("hub_origin"),
            "csp": frame_csp(st.get("hub_origin"))}


def _redact(text, token):
    return text.replace(token, "***") if token else text


def _log_tail(path, token, n=15):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-n:]
    except OSError:
        return ""
    return _redact("\n".join(lines), token)


# ---------------------------------------------------------------- lock (two starts at once)

class _Lock:
    def __init__(self, folder, wait):
        self.path = os.path.join(state_dir(), folder_key(folder) + ".lock")
        self.wait = wait

    def __enter__(self):
        _private_dir()
        end = time.time() + self.wait
        while True:
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > self.wait + 30:
                        os.remove(self.path)             # left by a crashed start
                        continue
                except OSError:
                    continue
                if time.time() > end:
                    raise JupyterError("another start for this folder is still running (lock %s)" % self.path)
                time.sleep(0.1)

    def __exit__(self, *a):
        try:
            os.remove(self.path)
        except OSError:
            pass


# ---------------------------------------------------------------- API

def _timeout(timeout):
    if timeout is not None:
        return float(timeout)
    try:
        return float(os.environ.get("LP_JUPYTER_TIMEOUT") or DEFAULT_TIMEOUT)
    except ValueError:
        return DEFAULT_TIMEOUT


def _wait_ready(st, proc, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return "exited"
        if probe(st, timeout=1.0):
            return "ok"
        time.sleep(0.15)
    return "timeout"


def status(folder):
    """{'running': bool, ...} for the folder; cleans a stale state file."""
    folder = _norm(folder)
    st = _read_state(folder)
    if not st:
        return {"running": False, "folder": folder}
    if not is_ours(st):
        _drop_state(folder)
        return {"running": False, "folder": folder, "stale_cleaned": True}
    out = _info(st)
    out["running"] = True
    out["ready"] = probe(st)
    return out


def start(folder, port=None, uv=None, base_url=None, timeout=None, extra_args=(), origin=None):
    """Start (or reuse) JupyterLab for folder. Returns {'url','port','pid','token','reused','csp','hub_origin', ...}.

    origin: the hub page's origin allowed to frame JupyterLab (default: hub_origin()). port 0/None: a free port."""
    folder = _norm(folder)
    if not os.path.isdir(folder):
        raise JupyterError("not a folder: %s" % folder)
    timeout = _timeout(timeout)
    base = _norm_base(base_url)
    try:
        origin = hub_origin(origin)
    except ValueError as e:
        raise JupyterError(str(e))
    with _Lock(folder, wait=timeout + 5):
        st = _read_state(folder)
        if st:
            if is_ours(st):
                same = (st.get("hub_origin") or None) == origin and (st.get("base_url") or "/") == base
                if same and _wait_ready(st, None, timeout) == "ok":
                    return _info(st, reused=True)
                _kill_tree(st["pid"])                   # ours but never answered, or framed for another hub: replace it
            _drop_state(folder)
        uvp, kind = find_uv(uv)
        port = int(port) if port else free_port()
        token = secrets.token_hex(24)
        marker = "--port=%d" % port
        cmd = build_cmd(uvp, kind, folder, port, base, extra_args, origin=origin)
        env = dict(os.environ, JUPYTER_TOKEN=token, LP_JUPYTER_FOLDER=folder)
        env.pop("JUPYTER_PORT", None)
        lp = log_path(folder)
        _private_dir()
        fd = os.open(lp, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        logf = os.fdopen(fd, "ab")
        kw = {"cwd": folder, "env": env, "stdin": subprocess.DEVNULL, "stdout": logf, "stderr": subprocess.STDOUT}
        if WIN:
            kw["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **kw)
        except OSError as e:
            logf.close()
            raise UvMissing("could not run %s (%s): install uv or run lpc doctor" % (uvp, e))
        logf.close()
        _children[:] = [c for c in _children if c.poll() is None] + [proc]
        st = {"pid": proc.pid, "port": port, "token": token, "base_url": base, "folder": folder, "uv": uvp,
              "kind": kind, "marker": marker, "log": lp, "started_at": time.time(), "hub_origin": origin}
        _write_private(state_path(folder), json.dumps(st, indent=1))
        res = _wait_ready(st, proc, timeout)
        if res == "ok":
            return _info(st)
        _kill_tree(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        _drop_state(folder)
        why = "exited" if res == "exited" else "did not answer /api/status within %ds" % int(timeout)
        tail = _log_tail(lp, token)
        raise JupyterError("JupyterLab %s (log %s)%s" % (why, lp, ("\n" + tail) if tail else ""))


def stop(folder):
    """Stop the server this module started for folder. {'stopped': bool, ...}."""
    folder = _norm(folder)
    st = _read_state(folder)
    if not st:
        return {"stopped": False, "folder": folder, "reason": "not running"}
    if not is_ours(st):
        _drop_state(folder)
        return {"stopped": False, "folder": folder, "reason": "stale state cleaned (process gone or not ours)"}
    _kill_tree(st["pid"])
    _drop_state(folder)
    return {"stopped": True, "folder": folder, "pid": int(st["pid"]), "port": int(st["port"])}


# ---------------------------------------------------------------- CLI

class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        sys.stderr.write("error: %s\n" % message)
        sys.exit(EXIT_USAGE)


def main(argv=None):
    p = _Parser(prog="python -m lp.jupyterlocal", description="JupyterLab on demand for one folder (127.0.0.1 only).")
    sub = p.add_subparsers(dest="cmd")
    for name in ("start", "stop", "status"):
        s = sub.add_parser(name)
        s.add_argument("dir", nargs="?")
        s.add_argument("--root", help="the folder (same as DIR)")
        s.add_argument("--json", action="store_true")
        if name == "start":
            s.add_argument("--port", type=int, help="0 or absent: a free port")
            s.add_argument("--hub-origin", help="scheme://host:port of the hub page allowed to frame JupyterLab")
            s.add_argument("--uv")
            s.add_argument("--base-url")
            s.add_argument("--timeout", type=float)
    a = p.parse_args(argv)
    if not a.cmd:
        p.print_usage(sys.stderr)
        return EXIT_USAGE
    if a.dir and a.root and _norm(a.dir) != _norm(a.root):
        p.error("give the folder once: DIR or --root")
    a.dir = a.dir or a.root
    if not a.dir:
        p.error("the folder is missing: DIR or --root DIR")
    if a.cmd == "start" and a.port is not None and not 0 <= a.port <= 65535:
        p.error("--port must be 0..65535")
    if a.cmd == "start" and a.hub_origin:
        try:
            normalize_origin(a.hub_origin)
        except ValueError as e:
            p.error(str(e))
    if not os.path.isdir(os.path.expanduser(a.dir)):
        msg = "not a folder: %s" % a.dir
        if a.json:
            print(json.dumps({"ok": False, "error": msg, "code": EXIT_USAGE}))
        else:
            sys.stderr.write("error: %s\n" % msg)
        return EXIT_USAGE
    try:
        if a.cmd == "start":
            r = start(a.dir, port=a.port, uv=a.uv, base_url=a.base_url, timeout=a.timeout, origin=a.hub_origin)
            code = EXIT_OK
            human = "%s JupyterLab for %s\n  %s" % ("Reusing" if r["reused"] else "Started", r["folder"], r["url"])
        elif a.cmd == "stop":
            r = stop(a.dir)
            code = EXIT_OK
            human = ("Stopped JupyterLab (pid %d)" % r["pid"]) if r["stopped"] else "Nothing to stop: %s" % r["reason"]
        else:
            r = status(a.dir)
            code = EXIT_OK if r["running"] else EXIT_ERR
            if r["running"]:
                human = "running: pid %d, http://127.0.0.1:%d%s (%s)" % (r["pid"], r["port"], r["base_url"],
                                                                       "ready" if r["ready"] else "not answering")
            else:
                human = "not running" + (" (stale state cleaned)" if r.get("stale_cleaned") else "")
    except JupyterError as e:
        if a.json:
            out = {"ok": False, "error": str(e), "code": e.code}
            if isinstance(e, UvMissing):
                out["need"] = "uv"
            print(json.dumps(out))
        else:
            sys.stderr.write("error: %s\n" % e)
        return e.code
    if a.json:
        out = dict(r, ok=code == EXIT_OK)
        print(json.dumps(out))
    else:
        print(human)
    return code


if __name__ == "__main__":
    sys.exit(main())
