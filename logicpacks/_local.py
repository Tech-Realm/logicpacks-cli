"""lpc.open: a workspace on THIS computer, the same as `lpc code .`, `lpc creative .` and `lpc .`.

    ws = lpc.open(".")                     # the coding workspace (lpws) for this folder; ws.url opens it (one-time pairing link)
    ws = lpc.open("art/", kind="creative") # Creative Studio (images, video) for that folder
    ws = lpc.open(".", kind="hub")         # the hub page: Coding, Creative Studio, Terminal, Jupyter, Python
    ws.url; ws.open_browser(); ws.stop()

One server per folder and kind: a second open of the same folder reuses the running one (ws.reused is True) and gives a new link.
Everything runs on 127.0.0.1; nothing is hosted and nothing is charged. Closing Python does not stop it; ws.stop() or lpc.stop(path) does.
"""
import builtins
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import time

from ._base import Error, Info, mocked
from . import _lpc

KINDS = ("code", "creative", "hub")
BIN = {"code": ("lpws", "LPC_LPWS"), "creative": ("m70", "LPC_M70")}
READY_S = 15
_fopen = builtins.open      # this module defines open() (lpc.open)


class LocalWorkspace(Info):
    """A workspace running on this computer: .url (open it in a browser), .kind, .root, .port, .pid, .reused; .stop(), .open_browser()."""

    def stop(self):
        r = stop(self["root"], self["kind"])
        self["state"] = "stopped"
        return r

    def open_browser(self):
        import webbrowser
        webbrowser.open(self["url"])
        return self["url"]

    def __repr__(self):
        return "<%s workspace for %s: %s%s>" % (self.get("kind"), self.get("root"), self.get("url"), " (reused)" if self.get("reused") else "")

    def _repr_html_(self):
        import html
        return "<p><b>%s</b> workspace for <code>%s</code>%s: <a href='%s' target='_blank'>open it</a></p>" % (
            html.escape(str(self.get("kind"))), html.escape(str(self.get("root"))), " (already running)" if self.get("reused") else "",
            html.escape(str(self.get("url")), quote=True))


def _root(path):
    root = os.path.realpath(os.path.expanduser(path or "."))
    if not os.path.isdir(root):
        raise Error("%s is not a folder" % path)
    return root


def _home():
    return os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")


def _state(root, kind):
    return os.path.join(_home(), "run", "sdk", "%s-%s" % (kind, hashlib.sha1(root.encode("utf-8")).hexdigest()[:12]))


def find_binary(kind):
    """The native server for this kind: $LPC_LPWS / $LPC_M70, else ~/.logicpacks/bin (where `lpc` puts it), else PATH."""
    name, env = BIN[kind]
    if os.environ.get(env):
        p = os.environ[env]
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
        raise Error("%s=%s is not a program on this computer" % (env, p))
    try:
        from lp.lpc import binaries
        p = binaries.cached(name)              # what `lpc` installed (sha256-checked), or LPC_BIN_DIR
        if p:
            return p
    except ImportError:
        pass
    exe = name + (".exe" if os.name == "nt" else "")
    p = os.path.join(_home(), "bin", exe)
    if os.path.isfile(p) and os.access(p, os.X_OK):
        return p
    return shutil.which(name)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _answers(port, timeout=0.3):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _read(p):
    try:
        with _fopen(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _lock(state):
    return os.path.join(state, "lpc-sdk.json")


def _pair(binary, state):
    p = subprocess.run([binary, "pair", "--state", state, "--label", "owner", "--ttl", "600"], capture_output=True, text=True, timeout=15)
    tok = (p.stdout or "").strip().splitlines()[-1:] or [""]
    if p.returncode != 0 or not tok[0]:
        raise Error("the workspace started but gave no pairing link (lpws pair: %s)" % ((p.stderr or "").strip()[:200] or "no output"))
    return tok[0].strip()


def _url(kind, binary, state, port):
    if kind == "code":
        return "http://127.0.0.1:%d/pair#token=%s" % (port, _pair(binary, state))
    return "http://127.0.0.1:%d/" % port


def _start(kind, root, binary):
    state = _state(root, kind)
    os.makedirs(state, exist_ok=True)
    rec = _read(_lock(state))
    if rec and _answers(rec.get("port") or 0):
        return LocalWorkspace(kind=kind, root=root, url=_url(kind, binary, state, rec["port"]), port=rec["port"], pid=rec.get("pid"),
                              reused=True, state="running", via="sdk")
    port = _free_port()
    if kind == "code":
        argv = [binary, "serve", "--port", str(port), "--root", root, "--state", state, "--host", "127.0.0.1",
                "--title", os.path.basename(root) or root]
    else:
        argv = [binary, "serve", "--port", str(port), "--host", "127.0.0.1", "--home", os.path.expanduser("~"), "--dir", root, "--run", state]
    kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}   # DETACHED | NEW_GROUP
    log = _fopen(os.path.join(state, "server.log"), "ab")
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=root, **kw)
    finally:
        log.close()
    t0 = time.time()
    while time.time() - t0 < READY_S:
        if _answers(port):
            break
        if proc.poll() is not None:
            raise Error("%s stopped at once (exit %s); its log: %s" % (os.path.basename(binary), proc.returncode, os.path.join(state, "server.log")))
        time.sleep(0.02)
    else:
        _kill(proc.pid)
        raise Error("%s did not answer within %d s; nothing is left running. Its log: %s" % (os.path.basename(binary), READY_S, os.path.join(state, "server.log")))
    ready_ms = int((time.time() - t0) * 1000)
    with _fopen(_lock(state), "w", encoding="utf-8") as f:
        json.dump({"pid": proc.pid, "port": port, "kind": kind, "root": root, "started": int(time.time())}, f)
    return LocalWorkspace(kind=kind, root=root, url=_url(kind, binary, state, port), port=port, pid=proc.pid, reused=False,
                          state="running", ready_ms=ready_ms, via="sdk")


