"""The user's ssh key for rented GPUs and the ssh command lines that use it.

The key lives in ~/.logicpacks/ssh/id_ed25519 (made once with ssh-keygen; only the .pub ever leaves this computer).
ssh never reads the user's own config or keys here (-F none, IdentitiesOnly): a rented box gets exactly this key.
Each rental has its own known_hosts file, so the host key the first connection learns is checked on every later one.
"""
import os
import shutil
import subprocess
import sys

from .. import util
from ..util import LpError

IS_WIN = sys.platform.startswith("win")


def ssh_dir():
    d = os.path.join(util.home(), "ssh")
    os.makedirs(d, exist_ok=True)
    if not IS_WIN:
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def _win_openssh(name):
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    p = os.path.join(root, "System32", "OpenSSH", name + ".exe")
    return p if os.path.exists(p) else None


def ssh_cmd():
    """[ssh]: LPC_SSH (tests: a path, or a JSON list such as [python, fake_ssh.py]), else the one on PATH, else Windows'
    built-in OpenSSH client."""
    env = os.environ.get("LPC_SSH")
    if env and env.startswith("["):
        import json
        return list(json.loads(env))
    b = env or shutil.which("ssh") or (IS_WIN and _win_openssh("ssh"))
    if not b:
        raise LpError("no ssh client found. macOS/Linux: install OpenSSH (it is usually there). Windows: Settings > Apps > "
                      "Optional features > OpenSSH Client.", code=5)
    return [b]


def keygen_bin():
    b = os.environ.get("LPC_SSH_KEYGEN") or shutil.which("ssh-keygen") or (IS_WIN and _win_openssh("ssh-keygen"))
    if not b:
        raise LpError("no ssh-keygen found (it comes with the OpenSSH client)", code=5)
    return b


def ensure_key():
    """(private key path, public key line). Made once if missing."""
    k = os.path.join(ssh_dir(), "id_ed25519")
    if not os.path.exists(k) or not os.path.exists(k + ".pub"):
        for p in (k, k + ".pub"):
            if os.path.exists(p):      # half a pair (an interrupted run): make a new pair, keep nothing old
                os.replace(p, p + ".old")
        subprocess.run([keygen_bin(), "-q", "-t", "ed25519", "-N", "", "-C", "logicpacks-gpu", "-f", k],
                       check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        sys.stderr.write("lpc: made your GPU ssh key: %s\n" % k)
    with open(k + ".pub", encoding="utf-8") as f:
        return k, f.read().strip()


def known_hosts(rid):
    return os.path.join(ssh_dir(), "known_hosts.%s" % rid)


def forget_host(rid):
    p = known_hosts(rid)
    for q in (p, p + ".old"):
        try:
            os.remove(q)
        except OSError:
            pass


def opts(conn, rid, batch=False):
    """ssh options (no command) for a rental's connection {"host", "port", "user"}."""
    key, _ = ensure_key()
    o = ["-F", "none", "-i", key, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
         "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + known_hosts(rid),
         "-o", "LogLevel=ERROR", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4", "-o", "ConnectTimeout=15"]
    if batch:
        o += ["-o", "BatchMode=yes"]
    if conn.get("port"):
        o += ["-p", str(int(conn["port"]))]
    return o + ["%s@%s" % (conn.get("user") or "root", conn["host"])]


# the interactive shell registers itself as an lp job while it is open (so lp-guard's "no lp heartbeat" rule waits),
# and the guard's activity rule (cpu, gpu, network, typing) decides when the box is idle
SESSION_CMD = ("mkdir -p /run/lp/jobs 2>/dev/null; touch /run/lp/heartbeat 2>/dev/null; echo $$ > /run/lp/jobs/lpc-ssh-$$.pid 2>/dev/null; "
               "touch ~/.no_auto_tmux 2>/dev/null; cd ~ 2>/dev/null; "      # Vast: no auto tmux, so exit ends the session
               # an interactive shell prints its prompt on stderr: never redirect it; a failed exec would end sh -c, so test first
               "if command -v bash >/dev/null 2>&1; then exec bash -l; else exec sh -l; fi")


def interactive_argv(conn, rid):
    return ssh_cmd() + ["-t"] + opts(conn, rid) + [SESSION_CMD]


def run(conn, rid, cmd, timeout=60):
    """run one command on the box (no tty). Returns CompletedProcess with text output."""
    return subprocess.run(ssh_cmd() + ["-T"] + opts(conn, rid, batch=True) + [cmd], capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def reachable(conn, rid, timeout=25):
    try:
        return run(conn, rid, "true", timeout=timeout).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False
