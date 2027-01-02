"""lp.uvboot: uv on demand for the hub's Python / Jupyter tiles. No network: a local fake release server only."""
import hashlib
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import types
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _pytest_lite as pytest  # noqa: E402  (the suite is plain unittest; see tests/_pytest_lite.py)

from lp import uvboot  # noqa: E402

posix_only = pytest.mark.skipif(os.name == "nt", reason="fake uv is a #! script")

FAKE_UV = b"#!/bin/sh\necho uv 0.14.0\n"
FAKE_UVX = b"#!/bin/sh\necho fake-uvx\n"


# ---------------------------------------------------------------- helpers

def targz(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def mkzip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def sha(b):
    return hashlib.sha256(b).hexdigest()


class FakeReleases:
    """Serves {path: bytes} on 127.0.0.1 and records every request path."""

    def __init__(self, files):
        self.files = files
        self.hits = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits.append(self.path)
                body = outer.files.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d/rel" % self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def set_platform(monkeypatch, system, machine):
    monkeypatch.setattr(uvboot, "platform", types.SimpleNamespace(system=lambda: system, machine=lambda: machine))


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "lphome"
    monkeypatch.setenv("LP_HOME", str(h))
    empty = tmp_path / "emptypath"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))   # no uv on PATH unless a test puts one there
    monkeypatch.delenv("LP_UV_URL_BASE", raising=False)
    monkeypatch.setattr(uvboot, "_VERSION_CACHE", {})
    return h


@pytest.fixture
def server():
    made = []

    def make(files):
        s = FakeReleases(files)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


def bin_listing(home):
    b = home / "bin"
    return sorted(os.listdir(b)) if b.exists() else []


# ---------------------------------------------------------------- platform / names

def test_targets_and_windows_names(monkeypatch):
    set_platform(monkeypatch, "Darwin", "arm64")
    assert uvboot.PINNED[uvboot.target()][0] == "uv-aarch64-apple-darwin.tar.gz"
    set_platform(monkeypatch, "Darwin", "x86_64")
    assert uvboot.PINNED[uvboot.target()][0] == "uv-x86_64-apple-darwin.tar.gz"
    set_platform(monkeypatch, "Linux", "x86_64")
    assert uvboot.PINNED[uvboot.target()][0] == "uv-x86_64-unknown-linux-musl.tar.gz"
    set_platform(monkeypatch, "Linux", "aarch64")
    assert uvboot.PINNED[uvboot.target()][0] == "uv-aarch64-unknown-linux-musl.tar.gz"
    assert uvboot.exe_name("uv") == "uv"
    assert uvboot.venv_python("/x/.venv") == os.path.join("/x/.venv", "bin", "python")
    set_platform(monkeypatch, "Windows", "AMD64")
    assert uvboot.PINNED[uvboot.target()][0] == "uv-x86_64-pc-windows-msvc.zip"
    assert uvboot.exe_name("uv") == "uv.exe"
    assert uvboot.venv_python("C:/p/.venv") == os.path.join("C:/p/.venv", "Scripts", "python.exe")
    for _, (asset, digest) in uvboot.PINNED.items():
        assert len(digest) == 64 and int(digest, 16) >= 0 and asset.startswith("uv-")


def test_unsupported_platform(monkeypatch, home):
    set_platform(monkeypatch, "Plan9", "mips")
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_uv()
    assert e.value.code == 1 and "no pinned uv build" in str(e.value)


def test_url_base_env(monkeypatch):
    monkeypatch.delenv("LP_UV_URL_BASE", raising=False)
    assert uvboot.release_url("a.tgz") == uvboot.DEFAULT_URL_BASE + "/a.tgz"
    assert "/" + uvboot.UV_VERSION + "/" in uvboot.release_url("a.tgz")
    monkeypatch.setenv("LP_UV_URL_BASE", "http://mirror.test/x/")
    assert uvboot.release_url("a.tgz") == "http://mirror.test/x/a.tgz"


# ---------------------------------------------------------------- find / reuse

