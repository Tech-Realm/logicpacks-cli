"""lpc gpu's pool provider (LogicPacks credits) against what lpd answers, without lpd: launch minutes inside lpd's limit, lpd's
numbers win, HTTP answers -> lpc's exit kinds. The same paths against M12's real lpd: tests/test_lpc_gpu_credits_contract.py."""
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lp.util import LpError  # noqa: E402


class Creds:
    route, why, api_base = "credits", None, "http://127.0.0.1:9"

    def __init__(self, status="ok"):
        self._status = status

    def headers(self):
        return {"Authorization": "Bearer lpk_x"}

    def status(self):
        return self._status


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpcpool-")
        self.addCleanup(os.chdir, os.getcwd())      # lpc gpu --json writes its note where it runs: a throwaway folder
        os.chdir(self.home)
        self.env = mock.patch.dict(os.environ, {"LP_HOME": self.home, "LP_MACHINE_NO_REAP": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        from lp.gpurent import providers
        self.P = providers

    def tearDown(self):
        import shutil
        if os.path.basename(self.home).startswith("lpcpool-"):
            shutil.rmtree(self.home, ignore_errors=True)


class Minutes(Base):
    def pool(self, answers):
        calls = []

        def call(m, p, b=None):
            calls.append((m, p, b))
            r = answers.get((m, p))
            if isinstance(r, Exception):
                raise r
            if r is None:
                raise LpError("no such route in this fake: %s %s" % (m, p))
            return r(b) if callable(r) else r
        return self.P.PoolRental(call=call, signed_in=lambda: True, answers=lambda: True), calls

    def rent(self, p, hours):
        from lp import util
        from lp.gpurent import records
        now = util.now()           # as session.start writes it
        rec = {"id": records.new_id(), "image": records.IMAGE, "lpc": True, "provider": "pool", "state": "creating", "created": now,
               "deadline": now + int(hours * 3600)}
        records.save(rec)
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            p.rent(rec, {"gpu": "RTX 4090", "dph": 0.35}, "ssh-ed25519 AAAA test", {"hours": hours})
        return records.load(rec["id"]), err.getvalue()

    def test_four_hours_become_lpds_most_and_it_says_so(self):
        p, calls = self.pool({("GET", "/config"): {"max_minutes": 90}, ("POST", "/launch"): lambda b: {"id": "gl_aaaaaaaaaaaa", "minutes": b["minutes"]}})
        rec, err = self.rent(p, 4)
        self.assertEqual([c[2]["minutes"] for c in calls if c[1] == "/launch"], [90])
        self.assertIn("at most 90 min", err)
        self.assertEqual(rec["provider_id"], "gl_aaaaaaaaaaaa")
        self.assertLessEqual(rec["deadline"], rec["billing_start"] + 90 * 60)

    def test_no_config_answer_means_120(self):
        p, calls = self.pool({("POST", "/launch"): lambda b: {"id": "gl_bbbbbbbbbbbb"}})
        self.rent(p, 4)
        self.assertEqual([c[2]["minutes"] for c in calls if c[1] == "/launch"], [120])

    def test_short_runs_are_not_raised_above_five_and_fit_as_asked(self):
        p, calls = self.pool({("GET", "/config"): {"max_minutes": 120}, ("POST", "/launch"): lambda b: {"id": "gl_cccccccccccc"}})
        self.rent(p, 0.5)
        self.rent(p, 0.01)
        self.assertEqual([c[2]["minutes"] for c in calls if c[1] == "/launch"], [30, 5])

    def test_lpds_minutes_and_rate_win(self):
        p, _ = self.pool({("GET", "/config"): {"max_minutes": 120},
                          ("POST", "/launch"): {"id": "gl_dddddddddddd", "minutes": 40, "dph": 0.41}})
        rec, err = self.rent(p, 2)
        self.assertIn("pay for 40 min", err)
        self.assertEqual(rec["dph"], 0.41)
        self.assertLessEqual(abs(rec["deadline"] - (rec["billing_start"] + 40 * 60)), 1)
        self.assertEqual(rec["max_hours"], round(40 / 60.0, 3))


class Errors(Base):
    def call_with(self, code, body=None, exc=None):
        def http(*a, **k):          # the pool's own HTTP (providers.pool_http: short deadlines, OFF-14)
            if exc:
                raise exc
            return code, body or {"error": "said no"}
        with mock.patch.object(self.P, "_gpu_credentials", lambda: Creds()), mock.patch.object(self.P, "pool_http", http):
            with self.assertRaises(LpError) as cm:
                self.P.PoolRental().call("POST", "/launch", {})
        return cm.exception

    def test_http_answers_become_lpc_kinds(self):
        for code, kind, lcode in ((400, "usage", 2), (401, "not_signed_in", 3), (403, "forbidden", 3), (402, "limit", 4),
                                  (429, "limit", 4), (404, "not_found", 6), (409, "conflict", 8), (503, "api_unavailable", 12),
                                  (500, "api_unavailable", 12), (418, "error", 1)):
            e = self.call_with(code)
            self.assertEqual((e.lpc, e.code, e.http), (kind, lcode, code), code)
            if code >= 500:     # a 5xx body is never shown (OFF-13)
                self.assertNotIn("said no", str(e))
                self.assertIn("not reachable", str(e))
            else:
                self.assertIn("said no", str(e))

    def test_no_answer_is_api_unavailable_and_says_so(self):
        e = self.call_with(0, exc=self.P.ApiDown())      # what pool_http raises for refused / silent / cut off
        self.assertEqual(e.lpc, "api_unavailable")
        self.assertIn("not reachable", str(e))
        self.assertNotIn("Errno", str(e))
        self.assertIn("lpc connect vast", str(e))

    def test_provider_text_is_made_terminal_safe(self):
        e = self.call_with(400, {"error": "bad \x1b[31mred\x1b[0m"})
        self.assertNotIn("\x1b", str(e))

    def test_ready_names_why(self):
        for st, kind in (("signed_out", "not_signed_in"), ("offline", "api_unavailable"), ("no_credits", "limit")):
            c = Creds(st)
            c.route, c.why = "none", "because " + st
            with mock.patch.object(self.P, "_gpu_credentials", lambda c=c: c):
                p = self.P.PoolRental()
                self.assertEqual(p.ready(), (False, "because " + st))
                self.assertEqual(p.last_kind, kind)
        with mock.patch.object(self.P, "_gpu_credentials", lambda: Creds()):
            p = self.P.PoolRental()
            self.assertEqual((p.ready(), p.last_kind), ((True, ""), None))

    def test_find_offers_passes_the_kind_on(self):
        from lp.gpurent import session
        p = self.P.PoolRental(signed_in=lambda: True, answers=lambda: False)
        self.P.set_provider("pool", p)
        self.addCleanup(self.P.reset)
        with self.assertRaises(LpError) as cm:
            session.find_offers("4090", "pool")
        self.assertEqual((cm.exception.code, cm.exception.lpc), (5, "api_unavailable"))

        def down(m, path, b=None):
            raise self.P.pool_error("the LogicPacks API does not answer right now", "api_unavailable", 12)
        self.P.set_provider("pool", self.P.PoolRental(call=down, signed_in=lambda: True, answers=lambda: True))
        with self.assertRaises(LpError) as cm:
            session.find_offers("4090", "pool")
        self.assertEqual(cm.exception.lpc, "api_unavailable")

    def test_cmd_gpu_uses_the_kind(self):
        from lp.lpc import cmd_gpu, out
        for kind, code in (("api_unavailable", 4), ("not_signed_in", 3), ("limit", 7), ("conflict", 8), ("nonsense", 1)):
            e = LpError("x", code=2)
            e.lpc = kind
            with mock.patch("lp.gpurent.cli.dispatch", side_effect=e):
                with self.assertRaises(out.Fail) as cm:
                    cmd_gpu.run(["RTX4090"])
            self.assertEqual(cm.exception.exit_code, code, kind)
        with mock.patch("lp.gpurent.cli.dispatch", side_effect=LpError("x", code=8)):
            with self.assertRaises(out.Fail) as cm:
                cmd_gpu.run(["RTX4090"])
        self.assertEqual(cm.exception.code, "conflict")
        for k in ("not_signed_in", "api_unavailable", "conflict"):
            self.assertIn(k, cmd_gpu.SPEC["exits"])


if __name__ == "__main__":
    unittest.main()
