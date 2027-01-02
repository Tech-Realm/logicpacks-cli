#!/usr/bin/env python3
"""POSIX-only calls under lp/lpc and the lp modules it imports: a static (AST) audit for the Windows build of lpc.

Each hit is either GUARDED (a platform check sits around it or right before it, a try/except catches what Windows raises,
or the line says `# lpc-posix-ok: <why>`) or FLAGGED. Flagged hits fail tests/test_lpc_posix_audit.py unless they are in
scripts/lpc_posix_allowlist.json, where every entry names its owner (the milestone that owns the file: flag, don't fix).

What counts (kind: what breaks on Windows):
  posix-module     import fcntl / pwd / grp / termios / tty / pty / resource / curses / crypt / syslog / posix (ImportError)
  os-posix         os.uname, os.getuid/geteuid/getgid, os.fork, os.setuid, os.chown, os.WNOHANG, os.O_NOFOLLOW ... (AttributeError)
  signal-posix     signal.SIGKILL/SIGHUP/SIGUSR1/SIGCHLD/SIGALRM/SIGQUIT/SIGPIPE/SIGWINCH, signal.alarm, add_signal_handler
  process-group    os.killpg, os.setsid, os.setpgrp, os.getpgid, start_new_session=, preexec_fn= (ValueError / AttributeError)
  kill-0-probe     os.kill(pid, 0) as a liveness check: 0 is CTRL_C_EVENT on Windows, so it signals instead of probing
  posix-path       hard-coded /tmp, /usr, /bin, /etc, /proc, /dev, /var, /opt paths in code (not in docstrings)
  env-posix        os.environ["HOME"|"USER"|"SHELL"|"LOGNAME"|"TMPDIR"] with no default (KeyError: Windows has USERPROFILE)
  shell-posix      shell=True / os.system / os.popen with POSIX shell syntax (cmd.exe runs it)
  shell-dynamic    shell=True / os.system / os.popen with a built string (which shell syntax is unknown)
  posix-command    subprocess argv starting with a POSIX-only tool (sh, bash, ps, kill, lsof, which, xdg-open, open, chmod ...)
  mode-check       permission-bit checks: st_mode & 0o..., stat.S_IMODE / S_IRWXG / S_IWOTH ..., os.X_OK (no POSIX modes on NTFS)
  chmod-readonly   os.chmod(p, mode) without the owner-write bit: Windows makes the file read-only (later writes/deletes fail)
  symlink          os.symlink / Path.symlink_to (needs admin or developer mode on Windows)
  select-posix     select.poll / epoll / kqueue
  rename-over      os.rename onto a path that may exist (FileExistsError on Windows; os.replace replaces on every OS)
Notes (reported, never failing): chmod (a no-op for modes with the write bit on Windows; a 0o600 secret file is not private there).

Usage:  python scripts/lpc_posix_audit.py [--json] [--all] [--depth N] [--root REPO] [--write-allowlist --why TEXT]
Exit 0 when every flagged hit is allowlisted, 1 otherwise (a CI gate), 2 on a usage error or a --write-allowlist with new
entries and no --why. --all also prints guarded hits and notes. --json: "files" and "failing" are counts there.
Allowlist keys are file::func::kind::detail (#n for the n-th identical flagged hit in one function).
"""
import argparse
import ast
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
ALLOWLIST = os.path.join(HERE, "lpc_posix_allowlist.json")

POSIX_MODULES = {"fcntl", "pwd", "grp", "termios", "tty", "pty", "resource", "curses", "crypt", "syslog", "posix", "spwd"}
OS_POSIX = {"uname", "getuid", "geteuid", "getgid", "getegid", "getgroups", "setuid", "setgid", "seteuid", "setegid",
            "setreuid", "setregid", "initgroups", "fork", "forkpty", "openpty", "mkfifo", "mknod", "chown", "lchown", "fchown",
            "WNOHANG", "WUNTRACED", "WIFEXITED", "WEXITSTATUS", "WIFSIGNALED", "WTERMSIG", "getloadavg", "sync", "nice",
            "statvfs", "fstatvfs", "sched_getaffinity", "sched_setaffinity", "O_NOFOLLOW", "O_CLOEXEC", "O_DIRECTORY",
            "O_NONBLOCK", "O_SYNC", "O_NDELAY", "getppid_posix", "ttyname", "ctermid", "geteuid", "posix_spawn", "wait3",
            "wait4", "getsid", "tcgetpgrp", "tcsetpgrp", "pathconf", "fpathconf", "sysconf", "confstr", "lchmod"}
PROCESS_GROUP = {"killpg", "setsid", "setpgrp", "getpgid", "getpgrp", "setpgid"}
SIGNAL_POSIX = {"SIGKILL", "SIGHUP", "SIGUSR1", "SIGUSR2", "SIGCHLD", "SIGALRM", "SIGQUIT", "SIGPIPE", "SIGWINCH",
                "SIGTSTP", "SIGCONT", "SIGSTOP", "SIGTTIN", "SIGTTOU", "SIGXCPU", "SIGPROF", "SIGVTALRM", "SIGIO", "SIGSYS",
                "alarm", "setitimer", "getitimer", "pause", "siginterrupt", "pthread_kill", "pthread_sigmask", "sigwait",
                "ITIMER_REAL"}
