"""`lpc` / `lpc .` / `lpc DIR`: the LogicPacks page (M3's `lpws hub`, one per user in LP_HOME/hub, default ~/.logicpacks/hub).

lpc does not mint hub tokens: `lpws hub --open DIR [--kind K] [--no-browser]` does it all. With a live hub it prints a
signed-in link (its own lphub cookie), opens the browser and exits in a few ms; with none, that same process becomes the
hub, so lpc starts it detached and waits for its "LogicPacks is open: <url>" line (stdout goes to LP_HOME/run/hub.log).
Starting one is done under LP_HOME/run/hub.lock, so two `lpc .` at once start one hub; every error path (a failed spawn, the hub
exiting, the wait timing out, Ctrl-C) stops the half-started hub and drops the lock, and a lock left by a killed lpc is broken
at once (its pid is gone), so the next `lpc .` starts without waiting.
--no-open (out.no_open) becomes --no-browser. An lpws without `hub` (an older build): lpc opens the coding workspace and says so.
"""
import os
import sys
import time

from . import binaries, out, paths, registry, servers
from .folder import open_folder, parse

LINE = "LogicPacks is open: "
READY_S = 15.0


def first_run(folder):
    """Called before the hub opens a folder. M3's hub runs the pack init itself (lp/lpc/packinit.py); kept as a hook."""
    return None


def hub_dir():
    """LP_HOME/hub: where lpws hub writes hub.json (hub.rs hub_dir honours LP_HOME since 06302fe5)."""
    return paths.hub_dir()


class HubLock(registry.Lock):
    """The start lock for the per-user hub: LP_HOME/run/hub.lock (registry.Lock: O_EXCL, broken when its pid is dead or it
    is older than registry.LOCK_STALE). Released on every way out of the with-block."""

    def __init__(self, wait=READY_S + 5):
        self.path = os.path.join(paths.run_dir(), "hub.lock")
        self.wait = wait

    def __enter__(self):
        t0 = time.time()
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if self._stale():
                    try:
                        os.remove(self.path)
                    except OSError:
                        pass
                    continue
                if time.time() - t0 > self.wait:
                    raise TimeoutError("lock %s" % self.path)
                time.sleep(0.01)
                continue
            try:                                # a failure (or Ctrl-C) before our pid is in it must not leave a lock behind
                os.write(fd, str(os.getpid()).encode())
            except BaseException:
                os.close(fd)
                self.__exit__()
                raise
            os.close(fd)
            return self

    def _stale(self):
        if super()._stale():
            return True
        try:                                    # empty: its writer died between create and write (not a live pid)
            return os.path.getsize(self.path) == 0 and time.time() - os.path.getmtime(self.path) > 1.0
        except OSError:
            return False


