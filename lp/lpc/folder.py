"""The shared path of the folder commands (`lpc code .`, `lpc .`, `lpc creative .`): parse [DIR] [--no-open] [--json],
start or reuse the server of that kind, mint a fresh pair link, open the browser, say where it is and how fast."""
import json
import os
import sys
import time

from . import binaries, out, servers


def parse(argv):
    """(folder, no_open, as_json, rest) from [DIR] [--no-open] [--json] [other flags...]."""
    folder, no_open, as_json, rest = None, False, False, []
    for a in argv:
        if a == "--no-open":
            no_open = True
        elif a == "--json":
            as_json = True
        elif not a.startswith("-") and folder is None:
            folder = a
        else:
            rest.append(a)
    return folder or ".", no_open or out.no_open(), as_json or out.json_mode(), rest


def open_folder(kind, argv, label=None):
    t0 = time.perf_counter()
    folder, no_open, as_json, rest = parse(argv)
    if rest:
        raise out.Fail("usage", "unknown option %s" % out.shown_arg(rest[0]), hint="lpc %s [DIR] [--no-open] [--json]" % (label or kind))
    if not os.path.isdir(folder):
        raise out.Fail("not_found", "no such folder %s" % folder)
    try:
        e, reused = servers.ensure(folder, kind)
        url = servers.pair_link(kind, e)
    except binaries.BinError as x:
        raise out.Fail("missing_dependency", str(x), hint="lpc update, or lpc doctor")
    except TimeoutError as x:
        raise out.Fail("conflict" if "lock" in str(x) else "timeout", str(x))
    except servers.StartError as x:
        raise out.Fail("error", str(x), hint="lpc doctor")
    opened = servers.open_url(url, no_open)
    ms = int((time.perf_counter() - t0) * 1000)
    from . import api
    api.available()          # warms the LogicPacks API answer in the background for the page; never waits
    res = {"kind": kind, "folder": e["folder"], "url": url, "port": e["port"], "pid": e["pid"], "reused": reused,
           "ms": ms, "opened": opened}
    if as_json and not out.json_mode():        # called directly with --json (not through the router)
        print(json.dumps(dict(res, ok=True)))
        return 0

    def human(d):
        sys.stderr.write("(%s in %d ms%s)\n" % ("reused" if reused else "started", ms, "" if opened else "; open the link above"))
        return None
    if not out.json_mode():
        print("%s %s: %s" % (label or kind, os.path.basename(e["folder"]) or e["folder"], url))
    out.emit(res, human=human)
    return 0
