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


def signin_check():
    """(ok, detail) for this computer's LogicPacks sign-in, asked of the AI gateway (/check is a free GET). Not signed in is fine
    (local packs need no account); a key the gateway refuses is not."""
    from .agent import Gateway, Allowance
    from .util import LpError
    try:
        d = Gateway().check()
    except Allowance as e:
        if "Not signed in" in str(e):
            return True, "not signed in (lp login: AI, deploys, workspaces)"
        return True, "signed in; " + str(e).splitlines()[0]       # a valid key with no AI tokens left
    except LpError as e:
        if "(401)" in str(e):
            return False, "this LogicPacks key is not valid (mistyped, revoked or expired): run lp login, or make a new one at " \
                          "https://logicpacks.io/access?tab=keys"
        return False, "the AI gateway could not check the key: %s" % str(e).splitlines()[0]
    except Exception as e:    # noqa: BLE001
        return False, "the AI gateway could not check the key: %s" % e
    who = d.get("account") if isinstance(d, dict) else None
    return True, "signed in%s; the AI gateway accepts the key" % (" as @%s" % str(who).lstrip("@") if who else "")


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
        k = v.store.get()          # only reads: the doctor never makes or stores a master key (a keychain prompt could hang it)
        fmt = ""
        if os.path.exists(v.file):
            with open(v.file, "rb") as f:
                fmt = "; format %s" % f.read(4).decode("ascii", "replace")
        if k is not None:
            add("vault", True, "master key in %s; %d key(s)%s" % (v.store.name, len(v.meta()), fmt))
        elif os.path.exists(v.file):
            add("vault", False, "the vault exists but its master key is not in the %s store here (a moved or restored LP_HOME?)" % v.store.name)
        else:
            add("vault", True, "no keys yet (the master key is made in the %s store with the first `lp key add`)" % v.store.name)
    except Exception as e:
        add("vault", False, str(e))
    add("sign-in", *signin_check())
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
    ok = all(r["ok"] for r in res if r["check"] in ("python", "vault", "sign-in"))
    if a.json:
        print(json.dumps({"ok": ok, "checks": res}, indent=2))
    else:
        for r in res:
            print("%-4s %-12s %s" % ("ok" if r["ok"] else "--", r["check"], r["detail"]))
    return 0 if ok else 1
