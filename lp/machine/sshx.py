"""SSH plumbing for lp machines: one lp-owned keypair, jump hosts, heartbeat on every call,
and the keyd tunnel that gives a machine a space's keys without the values ever leaving this computer."""
import os
import re
import shlex
import subprocess
import sys

from .. import util
from ..util import LpError
from . import store

HB = "mkdir -p /run/lp/jobs && touch /run/lp/heartbeat"


def keypair():
    """The lp machine SSH key (generated once, never leaves this computer except the .pub)."""
    k = os.path.join(store.mdir(), "id_ed25519")
    if not os.path.exists(k):
        subprocess.check_call(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "lp-machine", "-f", k])
    with open(k + ".pub") as f:
        return k, f.read().strip()


def base_opts(rec_ssh=None):
    key, _ = keypair()
    kh = os.path.join(store.mdir(), "known_hosts")
    cm = os.path.join(store.mdir("cm"), "%C")
    o = ["-i", key, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + kh,
         "-o", "LogLevel=ERROR", "-o", "ServerAliveInterval=30", "-o", "ConnectTimeout=20",
         "-o", "ControlMaster=auto", "-o", "ControlPath=" + cm, "-o", "ControlPersist=120"]
    return o


def own_opts(s):
    """ssh options for the user's OWN machines (lp machine add NAME --ssh): their normal ssh config, keys and agent,
    known_hosts accept-new; only an explicit --key is forced."""
    cm = os.path.join(store.mdir("cm"), "%C")
    o = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR", "-o", "ServerAliveInterval=30",
         "-o", "ConnectTimeout=20", "-o", "ControlMaster=auto", "-o", "ControlPath=" + cm, "-o", "ControlPersist=120"]
    if s.get("key"):
        o += ["-i", os.path.expanduser(s["key"]), "-o", "IdentitiesOnly=yes"]
    if s.get("jump"):
        o += ["-J", s["jump"]]
    if s.get("port"):
        o += ["-p", str(s["port"])]
    return o + ["%s@%s" % (s["user"], s["host"]) if s.get("user") else s["host"]]


def target(s):
    """ssh argv (without the remote command) for a record's ssh dict:
    {"host":..., "port":22, "user":"root", "jump":"root@node" or None, "jump_key": path or None, "own": bool}"""
    if s.get("own"):
        return own_opts(s)
    o = base_opts()
    if s.get("jump"):
        # the jump host (Proxmox node) uses the operator's normal ssh config/keys; the machine uses the lp key
        jk = s.get("jump_key")
        pc = "ssh -W %h:%p -o BatchMode=yes -o ConnectTimeout=20 " + (("-i %s -o IdentitiesOnly=yes " % shlex.quote(jk)) if jk else "") \
             + shlex.quote(s["jump"])
        o += ["-o", "ProxyCommand=" + pc]
    if s.get("port"):
        o += ["-p", str(s["port"])]
    return o + ["%s@%s" % (s.get("user", "root"), s["host"])]


def failed(what, code, err):
    """The error of a copy or command over ssh. 255 is ssh's own code: it lost the machine. When it dies in the middle of a
    transfer ssh says nothing, so say it here; when ssh did say something (cannot connect, key refused) show that."""
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    err = (err or "").strip()
    if code == 255 and (not err or re.search(r"closed by remote host|Broken pipe|Connection reset|not responding", err)):
        return LpError("%s: %s" % (what, util.CUT))
    return LpError("%s failed (%d): %s" % (what, code, err[-2000:]))


def run(s, cmd, check=True, capture=True, timeout=None, input=None, tty=False, extra=None, heartbeat=True, text=True):
    remote = (HB + "; " if heartbeat else "") + cmd
    argv = ["ssh"] + (["-tt"] if tty else ["-T"]) + (extra or []) + target(s) + [remote]
    if isinstance(input, bytes):
        text = False
    if capture:
        p = subprocess.run(argv, capture_output=True, text=text, timeout=timeout, input=input)
        if check and p.returncode != 0:
            raise failed("remote command %s" % cmd[:200], p.returncode, p.stderr)
        return p
    return subprocess.run(argv, timeout=timeout, input=input, text=text if input is not None else None)


