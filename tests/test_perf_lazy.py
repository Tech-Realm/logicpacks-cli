"""Speed work stays correct: the lazy parser prints exactly what the full one does, the command index is current, the CLI
module imports nothing heavy, one keep-alive connection per host, dollars become credits for people, and the budget rule."""
import argparse
import http.server
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp import cli, money, net  # noqa: E402


def _helps(p, prefix=()):
    """Every parser's help text under p, by command path."""
    out = {prefix: p.format_help()}
    for act in p._actions:
        if isinstance(act, argparse._SubParsersAction):
            for name, sp in act.choices.items():
                out.update(_helps(sp, prefix + (name,)))
    return out


class LazyParser(unittest.TestCase):
    def setUp(self):
        os.environ["COLUMNS"] = "120"

    def test_index_is_current(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "gen_cmdindex.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_top_help_from_index_is_the_full_help(self):
        from lp import cmdindex
        self.assertEqual(cli._top_parser(cmdindex).format_help(), cli.build_parser().format_help())

    def test_each_command_built_alone_is_the_same(self):
        from lp import cmdindex
        full = cli.build_parser()
        fact = full._subparsers._group_actions[0]
        for name, aliases, _, _ in cmdindex.TOP:
            for n in [name] + list(aliases):
                lazy = cli.build_parser(want={n})
                lact = lazy._subparsers._group_actions[0]
                self.assertIn(n, lact.choices, n)
                self.assertEqual(_helps(lact.choices[n]), _helps(fact.choices[n]), n)

    def test_cli_import_is_light(self):
        code = ("import sys; import lp.cli; bad=[m for m in ('requests','rich','urllib.request','http.client','ssl','cryptography',"
                "'lp.deploy','lp.mcp','lp.agent','lp.keyd') if m in sys.modules]; print(bad)")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT))
        self.assertEqual(r.stdout.strip(), "[]", r.stderr)

    def test_version_and_help_load_no_command_module(self):
        for args in (["--version"], ["--help"]):
            r = subprocess.run([sys.executable, "-X", "importtime", "-m", "lp"] + args, capture_output=True, text=True, cwd=ROOT,
                               env=dict(os.environ, PYTHONPATH=ROOT, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1"))
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            mods = {ln.split("|")[-1].strip() for ln in r.stderr.splitlines() if ln.startswith("import time:")}
            for m in ("lp.deploy", "lp.mcp", "lp.agent", "http.client", "ssl", "cryptography"):
                self.assertNotIn(m, mods, (args, m))


class KeepAlive(unittest.TestCase):
    def test_one_connection_and_urllib_errors(self):
        conns = []

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def setup(self):
                super().setup()
                conns.append(1)

            def do_GET(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                code = 404 if self.path == "/missing" else 200
                b = json.dumps({"path": self.path, "error": "nope" if code == 404 else None}).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            do_POST = do_GET

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            for i in range(3):
                with net.urlopen(urllib.request.Request(base + "/a%d" % i), timeout=5) as r:
                    self.assertEqual(json.loads(r.read())["path"], "/a%d" % i)
                    self.assertEqual(r.status, 200)
            with net.urlopen(urllib.request.Request(base + "/p", data=b"{}", method="POST"), timeout=5) as r:
                self.assertEqual(json.loads(r.read())["path"], "/p")
            with self.assertRaises(urllib.error.HTTPError) as e:
                net.urlopen(urllib.request.Request(base + "/missing"), timeout=5)
            self.assertEqual(e.exception.code, 404)
            self.assertEqual(json.loads(e.exception.read())["error"], "nope")
            self.assertEqual(len(conns), 1)   # five requests, one TCP connection
        finally:
            srv.shutdown()
            srv.server_close()
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = "http://127.0.0.1:%d/gone" % s.getsockname()[1]
        s.close()
        with self.assertRaises(urllib.error.URLError):
            net.urlopen(urllib.request.Request(dead), timeout=2)


class Credits(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.pop("LP_MONEY", None)

    def tearDown(self):
        os.environ.pop("LP_MONEY", None)
        if self.old is not None:
            os.environ["LP_MONEY"] = self.old

    def test_price_rows_in_credits_or_dollars(self):
        from lp import gpurun
        for row in ({"median_credits_h": 48.0}, {"median_usd_h": 0.48}, {"median_credits_h": 48.0, "median_usd_h": 9}):
            self.assertAlmostEqual(money.per_hour(row, "median"), 48)
            api = lambda *a, **k: {"models": [dict(row, gpu="RTX 4090")]}
            self.assertEqual(gpurun.estimate(api, "RTX 4090", 30), (24, 32))
        self.assertIsNone(money.per_hour({}, "median"))
        self.assertEqual(money.scrub({"lowest_credits_h": 4.3, "lowest_usd_h": 9}), {"lowest_credits_h": 4.3})

    def test_people_see_credits(self):
        self.assertEqual(money.money(0.123, "/h"), "12.3 credits/h")
        self.assertEqual(money.money(2.7246), "272 credits")
        self.assertEqual(money.money(0.004), "0.4 credits")
        self.assertNotIn("$", money.money(2.7246))
        d = {"handle": "a", "balance_usd": 2.5, "dph": 0.2, "usd_equivalent": 1.05, "providers": {"x": {"multiplier": 2, "on": 1}},
             "rows": [{"lowest_usd_h": 0.1, "gpu": "3090"}], "price_usd": {"in": 0.5}}
        s = money.scrub(d)
        self.assertEqual(s["balance_credits"], 250.0)
        self.assertEqual(s["credits_per_hour"], 20.0)
        self.assertEqual(s["rows"][0]["lowest_credits_h"], 10.0)
        self.assertEqual(s["price_credits"], {"in": 50.0})
        self.assertNotIn("$", json.dumps(s))
        self.assertTrue(all("usd" not in k for k in json.dumps(s).split('"') if k.endswith("usd")))
        self.assertNotIn("multiplier", s["providers"]["x"])
        os.environ["LP_MONEY"] = "usd"
        self.assertEqual(money.scrub(d), d)
        self.assertTrue(money.money(1).startswith("$"))
        os.environ["LP_MONEY"] = "credits"
        self.assertNotIn("$", money.money(1))


class BudgetRule(unittest.TestCase):
    def test_raised(self):
        sys.path.insert(0, os.path.join(ROOT, "perf"))
        import gate
        old = {"runs": 7, "startup_ms": {"--help": 80}, "never_imported": {"--help": ["ssl", "rich"]}, "_rule": "x"}
        self.assertEqual(gate.raised(old, old), [])
        self.assertTrue(gate.raised(old, dict(old, startup_ms={"--help": 90})))
        self.assertEqual(gate.raised(old, dict(old, startup_ms={"--help": 70})), [])
        self.assertTrue(gate.raised(old, dict(old, runs=3)))
        self.assertTrue(gate.raised(old, dict(old, never_imported={"--help": ["ssl"]})))
        self.assertEqual(gate.raised(old, dict(old, _rule="y")), [])

    def test_timing_against_the_released_lp(self):
        sys.path.insert(0, os.path.join(ROOT, "perf"))
        import gate
        self.assertTrue(gate.timing_ok(50, False, 50)[0])          # no baseline: the plain budget
        self.assertFalse(gate.timing_ok(51, False, 50)[0])
        self.assertTrue(gate.timing_ok(120, 110, 100)[0])          # a busy computer: both slow, new not 10% slower
        self.assertFalse(gate.timing_ok(130, 110, 100)[0])         # more than 10% slower than the released lp
        self.assertTrue(gate.timing_ok(33, 30, 50)[0])             # small numbers: 3 ms of slack
        self.assertFalse(gate.timing_ok(34, 30, 50)[0])
        self.assertFalse(gate.timing_ok(151, 150, 100)[0])         # never over 1.5x the budget
        self.assertTrue(gate.timing_ok(140, None, 100)[0])         # the released lp has no such command: the ceiling
        self.assertFalse(gate.timing_ok(151, None, 100)[0])
        self.assertTrue(gate.timing_ok(141, 124, 150, ratio=1.02, best=120)[0])   # medians 14% apart, pairs say 2%: noise
        self.assertFalse(gate.timing_ok(141, 124, 150, ratio=1.14, best=120)[0])  # pairs say 14%: slower
        self.assertTrue(gate.timing_ok(160, 150, 100, ratio=1.0, best=140)[0])    # one busy run over the ceiling, the fastest under it
        self.assertFalse(gate.timing_ok(160, 150, 100, ratio=1.0, best=151)[0])
        # a slow machine: the released lp's fastest run is over the ceiling too, so only the relative rule counts
        good, note = gate.timing_ok(170, 168, 100, ratio=1.01, best=165, old_best=160)
        self.assertTrue(good)
        self.assertIn("not counted", note)
        self.assertFalse(gate.timing_ok(170, 150, 100, ratio=1.13, best=165, old_best=160)[0])   # still not 10% slower
        self.assertFalse(gate.timing_ok(160, 140, 100, ratio=1.0, best=151, old_best=140)[0])    # released lp under it: the ceiling counts

    def test_a_failing_timing_is_measured_again_with_more_pairs(self):
        sys.path.insert(0, os.path.join(ROOT, "perf"))
        import gate
        asked = []

        def measure(results):
            return lambda n: (asked.append(n), results[len(asked) - 1])[1]
        self.assertEqual(gate.again_if_failed(measure([("x", True, "a")]), 15, True), ("x", True, "a"))
        self.assertEqual(asked, [15])                                     # passed: measured once
        asked[:] = []
        r = gate.again_if_failed(measure([("x", False, "a"), ("y", True, "b")]), 15, True)
        self.assertEqual((asked, r[:2]), ([15, gate.PAIRS_AGAIN], ("y", True)))   # failed once: the second measurement decides
        self.assertIn("measured again with %d pairs" % gate.PAIRS_AGAIN, r[2])
        asked[:] = []
        self.assertFalse(gate.again_if_failed(measure([("x", False, "a"), ("y", False, "b")]), 15, True)[1])
        asked[:] = []
        self.assertFalse(gate.again_if_failed(measure([("x", False, "a")]), 7, False)[1])   # no released lp: plain budgets, once
        self.assertEqual(asked, [7])
        self.assertEqual(gate.PAIRS_AGAIN, 25)


if __name__ == "__main__":
    unittest.main()
