"""uv on demand: a per-folder Python for the hub's Python / Jupyter tiles.

    python -m lp.uvboot ensure [--json]            make sure uv is here (PATH, else ~/.logicpacks/bin, else download);
                                                   the hub page's "install uv" action (JSON: ok, uv, downloaded, version, bin_dir)
    python -m lp.uvboot venv DIR [--python X.Y]    <DIR>/.venv made by uv (an existing one is reused; see below)
    python -m lp.uvboot repl-argv DIR [--json]     argv for an interactive python in <DIR>/.venv

Exit codes: 0 ok, 1 failed (bad URL, TLS/certificate trouble, HTTP errors, disk/permission errors, uv errors),
2 usage error (bad or missing arguments), 3 offline (no network / server not reachable; the message says so).
With --json every outcome except a usage error prints exactly one JSON object on stdout.

uv on PATH is used only when it is new enough (>= MIN_PATH_UV, for `uv venv --clear`); otherwise the pinned uv in
~/.logicpacks/bin is used (downloaded if missing). An existing .venv is reused; when --python X.Y is given and a
uv-made .venv has a different major.minor it is rebuilt with that version. The JSON reports python_version.

The download is the pinned uv release for this OS/arch. Its sha256 is pinned below; the archive is hashed BEFORE anything
is extracted and nothing that failed the check is ever run or left in the bin folder. Extraction goes to a temp folder
inside the bin folder and lands with an atomic rename. Env: LP_HOME (default ~/.logicpacks), LP_UV_URL_BASE (release
base URL, for tests and mirrors; the pinned sha256 still has to match).

Stdlib only, Python 3.9+.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile

UV_VERSION = "0.14.0"
DEFAULT_URL_BASE = "https://github.com/astral-sh/uv/releases/download/" + UV_VERSION

# (system, machine) -> (asset, sha256). From the release's sha256.sum (astral-sh/uv 0.14.0).
PINNED = {
    ("darwin", "arm64"): ("uv-aarch64-apple-darwin.tar.gz",
                          "9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1"),
    ("darwin", "x86_64"): ("uv-x86_64-apple-darwin.tar.gz",
                           "07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45"),
    ("linux", "x86_64"): ("uv-x86_64-unknown-linux-musl.tar.gz",
                          "faea6f7a44be208b108a0356a889cad02491e558920276c8622cf8c9d2caca08"),
    ("linux", "arm64"): ("uv-aarch64-unknown-linux-musl.tar.gz",
                         "b2e6fd5c9810c7a510850c23d53b673c46c38cbdf88c20c20a4e2f2fcc6c699c"),
    ("windows", "x86_64"): ("uv-x86_64-pc-windows-msvc.zip",
                            "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f"),
    ("windows", "arm64"): ("uv-aarch64-pc-windows-msvc.zip",
                           "8499027486706f43a068b484e8ff22cc2eafe84d9207da46de848832544ff404"),
}

_ARCH = {"arm64": "arm64", "aarch64": "arm64", "armv8": "arm64", "armv8l": "arm64",
         "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64"}
MAX_ARCHIVE = 256 * 1024 * 1024   # uv archives are ~20 MB; anything this big is not ours
TIMEOUT = 30

DEFAULT_PYTHON = "3.12"
MIN_PATH_UV = (0, 8, 0)   # `uv venv --clear` (used to rebuild broken venvs) first shipped in uv 0.8.0

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_OFFLINE = 0, 1, 2, 3


class UvError(Exception):
    code = EXIT_FAILED
    kind = "failed"


class UvOffline(UvError):
    code = EXIT_OFFLINE
    kind = "offline"


# ---------------------------------------------------------------- where things live

def lp_home():
    return os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")


def bin_dir():
    return os.path.join(lp_home(), "bin")


def is_windows():
    return platform.system().lower().startswith(("windows", "cygwin", "msys"))


def exe_name(name):
    return name + ".exe" if is_windows() else name


def target():
    """(system, arch) key into PINNED for this machine, or UvError if uv has no pinned build for it."""
    system = platform.system().lower()
    if system.startswith(("windows", "cygwin", "msys")):
        system = "windows"
    arch = _ARCH.get(platform.machine().lower())
    key = (system, arch)
    if key not in PINNED:
        raise UvError("no pinned uv build for %s/%s; install uv yourself (https://docs.astral.sh/uv/) and put it on PATH"
                      % (platform.system() or "?", platform.machine() or "?"))
    return key


def release_url(asset):
    base = (os.environ.get("LP_UV_URL_BASE") or DEFAULT_URL_BASE).rstrip("/")
    return base + "/" + asset


# ---------------------------------------------------------------- find / download uv

def _runnable(path):
    if not path or not os.path.isfile(path):
        return False
    return is_windows() or os.access(path, os.X_OK)


_VERSION_CACHE = {}


def uv_version(path):
    """(major, minor, patch) from `<path> --version`, or None when it does not run or does not look like uv."""
    if not path:
        return None
    key = os.path.abspath(path)
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    ver = None
    try:
        r = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=15)
        m = re.match(r"\s*uv\s+(\d+)\.(\d+)(?:\.(\d+))?", (r.stdout or b"").decode("utf-8", "replace"))
        if r.returncode == 0 and m:
            ver = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    except (OSError, subprocess.SubprocessError):
        ver = None
    _VERSION_CACHE[key] = ver
    return ver


def _fmt_version(v):
    return ".".join(str(x) for x in v) if v else None


def find_uv():
    """Path of a uv to use: the one on PATH when it is new enough (MIN_PATH_UV), then LP_HOME/bin/uv[.exe].

    None if there is none (an old or broken uv on PATH counts as none, so the pinned one gets downloaded)."""
    on_path = shutil.which(exe_name("uv")) or shutil.which("uv")
    if on_path and _runnable(on_path):
        v = uv_version(on_path)
        if v is not None and v >= MIN_PATH_UV:
            return os.path.abspath(on_path)
    mine = os.path.join(bin_dir(), exe_name("uv"))
    return mine if _runnable(mine) else None


_OFFLINE_ERRNOS = {getattr(errno, n) for n in ("ENETUNREACH", "EHOSTUNREACH", "ECONNREFUSED", "ECONNRESET",
                                                 "ECONNABORTED", "ETIMEDOUT", "ENETDOWN", "EHOSTDOWN", "ENETRESET")
                   if hasattr(errno, n)}


def _offline_reason(err):
    """True when `err` means we could not reach the server at all (vs. the server answering with an error).

    A bad URL (URLError with a text reason such as 'unknown url type'), TLS/certificate trouble and HTTP errors are
    failures, not offline: telling the user to get online would send them the wrong way."""
    if isinstance(err, urllib.error.HTTPError):
        return False
    if isinstance(err, urllib.error.URLError):
        if not isinstance(err.reason, BaseException):
            return False
        err = err.reason
    if isinstance(err, (ssl.SSLError, ssl.CertificateError)):
        return False
    if isinstance(err, (socket.timeout, socket.gaierror, ConnectionError, TimeoutError)):
        return True
    return isinstance(err, OSError) and err.errno in _OFFLINE_ERRNOS


def _is_tls(err):
    r = getattr(err, "reason", None)
    return isinstance(err, (ssl.SSLError, ssl.CertificateError)) or isinstance(r, (ssl.SSLError, ssl.CertificateError))


def _download(url, dest_fh, progress=None):
    """Stream `url` into dest_fh; return its sha256 hex. Raises UvOffline / UvError."""
    req = urllib.request.Request(url, headers={"User-Agent": "logicpacks-uvboot/" + UV_VERSION})
    try:
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        raise UvError("uv download failed: HTTP %s from %s" % (e.code, url))
    except Exception as e:  # noqa: BLE001 - every way of not reaching the server is "offline"
        if _offline_reason(e):
            raise UvOffline("offline: could not reach %s to download uv (%s). Connect to the internet, or install uv "
                            "yourself and put it on PATH." % (_host(url), _short(e)))
        if _is_tls(e):
            raise UvError("uv download failed: TLS/certificate problem talking to %s (%s). Fix the system "
                          "certificates or proxy, or install uv yourself and put it on PATH." % (_host(url), _short(e)))
        raise UvError("uv download failed from %s: %s" % (url, _short(e)))
    h = hashlib.sha256()
    total = 0
    try:
        length = int(resp.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    try:
        with resp:
            while True:
                try:
                    chunk = resp.read(1 << 16)
                except Exception as e:  # noqa: BLE001
                    if _offline_reason(e) or e.__class__.__name__ == "IncompleteRead":
                        raise UvOffline("offline: the uv download from %s broke off (%s)" % (_host(url), _short(e)))
                    raise UvError("uv download from %s failed: %s" % (_host(url), _short(e)))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ARCHIVE:
                    raise UvError("uv download refused: larger than %d MB" % (MAX_ARCHIVE >> 20))
                h.update(chunk)
                dest_fh.write(chunk)
                if progress:
                    progress(total, length)
    finally:
        dest_fh.flush()
    return h.hexdigest()


def _host(url):
    m = re.match(r"^[a-z]+://([^/]+)", url or "")
    return m.group(1) if m else url


def _short(e):
    s = str(getattr(e, "reason", None) or e) or e.__class__.__name__
    s = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", s)
    return s[:200]


def _extract_member(archive_path, asset, want):
    """Bytes of the member whose basename is `want` (e.g. uv, uv.exe) in a verified archive, or None."""
    if asset.endswith(".zip"):
        with zipfile.ZipFile(archive_path) as z:
            for info in z.infolist():
                if not info.is_dir() and info.filename.replace("\\", "/").rsplit("/", 1)[-1] == want:
                    if info.file_size > MAX_ARCHIVE:
                        raise UvError("uv archive member too large")
                    return z.read(info)
        return None
    with tarfile.open(archive_path, "r:gz") as t:
        for m in t.getmembers():
            if m.isfile() and m.name.rsplit("/", 1)[-1] == want:
                if m.size > MAX_ARCHIVE:
                    raise UvError("uv archive member too large")
                f = t.extractfile(m)
                return f.read() if f else None
    return None


def ensure_uv(progress=None):
    """Path of a usable uv. Downloads the pinned release into LP_HOME/bin when there is none.

    progress(done_bytes, total_bytes_or_0) is called while downloading. Raises UvOffline (no network) or UvError
    (local filesystem trouble such as an unwritable LP_HOME, a full disk or a locked uv.exe is a UvError too)."""
    found = find_uv()
    if found:
        return found
    key = target()
    asset, want_sha = PINNED[key]
    url = release_url(asset)
    bdir = bin_dir()
    try:
        return _install(asset, want_sha, url, bdir, progress)
    except OSError as e:
        raise UvError("could not install uv into %s: %s" % (bdir, _short(e)))


def _install(asset, want_sha, url, bdir, progress):
    os.makedirs(bdir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".uvboot-", dir=bdir)
    try:
        archive = os.path.join(tmp, "dl")
        with open(archive, "wb") as fh:
            got_sha = _download(url, fh, progress)
        if got_sha.lower() != want_sha.lower():
            raise UvError("uv download refused: sha256 mismatch for %s (got %s, pinned %s); nothing was installed"
                          % (asset, got_sha, want_sha))
        names = [exe_name("uv"), exe_name("uvx")]
        staged = []
        for name in names:
            try:
                data = _extract_member(archive, asset, name)
            except (tarfile.TarError, zipfile.BadZipFile, EOFError, OSError) as e:
                raise UvError("uv archive could not be read: %s" % _short(e))
            if data is None:
                if name == names[0]:
                    raise UvError("uv archive %s has no %s in it" % (asset, name))
                continue
            p = os.path.join(tmp, name)
            with open(p, "wb") as out:
                out.write(data)
            os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH | stat.S_IRUSR)
            staged.append((p, os.path.join(bdir, name)))
        # uvx first, uv last: find_uv() only sees a complete install once uv itself lands.
        for src, dst in reversed(staged):
            os.replace(src, dst)
        return os.path.join(bdir, names[0])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- per-folder venv

def venv_python(venv):
    if is_windows():
        return os.path.join(venv, "Scripts", "python.exe")
    return os.path.join(venv, "bin", "python")


def _pyvenv_cfg(venv):
    try:
        with open(os.path.join(venv, "pyvenv.cfg"), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def is_uv_venv(venv):
    cfg = _pyvenv_cfg(venv)
    return bool(cfg) and re.search(r"(?m)^\s*uv\s*=", cfg) is not None


_NET_HINTS = re.compile(r"(?i)dns error|failed to lookup address|connection refused|network is unreachable|"
                        r"timed out|tcp connect error|error sending request|no such host|could not connect|"
                        r"connection reset|network is down")
# the server answered: a 404 / 5xx from the Python download host is a failure, not "offline"
_HTTP_STATUS = re.compile(r"(?i)status (client|server) error|\b(4\d\d|5\d\d) [A-Z][a-z]+")


def venv_version(venv):
    """'3.12.4' style version of the Python in <venv>, from pyvenv.cfg (version_info, else version), or None."""
    cfg = _pyvenv_cfg(venv) or ""
    for key in ("version_info", "version"):
        m = re.search(r"(?m)^\s*%s\s*=\s*(\d+\.\d+(?:\.\d+)?)" % key, cfg)
        if m:
            return m.group(1)
    return None


def _major_minor(spec):
    """'3.12' for '3.12', '3.12.1', 'cpython@3.12', 'cpython-3.12.1'; None for a path or anything unclear."""
    m = re.match(r"^(?:c?python[-@]?)?(\d+)\.(\d+)(?:\.\d+)?$", (spec or "").strip(), re.I)
    return "%s.%s" % (m.group(1), m.group(2)) if m else None


def version_mismatch(venv, python):
    """True when `python` names an X.Y and the venv's Python is known and a different X.Y."""
    want = _major_minor(python)
    have = _major_minor(venv_version(venv) or "")
    return bool(want and have and want != have)


