"""Start or reuse the local server of one kind for one folder, then hand back a fresh one-time pair link.

Kinds are registered here (KINDS); other parts add theirs with register_kind() from their cmd_<name>.py (creative = m70,
hub = `lpws hub`, ...). A kind says which binary, how to start it, how to mint a pair token and how the link looks.
"""
import os
import sys
import time

from . import binaries, paths, registry


class Kind:
    def __init__(self, name, binary, serve, pair=None, link="http://127.0.0.1:{port}/", health="/healthz", ready_s=15.0,
                 pair_file=False):
        self.name = name
        self.binary = binary          # binaries.NAMES entry
        self.serve = serve            # fn(bin, folder, port, state) -> argv
        self.pair = pair              # fn(bin, state) -> argv printing a one-time token on stdout, or None
        self.link = link              # format with port, token
        self.health = health
        self.ready_s = ready_s
        self.pair_file = pair_file    # tokens go straight into <state>/auth.json (lpws's format; fast.pair_into)


def _lpws_serve(sub):
    def argv(b, folder, port, state):
        # --local always: lpws's laptop mode, which drops the X-LP-* headers a visitor sends itself (a share guest
        # must not raise their own role with X-LP-Share-Role; e2e-swarm/bugs/lpc-sharing-guest-cannot-forge-role-header)
        return [b, sub, "--local", "--port", str(port), "--root", folder, "--state", state, "--host", "127.0.0.1",
                "--title", os.path.basename(folder) or folder]
    return argv


def _lpws_pair(b, state):
    return [b, "pair", "--state", state, "--label", "owner", "--ttl", "300"]


KINDS = {
    "code": Kind("code", "lpws", _lpws_serve("serve"), _lpws_pair, "http://127.0.0.1:{port}/pair#token={token}", pair_file=True),
    # no "hub" kind: M3's `lpws hub` is one per user and makes its own signed-in links (lp/lpc/cmd_hub.py)
}


def register_kind(kind):
    KINDS[kind.name] = kind
    return kind


class StartError(Exception):
    pass


def _log(folder, kind):
    return os.path.join(paths.run_dir(), registry.key(folder, kind) + ".log")


def server_env():
    """The environment a server starts with: LPC_TOOL_CMD is how lpws (the agent) calls lpc's tools (M6: lp.lpc.main tool)."""
    import subprocess
    env = dict(os.environ)
    env["LPC_TOOL_CMD"] = subprocess.list2cmdline([sys.executable, "-m", "lp.lpc.main", "tool"]) if paths.IS_WIN else \
        " ".join(_shq(a) for a in (sys.executable, "-m", "lp.lpc.main", "tool"))
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env["PYTHONPATH"] = os.pathsep.join([root] + [p for p in [os.environ.get("PYTHONPATH")] if p])   # this lp, for that command
    # lpws hub runs lpc's Python parts with it: first-open pack init (lp.lpc.packinit), Email, Spaces, login, own-key offer.
    # Without it the hub reports "lp": false and pack init falls back to a command that does not exist (e2e-swarm bug
    # lpc-hub-pack-init-needs-lpc-python).
    env["LPC_PYTHON"] = sys.executable
    return env


def _shq(a):
    import shlex
    return shlex.quote(a)


def _spawn(argv, logp):
    import subprocess
    log = open(logp, "ab")
    kw = {"creationflags": 0x00000008 | 0x00000200} if paths.IS_WIN else {"start_new_session": True}
    try:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, env=server_env(), **kw)
    finally:
        log.close()


def _wait_ready(proc, port, health, limit):
    t0 = time.time()
    while time.time() - t0 < limit:
        if proc.poll() is not None:
            return False
        st, _ = registry.http_get(port, health, timeout=0.2)
        if st == 200:
            return True
        time.sleep(0.004)
    return False


def pair_link(kind, entry):
    """A fresh one-time pair link for a running server (a new token each call)."""
    k = KINDS[kind]
    if not k.pair and not k.pair_file:
        return k.link.format(port=entry["port"], token="")
    if k.pair_file and not paths.IS_WIN:
        from . import fast
        tok = fast.pair_into(entry["state"])
        if tok:
            return k.link.format(port=entry["port"], token=tok)
    import subprocess
    try:
        r = subprocess.run(k.pair(entry["bin"], entry["state"]), capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise StartError("cannot make a pair link: %s" % e)
    tok = r.stdout.decode("utf-8", "replace").strip().splitlines()[-1:] if r.returncode == 0 else []
    if not tok or not tok[0].strip():
        raise StartError("cannot make a pair link (%s exited %d)" % (os.path.basename(entry["bin"]), r.returncode))
    return k.link.format(port=entry["port"], token=tok[0].strip())


def ensure(folder, kind):
    """(entry, reused) for a healthy server of `kind` on `folder`: the live one, else a new one."""
    folder = registry.folder_of(folder)
    if not os.path.isdir(folder):
        raise StartError("no such folder %s" % folder)
    k = KINDS[kind]
    e = registry.live(folder, kind)
    if e:
        return e, True
    with registry.Lock(folder, kind):
        e = registry.live(folder, kind)           # another lpc started it while we waited
        if e:
            return e, True
        old = registry.read(folder, kind)
        if old and registry.pid_alive(old.get("pid")):
            registry.stop_entry(dict(old, _file=registry.state_file(folder, kind)))   # alive but not answering: replace it
        b = binaries.resolve(k.binary)
        state = paths.ws_dir(registry.key(folder, kind))
        last = None
        for _ in range(3):                         # a port taken between free_port() and the bind: try another
            port = registry.free_port()
            proc = _spawn(k.serve(b, folder, port, state), _log(folder, kind))
            if _wait_ready(proc, port, k.health, k.ready_s):
                e = registry.write(folder, kind, {"pid": proc.pid, "port": port, "bin": b, "state": state,
                                                  "health": k.health, "started": int(time.time()),
                                                  "pair": "auth.json" if k.pair_file else "cmd",
                                                  "bin_version": binaries.version()})
                return e, False
            last = proc.poll()
            if last is None:
                proc.kill()
                raise StartError("%s did not answer on port %d within %ds (log: %s)" % (kind, port, k.ready_s, _log(folder, kind)))
        raise StartError("%s exited (code %s) before it was ready; log: %s" % (kind, last, _log(folder, kind)))


def open_url(url, no_open=False):
    """Open `url` in the browser without waiting (LPC_NO_BROWSER=1 or no_open: print only)."""
    if no_open or os.environ.get("LPC_NO_BROWSER"):
        return False
    try:
        if paths.IS_WIN:
            os.startfile(url)        # noqa: the default browser
            return True
        import subprocess
        cmd = ["open", url] if sys.platform == "darwin" else ["xdg-open", url]
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except OSError:
        return False


def stop(folder=None, kind=None, all_=False):
    """Stop servers: of `folder` (every kind, or `kind`), or all of them. Returns the stopped entries."""
    out = []
    want = None if all_ else registry.folder_of(folder or ".")
    for e in registry.entries():
        if want and e.get("folder") != want:
            continue
        if kind and e.get("kind") != kind:
            continue
        if registry.stop_entry(e):
            out.append(e)
    return out
