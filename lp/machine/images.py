"""Image catalog: lp/machine/images/<name>/{image.yaml, setup.sh, health.sh, ...}.

An image is a recipe, not a disk blob: setup.sh installs everything on a stock Ubuntu (Vast base image,
Proxmox CT, sandbox container) and health.sh is the image's outcome (prints `HEALTH OK ...`, exit 0).
Providers cache the result where they can (proxmox: a Proxmox CT template per image; sandbox: a docker image
on the sandbox host). No image carries keys, profiles or customer data.
"""
import os
import shutil
import zipfile

from .. import __version__, util, yamlish
from ..util import LpError

HERE = os.path.dirname(os.path.abspath(__file__))


def _zip_archive(path):
    """If `path` lies inside a zip (lp.pyz), return (archive, inner prefix), else None."""
    p = path
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    if p and os.path.isfile(p) and zipfile.is_zipfile(p):
        return p, os.path.relpath(path, p).replace(os.sep, "/")
    return None


def _data_root():
    """Folder holding images/ and guard/: the package itself from a source tree; from lp.pyz, a copy extracted once per
    version into ~/.logicpacks/machine-data/<version>/ (zipapp members can't be listed, executed or tarred in place)."""
    if os.path.isdir(os.path.join(HERE, "images")):
        return HERE
    z = _zip_archive(HERE)
    if not z:
        raise LpError("machine images not found next to %s" % HERE)
    archive, inner = z
    dest = util.path("machine-data", __version__)
    if os.path.isfile(os.path.join(dest, ".complete")):
        return dest
    tmp = dest + ".tmp-%d" % os.getpid()
    shutil.rmtree(tmp, ignore_errors=True)
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = info.filename
            for sub in ("images/", "guard/"):
                pre = inner + "/" + sub
                if name.startswith(pre) and not name.endswith("/") and "__pycache__" not in name:
                    out = os.path.join(tmp, sub, *name[len(pre):].split("/"))
                    os.makedirs(os.path.dirname(out), exist_ok=True)
                    with zf.open(info) as src, open(out, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    mode = (info.external_attr >> 16) & 0o777
                    os.chmod(out, mode or (0o755 if out.endswith(".sh") else 0o644))
    open(os.path.join(tmp, ".complete"), "w").close()
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(tmp, dest)
    return dest


_ROOT = _data_root()
DIR = os.path.join(_ROOT, "images")
LIB = os.path.join(DIR, "_lib", "lib.sh")
GUARD = os.path.join(_ROOT, "guard", "lp-guard.sh")


def names():
    return sorted(n for n in os.listdir(DIR) if not n.startswith("_") and os.path.isfile(os.path.join(DIR, n, "image.yaml")))


def get(name):
    d = os.path.join(DIR, name)
    f = os.path.join(d, "image.yaml")
    if not os.path.isfile(f):
        raise LpError("unknown image %r (lp machine images: %s)" % (name, ", ".join(names())))
    m = yamlish.load_file(f)
    m["dir"] = d
    g = m.get("gpu", "no")
    m["gpu"] = {False: "no", True: "required", None: "no"}.get(g, g) if isinstance(g, (bool, type(None))) else str(g)
    m.setdefault("providers", ["proxmox"])
    m.setdefault("ct", {})
    m.setdefault("ports", [])
    m.setdefault("persist", [])
    m.setdefault("health_timeout", 600)
    m.setdefault("status", "ready")          # ready | coming | needs-zip (not verified end to end yet; shown in lp machine images)
    return m


def needs_gpu(img, gpu_flag=None):
    if gpu_flag and str(gpu_flag).lower() not in ("none", "no", "0", "false"):
        return True
    return img.get("gpu") == "required"


def all_images():
    return [get(n) for n in names()]
