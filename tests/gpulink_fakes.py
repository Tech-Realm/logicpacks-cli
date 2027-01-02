"""Test kit for M17 "GPU connected": a fake rental rec + a fake ssh and a fake rsync that act on a local "remote root".

Pure Python (stdlib only in script mode), no bash-only bits, so it runs on macOS, Linux and Windows.

Quick use (unittest):

    from tests import gpulink_fakes as gf          # or: sys.path.insert(0, "tests"); import gpulink_fakes as gf

    class T(unittest.TestCase):
        def setUp(self):
            self.kit = gf.Kit()                       # temp dirs: local LP_HOME, remote root, log; sets the env vars
            self.addCleanup(self.kit.close)           # restores os.environ, kills fake ssh forwards it recorded, rm temp
            self.rec = self.kit.rec()                 # a running "vast" rental rec (saved into LP_HOME when lp imports)

        def test_push(self):
            src = gf.make_tree(self.kit.tmp("proj"), {"a.py": "print(1)", "sub": {"b.txt": "x"}, ".env": "K=1"})
            ... code under test: xfer.push(Remote.from_rec(self.rec), sel, "proj") ...
            self.assertEqual(gf.read_remote("proj/a.py"), "print(1)")
            self.kit.recorder.assert_never(self, ".env", "id_ed25519")   # no argv / file list / tar member had it

Env the Kit sets (all plain env vars, so subprocesses and `lpc` children see them too):
    LP_HOME                  throwaway local home (the ssh key in it is a dummy file: ensure_key() never runs ssh-keygen)
    LPC_SSH                  JSON list [python, this file, "ssh"]      (keys.ssh_cmd() reads it)
    LPC_RSYNC                JSON list [python, this file, "rsync"]    (remote.rsync_bin() reads it)
    LPC_FAKE_REMOTE_ROOT     the "remote" home: `~`, $HOME and relative paths on the box land here
    LPC_FAKE_LOG             JSONL recorder, one line per ssh / rsync call (+ forward events)
Optional knobs:
    LPC_FAKE_RSYNC=emulate   never use the real rsync (the Windows path); =real: fail if no real rsync
    LPC_FAKE_SSH_DOWN=1      every ssh fails like an unreachable host (rc 255)
    LPC_FAKE_SSH_RC_FOR      JSON {"substring of the remote command": rc}: that command fails with rc instead of running
    LPC_FAKE_REMOTE_ENV      JSON dict added to the remote command's env
    LPC_FAKE_FORWARD_MAX_S   a -N ssh exits by itself after this many seconds (default 900)
    LPC_FAKE_RM_ALLOW        os.pathsep list of extra prefixes a remote `rm /abs/path` may touch (default: remote root only)
    LPC_FAKE_BOX_BIN         Kit(box=True): the remote PATH is ONLY this folder of shims (python3 / pip / venv / uname
                             fakes + real basic tools); FAKE_NONET, FAKE_PYPI, FAKE_PYVER ... switches: see make_box_bin
Safety: a remote command with `rm`/`rmdir` of an absolute path outside the remote root is refused (rc 126, stderr says why),
so a bug in a part can't delete real files during a test.

Fake ssh: parses argv like OpenSSH (flags, -p/-i/-o/-l/-L/-R/..., attached or separate values, combined flags such as -tt),
then the destination, then the command words (joined with spaces, as ssh does). The command runs as `sh -c CMD` with cwd and
HOME = the remote root and a minimal env (the local LP_HOME, LPC_* and API keys do NOT leak to the "box"). -o SetEnv=K=V and
-o SendEnv=K become env of the remote command (the recorder keeps only the names, never values). -N with -L/-R starts real local
TCP relays and stays up until killed; -f backgrounds it. `/root/...` in a remote path maps to the remote root in rsync (ssh
commands run unsandboxed in a temp cwd: absolute paths there are real paths, so code should use ~ or relative paths).
Windows: `sh` must be on PATH for remote commands (Git for Windows has it); rsync falls back to the emulator.

Fake rsync: records argv (+ the --files-from list), then runs the real rsync with -e pointed at the fake ssh when one is
installed; otherwise emulates the subset xfer uses: -a -r -R -v -z -c -I -n -u -s, --files-from (file or -), --from0,
--delete, --exclude/--exclude-from, --ignore-existing, --existing, --mkpath, -i/--itemize-changes, --out-format (%n %i %f %l),
push (local -> host:path) and pull (host:path -> local). Unchanged files (same size + mtime) are skipped like rsync does.
"""
import io
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

HERE = os.path.abspath(__file__)
ENV_ROOT = "LPC_FAKE_REMOTE_ROOT"
ENV_LOG = "LPC_FAKE_LOG"
ENV_BOX_BIN = "LPC_FAKE_BOX_BIN"
REPO = os.path.dirname(os.path.dirname(HERE))

# OpenSSH option letters that take a value / are plain flags
SSH_ARG = set("BbcDEeFIiJLlmOoPpQRSWw")
SSH_FLAG = set("46AaCfGgKkMNnqsTtVvXxYy")


def fake_ssh_argv():
    return [sys.executable, HERE, "ssh"]


def fake_rsync_argv():
    return [sys.executable, HERE, "rsync"]


# ------------------------------------------------------------------ recorder
def _log(entry):
    p = os.environ.get(ENV_LOG)
    if not p:
        return
    entry.setdefault("t", round(time.time(), 3))
    entry.setdefault("pid", os.getpid())
    line = json.dumps(entry) + "\n"
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


