"""Your LogicPacks workspaces from Python (the same as `lp workspace` and `lp ssh`).

    lpc.workspace.ls()                          # workspaces, state, credits
    r = lpc.workspace.exec("python -V")         # r.stdout, r.stderr, r.code
    lpc.workspace.cp("data.csv", "work:~/")     # copy up;  cp("work:~/out.txt", ".") copies down
    lpc.workspace.shell()                       # a terminal: a small terminal widget in Jupyter, or the `lp ssh` command
    lpc.workspace.start("work"); lpc.workspace.stop("work"); lpc.workspace.snapshot("before-upgrade")

exec, cp and shell use your own ssh key (the account's key on the workspace), over the same fast route as `lp ssh`.
"""
import shlex
import subprocess

from ._base import Error, Info, Table, lp_call, mocked, notebook

__all__ = ["ls", "info", "exec", "cp", "shell", "start", "stop", "snapshot", "snapshots", "ssh_command"]


def _h():
    from lp.machine import hosted
    return hosted


def _m():
    from . import _mock
    return _mock


class Workspaces(Table):
    columns = ["name", "image", "size", "state"]


def ls():
    """Your workspaces (name, image, size, state, snapshots) with .credits."""
    if mocked():
        return _m().ws_ls()
    d = lp_call(_h().call, "GET", "", None, True, 60)
    t = Workspaces(Info(name=m["name"], image=m.get("image"), size=m.get("size"), state=m.get("state"),
                        snapshots=[s["name"] for s in m.get("snapshots") or [] if s.get("kind") == "named"]) for m in d.get("machines") or [])
    t.credits = d.get("credits")
    return t


def _name(name):
    if name:
        return name
    if mocked():
        return "work"
    ms = ls()
    if not ms:
        raise Error("no workspace yet: start one at https://logicpacks.io/m or with `lp workspace up`")
    return ms[-1]["name"]


def info(name=None):
    """Connection info for one workspace: ssh command, ports, state (no secrets)."""
    if mocked():
        return Info(name=_name(name), state="running", ssh="lp ssh %s" % _name(name))
    return Info(lp_call(_h().call, "GET", "/" + _name(name), None, True, 60)["machine"])


class Result:
    """What a command printed and how it ended: .stdout, .stderr, .code (0 = fine). str(result) is the stdout."""

    def __init__(self, stdout, stderr, code):
        self.stdout, self.stderr, self.code = stdout, stderr, code

    @property
    def ok(self):
        return self.code == 0

    def __str__(self):
        return self.stdout

    def __repr__(self):
        return "<exit %d>\n%s%s" % (self.code, self.stdout, ("\n[stderr]\n" + self.stderr) if self.stderr.strip() else "")

    def check(self):
        if self.code:
            raise Error("the command ended with %d: %s" % (self.code, (self.stderr or self.stdout).strip()[-500:]))
        return self


def ssh_command(name=None, cmd=()):
    """The ssh argv `lp ssh` uses for this workspace (fast route, your own key)."""
    from lp import sshcmd
    return sshcmd.ssh_argv(name, list(cmd), batch=True)


def exec(cmd, name=None, timeout=600, input=None):
    """Run a shell command on a workspace. Returns a Result with stdout, stderr and the exit code (nothing is printed)."""
    if mocked():
        return _m().ws_exec(cmd)
    argv = ssh_command(_name(name), [cmd if isinstance(cmd, str) else " ".join(shlex.quote(str(x)) for x in cmd)])
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=input,
                           stdin=None if input is not None else subprocess.DEVNULL)
    except FileNotFoundError:
        raise Error("ssh is not installed on this computer; open https://logicpacks.io/m for a browser terminal") from None
    except subprocess.TimeoutExpired:
        raise Error("the command did not end within %d s" % timeout) from None
    if p.returncode == 255 and "Permission denied" in p.stderr:
        raise Error("the workspace did not accept this computer's ssh key: add it once with `lp ssh` (it signs the key in)")
    return Result(p.stdout, p.stderr, p.returncode)


def cp(src, dst, name=None):
    """Copy files to or from a workspace. A side written "<workspace>:<path>" (or ":<path>" for your latest one) is on the workspace.
    Folders are copied whole."""
    if mocked():
        return _m().ws_cp(src, dst)

    def remote(x):
        if ":" in x and not x[1:3] == ":\\":
            w, _, path = x.partition(":")
            return "%s@%s:%s" % (w or _name(name), _host(), path or "~")
        return x
    from lp import sshcmd
    argv = ["scp", "-r", "-P", str(sshcmd.PORT)] + sshcmd.ensure_key() + ["-o", "ProxyCommand=" + sshcmd.proxy_command("auto"),
                                                                       "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
                                                                       remote(src), remote(dst)]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)
    if p.returncode:
        raise Error("copy failed: %s" % p.stderr.strip()[-400:])
    return Info(copied=src, to=dst)


def _host():
    from lp import sshcmd
    return sshcmd.HOST


def shell(name=None):
    """An interactive terminal on a workspace. In Jupyter: a small terminal widget (a command line and its output, each command
    run with exec). Elsewhere: prints the `lp ssh` command to run in a terminal (and returns it)."""
    n = _name(name)
    cmd = "lp ssh %s" % n
    if not notebook():
        print("Run this in a terminal: %s   (or open https://logicpacks.io/m)" % cmd)
        return cmd
    try:
        import ipywidgets as W
        from IPython.display import display
    except ImportError:
        print("Install ipywidgets for the terminal widget. Or run in a terminal: %s" % cmd)
        return cmd
    out = W.Output(layout={"border": "1px solid #ccc", "max_height": "320px", "overflow": "auto"})
    box = W.Text(placeholder="command on %s (Enter runs it)" % n, layout={"width": "100%"})
    cwd = {"dir": "~"}

    def go(_):
        c = box.value.strip()
        box.value = ""
        if not c:
            return
        r = exec("cd %s 2>/dev/null; %s; echo; echo __LPCWD__$(pwd)" % (cwd["dir"], c), name=n)
        text = r.stdout
        if "__LPCWD__" in text:
            text, _, d = text.rpartition("__LPCWD__")
            cwd["dir"] = shlex.quote(d.strip())
        with out:
            print("$ %s\n%s%s" % (c, text.rstrip() + "\n" if text.strip() else "", r.stderr))
    box.on_submit(go)
    display(W.VBox([W.HTML("<b>%s</b> &nbsp; <code>%s</code> in a terminal gives a full shell" % (n, cmd)), out, box]))
    return cmd


def _act(act, name):
    if mocked():
        return Info(name=_name(name), state={"stop": "stopped", "start": "running"}.get(act, act))
    return Info(lp_call(_h().call, "POST", "/%s/%s" % (_name(name), act), {}, True, 600)["machine"])


def start(name=None):
    """Start a stopped workspace."""
    return _act("start", name)


def stop(name=None):
    """Stop a workspace (no credits while stopped; files stay)."""
    return _act("stop", name)


def snapshot(label=None, name=None):
    """Save a snapshot of a workspace (instant; it stays on the workspace)."""
    if mocked():
        return Info(name=label or "snap-1", machine=_name(name))
    return Info(lp_call(_h().call, "POST", "/%s/snapshot" % _name(name), {"name": label}, True, 600)["snapshot"])


def snapshots():
    if mocked():
        return Table()
    return Table(Info(s) for s in lp_call(_h().call, "GET", "/snapshots", None, True, 60).get("snapshots") or [])
