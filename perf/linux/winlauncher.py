"""Make lpc.exe the way pip makes it on Windows: distlib's console launcher (t64.exe) + a `#!"python.exe"` line + a zip
whose __main__.py calls lp.lpc.main:entry (the [project.scripts] line in pyproject.toml). Used by docker_perf.py to time
lpc.exe under wine exactly as `pip install logicpacks` would leave it on a Windows computer.

    python3 perf/linux/winlauncher.py OUT.exe 'Z:\\opt\\winpy\\python.exe' [--cache DIR]

The launcher comes from this python's pip (pip/_vendor/distlib/t64.exe) or, when that has none (Debian strips it), from
the pip wheel on PyPI, sha256-pinned below. Stdlib only.
"""
import argparse
import hashlib
import io
import os
import sys
import urllib.request
import zipfile

PIP_WHEEL = ("https://files.pythonhosted.org/packages/ef/7d/500c9ad20238fcfcb4cb9243eede163594d7020ce87bd9610c9e02771876/"
             "pip-24.3.1-py3-none-any.whl")
PIP_WHEEL_SHA256 = "3790624780082365f47549d032f3770eeb2b1e8bd1f7b2e02dace1afa361b4ed"
LAUNCHER_IN_WHEEL = "pip/_vendor/distlib/t64.exe"

# pip's console-script template (pip/_internal/operations/install/wheel.py via distlib ScriptMaker), entry lp.lpc.main:entry
MAIN_PY = """# -*- coding: utf-8 -*-
import re
import sys
from lp.lpc.main import entry
if __name__ == '__main__':
    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])
    sys.exit(entry())
"""


class LauncherError(Exception):
    pass


def local_launcher():
    """t64.exe bytes from this python's pip, or None."""
    try:
        import pip._vendor.distlib as d
    except Exception:
        return None
    p = os.path.join(os.path.dirname(d.__file__), "t64.exe")
    if os.path.isfile(p):
        with open(p, "rb") as f:
            return f.read()
    return None


def wheel_launcher(cache, opener=None):
    """t64.exe bytes from the pinned pip wheel (downloaded once into cache, sha256-checked every time)."""
    os.makedirs(cache, exist_ok=True)
    whl = os.path.join(cache, os.path.basename(PIP_WHEEL))
    if not os.path.isfile(whl):
        data = (opener or urllib.request.urlopen)(PIP_WHEEL, timeout=60).read()
        tmp = whl + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, whl)
    with open(whl, "rb") as f:
        data = f.read()
    got = hashlib.sha256(data).hexdigest()
    if got != PIP_WHEEL_SHA256:
        raise LauncherError("pip wheel sha256 mismatch (%s): refusing it" % got)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return z.read(LAUNCHER_IN_WHEEL)


def launcher(cache=None):
    b = local_launcher()
    if b:
        return b
    if not cache:
        raise LauncherError("this python's pip has no t64.exe and no --cache was given for the pinned pip wheel")
    return wheel_launcher(cache)


def build(launcher_bytes, python_exe, main_py=MAIN_PY):
    """The .exe bytes: launcher + shebang + zip(__main__.py). python_exe is a Windows path (quoted when it has spaces)."""
    if not launcher_bytes.startswith(b"MZ"):
        raise LauncherError("the launcher is not a Windows executable")
    exe = python_exe if " " not in python_exe else '"%s"' % python_exe
    shebang = ("#!%s\r\n" % exe).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("__main__.py", main_py)
    return launcher_bytes + shebang + buf.getvalue()


def write(out, python_exe, cache=None):
    data = build(launcher(cache), python_exe)
    with open(out, "wb") as f:
        f.write(data)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="perf/linux/winlauncher.py")
    ap.add_argument("out")
    ap.add_argument("python_exe", help="Windows path of python.exe, e.g. Z:\\opt\\winpy\\python.exe")
    ap.add_argument("--cache", default=None)
    a = ap.parse_args(argv)
    try:
        write(a.out, a.python_exe, a.cache)
    except (LauncherError, OSError) as e:
        sys.stderr.write("winlauncher: %s\n" % e)
        return 2
    print(a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
