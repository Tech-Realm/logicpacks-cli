"""Startup budget of `lp agent --tui`: the first frame must be on screen within 150 ms (perf/perf-budget.json,
startup_ms["agent --tui --first-frame"]). `--first-frame` draws the first screen at 100x30 to stdout and exits.

The median of 7 cold runs (a fresh python each, after one warm-up run that writes the bytecode) must be <= budget x LP_TUI_SLACK.
LP_TUI_SLACK defaults to 1.0 (a quiet machine); CI sets it for its slower shared runners. The strict number is the release gate's
(perf/gate.py on the built lp.pyz). The runs are printed so a slow machine is visible in the log.
It also checks that the first frame loads no HTTP / TLS module and not the agent core (they load in the background, after it)."""
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from vt import VT  # noqa: E402

ARGS = "agent --tui --first-frame"
RUNS = 7


def budget():
    with open(os.path.join(ROOT, "perf", "perf-budget.json")) as f:
        b = json.load(f)
    return b["startup_ms"][ARGS], b["never_imported"][ARGS]


class TuiStartupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lptui-start-")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("LOGICPACKS_", "LP_")) and k not in ("NO_COLOR", "COLUMNS", "LINES")}
        self.env.update({"PYTHONPATH": ROOT, "HOME": self.tmp, "LP_HOME": os.path.join(self.tmp, ".logicpacks"), "LP_NO_UPDATE_CHECK": "1",
                         "TERM": "xterm-256color", "PYTHONIOENCODING": "utf-8"})
        self.env.pop("PYTHONDONTWRITEBYTECODE", None)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_once(self, extra=()):
        t = time.perf_counter()
        p = subprocess.run([sys.executable] + list(extra) + ["-m", "lp"] + ARGS.split(), cwd=self.tmp, env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        return (time.perf_counter() - t) * 1000, p

    def test_first_frame_within_budget(self):
        limit, _ = budget()
        slack = float(os.environ.get("LP_TUI_SLACK") or 1.0)
        _, p = self.run_once()                                   # warm-up: bytecode written once
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace")[-2000:])
        frame, _, tail = p.stdout.decode("utf-8").rstrip("\r\n").rpartition("\n")   # rstrip both: Windows text mode ends the line with \r\n
        self.assertRegex(tail, r"^first frame [0-9.]+ ms$")
        v = VT(100, 30, scrollback=False)
        v.feed(frame)
        rows = v.screen(history=False).splitlines()
        self.assertEqual(len(rows), 30)                          # not a terminal: drawn at 100x30
        self.assertIn("Ask anything", rows[-2])
        self.assertIn(" ASK ", rows[-1])
        self.assertIn("connecting…", rows[-1])
        # the timing line starts below the last row (Windows text mode adds one more \r before the \n: "\r\r")
        self.assertTrue(frame != frame.rstrip("\r") and frame.rstrip("\r").endswith("\033[30;1H"), repr(frame[-20:]))
        self.assertNotIn(b"Traceback", p.stderr)
        times = []
        for _ in range(RUNS):
            ms, p = self.run_once()
            self.assertEqual(p.returncode, 0)
            times.append(ms)
        med = statistics.median(times)
        sys.stderr.write("\n  lp %s: median %.1f ms, min %.1f, max %.1f over %d cold runs (budget %d ms x slack %.2f = %.0f ms; python %s)\n"
                         % (ARGS, med, min(times), max(times), RUNS, limit, slack, limit * slack, sys.version.split()[0]))
        sys.stderr.write("  runs: %s\n" % ", ".join("%.0f" % t for t in times))
        self.assertLessEqual(med, limit * slack, "first frame median %.1f ms is over %d ms x %.2f (runs: %s)" % (
            med, limit, slack, ", ".join("%.0f" % t for t in times)))

    def test_first_frame_imports_nothing_heavy(self):
        _, never = budget()
        _, p = self.run_once(["-X", "importtime"])
        self.assertEqual(p.returncode, 0)
        mods = {ln.split("|")[-1].strip() for ln in p.stderr.decode("utf-8", "replace").splitlines() if ln.startswith("import time:")}
        self.assertIn("lp.tui", mods)
        bare = subprocess.run([sys.executable, "-X", "importtime", "-c", "import runpy, importlib.util"], env=self.env, capture_output=True,
                              timeout=60)   # python -m starts through runpy (on 3.9 its importlib.abc imports typing, so re)
        bare = {ln.split("|")[-1].strip() for ln in bare.stderr.decode("utf-8", "replace").splitlines() if ln.startswith("import time:")}
        self.assertEqual(sorted(m for m in never if m in mods and m not in bare), [])   # a sitecustomize may load re by itself


if __name__ == "__main__":
    unittest.main()
