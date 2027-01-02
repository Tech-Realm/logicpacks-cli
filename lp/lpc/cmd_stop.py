"""`lpc stop [DIR] [--all] [--kind KIND]`: stop the local servers of a folder (every kind, or one), or all of them.

Every kind: code and mail (lpc's registry), Creative Studio (m70's own state), what the hub started (creative, jupyter,
code), and with --all the hub and the Spaces page server too (servers.stop, cmd_hub.stop_hub). The hub's children go
before the hub. On Windows each server's whole process tree ends (taskkill /T): TerminateProcess alone leaves m70's,
uv's and the hub's children running."""
from . import out, registry, servers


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
    kinds = "|".join(servers.STOP_KINDS)
    if "--kind" in argv and not kind:
        raise out.Fail("usage", "--kind needs a value", hint="lpc stop [DIR] --kind " + kinds)
    if kind and kind not in servers.STOP_KINDS and kind not in servers.KINDS:
        raise out.Fail("usage", "unknown kind %s" % out.shown_arg(kind), hint="lpc stop [DIR] --kind " + kinds)
    if kind in ("hub", "spaces") and not all_:
        raise out.Fail("usage", "--kind %s is one per user, not per folder: add --all" % kind,
                       hint="lpc stop --all --kind " + kind)
    skipped = []
    done = servers.stop(folder, kind, all_, skipped=skipped)
    if all_ and kind in (None, "hub"):           # the per-user hub (lpws hub) and the children it started
        from .cmd_hub import stop_hub
        h = stop_hub(skipped=skipped)
        if h:
            done.append(h)
    show = [dict(e, folder=registry.shown_path(e.get("folder"))) for e in done]
    left = [dict(e, folder=registry.shown_path(e.get("folder"))) for e in skipped]
    if out.json_mode():
        out.emit({"stopped": [{k: e.get(k) for k in ("kind", "folder", "pid", "port")} for e in show],
                  "skipped": [{k: e.get(k) for k in ("kind", "folder", "pid", "port", "reason")} for e in left]})
        return 0
    for e in show:
        print("stopped %s %s (pid %s, port %s)" % (e.get("kind"), e.get("folder"), e.get("pid"), e.get("port")))
    for e in left:
        print("left %s %s running (pid %s): %s" % (e.get("kind"), e.get("folder"), e.get("pid"), e.get("reason")))
    if not done and not left:
        print("nothing running" + ("" if all_ else " for %s" % (out.hide(folder) if folder else "this folder")))
    return 0
