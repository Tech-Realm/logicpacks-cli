#!/usr/bin/env python3
"""Rebuild the winget zip from a release lock and prove it is byte-identical (stdlib only, no pip).

  reproduce_zip.py ../winget/release-1.1.0.lock.json [--cache DIR] [--out DIR] [--json]

The lock names every input by exact https URL + sha256 (embeddable CPython, distlib launcher wheel, the logicpacks
wheel, the Windows dependency wheels), so the rebuild does not depend on what `pip download` would pick today.
Each input is downloaded once into --cache (default $LPC_WINBUILD_CACHE or ~/.cache/lpc-winbuild) and checked.
Exit codes: 0 same sha256 as the lock, 1 runtime error (I/O, network), 2 different sha256 or a bad lock.
"""
import argparse
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build_zip as bz  # noqa: E402

LOCK_KEYS = ("version", "arch", "zip", "sha256", "bytes", "installer_url", "inputs")


def load_lock(path):
    with open(path, encoding="utf-8") as f:
        lock = json.load(f)
    missing = [k for k in LOCK_KEYS if k not in lock]
    if missing:
        raise bz.BuildError("lock %s lacks %s" % (path, ", ".join(missing)))
    inp = lock["inputs"]
    for k in ("python_embed", "launcher_wheel", "wheel"):
        if not (isinstance(inp.get(k), dict) and inp[k].get("url") and bz.RE_SHA256.match(inp[k].get("sha256", ""))):
            raise bz.BuildError("lock inputs.%s needs url + sha256" % k)
    for d in inp.get("deps", []):
        if not (d.get("url") and bz.RE_SHA256.match(d.get("sha256", ""))):
            raise bz.BuildError("lock dep %s needs url + sha256" % d.get("file"))
    return lock


def reproduce(lock, cache, out_dir):
    inp = lock["inputs"]
    embed = bz.fetch(inp["python_embed"]["url"], inp["python_embed"]["sha256"], cache)
    lw = bz.fetch(inp["launcher_wheel"]["url"], inp["launcher_wheel"]["sha256"], cache)
    wheel = bz.fetch(inp["wheel"]["url"], inp["wheel"]["sha256"], cache)
    deps = [bz.fetch(d["url"], d["sha256"], os.path.join(cache, "deps-" + lock["arch"])) for d in inp.get("deps", [])]
    return bz.build(wheel, embed, bz.launcher_exe(lw, lock["arch"]), deps, out_dir, lock["arch"],
                    inputs={"launcher": os.path.basename(lw) + ":" + bz.LAUNCHER[lock["arch"]]})


def main(argv=None):
    ap = argparse.ArgumentParser(description="Rebuild the winget zip from a release lock and compare its sha256.")
    ap.add_argument("lock")
    ap.add_argument("--cache", default=os.environ.get("LPC_WINBUILD_CACHE")
                    or os.path.join(os.path.expanduser("~"), ".cache", "lpc-winbuild"))
    ap.add_argument("--out", help="output folder for the rebuilt zip (default: a temp folder, printed)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = {"ok": False, "error": None}
    try:
        lock = load_lock(a.lock)
        out = a.out or tempfile.mkdtemp(prefix="lpc-winzip-")
        info = reproduce(lock, a.cache, out)
        res.update(path=info["path"], sha256=info["sha256"], bytes=info["bytes"], want=lock["sha256"],
                   installer_url=lock["installer_url"])
        if info["sha256"] != lock["sha256"].lower():
            res["error"] = "rebuilt zip sha256 %s != lock %s" % (info["sha256"], lock["sha256"])
            code = 2
        else:
            res["ok"] = True
            code = 0
    except bz.BuildError as e:
        res["error"], code = str(e), 2
    except (OSError, ValueError, KeyError) as e:
        res["error"], code = "%s: %s" % (type(e).__name__, e), 1
    if a.json:
        print(json.dumps(res, indent=2))
    elif code == 0:
        print("%s  sha256 %s  identical to the lock" % (res["path"], res["sha256"]))
    else:
        print("error: " + res["error"], file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
