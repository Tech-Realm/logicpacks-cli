"""lpc creative [FOLDER]: Creative Studio (images and video) for a folder, on this computer.

    lpc creative .                 starts it for this folder (or finds the one already running) and opens the browser, paired
    lpc creative . --no-open       prints the pairing link instead
    lpc creative . --status        is it running, where
    lpc creative . --stop          stops it

One server per folder (m70 --local, 127.0.0.1 only); results go to FOLDER/creative/. Your own keys (OPENAI_API_KEY,
GEMINI_API_KEY, REPLICATE_API_TOKEN, FAL_KEY, from the environment or this computer's vault) reach it in its environment, never
on disk; LogicPacks credits are added when you are signed in (lpc login) and the LogicPacks API answers. The browser gets in with a
one-time link; other users of this computer and other sites can't drive it. Print-free: start(root, ...), stop(root), status(root).
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from ..util import LpError
from . import media_bin


def folder_id(root):
    """FNV-1a 64 of the folder's full path, as m70 works it out (its own run folder)."""
    h = 0xcbf29ce484222325
    for b in os.fsencode(root):
        h ^= b
        h = (h * 0x100000001b3) & 0xffffffffffffffff
    return "%016x" % h


def plain_path(p):
    """The plain Windows spelling of a verbatim path, the same rule as m70's winpath::display: \\\\?\\C:\\x -> C:\\x,
    \\\\?\\UNC\\srv\\share\\x -> \\\\srv\\share\\x (also the NT spelling \\??\\); device/volume forms stay as they are."""
    for pre in ("\\\\?\\", "\\??\\"):
        if p.startswith(pre):
            rest = p[len(pre):]
            if len(rest) >= 2 and rest[0].isascii() and rest[0].isalpha() and rest[1] == ":" and (len(rest) == 2 or rest[2] in "\\/"):
                return rest + "\\" if len(rest) == 2 else rest
            if rest[:4].upper() == "UNC\\":
                return "\\\\" + rest[4:]
            return p
    return p


_NT = os.name == "nt"


def resolve(root):
    """The folder's full path as lpc names it: realpath, and on Windows without the \\\\?\\ prefix (ntpath.realpath keeps it
    when the input had it), so C:\\proj and \\\\?\\C:\\proj share one run folder, one server and one "dir"."""
    root = os.path.realpath(root)
    return plain_path(root) if _NT else root


def run_dir(root):
    from .. import util
    return util.path("creative", folder_id(root))


