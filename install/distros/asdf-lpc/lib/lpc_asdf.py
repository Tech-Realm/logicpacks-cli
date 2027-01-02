"""asdf / mise plugin core for lpc (the `logicpacks` package on PyPI). Called by the bin/ scripts; standard library only.

    python3 lpc_asdf.py list-all         versions with lpc (>= 1.1.0), oldest first, space separated (asdf contract)
    python3 lpc_asdf.py latest-stable [QUERY]  newest version without a pre-release / dev tag; QUERY (asdf latest lpc 1.1,
                                         asdf install lpc latest:1.1) keeps only versions in that series: 1.1 -> 1.1.x
    python3 lpc_asdf.py download         fetch the wheel for $ASDF_INSTALL_VERSION into $ASDF_DOWNLOAD_PATH, sha256-checked
    python3 lpc_asdf.py install          make an isolated venv in $ASDF_INSTALL_PATH and install that wheel into it

Settings (environment):
    ASDF_LPC_PYPI_URL    index JSON base (default https://pypi.org/pypi): reads <base>/logicpacks/json
    ASDF_LPC_WHEEL       a local .whl to install instead of downloading; its dependencies (cryptography, ...) still come
                         from the index, so a fully offline install also needs ASDF_LPC_PIP_ARGS="--no-index --find-links DIR"
    ASDF_LPC_PYTHON      the Python for the venv (default: python3 / python, must be >= 3.9)
    ASDF_LPC_USE_UV      1 = use uv, 0 = never; default: uv when it is on PATH, else python -m venv + pip
    ASDF_LPC_PIP_ARGS    extra pip / uv pip install args, e.g. "--no-index --find-links /wheels" for offline installs

Exit codes: 0 ok, 1 error (message on stderr), 2 bad input (unknown version, bad wheel), 3 index / network unreachable.
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

PACKAGE = "logicpacks"
FIRST_LPC = (1, 1)  # 1.1.0, the first logicpacks release with the lpc command (release tuples drop trailing zeros)
COMMANDS = ("lpc", "logicpacks")
DEFAULT_INDEX = "https://pypi.org/pypi"
SOURCE_GIT = "https://github.com/Tech-Realm/logicpacks-cli"
PY_MIN = (3, 9)
TIMEOUT = 30

_VER = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-_.]?(a|b|rc|alpha|beta|c|pre|preview)[-_.]?(\d*))?"
                  r"(?:[-_.]?(post|rev|r)[-_.]?(\d*)|-(\d+))?(?:[-_.]?(dev)[-_.]?(\d*))?(?:\+[a-z0-9.]+)?$", re.I)
_PRE = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2, "c": 2, "pre": 2, "preview": 2}


class Fail(Exception):
    def __init__(self, msg, code=1):
        Exception.__init__(self, msg)
        self.code = code


def parse_version(v):
    """PEP 440 sort key (no `packaging` needed) or None when v is not a version."""
    m = _VER.match(v.strip())
    if not m:
        return None
    rel = tuple(int(x) for x in m.group(1).split("."))
    while len(rel) > 1 and rel[-1] == 0:
        rel = rel[:-1]
    pre_l, pre_n, post_l, post_n, post_alt, dev_l, dev_n = m.group(2, 3, 4, 5, 6, 7, 8)
    if pre_l:
        pre = (_PRE[pre_l.lower()], int(pre_n or 0))
    elif dev_l and not (post_l or post_alt):
        pre = (-1, 0)  # 1.0.dev1 sorts before 1.0a1
    else:
        pre = (9, 0)
    post = int(post_n or 0) + 1 if post_l else (int(post_alt) + 1 if post_alt else 0)
    dev = int(dev_n or 0) if dev_l else float("inf")
    return (rel, pre, post, dev)


def is_stable(v):
    k = parse_version(v)
    return bool(k) and k[1] == (9, 0) and k[3] == float("inf")


def index_url():
    return os.environ.get("ASDF_LPC_PYPI_URL", "").strip().rstrip("/") or DEFAULT_INDEX


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "asdf-lpc", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise Fail("%s answered HTTP %s" % (url, e.code), 3)
    except (urllib.error.URLError, OSError) as e:
        raise Fail("cannot reach %s (%s); offline? set ASDF_LPC_WHEEL to a local wheel" % (url, getattr(e, "reason", e)), 3)


def project_json():
    url = "%s/%s/json" % (index_url(), PACKAGE)
    try:
        data = json.loads(fetch(url).decode("utf-8"))
    except ValueError:
        raise Fail("%s did not answer JSON" % url, 3)
    if not isinstance(data, dict) or not isinstance(data.get("releases"), dict):
        raise Fail("%s has no releases list" % url, 3)
    return data


def lpc_versions(data):
    """Versions that have lpc and at least one file that is not yanked, oldest first."""
    out = []
    for v, files in data["releases"].items():
        k = parse_version(v)
        if not k or k[0] < FIRST_LPC:
            continue
        if not any(isinstance(f, dict) and not f.get("yanked") for f in files or []):
            continue
        out.append((k, v))
    return [v for _, v in sorted(out)]


def list_all():
    vs = lpc_versions(project_json())
    if not vs:
        raise Fail("no %s release with lpc found at %s" % (PACKAGE, index_url()))
    print(" ".join(vs))


def in_series(v, query):
    """asdf / mise latest QUERY: 1.1 matches 1.1, 1.1.0, 1.1.7 but not 1.10.0; an empty query or "latest" matches all."""
    q = (query or "").strip().lstrip("v").rstrip(".")
    if q in ("", "latest"):
        return True
    v = v.strip().lstrip("v")
    return v == q or v.startswith(q + ".")


def latest_stable(query=""):
    vs = [v for v in lpc_versions(project_json()) if is_stable(v)]
    if not vs:
        raise Fail("no stable %s release with lpc found at %s" % (PACKAGE, index_url()))
    want = [v for v in vs if in_series(v, query)]
    if not want:
        raise Fail("no stable %s release with lpc matches %r (asdf list all lpc shows the versions)" % (PACKAGE, query), 2)
    print(want[-1])


def wheel_version(name):
    """logicpacks-1.1.0-py3-none-any.whl -> 1.1.0 (None when the name is not a logicpacks wheel)."""
    parts = os.path.basename(name).split("-")
    if len(parts) < 5 or not name.endswith(".whl") or parts[0].lower().replace("_", "-") != PACKAGE:
        return None
    return parts[1]


def same_version(a, b):
    ka, kb = parse_version(a), parse_version(b)
    return ka is not None and ka == kb


def pick_file(files):
    """The pure-Python wheel, else the sdist."""
    ok = [f for f in files or [] if isinstance(f, dict) and not f.get("yanked") and f.get("url") and f.get("filename")]
    for f in ok:
        if f["filename"].endswith("-py3-none-any.whl") or f["filename"].endswith("-py2.py3-none-any.whl"):
            return f
    for f in ok:
        if f.get("packagetype") == "sdist" or f["filename"].endswith(".tar.gz"):
            return f
    return None


def _env(name):
    v = os.environ.get(name, "").strip()
    if not v:
        raise Fail("%s is not set (run this through asdf or mise)" % name, 2)
    return v


def _safe_name(name):
    base = os.path.basename(name)
    if base != name or not re.match(r"^[A-Za-z0-9._+-]+$", base) or base in (".", ".."):
        raise Fail("refusing file name %r from the index" % name, 2)
    return base


def download(dest=None, version=None):
    """Put the release file for version into dest; returns its path."""
    version = version or _env("ASDF_INSTALL_VERSION")
    dest = dest or _env("ASDF_DOWNLOAD_PATH")
    if os.environ.get("ASDF_INSTALL_TYPE", "version") == "ref":
        return None  # a git ref installs straight from the source repo in install
    os.makedirs(dest, exist_ok=True)
    local = os.environ.get("ASDF_LPC_WHEEL", "").strip()
    if local:
        if not os.path.isfile(local):
            raise Fail("ASDF_LPC_WHEEL %s is not a file" % local, 2)
        wv = wheel_version(local)
        if not wv:
            raise Fail("ASDF_LPC_WHEEL %s is not a %s wheel" % (local, PACKAGE), 2)
        if not same_version(wv, version):
            raise Fail("ASDF_LPC_WHEEL is %s %s, but version %s was asked for" % (PACKAGE, wv, version), 2)
        out = os.path.join(dest, os.path.basename(local))
        shutil.copyfile(local, out)
        return out
    data = project_json()
    files = None
    for v, fs in data["releases"].items():
        if same_version(v, version):
            files = fs
            break
    if files is None:
        raise Fail("%s %s is not on %s (asdf list all lpc shows the versions)" % (PACKAGE, version, index_url()), 2)
    k = parse_version(version)
    if k and k[0] < FIRST_LPC:
        raise Fail("%s %s has no lpc command; lpc starts at 1.1.0" % (PACKAGE, version), 2)
    f = pick_file(files)
    if not f:
        raise Fail("%s %s has no wheel or sdist to install" % (PACKAGE, version), 2)
    name = _safe_name(f["filename"])
    want = (f.get("digests") or {}).get("sha256", "").lower()
    if not re.match(r"^[0-9a-f]{64}$", want):
        raise Fail("the index gives no sha256 for %s; not installing it unchecked" % name, 2)
    body = fetch(f["url"])
    got = hashlib.sha256(body).hexdigest()
    if got != want:
        raise Fail("sha256 mismatch for %s (index %s, downloaded %s); nothing installed" % (name, want, got), 2)
    out = os.path.join(dest, name)
    tmp = out + ".part"
    with open(tmp, "wb") as fh:
        fh.write(body)
    os.replace(tmp, out)
    return out


def find_python():
    chosen = os.environ.get("ASDF_LPC_PYTHON", "").strip()
    cands = ([chosen] if chosen else []) + ["python3", "python"]
    for c in cands:
        exe = shutil.which(c) or (c if os.path.isfile(c) else None)
        if not exe:
            if chosen and c == chosen:  # an explicit choice that is not there is an error, not a silent fallback
                raise Fail("ASDF_LPC_PYTHON %s is not an installed Python (not found)" % c, 2)
            continue
        try:
            r = subprocess.run([exe, "-c", "import sys; print('%d %d' % sys.version_info[:2])"],
                               capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        try:
            ver = tuple(int(x) for x in r.stdout.split())
        except ValueError:
            continue
        if r.returncode == 0 and ver >= PY_MIN:
            return exe
        if chosen and c == chosen:
            raise Fail("ASDF_LPC_PYTHON %s is Python %s; lpc needs >= %d.%d" % (c, ".".join(map(str, ver)), *PY_MIN), 2)
    raise Fail("no Python >= %d.%d found (set ASDF_LPC_PYTHON)" % PY_MIN, 2)


def use_uv():
    flag = os.environ.get("ASDF_LPC_USE_UV", "").strip()
    if flag == "0":
        return None
    uv = shutil.which("uv")
    if flag == "1" and not uv:
        raise Fail("ASDF_LPC_USE_UV=1 but uv is not on PATH", 2)
    return uv


_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")


def redact(text):
    """https://user:token@mirror/simple -> https://***@mirror/simple (pip args may carry a private index login)."""  # trufflehog:ignore (made-up credentials in a redaction case)
    return _USERINFO.sub(r"\1***@", text)