class Recorder:
    """Reads LPC_FAKE_LOG. Each call: {"tool": "ssh"|"rsync", "argv": [...], ...}; ssh adds "dest", "cmd", "forwards",
    "env_names", "tar_members" (tar streams piped through ssh); rsync adds "files_from" (the list) and "mode" (real|emulate)."""

    def __init__(self, path=None):
        self.path = path or os.environ.get(ENV_LOG)

    def entries(self):
        if not self.path or not os.path.exists(self.path):
            return []
        with open(self.path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def calls(self, tool=None):
        return [e for e in self.entries() if "argv" in e and (tool is None or e.get("tool") == tool)]

    def ssh_cmds(self):
        return [e.get("cmd") for e in self.calls("ssh")]

    def clear(self):
        if self.path and os.path.exists(self.path):
            open(self.path, "w").close()

    def strings(self):
        """every string that went out: argv words, remote commands, file lists, tar member names"""
        out = []
        for e in self.entries():
            for k in ("argv", "files_from", "tar_members", "env_names"):
                out += [str(x) for x in (e.get(k) or [])]
            if e.get("cmd"):
                out.append(e["cmd"])
        return out

    def hits(self, *needles):
        return [(n, s) for s in self.strings() for n in needles if n in s]

    def assert_never(self, tc, *needles):
        h = self.hits(*needles)
        tc.assertFalse(h, "secret-looking text left in ssh/rsync argv or file lists: %r" % h[:5])

    def forward_pids(self):
        return [e["pid"] for e in self.entries() if e.get("event") == "forward_ready"]

    def wait_forward(self, port, timeout=10):
        """wait until a fake `ssh -N -L port:...` is listening on port"""
        end = time.time() + timeout
        while time.time() < end:
            if any(e.get("event") == "forward_ready" and int(port) in e.get("ports", []) for e in self.entries()):
                return True
            time.sleep(0.05)
        return False


# ------------------------------------------------------------------ helpers
def make_tree(root, spec):
    """spec: {relpath: str|bytes (file) | dict (subdir) | None (empty dir)}; relpath may contain '/'. Returns root."""
    os.makedirs(root, exist_ok=True)
    for rel, v in spec.items():
        p = os.path.join(root, *rel.split("/"))
        if isinstance(v, dict):
            make_tree(p, v)
        elif v is None:
            os.makedirs(p, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(p) or root, exist_ok=True)
            with open(p, "wb") as f:
                f.write(v.encode("utf-8") if isinstance(v, str) else v)
    return root


def list_tree(root):
    """sorted relpaths (with '/') of every file under root"""
    out = []
    for d, dirs, files in os.walk(root):
        for n in files:
            out.append(os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/"))
    return sorted(out)


def remote_root():
    r = os.environ.get(ENV_ROOT)
    if not r:
        raise RuntimeError("%s is not set (use gpulink_fakes.Kit())" % ENV_ROOT)
    return r


def remote_path(path):
    """a path as the box sees it (~/x, $HOME/x, /root/x or relative) -> the local file in the remote root"""
    return _resolve_remote(path, remote_root())


def read_remote(path, binary=False):
    with open(remote_path(path), "rb" if binary else "r", **({} if binary else {"encoding": "utf-8"})) as f:
        return f.read()


def remote_files(path=""):
    p = remote_path(path) if path else remote_root()
    return list_tree(p) if os.path.isdir(p) else []


def write_remote(path, content):
    """make a file on the box (e.g. a result the GPU job wrote, for pull tests)"""
    p = remote_path(path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(content.encode("utf-8") if isinstance(content, str) else content)
    return p


def _resolve_remote(path, root):
    p = (path or "").replace("\\", "/")
    for pre in ("~/", "$HOME/", "${HOME}/", "/root/"):
        if p.startswith(pre):
            p = p[len(pre):]
            break
    else:
        if p in ("~", "$HOME", "${HOME}", "/root", ""):
            p = ""
    p = p.lstrip("/")
    full = os.path.normpath(os.path.join(root, *[x for x in p.split("/") if x])) if p else os.path.normpath(root)
    if os.path.commonpath([os.path.abspath(full), os.path.abspath(root)]) != os.path.abspath(root):
        raise ValueError("remote path escapes the remote root: %r" % path)
    return full + (os.sep if path.endswith("/") and p else "")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class EchoServer:
    """a tiny TCP service "on the box" (prefix + echo), to test port forwards"""

    def __init__(self, prefix=b"box:"):
        self.prefix = prefix
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self._stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        try:
            while True:
                d = c.recv(65536)
                if not d:
                    break
                c.sendall(self.prefix + d)
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


def roundtrip(port, data=b"ping", timeout=5):
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as s:
        s.sendall(data)
        return s.recv(65536)


# ------------------------------------------------------------------ fake rental rec
def make_rec(rid=None, host="127.0.0.1", port=None, user="root", gpu="RTX 4090", dph=0.31, provider="vast", save=True,
             **extra):
    """A running rental rec shaped like session.rent + VastRental.rent + wait_ready leave it. save: records.save() it
    (needs LP_HOME; the Kit sets one). Returns the dict."""
    now = int(time.time())
    if rid is None:
        try:
            from lp.gpurent import records
            rid = records.new_id()
        except Exception:
            rid = "gpu-%s" % os.urandom(4).hex()
    mh = 1.0
    rec = {"id": rid, "image": "lpc-gpu", "lpc": True, "provider": provider, "state": "running", "created": now,
           "max_price": 0.6, "max_hours": mh, "deadline": now + int(mh * 3600), "idle_minutes": 30, "idle_stop_minutes": 30,
           "gpu_request": gpu.replace(" ", ""), "label": "lpc-%s" % rid, "gpu": gpu, "dph": dph, "offer_id": 12,
           "geo": "Texas, US", "credit_at_rent": 50.0, "disk_gb": 30, "provider_id": 7000 if provider == "vast" else "l-1",
           "billing_start": now, "image_ref": "pytorch/pytorch:latest",
           "conn": {"host": host, "port": int(port or 22022), "user": user},
           "ready_at": now, "last_heartbeat": now, "timings": {"ready_s": 42.0}}
    rec.update(extra)
    if save:
        from lp.gpurent import records
        records.save(rec)
    return rec


def fake_key(lp_home):
    """dummy ~/.logicpacks/ssh/id_ed25519(.pub) so keys.ensure_key() never runs ssh-keygen"""
    d = os.path.join(lp_home, "ssh")
    os.makedirs(d, exist_ok=True)
    k = os.path.join(d, "id_ed25519")
    if not os.path.exists(k):
        with open(k, "w") as f:
            f.write("-----BEGIN " "OPENSSH PRIVATE KEY-----\nFAKEKEYFORTESTS\n-----END OPENSSH PRIVATE KEY-----\n")
        with open(k + ".pub", "w") as f:
            f.write("ssh-ed25519 AAAAC3NzaFAKEFORTESTS logicpacks-gpu\n")
    return k


class Kit:
    """One test's fake world. Sets env (LP_HOME, LPC_SSH, LPC_RSYNC, LPC_FAKE_*) in os.environ; close() restores it."""

    def __init__(self, rsync=None, lp_home=True, path_shims=False, box=False, box_tools=None):
        self.base = tempfile.mkdtemp(prefix="gpulink-")
        self.remote_root = os.path.join(self.base, "remote")
        self.local = os.path.join(self.base, "local")
        os.makedirs(self.remote_root)
        os.makedirs(self.local)
        self.log = os.path.join(self.base, "calls.jsonl")
        self._env0 = dict(os.environ)
        env = {ENV_ROOT: self.remote_root, ENV_LOG: self.log, "LPC_SSH": json.dumps(fake_ssh_argv()),
               "LPC_RSYNC": json.dumps(fake_rsync_argv())}
        if lp_home:
            self.lp_home = os.path.join(self.base, "lphome")
            os.makedirs(self.lp_home)
            fake_key(self.lp_home)
            env.update({"LP_HOME": self.lp_home, "LP_MACHINE_NO_REAP": "1", "LP_MASTER_BACKEND": "file"})
        if rsync:
            env["LPC_FAKE_RSYNC"] = rsync
        os.environ.update(env)
        self.env = env
        self.recorder = Recorder(self.log)
        if box:
            self.box_bin = make_box_bin(os.path.join(self.base, "boxbin"), tools=box_tools)
            os.environ[ENV_BOX_BIN] = self.box_bin
            os.environ.setdefault("FAKE_PYVER", "3.11")
        if path_shims:
            self.bin = write_path_shims(os.path.join(self.base, "bin"))
            os.environ["PATH"] = self.bin + os.pathsep + os.environ.get("PATH", "")

    def tmp(self, name):
        p = os.path.join(self.local, name)
        os.makedirs(p, exist_ok=True)
        return p

    def rec(self, **kw):
        return make_rec(**kw)

    def pip_calls(self):
        """box mode: every `python3 -m pip install` on the box: [{"venv": bool, "args": [...]}]"""
        p = os.path.join(self.remote_root, "pip.log")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]

    def ssh_count(self):
        return len(self.recorder.calls("ssh"))

    def close(self):
        for pid in set(self.recorder.forward_pids()):
            _kill(pid)
        os.environ.clear()
        os.environ.update(self._env0)
        if os.path.basename(self.base).startswith("gpulink-"):
            shutil.rmtree(self.base, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _kill(pid):
    try:
        if os.name == "nt":
            subprocess.call(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(int(pid), signal.SIGTERM)
    except (OSError, ValueError):
        pass


def write_path_shims(bindir):
    """`ssh` and `rsync` on PATH that call the fakes (for code that does not read LPC_SSH / LPC_RSYNC)"""
    os.makedirs(bindir, exist_ok=True)
    for tool in ("ssh", "rsync"):
        if os.name == "nt":
            with open(os.path.join(bindir, tool + ".cmd"), "w") as f:
                f.write('@"%s" "%s" %s %%*\r\n' % (sys.executable, HERE, tool))
        else:
            p = os.path.join(bindir, tool)
            with open(p, "w") as f:
                f.write('#!/bin/sh\nexec %s %s %s "$@"\n' % (shlex.quote(sys.executable), shlex.quote(HERE), tool))
            os.chmod(p, 0o755)
    return bindir


# ------------------------------------------------------------------ the fake box's tools (Kit(box=True))
# Lifted from tests/test_gpulink_move_install.py (M17-move-install), same semantics. The ssh command's PATH becomes ONLY
# this folder. Switches (plain env vars; the fake ssh passes every FAKE_* to the box):
#   FAKE_PYVER=3.11   what python3's version_info probe prints      FAKE_NONET=1   urlopen probe fails, pip/lpc update offline
#   FAKE_PYPI=a,b     logicpacks versions "on PyPI"                  FAKE_NOVENV=1  `python3 -m venv` fails (no ensurepip)
#   FAKE_NOPIP=1      pip missing outside a venv                     FAKE_PEP668=1  pip --user needs --break-system-packages
#   FAKE_WRONGVER=v   the installed lpc reports v                    FAKE_UNAME="Linux x86_64"  uname -s / -m
#   FAKE_MANIFEST=path  the binaries manifest the box's `lpc update` reads (LPC_MANIFEST_URL wins)
#   FAKE_SSH_DOWN=1   same as LPC_FAKE_SSH_DOWN
# The box writes ~/pip.log (Kit.pip_calls()) and ~/.fake_installed. Posix only (shebang scripts).
BOX_TOOLS = ("sh", "cat", "mkdir", "head", "tail", "dirname", "printf")
BOX_TOOLS_MORE = ("basename", "echo", "test", "[", "rm", "mv", "cp", "ls", "chmod", "ln", "touch", "tar", "gzip", "env",
                  "true", "false", "grep", "sed", "tr", "wc", "cut", "sort", "date", "sleep", "kill", "ps", "shasum",
                  "sha256sum", "rsync", "find", "xargs", "tee", "mktemp", "stat", "id", "whoami", "bash")

FAKE_PY = r'''#!%(py)s
import json, os, shutil, subprocess, sys
args = sys.argv[1:]
home = os.environ["HOME"]
me = os.path.abspath(sys.argv[0])
invenv = "/.lpc-venv/" in me
E = os.environ.get
def installed():
    return os.path.exists(os.path.join(home, ".fake_installed"))
if args[:1] == ["-c"]:
    code = args[1]
    if "urlopen" in code:
        sys.exit(1 if E("FAKE_NONET") else 0)
    if "version_info" in code and E("FAKE_PYVER"):
        print(E("FAKE_PYVER")); sys.exit(0)
    env = dict(os.environ)
    if installed():
        env["PYTHONPATH"] = %(root)r
    env["PATH"] = "/usr/bin:/bin"
    sys.exit(subprocess.run([%(py)r, "-c", code] + args[2:], env=env).returncode)
if args[:2] == ["-m", "venv"]:
    if E("FAKE_NOVENV"):
        print("The virtual environment was not created successfully because ensurepip is not available."); sys.exit(1)
    d = os.path.join(args[2], "bin"); os.makedirs(d, exist_ok=True)
    shutil.copy(me, os.path.join(d, "python")); sys.exit(0)
if args[:3] == ["-m", "site", "--user-base"]:
    print(os.path.join(home, ".local")); sys.exit(0)
if args[:3] == ["-m", "pip", "--version"]:
    sys.exit(1 if (E("FAKE_NOPIP") and not invenv) else 0)
if args[:3] == ["-m", "pip", "install"]:
    rest = args[3:]
    with open(os.path.join(home, "pip.log"), "a") as f:
        f.write(json.dumps({"venv": invenv, "args": rest}) + "\n")
    if not invenv and E("FAKE_PEP668") and "--break-system-packages" not in rest:
        print("error: externally-managed-environment"); sys.exit(1)
    target = [a for a in rest if not a.startswith("-")][0]
    if target.startswith("logicpacks=="):
        ver = target.split("==", 1)[1]
        if E("FAKE_NONET") or ver not in (E("FAKE_PYPI") or "").split(","):
            print("ERROR: Could not find a version that satisfies the requirement %%s (from versions: none)" %% target)
            print("ERROR: No matching distribution found for %%s" %% target); sys.exit(1)
    else:
        if not os.path.isfile(target):
            print("ERROR: no such file %%s" %% target); sys.exit(1)
        if "--no-deps" not in rest and E("FAKE_NONET"):
            print("ERROR: No matching distribution found for cryptography>=41"); sys.exit(1)
        ver = os.path.basename(target).split("-")[1]
    if E("FAKE_WRONGVER"):
        ver = E("FAKE_WRONGVER")
    d = os.path.dirname(me) if invenv else os.path.join(home, ".local", "bin")
    os.makedirs(d, exist_ok=True)
    lpc = os.path.join(d, "lpc")
    with open(%(lpc_tpl)r) as f:
        src = f.read()
    with open(lpc, "w") as f:
        f.write(src.replace("@VER@", ver))
    os.chmod(lpc, 0o755)
    open(os.path.join(home, ".fake_installed"), "w").close()
    sys.exit(0)
print("fake python3: unhandled %%r" %% args); sys.exit(2)
'''

FAKE_LPC = r'''#!%(py)s
import os, subprocess, sys
args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("lpc @VER@ (binaries x)"); sys.exit(0)
if args[:1] == ["update"]:
    env = {"HOME": os.environ["HOME"], "PYTHONPATH": %(root)r, "PATH": "/usr/bin:/bin"}
    man = os.environ.get("LPC_MANIFEST_URL") or ("" if os.environ.get("FAKE_NONET") else os.environ.get("FAKE_MANIFEST", ""))
    if not man:
        print("lpc: cannot read the binaries manifest: no network"); sys.exit(1)
    env["LPC_MANIFEST_URL"] = man
    sys.exit(subprocess.run([%(py)r, "-m", "lp.lpc.main", "update"] + args[1:], env=env).returncode)
print("fake lpc: unhandled %%r" %% args); sys.exit(2)
'''

FAKE_UNAME = r'''#!/bin/sh
u="${FAKE_UNAME:-Linux x86_64}"
case "$1" in -s) echo "${u%% *}";; -m) echo "${u#* }";; *) echo "$u";; esac
'''

FAKE_PIP = '''#!/bin/sh
exec "$(dirname "$0")/python3" -m pip "$@"
'''


def _wx(path, text, mode=0o755):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


def make_box_bin(bindir, tools=None, repo=REPO):
    """the fake box's PATH folder: python3 (+ -m venv / -m pip fakes), pip/pip3, uname, and symlinks to real basic tools.
    tools: which real tools to link (default BOX_TOOLS + BOX_TOOLS_MORE; pass BOX_TOOLS for the minimal move-install box).
    Delete bindir/python3 to test "no python3"."""
    os.makedirs(bindir, exist_ok=True)
    tpl = os.path.join(bindir, ".fake_lpc.tpl")
    _wx(tpl, FAKE_LPC % {"py": sys.executable, "root": repo}, 0o644)
    _wx(os.path.join(bindir, "python3"), FAKE_PY % {"py": sys.executable, "root": repo, "lpc_tpl": tpl})
    _wx(os.path.join(bindir, "uname"), FAKE_UNAME)
    for n in ("pip", "pip3"):
        _wx(os.path.join(bindir, n), FAKE_PIP)
    for tool in (BOX_TOOLS + BOX_TOOLS_MORE if tools is None else tools):
        p = shutil.which(tool, path="/bin:/usr/bin:/usr/local/bin:/opt/homebrew/bin")
        if p and not os.path.exists(os.path.join(bindir, tool)):
            os.symlink(p, os.path.join(bindir, tool))
    return bindir


# ------------------------------------------------------------------ fake ssh (script mode)
def parse_ssh(argv):
    """OpenSSH-style parse -> dict(flags=set, opts=[(letter, value)], o={k: v}, dest, user, port, cmd_words)"""
    flags, opts, o = set(), [], {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-") or a == "-":
            break
        j = 1
        while j < len(a):
            c = a[j]
            if c in SSH_ARG:
                val = a[j + 1:]
                if not val:
                    i += 1
                    if i >= len(argv):
                        raise SystemExit(_die("option requires an argument -- %s" % c))
                    val = argv[i]
                opts.append((c, val))
                if c == "o":
                    k, _, v = val.partition("=")
                    if not _:
                        k, _, v = val.partition(" ")
                    o.setdefault(k.strip().lower(), []).append(v.strip())
                break
            elif c in SSH_FLAG:
                flags.add(c)
                j += 1
            else:
                raise SystemExit(_die("unknown option -- %s" % c))
        i += 1
    dest = argv[i] if i < len(argv) else None
    words = argv[i + 1:]
    user, host = None, dest
    if dest and dest.startswith("ssh://"):
        dest2 = dest[6:]
        host = dest2
    if host and "@" in host:
        user, host = host.rsplit("@", 1)
    port = None
    for c, v in opts:
        if c == "l":
            user = user or v
        if c == "p":
            port = int(v)
    if host and host.startswith("ssh://"):
        host = host[6:]
    if host and ":" in host and host.count(":") == 1 and not host.startswith("["):
        host, p = host.split(":")
        port = port or int(p)
    return {"flags": flags, "opts": opts, "o": o, "dest": dest, "user": user or "root", "host": host, "port": port,
            "cmd_words": words}


def _die(msg, rc=255):
    sys.stderr.write("ssh: %s\n" % msg)
    return rc


def _remote_env(p, root):
    keep = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "SystemRoot", "COMSPEC", "PATHEXT",
            "WINDIR", ENV_LOG, ENV_ROOT, "LPC_FAKE_RSYNC")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update({k: v for k, v in os.environ.items() if k.startswith("FAKE_")})     # box switches (FAKE_NONET ...)
    if os.environ.get(ENV_BOX_BIN):
        env["PATH"] = os.environ[ENV_BOX_BIN]                                        # a box with only these tools
    env.update({"HOME": root, "USER": p["user"], "LOGNAME": p["user"], "SHELL": "/bin/sh"})
    names = []
    for kv in p["o"].get("setenv", []):
        for item in shlex.split(kv):
            k, _, v = item.partition("=")
            env[k] = v
            names.append(k)
    for pat in p["o"].get("sendenv", []):
        for name in pat.split():
            for k in list(os.environ):
                if k == name or (name.endswith("*") and k.startswith(name[:-1])):
                    env[k] = os.environ[k]
                    names.append(k)
    extra = os.environ.get("LPC_FAKE_REMOTE_ENV")
    if extra:
        env.update(json.loads(extra))
    return env, names


def _tar_names(data):
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as t:
            return t.getnames()
    except Exception:
        return []


def _pump(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _relay(bind, lport, thost, tport):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind, lport))
    srv.listen(16)

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            try:
                u = socket.create_connection((thost, tport), timeout=10)
                u.settimeout(None)
            except OSError:
                c.close()
                continue
            threading.Thread(target=_pump, args=(c, u), daemon=True).start()
            threading.Thread(target=_pump, args=(u, c), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return srv


def _parse_fwd(spec):
    """[bind:]port:host:hostport -> (bind, port, host, hostport); host may be [ipv6]"""
    parts = re.findall(r"\[[^\]]*\]|[^:]+", spec)
    parts = [x.strip("[]") for x in parts]
    if len(parts) == 3:
        parts = ["127.0.0.1"] + parts
    if len(parts) != 4:
        raise ValueError("bad forward spec %r" % spec)
    b, lp, h, hp = parts
    if b in ("localhost", "*", ""):
        b = "127.0.0.1"
    if h == "localhost":
        h = "127.0.0.1"
    return b, int(lp), h, int(hp)


def ssh_main(argv):
    p = parse_ssh(argv)
    cmd = " ".join(p["cmd_words"])
    fwds = [(c, v) for c, v in p["opts"] if c in "LR"]
    entry = {"tool": "ssh", "argv": argv, "dest": p["dest"], "host": p["host"], "port": p["port"], "user": p["user"],
             "cmd": cmd, "flags": sorted(p["flags"]), "forwards": [c + v for c, v in fwds]}
    for c, v in p["opts"]:
        if c == "O":
            entry["control"] = v
            _log(entry)
            return 0 if v in ("exit", "stop", "cancel") else 255
    if not p["dest"]:
        _log(entry)
        return _die("no destination")
    if os.environ.get("LPC_FAKE_SSH_DOWN") or os.environ.get("FAKE_SSH_DOWN"):
        _log(dict(entry, down=True))
        return _die("connect to host %s port %s: Connection refused" % (p["host"], p["port"] or 22))
    roots = os.environ.get("LPC_FAKE_REMOTE_ROOTS")
    root = (json.loads(roots).get(p["host"]) if roots else None) or os.environ.get(ENV_ROOT)
    if not root:
        return _die("%s is not set" % ENV_ROOT)
    os.makedirs(root, exist_ok=True)
    env, names = _remote_env(p, root)
    entry["env_names"] = names

    if "f" in p["flags"] and (fwds or "N" in p["flags"]):       # -f: background after "auth"
        child = [a for a in argv]
        child = _strip_flag(child, "f")
        kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kw["creationflags"] = 0x00000008 | 0x00000200        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        subprocess.Popen(fake_ssh_argv() + child, **kw)
        _log(dict(entry, backgrounded=True))
        return 0

    servers, ports = [], []
    for c, v in fwds:
        try:
            b, lp, h, hp = _parse_fwd(v)
            servers.append(_relay(b, lp, h, hp))
            ports.append(lp)
        except (OSError, ValueError) as e:
            _log(dict(entry, forward_error=str(e)))
            msg = "bind [%s]: %s" % (v, e)
            if "exitonforwardfailure" in p["o"] and p["o"]["exitonforwardfailure"][-1].lower() == "yes":
                return _die(msg)
            sys.stderr.write("Warning: %s\n" % msg)
    if "N" in p["flags"]:
        _log(entry)
        _log({"event": "forward_ready", "ports": ports, "pid": os.getpid()})
        end = time.time() + float(os.environ.get("LPC_FAKE_FORWARD_MAX_S", "900"))
        try:
            while time.time() < end:
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        return 0
    if ports:
        _log({"event": "forward_ready", "ports": ports, "pid": os.getpid()})

    rcmap = os.environ.get("LPC_FAKE_SSH_RC_FOR")
    if rcmap:
        for sub, rc in json.loads(rcmap).items():
            if sub in cmd:
                _log(dict(entry, forced_rc=rc))
                sys.stderr.write("fake ssh: forced failure for %r\n" % sub)
                return int(rc)
    bad = rm_outside(cmd, root)
    if bad:
        _log(dict(entry, refused_rm=bad))
        sys.stderr.write("fake ssh: refused: `rm` of %s, an absolute path outside the remote root %s (the fake box is "
                         "not sandboxed; use ~ or relative paths; LPC_FAKE_RM_ALLOW adds allowed prefixes)\n" % (bad, root))
        return 126
    if not cmd:
        cmd = "exec ${SHELL:-sh} -l"
    sh = shutil.which("sh") or shutil.which("bash") or ("/bin/sh" if os.path.exists("/bin/sh") else None)
    if not sh:
        _log(entry)
        return _die("fake ssh needs `sh` on PATH for remote commands (Git for Windows has one)")
    tar_x = re.search(r"\btar\b", cmd) and re.search(r"\btar\s+(-?[a-zA-Z]*x[a-zA-Z]*|.*--extract|.*\s-[a-zA-Z]*x)", cmd)
    tar_c = re.search(r"\btar\b", cmd) and re.search(r"\btar\s+(-?[a-zA-Z]*c[a-zA-Z]*|.*--create|.*\s-[a-zA-Z]*c)", cmd)
    if tar_x and not tar_c:
        data = sys.stdin.buffer.read()
        entry["tar_members"] = _tar_names(data)
        _log(entry)
        r = subprocess.run([sh, "-c", cmd], cwd=root, env=env, input=data)
        return r.returncode
    if tar_c and not tar_x:
        r = subprocess.run([sh, "-c", cmd], cwd=root, env=env, stdin=sys.stdin, stdout=subprocess.PIPE)
        entry["tar_members"] = _tar_names(r.stdout)
        _log(entry)
        sys.stdout.buffer.write(r.stdout)
        sys.stdout.buffer.flush()
        return r.returncode
    _log(entry)
    sys.stdout.flush()
    return subprocess.call([sh, "-c", cmd], cwd=root, env=env)


def rm_outside(cmd, root):
    """the first absolute path an `rm`/`rmdir` in cmd would touch outside root (or LPC_FAKE_RM_ALLOW prefixes), else None"""
    if not re.search(r"\brm(dir)?\b", cmd or ""):
        return None
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        toks = re.split(r"[\s;&|()<>]+", cmd)
    allow = [os.path.realpath(root)] + [os.path.realpath(x) for x in os.environ.get("LPC_FAKE_RM_ALLOW", "").split(os.pathsep) if x]
    in_rm = False
    for t in toks:
        if t and set(t) <= set(";&|()<>\n"):
            in_rm = False
            continue
        base = t.rsplit("/", 1)[-1]
        if base in ("rm", "rmdir"):
            in_rm = True
            continue
        if in_rm and t.startswith("/"):
            rp = os.path.realpath(t.rstrip("*") or "/")
            if not any(rp == a or rp.startswith(a + os.sep) for a in allow):
                return t
    return None


def _strip_flag(argv, letter):
    out, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("-") and len(a) > 1 and a[1] != "-" and not (a[1] in SSH_ARG):
            letters = a[1:]
            # a combined flag group may end in an option that takes a value (e.g. -fNL 8080:...)
            k = next((n for n, ch in enumerate(letters) if ch in SSH_ARG), None)
            head, tail = (letters, "") if k is None else (letters[:k], letters[k:])
            head = head.replace(letter, "")
            a2 = "-" + head + tail
            if a2 != "-":
                out.append(a2)
            if tail and len(tail) == 1:          # its value is the next word
                i += 1
                out.append(argv[i])
            i += 1
            continue
        out.append(a)
        if a.startswith("-") and len(a) == 2 and a[1] in SSH_ARG:
            i += 1
            out.append(argv[i])
        if not a.startswith("-"):
            out += argv[i + 1:]
            break
        i += 1
    return out


# ------------------------------------------------------------------ fake rsync (script mode)
RSYNC_VAL = {"-e", "--rsh", "--files-from", "--exclude", "--exclude-from", "--include", "--include-from", "--out-format",
             "--filter", "-f", "--rsync-path", "--log-file", "--timeout", "--contimeout", "--chmod", "--backup-dir",
             "--suffix", "--partial-dir", "--temp-dir", "-T", "--bwlimit", "--max-size", "--min-size", "--info", "--debug",
             "--port", "--password-file", "--compare-dest", "--link-dest", "--copy-dest"}


def parse_rsync(argv):
    """-> (opts: list of (name, value|None) in order, short flags set, positionals)"""
    opts, short, pos = [], set(), []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            pos += argv[i + 1:]
            break
        if a.startswith("--"):
            k, eq, v = a.partition("=")
            if not eq and k in RSYNC_VAL:
                i += 1
                v = argv[i]
            opts.append((k, v if (eq or k in RSYNC_VAL) else None))
        elif a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                c = a[j]
                if "-" + c in RSYNC_VAL:
                    v = a[j + 1:]
                    if not v:
                        i += 1
                        v = argv[i]
                    opts.append(("-" + c, v))
                    break
                short.add(c)
                j += 1
        else:
            pos.append(a)
        i += 1
    return opts, short, pos


def _opt(opts, *names):
    vals = [v for k, v in opts if k in names]
    return vals[-1] if vals else None


def _opts(opts, *names):
    return [v for k, v in opts if k in names]


def _is_remote(spec):
    m = re.match(r"^([^/\\:]+):(.*)$", spec)
    return bool(m) and len(m.group(1)) > 1          # C:\x is a Windows drive, not a host


def _read_list(src, from0):
    if src == "-":
        data = sys.stdin.buffer.read()
    else:
        with open(src, "rb") as f:
            data = f.read()
    sep = b"\0" if from0 else b"\n"
    items = []
    for x in data.split(sep):
        x = x.decode("utf-8", "surrogateescape").rstrip("\r") if not from0 else x.decode("utf-8", "surrogateescape")
        if x and not (not from0 and x[:1] in "#;"):
            items.append(x)
    return items, data


def _fake_ssh_e(e_val):
    """rsync -e value whose program is the fake ssh (keeps the options the caller put after the program)"""
    words = shlex.split(e_val, posix=(os.name != "nt")) if e_val else []
    fake = fake_ssh_argv()
    if words and HERE in " ".join(words):
        return e_val
    rest = words[1:] if words else []
    return " ".join(shlex.quote(w) for w in fake + rest)


def rsync_main(argv):
    opts, short, pos = parse_rsync(argv)
    entry = {"tool": "rsync", "argv": argv}
    ff = _opt(opts, "--files-from")
    from0 = ("--from0" in [k for k, _ in opts]) or "0" in short
    stdin_list = None
    if ff:
        if _is_remote(ff):
            entry["files_from_remote"] = ff
        else:
            items, raw = _read_list(ff, from0)
            entry["files_from"] = items
            if ff == "-":
                stdin_list = raw
    real = shutil.which("rsync") if os.environ.get("LPC_FAKE_RSYNC", "auto") != "emulate" else None
    if os.environ.get("LPC_FAKE_RSYNC") == "real" and not real:
        sys.stderr.write("fake rsync: LPC_FAKE_RSYNC=real but no rsync on PATH\n")
        return 127
    entry["mode"] = "real" if real else "emulate"
    _log(entry)
    if real:
        e_val = _opt(opts, "-e", "--rsh")
        args = _replace_e(argv, _fake_ssh_e(e_val))
        r = subprocess.run([real] + args, input=stdin_list, stdin=None if stdin_list is not None else sys.stdin)
        return r.returncode
    try:
        return _emulate(opts, short, pos, entry.get("files_from"))
    except _RsyncError as e:
        sys.stderr.write("rsync: %s\n" % e)
        return e.rc


def _replace_e(argv, new_e):
    out, i, done = [], 0, False
    while i < len(argv):
        a = argv[i]
        if a in ("-e", "--rsh"):
            out += [a, new_e]
            i += 2
            done = True
            continue
        if a.startswith("--rsh="):
            out.append("--rsh=" + new_e)
            done = True
        elif re.match(r"^-[a-zA-Z]*e", a) and not a.startswith("--"):
            k = a.index("e")
            head, val = a[:k], a[k + 1:]
            if head != "-":
                out.append(head)
            out += ["-e", new_e]
            if not val:
                i += 1
            done = True
        else:
            out.append(a)
        i += 1
    if not done:
        out = ["-e", new_e] + out
    return out


class _RsyncError(Exception):
    def __init__(self, msg, rc=1):
        Exception.__init__(self, msg)
        self.rc = rc


def _local_of(spec, root):
    if _is_remote(spec):
        return _resolve_remote(spec.split(":", 1)[1], root), True
    return spec, False


def _excluded(rel, isdir, pats):
    import fnmatch
    name = rel.rsplit("/", 1)[-1]
    for pat in pats:
        dironly = pat.endswith("/")
        pt = pat.rstrip("/")
        if dironly and not isdir:
            continue
        if pt.startswith("/"):
            if fnmatch.fnmatch(rel, pt[1:]):
                return True
        elif "/" in pt:
            if fnmatch.fnmatch(rel, pt) or fnmatch.fnmatch(rel, "*/" + pt):
                return True
        elif fnmatch.fnmatch(name, pt):
            return True
    return False


def _emulate(opts, short, pos, files_from):
    names = {k for k, _ in opts}
    archive = "a" in short or "--archive" in names
    recursive = "r" in short or "--recursive" in names or (archive and files_from is None)
    dry = "n" in short or "--dry-run" in names
    checksum = "c" in short or "--checksum" in names
    ignore_times = "I" in short or "--ignore-times" in names
    update = "u" in short or "--update" in names
    itemize = "i" in short or "--itemize-changes" in names
    verbose = "v" in short or "--verbose" in names
    out_fmt = _opt(opts, "--out-format") or ("%i %n" if itemize else ("%n" if verbose else None))
    delete = any(k.startswith("--delete") for k in names)
    ign_exist = "--ignore-existing" in names
    existing = "--existing" in names
    relative = "R" in short or "--relative" in names or files_from is not None
    pats = list(_opts(opts, "--exclude"))
    for f in _opts(opts, "--exclude-from"):
        pats += _read_list(f, from0=False)[0]
    for v in _opts(opts, "--filter", "-f"):
        if v.startswith(("- ", "exclude ")):
            pats.append(v.split(" ", 1)[1])
    if len(pos) < 2:
        raise _RsyncError("the fake rsync needs SRC... DEST", 1)
    root = os.environ.get(ENV_ROOT)
    srcs, dest = pos[:-1], pos[-1]
    if (any(_is_remote(s) for s in srcs) or _is_remote(dest)) and not root:
        raise _RsyncError("%s is not set" % ENV_ROOT)
    dest_path, _ = _local_of(dest, root)
    rc = 0
    plan = []          # (src_abs, rel_out, isdir)

    if files_from is not None:
        if len(srcs) != 1:
            raise _RsyncError("--files-from wants exactly one source dir")
        base, _ = _local_of(srcs[0], root)
        for rel in files_from:
            rel = rel.replace("\\", "/").lstrip("/")
            s = os.path.join(base, *rel.split("/"))
            if not os.path.lexists(s):
                sys.stderr.write('rsync: link_stat "%s" failed: No such file or directory (2)\n' % rel)
                rc = 23
                continue
            if _excluded(rel, os.path.isdir(s), pats):
                continue
            parts = rel.split("/")
            for k in range(1, len(parts)):                    # implied dirs
                plan.append((os.path.join(base, *parts[:k]), "/".join(parts[:k]), True))
            if os.path.isdir(s):
                plan.append((s, rel, True))
                if recursive:
                    plan += _walk(s, rel, pats)
            else:
                plan.append((s, rel, False))
        multi = True
    else:
        multi = len(srcs) > 1 or dest.endswith("/")
        for sp in srcs:
            s, _ = _local_of(sp, root)
            if not os.path.lexists(s.rstrip("/\\") or s):
                sys.stderr.write('rsync: link_stat "%s" failed: No such file or directory (2)\n' % sp)
                rc = 23
                continue
            if os.path.isdir(s):
                multi = True
                if not recursive:
                    sys.stderr.write("skipping directory %s\n" % sp)
                    continue
                if s.endswith(("/", os.sep)) and not relative:
                    plan += _walk(s, "", pats)
                else:
                    name = os.path.basename(os.path.normpath(s))
                    plan.append((s, name, True))
                    plan += _walk(s, name, pats)
            else:
                name = os.path.basename(s)
                if _excluded(name, False, pats):
                    continue
                plan.append((s, name, False))

    seen = set()
    if not multi and len(plan) == 1 and not plan[0][2] and not os.path.isdir(dest_path):
        targets = [(plan[0][0], dest_path, plan[0][1], False)]
    else:
        if not dry:
            if "--mkpath" in names or multi:
                os.makedirs(dest_path, exist_ok=True)
        targets = [(s, os.path.join(dest_path, *r.split("/")) if r else dest_path, r, d) for s, r, d in plan]
    for s, t, rel, isdir in targets:
        if t in seen:
            continue
        seen.add(t)
        if isdir:
            if not os.path.isdir(t):
                if not dry:
                    os.makedirs(t, exist_ok=True)
                _say(out_fmt, "cd+++++++++", rel + "/", 0)
            continue
        new = not os.path.exists(t)
        if (ign_exist and not new) or (existing and new):
            continue
        st = os.stat(s)
        if not new:
            dt = os.stat(t)
            if update and dt.st_mtime > st.st_mtime:
                continue
            same = dt.st_size == st.st_size and abs(dt.st_mtime - st.st_mtime) < 1
            if checksum:
                same = dt.st_size == st.st_size and _digest(s) == _digest(t)
            if same and not ignore_times:
                continue
        if not dry:
            os.makedirs(os.path.dirname(t), exist_ok=True)
            tmp = t + ".~fake-rsync"
            shutil.copy2(s, tmp)
            os.replace(tmp, t)
        _say(out_fmt, ">f+++++++++" if new else ">f.st......", rel, st.st_size)
    if delete and files_from is None and recursive:
        keep = {os.path.normpath(t) for _, t, _, _ in targets}
        for d, dirs, files in os.walk(dest_path, topdown=False):
            for n in files + dirs:
                p = os.path.normpath(os.path.join(d, n))
                relp = os.path.relpath(p, dest_path).replace(os.sep, "/")
                if p not in keep and not _excluded(relp, os.path.isdir(p), pats):
                    _say(out_fmt, "*deleting  ", relp, 0)
                    if not dry:
                        shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
    return rc


def _walk(s, prefix, pats):
    out = []
    for d, dirs, files in os.walk(s):
        reld = os.path.relpath(d, s).replace(os.sep, "/")
        reld = "" if reld == "." else reld
        for n in sorted(dirs):
            rel = "/".join(x for x in (prefix, reld, n) if x)
            if _excluded(rel[len(prefix) + 1:] if prefix else rel, True, pats):
                dirs.remove(n)
                continue
            out.append((os.path.join(d, n), rel, True))
        for n in sorted(files):
            rel = "/".join(x for x in (prefix, reld, n) if x)
            if _excluded(rel[len(prefix) + 1:] if prefix else rel, False, pats):
                continue
            out.append((os.path.join(d, n), rel, False))
    return out


def _digest(p):
    import hashlib
    h = hashlib.md5()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 16), b""):
            h.update(b)
    return h.hexdigest()


def _say(fmt, item, name, size):
    if not fmt:
        return
    line = fmt.replace("%i", item).replace("%n", name).replace("%f", name).replace("%l", str(size))
    sys.stdout.write(line + "\n")


def main(argv):
    if not argv or argv[0] not in ("ssh", "rsync"):
        sys.stderr.write("usage: gpulink_fakes.py ssh|rsync ARGS...\n")
        return 2
    try:
        return (ssh_main if argv[0] == "ssh" else rsync_main)(argv[1:])
    except BrokenPipeError:
        return 255


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
