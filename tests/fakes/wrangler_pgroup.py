#!/usr/bin/env python3
"""A fake `wrangler` whose deploy can hang, for the process-group tests (tests/test_deploy_wrangler_pgroup.py).
Kept apart from tests/fakes/bin/wrangler (the fake-tools-bins launcher for tests/fakes/bin/wrangler.py).

Run as LP_WRANGLER="<python> <this file>". `login --help` always answers like wrangler 4 (cflogin's --device probe).
For `pages deploy` and `deploy` it does what $FAKE_WRANGLER_MODE says:
  hang        start a grandchild (npx -> npm -> node: same process group, not detached), print a line, sleep
  stubborn    like hang, but it and its grandchild ignore SIGTERM (lp must go on to SIGKILL)
  straggler   start a grandchild that outlives it, print a pages.dev URL and exit 0 (a helper left in the group)
  escaped     like hang, but the grandchild leaves the group (setsid, as a daemon would) and keeps holding our stdout
  escaped-ok  like straggler, with the escaped grandchild (lp must not wait for it to let go of the pipe)
  (unset)     hand over to tests/fakewrangler.py (the fake Cloudflare of tests/fakeconn.py)
Each deploy appends "<pid> <pgid> <grandchild pid>" to $FAKE_WRANGLER_PIDS, so tests can check the group by pgid.
"""
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
mode = os.environ.get("FAKE_WRANGLER_MODE", "")

if argv[:2] == ["login", "--help"]:
    print("wrangler login [--device] [--browser]")
    sys.exit(0)
if not mode or not (argv[:2] == ["pages", "deploy"] or argv[:1] == ["deploy"]):
    fake = os.path.join(os.path.dirname(HERE), "fakewrangler.py")
    os.execv(sys.executable, [sys.executable, fake] + argv)

ign = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " if mode == "stubborn" else ""
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
escaped = mode.startswith("escaped")
g = subprocess.Popen([sys.executable, "-c", ign + "import time; time.sleep(300)"], stdout=sys.stdout,   # holds our stdout too
                     start_new_session=escaped)
pgid = os.getpgid(0) if hasattr(os, "getpgid") else 0
if os.environ.get("FAKE_WRANGLER_PIDS"):
    with open(os.environ["FAKE_WRANGLER_PIDS"], "a") as f:
        f.write("%d %d %d\n" % (os.getpid(), pgid, g.pid))
print("Uploading... (fake wrangler, mode %s)" % mode, flush=True)
if mode in ("straggler", "escaped-ok"):
    print("Deployment complete! https://abc123.straggler.pages.dev", flush=True)
    sys.exit(0)
time.sleep(300)
