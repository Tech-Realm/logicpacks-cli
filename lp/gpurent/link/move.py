"""--move: the lpc session moves to the GPU. Owners: M17-move-install / M17-move-state / M17-move-forward."""


# ---------------------------------------------------------------------------------------------------------------------
# install_lpc (owner: M17-move-install). Everything from here to the "end install_lpc" line belongs to it; the helpers
# start with _inst_ so they never clash with the move-state / move-forward parts of this file.
#
# It puts the SAME lpc as the local one on the box: python3 -m venv ~/.lpc-venv (fallback: pip --user), then
# `pip install logicpacks==<local version>` for a released build, or a wheel built from the running code itself (a dev
# build, or a version PyPI does not have) pushed over ssh and sha256-checked on the box. Then the lpws binary of the
# local binaries version (pushed from here when the box has this computer's os/arch, else `lpc update --version B`
# on the box). A marker (~/.lpc-venv.build) makes a second run a no-op when nothing changed.
#
#   LPC_MOVE_SOURCE=pypi|wheel   force where lpc comes from (default: auto)
#   LPC_MOVE_WHEEL=/path.whl     push this wheel instead of building one
# ---------------------------------------------------------------------------------------------------------------------
import hashlib as _inst_hashlib
import json as _inst_json
import os as _inst_os
import shlex as _inst_shlex
import subprocess as _inst_subprocess
import sys as _inst_sys

INSTALL_VENV = "$HOME/.lpc-venv"
INSTALL_MARKER = "$HOME/.lpc-venv.build"
INSTALL_DL = "$HOME/.lpc-dl"
INSTALL_PIP_TIMEOUT = 900
_INST_ZIP_DATE = (2020, 1, 1, 0, 0, 0)          # fixed zip times: the same code always makes the same wheel (same sha)


from lp.util import LpError as _inst_LpError


class InstallError(_inst_LpError):
    """install_lpc failed (an LpError, code 1); str() is the whole user message (reason + that the GPU still runs +
    how to stop it)."""

    def __init__(self, msg, rid=None, code=1):
        stop = ("\nThe GPU is still running (and billing): stop it with `lpc gpu stop %s`." % rid) if rid else ""
        super().__init__("lpc --move: cannot install lpc on the GPU box: %s%s" % (msg, stop), code=code)


def _inst_log(log, msg):
    if log is False:
        return
    (log or _inst_sys.stderr).write("lpc: %s\n" % msg)
    try:
        (log or _inst_sys.stderr).flush()
    except Exception:
        pass


def _inst_argv(remote, cmd):
    """ssh argv running `cmd` (a POSIX sh script) on the box, no tty, batch mode."""
    return remote.ssh_argv("sh -c %s" % _inst_shlex.quote(cmd), batch=True, tty=False)


def _inst_ssh(remote, cmd, timeout=120, stdin_path=None):
    """(rc, stdout, stderr) of `cmd` on the box. rc 255 with no output = ssh itself failed."""
    argv = _inst_argv(remote, cmd)
    try:
        if stdin_path:
            with open(stdin_path, "rb") as f:
                p = _inst_subprocess.run(argv, stdin=f, capture_output=True, timeout=timeout)
        else:
            p = _inst_subprocess.run(argv, stdin=_inst_subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except _inst_subprocess.TimeoutExpired:
        return 124, "", "timed out after %ds" % timeout
    except OSError as e:
        return 255, "", "ssh did not run: %s" % e
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def _inst_tail(text, n=6):
    from lp import util
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    return util.term_safe("\n".join("  " + ln[:300] for ln in lines[-n:]), lines=True) if lines else ""


def _inst_kv(text):
    d = {}
    for ln in (text or "").splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            d.setdefault(k.strip(), v.strip())
    return d


# what the box has: python3, os/arch, an lpc (venv first, then --user) with its version, the marker, lpws
_INST_PROBE = r'''
if ! command -v python3 >/dev/null 2>&1; then echo nopy=1; exit 0; fi
echo "home=$HOME"
echo "py=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)"
echo "os=$(uname -s 2>/dev/null) $(uname -m 2>/dev/null)"
echo "build=$(cat "$HOME/.lpc-venv.build" 2>/dev/null)"
for pair in "$HOME/.lpc-venv/bin/lpc|$HOME/.lpc-venv/bin/python" "$(python3 -m site --user-base 2>/dev/null)/bin/lpc|python3"; do
  L="${pair%%|*}"; P="${pair#*|}"
  if [ -x "$L" ]; then
    echo "lpc=$L"; echo "python=$P"
    echo "have=$("$L" --version 2>/dev/null | head -n 1)"
    break
  fi
done
'''

_INST_BIN_CHECK = r'''%s -c 'import sys
try:
    from lp.lpc import binaries as b
except Exception:
    print("nolp=1"); sys.exit(0)
print("binver=%%s" %% b.version()); print("lpws=%%s" %% (b.cached("lpws") or ""))' '''

_INST_NET_CHECK = r'''python3 -c 'import urllib.request
urllib.request.urlopen(urllib.request.Request("https://pypi.org/simple/pip/", headers={"User-Agent": "lpc"}), timeout=15).read(64)' >/dev/null 2>&1 && echo net=1 || echo net=0'''

# make (or reuse) the venv; fall back to pip --user when venv/ensurepip is missing (Debian without python3-venv)
_INST_ENV = r'''
V="$HOME/.lpc-venv"
if [ -x "$V/bin/python" ] && "$V/bin/python" -m pip --version >/dev/null 2>&1; then echo mode=venv; exit 0; fi
if python3 -m venv "$V" >"$HOME/.lpc-venv.err" 2>&1 && "$V/bin/python" -m pip --version >/dev/null 2>&1; then echo mode=venv; exit 0; fi
if python3 -m pip --version >/dev/null 2>&1; then echo mode=user; echo "home=$HOME"; echo "userbase=$(python3 -m site --user-base)"; exit 0; fi
echo mode=none; cat "$HOME/.lpc-venv.err" 2>/dev/null | tail -n 3
'''


def _inst_vtuple(s):
    try:
        return tuple(int(x) for x in s.split(".")[:2])
    except ValueError:
        return (0, 0)


def _inst_have_version(line):
    """'lpc 1.1.0 (binaries 0.1.0)' -> '1.1.0'"""
    parts = (line or "").split()
    return parts[1] if len(parts) >= 2 and parts[0] == "lpc" else ""


def _inst_box_osarch(uname):
    """'Linux x86_64' -> ('linux', 'x64'), same names as binaries.os_arch()."""
    parts = (uname or "").lower().split()
    if len(parts) < 2:
        return None
    o = {"linux": "linux", "darwin": "darwin"}.get(parts[0], parts[0])
    m = parts[1]
    a = "arm64" if m in ("arm64", "aarch64", "armv8", "armv8l") else "x64" if m in ("x86_64", "amd64", "x64") else m
    return o, a


# ---- where the local lpc comes from ---------------------------------------------------------------------------------

def _inst_pkg_dirs():
    """The running code's package folders: lp (always) and logicpacks (when present)."""
    import importlib.util
    import lp
    dirs = [_inst_os.path.dirname(_inst_os.path.abspath(lp.__file__))]
    spec = importlib.util.find_spec("logicpacks")
    if spec and spec.submodule_search_locations:
        d = _inst_os.path.abspath(list(spec.submodule_search_locations)[0])
        if _inst_os.path.isdir(d):
            dirs.append(d)
    return dirs


def _inst_local_kind():
    """'wheel' when the running lpc is a dev build (a source checkout, an editable or local-file install), else 'pypi'."""
    forced = (_inst_os.environ.get("LPC_MOVE_SOURCE") or "").strip().lower()
    if forced in ("pypi", "wheel"):
        return forced
    if _inst_os.environ.get("LPC_MOVE_WHEEL"):
        return "wheel"
    lpdir = _inst_pkg_dirs()[0]
    pp = _inst_os.path.join(_inst_os.path.dirname(lpdir), "pyproject.toml")
    try:
        with open(pp, encoding="utf-8") as f:
            if 'name = "logicpacks"' in f.read():
                return "wheel"
    except OSError:
        pass
    try:
        import importlib.metadata as md
        du = md.distribution("logicpacks").read_text("direct_url.json")
        if du:
            j = _inst_json.loads(du)
            if str(j.get("url", "")).startswith("file:") or (j.get("dir_info") or {}).get("editable"):
                return "wheel"
    except Exception:
        pass
    return "pypi"


_INST_SECRET_SUFFIX = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".vault", ".kdbx")
_INST_SECRET_PREFIX = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "service-account")


def _inst_wheel_skip(rel, full):
    """Why a file of the package folders stays out of the wheel (a short word), else None. Built-in rules first (always
    on), then filesel.is_secret on the path + first 64 KB."""
    parts = rel.split("/")
    name = parts[-1]
    low = name.lower()
    if "__pycache__" in parts or low.endswith((".pyc", ".pyo")):
        return "bytecode"
    if any(p.startswith(".") for p in parts):           # .env*, .lpc/, .ssh/, .git/, .npmrc, .DS_Store ...
        return "dotfile"
    if any(p.endswith(".egg-info") for p in parts):
        return "build"
    if low.endswith(_INST_SECRET_SUFFIX) or low.startswith(_INST_SECRET_PREFIX) or \
            ("credentials" in low and low.endswith(".json")):
        return "secret-name"
    from lp.gpurent.link import filesel
    with open(full, "rb") as f:
        head = f.read(65536)
    return filesel.is_secret(rel, head) or None


def _inst_wheel_files(dirs):
    """([(relpath in the wheel, full path)], [(relpath, reason)] left out). Same include list as pyproject: the lp* /
    logicpacks* packages with all their package data, minus bytecode, dotfiles and secrets."""
    files, skipped = [], []
    for d in dirs:
        top = _inst_os.path.basename(d)
        for root, dnames, fnames in _inst_os.walk(d):
            dnames.sort()
            for n in sorted(fnames):
                full = _inst_os.path.join(root, n)
                if _inst_os.path.islink(full) or not _inst_os.path.isfile(full):
                    continue
                rel = top + "/" + _inst_os.path.relpath(full, d).replace(_inst_os.sep, "/")
                why = _inst_wheel_skip(rel, full)
                if why:
                    if why != "bytecode":
                        skipped.append((rel, why))
                    continue
                files.append((rel, full))
    return files, skipped


