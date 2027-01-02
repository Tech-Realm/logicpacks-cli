"""`lpc update [--version V]`: get the newest binaries (or version V) for this computer, sha256-checked.
lpc itself updates with pip/uv/pipx like the logicpacks package (`lp update`)."""
from . import binaries, out


def run(argv):
    ver = "latest"
    if argv[:1] == ["--version"] and len(argv) > 1:
        ver = argv[1]
    elif argv:
        raise out.Fail("usage", "unknown option %s" % out.shown_arg(argv[0]), hint="lpc update [--version V]")
    try:
        v, done = binaries.update(ver=ver)
    except binaries.BinError as e:
        if getattr(e, "network", False):
            raise out.Fail("network", str(e), hint="check the connection (or a proxy), then run lpc update again")
        raise out.Fail("error", str(e), hint="lpc doctor")
    if out.json_mode():
        out.emit({"version": v, "files": [{"name": n, "path": p} for n, p in done]})
        return 0
    for n, p in done:
        print("%s %s: %s" % (n, v, p))
    if not done:
        print("binaries %s has nothing for this computer (%s)" % (v, "-".join(binaries.os_arch())))
    print("running servers keep their binary until `lpc stop`")
    return 0