def _run(cmd, what):
    r = subprocess.run(cmd, stdout=sys.stderr, stderr=sys.stderr)
    if r.returncode != 0:
        raise Fail("%s failed (exit %d): %s" % (what, r.returncode, redact(" ".join(shlex.quote(c) for c in cmd))))


def _release_file(dl):
    if not dl or not os.path.isdir(dl):
        return None
    names = sorted(n for n in os.listdir(dl) if n.endswith((".whl", ".tar.gz")) and not n.endswith(".part"))
    whl = [n for n in names if n.endswith(".whl")]
    pick = (whl or names or [None])[0]
    return os.path.join(dl, pick) if pick else None


def install():
    itype = os.environ.get("ASDF_INSTALL_TYPE", "version")
    version = _env("ASDF_INSTALL_VERSION")
    prefix = _env("ASDF_INSTALL_PATH")
    tmpdl = None
    if itype == "ref":
        target = "git+%s@%s" % (SOURCE_GIT, version)
    else:
        target = _release_file(os.environ.get("ASDF_DOWNLOAD_PATH", "").strip())
        if not target:  # asdf < 0.8 has no download step
            tmpdl = tempfile.mkdtemp(prefix="asdf-lpc-")
            target = download(dest=tmpdl, version=version)
    try:
        _install_into(prefix, target, version if itype != "ref" else None)
    except BaseException:
        for sub in ("venv", "bin"):  # only what this plugin made: no half installs
            shutil.rmtree(os.path.join(prefix, sub), ignore_errors=True)
        raise
    finally:
        if tmpdl:
            shutil.rmtree(tmpdl, ignore_errors=True)
    print("lpc %s installed in %s" % (version, prefix), file=sys.stderr)


