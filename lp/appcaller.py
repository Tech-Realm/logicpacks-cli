"""Is this lp run by the person through the signed LogicPacks app?

The app sets LP_AS_USER=1 and runs lp directly (its own process is lp's parent). lp then checks, with the OS, that the
running parent process is the LogicPacks app signed by TechRealm's Apple Developer ID (macOS `codesign --verify` on the
live pid, not a file path). An agent cannot pass this: setting LP_AS_USER from a shell, a script or an agent makes the
parent a shell/agent, which fails the check. This decides authorship only (notes, preferences, skills); a human REVIEW
still needs the passkey, whoever runs lp.
"""
import os
import subprocess
import sys

TEAM = "7GY3J6PBQF"
REQ = 'identifier "io.logicpacks.app" and anchor apple generic and certificate leaf[subject.OU] = "%s"' % TEAM
_cache = {}


def from_signed_app():
    if os.environ.get("LP_AS_USER") != "1" or sys.platform != "darwin":
        return False
    if "ok" not in _cache:
        ok = False
        try:
            ppid = os.getppid()
            r = subprocess.run(["/usr/bin/codesign", "--verify", "-R=" + REQ, str(ppid)], capture_output=True, timeout=10)
            ok = r.returncode == 0 and os.getppid() == ppid
        except Exception:
            ok = False
        _cache["ok"] = ok
    return _cache["ok"]
