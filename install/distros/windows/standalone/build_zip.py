#!/usr/bin/env python3
"""Build the standalone Windows zip for winget: lpc-<version>-windows-x64.zip (stdlib only; pip only to fetch deps).

Prototype for the winget decision (see ../DECISION-winget.md). No Python needed on the user's machine:

  lpc.exe            distlib's console launcher (the same t64.exe pip uses for every console script) + shebang
                     '#!<launcher_dir>\\python\\python.exe' + a zip with __main__.py that calls lp.lpc.main:entry
  python\\            the python.org embeddable CPython (pinned version + sha256), python312._pth points at ..\\lib
  lib\\               the logicpacks wheel and its Windows wheels (cryptography, cffi, pycparser), unpacked
  build-info.json    what went in (versions, sha256 of every input)

  build_zip.py --wheel dist/logicpacks-1.1.0-py3-none-any.whl [--out DIR] [--json]
  build_zip.py --version 1.1.0                         (wheel from PyPI, sha256 from PyPI's JSON)
  build_zip.py ... --winget-url https://github.com/Tech-Realm/logicpacks-cli/releases/download/v1.1.0/lpc-1.1.0-windows-x64.zip
                                                       (also fills the winget manifests with the zip's sha256)

Inputs are downloaded once into --cache (default $LPC_WINBUILD_CACHE or ~/.cache/lpc-winbuild) and checked against
the pins below; --embed/--launcher-wheel/--deps-dir use local copies instead (still pin-checked unless
--no-pin-check). The zip is reproducible: sorted entries, fixed timestamps, so the same inputs give the same sha256.
Exit codes: 0 ok, 1 runtime error (I/O, network, pip), 2 bad input.
"""
import argparse
import configparser
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
WINGET = os.path.join(os.path.dirname(HERE), "winget")

PY_VERSION = "3.12.10"  # last 3.12 with python.org binaries; the installers use a uv-managed 3.12 too
PY_TAG = "cp312"
EMBED = {
    "x64": ("https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip",
            "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"),
}
DISTLIB = ("https://files.pythonhosted.org/packages/1d/d5/c1a09b870fda9602ec8fd697dbf9db64c326221326739df18e40dc3c8e25/"
           "distlib-0.4.5-py2.py3-none-any.whl",
           "5ecb9de421959c555a9c322614685c4584c5875030047663ae54042ffca80a61")
LAUNCHER = {"x64": "distlib/t64.exe"}
PLATFORM = {"x64": "win_amd64"}
SHEBANG = b"#!<launcher_dir>\\python\\python.exe\n"
ENTRY = ("lp.lpc.main", "entry")
PTH = "python312._pth"
PTH_TEXT = "python312.zip\r\n.\r\n..\\lib\r\n"
ZIP_DATE = (2020, 1, 1, 0, 0, 0)
MAX_ZIP_MB = 60
RE_SHA256 = re.compile(r"^[0-9a-f]{64}$")
RE_WHEEL = re.compile(r"^(?P<name>[A-Za-z0-9_.]+)-(?P<ver>[^-]+)(-\d[^-]*)?-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+)\.whl$")

MAIN_PY = """# -*- coding: utf-8 -*-
# lpc standalone (winget zip): the embedded Python in .\\python runs this; logicpacks lives in .\\lib.
import os
import re
import sys
os.environ.setdefault("LPC_INSTALL_KIND", "winget-standalone")
from {mod} import {fn}
if __name__ == "__main__":
    sys.argv[0] = re.sub(r"(-script\\.pyw|\\.exe)?$", "", sys.argv[0])
    sys.exit({fn}())
""".format(mod=ENTRY[0], fn=ENTRY[1])


class BuildError(ValueError):
    """Bad input (exit 2)."""


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_pin(path, want, what):
    got = sha256_file(path)
    if want and got != want:
        raise BuildError("%s sha256 is %s, pinned %s: %s" % (what, got, want, path))
    return got