def _inst_build_wheel(version, out_dir, dirs=None, log=False):
    """A py3-none-any wheel of the RUNNING code (the lp + logicpacks folders, see _inst_wheel_files), made without
    setuptools or network. Deterministic: same files -> same bytes -> same sha256. Returns its path."""
    import base64
    import zipfile
    files, skipped = _inst_wheel_files(dirs or _inst_pkg_dirs())
    if skipped:
        _inst_log(log, "left out of the lpc build for the GPU: %s" % ", ".join("%s (%s)" % s for s in skipped[:8]))
    di = "logicpacks-%s.dist-info" % version
    meta = {
        di + "/METADATA": ("Metadata-Version: 2.1\nName: logicpacks\nVersion: %s\nSummary: LogicPacks CLI (lpc), "
                           "built from the running code by lpc --move\nRequires-Python: >=3.9\n"
                           "Requires-Dist: cryptography>=41\n" % version),
        di + "/WHEEL": "Wheel-Version: 1.0\nGenerator: lpc-move\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        di + "/entry_points.txt": "[console_scripts]\nlogicpacks = lp.cli:main\nlpc = lp.lpc.main:entry\n",
        di + "/top_level.txt": "".join(sorted({r.split("/")[0] + "\n" for r, _ in files})),
    }
    path = _inst_os.path.join(out_dir, "logicpacks-%s-py3-none-any.whl" % version)
    record = []

    def _rec(name, data):
        h = base64.urlsafe_b64encode(_inst_hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append("%s,sha256=%s,%d" % (name, h, len(data)))

    def _put(z, name, data, mode=0o644):
        zi = zipfile.ZipInfo(name, _INST_ZIP_DATE)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = (0o100000 | mode) << 16
        z.writestr(zi, data)

    with zipfile.ZipFile(path, "w") as z:
        for rel, full in files:
            with open(full, "rb") as f:
                data = f.read()
            _put(z, rel, data)
            _rec(rel, data)
        for name in sorted(meta):
            data = meta[name].encode()
            _put(z, name, data)
            _rec(name, data)
        record.append(di + "/RECORD,,")
        _put(z, di + "/RECORD", ("\n".join(record) + "\n").encode())
    return path


def _inst_sha256(path):
    h = _inst_hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _inst_wheel_version(path):
    """logicpacks-1.1.0-py3-none-any.whl -> 1.1.0"""
    parts = _inst_os.path.basename(path).split("-")
    return parts[1] if len(parts) >= 3 and parts[0] == "logicpacks" else ""


# ---- steps on the box -----------------------------------------------------------------------------------------------

def _inst_push_file(remote, local_path, remote_name, rid):
    """Copy a file to ~/.lpc-dl/<remote_name> over ssh stdin and check its sha256 there. Returns the remote path
    (with $HOME, for sh)."""
    q = _inst_shlex.quote(remote_name)
    rc, out, err = _inst_ssh(remote, 'mkdir -p "%s" && cat > "%s"/%s' % (INSTALL_DL, INSTALL_DL, q), timeout=600,
                             stdin_path=local_path)
    if rc != 0:
        raise InstallError("copying %s to the box failed (ssh exit %d)\n%s" % (remote_name, rc, _inst_tail(err or out)), rid)
    want = _inst_sha256(local_path)
    code = ("import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())")
    rc, out, err = _inst_ssh(remote, 'python3 -c %s "%s"/%s' % (_inst_shlex.quote(code), INSTALL_DL, q))
    if rc != 0 or out.strip() != want:
        raise InstallError("%s arrived broken on the box (sha256 %s, expected %s)" % (remote_name, out.strip()[:64] or "?", want), rid)
    return '"%s"/%s' % (INSTALL_DL, q)


def _inst_no_network(remote):
    rc, out, _ = _inst_ssh(remote, _INST_NET_CHECK, timeout=60)
    return rc == 0 and "net=0" in out


def _inst_pip(remote, env, args, timeout=INSTALL_PIP_TIMEOUT):
    """pip install <args> on the box in env (venv or --user, retrying --break-system-packages on PEP 668)."""
    base = ('"%s/bin/python" -m pip' % INSTALL_VENV) if env["mode"] == "venv" else "python3 -m pip"
    extra = "" if env["mode"] == "venv" else " --user"
    cmd = "%s install --disable-pip-version-check --no-input -q%s %s" % (base, extra, args)
    rc, out, err = _inst_ssh(remote, cmd + " 2>&1", timeout=timeout)
    if rc != 0 and env["mode"] == "user" and "externally-managed" in (out + err):
        rc, out, err = _inst_ssh(remote, cmd + " --break-system-packages 2>&1", timeout=timeout)
    return rc, out + err


def _inst_env(remote, rid):
    rc, out, err = _inst_ssh(remote, _INST_ENV, timeout=300)
    kv = _inst_kv(out)
    mode = kv.get("mode")
    if rc != 0 or mode not in ("venv", "user"):
        raise InstallError("the box's python3 has neither venv nor pip (install python3-venv or python3-pip there, "
                           "or pick another --image)\n%s" % _inst_tail(out + err), rid)
    env = {"mode": mode}
    if mode == "venv":
        env["lpc"], env["python"] = INSTALL_VENV + "/bin/lpc", INSTALL_VENV + "/bin/python"
    else:
        ub = _inst_home_rel(kv.get("userbase") or "$HOME/.local", kv.get("home"))
        env["lpc"], env["python"] = ub + "/bin/lpc", "python3"
    return env


def _inst_home_rel(path, home):
    """/root/.local -> $HOME/.local when the box's HOME is /root (so paths read the same everywhere)."""
    if home and home != "/" and (path == home or path.startswith(home.rstrip("/") + "/")):
        return "$HOME" + path[len(home.rstrip("/")):]
    return path


def _inst_q(path):
    """A remote path for sh: keep $HOME expandable, quote the rest."""
    return '"%s"' % path.replace('"', '\\"').replace("`", "")


def install_lpc(remote, version, wheel_sha256=None, bin_version=None, wheel=None, log=None):
    """pip install logicpacks==version on the box (venv ~/.lpc-venv, else pip --user), or push a wheel of the running
    code when it is a dev build / not on PyPI; verify `lpc --version`; put the lpws binary there. Idempotent.

    version: the local lpc version (lp.__version__). wheel_sha256: when given, the pushed wheel must have this sha256.
    bin_version: binaries version for lpws (default the local binaries.version()). wheel: push this wheel file.
    log: a file for progress lines (default stderr; False = quiet).
    Returns {"lpc", "python", "mode": venv|user, "version", "source": pypi|wheel|present, "bin_version", "lpws",
    "skipped"}. Raises InstallError (code 1; the message says the GPU still runs and how to stop it)."""
    from lp.lpc import binaries
    rid = getattr(remote, "rid", None)
    version = str(version)
    bin_version = str(bin_version or binaries.version())

    # 1. what is there
    rc, out, err = _inst_ssh(remote, _INST_PROBE, timeout=90)
    if rc != 0:
        raise InstallError("cannot reach the box over ssh (exit %d)\n%s" % (rc, _inst_tail(err or out)), rid)
    box = _inst_kv(out)
    if box.get("nopy"):
        raise InstallError("the box has no python3 (pick an image with python3, e.g. --image pytorch)", rid)
    if _inst_vtuple(box.get("py", "")) < (3, 9):
        raise InstallError("the box's python3 is %s; lpc needs 3.9 or newer (pick another --image)" % (box.get("py") or "unknown"), rid)

    # 2. which build we want there
    wheel = wheel or _inst_os.environ.get("LPC_MOVE_WHEEL") or None
    kind = "wheel" if wheel else _inst_local_kind()
    tmpdir = None
    try:
        if kind == "wheel" and not wheel:
            import tempfile
            tmpdir = tempfile.mkdtemp(prefix="lpc-wheel-")
            wheel = _inst_build_wheel(version, tmpdir, log=log)
        if wheel:
            wv = _inst_wheel_version(wheel)
            if wv and wv != version:
                raise InstallError("the wheel %s is lpc %s, not %s" % (_inst_os.path.basename(wheel), wv, version), rid)
            wsha = _inst_sha256(wheel)
            if wheel_sha256 and wsha != wheel_sha256.lower():
                raise InstallError("the wheel's sha256 is %s, expected %s" % (wsha, wheel_sha256), rid)
            build = "wheel:%s:%s" % (version, wsha)
        else:
            build = "pypi:%s" % version

        have = _inst_have_version(box.get("have"))
        skipped = bool(box.get("lpc")) and have == version and box.get("build") == build
        if skipped:
            env = {"mode": "venv" if "/.lpc-venv/" in box["lpc"] else "user", "lpc": _inst_home_rel(box["lpc"], box.get("home")),
                   "python": _inst_home_rel(box.get("python") or "python3", box.get("home"))}
            source = "present"
            _inst_log(log, "lpc %s is already on the GPU" % version)
        else:
            env = _inst_env(remote, rid)
            source = None
            if not wheel:
                _inst_log(log, "installing lpc %s on the GPU (pip, %s)..." % (version, env["mode"]))
                rc, text = _inst_pip(remote, env, _inst_shlex.quote("logicpacks==%s" % version))
                if rc == 0:
                    source = "pypi"
                elif _inst_no_network(remote):       # pip says "No matching distribution" offline too: ask first
                    raise InstallError("the box has no network (it cannot reach pypi.org)", rid)
                elif "No matching distribution" in text or "Could not find a version" in text:
                    _inst_log(log, "lpc %s is not on PyPI: pushing the local build" % version)
                    import tempfile
                    tmpdir = tempfile.mkdtemp(prefix="lpc-wheel-")
                    wheel = _inst_build_wheel(version, tmpdir, log=log)
                    build = "wheel:%s:%s" % (version, _inst_sha256(wheel))
                else:
                    raise InstallError("pip install logicpacks==%s failed on the box\n%s" % (version, _inst_tail(text)), rid)
            if source is None:
                _inst_log(log, "pushing lpc %s (local build, %d KB) to the GPU..." % (version, _inst_os.path.getsize(wheel) // 1024))
                rpath = _inst_push_file(remote, wheel, _inst_os.path.basename(wheel), rid)
                # the local build replaces whatever lpc of the same version is there; its deps come from PyPI
                rc, text = _inst_pip(remote, env, "--force-reinstall --no-deps " + rpath)
                if rc == 0:
                    rc, text = _inst_pip(remote, env, rpath)
                if rc != 0:
                    if _inst_no_network(remote):
                        raise InstallError("the box has no network (pip cannot fetch lpc's dependencies from pypi.org)", rid)
                    raise InstallError("pip install of the local lpc build failed on the box\n%s" % _inst_tail(text), rid)
                source = "wheel"

            # 3. verify
            rc, out, err = _inst_ssh(remote, '%s --version' % _inst_q(env["lpc"]), timeout=90)
            got = _inst_have_version(out.strip().splitlines()[0] if out.strip() else "")
            if rc != 0 or got != version:
                raise InstallError("after the install, `lpc --version` on the box says %r, expected lpc %s\n%s"
                                   % ((out.strip() or err.strip())[:200], version, _inst_tail(err)), rid)
            _inst_ssh(remote, 'printf %%s %s > "%s"' % (_inst_shlex.quote(build), INSTALL_MARKER), timeout=60)
    finally:
        if tmpdir:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    # 4. the lpws binary
    lpws, bin_skipped = _inst_binaries(remote, env, bin_version, box, rid, log)
    env_lpc = env["lpc"].replace("$HOME/", "~/")
    return {"lpc": env_lpc, "python": env["python"].replace("$HOME/", "~/"), "mode": env["mode"], "version": version,
            "source": source, "bin_version": bin_version, "lpws": lpws, "skipped": skipped and bin_skipped}


def _inst_bin_state(remote, env):
    rc, out, _ = _inst_ssh(remote, _INST_BIN_CHECK % _inst_q(env["python"]), timeout=60)
    return _inst_kv(out)


def _inst_binaries(remote, env, bin_version, box, rid, log):
    """(remote lpws path, was already there). Pushes this computer's lpws when the box has the same os/arch, else runs
    `lpc update --version B` there."""
    from lp.lpc import binaries
    st = _inst_bin_state(remote, env)
    if st.get("lpws") and st.get("binver") == bin_version:
        return st["lpws"], True
    lpc = _inst_q(env["lpc"])
    local = binaries.cached("lpws") if binaries.version() == bin_version or _inst_os.environ.get("LPC_BIN_DIR") else None
    rc, text = 1, ""
    if local and _inst_box_osarch(box.get("os")) == binaries.os_arch():
        k = binaries.key("lpws")
        _inst_log(log, "pushing lpws %s to the GPU..." % bin_version)
        _inst_push_file(remote, local, k, rid)
        man = {"schema": 1, "version": bin_version,
               "files": {k: {"url": k, "sha256": _inst_sha256(local), "size": _inst_os.path.getsize(local)}}}
        import tempfile
        fd, mp = tempfile.mkstemp(prefix="lpc-man-", suffix=".json")
        try:
            with _inst_os.fdopen(fd, "w") as f:
                _inst_json.dump(man, f)
            rman = _inst_push_file(remote, mp, "manifest.json", rid)
        finally:
            _inst_os.remove(mp)
        rc, out, err = _inst_ssh(remote, "LPC_MANIFEST_URL=%s %s update --version %s 2>&1"
                                 % (rman, lpc, _inst_shlex.quote(bin_version)), timeout=300)
        text = out + err
    if rc != 0:
        _inst_log(log, "getting lpws %s on the GPU..." % bin_version)
        rc, out, err = _inst_ssh(remote, "%s update --version %s 2>&1" % (lpc, _inst_shlex.quote(bin_version)), timeout=600)
        text = out + err
    st = _inst_bin_state(remote, env) if rc == 0 else {}
    if rc != 0 or not st.get("lpws"):
        if _inst_no_network(remote):
            raise InstallError("the box has no network (it cannot download the lpws binary)", rid)
        raise InstallError("`lpc update --version %s` failed on the box (no lpws there)\n%s" % (bin_version, _inst_tail(text)), rid)
    return st["lpws"], False

# end install_lpc ------------------------------------------------------------------------------------------------------


# ==================================================================== move-state (M17-move-state): state_paths / push_state / pull_state
# Where the workspace agent's state lives (checked in lpws, Jan 2027): the Code workspace is lpws's local mode, so its state is
# NOT under ~/.logicpacks/hub/ws/ (that holds only the hub's other kinds: creative/jupyter) but in
#   ~/.logicpacks/ws/<first 16 hex of sha256(canonical folder)>/          (local.rs state_for, lp/lpc/servers.py local_state)
# Everything the agent needs is written to disk as it happens (agent.rs save: one JSON per chat, atomic), so it can be carried.
# lpws reads the chat index once when it starts (agent.rs load_index): push before the remote lpws starts, pull after it stopped,
# and the local lpws of the folder must not run while the workspace is on the GPU (the hub honours moved.json, below).
# Open editor tabs are not server state (the page keeps them in memory); the open chat is the page's localStorage per origin:
# push_state returns the newest chat id so the forwarded page can be opened at <url>#chat=<id> (app.js reads #chat=).
import hashlib as _ms_hashlib
import io as _ms_io
import json as _ms_json
import os as _ms_os
import re as _ms_re
import shlex as _ms_shlex
import stat as _ms_stat
import subprocess as _ms_subprocess
import tarfile as _ms_tarfile
import time as _ms_time

# relative to the state folder: (path, kind, reason). kind: dir = the whole folder, file = one file.
CARRY = (
    ("chats", "dir", "the agent chats: one <sid>.json per chat, the whole transcript (already masked by lpws mask.rs)"),
    ("cp", "dir", "per-chat checkpoints (cp/<sid>/<turn>.json: file contents before each agent edit), so undo keeps working"),
    ("att", "dir", "files attached to chat messages (att/<tok>/<name> + .by); the chats point at them"),
    ("terms.json", "file", "the open terminal tabs and their folders, so the same tabs come back (cwd rewritten to the remote folder)"),
    ("term-out", "dir", "what each terminal last showed (seeded into the new shell after a restart), secrets redacted"),
    ("activity.jsonl", "file", "the workspace activity feed the page shows"),
    ("activity.jsonl.1", "file", "the previous activity file (rotated)"),
)
NEVER = (
    ("auth.json", "pairings, client cookies, hub/share tokens"),
    ("keys/", "the owner's API keys and tokens (owner.env, gh.yml, ...)"),
    ("ai.env", "own AI provider key"),
    ("../ai.json", "own AI providers and keys (shared by every workspace)"),
    ("../conn.json", "machine connection"),
    ("lpm-t3.json", "machine settings with keys"),
    (".before-mask", "the unmasked originals of masked files"),
    ("access.json", "access grants of this computer's people"),
    ("people-local.json", "people, invites and API-key clients of this computer's share"),
    ("share-url", "the share link (a capability URL)"),
    ("shares/", "share state of this computer"),
    ("deploys.json", "deploy history of this computer; not needed to continue the chat"),
    ("guard.jsonl", "this computer's guard log"),
    ("guard.jsonl.1", "this computer's guard log (rotated)"),
    ("server.json", "the running server here (pid, port): the remote lpws writes its own"),
    ("ws.json", "the project list entry of this computer (folder, port): the remote writes its own"),
    ("jail/", "this computer's sandbox"),
    ("jail-uids.json", "this computer's sandbox users"),
    ("jail-in-*", "this computer's sandbox"),
    ("devjail.on", "this computer's sandbox switch"),
    ("jterm.on", "this computer's sandbox switch"),
    ("gpu-ask/", "pending GPU asks of this computer"),
    ("relay/", "a local socket"),
    ("moved.json", "the lock of this move itself"),
    ("moved-backup.tgz", "the local snapshot taken at push time"),
    (".moved-ckpt", "the fingerprint of the last checkpoint (checkpoint_state)"),
    (".moved-pull/", "the staging folder of a pull / checkpoint"),
)
LOCK = "moved.json"
BACKUP = "moved-backup.tgz"
_MS_TOP = {p for p, _k, _r in CARRY}
_MS_DIRS = [p for p, k, _r in CARRY if k == "dir"]
_MS_MAX_FILE = 256 << 20              # one carried file at most (attachments)


class MoveStateError(RuntimeError):
    pass


def _ms_scan():
    from lp import scan
    return scan


def _ms_secret_path(rel, head=b""):
    """A reason when a file must not leave (filesel.is_secret: the same names and content scan as the file sync)."""
    from . import filesel
    return filesel.is_secret(rel, head)


def _ms_head(data):
    """What filesel.scan_bytes reads, for bytes already in memory (a pulled file): whole up to SCAN_WHOLE, else both edges."""
    from . import filesel
    if len(data) <= filesel.SCAN_WHOLE:
        return data
    return data[:filesel.SCAN_EDGE] + data[-filesel.SCAN_EDGE:]


def _ms_local_root(ws_root):
    from lp.lpc import registry
    return registry.folder_of(ws_root)


def state_dir(ws_root):
    """The local state folder of the Code workspace of ws_root (lpws local.rs state_for)."""
    from lp.lpc import servers
    return servers.local_state(ws_root)


def _ms_remote_state_rel(remote_root):
    return "ws/" + _ms_hashlib.sha256(remote_root.encode("utf-8", "surrogateescape")).hexdigest()[:16]


# Paths: a POSIX folder (/Volumes/x/proj) or a Windows one (C:\Users\x\proj, also written with forward slashes, JSON-escaped
# C:\\Users\\x\\proj, Rust's \\?\C:\..., any case: Windows paths are not case-sensitive). The box is Linux: on the way up every
# form of the local folder (and the rest of the path after it) becomes /root/proj/...; on the way back /root/proj/... becomes
# the local form. forms (kept in moved.json: {remote path: {written form: count}}) remembers each path that was also written
# another way than the plain local form (forward slashes, escaped, \\?\, a trailing separator); it comes back in the form it had
# most often (a tie: the plain form).
_MS_SEP = r"(?:\\\\|\\|/)"                                         # \\ (escaped), \ or /
_MS_END = r"""(?=$|[\s"'`:;,)\]}>|<*?\\/])"""
_MS_WIN = _ms_re.compile(r"^(?:[\\/]{2}\?[\\/])?(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/])")
_MS_FORMS_MAX = 5000


def _ms_is_win(p):
    return bool(p) and bool(_MS_WIN.match(p))


def _ms_sep_of(p):
    return "\\" if _ms_is_win(p) and "\\" in p else "/"


def _ms_path_rx(a):
    if _ms_is_win(a):
        root = _ms_re.sub(r"^[\\/]{2}\?[\\/]", "", a).rstrip("\\/")
        body = _MS_SEP.join(_ms_re.escape(c) for c in _ms_re.split(r"[\\/]", root))
        rx = r"(?:%s%s\?%s)?%s(?P<tail>(?:%s[^\s\"'`:;,)\]}>|<*?\\/]+)*%s?)" % (_MS_SEP, _MS_SEP, _MS_SEP, body, _MS_SEP, _MS_SEP)
        return _ms_re.compile(rx + _MS_END, _ms_re.I)
    return _ms_re.compile(_ms_re.escape(a.rstrip("/")) + r"(?P<tail>(?:/[^\s\"'`:;,)\]}>|<*?/]+)*)" + _MS_END)


def _ms_join(root, tail, sep):
    parts = [x for x in _ms_re.split(_MS_SEP, tail) if x] if tail else []
    return sep.join([root.rstrip("\\/") or sep] + parts) if parts else (root.rstrip("\\/") or sep)


def _ms_rewrite(s, a, b, forms=None):
    """Folder a becomes folder b in a string, only as a whole path (a/x, "a", a at the end), never /a-other; the rest of the
    path after a takes b's separators. forms: {b-side path: how it was written} filled on the way up (a local, b remote) and
    read on the way back (a remote, b local)."""
    if not a or a == b:
        return s
    win = _ms_is_win(a)
    if not win and a.rstrip("/") not in s:
        return s
    if win and _ms_re.split(r"[\\/]", a.rstrip("\\/"))[-1].lower() not in s.lower():
        return s
    asep, bsep = _ms_sep_of(a), _ms_sep_of(b)
    up = forms is not None and not _ms_is_win(b) and win   # local Windows -> remote: remember the written forms
    down = forms is not None and _ms_is_win(b) and not win

    def one(m):
        tail, got = m.group("tail"), m.group(0)
        new = _ms_join(b, tail, bsep)
        if down and isinstance(forms.get(got), dict):   # the form it was written in most often; a tie keeps the plain one
            seen = forms[got]
            best = max(seen.items(), key=lambda kv: (kv[1], kv[0] == new))
            return best[0] if best[1] > seen.get(new, 0) else new
        if up and (new in forms or len(forms) < _MS_FORMS_MAX):
            c = forms.setdefault(new, {})
            c[got] = c.get(got, 0) + 1
        return new
    return _ms_path_rx(a).sub(one, s)


def _ms_walk(v, fn):
    if isinstance(v, str):
        return fn(v)
    if isinstance(v, list):
        return [_ms_walk(x, fn) for x in v]
    if isinstance(v, dict):
        return {k: _ms_walk(x, fn) for k, x in v.items()}
    return v


def _ms_text(s, a, b, forms=None):
    t = s.lstrip()
    if t[:1] in ("{", "[") and len(s) < (4 << 20):       # a JSON text inside a string (tool arguments): rewrite it as JSON
        try:
            v = _ms_json.loads(s)
        except ValueError:
            v = None
        if isinstance(v, (dict, list)):
            w = _ms_walk(v, lambda x: _ms_text(x, a, b, forms))
            if w == v:
                return s
            return _ms_json.dumps(w, ensure_ascii=False, separators=(", ", ": ") if '", "' in s or '": ' in s else (",", ":"))
    return _ms_rewrite(_ms_scan().redact(s), a, b, forms)


def _ms_transform(rel, data, a, b, forms=None):
    """The carried form of one state file, folder a -> b and no secrets; None = leave it out. rel is POSIX, relative to the state."""
    top, name = rel.split("/", 1)[0], rel.split("/")[-1]
    if _ms_secret_path(rel) or _ms_secret_path(name):           # by name, anywhere (chats/.env, term-out/id_rsa, ...)
        return None
    if top == "att":
        if name != ".by" and _ms_secret_path("/".join(rel.split("/")[2:]) or name, _ms_head(data)):
            return None
        return data
    if top == "term-out":
        return _ms_text(data.decode("utf-8", "surrogateescape"), a, b, forms).encode("utf-8", "surrogateescape")
    if rel.endswith(".jsonl") or rel.endswith(".jsonl.1"):
        out = []
        for line in data.decode("utf-8", "surrogateescape").splitlines():
            try:
                out.append(_ms_json.dumps(_ms_walk(_ms_json.loads(line), lambda s: _ms_text(s, a, b, forms)), ensure_ascii=False))
            except ValueError:
                continue
        return ("\n".join(out) + ("\n" if out else "")).encode("utf-8", "surrogateescape")
    try:
        v = _ms_json.loads(data.decode("utf-8", "surrogateescape"))
    except ValueError:
        return None                                   # not the JSON lpws writes (a .tmp half-write): leave it out
    if top == "cp" and isinstance(v, dict):
        keep = []
        for f in v.get("files") or []:
            p, before = str(f.get("path") or ""), f.get("before")
            if _ms_secret_path(p) or (isinstance(before, str) and _ms_scan().contains_secret(before)):
                continue                              # an edit of a secret file: its undo stays here
            keep.append(dict(f, path=_ms_rewrite(p, a, b, forms)))
        if not keep:
            return None
        v["files"] = keep
    elif top == "terms.json":
        v = [dict(t, cwd=_ms_rewrite(t["cwd"], a, b, forms)) if isinstance(t, dict) and isinstance(t.get("cwd"), str) else t
             for t in (v if isinstance(v, list) else [])]
    else:
        v = _ms_walk(v, lambda s: _ms_text(s, a, b, forms))
    return _ms_json.dumps(v, ensure_ascii=False).encode("utf-8")


def _ms_files(sdir):
    """The carried files that exist in a state folder: relative POSIX paths, regular files only (no symlinks, no .tmp)."""
    out = []
    for p, kind, _r in CARRY:
        full = _ms_os.path.join(sdir, p)
        if kind == "file":
            if _ms_os.path.isfile(full) and not _ms_os.path.islink(full):
                out.append(p)
            continue
        if not _ms_os.path.isdir(full) or _ms_os.path.islink(full):
            continue
        for d, dirs, files in _ms_os.walk(full):
            dirs[:] = sorted(x for x in dirs if not _ms_os.path.islink(_ms_os.path.join(d, x)))
            for f in sorted(files):
                fp = _ms_os.path.join(d, f)
                if f.endswith(".tmp") or _ms_os.path.islink(fp) or not _ms_os.path.isfile(fp):
                    continue
                if _ms_os.path.getsize(fp) > _MS_MAX_FILE:
                    continue
                out.append(_ms_os.path.relpath(fp, sdir).replace(_ms_os.sep, "/"))
    return out


def state_paths(ws_root):
    """Local hub workspace state files to carry (agent chat/session), relative to the Code workspace's state folder
    (~/.logicpacks/ws/<hash>, see the note above); no secrets. Exactly what push_state carries: a file it would leave out
    (a secret name anywhere, an attachment with secret content, a half-written JSON) is not listed. Owner: move-state."""
    from . import filesel
    sdir = state_dir(ws_root)
    keep = []
    for rel in _ms_files(sdir):
        try:
            data = filesel.scan_bytes(_ms_os.path.join(sdir, rel))
        except OSError:
            continue
        if rel.split("/", 1)[0] != "att" and len(data) < _ms_os.path.getsize(_ms_os.path.join(sdir, rel)):
            with open(_ms_os.path.join(sdir, rel), "rb") as f:       # a big transcript: the JSON check needs all of it
                data = f.read()
        if _ms_transform(rel, data, sdir, sdir) is not None:
            keep.append(rel)
    return keep


def _ms_pack(sdir, a, b, forms=None):
    """A gzip tar of the carried state of sdir with folder a -> b. Returns (bytes, files, skipped)."""
    buf, files, skipped = _ms_io.BytesIO(), [], []
    with _ms_tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in _ms_files(sdir):
            with open(_ms_os.path.join(sdir, rel), "rb") as f:
                data = f.read()
            out = _ms_transform(rel, data, a, b, forms)
            if out is None:
                skipped.append(rel)
                continue
            ti = _ms_tarfile.TarInfo(rel)
            ti.size, ti.mode, ti.mtime = len(out), 0o600, int(_ms_os.path.getmtime(_ms_os.path.join(sdir, rel)))
            tar.addfile(ti, _ms_io.BytesIO(out))
            files.append(rel)
    return buf.getvalue(), files, skipped


def _ms_members(tar):
    """Safe members of a pulled tar: regular files / dirs inside the carried set, no links, no absolute or .. paths."""
    for m in tar.getmembers():
        n = (m.name[2:] if m.name.startswith("./") else m.name).rstrip("/")
        parts = n.split("/")
        if not n or n.startswith("/") or ".." in parts or parts[0] not in _MS_TOP or not (m.isfile() or m.isdir()):
            continue
        if m.isfile() and (m.size > _MS_MAX_FILE or (parts[0] in _MS_DIRS and len(parts) < 2)):
            continue
        yield n, m


def _ms_ssh(remote, cmd, data=None, timeout=600):
    argv = remote.ssh_argv(cmd)
    try:
        r = _ms_subprocess.run(argv, input=data, stdout=_ms_subprocess.PIPE, stderr=_ms_subprocess.PIPE, timeout=timeout)
    except (OSError, _ms_subprocess.TimeoutExpired) as e:
        raise MoveStateError("ssh to the GPU failed: %s" % e.__class__.__name__)
    if r.returncode != 0:
        tail = r.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise MoveStateError("the GPU said: %s" % (" / ".join(tail) or "exit %d" % r.returncode))
    return r.stdout


def _ms_folder_rel(ws_root, remote_dir):
    rd = remote_dir or ("~/" + _ms_os.path.basename(_ms_local_root(ws_root)))
    if rd.startswith("/") or rd.startswith("~") and not rd.startswith("~/"):
        raise MoveStateError("the remote folder must be under ~ (got %r)" % (remote_dir,))
    rd = (rd[2:] if rd.startswith("~/") else rd).strip("/")
    if not rd or ".." in rd.split("/"):
        raise MoveStateError("the remote folder must be under ~ (got %r)" % (remote_dir,))
    return rd


def _ms_where(remote, rel):
    """(absolute remote folder, remote LP_HOME) on the box; makes the folder when missing."""
    q = _ms_shlex.quote(rel)
    out = _ms_ssh(remote, 'set -e; cd "$HOME"; mkdir -p -- %s; cd -- %s; pwd -P; echo "${LP_HOME:-$HOME/.logicpacks}"' % (q, q), timeout=60)
    lines = [x for x in out.decode("utf-8", "surrogateescape").splitlines() if x.strip()]
    if len(lines) < 2 or not lines[-2].startswith("/"):
        raise MoveStateError("could not find ~/%s on the GPU" % rel)
    return lines[-2].rstrip("/") or "/", lines[-1].rstrip("/")


def _ms_chmod_tree(sdir, writable):
    """Freeze (dirs 0500, files 0400) or thaw (0700 / 0600) the carried paths of a state folder; never follows a link."""
    dmode, fmode = (0o700, 0o600) if writable else (0o500, 0o400)
    for p, kind, _r in CARRY:
        full = _ms_os.path.join(sdir, p)
        if _ms_os.path.islink(full):
            continue
        if kind == "file":
            if _ms_os.path.isfile(full):
                try:
                    _ms_os.chmod(full, fmode)
                except OSError:
                    pass
            continue
        if not _ms_os.path.isdir(full):
            continue
        if writable:
            try:
                _ms_os.chmod(full, dmode)
            except OSError:
                pass
        for d, dirs, files in _ms_os.walk(full, topdown=writable):
            for x in dirs + files:
                q = _ms_os.path.join(d, x)
                if _ms_os.path.islink(q):
                    continue
                try:
                    _ms_os.chmod(q, dmode if _ms_os.path.isdir(q) else fmode)
                except OSError:
                    pass
        if not writable:
            try:
                _ms_os.chmod(full, dmode)
            except OSError:
                pass


def frozen(ws_root):
    """The move lock of ws_root's workspace ({rental, remote_root, since, ...}) while it runs on a GPU, else None."""
    try:
        with open(_ms_os.path.join(state_dir(ws_root), LOCK)) as f:
            v = _ms_json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        v = None
    return v if isinstance(v, dict) and v else {"moved": True}        # a lock that can't be read still locks


def unfreeze(ws_root):
    """Give the local workspace back (the GPU is gone, or the move failed), no pull: as of the last checkpoint_state, or as it was
    before the move when there was none (moved-backup.tgz keeps that one)."""
    sdir = state_dir(ws_root)
    _ms_chmod_tree(sdir, True)
    for f in (LOCK, _MS_CKPT):
        try:
            _ms_os.remove(_ms_os.path.join(sdir, f))
        except FileNotFoundError:
            pass


def push_state(remote, ws_root, remote_dir=None, rental=None, default_model=None):
    """Carry the workspace state to the box: run after the files are pushed and BEFORE the remote lpws starts, with the local
    lpws of this folder stopped. Writes ~/.logicpacks/ws/<hash of the remote folder>/ there (carried paths replaced, the rest of
    that folder kept), then freezes the local copy (moved.json + read-only chat folders). Returns
    {remote_root, remote_state, files, skipped, chat, bytes, providers}. providers: the own AI providers the workspace uses (its
    default model's, when given, + every carried chat's "model"), for move-forward's ai_env(folder, only=providers)."""
    local_root = _ms_local_root(ws_root)
    sdir = state_dir(ws_root)
    if frozen(ws_root):
        raise MoveStateError("this workspace already runs on a GPU (%s); pull it back or unfreeze first" % _ms_os.path.join(sdir, LOCK))
    rel = _ms_folder_rel(ws_root, remote_dir)
    remote_root, lp_home = _ms_where(remote, rel)
    rstate = lp_home + "/" + _ms_remote_state_rel(remote_root)
    forms = {}
    data, files, skipped = _ms_pack(sdir, local_root, remote_root, forms)
    forms = {k: v for k, v in forms.items()                  # only paths that were also written another way than the plain form
             if set(v) != {_ms_join(local_root, k[len(remote_root):], _ms_sep_of(local_root))}}
    rm = " ".join(_ms_shlex.quote(p) for p in sorted(_MS_TOP))
    _ms_ssh(remote, 'set -e; umask 077; mkdir -p -- %s; cd -- %s; rm -rf -- %s; tar -xzf -' % (
        _ms_shlex.quote(rstate), _ms_shlex.quote(rstate), rm), data=data)
    # the local snapshot (as it was, untransformed) and the freeze
    with _ms_tarfile.open(_ms_os.path.join(sdir, BACKUP), "w:gz") as tar:
        for f in _ms_files(sdir):
            tar.add(_ms_os.path.join(sdir, f), arcname=f, recursive=False)
    _ms_os.chmod(_ms_os.path.join(sdir, BACKUP), 0o600)
    try:
        _ms_os.remove(_ms_os.path.join(sdir, _MS_CKPT))
    except FileNotFoundError:
        pass
    lock = {"moved": True, "rental": rental or getattr(remote, "rid", None), "local_root": local_root, "remote_root": remote_root,
            "remote_state": rstate, "since": int(_ms_time.time()), "files": len(files), "forms": forms}
    tmp = _ms_os.path.join(sdir, LOCK + ".tmp")
    with open(tmp, "w") as f:
        _ms_json.dump(lock, f)
    _ms_os.replace(tmp, _ms_os.path.join(sdir, LOCK))
    _ms_chmod_tree(sdir, False)
    return {"remote_root": remote_root, "remote_state": rstate, "files": files, "skipped": skipped, "chat": _ms_newest_chat(sdir),
            "bytes": len(data), "providers": providers(ws_root, default_model, [f for f in files if f.startswith("chats/")])}


_MS_KEYED = {"openai", "anthropic", "openrouter", "gemini", "custom"}    # local.rs known providers that take a key
_MS_LOOPBACK = _ms_re.compile(r"^[a-z]+://(127\.0\.0\.1|localhost|\[::1\])(:|/|$)", _ms_re.I)


def _ms_provider_of(model, file_ids):
    """"openai:gpt-4.1-mini" -> "openai" (lpws local.rs route: <provider>:<model>); a LogicPacks model (no known provider before
    the colon) or a model on this computer (Ollama, LM Studio, any loopback base) -> None."""
    if not isinstance(model, str) or ":" not in model:
        return None
    pid = model.split(":", 1)[0].strip().lower()
    if pid in file_ids:
        return None if file_ids[pid] else pid          # ai.json entry: local (loopback) or not
    if pid == "custom" and _MS_LOOPBACK.match(_ms_os.environ.get("LPWS_AI_BASE", "")):
        return None
    return pid if pid in _MS_KEYED else None


def providers(ws_root, default_model=None, chats=None):
    """The sorted own AI provider names ws_root's workspace uses: default_model's + the "model" of each chat (chats: relative
    paths under the state folder; default: every chat there). Reads only ids and bases from ~/.logicpacks/ws/ai.json, never keys.
    lpws keeps no default model on disk (the page's choice is in the browser; the server's is a LogicPacks model), so the caller
    passes default_model when it knows one."""
    sdir = state_dir(ws_root)
    file_ids = {}
    try:
        with open(_ms_os.path.join(_ms_os.path.dirname(sdir), "ai.json")) as f:
            for e in (_ms_json.load(f).get("providers") or []):
                pid = str(e.get("id") or "").strip().lower()
                base = e.get("base")
                if pid:
                    file_ids[pid] = bool(_MS_LOOPBACK.match(base)) if isinstance(base, str) else pid in ("ollama", "lmstudio")
    except (OSError, ValueError, AttributeError):
        pass
    for pid in ("ollama", "lmstudio"):
        file_ids.setdefault(pid, True)
    if chats is None:
        d = _ms_os.path.join(sdir, "chats")
        chats = ["chats/" + n for n in (sorted(_ms_os.listdir(d)) if _ms_os.path.isdir(d) else []) if n.endswith(".json")]
    out = {_ms_provider_of(default_model, file_ids)}
    for rel in chats:
        try:
            with open(_ms_os.path.join(sdir, rel)) as f:
                out.add(_ms_provider_of(_ms_json.load(f).get("model"), file_ids))
        except (OSError, ValueError, AttributeError):
            continue
    return sorted(p for p in out if p)


def _ms_newest_chat(sdir):
    best = (0, None)
    d = _ms_os.path.join(sdir, "chats")
    for n in (_ms_os.listdir(d) if _ms_os.path.isdir(d) else []):
        if n.endswith(".json"):
            try:
                with open(_ms_os.path.join(d, n)) as f:
                    t = _ms_json.load(f).get("updated") or 0
            except (OSError, ValueError, AttributeError):
                t = 0
            t = t if isinstance(t, (int, float)) else 0
            best = max(best, (t or _ms_os.path.getmtime(_ms_os.path.join(d, n)), n[:-5]), key=lambda x: x[0])
    return best[1]


def _ms_fetch(remote, rstate, last=""):
    """One ssh round: the fingerprint of the carried state on the box (cksum of an uncompressed tar of it) and, unless it
    equals last, a gzip tar of it. Returns (fingerprint, bytes or None)."""
    lst = " ".join(_ms_shlex.quote(p) for p in sorted(_MS_TOP))
    out = _ms_ssh(remote, 'cd -- %s || exit 3; set --; for p in %s; do [ -e "$p" ] && set -- "$@" "$p"; done; '
                          'if [ $# -gt 0 ]; then fp=$(tar -cf - -- "$@" | cksum); else fp=empty; fi; '
                          'echo "fp:$fp"; [ "$fp" = %s ] && exit 0; '
                          'if [ $# -gt 0 ]; then tar -czf - -- "$@"; else tar -czf - -T /dev/null; fi'
                  % (_ms_shlex.quote(rstate), lst, _ms_shlex.quote(last or "-none-")))
    head, _sep, body = out.partition(b"\n")
    if not head.startswith(b"fp:"):
        raise MoveStateError("the state from the GPU could not be read; the local copy is kept frozen (unfreeze to use it as it was)")
    fp = head[3:].decode("ascii", "replace").strip()
    return fp, (None if last and fp == last else body)


def _ms_unpack(data, remote_root, local_root, forms):
    got, skipped = {}, []
    try:
        with _ms_tarfile.open(fileobj=_ms_io.BytesIO(data), mode="r:gz") as tar:
            for n, m in _ms_members(tar):
                if m.isfile():
                    out = _ms_transform(n, tar.extractfile(m).read(), remote_root, local_root, forms)
                    if out is None:
                        skipped.append(n)
                    else:
                        got[n] = out
    except (_ms_tarfile.TarError, OSError, EOFError):
        raise MoveStateError("the state from the GPU could not be read; the local copy is kept frozen (unfreeze to use it as it was)")
    return got, skipped


def _ms_install(sdir, got, refreeze):
    """The carried paths of sdir become exactly got (remote wins: a path missing from got goes). Staged in sdir/.moved-pull, then
    each carried top-level path is swapped in by rename (the old one renamed away first, then removed). moved.json and
    moved-backup.tgz are never touched. refreeze: read-only again afterwards (checkpoint), else left writable (pull)."""
    _ms_chmod_tree(sdir, True)
    stage = _ms_os.path.join(sdir, ".moved-pull")
    try:
        _ms_rmtree_own(stage, sdir)
        _ms_os.makedirs(_ms_os.path.join(stage, "new"), mode=0o700)
        _ms_os.makedirs(_ms_os.path.join(stage, "old"), mode=0o700)
        for n, out in got.items():
            p = _ms_os.path.join(stage, "new", *n.split("/"))
            _ms_os.makedirs(_ms_os.path.dirname(p), mode=0o700, exist_ok=True)
            with open(p, "wb") as f:
                f.write(out)
            _ms_os.chmod(p, 0o600)
        for top in sorted(_MS_TOP):
            dst, src, old = (_ms_os.path.join(sdir, top), _ms_os.path.join(stage, "new", top), _ms_os.path.join(stage, "old", top))
            if _ms_os.path.lexists(dst):
                _ms_os.replace(dst, old)
            if _ms_os.path.lexists(src):
                _ms_os.replace(src, dst)
        _ms_rmtree_own(stage, sdir)
    finally:
        if refreeze:
            _ms_chmod_tree(sdir, False)


_MS_CKPT = ".moved-ckpt"


def checkpoint_state(remote, ws_root, remote_dir=None):
    """While the workspace runs on the GPU (modes' keeper, every few minutes): bring the box's state into the frozen local copy
    without unfreezing it, so a lost GPU loses at most one interval. Same allowlist, path rewrite back, secret checks and
    redaction as pull_state; moved.json and moved-backup.tgz untouched; the carried paths stay read-only. One ssh round and no
    transfer when nothing changed there since the last checkpoint. Returns {changed, files, skipped, chat}."""
    local_root = _ms_local_root(ws_root)
    sdir = state_dir(ws_root)
    lock = frozen(ws_root)
    if not lock:
        raise MoveStateError("this workspace is not on a GPU (no moved.json): nothing to checkpoint")
    if lock.get("remote_root") and lock.get("remote_state") and not remote_dir:
        remote_root, rstate = lock["remote_root"], lock["remote_state"]
    else:
        remote_root, lp_home = _ms_where(remote, _ms_folder_rel(ws_root, remote_dir))
        rstate = lp_home + "/" + _ms_remote_state_rel(remote_root)
    ck = _ms_os.path.join(sdir, _MS_CKPT)
    try:
        with open(ck) as f:
            last = f.read().strip()
    except OSError:
        last = ""
    fp, data = _ms_fetch(remote, rstate, last)
    if data is None:
        return {"changed": False, "files": [], "skipped": [], "chat": _ms_newest_chat(sdir)}
    got, skipped = _ms_unpack(data, remote_root, local_root, lock.get("forms") or {})
    _ms_install(sdir, got, refreeze=True)
    tmp = ck + ".tmp"
    with open(tmp, "w") as f:
        f.write(fp)
    _ms_os.replace(tmp, ck)
    return {"changed": True, "files": sorted(got), "skipped": skipped, "chat": _ms_newest_chat(sdir)}


def pull_state(remote, ws_root, remote_dir=None):
    """Bring the workspace state back: run after the remote lpws stopped (or at least 30 s after the last terminal change). The
    remote wins for this workspace's carried paths (a chat deleted there is deleted here), everything else here stays (keys,
    auth, other workspaces). Unfreezes the local copy. Returns {files, skipped, chat}."""
    local_root = _ms_local_root(ws_root)
    sdir = state_dir(ws_root)
    lock = frozen(ws_root) or {}
    if lock.get("remote_root") and lock.get("remote_state") and not remote_dir:
        remote_root, rstate = lock["remote_root"], lock["remote_state"]
    else:
        remote_root, lp_home = _ms_where(remote, _ms_folder_rel(ws_root, remote_dir))
        rstate = lp_home + "/" + _ms_remote_state_rel(remote_root)
    _fp, data = _ms_fetch(remote, rstate)
    got, skipped = _ms_unpack(data, remote_root, local_root, lock.get("forms") or {})
    _ms_install(sdir, got, refreeze=False)
    for f in (LOCK, _MS_CKPT):
        try:
            _ms_os.remove(_ms_os.path.join(sdir, f))
        except FileNotFoundError:
            pass
    return {"files": sorted(got), "skipped": skipped, "chat": _ms_newest_chat(sdir)}


def _ms_rmtree_own(path, sdir):
    """rm -r of a folder inside the state folder only (absolute, checked)."""
    import shutil
    path, sdir = _ms_os.path.abspath(path), _ms_os.path.abspath(sdir)
    if not _ms_os.path.lexists(path):
        return
    if not path.startswith(sdir + _ms_os.sep) or path == sdir:
        raise MoveStateError("refusing to delete %s (outside the state folder)" % path)
    shutil.rmtree(path)
def _ms_hub_child(folder):
    """The lpws serving folder from its state folder's server.json (the hub's code child, or `lpws serve --local`), as a
    registry-like entry; None when there is none or its pid is gone. Never downloads a binary."""
    from lp.lpc import binaries, registry, servers
    state = servers.local_state(folder)
    try:
        with open(_ms_os.path.join(state, "server.json"), "rb") as f:
            v = _ms_json.loads(f.read() or b"{}")
        pid, port = int(v["pid"]), int(v["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if registry.folder_of(v.get("root") or "") != folder or not registry.pid_alive(pid):
        return None
    try:
        b = binaries.cached("lpws")
    except Exception:
        b = None
    return {"pid": pid, "port": port, "state": state, "bin": b, "kind": "code", "folder": folder}


def stop_local_code(folder, wait=5.0):
    """Stop this computer's lpws "code" server of folder before the move (modes: before push_state), so it saves its terminals
    and chats and no stale chat index writes over the state later. Finds lpc's registry entry, or the hub's code child by its
    server.json. A clean stop first (lpws /api/stop: terminals saved, server.json removed), else SIGTERM of
    that pid only. True when one was running and is gone; False when none ran. No-op on a folder that isn't running."""
    from lp.lpc import registry, servers
    folder = registry.folder_of(folder)
    e = registry.read(folder, "code")
    if not (e and registry.pid_alive(e.get("pid"))):
        e = _ms_hub_child(folder)
    if not (e and registry.pid_alive(e.get("pid"))):
        registry.remove(folder, "code")                         # a dead entry: drop it so nothing adopts it
        return False
    e = dict(e, _file=registry.state_file(folder, "code"))
    if not registry.clean_stop(e, wait):
        registry.stop_entry(e, wait)
    registry.remove(folder, "code")
    return not registry.pid_alive(e.get("pid"))


def start_local_code(folder):
    """Start this computer's lpws "code" server of folder after pull_state (modes, when the hub isn't running), the way
    `lpc code . --no-open` does (servers.ensure): no browser, and a running one is reused (the hub's DELETE /api/ws/remote may
    have started it already). Refused while the workspace is frozen (moved.json). Returns {port, pid, reused}."""
    from lp.lpc import servers
    if _ms_os.path.lexists(_ms_os.path.join(state_dir(folder), LOCK)):
        raise MoveStateError("this workspace still runs on a GPU (moved.json): pull_state or unfreeze first")
    e, reused = servers.ensure(folder, "code")
    return {"port": e.get("port"), "pid": e.get("pid"), "reused": bool(reused)}


# ==================================================================== end move-state




# ================================================================== move-forward (M17-move-forward) ==================
# start_remote_hub / Forward / hand_off / hand_back (+ ai_env, sign_in_remote, stop_remote_hub, update_sync, connect,
# teardown). Everything below this
# line is move-forward's; move-install and move-state own the functions above.
#
# Secrets: the remote hub's one-time pair token and the lphub cookies (remote and local) live only in memory. They never
# go into a process argv (ps), a URL, a log line or an exception message; RemoteHub.__repr__ hides them.

HUB_LINE = "LogicPacks is open: "
_MARK = "LPCMOVE-"
START_TIMEOUT = 90          # ssh + `lpc .` on the box (lpc itself waits up to 15 s for its hub)


class MoveError(Exception):
    pass


class RemoteHub:
    """The hub `lpc .` started on the box: .port, .pid, .key (one-time pair token; after sign_in_remote the lphub cookie
    value). `port, key = hub` unpacks."""

    def __init__(self, port, key, pid=None):
        self.port, self.key, self.pid = int(port), key, pid
        self.cookie = None
        self.folder = None          # the folder's absolute path on the box (lpc's JSON "folder")

    def stop(self):
        """stop_remote_hub for this hub (start_remote_hub sets .remote)."""
        return stop_remote_hub(self.remote, self) if getattr(self, "remote", None) is not None else False

    def __iter__(self):
        return iter((self.port, self.key))

    def __repr__(self):
        return "RemoteHub(port=%d, pid=%s, key=<hidden>, signed_in=%s)" % (self.port, self.pid, bool(self.cookie))


def _remote_path(d):
    """A shell word for remote_dir: ~/x and relative paths are under $HOME, absolute ones stay."""
    import shlex
    d = (d or "").strip() or "~"
    if d == "~":
        return '"$HOME"'
    if d.startswith("~/"):
        d = d[2:]
    elif d.startswith("/"):
        return shlex.quote(d)
    return '"$HOME"/' + shlex.quote(d.rstrip("/"))


def _start_script(remote_dir):
    # Which lpc: move-install's venv, the pip --user one, ~/.local/bin, then an lpc on PATH that is not CUPS's printer
    # command (/usr/sbin/lpc, lp/lpc/clash.py). Console scripts only: `python -m lp.lpc` run in the folder would import a
    # project's own lp/ package first.
    # lpc starts `lpws hub` detached in its own session (cmd_hub.open_hub), so it outlives this ssh; nohup on top for a
    # box whose sshd sends HUP to the whole group. The pair link goes to a shell variable, never a file on the box.
    return (
        "d=%s; mkdir -p \"$HOME/.lpc-move\"; L=; "
        "for c in \"$HOME/.lpc-venv/bin/lpc\" \"$( (cd / && python3 -m site --user-base) 2>/dev/null)/bin/lpc\" \"$HOME/.local/bin/lpc\"; do "
        "[ -z \"$L\" ] && [ -x \"$c\" ] && L=\"$c\"; done; "
        "if [ -z \"$L\" ]; then L=$(command -v lpc 2>/dev/null || true); case \"$L\" in /usr/sbin/*|/sbin/*) L=;; esac; fi; "
        "set --; [ -n \"$L\" ] && set -- \"$L\"; "
        "[ $# -gt 0 ] || { echo %sERR no lpc on the box; exit 7; }; "
        "cd \"$d\" 2>/dev/null && cd \"$(pwd -P)\" || { echo %sERR no folder on the box; exit 7; }; "
        "o=$(LPC_NO_BROWSER=1 LP_NO_BROWSER=1 nohup \"$@\" . --no-open --json 2>\"$HOME/.lpc-move/hub.err\" </dev/null); rc=$?; "
        "echo %sOUT; printf '%%s\\n' \"$o\"; echo %sHUB; cat \"${LP_HOME:-$HOME/.logicpacks}/hub/hub.json\" 2>/dev/null; echo; "
        "echo %sRC $rc; [ $rc -eq 0 ] || tail -n 3 \"$HOME/.lpc-move/hub.err\" 2>/dev/null"
    ) % (_remote_path(remote_dir), _MARK, _MARK, _MARK, _MARK, _MARK)


def _section(text, name):
    tag = _MARK + name
    if tag not in text:
        return ""
    rest = text.split(tag, 1)[1]
    nxt = rest.find(_MARK)
    return (rest if nxt < 0 else rest[:nxt]).strip()


def _token_from(url):
    frag = url.split("#", 1)[1] if "#" in url else ""
    for kv in frag.split("&"):
        k, _, v = kv.partition("=")
        if k == "token" and v:
            return v
    return None


def _parse_start(text):
    """RemoteHub from the start script's output; MoveError (never with the token in it) otherwise."""
    import json
    err = _section(text, "ERR")
    if err or (_MARK + "ERR") in text:
        raise MoveError("cannot start lpc on the GPU: %s" % (err.splitlines()[0] if err else "unknown error"))
    url = folder = None
    for ln in _section(text, "OUT").splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                v = json.loads(ln) or {}
                url = v.get("url") or url
                folder = v.get("folder") or folder
            except ValueError:
                pass
        elif ln.startswith(HUB_LINE):
            url = ln[len(HUB_LINE):].strip()
        elif ln.startswith("lpc ") and "http://" in ln:
            url = ln[ln.index("http://"):].strip()
    hub = {}
    try:
        hub = json.loads(_section(text, "HUB") or "{}")
    except ValueError:
        pass
    port = hub.get("port") if isinstance(hub, dict) else None
    tok = _token_from(url or "")
    if not port and url:
        try:
            port = int(url.split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[1])
        except (IndexError, ValueError):
            port = None
    if not port or not tok:
        tail = _section(text, "RC").splitlines()[1:]
        why = "the hub did not start" if not port else "no sign-in link from lpc"
        raise MoveError("cannot start lpc on the GPU: %s%s" % (why, (" (%s)" % tail[-1].strip()) if tail else ""))
    h = RemoteHub(port, tok, pid=hub.get("pid") if isinstance(hub, dict) else None)
    h.folder = folder
    return h


# AI keys the remote lpws uses, by the names lpws reads (local.rs providers(), main.rs key0 / env_key)
AI_ENV_NAMES = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_OPENAI_BASE_URL", "OPENROUTER_API_KEY",
                "OPENROUTER_BASE_URL", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_OPENAI_BASE_URL", "LPWS_AI_BASE_URL",
                "LPWS_AI_KEY", "LPWS_AI_MODELS", "LPWS_AI_NAME", "LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL", "LP_AI_ACCOUNT")
_AI_IDS = {"openai": ("OPENAI_API_KEY", "OPENAI_BASE_URL"), "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_OPENAI_BASE_URL"),
           "openrouter": ("OPENROUTER_API_KEY", "OPENROUTER_BASE_URL"), "gemini": ("GEMINI_API_KEY", "GEMINI_OPENAI_BASE_URL")}


def _env_file(path):
    """KEY=VALUE lines of a small env file (lpws's env_key style), {} when unreadable."""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read(1 << 16).splitlines():
                k, eq, v = ln.strip().partition("=")
                if eq and k.strip():
                    out[k.strip()] = v.strip().strip("'\"")
    except (OSError, UnicodeDecodeError):
        pass
    return out


def ai_env(local_folder=None, only=None):
    """{NAME: value} of the AI keys this workspace uses, to become env of the remote lpws. only: the provider ids the
    workspace uses (move-state's push_state "providers": the default model's + the carried chats'; "logicpacks"/"credits"
    for LogicPacks credits, "custom" for an LPWS_AI_* endpoint). None or empty: {} (never every configured provider by
    default; lead decision). Sources, for the kept providers: this process's env (the AI
    names only), ~/.logicpacks/ws/ai.json providers (over the env, as lpws does), the folder's state ai.env, then lpc's
    LogicPacks credits (account.credentials("agent").env("lpws")) when no LogicPacks key is there yet. Local providers
    (ollama, lmstudio) are left out. Never logged."""
    if not only:
        return {}
    import json
    import os
    import re
    env = {k: os.environ[k].strip() for k in AI_ENV_NAMES if (os.environ.get(k) or "").strip()}
    lp = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    try:
        with open(os.path.join(lp, "ws", "ai.json"), encoding="utf-8") as f:
            cfg = json.loads(f.read() or "{}")
    except (OSError, ValueError):
        cfg = {}
    custom = False
    for e in (cfg.get("providers") or []) if isinstance(cfg, dict) else []:
        if not isinstance(e, dict) or not str(e.get("key") or "").strip():
            continue
        pid, key, base = str(e.get("id") or ""), str(e["key"]).strip(), str(e.get("base") or "").strip()
        if pid in ("ollama", "lmstudio"):
            continue
        if pid in _AI_IDS:
            kn, bn = _AI_IDS[pid]
            env[kn] = key
            if base:
                env[bn] = base
        elif base and not custom:                   # one custom OpenAI-compatible endpoint through LPWS_AI_*
            custom = True
            env.update({"LPWS_AI_BASE_URL": base, "LPWS_AI_KEY": key, "LPWS_AI_NAME": str(e.get("name") or pid or "Custom")})
            if isinstance(e.get("models"), list) and e["models"]:
                env["LPWS_AI_MODELS"] = ",".join(str(m) for m in e["models"])
    credits = bool({"logicpacks", "credits"} & set(only))
    if credits and local_folder and "LOGICPACKS_API_KEY" not in env:
        try:
            from ...lpc import servers
            f = _env_file(os.path.join(servers.local_state(local_folder), "ai.env"))
            for k in ("LOGICPACKS_API_KEY", "LP_AI_ACCOUNT"):
                if f.get(k):
                    env[k] = f[k]
        except Exception:
            pass
    if credits and "LOGICPACKS_API_KEY" not in env:
        try:
            from ...lpc import account
            if account.signed_in():                 # signed out: no credits (and no API probe started)
                env.update(account.credentials("agent").env("lpws"))
        except Exception:
            pass
    keep = set()
    for pid in only:
        keep.update(_AI_IDS.get(pid, ()))
        if pid in ("logicpacks", "credits"):
            keep.update(("LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL", "LP_AI_ACCOUNT"))
        if pid == "custom":
            keep.update(k for k in AI_ENV_NAMES if k.startswith("LPWS_AI_"))
        if pid == "gemini":
            keep.add("GOOGLE_API_KEY")
    env = {k: v for k, v in env.items() if k in keep}
    ok = re.compile(r"^[A-Z_][A-Z0-9_]*$")
    return {k: v for k, v in env.items() if ok.match(k) and isinstance(v, str) and v and "\n" not in v and "\0" not in v}


def _start_input(remote_dir, env):
    """The script start_remote_hub sends on ssh's STDIN (`sh -s`): the AI keys as exports (shell builtins: never an argv,
    never a file or history on the box), then _start_script."""
    import shlex
    lines = ["unset HISTFILE"]
    for k in sorted(env or {}):
        lines.append("export %s=%s" % (k, shlex.quote(env[k])))
    return "\n".join(lines) + "\n" + _start_script(remote_dir) + "\n"


def start_remote_hub(remote, remote_dir, env=None, local_folder=None):
    """Start `lpc . --no-open` in remote_dir on the box (nohup, detached; cwd = `pwd -P` of it, so the remote lpws hashes
    the same state folder move-state pushed) and return a RemoteHub (port, key = its one-time pair token; unpacks as
    `port, key`; .stop()). env: the AI keys for the remote lpws (ai_env(folder, only=providers); None: none); they go over
    ssh STDIN only.
    Run it after push_state. The key and env values are kept in memory only. Owner: move-forward."""
    import subprocess
    from .. import keys
    env = env or {}
    argv = keys.ssh_cmd() + ["-T"] + keys.opts(remote.conn, remote.rid, batch=True) + ["sh -s"]
    try:
        r = subprocess.run(argv, input=_start_input(remote_dir, env), capture_output=True, text=True, timeout=START_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise MoveError("lpc on the GPU did not start within %d s" % START_TIMEOUT)
    except OSError as e:
        raise MoveError("cannot reach the GPU over ssh: %s" % e)
    if r.returncode != 0 and _MARK + "OUT" not in (r.stdout or ""):
        raise MoveError("cannot start lpc on the GPU: %s" % (
            _section(r.stdout or "", "ERR") or ((r.stderr or "").strip().splitlines() or ["ssh exit %d" % r.returncode])[-1]))
    hub = _parse_start(r.stdout or "")
    hub.remote = remote
    return hub


def stop_remote_hub(remote, hub=None):
    """Stop the remote lpws before pull_state: the hub (its pid from `hub`, else from the box's hub.json; only while that pid
    is still an lpws hub; it stops its children on TERM), then any `lpws serve` left for the folder. True when a hub was
    stopped."""
    import shlex
    from .. import keys
    pid = int(hub.pid) if hub is not None and getattr(hub, "pid", None) else 0
    folder = getattr(hub, "folder", None) or ""
    cmd = ("p=%d; [ \"$p\" -gt 0 ] || p=$(sed -n 's/.*\"pid\": *\\([0-9][0-9]*\\).*/\\1/p' "
           "\"${LP_HOME:-$HOME/.logicpacks}/hub/hub.json\" \"$HOME/.logicpacks/hub/hub.json\" 2>/dev/null | head -n 1); p=${p:-0}; "
           "r=gone; c=$(ps -p $p -o args= 2>/dev/null || true); case \"$c\" in *lpws*hub*) kill $p; "
           "i=0; while kill -0 $p 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done; "
           "kill -0 $p 2>/dev/null && kill -9 $p; r=stopped;; esac; "
           "f=%s; if [ -n \"$f\" ]; then for q in $(ps -eo pid=,args= 2>/dev/null | awk -v f=\"--root $f\" "
           "'index($0, \"lpws\") && index($0, \" serve \") && index($0, f) {print $1}'); do kill $q 2>/dev/null; done; fi; "
           "echo $r") % (pid, shlex.quote(folder))
    try:
        r = keys.run(remote.conn, remote.rid, cmd, timeout=30)
    except Exception:
        return False
    return "stopped" in (r.stdout or "")


# ------------------------------------------------------------------ HTTP (raw, Host chosen by the caller)
def _http(port, method, path, body=None, host_port=None, cookie=None, timeout=5.0, headers=None):
    """(status, headers lower-cased -> [values], body bytes); (0, {}, b"") when nothing answers."""
    import http.client
    import json
    data = json.dumps(body).encode() if body is not None else b""
    h = {"Host": "127.0.0.1:%d" % int(host_port or port), "X-LP-Hub": "1", "Content-Type": "application/json",
         "Content-Length": str(len(data)), "Connection": "close"}
    if cookie:
        h["Cookie"] = cookie
    h.update(headers or {})
    c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        hd = {}
        for k, v in r.getheaders():
            hd.setdefault(k.lower(), []).append(v)
        return r.status, hd, r.read()
    except (OSError, http.client.HTTPException):
        return 0, {}, b""
    finally:
        c.close()


def _pair_cookie(port, token, host_port=None):
    """POST /api/pair {token} -> the lphub cookie ("lphub=id.secret"), or None."""
    st, hd, _ = _http(port, "POST", "/api/pair", {"token": token}, host_port=host_port)
    if st != 200:
        return None
    for sc in hd.get("set-cookie", []):
        kv = sc.split(";", 1)[0].strip()
        if kv.startswith("lphub=") and len(kv) > 6:
            return kv
    return None


def sign_in_remote(forward, hub):
    """Trade the remote hub's one-time pair token for its lphub cookie, through the forward (Host = the remote port, so the
    remote hub's host_ok accepts it). Sets hub.cookie and hub.key to the cookie value; returns hub."""
    if hub.cookie:
        return hub
    ck = _pair_cookie(forward.local_port, hub.key, host_port=hub.port)
    if not ck:
        raise MoveError("the hub on the GPU did not accept its sign-in link (it lasts 2 min; start it again)")
    hub.cookie = ck
    hub.key = ck.split("=", 1)[1]
    forward.hub = hub                           # the forward's keep-alive signs in with it
    return hub


# ------------------------------------------------------------------ Forward
def _port_free(p):
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", int(p)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _pick_port(want, taken=()):
    """`want` when free here (same number both sides: host_ok and cookies just work), else any free port."""
    if want and int(want) not in taken and _port_free(want):
        return int(want)
    from ...lpc import registry
    for _ in range(20):
        p = registry.free_port()
        if p not in taken:
            return p
    raise MoveError("no free local port for the forward")


def _connects(p, timeout=0.3):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", int(p)), timeout=timeout):
            return True
    except OSError:
        return False


class Forward:
    """ssh -N -L 127.0.0.1:<local>:127.0.0.1:<remote> (ExitOnForwardFailure, ServerAliveInterval), watched by a thread that
    starts it again when it drops. .url, .local_port, .ports {remote: local}, add_port(remote) -> local, close() (kills only
    its own ssh, by its pid). local_port 0: the same number as the remote when free, else any free one. Owner: move-forward."""

    READY_S = 20.0
    ALIVE_S = 15
    KEEPALIVE_S = 300           # a signed-in GET /healthz relayed to the folder's code child (X-LP-Ws): neither the remote
                                # hub's 120-min nor the child's 30-min idle stop fires while the rental runs (about 1 KB per
                                # 5 min; lp-guard counts network activity only from 1 MB/min, so the rental's idle stop stays)

    def __init__(self, remote, remote_port, local_port=0):
        import threading
        self.remote = remote
        self.remote_port = int(remote_port)
        self.local_port = int(local_port) if local_port else _pick_port(self.remote_port)
        self.ports = {self.remote_port: self.local_port}
        self.restarts = 0
        self.kept = 0               # keep-alive GETs answered 200
        self.hub = None             # set by sign_in_remote: the RemoteHub whose cookie the keep-alive uses
        self.proc = None
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._gen = 0
        try:
            self._start()
        except BaseException:
            self.close()
            raise
        self._th = threading.Thread(target=self._watch, name="lpc-move-forward", daemon=True)
        self._th.start()
        self._ka = threading.Thread(target=self._keepalive, name="lpc-move-keepalive", daemon=True)
        self._ka.start()

    def _keepalive(self):
        while not self._closed.wait(self.KEEPALIVE_S):
            h = self.hub
            if h is None or not h.cookie or not self.alive():
                continue
            if self.keep_once() == 200:
                self.kept += 1

    def keep_once(self):
        """One keep-alive: GET /healthz through the forward with X-LP-Ws (the pct-encoded remote folder), so the hub relays
        it to that folder's code child (M17-hub). The HTTP status, 0 when nothing answered."""
        from urllib.parse import quote
        h = self.hub
        if h is None or not h.cookie:
            return 0
        extra = {"X-LP-Ws": quote(h.folder, safe="/")} if h.folder else {}
        return _http(self.local_port, "GET", "/healthz", host_port=h.port, cookie=h.cookie, timeout=10, headers=extra)[0]

    @property
    def url(self):
        return "http://127.0.0.1:%d/" % self.local_port

    @property
    def pid(self):
        p = self.proc
        return p.pid if p else None

    def argv(self):
        from .. import keys
        a = keys.ssh_cmd() + ["-N"]
        for r, l in sorted(self.ports.items()):
            a += ["-L", "127.0.0.1:%d:127.0.0.1:%d" % (l, r)]
        # first -o wins in ssh: these beat keys.opts' ServerAliveInterval=30
        a += ["-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=%d" % self.ALIVE_S, "-o", "ServerAliveCountMax=3"]
        return a + keys.opts(self.remote.conn, self.remote.rid, batch=True)

    def _spawn(self):
        import subprocess
        import tempfile
        err = tempfile.TemporaryFile()
        p = subprocess.Popen(self.argv(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                             start_new_session=True)
        p._lpc_err = err
        return p

    @staticmethod
    def _err_tail(p):
        f = getattr(p, "_lpc_err", None)
        if not f:
            return ""
        try:
            f.seek(0)
            t = f.read().decode("utf-8", "replace").strip().splitlines()
            return t[-1] if t else ""
        except (OSError, ValueError):
            return ""

    def _start(self):
        """Start ssh and wait until every local port accepts. MoveError after 3 tries."""
        import time
        last = ""
        for _ in range(3):
            if self._closed.is_set():
                raise MoveError("forward closed")
            with self._lock:
                self._kill(self.proc)
                self.proc = self._spawn()
                p = self.proc
            t0 = time.time()
            while time.time() - t0 < self.READY_S and not self._closed.is_set():
                if p.poll() is not None:
                    break
                if all(_connects(l) for l in self.ports.values()):
                    return
                time.sleep(0.05)
            last = self._err_tail(p) or ("ssh exited %s" % p.poll() if p.poll() is not None else "no answer in %ds" % self.READY_S)
            self._kill(p)
        raise MoveError("cannot forward the GPU's lpc to this computer: %s" % last)

    def _watch(self):
        import time
        quick = 0
        while not self._closed.is_set():
            with self._lock:
                p, gen = self.proc, self._gen
            if p is None:
                return
            t0 = time.time()
            p.wait()
            if self._closed.is_set():
                return
            with self._lock:
                if gen != self._gen:          # add_port restarted it on purpose
                    continue
            quick = quick + 1 if time.time() - t0 < 60 else 0
            self._closed.wait(min(30, 2 ** min(quick, 5) - 1 if quick else 0.5))
            if self._closed.is_set():
                return
            try:
                with self._lock:
                    self._start()
                    self._gen += 1
                    self.restarts += 1
            except MoveError:
                pass                           # the next round tries again (the box may be rebooting)

    def add_port(self, remote_port):
        """Optional (the hub proxies everything through the remote hub port): forward one more remote port on the same ssh; its local port (same number when free)."""
        remote_port = int(remote_port)
        with self._lock:
            if remote_port in self.ports:
                return self.ports[remote_port]
            self.ports[remote_port] = _pick_port(remote_port, taken=set(self.ports.values()))
            self._gen += 1
            self._start()
            return self.ports[remote_port]

    def alive(self):
        p = self.proc
        return bool(p and p.poll() is None)

    @staticmethod
    def _kill(p):
        if not p or p.poll() is not None:
            if p is not None:
                try:
                    p._lpc_err.close()
                except (AttributeError, OSError):
                    pass
            return
        import subprocess
        try:
            p.terminate()
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass
        try:
            p._lpc_err.close()
        except (AttributeError, OSError):
            pass

    def close(self):
        self._closed.set()
        with self._lock:
            p, self.proc = self.proc, None
        self._kill(p)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


# ------------------------------------------------------------------ the local hub (lpws hub, M17-hub's /api/ws/remote)
_local = {}                                    # hub pid -> "lphub=..." (this process only)


def _hub_dir():
    """The local hub's folder (hub.json, auth.json): $LP_HOME/hub when LP_HOME is set, else ~/.logicpacks/hub (M17-hub's rule)."""
    import os
    from ...lpc import cmd_hub
    lp = os.environ.get("LP_HOME")
    return os.path.join(lp, "hub") if lp else cmd_hub.hub_dir()


def _local_hub():
    """{"pid", "port"} of the live local hub, or None (as cmd_hub.live_hub, in _hub_dir())."""
    import json
    import os
    from ...lpc import registry
    try:
        with open(os.path.join(_hub_dir(), "hub.json"), "rb") as f:
            v = json.loads(f.read() or b"{}")
        pid, port = int(v["pid"]), int(v["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not registry.pid_alive(pid):
        return None
    st, body = registry.http_get(port, "/healthz", timeout=0.5)
    return {"pid": pid, "port": port} if st == 200 and b'"hub":true' in body.replace(b" ", b"") else None


NO_REMOTE_WS = "this LogicPacks page can't host a moved workspace yet; run `lpc update` (needs binaries 0.1.1)"


def hub_refusal():
    """None when the local hub can take a moved workspace, else why not (plain words). Asked before anything is rented or
    copied: the hub's /healthz says "remote_ws": 1 from binaries 0.1.1 on (older ones answer 404 to POST /api/ws/remote)."""
    import json
    from ...lpc import registry
    h = _local_hub()
    if not h:
        return "the LogicPacks page is not running here (lpc . starts it)"
    st, body = registry.http_get(h["port"], "/healthz", timeout=1.0)
    try:
        v = json.loads(body or b"{}") if st == 200 else {}
    except ValueError:
        v = {}
    return None if isinstance(v, dict) and v.get("remote_ws") == 1 else NO_REMOTE_WS


def _local_cookie(h, fresh=False):
    """Sign in to the local hub the existing way: `lpws pair --state <hub dir>` (its own lock) -> POST /api/pair."""
    import subprocess
    from ...lpc import binaries
    if not fresh and h["pid"] in _local:
        return _local[h["pid"]]
    try:
        b = binaries.resolve("lpws", quiet=True)
        r = subprocess.run([b, "pair", "--state", _hub_dir(), "--label", "lpc gpu move", "--ttl", "60"],
                           capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired, binaries.BinError) as e:
        raise MoveError("cannot sign in to the LogicPacks page: %s" % e)
    out = r.stdout.decode("utf-8", "replace").strip().splitlines() if r.returncode == 0 else []
    tok = out[-1].strip() if out else ""
    if not tok:
        raise MoveError("cannot sign in to the LogicPacks page (lpws pair exited %d)" % r.returncode)
    ck = _pair_cookie(h["port"], tok)
    if not ck:
        raise MoveError("the LogicPacks page did not accept lpc's sign-in")
    _local[h["pid"]] = ck
    return ck


def _hub_call(method, body):
    """(status, json or {}) of one /api/ws/remote call; None when no local hub runs."""
    import json
    h = _local_hub()
    if not h:
        return None
    st, _, b = _http(h["port"], method, "/api/ws/remote", body, cookie=_local_cookie(h))
    if st == 401:                              # the hub restarted its clients: sign in once more
        st, _, b = _http(h["port"], method, "/api/ws/remote", body, cookie=_local_cookie(h, fresh=True))
    try:
        v = json.loads(b or b"{}")
    except ValueError:
        v = {}
    return st, v if isinstance(v, dict) else {}


def hand_off(ws_id, forward, rec, hub=None, remote_dir=None, sync=None, chat=None):
    """Tell the local hub this workspace now runs on the GPU: POST /api/ws/remote {ws, url, remote_port, key, remote_dir, gpu,
    price_per_hour, stop, rental[, sync][, chat]}. "stop" is display text (the hub builds its own stop argv from "rental"). ws_id: the workspace folder (absolute path, the hub's recents key). hub: the
    RemoteHub (signed in here through the forward when it is not yet). The key goes only in the body. Returns the hub's
    answer; MoveError when there is no local hub or it refuses, and then the forward is closed (no ssh -N left behind).
    Owner: move-forward (+ M17-hub's endpoint)."""
    try:
        return _hand_off(ws_id, forward, rec, hub, remote_dir, sync, chat)
    except BaseException:
        forward.close()
        raise


def _hand_off(ws_id, forward, rec, hub, remote_dir, sync, chat):
    if hub is not None and not hub.cookie:
        sign_in_remote(forward, hub)
    if remote_dir is None and hub is not None:
        remote_dir = hub.folder
    body = {"ws": ws_id, "url": forward.url, "remote_port": forward.remote_port,
            "key": (hub.key if hub is not None else None),
            "gpu": rec.get("gpu"), "price_per_hour": rec.get("dph", rec.get("price_per_hour")),
            "stop": "lpc gpu stop %s" % rec["id"], "rental": rec["id"], "remote_dir": remote_dir}
    if sync is not None:
        body["sync"] = sync
    if chat:
        body["chat"] = str(chat)             # the page opens the moved workspace at #chat=<id> (move-state's chat id)
    got = _hub_call("POST", body)
    if got is None:
        raise MoveError("the LogicPacks page is not running here (lpc . starts it)")
    st, v = got
    if st != 200:
        # 404: a hub without the endpoint (binaries older than 0.1.1; hub_refusal asks before renting, this is the fallback)
        why = NO_REMOTE_WS if st == 404 else (v.get("error") or "HTTP %d" % st)
        raise MoveError("the LogicPacks page did not take the workspace: %s" % why)
    return v


def update_sync(ws_id, sync):
    """Re-POST {ws, sync}: the hub updates only the badge (SyncLoop status). True when it took it."""
    try:
        got = _hub_call("POST", {"ws": ws_id, "sync": sync})
    except MoveError:
        return False
    return bool(got and got[0] == 200)


def hand_back(ws_id):
    """DELETE /api/ws/remote {ws}: the local hub shows the local workspace again. True when the hub took it; False when no
    hub runs or it had nothing for ws_id (nothing to hand back)."""
    try:
        got = _hub_call("DELETE", {"ws": ws_id})
    except MoveError:
        return False
    return bool(got and got[0] == 200)


def connect(remote, remote_dir, ws_id, rec, sync=None, chat=None, env=None):
    """The whole --move switch after files + state are on the box (after push_state): start_remote_hub (AI keys over stdin),
    Forward, hand_off. (hub, forward) on
    success; on any failure the forward is closed and the remote hub stopped before the error goes up."""
    hub = start_remote_hub(remote, remote_dir, env=env, local_folder=ws_id)
    fwd = None
    try:
        fwd = Forward(remote, hub.port)
        hand_off(ws_id, fwd, rec, hub=hub, sync=sync, chat=chat)
        return hub, fwd
    except BaseException:
        if fwd is not None:
            fwd.close()
        stop_remote_hub(remote, hub)
        raise


def teardown(ws_id, remote, forward, hub, pull_back=None):
    """--move stop order (move-state's rule: the remote lpws is stopped before pull_state): hand_back (the local hub shows
    the local workspace again), stop the remote hub and its lpws, close the forward, then pull_back() (files + state).
    Every step runs even when one before failed; the rental stop is the caller's, after this. Returns
    {"handed_back", "hub_stopped", "pulled", "errors": [...]}."""
    res = {"handed_back": False, "hub_stopped": False, "pulled": None, "errors": []}
    try:
        res["handed_back"] = hand_back(ws_id)
    except Exception as e:
        res["errors"].append("hand back: %s" % e)
    try:
        res["hub_stopped"] = stop_remote_hub(remote, hub)
    except Exception as e:
        res["errors"].append("remote hub: %s" % e)
    finally:
        if forward is not None:
            forward.close()
    try:
        if pull_back:
            res["pulled"] = pull_back()
    except Exception as e:
        res["errors"].append("bring back: %s" % e)
    return res
