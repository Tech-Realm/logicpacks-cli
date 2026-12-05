"""The one third-party dependency: `cryptography` (pyca, https://cryptography.io), the vetted library behind every
cipher, key exchange and signature in lp (see lp/crypto.py and SECURITY-CRYPTO.md).

pip / pipx / uv installs get it as a normal dependency. lp.pyz (lp.sh / lp.ps1) cannot carry a native library, so it
is installed once, per Python version, into ~/.logicpacks/lib/py3X with that Python's own pip (or uv when pip is
missing), and that folder goes first on sys.path. LP_DEPS_DIR overrides the folder; LP_NO_AUTO_DEPS=1 turns the
automatic install off (lp then prints the command to run).

    python3 -m lp.deps            # install / check (lp.sh runs: PYTHONPATH=lp.pyz python3 -m lp.deps)
"""
import importlib
import os
import shutil
import subprocess
import sys

MIN = (41, 0)                      # Ubuntu 24.04's python3-cryptography; every API lp uses exists there
SPEC = "cryptography>=44"          # what lp installs itself when nothing new enough is importable
_ok = False


def lib_dir():
    base = os.environ.get("LP_DEPS_DIR") or os.path.join(os.path.expanduser("~"), ".logicpacks", "lib")
    return os.path.join(base, "py%d%d" % sys.version_info[:2])


def activate():
    d = lib_dir()
    if os.path.isdir(d) and d not in sys.path:
        sys.path.insert(0, d)


def version():
    """Installed cryptography version tuple, or None."""
    try:
        import cryptography
        return tuple(int(x) for x in cryptography.__version__.split(".")[:2])
    except Exception:
        return None


def _forget():
    for m in [m for m in sys.modules if m == "cryptography" or m.startswith("cryptography.")]:
        del sys.modules[m]
    importlib.invalidate_caches()


def _uv():
    for p in (os.path.join(os.path.expanduser("~"), ".logicpacks", "uv", "uv"), shutil.which("uv")):
        if p and os.path.isfile(p):
            return p
    return None


def install(quiet=True):
    """Install SPEC into lib_dir() for this Python. Returns True on success."""
    d = lib_dir()
    os.makedirs(d, exist_ok=True)
    attempts = [[sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--upgrade",
                 "--only-binary", ":all:", "--target", d, SPEC]]
    uv = _uv()
    if uv:
        attempts.append([uv, "pip", "install", "--python", sys.executable, "--only-binary", ":all:", "--target", d, SPEC])
    for cmd in attempts:
        if quiet:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        else:
            r = subprocess.run(cmd)
        if r.returncode == 0:
            return True
        if cmd[1:3] == ["-m", "pip"] and "No module named pip" in (r.stderr or ""):
            subprocess.run([sys.executable, "-m", "ensurepip", "--user"], capture_output=True)
            r = subprocess.run(cmd, capture_output=quiet)
            if r.returncode == 0:
                return True
    return False


def _manual():
    return ('%s -m pip install --target "%s" "%s"' % (sys.executable, lib_dir(), SPEC))


def ensure():
    """Make `import cryptography` work with a version >= MIN, installing it once for lp.pyz if needed."""
    global _ok
    if _ok:
        return
    activate()
    v = version()
    if v and v >= MIN:
        _ok = True
        return
    from .util import LpError
    here = os.path.abspath(__file__)
    if ".pyz" not in here and any(x in here for x in ("site-packages", "dist-packages")):
        raise LpError("lp needs the 'cryptography' package >= %d.%d (found %s): pip install -U logicpacks"
                      % (MIN + (".".join(map(str, v)) if v else "none",)))
    if os.environ.get("LP_NO_AUTO_DEPS") == "1":
        raise LpError("lp needs the 'cryptography' package (LP_NO_AUTO_DEPS=1 is set). Install it with:\n  " + _manual())
    sys.stderr.write("lp: installing the 'cryptography' library for this Python (one time, into %s)...\n" % lib_dir())
    if not install():
        raise LpError("could not install the 'cryptography' library. Install it with:\n  " + _manual())
    _forget()
    activate()
    v = version()
    if not (v and v >= MIN):
        raise LpError("the 'cryptography' library is still missing or too old after installing it. Try:\n  " + _manual())
    _ok = True


def describe():
    """'cryptography 46.0.3 (OpenSSL 3.x ...)' for doctor / --version output."""
    try:
        ensure()
        import cryptography
        from cryptography.hazmat.backends.openssl.backend import backend
        return "cryptography %s (%s)" % (cryptography.__version__, backend.openssl_version_text())
    except Exception as e:
        return "missing (%s)" % e


if __name__ == "__main__":
    try:
        ensure()
    except Exception as e:
        sys.stderr.write("lp: %s\n" % e)
        sys.exit(1)
    print(describe())