def _hub_json(d=None):
    """(pid, port) the hub wrote to its hub.json (in d, default this profile's hub dir), or None."""
    import json
    try:
        with open(os.path.join(d or hub_dir(), "hub.json"), "rb") as f:
            v = json.loads(f.read() or b"{}")
        return int(v["pid"]), int(v["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def live_hub():
    """{"pid", "port", "dir"} of the running hub, or None."""
    for d in paths.hub_dirs():
        got = _hub_json(d)
        if not got:
            continue
        pid, port = got
        if not registry.pid_alive(pid):
            continue
        st, body = registry.http_get(port, "/healthz", timeout=0.5)
        if st == 200 and b'"hub":true' in body.replace(b" ", b""):
            return {"pid": pid, "port": port, "dir": d}
    return None


def _argv(b, folder, kind, no_open):
    a = [b, "hub", "--open", folder]
    if kind:
        a += ["--kind", kind]
    if no_open:
        a.append("--no-browser")
    return a


def _no_hub(text):
    """An lpws that does not know `hub` prints its usage without it."""
    return "usage" in text and "lpws hub" not in text


def _reuse(argv, env):
    """Ask the live hub for a new link (`lpws hub --open` prints it and exits). (url, True, pid), None, or raises out.Fail."""
    import subprocess
    r = subprocess.run(argv, capture_output=True, timeout=20, env=env, stdin=subprocess.DEVNULL)
    text = r.stdout.decode("utf-8", "replace")
    for ln in text.splitlines():
        if ln.startswith(LINE):
            return ln[len(LINE):].strip(), True, (live_hub() or {}).get("pid")
    err = r.stderr.decode("utf-8", "replace").strip()
    if _no_hub(err + text):
        return None
    raise out.Fail("error", "lpws hub: %s" % (err.splitlines()[-1] if err else "exit %d" % r.returncode), hint="lpc doctor")


def _kill(p):
    """Stop a hub we started that never said it was open (so the next lpc does not race a half-started one)."""
    if p is None or p.poll() is not None:
        return
    try:
        p.kill()
        p.wait(timeout=2)
    except Exception:
        pass


def open_hub(folder, kind=None, no_open=False):
    """(url, reused, pid). Raises out.Fail; returns None when this lpws has no hub."""
    b = binaries.resolve("lpws")
    argv = _argv(b, folder, kind, no_open)
    env = servers.server_env()
    if live_hub():
        return _reuse(argv, env)
    try:
        lock = HubLock().__enter__()
    except TimeoutError as x:
        raise out.Fail("conflict", "another lpc is starting the LogicPacks page (%s)" % x, hint="try again in a moment")
    try:
        if live_hub():                          # another lpc started it while we waited
            return _reuse(argv, env)
        return _start(argv, env)
    finally:
        lock.__exit__()


def _start(argv, env):
    import subprocess
    logp = os.path.join(paths.run_dir(), "hub.log")
    p = None
    ok = False
    try:
        log = open(logp, "wb")                  # stdout to a file, never a pipe: the hub prints for as long as it lives
        kw = {"creationflags": 0x00000008 | 0x00000200} if paths.IS_WIN else {"start_new_session": True}
        try:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, env=env, **kw)
        finally:
            log.close()
        t0 = time.time()
        while time.time() - t0 < READY_S:
            with open(logp, "rb") as f:
                text = f.read().decode("utf-8", "replace")
            for ln in text.splitlines():
                if ln.startswith(LINE):
                    ok = True
                    # the pid the hub wrote to hub.json (before that line): the one `lpc stop` and the next `lpc .` see. It
                    # can differ from p.pid when lpws is a launcher (a pip-made lpws.exe on Windows runs the hub as its child).
                    return ln[len(LINE):].strip(), False, (_hub_json() or (p.pid,))[0]
            if p.poll() is not None:
                if _no_hub(text):
                    ok = True
                    return None
                raise out.Fail("error", "lpws hub exited (%s): %s" % (p.returncode, (text.strip().splitlines() or ["no output"])[-1]),
                               hint="log: %s" % logp)
            time.sleep(0.005)
        raise out.Fail("timeout", "lpws hub did not say it was open within %ds (stopped it)" % READY_S, hint="log: %s" % logp)
    except OSError as x:
        raise out.Fail("error", "cannot start lpws hub: %s" % x, hint="lpc doctor")
    finally:
        if not ok:
            _kill(p)


def run(argv):
    t0 = time.perf_counter()
    folder, no_open, as_json, rest = parse(argv)
    kind = None
    if rest[:1] == ["--kind"] and len(rest) > 1:
        kind, rest = rest[1], rest[2:]
    if rest:
        raise out.Fail("usage", "unknown option %s" % out.shown_arg(rest[0]), hint="lpc [DIR] [--kind KIND] [--no-open] [--json]")
    if not os.path.isdir(folder):
        raise out.Fail("not_found", "no such folder %s" % folder)
    folder = registry.folder_of(folder)
    first_run(folder)
    try:
        got = open_hub(folder, kind, no_open)
    except binaries.BinError as x:
        raise out.Fail("missing_dependency", str(x), hint="lpc update, or lpc doctor")
    if got is None:
        sys.stderr.write("lpc: the LogicPacks page is coming in this build; opening the coding workspace\n")
        return open_folder("code", [folder] + (["--no-open"] if no_open else []) + (["--json"] if as_json else []))
    url, reused, pid = got
    ms = int((time.perf_counter() - t0) * 1000)
    res = {"kind": "hub", "folder": folder, "url": url, "reused": reused, "pid": pid, "ms": ms, "opened": not no_open}
    if as_json and not out.json_mode():
        import json
        print(json.dumps(dict(res, ok=True)))
        return 0
    if not out.json_mode():
        print("lpc %s: %s" % (os.path.basename(folder) or folder, url))
    out.emit(res, human=lambda d: sys.stderr.write("(%s in %d ms)\n" % ("hub reused" if reused else "hub started", ms)) and None)
    return 0


def stop_hub(skipped=None):
    """Stop the running hub (lpc stop --all). Its entry or None. POSIX: SIGTERM, and the hub stops the children it started
    itself. Windows has no SIGTERM (TerminateProcess skips the hub's own shutdown), so the whole tree ends (taskkill /T)
    and the hub.json / url files it would have removed go here, with the server.json of children that ended with it;
    `lpc stop --all` has already stopped its children by their server.json (servers.discovered), which also catches what
    a child started (uv's jupyter). A hub this lpc runs inside (its terminal) is left and goes into `skipped`."""
    h = live_hub()
    if not h:
        return None
    e = {"pid": h["pid"], "port": h["port"], "kind": "hub", "folder": h["dir"]}
    if registry.holds_me(h["pid"]):
        if skipped is not None:
            skipped.append(dict(e, reason=servers.SELF_REASON))
        return None
    if paths.IS_WIN:
        registry.kill_tree(h["pid"])
        _drop_if(os.path.join(h["dir"], "hub.json"), lambda t: (servers._json_file_text(t) or {}).get("pid") == h["pid"])
        _drop_if(os.path.join(h["dir"], "url"), lambda t: t.strip() == "http://127.0.0.1:%d/" % h["port"])
        for fd in servers._subdirs(os.path.join(h["dir"], "ws")):     # `--kind hub`: its children ended in the tree too
            for kd in servers._subdirs(fd):
                f = os.path.join(kd, "server.json")
                _drop_if(f, lambda t: not registry.pid_alive((servers._json_file_text(t) or {}).get("pid")))
    else:
        registry.stop_entry({"pid": h["pid"]}, drop_file=False)       # the hub removes its own hub.json
    return e


def _drop_if(f, test):
    try:
        with open(f, encoding="utf-8") as fh:
            ok = test(fh.read())
        if ok:
            os.remove(f)
    except OSError:
        pass