def _install_into(prefix, target, version):
    venv = os.path.join(prefix, "venv")
    bindir = os.path.join(prefix, "bin")
    py = find_python()
    extra = shlex.split(os.environ.get("ASDF_LPC_PIP_ARGS", ""))
    uv = use_uv()
    if uv:
        _run([uv, "venv", "--quiet", "--python", py, venv], "uv venv")
        _run([uv, "pip", "install", "--quiet", "--python", os.path.join(venv, "bin", "python")] + extra + [target], "uv pip install")
    else:
        _run([py, "-m", "venv", venv], "python -m venv")
        _run([os.path.join(venv, "bin", "python"), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
              "--no-input"] + extra + [target], "pip install")
    os.makedirs(bindir, exist_ok=True)
    vpy = os.path.join(venv, "bin", "python")
    for c in COMMANDS:
        src = os.path.join(venv, "bin", c)
        if not os.path.exists(src):
            hint = " (is lp/lpc in that git ref?)" if not version else ""
            raise Fail("the install has no %s command (%s)%s" % (c, src, hint))
        write_wrapper(os.path.join(bindir, c), vpy, src)
    if version:  # the installed package must be the version asked for
        r = subprocess.run([os.path.join(venv, "bin", "python"), "-I", "-c",
                            "import importlib.metadata as m; print(m.version('%s'))" % PACKAGE],
                           capture_output=True, text=True)
        got = r.stdout.strip()
        if r.returncode != 0 or not same_version(got, version):
            raise Fail("installed %s is %r, not %s" % (PACKAGE, got or r.stderr.strip()[-200:], version))
    write_marker(vpy)