def ensure_venv(folder, python=None, progress=None, uv=None):
    """Path of <folder>/.venv, made with `uv venv` when missing (python=None means DEFAULT_PYTHON for a new one).

    An existing .venv with a working interpreter is reused (uv-made or not), except that a uv-made one whose
    major.minor differs from an explicitly asked `python` X.Y is rebuilt with `uv venv --clear`. A non-uv venv is never
    touched (callers see the mismatch via version_mismatch()). A broken uv-made .venv is rebuilt with --clear; anything
    else at .venv that is not a working venv is left alone and reported."""
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise UvError("not a folder: %s" % folder)
    venv = os.path.join(folder, ".venv")
    clear = False
    if os.path.lexists(venv):
        working = os.path.isdir(venv) and os.path.isfile(venv_python(venv))
        if working and not (is_uv_venv(venv) and version_mismatch(venv, python)):
            return venv
        if os.path.isdir(venv) and is_uv_venv(venv):
            clear = True
        else:
            raise UvError("%s exists but is not a working virtualenv made by uv; leaving it alone. Move it away or "
                          "fix it, then try again." % venv)
    python = python or DEFAULT_PYTHON
    uv = uv or ensure_uv(progress)
    argv = [uv, "venv", "--no-config", "--python", python]
    if clear:
        argv.append("--clear")
    argv.append(venv)
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env.setdefault("UV_NO_PROGRESS", "1")
    try:
        r = subprocess.run(argv, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=900)
    except OSError as e:
        raise UvError("could not run uv (%s): %s" % (uv, _short(e)))
    except subprocess.TimeoutExpired:
        raise UvError("uv venv took longer than 15 minutes; stopped")
    if r.returncode != 0 or not os.path.isfile(venv_python(venv)):
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        err = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", err)[-800:]
        if r.returncode != 0 and _NET_HINTS.search(err) and not _HTTP_STATUS.search(err):
            raise UvOffline("offline: uv could not download Python %s (%s)" % (python, err or "network error"))
        raise UvError("uv venv failed (exit %s): %s" % (r.returncode, err or "no python appeared in %s" % venv))
    return venv