SELECT_POSIX = {"poll", "epoll", "kqueue", "kevent", "devpoll", "POLLIN", "EPOLLIN"}
STAT_MODE = {"S_IMODE", "S_IRWXU", "S_IRWXG", "S_IRWXO", "S_IRUSR", "S_IXUSR", "S_IRGRP", "S_IWGRP", "S_IXGRP", "S_IROTH",
             "S_IWOTH", "S_IXOTH", "S_ISUID", "S_ISGID", "S_ISVTX", "S_IEXEC"}
SOCKET_POSIX = {"AF_UNIX", "SO_REUSEPORT", "SO_PEERCRED", "socketpair_unix"}
POSIX_ENV = {"HOME", "USER", "SHELL", "LOGNAME", "TMPDIR"}
POSIX_CMDS = {"sh", "bash", "zsh", "dash", "ps", "kill", "pkill", "pgrep", "killall", "lsof", "fuser", "which", "xdg-open",
              "open", "chmod", "chown", "ln", "uname", "id", "nohup", "setsid", "sudo", "launchctl", "systemctl", "ss",
              "stty", "tput", "mkfifo", "pbcopy", "pbpaste", "osascript", "security", "df", "du", "true", "false", "env",
              "readlink", "grep", "sed", "awk", "head", "tail", "cat", "rm", "cp", "mv", "touch", "mkdir", "xargs",
              "/bin/sh", "/bin/bash", "/usr/bin/env", "/usr/bin/open"}
PATH_PREFIXES = ("/tmp", "/usr", "/bin", "/sbin", "/etc", "/proc", "/dev", "/var", "/opt", "/private/tmp", "/run", "/sys")
SHELL_POSIX_RE = re.compile(r"2>&1|>\s*/dev/null|/dev/null|\$\(|`|\|\|\s*true|;\s|\bexport\s|\bsource\s|~/|\bnohup\b|&\s*$|"
                            r"'[^']*'|\$[A-Za-z_{]|\b(grep|sed|awk|head|tail|xargs|kill|which|cat|rm|chmod|ln|sh|bash)\b")
WIN_NAME_RE = re.compile(r"(?i)^_*(is_?win(dows|32)?|on_?win(dows)?|windows|win32|is_?nt)$")            # true on Windows
POSIX_NAME_RE = re.compile(r"(?i)^_*(is_?posix|posix|on_?posix|is_?unix|unix)$")                      # false on Windows
UNIX_NAME_RE = re.compile(r"(?i)^_*(is_?mac(os)?|is_?darwin|is_?linux|macos|darwin|linux|on_?mac|on_?linux)$")  # one unix
CAP_NAME_RE = re.compile(r"(?i)^_*(has|can)_?(fcntl|pwd|grp|termios|tty|pty|resource|curses|posix|symlinks?|fork|killpg|"
                         r"setsid|uname|getuid|signals?|sig[a-z]+|wnohang|poll|epoll)$")                   # a capability