def fetch(url, sha, cache, timeout=120):
    """Download url into cache (once) and check its sha256; return the path."""
    if not url.startswith("https://"):
        raise BuildError("refusing a non-https download: %s" % url)
    os.makedirs(cache, exist_ok=True)
    dest = os.path.join(cache, url.rsplit("/", 1)[-1].split("#")[0])
    if os.path.isfile(dest) and (not sha or sha256_file(dest) == sha):
        return dest
    tmp = dest + ".part"
    with urllib.request.urlopen(url, timeout=timeout) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    try:
        _check_pin(tmp, sha, url)
    except BuildError:
        os.remove(tmp)
        raise
    os.replace(tmp, dest)
    return dest


def pypi_wheel(version, cache, timeout=60):
    """logicpacks <version>'s py3-none-any wheel from PyPI, sha256 checked against PyPI's JSON."""
    if not re.match(r"^\d+(\.\d+){1,3}([.-]?[A-Za-z0-9]+)*$", version or ""):
        raise BuildError("version must look like 1.1.0: %r" % version)
    try:
        with urllib.request.urlopen("https://pypi.org/pypi/logicpacks/%s/json" % version, timeout=timeout) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise BuildError("logicpacks %s is not on PyPI (build from a local wheel with --wheel)" % version)
        raise
    for u in d.get("urls", []):
        if u.get("filename") == "logicpacks-%s-py3-none-any.whl" % version:
            return fetch(u["url"], u["digests"]["sha256"], cache, timeout)
    raise BuildError("PyPI has no py3-none-any wheel for logicpacks %s" % version)


def launcher_exe(distlib_wheel, arch="x64"):
    with zipfile.ZipFile(distlib_wheel) as z:
        try:
            return z.read(LAUNCHER[arch])
        except KeyError:
            raise BuildError("%s has no %s" % (distlib_wheel, LAUNCHER[arch]))


def make_exe(launcher, main_py=MAIN_PY):
    """The console launcher + shebang + a zip holding __main__.py (the layout pip/distlib write for lpc.exe)."""
    if launcher[:2] != b"MZ":
        raise BuildError("launcher is not a Windows executable")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        info = zipfile.ZipInfo("__main__.py", ZIP_DATE)
        info.external_attr = 0o644 << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(info, main_py.encode("utf-8"))
    return launcher + SHEBANG + buf.getvalue()


def wheel_info(path):
    """(name, version, tags, requires) of a wheel file."""
    m = RE_WHEEL.match(os.path.basename(path))
    if not m:
        raise BuildError("not a wheel file name: %s" % os.path.basename(path))
    with zipfile.ZipFile(path) as z:
        metas = [n for n in z.namelist() if n.count("/") == 1 and n.endswith(".dist-info/METADATA")]
        if not metas:
            raise BuildError("%s has no .dist-info/METADATA" % path)
        meta = z.read(metas[0]).decode("utf-8", "replace")
    head = meta.split("\n\n", 1)[0]
    requires = [ln.split(":", 1)[1].strip() for ln in head.splitlines() if ln.startswith("Requires-Dist:")]
    requires = [r for r in requires if "extra ==" not in r.replace('"', "'").replace("extra==", "extra ==")]
    return m.group("name"), m.group("ver"), (m.group("py"), m.group("abi"), m.group("plat")), requires


def wheel_fits(path, arch="x64"):
    """Can this wheel run on the embedded CPython 3.12 for arch?"""
    _, _, (py, abi, plat), _ = wheel_info(path)
    plats = set(plat.split("."))
    if plats & {"any", PLATFORM[arch]}:
        pys = set(py.split("."))
        abis = set(abi.split("."))
        if "any" in plats:
            return bool(pys & {"py3", "py2.py3", PY_TAG}) or any(p.startswith("py3") for p in pys)
        if abis & {PY_TAG, "none"} and pys & {PY_TAG, "py3"}:
            return True
        if "abi3" in abis:  # cpXY-abi3 runs on any CPython >= XY
            return any(p.startswith("cp3") and int(p[3:] or 0) <= int(PY_TAG[3:]) for p in pys)
    return False