def ok(s, timeout=25):
    try:
        p = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes"] + target(s) + ["true"], capture_output=True, timeout=timeout)
        return p.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def scp(s, src, dst, recursive=True):
    """src/dst: local path or ':remote/path'."""
    o = base_opts()
    if s.get("jump"):
        jk = s.get("jump_key")
        pc = "ssh -W %h:%p -o BatchMode=yes " + (("-i %s -o IdentitiesOnly=yes " % shlex.quote(jk)) if jk else "") + shlex.quote(s["jump"])
        o += ["-o", "ProxyCommand=" + pc]
    if s.get("port"):
        o += ["-P", str(s["port"])]
    pre = "%s@%s:" % (s.get("user", "root"), s["host"])
    fix = lambda p: pre + p[1:] if p.startswith(":") else p
    argv = ["scp", "-q"] + (["-r"] if recursive else []) + o + [fix(src), fix(dst)]
    r = subprocess.run(argv)
    if r.returncode != 0:   # scp has printed its own reason
        raise LpError("copy failed: %s -> %s" % (src, dst))
    run(s, "true")  # heartbeat


def push_text(s, path, text, mode="0644"):
    d = os.path.dirname(path) or "/"
    run(s, "mkdir -p %s && cat > %s.lptmp && chmod %s %s.lptmp && mv %s.lptmp %s"
        % (shlex.quote(d), shlex.quote(path), mode, shlex.quote(path), shlex.quote(path), shlex.quote(path)), input=text)


def wrap_tracked(cmd, env=None, cwd=None):
    """Remote shell snippet: register as an lp job (keeps the guard from reaping), export env, run cmd."""
    exports = "".join("export %s=%s; " % (k, shlex.quote(v)) for k, v in (env or {}).items())
    cd = "cd %s && " % shlex.quote(cwd) if cwd else ""
    return ("echo $$ > /run/lp/jobs/exec-$$.pid; trap 'rm -f /run/lp/jobs/exec-$$.pid' EXIT; "
            "( while sleep 60; do touch /run/lp/heartbeat; done ) & HBP=$!; "
            "%s%sbash -lc %s; rc=$?; kill $HBP 2>/dev/null; exit $rc" % (exports, cd, shlex.quote(cmd)))


def key_session(names):
    """Open a keyd session for these key NAMES. Returns (env for the remote side, ssh extra args, close fn).
    The remote gets only lp_sealed_* placeholders and a proxy URL reachable through `ssh -R`; keyd on this
    computer swaps in the real values on the way out."""
    from .. import ca, keyd, runner
    info = keyd.ensure_running()
    phs = runner._available(names)
    missing = [n for n in names if n not in phs]
    if missing:
        raise LpError("keys not in your vault or grants: %s (lp key add NAME)" % ", ".join(missing))
    sess = keyd.control("/_lp/session", {"keys": sorted(phs)})["session"]
    import random
    rport = random.randint(41000, 48999)
    proxy = "http://lp:%s@127.0.0.1:%d" % (sess, rport)
    env = dict(phs)
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        env[k] = proxy
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1"
    env["LP_CA_PEM"] = "/run/lp/lp-ca.pem"
    for k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO"):
        env[k] = "/run/lp/ca-bundle.pem"
    env["NODE_EXTRA_CA_CERTS"] = "/run/lp/lp-ca.pem"
    env["NODE_USE_ENV_PROXY"] = "1"
    with open(ca.ca_pem_path()) as f:
        ca_pem = f.read()
    extra = ["-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes", "-R", "127.0.0.1:%d:127.0.0.1:%d" % (rport, info["proxy_port"])]

    def close():
        try:
            keyd.control("/_lp/session", {"session": sess}, method="DELETE")
        except Exception:
            pass
    return env, extra, ca_pem, close


def install_ca(s, ca_pem):
    push_text(s, "/run/lp/lp-ca.pem", ca_pem)
    run(s, "for b in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt; do [ -f $b ] && cat $b; done "
           "> /run/lp/ca-bundle.pem; cat /run/lp/lp-ca.pem >> /run/lp/ca-bundle.pem")
