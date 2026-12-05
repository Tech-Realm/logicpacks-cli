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

dist = os.path.join(ROOT, "dist")
os.makedirs(dist, exist_ok=True)
tmp = tempfile.mkdtemp()
try:
    shutil.copytree(os.path.join(ROOT, "lp"), os.path.join(tmp, "lp"), ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    with open(os.path.join(tmp, "__main__.py"), "w") as f:
        f.write("import sys\nfrom lp.cli import main\nsys.exit(main())\n")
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