def _read_json(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _get(url, timeout=1.5, headers=None, data=None):
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET", headers=dict(headers or {}, **{"User-Agent": "lpc"}))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))       # 127.0.0.1 never through a proxy
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _health(port):
    try:
        return _get("http://127.0.0.1:%d/api/health" % int(port))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def status(root):
    """{running, url, pid, port, dir} of this folder's Creative Studio."""
    root = resolve(root)
    info = _read_json(os.path.join(run_dir(root), "server.json")) or {}
    h = _health(info["port"]) if info.get("port") else None
    ok = bool(h and h.get("ok") and h.get("pid") == info.get("pid"))
    return {"running": ok, "url": info.get("url") if ok else None, "pid": info.get("pid") if ok else None, "port": info.get("port") if ok else None,
            "dir": os.path.join(root, "creative"), "version": (h or {}).get("version")}


def _env(root):
    """The child's environment: own keys (the first name of each provider), the LogicPacks key when signed in, ffmpeg. And a
    fingerprint of the keys, so a changed key restarts the server."""
    from .. import ownmedia
    env = dict(os.environ)
    names = {p: x["keys"] for p, x in ownmedia.catalog()["providers"].items()}
    for ns in names.values():
        for n in ns:
            env.pop(n, None)
    have = ownmedia.keys()
    for p, k in have.items():
        env[names[p][0]] = k
    env.pop("M70_LOGICPACKS_API_KEY", None)
    env.pop("M70_LOGICPACKS_BASE_URL", None)
    c = _credentials()
    if c is not None:
        # lpc/login's one rule (release-window/lpc-account.md): the <run>/ai file m70 re-reads per call, plus its env
        try:
            c.write_ai_file(os.path.join(run_dir(root), "ai"))
            env.update(c.env("m70") or {})
        except Exception:
            pass
    else:
        try:
            from ..agent import Gateway
            g = Gateway()
            g.resolve()
            if g.key:
                env["M70_LOGICPACKS_API_KEY"], env["M70_LOGICPACKS_BASE_URL"] = g.key, g.base
        except Exception:
            pass                               # not signed in: own keys only
    ff = media_bin.ffmpeg()
    if ff:
        env["M70_FFMPEG"] = ff
    sig = hashlib.sha256(json.dumps([sorted(have.items()), env.get("M70_LOGICPACKS_API_KEY", "")]).encode()).hexdigest()
    return env, sig


def _credentials(feature="studio"):
    """lp.lpc.account.credentials(feature) when lpc's account module is here (branch lpc/login), else None."""
    try:
        from . import account
    except ImportError:
        return None
    try:
        return account.credentials(feature, prefer="credits")
    except TypeError:
        return account.credentials(feature)
    except Exception:
        return None


def _pair(port, run):
    try:
        with open(os.path.join(run, "token"), encoding="utf-8") as f:
            tok = f.read().strip()
    except OSError:
        raise LpError("Creative Studio is running but its token is gone; run lpc creative --stop, then lpc creative again")
    d = _get("http://127.0.0.1:%d/api/pair" % int(port), timeout=3, data=b"{}",
             headers={"Authorization": "Bearer " + tok, "X-M70": "1", "Content-Type": "application/json"})
    return d["url"]


def stop(root):
    root = resolve(root)
    run = run_dir(root)
    st = status(root)
    if not st["running"]:
        return {"stopped": False, "was_running": False}
    pid = int(st["pid"])
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/PID", str(pid), "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)   # /T: and what m70 started (ffmpeg)
    else:
        import signal
        os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not _health(st["port"]):
            break
        time.sleep(0.05)
    try:
        os.remove(os.path.join(run, "server.json"))
    except OSError:
        pass
    return {"stopped": True, "was_running": True, "pid": pid}


def start(root, port=0, wait=15.0):
    """Starts (or reuses) this folder's Creative Studio. Returns {url, pair, pid, port, reused, ms}."""
    t0 = time.time()
    root = resolve(root)
    if not os.path.isdir(root):
        raise LpError("no such folder: %s" % root)
    run = run_dir(root)
    os.makedirs(run, exist_ok=True)
    if os.name != "nt":
        os.chmod(run, 0o700)
    env, sig = _env(root)
    st = status(root)
    sig_path = os.path.join(run, "keys.sig")
    if st["running"]:
        try:
            with open(sig_path, encoding="utf-8") as f:
                same = f.read().strip() == sig
        except OSError:
            same = False
        if same:
            return {"url": st["url"], "pair": _pair(st["port"], run), "pid": st["pid"], "port": st["port"], "reused": True,
                    "ms": int((time.time() - t0) * 1000), "dir": st["dir"]}
        stop(root)                             # a key was added or changed: the server gets its new environment
    exe = media_bin.m70()
    cmd = [exe, "serve", "--local", "--root", root, "--run", run, "--port", str(int(port or 0))]
    a = media_bin.assets()
    if a:
        cmd += ["--assets", a]
    log = open(os.path.join(run, "m70.log"), "ab")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200     # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, env=env, close_fds=True, **kw)
    log.close()
    got = {}

    def first_line():
        try:
            got["line"] = p.stdout.readline()
        except Exception:
            pass
    th = threading.Thread(target=first_line, daemon=True)
    th.start()
    th.join(wait)
    try:
        info = json.loads((got.get("line") or b"").decode() or "null")
    except ValueError:
        info = None
    if not isinstance(info, dict) or not info.get("pair"):
        rc = p.poll()
        tail = ""
        try:
            with open(os.path.join(run, "m70.log"), "rb") as f:
                tail = f.read()[-400:].decode(errors="replace").strip().splitlines()[-1:]
                tail = (": " + tail[0]) if tail else ""
        except OSError:
            pass
        if rc is None:
            p.kill()
        raise LpError("Creative Studio did not start%s (log: %s)" % (tail, os.path.join(run, "m70.log")))
    with open(sig_path, "w", encoding="utf-8") as f:
        f.write(sig)
    port = int(info["url"].rstrip("/").rsplit(":", 1)[1])
    return {"url": info["url"], "pair": info["pair"], "pid": info.get("pid"), "port": port, "reused": False,
            "ms": int((time.time() - t0) * 1000), "dir": info.get("dir"), "assets": bool(a)}


