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
    # lpws hub runs `<LPC_PYTHON> -m lp.lpc.*` for the Spaces and Email tiles, the account line, lpc login and the first-open
    # pack init; without it those tiles said "comes with lpc: open this page with lpc" even when lpc opened the page
    if not env.get("LPC_PYTHON"):
        env["LPC_PYTHON"] = sys.executable
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env["PYTHONPATH"] = os.pathsep.join([root] + [p for p in [os.environ.get("PYTHONPATH")] if p])   # this lp, for that command
    # (also first-open pack init via lp.lpc.packinit and the own-key offer: without LPC_PYTHON the hub reports "lp": false,
    # e2e-swarm bug lpc-hub-pack-init-needs-lpc-python). Always set; a caller's own LPC_PYTHON is kept, PYTHONPATH is this lp.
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


def local_state(folder):
    """lpws local mode's state folder for `folder` (local.rs state_for: ~/.logicpacks/ws/<first 16 hex of sha256(canonical path)>).
    The hub's code child lives there and writes server.json; lpc's code server uses the same folder, so `lpc`, `lpc code .` and
    `lpc share` find the hub's lpws and the hub takes over lpc's (one lpws per folder: the owner's page and the share's People
    are the same store)."""
    import hashlib
    p = registry.folder_of(folder)
    if paths.IS_WIN:                               # Rust's canonicalize: \\?\C:\... (or \\?\UNC\...), hashed with / separators
        if not p.startswith("\\\\?\\"):
            p = ("\\\\?\\UNC\\" + p[2:]) if p.startswith("\\\\") else "\\\\?\\" + p
        p = p.replace("\\", "/")
    return paths.ws_dir(hashlib.sha256(p.encode("utf-8", "surrogateescape")).hexdigest()[:16])


