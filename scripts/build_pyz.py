"""Build dist/lp.pyz (single-file CLI, stdlib only) + dist/lp.pyz.sha256 + dist/latest.json."""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipapp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import __version__  # noqa: E402
import runpy  # noqa: E402
if os.path.exists(os.path.join(ROOT, "scripts", "sync_conv.py")):   # private tree: refresh lp/_conv from converter/ (public tree ships the copy)
    runpy.run_path(os.path.join(ROOT, "scripts", "sync_conv.py"), run_name="sync_conv")["sync"]()

runpy.run_path(os.path.join(ROOT, "scripts", "gen_cmdindex.py"), run_name="__main__")   # lp/cmdindex.py (lazy parser)

# Python never caches bytecode for modules imported from a zip, so a plain lp.pyz compiled every module it imports on every
# run: 0.3 s on a laptop, ~2 s on a small workspace, for `lp --version`. The bootstrap unpacks the zipapp once per build into
# ~/.logicpacks/cache/lp-<size>-<mtime> and imports from there (normal __pycache__). Read-only home or any error: run from
# the zip as before. LP_PYZ_NO_CACHE=1 turns it off.
BOOT = r'''import os
import sys


def _unpacked():
    z = os.path.dirname(os.path.abspath(__file__))
    if os.environ.get("LP_PYZ_NO_CACHE") or not os.path.isfile(z):
        return None
    st = os.stat(z)
    base = os.path.join(os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks"), "cache")
    name = "lp-%d-%d.pyz" % (st.st_size, st.st_mtime_ns // 1000000)   # ".pyz" in the path: lp code that asks "am I the zipapp?" says yes
    d = os.path.join(base, name)
    if os.path.isfile(os.path.join(d, "lp", "cli.py")):
        try:
            if os.path.getmtime(d) < st.st_mtime or os.path.getmtime(d) < __import__("time").time() - 86400:
                os.utime(d)   # in use: keep it past the weekly clean-up
        except OSError:
            pass
        return d
    import shutil
    import tempfile
    import time
    import zipfile
    os.makedirs(base, exist_ok=True)
    t = tempfile.mkdtemp(prefix=".unpack-", dir=base)
    try:
        with zipfile.ZipFile(z) as zf:
            zf.extractall(t, [m for m in zf.namelist() if m.startswith("lp/")])
        os.rename(t, d)
    except OSError:
        shutil.rmtree(t, ignore_errors=True)   # another lp unpacked it first, or no room: fine either way
    for n in os.listdir(base):   # builds nobody ran for a week
        p = os.path.join(base, n)
        if n.startswith(("lp-", ".unpack-")) and n != name and time.time() - os.path.getmtime(p) > 7 * 86400:
            shutil.rmtree(p, ignore_errors=True)
    return d if os.path.isfile(os.path.join(d, "lp", "cli.py")) else None


try:
    _d = _unpacked()
    if _d:
        sys.path.insert(0, _d)
except Exception:
    pass
from lp.cli import main  # noqa: E402
sys.exit(main())
'''

dist = os.path.join(ROOT, "dist")
os.makedirs(dist, exist_ok=True)
tmp = tempfile.mkdtemp()
try:
    shutil.copytree(os.path.join(ROOT, "lp"), os.path.join(tmp, "lp"), ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    with open(os.path.join(tmp, "__main__.py"), "w") as f:
        f.write(BOOT)
    out = os.path.join(dist, "lp.pyz")
    zipapp.create_archive(tmp, out, interpreter="/usr/bin/env python3", compressed=True)
finally:
    shutil.rmtree(tmp)
h = hashlib.sha256(open(out, "rb").read()).hexdigest()
with open(out + ".sha256", "w") as f:
    f.write("%s  lp.pyz\n" % h)
with open(os.path.join(dist, "latest.json"), "w") as f:
    json.dump({"version": __version__, "url": "https://downloads.logicpacks.io/lp/%s/lp.pyz" % __version__, "sha256": h}, f, indent=2)
print(out, h)