def console_scripts(path):
    with zipfile.ZipFile(path) as z:
        eps = [n for n in z.namelist() if n.count("/") == 1 and n.endswith(".dist-info/entry_points.txt")]
        if not eps:
            return {}
        cp = configparser.ConfigParser(interpolation=None)
        cp.optionxform = str
        cp.read_string(z.read(eps[0]).decode("utf-8"))
    return dict(cp["console_scripts"]) if cp.has_section("console_scripts") else {}


def unpack_wheel(path, files):
    """Add a wheel's importable files to files{'lib/<path>': bytes}. Only purelib/platlib; no scripts/headers/data."""
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            parts = name.split("/")
            # orig_filename: on Windows zipfile turns a backslash in the stored name into "/" in .filename
            if name.startswith("/") or "\\" in name or "\\" in info.orig_filename or ":" in parts[0] or any(p in ("", ".", "..") for p in parts):
                raise BuildError("%s: unsafe path in wheel: %r" % (os.path.basename(path), name))
            if parts[0].endswith(".data"):
                if len(parts) > 2 and parts[1] in ("purelib", "platlib"):
                    parts = parts[2:]
                else:
                    continue
            if parts[0].endswith(".dist-info") and parts[-1] == "RECORD":
                continue  # paths in RECORD do not match this layout; nothing reads it at run time
            key = "lib/" + "/".join(parts)
            if key in files:
                raise BuildError("two wheels ship %s" % key)
            files[key] = z.read(info)


def pip_download(requires, dest, arch="x64"):
    """Windows wheels for requires (pip download, binary only, for CPython 3.12 on arch)."""
    if not requires:
        return []
    os.makedirs(dest, exist_ok=True)
    cmd = [sys.executable, "-m", "pip", "download", "--disable-pip-version-check", "--quiet", "--only-binary=:all:",
           "--platform", PLATFORM[arch], "--python-version", PY_TAG[2] + "." + PY_TAG[3:], "--implementation", "cp",
           "--abi", PY_TAG, "--abi", "abi3", "--abi", "none", "-d", dest] + list(requires)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("pip download failed (exit %d): %s" % (r.returncode, (r.stderr or r.stdout).strip()[-600:]))
    return sorted(os.path.join(dest, f) for f in os.listdir(dest) if f.endswith(".whl"))


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


TARGET_ENV = {"python_version": "3.12", "python_full_version": PY_VERSION, "sys_platform": "win32",
              "platform_system": "Windows", "os_name": "nt", "implementation_name": "cpython",
              "platform_python_implementation": "CPython", "implementation_version": PY_VERSION,
              "platform_machine": "AMD64", "platform_release": "10", "platform_version": "10.0", "extra": ""}


def _marker_ok(req):
    """Does a Requires-Dist line apply on the embedded CPython for Windows? (extras never apply)"""
    if ";" not in req:
        return True
    try:
        from packaging.markers import Marker
    except ImportError:
        try:
            from pip._vendor.packaging.markers import Marker
        except ImportError:
            raise RuntimeError("need the packaging module (or pip) to read dependency markers")
    return Marker(req.split(";", 1)[1].strip()).evaluate(dict(TARGET_ENV))


def _req_name(req):
    return re.split(r"[\s;<>=!~\[(]", req, maxsplit=1)[0]


def _deps_for(wheel_requires, dep_wheels):
    """Keep only wheels that are needed (the named requirements and, transitively, theirs) on Windows/CPython 3.12."""
    by = {}
    for p in dep_wheels:
        by.setdefault(_norm(wheel_info(p)[0]), p)
    want, seen = [], set()
    todo = [_req_name(r) for r in wheel_requires if _marker_ok(r)]
    while todo:
        n = _norm(todo.pop(0))
        if n in seen:
            continue
        seen.add(n)
        if n not in by:
            raise BuildError("no Windows wheel for the requirement %s (give --deps-dir with it, or let pip fetch)" % n)
        want.append(by[n])
        todo += [_req_name(r) for r in wheel_info(by[n])[3] if _marker_ok(r)]
    return want


