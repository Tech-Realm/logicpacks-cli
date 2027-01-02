"""The rental's ssh as argv lists for ssh / rsync / tar. Owner: M17-xfer. Built on lp.gpurent.keys (LPC_SSH / LPC_RSYNC test hooks).

Remote paths: "~/x" and "x" both mean x under the login home (rsync and the ssh shell start there), "/abs" is absolute.
rpath() gives the form for rsync targets (no shell, so no ~), shell_path() the form for a remote sh command line.
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field

from .. import keys


_CM_DIR = []


def _cm_dir_ok(d):
    import stat as _st
    try:
        st = os.lstat(d)
    except OSError:
        return False
    return _st.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not (st.st_mode & 0o077)


def _short_cm_dir():
    """a short private dir for ControlMaster sockets when LP_HOME is too deep: /tmp/lpc-<uid> when it is a real dir of
    ours with mode 0700 (created so), else a fresh mkdtemp (kept for this process). /tmp is shared: a link or someone
    else's dir is never used. None when nothing works (then no connection sharing)."""
    if _CM_DIR:
        return _CM_DIR[0] if _cm_dir_ok(_CM_DIR[0]) else None
    d = "/tmp/lpc-%d" % os.getuid()
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    except OSError:
        d = None
    if not (d and _cm_dir_ok(d)):
        try:
            import tempfile
            d = tempfile.mkdtemp(prefix="lpc-", dir="/tmp")      # 0700, ours, random name
        except OSError:
            return None
        if not _cm_dir_ok(d):
            return None
    _CM_DIR.append(d)
    return d


@dataclass
class Remote:
    rid: str            # rental id gpu-...
    conn: dict          # rec["conn"] (host, port, user ...)
    home: str = "~"
    _caps: dict = field(default_factory=dict, repr=False, compare=False)   # cached answers from the box (rsync: bool)

    @classmethod
    def from_rec(cls, rec):
        return cls(rid=rec["id"], conn=rec["conn"])

    def _check(self):
        """host / user must be plain words: no leading "-", no spaces or shell/ssh specials, no @ in user."""
        host, user = str(self.conn.get("host") or ""), str(self.conn.get("user") or "root")
        if not _HOST_RE.fullmatch(host) or host.startswith("-"):
            raise ValueError("bad GPU host %r" % host[:80])
        if not _USER_RE.fullmatch(user) or user.startswith("-"):
            raise ValueError("bad GPU ssh user %r" % user[:80])
        if self.conn.get("port") is not None:
            int(self.conn["port"])

    CM_MAX = 80      # unix sockets max ~104 bytes (macOS); ssh binds "<path>.<16 random chars>" first, so keep room

    def control_path(self):
        """the ControlMaster socket (non-Windows): short, under the lpc ssh dir. A long LP_HOME (deep $TMPDIR, deep home)
        falls back to /tmp/lpc-<uid>/ (ours, 0700, not a link); None when neither fits: then no connection sharing."""
        name = "cm-" + hashlib.sha1(str(self.rid).encode()).hexdigest()[:10]
        p = os.path.join(keys.ssh_dir(), name)
        if len(p.encode()) <= self.CM_MAX:
            return p
        d = _short_cm_dir()
        if not d:
            return None
        p = os.path.join(d, name)
        return p if len(p.encode()) <= self.CM_MAX else None

    def _mux(self):
        if keys.IS_WIN:
            return []
        cp = self.control_path()
        if not cp:
            return []
        return ["-o", "ControlMaster=auto", "-o", "ControlPath=" + cp, "-o", "ControlPersist=60"]

    def _opts(self, batch=True):
        self._check()
        o = keys.opts(self.conn, self.rid, batch=batch)
        return o[:-1] + self._mux(), o[-1]   # (options, user@host): keys.opts puts the destination last

    def close(self):
        """end the shared ssh connection (ssh -O exit); errors ignored."""
        if keys.IS_WIN:
            return
        try:
            o, dest = self._opts(True)
            subprocess.run(keys.ssh_cmd() + o + ["-O", "exit", dest], capture_output=True, timeout=15,
                           stdin=subprocess.DEVNULL)
        except (OSError, ValueError, subprocess.SubprocessError, Exception):
            pass

    def ssh_argv(self, cmd=None, batch=True, tty=False):
        """[ssh ... host] (+ cmd). Uses keys.ssh_cmd() + keys.opts(conn, rid, batch)."""
        o, dest = self._opts(batch)
        argv = keys.ssh_cmd() + ["-t" if tty else "-T"] + o + [dest]
        return argv + [cmd] if cmd is not None else argv

    def rsync_e(self):
        """The -e value for rsync (the ssh command with its options, as one shell-quoted string)."""
        o, _ = self._opts(True)
        return " ".join(shlex.quote(a) for a in keys.ssh_cmd() + ["-T"] + o)

    def userhost(self):
        user = self.conn.get("user") or "root"
        host = str(self.conn["host"])
        if ":" in host and not host.startswith("["):
            host = "[%s]" % host              # IPv6 literal: rsync needs the brackets
        return "%s@%s" % (user, host)

    def target(self, path):
        """user@host:path for rsync."""
        return "%s:%s" % (self.userhost(), rpath(path))

    def run(self, cmd, timeout=120, input=None):
        """one sh command on the box, no tty, bytes in/out. CompletedProcess."""
        return subprocess.run(self.ssh_argv(cmd), input=input, capture_output=True, timeout=timeout,
                              stdin=None if input is not None else subprocess.DEVNULL)

    def has_rsync(self):
        """rsync on the box? Asked once per Remote (command -v rsync over ssh)."""
        if "rsync" not in self._caps:
            try:
                r = self.run("command -v rsync >/dev/null 2>&1 && echo yes || echo no", timeout=60)
                self._caps["rsync"] = r.returncode == 0 and r.stdout.strip().endswith(b"yes")
            except (subprocess.TimeoutExpired, OSError):
                self._caps["rsync"] = False
        return self._caps["rsync"]


