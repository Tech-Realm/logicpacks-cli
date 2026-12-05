"""`logicpacks uninstall`: remove everything lp installed, and say exactly what.

Removed: the lp program (~/.logicpacks/bin, its uv/python shims), the keyd login service if it was ever installed, a running
keyd/key host, the PATH line lp.sh added to shell rc files, lp's MCP entries in Claude Code / Codex / OpenCode / Cursor /
Gemini configs, personal skills lp installed into agent folders (only ones marked .lp-managed), and caches/logs.
Kept unless --purge: your vault (keys), identity, ledgers (notes), spaces, machines and run history in ~/.logicpacks.
A pip/pipx/uv install of the package is removed with that tool (printed at the end).
"""
import json
import os
import re
import shutil
import subprocess
import sys

from . import util
from .util import LpError

PROGRAM = ["bin", "shim-bin", "pyshim", "uv", "ca", "keyd.json", "keyd.log", "keyd.out", "run-prefs.txt", "host.json",
           "skill-suggestions.json", "mcp.log"]
DATA = ["vault.bin", "keys.json", "identity.bin", "config.json", "ledgers", "spaces", "machines", "machine-data", "runs", "remote.json"]
RC = ["~/.zshrc", "~/.bashrc", "~/.bash_profile", "~/.profile"]
MCP_FILES = {"codex": "~/.codex/config.toml", "opencode": "~/.config/opencode/opencode.json", "cursor": "~/.cursor/mcp.json",
             "gemini": "~/.gemini/settings.json"}


def plan(purge):
    home = util.home()
    out = []
    for n in PROGRAM + (DATA if purge else []):
        p = os.path.join(home, n)
        if os.path.exists(p):
            out.append(("delete", p))
    if purge:
        for n in os.listdir(home) if os.path.isdir(home) else []:
            p = os.path.join(home, n)
            if ("delete", p) not in out:
                out.append(("delete", p))
    for rc in RC:
        p = os.path.expanduser(rc)
        if os.path.isfile(p) and ".logicpacks/bin" in open(p, encoding="utf-8", errors="replace").read():
            out.append(("rc", p))
    for c, f in MCP_FILES.items():
        p = os.path.expanduser(f)
        if os.path.isfile(p) and "logicpacks" in open(p, encoding="utf-8", errors="replace").read():
            out.append(("mcp", p))
    if util.IS_WIN and _win_path_entries():
        out.append(("winpath", "%s (user PATH)" % os.path.join(home, "bin")))
    if util.IS_WIN and purge and (util.config().get("master_backend") or "wincred") == "wincred":
        out.append(("wincred", "the vault master key in Windows Credential Manager"))
    if shutil.which("claude"):
        out.append(("claude-mcp", "claude mcp remove --scope user logicpacks"))
    for d in (os.path.expanduser(x) for x in ("~/.claude/skills", "~/.codex/skills", "~/.config/opencode/skill", "~/.agents/skills")):
        if os.path.isdir(d):
            for n in os.listdir(d):
                if os.path.isfile(os.path.join(d, n, ".lp-managed")):
                    out.append(("delete", os.path.join(d, n)))
    return out


def _win_path_entries():
    """Entries of the user PATH (HKCU\\Environment) that point at this home's bin, as lp.ps1 added it."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            val, _ = winreg.QueryValueEx(k, "Path")
    except OSError:
        return []
    want = os.path.normcase(os.path.normpath(os.path.join(util.home(), "bin")))
    return [x for x in val.split(";") if x and os.path.normcase(os.path.normpath(os.path.expandvars(x))) == want]


def _strip_win_path():
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
        val, typ = winreg.QueryValueEx(k, "Path")
        drop = set(_win_path_entries())
        winreg.SetValueEx(k, "Path", 0, typ, ";".join(x for x in val.split(";") if x not in drop))
    try:   # tell Explorer so new terminals see it without a sign-out
        import ctypes
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 2000, None)
    except Exception:
        pass


def _strip_rc(p):
    lines = open(p, encoding="utf-8", errors="replace").read().split("\n")
    keep = [ln for ln in lines if not (".logicpacks/bin" in ln and ("LogicPacks" in ln or ln.strip().startswith("export PATH")))]
    shutil.copy2(p, p + ".lp-backup")
    with open(p, "w", encoding="utf-8") as f:
        f.write(re.sub(r"\n{3,}", "\n\n", "\n".join(keep)))


def _strip_mcp(p):
    txt = open(p, encoding="utf-8").read()
    shutil.copy2(p, p + ".lp-backup")
    if p.endswith(".toml"):
        new = re.sub(r"\n*\[mcp_servers\.logicpacks(\.[a-z_]+)?\][^\[]*", "\n", txt)
    else:
        d = json.loads(txt)
        for key in ("mcpServers", "mcp"):
            if isinstance(d.get(key), dict):
                d[key].pop("logicpacks", None)
        new = json.dumps(d, indent=2) + "\n"
    with open(p, "w", encoding="utf-8") as f:
        f.write(new)


def cmd_uninstall(a):
    steps = plan(a.purge)
    print("logicpacks uninstall will:")
    print("  stop keyd and any key host; remove the keyd login service if installed")
    for kind, p in steps:
        print("  %s %s" % ({"delete": "delete", "rc": "remove the PATH line from", "mcp": "remove the logicpacks entry from",
                            "claude-mcp": "run", "winpath": "remove from your PATH:", "wincred": "delete"}[kind], p))
    if not a.purge:
        print("  KEEP your vault, identity, ledgers, spaces and machines in %s (add --purge to delete them too)" % util.home())
    if not a.yes:
        if not sys.stdin.isatty():
            raise LpError("re-run with --yes to go ahead (nothing was changed)")
        if input("Go ahead? [y/N] ").strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 1
    try:
        from . import keyd, tunnel
        try:
            tunnel.host_down()
        except Exception:
            pass
        try:
            keyd.control("/_lp/stop", {})
        except Exception:
            pass
        try:
            keyd.uninstall_service()
        except Exception:
            pass
    except Exception:
        pass
    done = []
    for kind, p in steps:
        try:
            if kind == "delete":
                shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            elif kind == "rc":
                _strip_rc(p)
            elif kind == "mcp":
                _strip_mcp(p)
            elif kind == "winpath":
                _strip_win_path()
            elif kind == "wincred":
                from . import vault
                vault.WinCredStore().delete()
            elif kind == "claude-mcp":
                subprocess.run(["claude", "mcp", "remove", "--scope", "user", "logicpacks"], capture_output=True, timeout=30)
            done.append(p)
        except Exception as e:  # keep going; say what failed
            print("  could not %s %s: %s" % (kind, p, e))
    print("removed %d item(s)." % len(done))
    here = os.path.abspath(__file__)
    if "site-packages" in here or "dist-packages" in here:
        print("this lp is a Python package: finish with `pipx uninstall logicpacks` (or `uv tool uninstall logicpacks`, "
              "`pip uninstall logicpacks`)")
    return 0


def add_parser(sub):
    x = sub.add_parser("uninstall", help="remove lp and everything it installed (keeps your vault and notes unless --purge)")
    x.add_argument("--purge", action="store_true", help="also delete the vault, identity, ledgers, spaces and machines")
    x.add_argument("--yes", action="store_true", help="do not ask")
    x.set_defaults(fn=cmd_uninstall)