def build(wheel, embed_zip, launcher, dep_wheels, out_dir, arch="x64", inputs=None):
    """Write lpc-<version>-windows-<arch>.zip into out_dir; return its info dict. Raises BuildError on bad input."""
    name, version, _, requires = wheel_info(wheel)
    if _norm(name) != "logicpacks":
        raise BuildError("the wheel is %s, not logicpacks" % name)
    scripts = console_scripts(wheel)
    if scripts.get("lpc", "").replace(" ", "") != "%s:%s" % ENTRY:
        raise BuildError("logicpacks %s's wheel has no lpc = %s:%s console script (found %s)"
                         % (version, ENTRY[0], ENTRY[1], scripts.get("lpc")))
    deps = _deps_for(requires, dep_wheels)
    for d in deps:
        if not wheel_fits(d, arch):
            raise BuildError("%s does not run on CPython %s %s" % (os.path.basename(d), PY_VERSION, PLATFORM[arch]))
    files = {}
    with zipfile.ZipFile(embed_zip) as z:
        names = z.namelist()
        if "python.exe" not in names or PTH not in names:
            raise BuildError("%s is not a CPython 3.12 embeddable zip (needs python.exe and %s)" % (embed_zip, PTH))
        for n in names:
            if not n.endswith("/"):
                files["python/" + n] = z.read(n)
    files["python/" + PTH] = PTH_TEXT.encode("ascii")
    unpack_wheel(wheel, files)
    for d in deps:
        unpack_wheel(d, files)
    if "lib/lp/lpc/main.py" not in files:
        raise BuildError("lp/lpc/main.py missing from the unpacked wheel")
    files["lpc.exe"] = make_exe(launcher)
    info = {
        "name": "lpc", "version": version, "arch": arch, "entry": "%s:%s" % ENTRY,
        "python": {"version": PY_VERSION, "embed": os.path.basename(embed_zip), "sha256": sha256_file(embed_zip)},
        "launcher": {"source": (inputs or {}).get("launcher", "distlib " + LAUNCHER[arch]),
                     "sha256": sha256_bytes(launcher)},
        "wheel": {"file": os.path.basename(wheel), "sha256": sha256_file(wheel)},
        "deps": [{"file": os.path.basename(d), "sha256": sha256_file(d)} for d in deps],
        "layout": {"exe": "lpc.exe", "python": "python\\python.exe", "lib": "lib", "pth": "python\\" + PTH},
    }
    files["build-info.json"] = (json.dumps(info, indent=2, sort_keys=True) + "\n").encode("utf-8")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "lpc-%s-windows-%s.zip" % (version, arch))
    tmp = path + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for key in sorted(files):
            zi = zipfile.ZipInfo(key, ZIP_DATE)
            zi.external_attr = (0o755 if key.endswith((".exe", ".dll", ".pyd")) else 0o644) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, files[key], compresslevel=9)
    os.replace(tmp, path)
    size = os.path.getsize(path)
    if size > MAX_ZIP_MB << 20:
        raise BuildError("zip is %.1f MB, budget %d MB" % (size / 1048576.0, MAX_ZIP_MB))
    return dict(info, path=path, sha256=sha256_file(path), bytes=size, files=len(files))


