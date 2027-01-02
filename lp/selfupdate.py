"""`lp self-update` and the once-a-day "update available" notice.

Release manifest: https://downloads.logicpacks.io/lp/latest.json = {version, url, sha256} (LP_UPDATE_URL overrides).
The new lp.pyz is downloaded over HTTPS, its sha256 must match the manifest, then it atomically replaces the running pyz.
"""
import hashlib
import json
import os
import subprocess
import sys
import time

from . import __version__, util
from .util import LpError

MANIFEST = "https://downloads.logicpacks.io/lp/latest.json"


def manifest_url():
    return os.environ.get("LP_UPDATE_URL") or util.config().get("update_url") or MANIFEST


def _get(url, timeout):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "lp/%s" % __version__, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def vtuple(v):
    out = []
    for x in str(v).split("-")[0].split("."):
        try:
            out.append(int(x))
        except ValueError:
            out.append(0)
    return tuple(out + [0] * (3 - len(out)))


def latest(timeout=10):
    return json.loads(_get(manifest_url(), timeout).decode())


def current_pyz():
    main = sys.modules.get("__main__")
    f = getattr(main, "__file__", "") or ""
    if ".pyz" in f:
        return f.split(".pyz")[0] + ".pyz"
    if os.path.basename(f) == "lp-boot.py":      # the boot script beside lp.pyz: that lp.pyz is the one to update
        return os.environ.get("LP_PYZ") or os.path.join(os.path.dirname(os.path.abspath(f)), "lp.pyz")
    return None


def pip_installed():
    """lp installed as a Python package (pip / pipx / uv tool): that tool owns the files, self-update must not replace them."""
    here = os.path.abspath(__file__)
    return current_pyz() is None and any(x in here for x in ("site-packages", "dist-packages"))


UPGRADE_PIP = "pipx upgrade logicpacks (or: uv tool upgrade logicpacks, pip install -U logicpacks)"
DISTRO_MARKER = "logicpacks-distro.json"  # written next to lp/ by the .rpm / .deb (install/distros): {"manager", "upgrade"}


def distro_package():
    """{"manager": "rpm", "upgrade": "sudo dnf upgrade logicpacks"} when a distro package owns this lp, else None."""
    if current_pyz() is not None:
        return None
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), DISTRO_MARKER)
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not d.get("upgrade"):
        return None
    return {"manager": str(d.get("manager") or "system package"), "upgrade": str(d["upgrade"])}


def upgrade_hint():
    """How the user updates this lp: the distro package manager, the Python package tool, or lp self-update."""
    d = distro_package()
    if d:
        return d["upgrade"]
    return UPGRADE_PIP if pip_installed() else "lp self-update"


def cmd_self_update(a):
    d = distro_package()
    if d and not a.check:
        raise LpError("this lp was installed by the %s package; update it with: %s" % (d["manager"], d["upgrade"]))
    if pip_installed() and not a.check:
        raise LpError("this lp was installed as a Python package; update it with: %s" % UPGRADE_PIP)
    m = latest()
    have, want = vtuple(__version__), vtuple(m["version"])
    if want <= have and not a.force:
        print("lp %s is current (latest %s)" % (__version__, m["version"]))
        return 0
    if a.check:
        print("update available: %s -> %s (%s)" % (__version__, m["version"], upgrade_hint()))
        return 0
    target = current_pyz()
    if not target:
        raise LpError("this lp runs from a source checkout (%s); update it with git pull" %
                      os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    data = _get(m["url"], 120)
    h = hashlib.sha256(data).hexdigest()
    if h != m["sha256"]:
        raise LpError("sha256 mismatch (got %s, manifest %s); not installed" % (h, m["sha256"]))
    tmp = target + ".new"
    with open(tmp, "wb") as f:
        f.write(data)
    if util.IS_WIN:
        old = target + ".old"
        try:
            os.remove(old)
        except OSError:
            pass
        os.replace(target, old)  # a running file can be renamed on Windows, not overwritten
    os.replace(tmp, target)
    print("lp updated %s -> %s (sha256 ok)" % (__version__, m["version"]))
    # from 1.0.22 lp needs the `cryptography` library: install it for this Python now, not on the first unlock
    r = subprocess.run([sys.executable, "-m", "lp.deps"], env=dict(os.environ, PYTHONPATH=target), capture_output=True, text=True)
    print(("crypto library: " + r.stdout.strip()) if r.returncode == 0 else
          "lp: could not install the 'cryptography' library yet (%s); lp retries on next use" % (r.stderr.strip() or r.stdout.strip()))
    try:   # the running keyd still has the old code: restart it with the new pyz (when it is not busy)
        r = subprocess.run([sys.executable, target, "keyd", "restart-if-stale"], capture_output=True, text=True, timeout=60)
        if r.stdout.strip():
            print(r.stdout.strip())
    except Exception:
        pass
    return 0


def maybe_notify():
    """The "update available" line from the last check (instant). At most once a day the check itself runs in the background
    (returned as a function for the caller to start on a thread): no command waits for it any more. LP_NO_UPDATE_CHECK=1 disables."""
    if os.environ.get("LP_NO_UPDATE_CHECK") or not sys.stderr.isatty():
        return None
    c = util.config()
    v = c.get("update_latest")
    if v and vtuple(v) > vtuple(__version__):
        sys.stderr.write("lp: update available %s -> %s (%s)\n" % (__version__, v, upgrade_hint()))
    if time.time() - c.get("update_checked", 0) < 86400:
        return None

    def refresh():
        try:
            nv = latest(timeout=3).get("version")
        except Exception:
            nv = None
        c2 = util.config()
        c2["update_checked"] = time.time()
        c2["update_latest"] = nv
        util.save_config(c2)
    return refresh