def _adopt(folder, kind, k):
    """A registry entry for a healthy lpws that already serves `folder` from local_state() (server.json, written by lpws
    itself once it listens), else None."""
    if kind != "code":
        return None
    import json
    state = local_state(folder)
    try:
        with open(os.path.join(state, "server.json"), "rb") as f:
            v = json.loads(f.read() or b"{}")
        pid, port = int(v["pid"]), int(v["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if registry.folder_of(v.get("root") or "") != folder or not registry.pid_alive(pid):
        return None
    if registry.http_get(port, k.health, timeout=0.5)[0] != 200:
        return None
    return registry.write(folder, kind, {"pid": pid, "port": port, "bin": binaries.resolve(k.binary), "state": state,
                                         "health": k.health, "started": int(v.get("started") or time.time()),
                                         "pair": "auth.json" if k.pair_file else "cmd", "bin_version": binaries.version(),
                                         "adopted": True})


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
        e = _adopt(folder, kind, k)                # the hub's code child (or `lpws serve --local`) already serves it
        if e:
            return e, True
        b = binaries.resolve(k.binary)
        state = local_state(folder) if kind == "code" else paths.ws_dir(registry.key(folder, kind))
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


# ---------------------------------------------------------------- lpc stop: every kind, not only the registry
# Kinds `lpc stop` knows. code and mail are in the registry (this file); the others keep their own state:
#   creative  m70 started by `lpc creative` writes LP_HOME/creative/<id>/server.json (lp/lpc/cmd_creative.py)
#   hub       `lpws hub` writes <hub dir>/hub.json (lp/lpc/cmd_hub.py; stopped there)
#   creative, jupyter started BY the hub: <hub dir>/ws/<folder>-<hash>/<kind>/server.json ("by": "hub")
#   code      started by the hub (or an older lpc): lpws's own LP_HOME/ws/<hash>/server.json
#   spaces    the Spaces page server: LP_HOME/run/spaces-api.json (one per LP_HOME, like the hub: --all only)
STOP_KINDS = ("hub", "code", "creative", "mail", "spaces", "jupyter")


def _json_file(p):
    try:
        with open(p, "rb") as f:
            return _json_file_text(f.read())
    except OSError:
        return None


def _json_file_text(t):
    import json
    try:
        v = json.loads(t or b"{}")
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def _subdirs(d):
    try:
        return [os.path.join(d, n) for n in sorted(os.listdir(d)) if os.path.isdir(os.path.join(d, n))]
    except OSError:
        return []


def _answers(port, path="/", timeout=0.5):
    """Something serves HTTP on 127.0.0.1:port (any status): the pid in a state file is still that server, not a reused pid."""
    try:
        return bool(port) and registry.http_get(int(port), path, timeout=timeout)[0] != 0
    except (TypeError, ValueError):
        return False


def _live(v, path="/"):
    return isinstance(v, dict) and registry.pid_alive(v.get("pid")) and _answers(v.get("port"), path)


def discovered():
    """Live local servers that are not in lpc's registry: Creative Studio (m70's own state), the hub's children (creative,
    jupyter, ...), lpws servers the hub started, the Spaces page server. Each {kind, folder, pid, port, _file, ...}."""
    out = []
    home = paths.home()
    for d in _subdirs(os.path.join(home, "creative")):               # `lpc creative DIR`
        f = os.path.join(d, "server.json")
        v = _json_file(f)
        if _live(v, "/api/health"):
            out.append({"kind": "creative", "folder": v.get("root"), "pid": v["pid"], "port": v.get("port"), "_file": f})
    for hd in paths.hub_dirs():                                      # children `lpws hub` started (creative, jupyter)
        for fd in _subdirs(os.path.join(hd, "ws")):
            for kd in _subdirs(fd):
                f = os.path.join(kd, "server.json")
                v = _json_file(f)
                if _live(v):
                    e = {"kind": v.get("server") or os.path.basename(kd), "folder": v.get("root"), "pid": v["pid"],
                         "port": v.get("port"), "_file": f, "group": True, "by": "hub"}
                    if e["kind"] == "code":                          # an lpws: its clean stop first on Windows too
                        e.update(state=kd, bin=binaries.cached("lpws"))
                    out.append(e)
    for d in _subdirs(os.path.join(home, "ws")):                     # lpws local servers (the hub's code children)
        if os.path.basename(d).startswith("share-"):
            continue                                                 # `lpc share` runs and stops its own (lp/lpc/share.py)
        f = os.path.join(d, "server.json")
        v = _json_file(f)
        if v and v.get("engine", "lpws") == "lpws" and _live(v, "/healthz"):
            out.append({"kind": "code", "folder": v.get("root"), "pid": v["pid"], "port": v.get("port"), "_file": f,
                        "state": d, "bin": binaries.cached("lpws")})
    f = os.path.join(home, "run", "spaces-api.json")                  # the Spaces page server (lp/lpc/spaces_api.py)
    v = _json_file(f)
    if _live(v, "/healthz"):                                         # _file: a hard kill (Windows) leaves it behind otherwise
        out.append({"kind": "spaces", "folder": home, "pid": v["pid"], "port": v.get("port"), "global": True, "_file": f})
    return out


def _drop(f, pid):
    """Remove a server's state file when it still names the process we stopped (the server skips that on a hard kill)."""
    v = _json_file(f) if f else None
    if v is not None and str(v.get("pid")) == str(pid):
        try:
            os.remove(f)
        except OSError:
            pass


def stop_discovered(e, wait=3.0):
    """Stop one entry of discovered(): lpws is asked to stop itself first on Windows, then the whole process tree ends
    (taskkill /T on Windows; SIGTERM then SIGKILL on POSIX, to the process group for the hub's children)."""
    pid = e.get("pid")
    if not registry.pid_alive(pid):
        return False
    if paths.IS_WIN and e.get("kind") == "code" and e.get("bin") and registry.clean_stop(e, wait):
        pass
    else:
        registry.kill_tree(pid, wait, group=bool(e.get("group")))
    _drop(e.get("_file"), pid)
    return True


SELF_REASON = "this lpc runs inside it (a terminal of that server): stop it from another terminal or close it in its page"


def _each(fn, items):
    """fn(item) for every item at once (each stop waits up to a few seconds for its server; one after another adds up on
    Windows), results in the items' order."""
    items = list(items)
    if len(items) < 2:
        return [fn(x) for x in items]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as ex:
        return list(ex.map(fn, items))


def stop(folder=None, kind=None, all_=False, skipped=None):
    """Stop servers: of `folder` (every kind, or `kind`), or all of them. Returns the stopped entries. Registry servers
    (code, mail) first, then the rest lpc or the hub started (discovered()); the hub itself is cmd_hub.stop_hub().
    A server this lpc runs inside (registry.holds_me) is left running and goes into `skipped` (a list) with a reason."""
    out = []
    mine = registry.ancestors()
    want = None if all_ else registry.folder_of(folder or ".")

    held = set()

    def keep_or_skip(e, group=False):
        if str(e.get("pid")) in held:
            return False
        if registry.holds_me(e.get("pid"), group, mine):
            held.add(str(e.get("pid")))
            if skipped is not None:
                skipped.append(dict(e, reason=SELF_REASON))
            return False
        return True
    todo = [e for e in registry.entries() if not (want and e.get("folder") != want) and not (kind and e.get("kind") != kind)
            and keep_or_skip(e)]
    out += [e for e, ok in zip(todo, _each(registry.stop_entry, todo)) if ok]
    done = {str(e.get("pid")) for e in todo}
    wantn = registry.norm_path(want) if want else None
    todo = []
    for e in discovered():
        if str(e.get("pid")) in done:
            continue
        if kind and e.get("kind") != kind:
            continue
        if wantn and (e.get("global") or registry.norm_path(e.get("folder")) != wantn):
            continue
        if not keep_or_skip(e, bool(e.get("group"))):
            continue
        done.add(str(e.get("pid")))
        todo.append(e)
    out += [e for e, ok in zip(todo, _each(stop_discovered, todo)) if ok]
    return out
