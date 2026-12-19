"""lp ssh: a shell on your LogicPacks machine over the fast route.

    lp ssh                       your last machine (a new key gets the welcome and a first machine)
    lp ssh work                  the machine named work
    lp ssh work ls -la           run a command there
    lp ssh ls | new python | snapshot before-upgrade      the front door's own commands
    lp ssh -- htop               any other command in your last machine
    lp ssh --config              add Host entries to ~/.ssh/config: then `ssh work.lp`, scp, rsync, VS Code Remote-SSH
    lp ssh --direct ...          skip the fast route (plain ssh to port 2200)

It runs the system `ssh`; the only difference from `ssh -p 2200 m.logicpacks.io` is a ProxyCommand (lp/sshws.py) that
carries the same ssh bytes inside a WebSocket to the closest edge instead of straight to the ssh port. Same host key,
same account (your ssh key), end to end encrypted by ssh. When the fast endpoint cannot be reached the helper uses the
direct route and says so in one line.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys

from . import __version__, sshws

HOST, PORT = sshws.SSH_HOST, sshws.SSH_PORT
BROWSER = "https://logicpacks.io/m"
# first words that are commands of the front door itself, not machine names
FRONT = ("new", "ls", "credits", "images", "whoami", "help", "snapshot", "snapshots", "restore", "archive", "stop", "start",
         "rm", "size", "ports", "keys", "web", "setup", "jupyter", "code")
BEGIN = "# >>> LogicPacks machines (made by `lp ssh --config`; edit outside these lines) >>>"
END = "# <<< LogicPacks machines <<<"


def _home():
    return os.path.expanduser(os.environ.get("LP_HOME") or "~/.logicpacks")


def _ssh_dir():
    return os.path.join(os.path.expanduser("~"), ".ssh")


def helper_path():
    """sshws.py as a real file that ssh can start: the module itself, or a copy when lp runs from the zipapp."""
    src = os.path.abspath(sshws.__file__)
    if os.path.isfile(src) and (os.sep + "cache" + os.sep + "lp-") not in src:
        return src   # a source checkout or pip install (the zipapp's unpacked copy is removed after a week unused: copy it)
    import pkgutil
    data = pkgutil.get_data("lp", "sshws.py")
    d = os.path.join(_home(), "ssh")
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "lpws-lp%s.py" % __version__)
    try:
        if open(dst, "rb").read() == data:
            return dst
    except OSError:
        pass
    tmp = dst + ".%d.tmp" % os.getpid()
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dst)
    return dst


def _q(s):
    if os.name == "nt":
        return '"%s"' % s
    import shlex
    return shlex.quote(s)


def proxy_command(route="auto"):
    """The ProxyCommand for this run: this python + the helper file (starts in a few ms, no CLI import)."""
    return "%s %s%s" % (_q(sys.executable), _q(helper_path()), "" if route == "auto" else " " + route)


def stable_proxy_command():
    """The ProxyCommand written to ~/.ssh/config: `lp ssh --proxy` through the installed launcher when there is one
    (it survives updates), else this python + the helper file."""
    names = ("lp.cmd", "lp.exe", "lp") if os.name == "nt" else ("lp",)
    for n in names:
        p = os.path.join(_home(), "bin", n)
        if os.path.isfile(p):
            return "%s ssh --proxy" % _q(p)
    return proxy_command()


def ensure_key():
    """The ssh key that is the account. Returns extra ssh args (an -i for a key outside ~/.ssh), never replaces a key."""
    sd = _ssh_dir()
    have = [os.path.join(sd, n) for n in ("id_rsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519", "id_ed25519_sk")   # ssh's own order
            if os.path.isfile(os.path.join(sd, n))]
    if have:
        try:   # ssh looks in the account's home directory: when $HOME points elsewhere (containers, su, CI) name the keys
            import pwd
            if os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir) != os.path.realpath(os.path.expanduser("~")):
                return [x for k in have for x in ("-i", k)]
        except (ImportError, KeyError):
            pass
        return []
    own = os.path.join(_home(), "machines", "id_ed25519")   # made earlier by `logicpacks machine up`
    if os.path.isfile(own):
        return ["-i", own]
    try:
        if subprocess.run(["ssh-add", "-l"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0:
            return []                                        # keys live in an agent
    except (OSError, subprocess.SubprocessError):
        pass
    if not shutil.which("ssh-keygen"):
        return []
    os.makedirs(sd, mode=0o700, exist_ok=True)
    p = os.path.join(sd, "id_ed25519")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", p], check=True, stdin=subprocess.DEVNULL)
    sys.stderr.write("Made an ssh key for you: %s\n" % p)
    return []


def ssh_argv(machine=None, cmd=(), route="auto", batch=False):
    argv = ["ssh", "-p", str(PORT)] + ensure_key()
    if route != "direct":
        argv += ["-o", "ProxyCommand=" + proxy_command(route)]
    argv += ["-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=30"]
    if batch:
        argv += ["-o", "BatchMode=yes"]
    argv.append(("%s@%s" % (machine, HOST)) if machine else HOST)
    return argv + list(cmd)


def split_target(words):
    """[machine] [command...]: a first word that is a front door command is not a machine."""
    words = list(words)
    if words and words[0] == "--":
        words = words[1:]
        return None, words            # after --: a command in your last machine
    if not words or words[0] in FRONT:
        return None, words
    return words[0], words[1:]


def machines(route="auto"):
    """Names of the account's machines (the front door's `ls`), or None when it could not be asked."""
    try:
        p = subprocess.run(ssh_argv(None, ["ls"], route, batch=True), capture_output=True, text=True, timeout=40,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return parse_ls(p.stdout)


def parse_ls(text):
    names = []
    for ln in text.splitlines():
        m = re.match(r"^([a-z0-9][a-z0-9-]{0,40})\s+\S+\s+\S+\s+\S+\s+ssh ", ln)
        if m:
            names.append(m.group(1))
    return names


def config_block(names, proxy):
    lines = [BEGIN,
             "Host lp *.lp",
             "  HostName %s" % HOST,
             "  Port %d" % PORT,
             "  ProxyCommand %s" % proxy,
             "  ServerAliveInterval 30",
             "  StrictHostKeyChecking accept-new"]
    for n in names:
        lines += ["Host %s.lp" % n, "  User %s" % n]
    return "\n".join(lines + [END]) + "\n"


def merge_config(old, block):
    """The user's config with our block replaced (or put first: ssh takes the first value it finds for a host)."""
    if BEGIN in old and END in old:
        a, b = old.index(BEGIN), old.index(END) + len(END)
        rest = old[b:]
        return old[:a] + block + (rest[1:] if rest.startswith("\n") else rest)
    return block + ("\n" + old if old.strip() else "")