def write_wrapper(path, vpy, script):
    """bin/lpc: runs the venv's console script under `python -I`, so the caller's PYTHONPATH, PYTHONHOME and user
    site-packages cannot shadow lpc. Isolation lives in the command itself, not in exec-env: mise applies exec-env
    variables to the whole environment, which would leak into every other Python the user runs."""
    body = "#!/bin/sh\n# asdf-lpc: lpc from its own venv, isolated from the caller's Python settings\nexec %s -I %s \"$@\"\n" % (
        shlex.quote(vpy), shlex.quote(script))
    if os.path.lexists(path):
        os.remove(path)
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, 0o755)


UPGRADE = "asdf install lpc latest (mise: mise upgrade lpc), then point .tool-versions / mise.toml at it"
DISTRO_MARKER = "logicpacks-distro.json"  # lp/selfupdate.py reads it next to lp/: {"manager", "upgrade"}


def write_marker(vpy):
    """Tell lp's update notice that asdf / mise owns this install, so it does not advise pipx / pip."""
    r = subprocess.run([vpy, "-I", "-c", "import os, lp; print(os.path.dirname(os.path.dirname(os.path.abspath(lp.__file__))))"],
                       capture_output=True, text=True)
    site = r.stdout.strip()
    if r.returncode != 0 or not os.path.isdir(site):
        return
    with open(os.path.join(site, DISTRO_MARKER), "w") as f:
        json.dump({"manager": "asdf / mise", "upgrade": UPGRADE}, f)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cmds = {"list-all": list_all, "latest-stable": latest_stable, "download": download, "install": install}
    if not argv or argv[0] not in cmds or len(argv) > (2 if argv[0] == "latest-stable" else 1):
        print("usage: lpc_asdf.py %s  (latest-stable takes an optional QUERY)" % "|".join(cmds), file=sys.stderr)
        return 2
    try:
        cmds[argv[0]](*argv[1:])
    except Fail as e:
        print("asdf-lpc: %s" % e, file=sys.stderr)
        return e.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
