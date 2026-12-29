"""Things lp says on stderr before a command (update available, pending invites), without making the command wait.

Both come from what config.json already holds, so printing them costs a file read. The checks that refresh them run at
most once a day (update) / once an hour (invites, LP_NOTICE_CACHE seconds) on a background thread that main() gives at
most BG_WAIT seconds at exit; a command never waits for them before it runs.
"""
import os
import sys
import time

from . import util

NOTICE_TTL = 3600
PENDING_TTL = 60
BG_WAIT = 0.5
_THREADS = []


def background(fn):
    if fn is None:
        return
    import threading
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    _THREADS.append(t)


def finish(max_wait=BG_WAIT):
    end = time.time() + max_wait
    for t in _THREADS:
        t.join(max(0.0, end - time.time()))


def _have_identity(c):
    return bool(c.get("handle") or c.get("device")) and os.path.exists(os.path.join(util.home(), "identity.bin"))


def invites():
    """Print the pending-invites line from the cached count; refresh the count in the background when it is old."""
    c = util.config()
    if not _have_identity(c):
        return
    ttl = float(os.environ.get("LP_NOTICE_CACHE", NOTICE_TTL))
    if c.get("invites_pending"):    # a line is being shown: ask sooner, so one that was cancelled or taken elsewhere goes away
        ttl = min(ttl, PENDING_TTL)
    if time.time() - c.get("invites_checked", 0) > ttl:
        def refresh():
            try:
                from . import client, simple
                r = client.Registry(timeout=3).get("/v1/invites", auth=True)
                simple._cache_count(len(r["incoming"]), r["incoming"])
            except Exception:
                pass
        background(refresh)
    if c.get("invites_pending"):
        from . import simple
        n = simple.pending_notice(max_age=1e19)
        if n:
            sys.stderr.write("lp: %s\n" % n)


def update():
    from . import selfupdate
    background(selfupdate.maybe_notify())