def cmd_config(a):
    sd = _ssh_dir()
    path = os.path.join(sd, "config")
    try:
        old = open(path).read()
    except OSError:
        old = ""
    if a.remove:
        if BEGIN in old and END in old:
            new = merge_config(old, "")
            with open(path, "w") as f:
                f.write(new.lstrip("\n"))
            print("Removed the LogicPacks entries from %s" % path)
        else:
            print("No LogicPacks entries in %s" % path)
        return 0
    names = machines("direct" if a.direct else "auto")
    block = config_block(names or [], stable_proxy_command())
    os.makedirs(sd, mode=0o700, exist_ok=True)
    if old and BEGIN not in old and not os.path.exists(path + ".lp-bak"):
        shutil.copy2(path, path + ".lp-bak")
    tmp = path + ".lp-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(merge_config(old, block))
    os.replace(tmp, path)
    print("Added to %s:" % path)
    print("  ssh lp                 your last workspace")
    for n in (names or [])[:8]:
        print("  ssh %-18s also scp, rsync, VS Code / Cursor Remote-SSH host %s.lp" % (n + ".lp", n))
    if names is None:
        print("Could not list your workspaces yet (no account on this key, or offline). Run `lp ssh` once, then `lp ssh --config` again.")
    elif not names:
        print("No workspaces yet: `lp ssh new`, then `lp ssh --config` again to add its name.")
    else:
        print("Made a new workspace later? Run `lp ssh --config` again.")
    return 0


def build_parser(prog="lp ssh"):
    p = argparse.ArgumentParser(prog=prog, description="A shell on your LogicPacks workspace over the fast route "
                                "(your own ssh, carried to the closest edge). No ssh on this computer? Open %s" % BROWSER,
                                epilog="examples: lp ssh | lp ssh work | lp ssh work ls -la | lp ssh new python | lp ssh ls | lp ssh --config")
    p.add_argument("--config", action="store_true", help="add Host entries to ~/.ssh/config (ssh <workspace>.lp, scp, VS Code Remote-SSH)")
    p.add_argument("--remove", action="store_true", help="with --config: take the entries out again")
    p.add_argument("--direct", action="store_true", help="plain ssh to port %d, no fast route" % PORT)
    p.add_argument("--print", dest="show", action="store_true", help="print the ssh command instead of running it")
    p.add_argument("--proxy", action="store_true", help=argparse.SUPPRESS)   # the ProxyCommand itself (ssh runs it)
    p.add_argument("words", nargs=argparse.REMAINDER, metavar="[machine] [command...]")
    return p


def main(argv):
    if argv and argv[0] == "--proxy":       # before argparse: ssh starts this once per connection
        return sshws.proxy(argv[1] if len(argv) > 1 else None)
    a = build_parser().parse_args(argv)
    if a.config:
        return cmd_config(a)
    if not shutil.which("ssh"):
        sys.stderr.write("lp: ssh is not on this computer. Open %s in a browser instead (no ssh needed)%s.\n" % (
            BROWSER, "; or add it: Settings > Apps > Optional features > OpenSSH Client" if os.name == "nt" else ""))
        return 1
    machine, cmd = split_target(a.words)
    argv = ssh_argv(machine, cmd, "direct" if a.direct else "auto")
    if a.show:
        print(" ".join(_q(x) if re.search(r"[^A-Za-z0-9_@%+=:,./-]", x) else x for x in argv))
        return 0
    if os.name == "nt":
        return subprocess.call(argv)
    sys.stdout.flush()
    os.execvp(argv[0], argv)


def cmd_ssh(a):   # through the main parser (lp/cli.py sends `lp ssh ...` to main() before it gets here)
    return main(list(getattr(a, "words", None) or []))
