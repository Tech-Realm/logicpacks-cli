"""Is the LogicPacks API there? LogicPacks credits light up by themselves when it answers; everything else works without it.

  available()            True / False from a probe at most 5 minutes old, None when not known yet. Never blocks: a stale or
                         missing answer starts a probe in the background (a thread in a long-running process, else a small
                         detached `python -m lp.lpc.api --probe`) and returns what is known now.
  available(wait=True)   probe now when the answer is stale (short timeout, ~800 ms): for `lpc doctor`.
  signed_in()            this computer has a LogicPacks key (LOGICPACKS_API_KEY in the env, or `lp login`'s in the vault);
                         reads only the vault's key list, never the key.
  state()                {"api": True|False|None, "signed_in": bool, "checked": epoch, "base": url}

LPC_API_BASE (else LP_REGISTRY, else https://api.logicpacks.io) is probed at /v1/health; LPC_API_OFF=1 says it is down.
The SDK's LOGICPACKS_API=off (or on) settles it here too, without a probe.
"""
import json
import os
import sys
import time

from . import paths

TTL = 300.0
TIMEOUT = 0.8
DEFAULT_BASE = "https://api.logicpacks.io"
LONG_RUNNING = False         # the hub/agent set this: probes then run in a thread instead of a child process


def base():
    return (os.environ.get("LPC_API_BASE") or os.environ.get("LP_REGISTRY") or DEFAULT_BASE).rstrip("/")


def _cache_file():
    return os.path.join(paths.run_dir(), "api.json")


def _read():
    try:
        with open(_cache_file(), "rb") as f:
            d = json.loads(f.read() or b"{}")
        return d if isinstance(d, dict) and d.get("base") == base() else {}
    except (OSError, ValueError):
        return {}


def _write(ok):
    d = {"ok": bool(ok), "checked": time.time(), "base": base()}
    p = _cache_file()
    tmp = p + ".%d.tmp" % os.getpid()
    try:
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, p)
    except OSError:
        pass
    return d


def _forced():
    """True/False when LPC_API_OFF or the SDK's LOGICPACKS_API (off/on, logicpacks/_lpc.py api_up) settles it, else None."""
    if os.environ.get("LPC_API_OFF"):
        return False
    v = os.environ.get("LOGICPACKS_API", "").strip().lower()
    if v in ("off", "0", "no", "down", "false"):
        return False
    if v in ("on", "1", "yes", "up", "true"):
        return True
    return None


def probe(timeout=TIMEOUT):
    """GET <base>/v1/health now; store and return True/False."""
    f = _forced()
    if f is not None:
        if f is False:
            _write(False)
        return f
    ok = False
    try:
        import urllib.request
        req = urllib.request.Request(base() + "/v1/health", headers={"User-Agent": "lpc"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ok = r.status == 200
            try:
                body = json.loads(r.read(4096) or b"{}")
                ok = ok and (not isinstance(body, dict) or body.get("ok", True) is not False)
            except ValueError:
                pass
    except Exception:
        ok = False
    _write(ok)
    return ok


def _fresh(d):
    return d and time.time() - float(d.get("checked") or 0) < TTL


_pending = [False]
_children = []      # the detached probe: kept referenced so it is never reaped (or warned about) while it runs


def _kick():
    if _pending[0]:
        return
    _pending[0] = True
    if LONG_RUNNING:
        import threading
        threading.Thread(target=probe, name="lpc-api-probe", daemon=True).start()
        return
    try:
        import subprocess
        kw = {"creationflags": 0x00000008 | 0x00000200} if paths.IS_WIN else {"start_new_session": True}
        # run from lpc's own folder with this lp first on the path: never pick up an lp/ that sits in the user's folder
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([root] + [p for p in [os.environ.get("PYTHONPATH")] if p]))
        _children.append(subprocess.Popen([sys.executable, "-m", "lp.lpc.api", "--probe"], stdin=subprocess.DEVNULL, cwd=paths.run_dir(),
                         env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **kw))
    except OSError:
        pass


def available(wait=False):
    f = _forced()
    if f is not None:
        return f
    d = _read()
    if _fresh(d):
        return bool(d.get("ok"))
    if wait:
        return probe()
    _kick()
    return bool(d.get("ok")) if d else None


def signed_in():
    if os.environ.get("LOGICPACKS_API_KEY"):
        return True
    try:
        with open(os.path.join(paths.home(), "keys.json"), "rb") as f:
            meta = json.loads(f.read() or b"{}")
        return isinstance(meta, dict) and "LOGICPACKS_API_KEY" in meta
    except (OSError, ValueError):
        return False


def state(wait=False):
    a = available(wait=wait)
    return {"api": a, "signed_in": signed_in(), "checked": _read().get("checked"), "base": base()}


if __name__ == "__main__":
    if "--probe" in sys.argv:
        probe()
    else:
        print(json.dumps(state(wait=True)))
