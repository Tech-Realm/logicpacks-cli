"""Docker HEALTHCHECK for the lpc image: exit 0 when `lpc doctor --json` runs and every binary baked into
LPC_BIN_BAKED is present, executable and reported ok by doctor; exit 1 (with one line saying why) otherwise.
The LogicPacks API being down or keys being unset are not health failures: a headless image works without them."""
import json
import os
import subprocess
import sys


def main():
    baked = os.environ.get("LPC_BIN_BAKED") or ""
    names = sorted(os.listdir(baked)) if baked and os.path.isdir(baked) else []
    for n in names:
        if not os.access(os.path.join(baked, n), os.X_OK):
            return "baked binary %s is not executable" % n
    try:
        r = subprocess.run([os.path.join(sys.prefix, "bin", "lpc"), "doctor", "--json"], capture_output=True,
                           text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return "lpc doctor did not run: %s" % e
    if r.returncode != 0:
        return "lpc doctor exited %d" % r.returncode
    try:
        rows = {(c["group"], c["name"]): c for c in json.loads(r.stdout)["checks"]}
    except (ValueError, KeyError, TypeError):
        return "lpc doctor --json gave no checks"
    for n in names:
        c = rows.get(("binaries", n))
        if c is not None and not c.get("ok"):
            return "binary %s: %s" % (n, c.get("detail"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