PASS_GLOBALS = ("--json", "--no-open")
SPEC = {
    "summary": "Creative Studio (images and video) for a folder in the browser, on your own provider keys or LogicPacks credits; a running one is reused",
    "usage": "lpc creative [DIR] [--port N] [--status | --stop]",
    "args": [{"name": "DIR", "help": "folder (results go to DIR/creative/)", "default": "."}],
    "options": [{"flag": "--port N", "help": "a fixed 127.0.0.1 port (default: any free one)"},
                {"flag": "--status", "help": "is it running for this folder, where"},
                {"flag": "--stop", "help": "stop this folder's Creative Studio"}],
    "json": {"url": "the server (127.0.0.1)", "pair": "one-time pair link (2 minutes) that opens it signed in", "port": "127.0.0.1 port",
             "pid": "server process id", "reused": "true when an already running server was reused", "ms": "milliseconds until ready",
             "opened": "true when a browser was opened", "dir": "where results go (DIR/creative)",
             "running": "with --status", "stopped": "with --stop"},
    "exits": ["ok", "error", "usage", "missing_dependency", "timeout", "not_found"],
    "prompts": None,
    "example": "lpc creative . --no-open --json",
}


def _parser():
    ap = argparse.ArgumentParser(prog="lpc creative", description="Creative Studio (images and video) for a folder, on this computer.")
    ap.add_argument("folder", nargs="?", default=".")
    ap.add_argument("--port", type=int, default=0, help="a fixed port (default: any free one)")
    ap.add_argument("--no-open", action="store_true", help="print the pairing link, don't open a browser")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--json", action="store_true")
    return ap


def _do(a):
    if a.stop:
        d = stop(a.folder)
        return d, ("stopped Creative Studio (pid %s)" % d["pid"] if d["stopped"] else "Creative Studio was not running for this folder")
    if a.status:
        d = status(a.folder)
        return d, ("running at %s (results in %s)" % (d["url"], d["dir"]) if d["running"] else "not running for this folder (lpc creative %s)" % a.folder)
    d = start(a.folder, a.port)
    opened = False
    if not a.no_open:
        import webbrowser
        try:
            opened = webbrowser.open(d["pair"])
        except Exception:
            opened = False
    d["opened"] = opened
    how = "opened in your browser" if opened else "open this link (one use, 2 minutes): %s" % d["pair"]
    text = "Creative Studio %s at %s, %s. Results go to %s. Stop it: lpc creative --stop" % (
        "already running" if d["reused"] else "ready in %d ms" % d["ms"], d["url"], how, d["dir"])
    if not d["reused"] and not d.get("assets"):
        text += "\n(examples and the default pack are not on this computer yet; everything else works)"
    return d, text


def run(argv):
    """`lpc creative ...` through the lpc router (lp/lpc/main.py)."""
    from . import out
    try:
        a = _parser().parse_args(list(argv))
    except SystemExit as e:
        if e.code in (0, None):
            return 0
        raise out.Fail("usage", "lpc creative [DIR] [--port N] [--status|--stop]")
    a.no_open = a.no_open or out.no_open()
    try:
        d, text = _do(a)
    except LpError as e:
        m = str(e)
        code = "missing_dependency" if "not installed" in m or "lpc update" in m else "not_found" if m.startswith("no such folder") else \
            "timeout" if "did not start" in m else "error"
        raise out.Fail(code, m)
    out.emit(d, human=lambda _d: text)
    return 0


def main(argv=None):
    """Standalone (python -m lp.lpc.cmd_creative): prints itself."""
    a = _parser().parse_args(argv)
    try:
        d, text = _do(a)
    except LpError as e:
        if a.json:
            print(json.dumps({"error": str(e)}))
        else:
            print("lpc creative: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(d, indent=2) if a.json else text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