WIN_VALUES = {"win32", "nt", "Windows", "schtasks"}
# cygwin is a POSIX layer: sys.platform == "cygwin" is false on the native Windows build lpc ships
UNIX_VALUES = {"darwin", "linux", "Darwin", "Linux", "launchd", "systemd", "freebsd", "cygwin"}
SUBPROCESS_FUNCS = {"run", "call", "check_call", "check_output", "Popen", "getoutput", "getstatusoutput"}
TRY_CATCHES = {  # which except clauses make a hit safe
    "posix-module": {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"},
    # a missing os name raises AttributeError on Windows, not OSError: `except OSError` does not make these safe
    "os-posix": {"AttributeError", "Exception", "BaseException", "NotImplementedError"},
    "signal-posix": {"AttributeError", "Exception", "BaseException", "NotImplementedError", "ValueError"},
    "process-group": {"AttributeError", "Exception", "BaseException", "ValueError"},
    "select-posix": {"AttributeError", "Exception", "BaseException"},
    "rename-over": {"FileExistsError", "OSError", "Exception", "BaseException"},
    "symlink": {"OSError", "NotImplementedError", "Exception", "BaseException", "PermissionError"},
    # reading /proc/<pid>/stat or /etc/... inside try/except OSError: missing on Windows, and the except is the fallback
    "posix-path-read": {"OSError", "FileNotFoundError", "IOError", "Exception", "BaseException"},
}
READ_PREFIXES = ("/proc/", "/sys/", "/etc/", "/dev/tty")   # probes: open in try/except OSError, the except is the fallback
NOTE_KINDS = {"chmod"}
PRAGMA = "lpc-posix-ok"
DEPTH = 2        # lp/lpc + what it imports + what those import (lpc gpu -> lp.gpurent -> lp.gpurent.session)

# Who owns which file (release-window/LPC-BRIEF.md, "File ownership"). Owned files are flagged to their owner, never fixed
# here; everything else under lp/ is unowned and gets fixed by this audit's branch.
OWNERS = [
    ("lp/lpc/packinit.py", "M3"), ("lp/lpc/cmd_hub.py", "M3"), ("lp/lpc/hubinfo.py", "M3"), ("lp/lpc/hubmail.py", "M3"),
    ("lp/lpc/cmd_gen.py", "M4"), ("lp/lpc/cmd_creative.py", "M4"), ("lp/lpc/media_bin.py", "M4"), ("lp/studio.py", "M4"),
    ("lp/ownmedia.py", "M4"),
    ("lp/lpc/cmd_gpu.py", "M5"), ("lp/machine/", "M5"), ("lp/gpurent/", "M5"),
    ("lp/lpc/cmd_connect.py", "M6"), ("lp/lpc/cmd_deploy.py", "M6"), ("lp/lpc/cmd_push.py", "M6"), ("lp/lpc/cmd_tool.py", "M6"),
    ("lp/lpc/conn.py", "M6"), ("lp/lpc/conntools.py", "M6"), ("lp/lpc/ship.py", "M6"), ("lp/lpc/_args.py", "M6"),
    ("lp/lpc/cmd_share.py", "M7"), ("lp/lpc/share.py", "M7"), ("lp/lpc/cloudflared.py", "M7"), ("lp/lpcshare.py", "M7"),
    ("lp/lpc/account.py", "M14a"), ("lp/lpc/cmd_login.py", "M14a"), ("lp/lpc/cmd_logout.py", "M14a"),
    ("lp/lpc/cmd_whoami.py", "M14a"), ("lp/lpc/cmd_init.py", "M14a"),
    ("lp/lpc/out.py", "M14b"), ("lp/lpc/spec.py", "M14b"), ("lp/lpc/cmd_agent_help.py", "M14b"),
    ("lp/lpc/cmd_spaces.py", "M15"), ("lp/lpc/cmd_note.py", "M15"), ("lp/lpc/spaces.py", "M15"),
    ("lp/lpc/spaces_api.py", "M15"), ("lp/lpc/notes_index.py", "M15"),
    ("lp/lpc/cmd_mail.py", "M16"), ("lp/lpc/mailvault.py", "M16"),
    ("lp/lpc/", "M0"),   # router, binaries, paths, registry, servers, fast, folder, api, doctor/update/stop, code
]


def owner_of(rel):
    for pre, who in OWNERS:
        if rel == pre or (pre.endswith("/") and rel.startswith(pre)):
            return who
    return "unowned"


# ---------------------------------------------------------------- import closure

def _mod_file(root, dotted):
    """lp.x.y -> repo-relative lp/x/y.py or lp/x/y/__init__.py, or None (not ours)."""
    if not dotted or not (dotted == "lp" or dotted.startswith("lp.")):
        return None
    base = os.path.join(root, *dotted.split("."))
    for cand in (base + ".py", os.path.join(base, "__init__.py")):
        if os.path.isfile(cand):
            return os.path.relpath(cand, root).replace(os.sep, "/")
    return None


def _package_of(rel):
    parts = rel[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    else:
        parts = parts[:-1]
    return ".".join(parts)


def imports_of(root, rel, tree):
    """Repo-relative files of the lp modules `rel` imports (top level and inside functions)."""
    out = set()
    pkg = _package_of(rel)
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                f = _mod_file(root, a.name)
                if f:
                    out.add(f)
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                bits = pkg.split(".")
                if n.level > 1:
                    bits = bits[:-(n.level - 1)] if n.level - 1 < len(bits) else []
                base = ".".join(bits + ([n.module] if n.module else []))
            else:
                base = n.module or ""
            f = _mod_file(root, base)
            if f:
                out.add(f)
            for a in n.names:        # from lp import util / from . import paths
                f2 = _mod_file(root, base + "." + a.name) if base else None
                if f2:
                    out.add(f2)
    return out


def scope(root=REPO, depth=None):
    """lp/lpc/**.py plus the lp modules they import, `depth` levels out (1 = direct imports only)."""
    start = []
    lpc = os.path.join(root, "lp", "lpc")
    for d, _, fs in os.walk(lpc):
        for f in fs:
            if f.endswith(".py"):
                start.append(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/"))
    depth = DEPTH if depth is None else depth
    seen = set(start)
    frontier = sorted(start)
    for _ in range(max(0, depth)):
        nxt = set()
        for rel in frontier:
            t = _parse(root, rel)
            if t is None:
                continue
            for f in imports_of(root, rel, t):
                if f not in seen:
                    seen.add(f)
                    nxt.add(f)
        frontier = sorted(nxt)
    return sorted(seen)


_CACHE = {}


def _parse(root, rel):
    k = (root, rel)
    if k not in _CACHE:
        try:
            with open(os.path.join(root, rel), "rb") as f:
                src = f.read().decode("utf-8", "replace")
            _CACHE[k] = (ast.parse(src, rel), src.splitlines())
        except (OSError, SyntaxError):
            _CACHE[k] = (None, [])
    return _CACHE[k][0]


# ---------------------------------------------------------------- guards

def _names_in(expr):
    for n in ast.walk(expr):
        if isinstance(n, ast.Name):
            yield n.id
        elif isinstance(n, ast.Attribute):
            yield n.attr


def _dotted(n):
    parts = []
    while isinstance(n, ast.Attribute):
        parts.append(n.attr)
        n = n.value
    if isinstance(n, ast.Name):
        parts.append(n.id)
        return ".".join(reversed(parts))
    if isinstance(n, ast.Call):
        inner = _dotted(n.func)
        return (inner + "()." + ".".join(reversed(parts))) if inner and parts else (inner + "()" if inner else "")
    return ""


class Guards:
    """Platform checks. classify(test) -> (family, positive): family "win" (true on Windows when positive), "unix" (true on
    one POSIX system when positive: darwin/linux/launchd), "cap" (a capability: hasattr(os, ...), shutil.which, if fcntl:),
    or None (not a platform check). positive None = a check of unknown direction (it covers neither branch: see win_value)."""

    def __init__(self, tree):
        self.names = {}
        for n in tree.body:        # module-level IS_WIN = sys.platform.startswith("win") and the like
            if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
                c = self.classify(n.value)
                if c[0]:
                    for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                        if isinstance(t, ast.Name):
                            self.names[t.id] = c

    def _name(self, ident, hit_mod):
        if ident in self.names:
            return self.names[ident]
        if WIN_NAME_RE.match(ident):
            return ("win", True)
        if POSIX_NAME_RE.match(ident):
            return ("win", False)
        if UNIX_NAME_RE.match(ident):
            return ("unix", True)
        if CAP_NAME_RE.match(ident) or (hit_mod and ident == hit_mod):
            return ("cap", True)
        return (None, None)

    def classify(self, e, hit_mod=None):
        if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
            f, p = self.classify(e.operand, hit_mod)
            return (f, None if p is None else not p)
        if isinstance(e, ast.BoolOp):     # see win_value(): and/or are folded there; here only "some platform check"
            for v in e.values:
                c = self.classify(v, hit_mod)
                if c[0]:
                    return (c[0], None)
            return (None, None)
        if isinstance(e, ast.Name):
            return self._name(e.id, hit_mod)
        if isinstance(e, ast.Attribute):
            d = _dotted(e)
            if d in ("sys.platform", "os.name", "platform.system"):
                return ("win", None)
            return self._name(e.attr, hit_mod)
        if isinstance(e, ast.Call):
            fn = _dotted(e.func)
            if fn in ("hasattr", "getattr") and e.args and isinstance(e.args[0], ast.Name) and e.args[0].id in (
                    "os", "signal", "select", "stat", "socket", "time", "asyncio", "sys", "subprocess", "fcntl", "termios"):
                return ("cap", True)   # hasattr(os, "killpg") / getattr(signal, "SIGKILL", None)
            if fn in ("which", "shutil.which", "_which"):
                # if shutil.which("systemctl"): a POSIX capability only when the probed tool is POSIX-only (a which()
                # of anything else, say git or ffmpeg, is just as true on Windows)
                tool = _const_str(e.args[0]) if e.args else None
                if tool and (tool in POSIX_CMDS or tool.rsplit("/", 1)[-1] in POSIX_CMDS):
                    return ("cap", True)
                return (None, None)
            if isinstance(e.func, ast.Attribute) and e.func.attr == "startswith" and e.args and isinstance(e.args[0], ast.Constant):
                v = e.args[0].value
                if v in ("win", "win32"):
                    return ("win", True)
                if v in ("linux", "darwin", "freebsd", "cygwin"):
                    return ("unix", True)
            if fn == "sys.getwindowsversion":
                return ("win", True)
            return (None, None)
        if isinstance(e, ast.Compare) and len(e.ops) == 1:
            op, rhs = e.ops[0], e.comparators[0]
            neg = isinstance(op, (ast.NotEq, ast.IsNot, ast.NotIn))
            vals = []
            for side in (e.left, rhs):
                if isinstance(side, ast.Constant):
                    vals.append(side.value)
                elif isinstance(side, (ast.Tuple, ast.List, ast.Set)):
                    vals += [x.value for x in side.elts if isinstance(x, ast.Constant)]
            if any(v in WIN_VALUES for v in vals if isinstance(v, str)):
                return ("win", not neg)
            if "posix" in vals:
                return ("win", neg)
            if any(v in UNIX_VALUES for v in vals if isinstance(v, str)):
                return ("unix", not neg)
            if any(v is None for v in vals) and isinstance(op, (ast.Is, ast.IsNot)):   # fcntl is None / _HAS is not None
                f, p = self.classify(e.left, hit_mod)
                if f:
                    return (f, None if p is None else (not p if isinstance(op, ast.Is) else p))
            f, p = self.classify(e.left, hit_mod)
            if f:
                return (f, None)
        return (None, None)

    def win_value(self, test, hit_mod=None):
        """The value of `test` on Windows: True (always true there), False (always false there) or None (unknown: it
        depends on something that is not a platform check, or on a check of unknown direction)."""
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            v = self.win_value(test.operand, hit_mod)
            return None if v is None else not v
        if isinstance(test, ast.BoolOp):
            vals = [self.win_value(v, hit_mod) for v in test.values]
            if isinstance(test.op, ast.And):
                if False in vals:
                    return False
                return True if all(v is True for v in vals) else None
            if True in vals:
                return True
            return False if all(v is False for v in vals) else None
        f, p = self.classify(test, hit_mod)
        if not f or p is None:
            return None
        if f == "win":
            return bool(p)
        return not p          # "unix" / "cap" checks are false on Windows when positive

    def protects(self, test, branch, hit_mod=None):
        """Is a POSIX-only hit safe in `branch` ("body": test true, "orelse": test false) of `if test`? Only when the test
        has a known value on Windows that keeps the branch from running there: `if IS_MAC and x:` covers its body, not
        its else; `if x or not IS_WIN:` and checks of unknown direction cover neither branch."""
        v = self.win_value(test, hit_mod)
        if v is None:
            return False
        return (v is False) if branch == "body" else (v is True)


def _exits(body):
    """Does this block never fall through (ends in return/raise/continue/break, on every path)?"""
    if not body:
        return False
    last = body[-1]
    if isinstance(last, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
        return True
    if isinstance(last, ast.If):
        return _exits(last.body) and _exits(last.orelse)
    if isinstance(last, ast.Try):
        return _exits(last.finalbody) or ((_exits(last.body) or _exits(last.orelse)) and all(_exits(h.body) for h in last.handlers))
    if isinstance(last, ast.With):
        return _exits(last.body)
    return False


def _imports_posix(n):
    if isinstance(n, ast.Import):
        return any(a.name.split(".")[0] in POSIX_MODULES for a in n.names)
    return not n.level and (n.module or "").split(".")[0] in POSIX_MODULES


def _exit_guards(stmts):
    """`if <platform>: ...return` statements in `stmts`, also inside a try/with (try: if IS_WIN: ...; return)."""
    for st in stmts:
        if isinstance(st, ast.If):
            yield st
        elif isinstance(st, (ast.Try, ast.With)):
            yield from _exit_guards(st.body)


def _guarded(stack, node, kind, guards, hit_mod=None, read_only=False):
    """Is the hit at `node` (ancestors in `stack`, outermost first) behind a platform check that keeps Windows away, or a
    try/except that catches what Windows raises? `if sys.platform == "darwin": A else: B` protects A, not B."""
    chain = stack + [node]
    for i, anc in enumerate(stack):
        child = chain[i + 1]
        if isinstance(anc, (ast.If, ast.IfExp, ast.While)) and child is not anc.test:
            in_body = child is anc.body or (isinstance(anc.body, list) and child in anc.body)
            if guards.protects(anc.test, "body" if in_body else "orelse", hit_mod):
                return True
        if isinstance(anc, ast.BoolOp):    # IS_MAC and subprocess.run(["open", ...]) / IS_WIN or os.killpg(...)
            for v in anc.values:
                if v is child and kind != "mode-check":     # short-circuit: only earlier operands keep it from running
                    break
                if v is not child and guards.protects(v, "body" if isinstance(anc.op, ast.And) else "orelse", hit_mod):
                    return True
        tk = "posix-path-read" if kind == "posix-path" and read_only else kind
        if isinstance(anc, ast.Try) and child in anc.body and tk in TRY_CATCHES:
            catches = set(TRY_CATCHES[tk])
            before = anc.body[:anc.body.index(child)]
            if any(isinstance(b, (ast.Import, ast.ImportFrom)) and _imports_posix(b) for b in before):
                catches |= {"ImportError", "ModuleNotFoundError"}   # try: import pwd; pwd.getpwuid(os.getuid()) except ImportError
            for h in anc.handlers:
                names = set() if h.type is None else set(_names_in(h.type))
                if h.type is None or names & catches:
                    return True
        for field in ("body", "orelse", "finalbody"):      # an early `if IS_WIN: return ...` before the hit in the same block
            block = getattr(anc, field, None)
            if isinstance(block, list) and child in block:
                for prev in _exit_guards(block[:block.index(child)]):
                    if _exits(prev.body) and guards.protects(prev.test, "orelse", hit_mod):
                        return True
                    if _exits(prev.orelse) and not _exits(prev.body) and guards.protects(prev.test, "body", hit_mod):
                        return True
    return False


# ---------------------------------------------------------------- the scan

class Hit(dict):
    pass


def _qual(stack):
    return ".".join(a.name for a in stack if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))) or "<module>"


def _const_str(n):
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return n.value
    if isinstance(n, ast.JoinedStr):
        return "".join(v.value for v in n.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return None


def _is_path_literal(s):
    for p in PATH_PREFIXES:
        if s == p or s.startswith(p + "/"):
            return True
    return False


def _kw(call, name):
    for k in call.keywords:
        if k.arg == name:
            return k.value
    return None


def scan_file(root, rel):
    tree = _parse(root, rel)
    if tree is None:
        return []
    lines = _CACHE[(root, rel)][1]
    guards = Guards(tree)
    hits = []
    aliases = {}                  # from os import getuid as g -> g: os.getuid
    docstrings = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body:
            b = n.body[0]
            if isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant) and isinstance(b.value.value, str):
                docstrings.add(id(b.value))
        if isinstance(n, ast.ImportFrom) and n.module in ("os", "signal", "select", "stat") and not n.level:
            for a in n.names:
                aliases[a.asname or a.name] = n.module + "." + a.name

    def add(stack, node, kind, detail, hit_mod=None):
        line = getattr(node, "lineno", 0)
        src = lines[line - 1] if 0 < line <= len(lines) else ""
        # `# lpc-posix-ok: <why>` on the hit's line, or anywhere from the comment line right above its statement down to it
        st = next((a for a in reversed(stack + [node]) if isinstance(a, ast.stmt)), None)
        first = min(getattr(st, "lineno", line), line)
        pragma = any(PRAGMA in lines[i - 1] for i in range(max(1, first), line + 1) if i <= len(lines)) or \
            (first > 1 and lines[first - 2].strip().startswith("#") and PRAGMA in lines[first - 2])
        ro = kind == "posix-path" and detail.startswith(READ_PREFIXES)
        g = "pragma" if pragma else ("guarded" if _guarded(stack, node, kind, guards, hit_mod, ro) else "")
        hits.append(Hit(file=rel, line=line, kind=kind, detail=detail, func=_qual(stack), owner=owner_of(rel),
                        status="note" if kind in NOTE_KINDS else (g or "flagged"), code=src.strip()[:160]))

    def attr_kind(mod, attr):
        if mod == "os" and attr in PROCESS_GROUP:
            return "process-group"
        if mod == "os" and attr in OS_POSIX:
            return "os-posix"
        if mod == "signal" and attr in SIGNAL_POSIX:
            return "signal-posix"
        if mod == "select" and attr in SELECT_POSIX:
            return "select-posix"
        if mod == "stat" and attr in STAT_MODE:
            return "mode-check"
        if mod == "os" and attr == "X_OK":
            return "mode-check"
        if mod == "socket" and attr in SOCKET_POSIX:
            return "os-posix"
        return None

    def visit(node, stack):
        # ---- imports of POSIX-only modules
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if top in POSIX_MODULES:
                    add(stack, node, "posix-module", "import " + a.name, hit_mod=a.asname or top)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module and node.module.split(".")[0] in POSIX_MODULES:
            add(stack, node, "posix-module", "from %s import ..." % node.module, hit_mod=node.module.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module in ("os", "signal", "select", "stat"):
            for a in node.names:
                k = attr_kind(node.module, a.name)
                if k:
                    add(stack, node, k, "from %s import %s" % (node.module, a.name))
        # ---- module attributes
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            k = attr_kind(node.value.id, node.attr)
            if k == "mode-check" and node.attr != "X_OK" and any(
                    isinstance(a, ast.Call) and _dotted(a.func).rsplit(".", 1)[-1] in ("chmod", "fchmod") for a in stack):
                k = None          # os.chmod(p, st.st_mode | stat.S_IXUSR) sets bits (the chmod note covers it), not a check
            if k:
                add(stack, node, k, "%s.%s" % (node.value.id, node.attr))
            elif node.attr == "add_signal_handler":
                add(stack, node, "signal-posix", "loop.add_signal_handler")
        elif isinstance(node, ast.Attribute) and node.attr == "add_signal_handler":
            add(stack, node, "signal-posix", "loop.add_signal_handler")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in aliases:
            mod, _, attr = aliases[node.id].partition(".")
            k = attr_kind(mod, attr)
            if k:
                add(stack, node, k, aliases[node.id])
        # ---- calls
        if isinstance(node, ast.Call):
            fn = _dotted(node.func)
            tail = fn.rsplit(".", 1)[-1]
            for kw in ("start_new_session", "preexec_fn"):
                v = _kw(node, kw)
                if v is not None and not (isinstance(v, ast.Constant) and v.value in (False, None)):
                    add(stack + [node], v, "process-group", "%s=" % kw)
            if fn == "os.kill" and len(node.args) >= 2:
                # os.kill(pid, 0), also as one arm of `X if IS_WIN else 0` (the hit sits on that arm, so the IfExp's
                # test decides whether Windows can reach it)
                def zeros(s, path):
                    if (isinstance(s, ast.Constant) and s.value == 0 and not isinstance(s.value, bool)) or \
                            _dotted(s) in ("signal.SIG_DFL",):
                        yield s, path
                    elif isinstance(s, ast.IfExp):
                        yield from zeros(s.body, path + [s])
                        yield from zeros(s.orelse, path + [s])
                for z, path in zeros(node.args[1], []):
                    if path:
                        add(stack + [node] + path, z, "kill-0-probe", "os.kill(pid, 0)")
                    else:
                        add(stack, node, "kill-0-probe", "os.kill(pid, 0)")
            if fn == "os.rename":
                add(stack, node, "rename-over", "os.rename")
            if fn in ("os.symlink",) or tail == "symlink_to":
                add(stack, node, "symlink", fn if fn == "os.symlink" else ".symlink_to()")
            if fn in ("os.chmod", "os.fchmod", "os.lchmod") or (tail == "chmod" and isinstance(node.func, ast.Attribute)
                                                                and fn not in ("os.chmod",)):
                mode = node.args[1] if fn.startswith("os.") and len(node.args) >= 2 else (node.args[0] if node.args and not fn.startswith("os.") else None)
                if isinstance(mode, ast.Constant) and isinstance(mode.value, int) and not (mode.value & 0o200):
                    add(stack, node, "chmod-readonly", "chmod %s" % oct(mode.value))
                else:
                    add(stack, node, "chmod", "chmod")
            shell = _kw(node, "shell")
            is_sub = tail in SUBPROCESS_FUNCS and (fn.split(".")[0] in ("subprocess", "sp", "_sp", "_subprocess")
                                                   or fn in ("Popen", "check_output", "check_call"))
            shellish = fn in ("os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput") or \
                (isinstance(shell, ast.Constant) and shell.value is True)
            if shellish and node.args:
                s = _const_str(node.args[0])
                if s is not None and SHELL_POSIX_RE.search(s):
                    add(stack, node, "shell-posix", "%s(%r)" % (fn, s[:60]))
                elif s is None or isinstance(node.args[0], ast.JoinedStr):
                    add(stack, node, "shell-dynamic", "%s(<built string>)" % fn)
            elif (is_sub or fn in ("os.execvp", "os.execv", "os.execlp", "os.spawnvp")) and node.args:
                a0 = node.args[0] if not fn.startswith("os.exec") else (node.args[1] if len(node.args) > 1 else None)
                first = None
                if isinstance(a0, (ast.List, ast.Tuple)) and a0.elts:
                    first = _const_str(a0.elts[0])
                elif fn.startswith("os.exec") or fn == "os.spawnvp":
                    first = _const_str(node.args[0]) if node.args else None
                if first and (first in POSIX_CMDS or (first.startswith("/") and first.split("/")[-1] in POSIX_CMDS)):
                    add(stack, node, "posix-command", "%s([%r, ...])" % (fn, first))
        # ---- start_new_session as a dict key (kw = {"start_new_session": True})
        if isinstance(node, ast.Dict):
            for k in node.keys:
                if isinstance(k, ast.Constant) and k.value in ("start_new_session", "preexec_fn"):
                    add(stack + [node], k, "process-group", "%s (dict)" % k.value)
        # ---- os.environ["HOME"]
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and _dotted(node.value) == "os.environ":
            s = _const_str(node.slice)
            if s in POSIX_ENV:
                add(stack, node, "env-posix", 'os.environ["%s"]' % s)
        # ---- permission bits: st_mode & 0o077
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitAnd):
            seg = ast.get_source_segment("\n".join(lines), node) or ""
            if "st_mode" in seg and ("0o" in seg or "S_I" in seg):
                add(stack, node, "mode-check", seg[:60])
        # ---- hard-coded POSIX paths
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings and _is_path_literal(node.value.split(" ")[0]):
            add(stack, node, "posix-path", node.value[:60])
        for child in ast.iter_child_nodes(node):
            visit(child, stack + [node])

    visit(tree, [])
    # one hit per (line, kind, detail): an Attribute inside a Call is seen once
    seen, out = set(), []
    for h in hits:
        k = (h["line"], h["kind"], h["detail"])
        if k not in seen:
            seen.add(k)
            out.append(h)
    return out


def key_of(h, n=1):
    """file::func::kind::detail, plus #n for the n-th identical flagged hit in the same function (n >= 2), so a second
    signal.SIGHUP added later next to an allowlisted one is flagged, not silently covered by the first one's entry."""
    base = "%s::%s::%s::%s" % (h["file"], h["func"], h["kind"], h["detail"])
    return base if n <= 1 else "%s#%d" % (base, n)


def allowlist_path(root=REPO):
    """The allowlist of the tree being audited: <root>/scripts/lpc_posix_allowlist.json."""
    return ALLOWLIST if os.path.abspath(root) == os.path.abspath(REPO) else \
        os.path.join(root, "scripts", "lpc_posix_allowlist.json")


def load_allowlist(path=ALLOWLIST):
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return {e["key"]: e for e in d.get("entries", [])}


def audit(root=REPO, depth=None, allowlist=None):
    depth = DEPTH if depth is None else depth
    allow = load_allowlist(allowlist_path(root)) if allowlist is None else allowlist
    hits = []
    files = scope(root, depth)
    for rel in files:
        hits.extend(scan_file(root, rel))
    seen = {}
    for h in hits:     # scan_file keeps source order: #n counts the flagged ones in line order (guarded ones do not shift it)
        base = key_of(h)
        if h["status"] == "flagged":
            seen[base] = seen.get(base, 0) + 1
        h["key"] = key_of(h, seen.get(base, 1) if h["status"] == "flagged" else 1)
        if h["status"] == "flagged" and h["key"] in allow:
            h["status"] = "allowlisted"
            h["allow_owner"] = allow[h["key"]].get("owner")
    keys = {h["key"] for h in hits if h["status"] == "allowlisted"}
    # an entry for a file this tree does not have yet (an owner's milestone not merged here) is pending, not stale
    inscope = set(files)
    stale = sorted(k for k in allow if k not in keys and k.split("::", 1)[0] in inscope)
    pending = sorted(k for k in allow if k.split("::", 1)[0] not in inscope)
    return {"files": files, "hits": hits, "failing": [h for h in hits if h["status"] == "flagged"], "stale_allowlist": stale,
            "pending_allowlist": pending}


def by_owner(hits, statuses=("flagged", "allowlisted")):
    out = {}
    for h in hits:
        if h["status"] in statuses:
            out.setdefault(h["owner"], []).append(h)
    return dict(sorted(out.items()))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all", action="store_true", help="also list guarded hits and notes")
    ap.add_argument("--depth", type=int, default=DEPTH, help="import levels out from lp/lpc (default %d)" % DEPTH)
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--write-allowlist", action="store_true",
                    help="write owned flagged hits into <root>/scripts/lpc_posix_allowlist.json (unowned ones are never "
                         "allowlisted); a new entry needs --why")
    ap.add_argument("--why", default="", help="with --write-allowlist: why the new entries are safe or who fixes them")
    a = ap.parse_args(argv)
    r = audit(a.root, a.depth)
    if a.write_allowlist:
        path = allowlist_path(a.root)
        old = load_allowlist(path)
        entries = [e for k, e in old.items() if k in r["pending_allowlist"]]    # other milestones' entries stay
        new = []
        for h in r["hits"]:
            if h["status"] in ("flagged", "allowlisted") and h["owner"] != "unowned":
                prev = old.get(h["key"], {})
                if not prev.get("why"):
                    new.append(h)
                entries.append({"key": h["key"], "owner": h["owner"], "kind": h["kind"],
                                "why": prev.get("why") or a.why.strip()})
        if new and not a.why.strip():
            for h in new:
                print("  needs a why: %s:%d %s [%s] owner %s" % (h["file"], h["line"], h["detail"], h["func"], h["owner"]),
                      file=sys.stderr)
            print("--write-allowlist: %d new entr%s need --why \"<why this is safe / who fixes it>\"; nothing written"
                  % (len(new), "y" if len(new) == 1 else "ies"), file=sys.stderr)
            return 2
        entries = list({e["key"]: e for e in entries}.values())
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"about": "POSIX-only hits under lp/lpc owned by milestone helpers: flagged to the owner, not fixed here. "
                                "scripts/lpc_posix_audit.py; tests/test_lpc_posix_audit.py fails on flagged hits not listed here.",
                       "entries": sorted(entries, key=lambda e: e["key"])}, f, indent=1)
            f.write("\n")
        r = audit(a.root, a.depth)
    if a.json:
        show = r["hits"] if a.all else [h for h in r["hits"] if h["status"] in ("flagged", "allowlisted")]
        print(json.dumps({"files": len(r["files"]), "hits": show, "failing": len(r["failing"]),
                          "stale_allowlist": r["stale_allowlist"], "pending_allowlist": r["pending_allowlist"],
                          "counts": {s: sum(1 for h in r["hits"] if h["status"] == s)
                                     for s in ("flagged", "allowlisted", "guarded", "pragma", "note")}}, indent=1))
    else:
        for owner, hs in by_owner(r["hits"], ("flagged", "allowlisted", "guarded", "pragma", "note") if a.all
                                  else ("flagged", "allowlisted")).items():
            print("== %s (%d)" % (owner, len(hs)))
            for h in hs:
                print("  %-11s %-14s %s:%d %s  [%s]" % (h["status"], h["kind"], h["file"], h["line"], h["detail"], h["func"]))
        c = {s: sum(1 for h in r["hits"] if h["status"] == s) for s in ("flagged", "allowlisted", "guarded", "pragma", "note")}
        print("%d files; %s" % (len(r["files"]), ", ".join("%s %d" % kv for kv in c.items())))
        if r["stale_allowlist"]:
            print("stale allowlist entries (fixed? drop them): %d" % len(r["stale_allowlist"]))
        if r["pending_allowlist"]:
            print("allowlist entries for files not in this tree yet: %d" % len(r["pending_allowlist"]))
    return 1 if r["failing"] else 0


if __name__ == "__main__":
    sys.exit(main())