class _Parser(argparse.ArgumentParser):
    json_out = False

    def error(self, message):
        if self.json_out:
            print(json.dumps({"ok": False, "error": message, "errors": [message]}, indent=2))
            sys.exit(2)
        super().error(message)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    ap = _Parser(description="Build the standalone lpc.exe zip for winget (embedded CPython + logicpacks).")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--wheel", help="local logicpacks wheel (e.g. dist/logicpacks-1.1.0-py3-none-any.whl)")
    src.add_argument("--version", help="take logicpacks <version>'s wheel from PyPI")
    ap.add_argument("--arch", default="x64", choices=sorted(EMBED))
    ap.add_argument("--out", default=os.path.join(HERE, "out"), help="output folder (default ./out)")
    ap.add_argument("--cache", default=os.environ.get("LPC_WINBUILD_CACHE")
                    or os.path.join(os.path.expanduser("~"), ".cache", "lpc-winbuild"))
    ap.add_argument("--embed", help="local python-%s-embed zip (default: download, pinned)" % PY_VERSION)
    ap.add_argument("--launcher-wheel", help="local distlib wheel with the t64.exe launcher (default: download, pinned)")
    ap.add_argument("--deps-dir", help="folder with the Windows dependency wheels (default: pip download)")
    ap.add_argument("--no-pin-check", action="store_true", help="accept --embed/--launcher-wheel that differ from the pins")
    ap.add_argument("--winget-url", help="https URL the zip will be served from: also fill the winget manifests")
    ap.add_argument("--winget-out", help="winget manifests output root (default: fill_manifests.py's ./out)")
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    ap.json_out = "--json" in argv
    a = ap.parse_args(argv)

    def done(code, **kw):
        kw["ok"] = code == 0
        kw.setdefault("errors", [kw["error"]] if kw.get("error") else [])
        kw.setdefault("error", "; ".join(kw["errors"]) if kw["errors"] else None)
        if a.json:
            print(json.dumps(kw, indent=2))
        elif code == 0:
            print("%s  sha256 %s  (%.1f MB)" % (kw["path"], kw["sha256"], kw["bytes"] / 1048576.0))
            if kw.get("winget"):
                print("winget manifests: %s" % kw["winget"])
        else:
            print("error: " + (kw.get("error") or "failed"), file=sys.stderr)
        return code

    try:
        if not (a.wheel or a.version):
            return done(2, error="need --wheel FILE or --version V")
        url, pin = EMBED[a.arch]
        if a.embed:
            _check_pin(a.embed, None if a.no_pin_check else pin, "--embed")
            embed = a.embed
        else:
            embed = fetch(url, pin, a.cache)
        if a.launcher_wheel:
            _check_pin(a.launcher_wheel, None if a.no_pin_check else DISTLIB[1], "--launcher-wheel")
            lw = a.launcher_wheel
        else:
            lw = fetch(DISTLIB[0], DISTLIB[1], a.cache)
        wheel = a.wheel or pypi_wheel(a.version, a.cache)
        if not os.path.isfile(wheel):
            return done(2, error="no such wheel: %s" % wheel)
        requires = wheel_info(wheel)[3]
        if a.deps_dir:
            deps = sorted(os.path.join(a.deps_dir, f) for f in os.listdir(a.deps_dir) if f.endswith(".whl"))
        else:
            tmpd = tempfile.mkdtemp(prefix="deps-", dir=_mkd(a.cache))
            try:
                deps = pip_download(requires, tmpd, a.arch)
                keep = os.path.join(a.cache, "deps-" + a.arch)
                os.makedirs(keep, exist_ok=True)
                moved = []
                for d in deps:
                    tgt = os.path.join(keep, os.path.basename(d))
                    os.replace(d, tgt)
                    moved.append(tgt)
                deps = moved
            finally:
                shutil.rmtree(tmpd, ignore_errors=True)
        res = build(wheel, embed, launcher_exe(lw, a.arch), deps, a.out, a.arch,
                    inputs={"launcher": os.path.basename(lw) + ":" + LAUNCHER[a.arch]})
        if a.winget_url:
            sys.path.insert(0, WINGET)
            import fill_manifests as fm
            try:
                res["winget"] = fm.fill(res["version"], a.winget_url, res["sha256"], a.winget_out, "lpc.exe", a.arch)
            except fm.ManifestError as e:
                return done(2, error="winget manifests: %s" % e)
        return done(0, **res)
    except BuildError as e:
        return done(2, error=str(e))
    except (zipfile.BadZipFile,) as e:
        return done(2, error="bad zip: %s" % e)
    except (OSError, RuntimeError, ValueError, KeyError) as e:
        return done(1, error="%s: %s" % (type(e).__name__, e))


def _mkd(p):
    os.makedirs(p, exist_ok=True)
    return p


if __name__ == "__main__":
    sys.exit(main())