_HOST_RE = re.compile(r"[A-Za-z0-9._:\[\]-]{1,253}")
_USER_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def rpath(path):
    """remote path for rsync: ~ and ~/ become home-relative; a relative path gets ./ so a leading dash is never an option."""
    p = str(path).replace("\\", "/")
    if p in ("~", "~/", ""):
        return "."
    if p.startswith("~/"):
        p = p[2:]
    if p.startswith("/"):
        return p
    return p if p.startswith("./") else "./" + p


def shell_path(path):
    """remote path as a word for a remote sh command line: "$HOME"/'rest' or '/abs' (quoted, any characters)."""
    p = rpath(path)
    if p.startswith("/"):
        return shlex.quote(p)
    rest = p[2:] if p.startswith("./") else p
    if rest in ("", "."):
        return '"$HOME"'
    return '"$HOME"/' + shlex.quote(rest)


_RSYNC_OK = {}


def _rsync_usable(argv):
    """real rsync >= 3 (protocol >= 30: --protect-args, --from0 --files-from). macOS's openrsync / 2.6.9 are not."""
    key = tuple(argv)
    if key not in _RSYNC_OK:
        try:
            out = subprocess.run(argv + ["--version"], capture_output=True, text=True, timeout=20,
                                 stdin=subprocess.DEVNULL).stdout or ""
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        m = re.search(r"protocol version\s+(\d+)", out)
        _RSYNC_OK[key] = bool(m) and int(m.group(1)) >= 30 and "openrsync" not in out.lower()
    return _RSYNC_OK[key]


def rsync_bin():
    """[rsync]: LPC_RSYNC (tests: path or JSON list), else PATH; None when missing (then xfer uses tar over ssh).
    LPC_RSYNC=none forces "missing". A found rsync that is too old (openrsync, 2.x) counts as missing."""
    env = os.environ.get("LPC_RSYNC")
    if env is not None and env.strip().lower() in ("none", "0", "off", "false"):
        return None
    if env and env.startswith("["):
        argv = list(json.loads(env))
    else:
        b = env or shutil.which("rsync")
        if not b:
            return None
        argv = [b]
    if env:                                  # a test hook: ask every time (its answer can depend on the env)
        _RSYNC_OK.pop(tuple(argv), None)
    return argv if _rsync_usable(argv) else None