@posix_only
def test_find_uv_path_first_then_lp_bin(home, tmp_path, monkeypatch):
    assert uvboot.find_uv() is None
    b = home / "bin"
    b.mkdir(parents=True)
    mine = b / "uv"
    mine.write_bytes(FAKE_UV)
    mine.chmod(0o755)
    assert uvboot.find_uv() == str(mine)
    pdir = tmp_path / "onpath"
    pdir.mkdir()
    (pdir / "uv").write_bytes(FAKE_UV)
    (pdir / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", str(pdir))
    assert uvboot.find_uv() == str(pdir / "uv")


@posix_only
def test_non_executable_lp_bin_uv_is_ignored(home):
    b = home / "bin"
    b.mkdir(parents=True)
    (b / "uv").write_bytes(FAKE_UV)
    (b / "uv").chmod(0o644)
    assert uvboot.find_uv() is None


@posix_only
def test_ensure_reuses_existing_uv_without_download(home, server, monkeypatch, capsys):
    set_platform(monkeypatch, "Darwin", "arm64")
    srv = server({})
    monkeypatch.setenv("LP_UV_URL_BASE", srv.base)
    b = home / "bin"
    b.mkdir(parents=True)
    (b / "uv").write_bytes(FAKE_UV)
    (b / "uv").chmod(0o755)
    assert uvboot.ensure_uv() == str(b / "uv")
    assert srv.hits == []
    assert uvboot.main(["ensure", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": True, "cmd": "ensure", "uv": str(b / "uv"), "downloaded": False, "version": "0.14.0",
                   "bin_dir": str(b)}


# ---------------------------------------------------------------- download + verify

def _serve_asset(server, monkeypatch, system, machine, archive, pinned_sha=None):
    set_platform(monkeypatch, system, machine)
    key = uvboot.target()
    asset = uvboot.PINNED[key][0]
    pins = dict(uvboot.PINNED)
    pins[key] = (asset, pinned_sha or sha(archive))
    monkeypatch.setattr(uvboot, "PINNED", pins)
    srv = server({"/rel/" + asset: archive})
    monkeypatch.setenv("LP_UV_URL_BASE", srv.base)
    return srv, asset


def test_download_targz_good_sha(home, server, monkeypatch):
    arc = targz({"uv-aarch64-apple-darwin/uv": FAKE_UV, "uv-aarch64-apple-darwin/uvx": FAKE_UVX})
    srv, asset = _serve_asset(server, monkeypatch, "Darwin", "arm64", arc)
    seen = []
    path = uvboot.ensure_uv(progress=lambda d, t: seen.append((d, t)))
    assert path == os.path.join(str(home), "bin", "uv")
    with open(path, "rb") as f:
        assert f.read() == FAKE_UV
    assert os.access(path, os.X_OK)
    assert bin_listing(home) == ["uv", "uvx"]          # no temp folder left behind
    assert srv.hits == ["/rel/" + asset]
    assert seen and seen[-1] == (len(arc), len(arc))
    # second call: found, no second download
    assert uvboot.ensure_uv() == path
    assert len(srv.hits) == 1


def test_download_bad_sha_refused_and_nothing_left(home, server, monkeypatch):
    arc = targz({"uv-x86_64-unknown-linux-musl/uv": FAKE_UV})
    srv, _ = _serve_asset(server, monkeypatch, "Linux", "x86_64", arc, pinned_sha="0" * 64)
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_uv()
    assert "sha256 mismatch" in str(e.value) and e.value.code == 1
    assert not isinstance(e.value, uvboot.UvOffline)
    assert bin_listing(home) == []
    assert uvboot.find_uv() is None


def test_download_bad_sha_zip_refused(home, server, monkeypatch):
    arc = mkzip({"uv.exe": b"MZfake"})
    _serve_asset(server, monkeypatch, "Windows", "AMD64", arc, pinned_sha=sha(b"something else"))
    with pytest.raises(uvboot.UvError):
        uvboot.ensure_uv()
    assert bin_listing(home) == []


def test_download_zip_windows_names(home, server, monkeypatch):
    arc = mkzip({"uv.exe": b"MZfake-uv", "uvx.exe": b"MZfake-uvx", "uvw.exe": b"MZw"})
    srv, asset = _serve_asset(server, monkeypatch, "Windows", "AMD64", arc)
    assert asset == "uv-x86_64-pc-windows-msvc.zip"
    path = uvboot.ensure_uv()
    assert path == os.path.join(str(home), "bin", "uv.exe")
    with open(path, "rb") as f:
        assert f.read() == b"MZfake-uv"
    assert bin_listing(home) == ["uv.exe", "uvx.exe"]
    assert uvboot.find_uv() == path


def test_archive_without_uv_is_refused(home, server, monkeypatch):
    arc = targz({"uv-aarch64-apple-darwin/README": b"no binary here"})
    _serve_asset(server, monkeypatch, "Darwin", "arm64", arc)
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_uv()
    assert "has no uv" in str(e.value)
    assert bin_listing(home) == []


def test_http_404_is_failed_not_offline(home, server, monkeypatch):
    set_platform(monkeypatch, "Darwin", "arm64")
    srv = server({})
    monkeypatch.setenv("LP_UV_URL_BASE", srv.base)
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_uv()
    assert e.value.code == 1 and "HTTP 404" in str(e.value)
    assert bin_listing(home) == []


def test_offline_exit_3(home, monkeypatch, capsys):
    set_platform(monkeypatch, "Darwin", "arm64")
    monkeypatch.setenv("LP_UV_URL_BASE", "http://127.0.0.1:%d/rel" % free_port())
    with pytest.raises(uvboot.UvOffline) as e:
        uvboot.ensure_uv()
    assert e.value.code == 3 and str(e.value).startswith("offline:")
    capsys.readouterr()
    assert uvboot.main(["ensure", "--json"]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error"] == "offline" and "offline" in out["message"]
    assert uvboot.main(["--json", "ensure"]) == 3          # --json before the subcommand works too
    assert json.loads(capsys.readouterr().out)["error"] == "offline"
    assert uvboot.main(["ensure"]) == 3
    assert "offline" in capsys.readouterr().err
    assert bin_listing(home) == []


def test_offline_real_command(home, tmp_path):
    """The real `python -m lp.uvboot ensure` in a fresh process, release server unreachable -> exit 3, plain message."""
    env = dict(os.environ, LP_UV_URL_BASE="http://127.0.0.1:%d/rel" % free_port(), PYTHONPATH=ROOT)
    r = subprocess.run([sys.executable, "-m", "lp.uvboot", "ensure", "--json"], env=env, cwd=str(tmp_path),
                       capture_output=True, text=True, timeout=60)
    if r.returncode == 1 and "no pinned uv build" in r.stdout:
        pytest.skip("this machine has no pinned uv build")
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert json.loads(r.stdout)["error"] == "offline"
    r = subprocess.run([sys.executable, "-m", "lp.uvboot", "ensure"], env=env, cwd=str(tmp_path),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 3 and "offline" in r.stderr and r.stdout == ""


# ---------------------------------------------------------------- venv

FAKE_UV_SCRIPT = r'''#!{py}
import json, os, re, sys
if sys.argv[1:] == ["--version"]:
    print(os.environ.get("FAKE_UV_VERSION", "uv 0.14.0 (fake)"))
    sys.exit(0)
with open({log!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
venv = sys.argv[-1]
want = sys.argv[sys.argv.index("--python") + 1]
m = re.match(r"^(\d+\.\d+)", want)
if os.environ.get("FAKE_UV_FAIL"):
    sys.stderr.write(os.environ["FAKE_UV_FAIL"] + "\n")
    sys.exit(2)
os.makedirs(os.path.join(venv, "bin"), exist_ok=True)
with open(os.path.join(venv, "pyvenv.cfg"), "w") as f:
    f.write("home = /usr/bin\nuv = 0.0.0-fake\n" + ("version_info = %s.7\n" % m.group(1) if m else ""))
py = os.path.join(venv, "bin", "python")
if not os.path.exists(py):
    os.symlink({py!r}, py)
'''


@pytest.fixture
def fake_uv(home, tmp_path, monkeypatch):
    """A fake uv on PATH that records its argv (one JSON line per call) and makes a uv-style .venv."""
    pdir = tmp_path / "fakebin"
    pdir.mkdir()
    log = tmp_path / "uv-argv.log"
    uv = pdir / "uv"
    uv.write_text(FAKE_UV_SCRIPT.format(py=sys.executable, log=str(log)))
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(pdir) + os.pathsep + os.environ["PATH"])

    def calls():
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return types.SimpleNamespace(path=str(uv), calls=calls)


@posix_only
def test_venv_created_with_uv_and_reused(fake_uv, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    venv = uvboot.ensure_venv(str(proj))
    assert venv == str(proj / ".venv")
    assert fake_uv.calls() == [["venv", "--no-config", "--python", "3.12", venv]]
    assert uvboot.is_uv_venv(venv)
    assert uvboot.ensure_venv(str(proj)) == venv            # reused: uv not called again
    assert uvboot.ensure_venv(str(proj), python="3.12") == venv   # same X.Y asked: reused
    assert len(fake_uv.calls()) == 1
    assert uvboot.venv_version(venv) == "3.12.7"
    # a different X.Y asked explicitly: the uv-made venv is rebuilt with that version
    uvboot.ensure_venv(str(proj), python="3.11")
    assert fake_uv.calls()[-1] == ["venv", "--no-config", "--python", "3.11", "--clear", venv]
    assert uvboot.venv_version(venv) == "3.11.7"
    assert uvboot.ensure_venv(str(proj)) == venv            # no ask: whatever is there is kept
    assert len(fake_uv.calls()) == 2


@posix_only
def test_venv_json_reports_python_version(fake_uv, tmp_path, capsys):
    proj = tmp_path / "pv"
    proj.mkdir()
    assert uvboot.main(["venv", str(proj), "--python", "3.11", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["python_version"] == "3.11.7" and "note" not in out
    assert uvboot.main(["repl-argv", str(proj), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["python_version"] == "3.11.7"


@posix_only
def test_non_uv_venv_version_mismatch_reported_not_touched(fake_uv, tmp_path, capsys):
    proj = tmp_path / "pn"
    (proj / ".venv" / "bin").mkdir(parents=True)
    (proj / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.9.6\n")
    os.symlink(sys.executable, str(proj / ".venv" / "bin" / "python"))
    assert uvboot.main(["venv", str(proj), "--python", "3.12", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["python_version"] == "3.9.6" and "3.12" in out["note"]
    assert fake_uv.calls() == []


def test_major_minor_parsing():
    assert uvboot._major_minor("3.12") == "3.12"
    assert uvboot._major_minor("3.12.1") == "3.12"
    assert uvboot._major_minor("cpython@3.11") == "3.11"
    assert uvboot._major_minor("/usr/bin/python3") is None
    assert uvboot._major_minor(None) is None


@posix_only
def test_venv_python_version_passed(fake_uv, tmp_path):
    proj = tmp_path / "p2"
    proj.mkdir()
    uvboot.ensure_venv(str(proj), python="3.11")
    assert fake_uv.calls()[0][:4] == ["venv", "--no-config", "--python", "3.11"]


@posix_only
def test_working_non_uv_venv_is_reused_untouched(fake_uv, tmp_path):
    proj = tmp_path / "p3"
    (proj / ".venv" / "bin").mkdir(parents=True)
    (proj / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.9\n")
    os.symlink(sys.executable, str(proj / ".venv" / "bin" / "python"))
    assert uvboot.ensure_venv(str(proj)) == str(proj / ".venv")
    assert fake_uv.calls() == []
    assert (proj / ".venv" / "pyvenv.cfg").read_text() == "home = /usr/bin\nversion = 3.9\n"


@posix_only
def test_broken_non_uv_venv_left_alone(fake_uv, tmp_path):
    proj = tmp_path / "p4"
    (proj / ".venv").mkdir(parents=True)
    (proj / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (proj / ".venv" / "keep.txt").write_text("mine")
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_venv(str(proj))
    assert "leaving it alone" in str(e.value)
    assert fake_uv.calls() == []
    assert (proj / ".venv" / "keep.txt").read_text() == "mine"
    assert sorted(os.listdir(proj / ".venv")) == ["keep.txt", "pyvenv.cfg"]


@posix_only
def test_dot_venv_file_left_alone(fake_uv, tmp_path):
    proj = tmp_path / "p5"
    proj.mkdir()
    (proj / ".venv").write_text("not a dir")
    with pytest.raises(uvboot.UvError):
        uvboot.ensure_venv(str(proj))
    assert (proj / ".venv").read_text() == "not a dir" and fake_uv.calls() == []


@posix_only
def test_broken_uv_venv_rebuilt_with_clear(fake_uv, tmp_path):
    proj = tmp_path / "p6"
    (proj / ".venv").mkdir(parents=True)
    (proj / ".venv" / "pyvenv.cfg").write_text("home = /gone\nuv = 0.9.0\n")
    venv = uvboot.ensure_venv(str(proj))
    assert fake_uv.calls() == [["venv", "--no-config", "--python", "3.12", "--clear", venv]]
    assert os.path.isfile(uvboot.venv_python(venv))


@posix_only
def test_uv_failure_and_offline_mapping(fake_uv, tmp_path, monkeypatch, capsys):
    proj = tmp_path / "p7"
    proj.mkdir()
    monkeypatch.setenv("FAKE_UV_FAIL", "error: No interpreter found for Python 3.12 in managed installations")
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_venv(str(proj))
    assert e.value.code == 1 and "No interpreter found" in str(e.value)
    monkeypatch.setenv("FAKE_UV_FAIL", "error: Failed to download https://x: dns error: failed to lookup address")
    with pytest.raises(uvboot.UvOffline):
        uvboot.ensure_venv(str(proj))
    assert uvboot.main(["venv", str(proj), "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "offline"
    # the server answered with a 404: a failure, not offline
    monkeypatch.setenv("FAKE_UV_FAIL", "error: Failed to download https://x/cpython.tar.gz\n  Caused by: HTTP status "
                                       "client error (404 Not Found) for url (https://x/cpython.tar.gz)")
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_venv(str(proj))
    assert e.value.code == 1 and not isinstance(e.value, uvboot.UvOffline)


def test_venv_not_a_folder(home, tmp_path):
    with pytest.raises(uvboot.UvError):
        uvboot.ensure_venv(str(tmp_path / "missing"))
    assert uvboot.main(["venv", str(tmp_path / "missing")]) == 1


@posix_only
def test_venv_downloads_uv_when_missing(home, server, monkeypatch, tmp_path):
    """No uv anywhere: ensure_venv fetches the (fake, verified) release, then runs it."""
    log = tmp_path / "dl-uv.log"
    script = FAKE_UV_SCRIPT.format(py=sys.executable, log=str(log)).encode()
    arc = targz({"uv-aarch64-apple-darwin/uv": script})
    _serve_asset(server, monkeypatch, "Darwin", "arm64", arc)
    proj = tmp_path / "p8"
    proj.mkdir()
    venv = uvboot.ensure_venv(str(proj))
    assert os.path.isfile(uvboot.venv_python(venv))
    assert json.loads(log.read_text().splitlines()[0])[0] == "venv"
    assert bin_listing(home) == ["uv"]


@posix_only
def test_repl_argv_real_command(fake_uv, tmp_path):
    """The real `python -m lp.uvboot repl-argv DIR --json` and `venv DIR` in fresh processes, fake uv on PATH."""
    proj = tmp_path / "p9"
    proj.mkdir()
    env = dict(os.environ, PYTHONPATH=ROOT)
    r = subprocess.run([sys.executable, "-m", "lp.uvboot", "repl-argv", str(proj), "--json"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True and out["argv"] == [os.path.join(str(proj), ".venv", "bin", "python"), "-i"]
    r = subprocess.run([sys.executable, "-m", "lp.uvboot", "venv", str(proj)], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == str(proj / ".venv")
    assert len(fake_uv.calls()) == 1
    # the argv really starts an interactive python in that venv
    p = subprocess.run(out["argv"], input="print(6*7)\n", capture_output=True, text=True, timeout=60)
    assert "42" in p.stdout


REAL_UV = shutil.which("uv")


@posix_only
@pytest.mark.skipif(not REAL_UV, reason="no real uv on PATH")
def test_real_uv_makes_a_working_venv(tmp_path, monkeypatch):
    """End to end with the real uv (offline mode, this interpreter): the venv works and is reused."""
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uvcache"))
    proj = tmp_path / "real"
    proj.mkdir()
    py = os.path.realpath(sys.executable)
    venv = uvboot.ensure_venv(str(proj), python=py, uv=REAL_UV)
    assert uvboot.is_uv_venv(venv)
    r = subprocess.run([uvboot.venv_python(venv), "-c", "import sys; print(sys.prefix)"], capture_output=True, text=True)
    assert r.returncode == 0 and os.path.realpath(r.stdout.strip()) == os.path.realpath(venv)
    mtime = os.path.getmtime(os.path.join(venv, "pyvenv.cfg"))
    assert uvboot.ensure_venv(str(proj), python=py, uv=REAL_UV) == venv
    assert os.path.getmtime(os.path.join(venv, "pyvenv.cfg")) == mtime


# ---------------------------------------------------------------- review fixes: errors that are not "offline"

@posix_only
def test_unwritable_lp_home_gives_json_not_traceback(tmp_path, monkeypatch):
    """Local filesystem trouble (here an unwritable LP_HOME) -> one JSON object, exit 1, real command."""
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        empty = tmp_path / "emptypath"
        empty.mkdir()
        env = dict(os.environ, LP_HOME=str(ro / "lp"), PATH=str(empty), PYTHONPATH=ROOT,
                   LP_UV_URL_BASE="http://127.0.0.1:%d/rel" % free_port())
        r = subprocess.run([sys.executable, "-m", "lp.uvboot", "ensure", "--json"], env=env, cwd=str(tmp_path),
                           capture_output=True, text=True, timeout=60)
        if "no pinned uv build" in r.stdout:
            pytest.skip("this machine has no pinned uv build")
        assert r.returncode == 1, (r.stdout, r.stderr)
        out = json.loads(r.stdout)
        assert out["ok"] is False and out["error"] == "failed" and "could not install uv" in out["message"]
        assert "Traceback" not in r.stderr
    finally:
        ro.chmod(0o700)


def test_oserror_anywhere_in_main_is_json(home, monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(uvboot, "ensure_uv", boom)
    assert uvboot.main(["ensure", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error"] == "failed" and "No space left" in out["message"]


@posix_only
def test_replace_failure_is_uverror(home, server, monkeypatch):
    """e.g. uv.exe locked on Windows: os.replace fails -> UvError (exit 1), nothing half-installed."""
    arc = targz({"uv-aarch64-apple-darwin/uv": FAKE_UV})
    _serve_asset(server, monkeypatch, "Darwin", "arm64", arc)

    def locked(src, dst):
        raise PermissionError(13, "The process cannot access the file", dst)
    monkeypatch.setattr(uvboot.os, "replace", locked)
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_uv()
    assert e.value.code == 1 and "could not install uv" in str(e.value)
    assert bin_listing(home) == []


def test_bad_url_is_failed_not_offline(home, monkeypatch, capsys):
    set_platform(monkeypatch, "Darwin", "arm64")
    monkeypatch.setenv("LP_UV_URL_BASE", "htp://x")
    assert uvboot.main(["ensure", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "failed" and "offline" not in out["message"]


def test_offline_classification():
    import ssl
    import urllib.error
    assert uvboot._offline_reason(urllib.error.URLError(socket.gaierror(8, "nodename nor servname")))
    assert uvboot._offline_reason(urllib.error.URLError(ConnectionRefusedError(61, "refused")))
    assert uvboot._offline_reason(socket.timeout("timed out"))
    assert not uvboot._offline_reason(urllib.error.URLError("unknown url type: htp"))
    assert not uvboot._offline_reason(urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed")))
    assert not uvboot._offline_reason(ssl.SSLError(1, "bad"))
    assert not uvboot._offline_reason(PermissionError(13, "denied"))


def test_tls_error_is_failed_with_plain_hint(home, monkeypatch):
    import ssl
    import urllib.error
    set_platform(monkeypatch, "Darwin", "arm64")

    def fail(*a, **k):
        raise urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    monkeypatch.setattr(uvboot.urllib.request, "urlopen", fail)
    with pytest.raises(uvboot.UvError) as e:
        uvboot.ensure_uv()
    assert e.value.code == 1 and not isinstance(e.value, uvboot.UvOffline)
    assert "TLS/certificate" in str(e.value)


@posix_only
def test_old_uv_on_path_falls_back_to_pinned(home, tmp_path, monkeypatch, capsys):
    pdir = tmp_path / "oldpath"
    pdir.mkdir()
    (pdir / "uv").write_bytes(b"#!/bin/sh\necho uv 0.4.30\n")
    (pdir / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", str(pdir))
    assert uvboot.find_uv() is None                       # too old (no `uv venv --clear`): not used
    b = home / "bin"
    b.mkdir(parents=True)
    (b / "uv").write_bytes(FAKE_UV)
    (b / "uv").chmod(0o755)
    assert uvboot.find_uv() == str(b / "uv")              # the pinned one wins
    (pdir / "uv").write_bytes(b"#!/bin/sh\necho 'uv 0.12.12 (Homebrew)'\n")
    uvboot._VERSION_CACHE.clear()
    assert uvboot.find_uv() == str(pdir / "uv")           # new enough: PATH first
    assert uvboot.main(["ensure", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["downloaded"] is False and out["version"] == "0.12.12"


def test_usage_error_exit_2():
    with pytest.raises(SystemExit) as e:
        uvboot.main(["venv"])
    assert e.value.code == uvboot.EXIT_USAGE == 2


def _network_ok(host="github.com", port=443, timeout=3):
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def _has_pin():
    try:
        uvboot.target()
        return True
    except uvboot.UvError:
        return False


@pytest.mark.skipif(os.environ.get("LP_UVBOOT_REAL") == "0", reason="LP_UVBOOT_REAL=0")
@pytest.mark.skipif(not _has_pin(), reason="this machine has no pinned uv build")
@pytest.mark.skipif(os.environ.get("LP_UVBOOT_REAL") != "1" and not _network_ok(), reason="no network (github.com:443)")
def test_real_ensure_json_downloads_the_pinned_uv(tmp_path):
    """E2E, real command, real network: `python -m lp.uvboot ensure --json` with no uv on PATH downloads the pinned
    release from GitHub, checks its sha256, installs it into LP_HOME/bin, and the installed uv runs and is the pin."""
    empty = tmp_path / "emptypath"
    empty.mkdir()
    home = tmp_path / "lphome"
    env = dict(os.environ, LP_HOME=str(home), PATH=str(empty), PYTHONPATH=ROOT)
    env.pop("LP_UV_URL_BASE", None)
    r = subprocess.run([sys.executable, "-m", "lp.uvboot", "ensure", "--json"], env=env, cwd=str(tmp_path),
                       capture_output=True, text=True, timeout=300)
    if r.returncode == 3:
        pytest.skip("offline while downloading: " + r.stdout.strip())
    assert r.returncode == 0, (r.stdout, r.stderr)
    out = json.loads(r.stdout)
    want = os.path.join(str(home), "bin", uvboot.exe_name("uv"))
    assert out["ok"] and out["downloaded"] and out["uv"] == want and out["version"] == uvboot.UV_VERSION
    assert out["bin_dir"] == os.path.join(str(home), "bin")
    v = subprocess.run([want, "--version"], capture_output=True, text=True, timeout=30)
    assert v.returncode == 0 and v.stdout.startswith("uv " + uvboot.UV_VERSION), v.stdout
    assert not [n for n in os.listdir(out["bin_dir"]) if n.startswith(".uvboot-")]   # no temp folder left
    r2 = subprocess.run([sys.executable, "-m", "lp.uvboot", "ensure", "--json"], env=env, cwd=str(tmp_path),
                        capture_output=True, text=True, timeout=60)
    out2 = json.loads(r2.stdout)
    assert r2.returncode == 0 and out2["downloaded"] is False and out2["uv"] == want


UvbootTests = pytest.as_testcase(globals(), "UvbootTests")
