"""Recipe 9: drive the lpc command from Python with --json (an alternative to the SDK; handy from any language or agent).

    python 09_cli_json_subprocess.py          # offline: no network, notes in a throwaway folder unless LP_HOME is set
    LPC_CMD="lpc" python 09_cli_json_subprocess.py --real

Every lpc command takes --json: one JSON object on stdout, human text on stderr, and a documented exit code
(0 ok, 1 error, 2 usage, 3 not signed in, 4 LogicPacks API not answering, 6 not found, 13 refused, 130 interrupted).
Errors in --json look like {"ok": false, "error": {"code", "message", "hint"}, "exit_code"}.

Which lpc runs: $LPC_CMD if set, else the lpc that belongs to this Python (python -m lp.lpc.main), else `lpc` on PATH.
macOS ships an unrelated /usr/sbin/lpc (printer control): this recipe never runs that one.
Exit codes: 0 done, 77 no lpc command in this version of logicpacks yet.
"""
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile

REAL = "--real" in sys.argv
env = dict(os.environ)
if not REAL:
    env.update(LOGICPACKS_MOCK="1", LPC_OFFLINE="1", LPC_API_OFF="1", LPC_NO_OPEN="1")
    env.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lpc-cookbook-home-"))


def skip(why):
    print("SKIP: " + why)
    sys.exit(77)


def find_lpc():
    if os.environ.get("LPC_CMD"):
        return shlex.split(os.environ["LPC_CMD"])
    try:
        if importlib.util.find_spec("lp.lpc.main"):
            return [sys.executable, "-m", "lp.lpc.main"]
    except ImportError:
        pass
    p = shutil.which("lpc")
    if p and os.path.realpath(p) != "/usr/sbin/lpc":
        return [p]
    return None


LPC = find_lpc()
if not LPC:
    skip("no lpc command in this version of logicpacks: it came in 1.1.0; pip install -U logicpacks")


def lpc(*args, timeout=60):
    """Run lpc, return (exit code, parsed JSON or None, stderr). The raw stdout is kept in lpc.last_stdout."""
    p = subprocess.run(LPC + list(args), capture_output=True, text=True, env=env, timeout=timeout, stdin=subprocess.DEVNULL)
    out = p.stdout.strip()
    data = None
    if out:
        try:
            data = json.loads(out.splitlines()[-1] if not out.startswith(("{", "[")) else out)
        except ValueError:
            data = None
    lpc.last_stdout = out
    return p.returncode, data, p.stderr


rc, _, _ = lpc("--version")
v = lpc.last_stdout
if rc != 0 or not v.startswith("lpc"):
    skip("%s is not LogicPacks' lpc (--version said %r)" % (" ".join(LPC), v[:80]))
print(v)

# Spaces and notes, when this lpc has them (an unknown command exits 2).
rc, data, err = lpc("spaces", "ls", "--json")
if rc == 2 and data is None:
    print("this lpc has no `spaces` command (it came in 1.1.0; pip install -U logicpacks)")
else:
    assert rc == 0 and isinstance(data, dict), (rc, err[-300:])
    print("spaces:", [s.get("id") for s in data.get("spaces", [])], "api:", data.get("api"))
    rc, data, err = lpc("note", "new", "From a subprocess", "--body", "made with lpc --json", "--json")
    assert rc == 0 and data and data.get("ok"), (rc, err[-300:])
    print("note:", data["ref"])
    rc, data, err = lpc("note", "search", "subprocess", "--json")
    assert rc == 0 and data["results"], (rc, err[-300:])
    print("found:", data["results"][0]["ref"])
    rc, data, _ = lpc("note", "read", "no-such-note-here", "--json")
    print("missing note -> exit", rc, (data or {}).get("error", {}).get("code"))
    assert rc != 0, "a missing note should not exit 0"

# doctor: what this computer has (keys are reported present/absent, never shown).
rc, data, err = lpc("doctor", "--json")
rows = data if isinstance(data, list) else next((v for v in (data or {}).values() if isinstance(v, list)), None)
if rows is not None:
    print("doctor: %d of %d checks ok" % (sum(1 for r in rows if isinstance(r, dict) and r.get("ok")), len(rows)))
    for r in rows:
        if isinstance(r, dict) and r.get("group") == "logicpacks":
            print("  %s: %s" % (r.get("name"), r.get("detail")))
else:
    print("doctor exit", rc, err.strip()[-200:])