def python_repl_argv(folder, python=None, progress=None):
    """argv for an interactive Python in <folder>/.venv (made on demand), for the hub terminal."""
    venv = ensure_venv(folder, python=python, progress=progress)
    return [venv_python(venv), "-i"]


# ---------------------------------------------------------------- CLI

def _progress_printer():
    state = {"last": -1}

    def cb(done, total):
        mb = done >> 20
        if mb != state["last"]:
            state["last"] = mb
            sys.stderr.write("\rdownloading uv %s: %d MB%s" % (UV_VERSION, mb, (" of %d MB" % (total >> 20)) if total else ""))
            sys.stderr.flush()
    return cb


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)  # --json works before or after the subcommand
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print one JSON object on stdout")
    p = argparse.ArgumentParser(prog="python -m lp.uvboot", parents=[common],
                                description="uv on demand: a per-folder Python for the hub "
                                            "(exit 0 ok, 1 failed, 2 usage, 3 offline)")
    sub = p.add_subparsers(dest="cmd")
    sub.required = True
    sub.add_parser("ensure", parents=[common], help="make sure uv is available (download the pinned release if not)")
    v = sub.add_parser("venv", parents=[common], help="make or reuse DIR/.venv with uv")
    v.add_argument("dir")
    v.add_argument("--python", default=None, help="X.Y (default: keep an existing .venv, %s for a new one)"
                   % DEFAULT_PYTHON)
    r = sub.add_parser("repl-argv", parents=[common], help="argv for an interactive python in DIR/.venv")
    r.add_argument("dir")
    r.add_argument("--python", default=None, help="X.Y (default: keep an existing .venv, %s for a new one)"
                   % DEFAULT_PYTHON)
    a = p.parse_args(argv)
    as_json = bool(getattr(a, "json", False))
    prog = None if as_json or not sys.stderr.isatty() else _progress_printer()
    out = {"ok": True, "cmd": a.cmd}
    try:
        if a.cmd == "ensure":
            before = find_uv()
            path = ensure_uv(prog)
            # bin_dir: where a downloaded uv lands (lpws hub's which() also looks in ~/.logicpacks/bin)
            out.update(uv=path, downloaded=before is None, bin_dir=bin_dir(),
                       version=UV_VERSION if before is None else _fmt_version(uv_version(path)))
            text = path
        elif a.cmd == "venv":
            venv = ensure_venv(a.dir, python=a.python, progress=prog)
            out.update(venv=venv, python=venv_python(venv))
            text = venv
        else:
            argv_ = python_repl_argv(a.dir, python=a.python, progress=prog)
            venv = os.path.join(os.path.abspath(a.dir), ".venv")
            out.update(argv=argv_)
            text = json.dumps(argv_)
        if a.cmd != "ensure":
            out.update(python_version=venv_version(venv))
            if a.python and version_mismatch(venv, a.python):
                note = ("%s is Python %s, not %s (not made by uv, so it was left as is)"
                        % (venv, venv_version(venv), a.python))
                out.update(note=note)
                if not as_json:
                    sys.stderr.write("uvboot: note: %s\n" % note)
    except (UvError, OSError) as e:
        if not isinstance(e, UvError):   # any local filesystem trouble still gets a plain answer
            e = UvError("%s" % _short(e))
        if prog:
            sys.stderr.write("\n")
        if as_json:
            print(json.dumps({"ok": False, "cmd": a.cmd, "error": e.kind, "message": str(e)}))
        else:
            sys.stderr.write("uvboot: %s\n" % e)
        return e.code
    if prog:
        sys.stderr.write("\n")
    print(json.dumps(out) if as_json else text)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
