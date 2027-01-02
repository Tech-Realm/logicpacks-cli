#!/usr/bin/env python3
"""Turn one distro's raw smoke outputs into a result JSON (run_smoke.sh calls this on the host).

  check_result.py distro --raw DIR --distro NAME --method M --base IMAGE --wheel-version V --network none|bridge
      [--expect-other PATH]
      DIR holds build.rc and, when the build passed, <step>.out/.err/.rc/.secs for version, help, doctor, clash.
      clash = install/distros/clash-check.sh --json in the container: LogicPacks' lpc must run first, and the other lpc
      the image installs on purpose (--expect-other, e.g. /usr/sbin/lpc from cups-bsd) must be seen.
      Prints the result JSON; exit 0 when every check passed, 1 otherwise.
  check_result.py summary RESULT.json ...
      Prints {"ok": bool, "passed": [...], "failed": {distro: [failed check names]}}; exit 0 when all passed.

Standard library only, Python 3.6+, so it runs with whatever python3 the build host has.
"""
import json
import os
import re
import sys

STEPS = ("version", "help", "doctor", "clash")
DOCTOR_SECS_MAX = 60.0


def _read(path, default=""):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


def _rc(path):
    try:
        return int(_read(path, "").strip())
    except ValueError:
        return None


def _secs(path):
    try:
        return round(float(_read(path, "").strip()), 3)
    except ValueError:
        return None


def evaluate(raw, distro, method, base, wheel_version, network, expect_other=""):
    """Return the result dict for one distro. Every check is {name, ok, detail}."""
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    build_rc = _rc(os.path.join(raw, "build.rc"))
    build_log = _read(os.path.join(raw, "build.log"))
    add("install", build_rc == 0, "image built and wheel installed with %s" % method if build_rc == 0
        else "build failed (rc %s): %s" % (build_rc, _tail(build_log)))
    steps = {}
    if build_rc == 0:
        for s in STEPS:
            steps[s] = {
                "rc": _rc(os.path.join(raw, s + ".rc")),
                "secs": _secs(os.path.join(raw, s + ".secs")),
                "stdout": _read(os.path.join(raw, s + ".out")),
                "stderr": _read(os.path.join(raw, s + ".err")),
            }
        v = steps["version"]
        want = "lpc %s" % wheel_version
        add("version", v["rc"] == 0 and want in v["stdout"],
            v["stdout"].strip()[:200] if v["rc"] == 0 else "rc %s: %s" % (v["rc"], _tail(v["stderr"])))
        h = steps["help"]
        add("help", h["rc"] == 0 and "doctor" in h["stdout"],
            "%d lines" % len(h["stdout"].splitlines()) if h["rc"] == 0 else "rc %s: %s" % (h["rc"], _tail(h["stderr"])))
        d = steps["doctor"]
        doc, why = _doctor(d, network)
        add("doctor", doc, why)
        cl, why = _clash(steps["clash"], expect_other)
        add("clash", cl, why)
        tb = [s for s in STEPS if "Traceback (most recent call last)" in steps[s]["stderr"] + steps[s]["stdout"]]
        add("no-traceback", not tb, "clean" if not tb else "traceback in: " + ", ".join(tb))
    res = {
        "distro": distro,
        "base_image": base,
        "method": method,
        "network": network,
        "wheel_version": wheel_version,
        "ok": all(c["ok"] for c in checks) and build_rc == 0,
        "checks": checks,
        "steps": {s: {"rc": steps[s]["rc"], "secs": steps[s]["secs"],
                      "stdout_head": steps[s]["stdout"][:400], "stderr_tail": _tail(steps[s]["stderr"], 400)}
                  for s in steps},
    }
    return res


def _clash(c, expect_other):
    if c["rc"] not in (0, 1, 2):
        return False, "clash check did not run (rc %s): %s" % (c["rc"], _tail(c["stderr"]))
    try:
        data = json.loads(c["stdout"])
    except ValueError:
        return False, "not JSON: %s" % c["stdout"][:120]
    if data.get("state") != "logicpacks":
        return False, "`lpc` runs %s (%s), not LogicPacks" % (data.get("first") or "nothing", data.get("state"))
    others = data.get("others") or []
    if expect_other and expect_other not in others:
        return False, "expected to see %s, others: %s" % (expect_other, others)
    return True, "LogicPacks first (%s)%s" % (data.get("first"), ", others: " + " ".join(others) if others else "")


def _doctor(d, network):
    if d["rc"] != 0:
        return False, "rc %s: %s" % (d["rc"], _tail(d["stderr"]))
    try:
        data = json.loads(d["stdout"])
    except ValueError:
        return False, "not JSON: %s" % d["stdout"][:120]
    rows = data.get("checks") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        return False, "no checks list in the JSON"
    if d["secs"] is not None and d["secs"] > DOCTOR_SECS_MAX:
        return False, "took %.1f s (max %.0f s)" % (d["secs"], DOCTOR_SECS_MAX)
    api = [r for r in rows if isinstance(r, dict) and r.get("group") == "logicpacks" and r.get("name") == "api"]
    if network == "none":
        # offline words: the API row must say plainly that it does not answer, not crash or claim credits
        if not api:
            return False, "no logicpacks/api row"
        if api[0].get("ok") or "not answering" not in str(api[0].get("detail", "")):
            return False, "offline but api row says: %s" % api[0].get("detail")
        return True, "%d checks, offline api row: %s" % (len(rows), api[0].get("detail"))
    return True, "%d checks%s" % (len(rows), ", api row: %s" % api[0].get("detail") if api else "")


def _tail(text, n=240):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[-n:]


def summary(paths):
    passed, failed = [], {}
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8") as f:
                r = json.load(f)
        except (OSError, ValueError) as e:
            failed[os.path.basename(p)] = ["unreadable: %s" % e]
            continue
        if r.get("ok"):
            passed.append(r.get("distro"))
        else:
            failed[r.get("distro")] = [c["name"] for c in r.get("checks", []) if not c.get("ok")] or ["unknown"]
    return {"ok": bool(paths) and not failed, "passed": passed, "failed": failed}


def main(argv):
    if argv[:1] == ["summary"]:
        s = summary(argv[1:])
        print(json.dumps(s, indent=2))
        return 0 if s["ok"] else 1
    if argv[:1] != ["distro"]:
        sys.stderr.write(__doc__)
        return 2
    opts, rest = {}, argv[1:]
    while rest:
        k = rest.pop(0)
        if not k.startswith("--") or not rest:
            sys.stderr.write("bad argument %s\n" % k)
            return 2
        opts[k[2:].replace("-", "_")] = rest.pop(0)
    need = ("raw", "distro", "method", "base", "wheel_version", "network")
    miss = [n for n in need if n not in opts]
    if miss:
        sys.stderr.write("missing --%s\n" % miss[0].replace("_", "-"))
        return 2
    r = evaluate(expect_other=opts.get("expect_other", ""), **{n: opts[n] for n in need})
    print(json.dumps(r, indent=2))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
