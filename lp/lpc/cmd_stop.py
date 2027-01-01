"""`lpc stop [DIR] [--all] [--kind KIND]`: stop the local servers of a folder (every kind, or one), or all of them."""
from . import out, servers


def run(argv):
    folder, kind, all_ = None, None, False
    it = iter(argv)
    for a in it:
        if a == "--all":
            all_ = True
        elif a == "--kind":
            kind = next(it, None)
        elif a.startswith("-"):
            raise out.Fail("usage", "unknown option %s" % out.shown_arg(a), hint="lpc stop [DIR] [--all] [--kind KIND]")
        else:
            folder = a
    if "--kind" in argv and not kind:
        raise out.Fail("usage", "--kind needs a value", hint="lpc stop [DIR] --kind code|creative|hub")
    done = servers.stop(folder, kind, all_)
    if all_ and kind in (None, "hub"):           # the per-user hub (lpws hub) and the children it started
        from .cmd_hub import stop_hub
        h = stop_hub()
        if h:
            done.append(h)
    if out.json_mode():
        out.emit({"stopped": [{k: e.get(k) for k in ("kind", "folder", "pid", "port")} for e in done]})
        return 0
    for e in done:
        print("stopped %s %s (pid %s, port %s)" % (e.get("kind"), e.get("folder"), e.get("pid"), e.get("port")))
    if not done:
        print("nothing running" + ("" if all_ else " for %s" % (out.hide(folder) if folder else "this folder")))
    return 0
