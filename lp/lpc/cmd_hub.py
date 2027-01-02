"""`lpc` / `lpc .` / `lpc DIR`: the LogicPacks page (M3's `lpws hub`, one per user in ~/.logicpacks/hub).

lpc does not mint hub tokens: `lpws hub --open DIR [--kind K] [--no-browser]` does it all. With a live hub it prints a
signed-in link (its own lphub cookie), opens the browser and exits in a few ms; with none, that same process becomes the
hub, so lpc starts it detached and waits for its "LogicPacks is open: <url>" line (stdout goes to ~/.logicpacks/run/hub.log).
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
    # lpws hub keeps its state under $HOME (USERPROFILE on Windows), not LP_HOME
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, ".logicpacks", "hub")


def _hub_json():
    """(pid, port) the hub wrote to its hub.json, or None."""
    import json
    try:
        with open(os.path.join(hub_dir(), "hub.json"), "rb") as f:
            v = json.loads(f.read() or b"{}")
        return int(v["pid"]), int(v["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def live_hub():
    """{"pid", "port"} of the running hub, or None."""
    got = _hub_json()
    if not got:
        return None
    pid, port = got
    if not registry.pid_alive(pid):
        return None
    st, body = registry.http_get(port, "/healthz", timeout=0.5)
    return {"pid": pid, "port": port} if st == 200 and b'"hub":true' in body.replace(b" ", b"") else None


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


def open_hub(folder, kind=None, no_open=False):
    """(url, reused, pid). Raises out.Fail; returns None when this lpws has no hub."""
    import subprocess
    b = binaries.resolve("lpws")
    argv = _argv(b, folder, kind, no_open)
    env = servers.server_env()
    if live_hub():
        r = subprocess.run(argv, capture_output=True, timeout=20, env=env, stdin=subprocess.DEVNULL)
        text = r.stdout.decode("utf-8", "replace")
        for ln in text.splitlines():
            if ln.startswith(LINE):
                return ln[len(LINE):].strip(), True, (live_hub() or {}).get("pid")
        err = r.stderr.decode("utf-8", "replace").strip()
        if _no_hub(err + text):
            return None
        raise out.Fail("error", "lpws hub: %s" % (err.splitlines()[-1] if err else "exit %d" % r.returncode), hint="lpc doctor")
    logp = os.path.join(paths.run_dir(), "hub.log")
    log = open(logp, "wb")                      # stdout to a file, never a pipe: the hub prints for as long as it lives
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
                # the pid the hub wrote to hub.json (before that line): the one `lpc stop` and the next `lpc .` see. It can
                # differ from p.pid when lpws is a launcher (a pip-made lpws.exe on Windows runs the hub as its child).
                return ln[len(LINE):].strip(), False, (_hub_json() or (p.pid,))[0]
        if p.poll() is not None:
            if _no_hub(text):
                return None
            raise out.Fail("error", "lpws hub exited (%s): %s" % (p.returncode, (text.strip().splitlines() or ["no output"])[-1]),
                           hint="log: %s" % logp)
        time.sleep(0.005)
    raise out.Fail("timeout", "lpws hub did not say it was open within %ds" % READY_S, hint="log: %s" % logp)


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


def stop_hub():
    """Stop the running hub (lpc stop --all). Its entry or None."""
    h = live_hub()
    if not h:
        return None
    registry.stop_entry({"pid": h["pid"]}, drop_file=False)       # the hub removes its own hub.json on SIGTERM
    # Windows has no SIGTERM for it: stop_entry ends the hub with TerminateProcess, which leaves hub.json and url behind.
    # Once that pid is gone, drop them when they still name it (never a newer hub's).
    t0 = time.time()
    while registry.pid_alive(h["pid"]) and time.time() - t0 < 3.0:
        time.sleep(0.02)
    if not registry.pid_alive(h["pid"]) and (_hub_json() or (None,))[0] == h["pid"]:
        for n in ("hub.json", "url"):
            try:
                os.remove(os.path.join(hub_dir(), n))
            except OSError:
                pass
    return dict(h, kind="hub", folder=hub_dir())