def _kill(pid):
    try:
        os.kill(int(pid), signal.SIGTERM)
    except (OSError, ValueError, TypeError):
        return False
    for _ in range(50):
        try:
            if os.name != "nt":
                os.kill(int(pid), 0)
            else:
                return True
        except OSError:
            return True
        time.sleep(0.05)
    try:
        os.kill(int(pid), getattr(signal, "SIGKILL", signal.SIGTERM))
    except OSError:
        pass
    return True


def _servers():
    if mocked():
        return None
    try:
        from lp.lpc import servers
        return servers
    except ImportError:
        return None


def _via_lpc(srv, root, kind):
    from lp.lpc import binaries
    t0 = time.time()
    try:
        entry, reused = srv.ensure(root, kind)
        url = srv.pair_link(kind, entry)
    except (srv.StartError, binaries.BinError) as e:
        raise Error("could not open the %s workspace for %s: %s" % (kind, root, e)) from None
    return LocalWorkspace(kind=kind, root=root, url=url, port=entry.get("port"), pid=entry.get("pid"), reused=reused, state="running",
                          ready_ms=int((time.time() - t0) * 1000), via="lpc")


def open(path=".", kind="code", browser=False):     # noqa: A001 - lpc.open is the name people expect (like `code .`)
    """Open the workspace for `path` on this computer and return it (.url, .stop()). kind: "code" (default), "creative" or "hub".
    browser=True also opens the link in the default browser. A running one for the same folder is reused."""
    kind = (kind or "code").lower()
    if kind not in KINDS:
        raise Error("kind is one of %s" % ", ".join(KINDS))
    root = _root(path)
    if mocked():
        from . import _mock
        return _mock.local_open(root, kind)
    f = _lpc.impl("hub", "open")
    if f:
        d = f(root, kind=kind, browser=browser)
        ws = LocalWorkspace(dict(d, kind=d.get("kind") or kind, root=d.get("root") or root, state="running", via="lpc"))
        return ws
    srv = _servers()
    if srv is not None and kind in srv.KINDS:          # lpc's own server registry (lp/lpc/servers.py): the same servers as `lpc code .`
        ws = _via_lpc(srv, root, kind)
        if browser:
            ws.open_browser()
        return ws
    if kind == "hub":
        raise _lpc.not_yet("hub", "The hub page (lpc .)")
    binary = find_binary(kind)
    if not binary:
        raise _lpc.not_yet("hub", "The %s server for this computer (%s)" % (kind, BIN[kind][0]))
    ws = _start(kind, root, binary)
    if browser:
        ws.open_browser()
    return ws


def stop(path=".", kind=None):
    """Stop the workspace(s) of `path` on this computer (kind None: every kind). Returns what was stopped."""
    root = _root(path)
    if mocked():
        from . import _mock
        return _mock.local_stop(root, kind)
    f = _lpc.impl("hub", "stop")
    if f:
        return Info(f(root, kind=kind))
    gone = []
    srv = _servers()
    if srv is not None:
        gone += [e.get("kind") for e in srv.stop(root, kind)]
    for k in ([kind] if kind else list(BIN)):
        state = _state(root, k)
        rec = _read(_lock(state))
        if rec:
            if _kill(rec.get("pid")):
                gone.append(k)
            try:
                os.remove(_lock(state))
            except OSError:
                pass
    return Info(root=root, stopped=gone)


def running():
    """The workspaces this SDK started on this computer that still answer."""
    from ._base import Table
    out = Table()
    if mocked():
        from . import _mock
        return Table(Info(v) for v in _mock.STATE.get("local", {}).values())
    srv = _servers()
    if srv is not None:
        from lp.lpc import registry
        for e in registry.entries():
            if registry.healthy(e):
                out.append(Info(kind=e.get("kind"), root=e.get("folder"), port=e.get("port"), pid=e.get("pid")))
    d = os.path.join(_home(), "run", "sdk")
    for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        rec = _read(os.path.join(d, n, "lpc-sdk.json"))
        if rec and _answers(rec.get("port") or 0):
            out.append(Info(kind=rec.get("kind"), root=rec.get("root"), port=rec.get("port"), pid=rec.get("pid")))
    return out


