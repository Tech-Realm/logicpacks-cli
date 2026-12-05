"""`lp doctor`: check the install end to end."""
import json
import os
import shutil
import sys

from . import __version__, util


def resolve_on_path(name):
    """Where `name` resolves on PATH and whether it is LogicPacks lp (answers `lp <version>`)."""
    import subprocess
    w = shutil.which(name)
    if not w:
        return None, False
    try:
        out = subprocess.run([w, "--version"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL).stdout
    except Exception:
        out = ""
    return w, out.strip().startswith("lp ")


def path_checks():
    bin_dir = "%USERPROFILE%\\.logicpacks\\bin" if util.IS_WIN else "~/.logicpacks/bin"
    fix = ("put %s first on PATH: export PATH=\"$HOME/.logicpacks/bin:$PATH\" (add it to ~/.zshrc or ~/.bashrc), "
           "or use the `logicpacks` command, which is the same tool" % bin_dir)
    if util.IS_WIN:
        fix = "add %s to the start of your user PATH, or use `logicpacks` (in Windows PowerShell 5.1 `lp` is Out-Printer)" % bin_dir
    out = []
    w, ok = resolve_on_path("lp")
    if w and not ok:
        out.append(("lp on PATH", (False, "`lp` runs %s, which is not LogicPacks (macOS/Linux: the printer command). Fix: %s" % (w, fix))))
    elif not w:
        out.append(("lp on PATH", (False, "`lp` is not on PATH. Fix: %s" % fix)))
    else:
        out.append(("lp on PATH", (True, w)))
    w2, ok2 = resolve_on_path("logicpacks")
    inst = os.path.join(os.path.expanduser("~"), ".logicpacks", "bin", "logicpacks" + (".cmd" if util.IS_WIN else ""))
    if w2:
        detail = w2
    elif os.path.exists(inst):
        detail = "installed at %s but that folder is not on PATH. Fix: %s" % (inst, fix)
    else:
        detail = "not found; re-run the installer (it adds the `logicpacks` alias)"
    out.append(("logicpacks on PATH", (bool(w2 and ok2), detail)))
    return out


def cmd_doctor(a):
    res = []

    def add(name, ok, detail=""):
        res.append({"check": name, "ok": bool(ok), "detail": detail})

    add("python", sys.version_info >= (3, 9), sys.version.split()[0])
    add("lp", True, "%s at %s" % (__version__, os.path.dirname(os.path.abspath(__file__))))
    add("home", True, util.home())
    from . import deps
    cd = deps.describe()
    add("crypto", not cd.startswith("missing"), cd)
    for name, line in path_checks():
        add(name, line[0], line[1])
    try:
        from . import vault
        v = vault.Vault()
        v.master()
        fmt = ""
        if os.path.exists(v.file):
            with open(v.file, "rb") as f:
                fmt = "; format %s" % f.read(4).decode("ascii", "replace")
        add("vault", True, "master key in %s; %d key(s)%s" % (v.store.name, len(v.meta()), fmt))
    except Exception as e:
        add("vault", False, str(e))
    from . import keyd
    i = keyd.info() if keyd.running() else None
    if i and i.get("version") != __version__:
        add("keyd", False, "running OLD code (lp %s, this is %s): logicpacks keyd restart" % (i.get("version") or "<1.0.9", __version__))
    else:
        add("keyd", True, "proxy 127.0.0.1:%s relay 127.0.0.1:%s" % (i["proxy_port"], i["relay_port"]) if i else
            "not running (starts on demand when a run needs keys)")
    add("ca", os.path.exists(util.path("ca", "ca.pem")), "created on first lp run" if not os.path.exists(util.path("ca", "ca.pem")) else util.path("ca", "ca.pem"))
    try:
        from . import client
        h = client.Registry(timeout=8).get("/v1/health")
        add("registry", h.get("ok"), "%s %s" % (util.registry_url(), h.get("version")))
        add("identity", client.have_identity(), util.config().get("handle") or "lp login --handle <name> (only for sharing/private spaces)")
    except Exception as e:
        add("registry", False, str(e))
    add("cloudflared", shutil.which("cloudflared"), shutil.which("cloudflared") or "only needed for lp host up")
    add("git", shutil.which("git"), shutil.which("git") or "needed for lp space clone/sync")
    if a.json:
        print(json.dumps({"ok": all(r["ok"] for r in res if r["check"] in ("python", "vault")), "checks": res}, indent=2))
    else:
        for r in res:
            print("%-4s %-12s %s" % ("ok" if r["ok"] else "--", r["check"], r["detail"]))
    return 0
