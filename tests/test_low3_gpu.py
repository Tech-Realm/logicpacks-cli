"""Low sweep round 3 (lp-B): lp gpu texts, defaults, checks and JSON errors. Fake server; no network."""
import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-low3-gpu-"))
from lp import deploy as D, gpu, gpurun, util  # noqa: E402
from lp.util import LpError  # noqa: E402


def parse(*argv):
    p = argparse.ArgumentParser()
    gpu.add_parsers(p.add_subparsers(dest="cmd"))
    return p.parse_args(list(argv))


def run(fn, *a, json_mode=False):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(D.OUT, json=json_mode), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a)
    return rc, out.getvalue(), err.getvalue()


PREVIEW = {"preview": True, "message": "L40S for up to 31 min: at most 1 credits.", "balance": 1, "max_credits": 32, "minutes": 31}


def fake_api(answer=PREVIEW):
    def api(method, path, body=None, auth=True):
        if path == "/config":
            return {"previews": True}
        return answer
    return api


class Help(unittest.TestCase):
    def test_grant_apply_takes_an_email(self):               # r2-gpu-grant-apply-cli-fields
        a = parse("gpu", "grant", "apply", "--idea", "x" * 40, "--github", "https://github.com/a", "--email", "a@b.co")
        with mock.patch.object(gpu, "api", return_value={"id": "gg_1", "status": "pending", "status_url": "u"}) as api:
            run(gpu.cmd_grant, a)
        self.assertEqual(api.call_args[0][2]["email"], "a@b.co")

    def test_sixty_credits_not_one_hour_of_a_mid_gpu(self):   # r2-gpu-help-60-credits-1h-mismatch
        self.assertNotIn("about 1 hour of a mid GPU", gpu.__doc__)
        d = next(t["description"] for t in gpu.MCP_TOOLS if t["name"] == "gpu_grant_apply")
        self.assertNotIn("1 hour of a mid GPU", d)
        p = argparse.ArgumentParser()
        gpu.add_parsers(p.add_subparsers(dest="cmd"))
        self.assertIn("credits", p.format_help())

    def test_one_default_gpu(self):                           # r2-gpu-default-gpu-differs, r2-gpu-cli-small-inconsistencies
        run_ = parse("gpu", "run", "--", "true").gpu
        price = parse("gpu", "price").gpu
        self.assertEqual(run_, price)
        self.assertEqual(price, gpu.DEFAULT_GPU)


class Grants(unittest.TestCase):
    def test_status_takes_the_status_link(self):              # r2-gpu-grant-status-url-not-found
        url = "https://logicpacks.io/gpu/status?id=gg_0000000000000000"
        self.assertEqual(gpu._grant_id(url), "gg_0000000000000000")
        with mock.patch.object(gpu, "api", return_value={"id": "gg_0000000000000000", "status": "pending"}) as api:
            run(gpu.cmd_grant, parse("gpu", "grant", "status", url))
        self.assertEqual(api.call_args[0][1], "/grants/gg_0000000000000000")

    def test_burns_of_one_run_are_one_row(self):              # r2-gpu-credits-burn-rows-confusing
        led = [{"ts": 4, "delta": -1, "kind": "burn", "note": "RTX A6000, 6 min", "ref": "gl_1"},
               {"ts": 3, "delta": -1, "kind": "burn", "note": "RTX A6000, 5 min", "ref": "gl_1"},
               {"ts": 2, "delta": -2, "kind": "burn", "note": "RTX A6000, 2 min", "ref": "gl_1"},
               {"ts": 1, "delta": 60, "kind": "grant", "note": "GPU grant", "ref": "gg_1"}]
        rows = gpu._ledger_rows(led)
        self.assertEqual([(r["delta"], r["note"]) for r in rows], [(-4, "RTX A6000, 6 min"), (60, "GPU grant")])
        d = {"handle": "q", "balance": 0, "minutes_at_median": {"RTX 3060": 0}, "ledger": []}
        with mock.patch.object(gpu, "_for_keys", return_value=lambda m: dict(d)):
            rc, out, _ = run(gpu.cmd_credits, argparse.Namespace())
        self.assertNotIn("about 0 min", out)


class Price(unittest.TestCase):
    def go(self, *argv):
        with mock.patch.object(gpu, "api", side_effect=fake_api()), mock.patch.object(gpu, "_price_key", return_value="ssh-ed25519 AAAA x"):
            return run(gpu.cmd_price, parse("gpu", "price", *argv))

    def test_command_carries_the_priced_minutes(self):        # r2-gpu-price-cmd-hours-mismatch, r4-gpu-minutes-limits-mismatch
        rc, out, _ = self.go("--gpu", "l40s", "--minutes", "120")
        self.assertIn("--minutes 31", out)
        self.assertNotIn("--hours", out)

    def test_words_and_plurals(self):                          # r4-gpu-price-text-agent-voice-grammar
        rc, out, _ = self.go("--gpu", "l40s", "--minutes", "60")
        self.assertNotIn("When the person has agreed", out)
        self.assertNotIn("1 credits", out)
        self.assertIn("You have 1 credit.", out)

    def test_minutes_outside_5_to_120_refused_here(self):      # r4-gpu-minutes-limits-mismatch
        for argv in (("--minutes", "3"), ("--minutes", "0"), ("--hours", "3")):
            with mock.patch.object(gpu, "api", side_effect=AssertionError("asked the server")):
                with self.assertRaises(LpError) as e:
                    run(gpu.cmd_price, parse("gpu", "price", *argv))
            self.assertIn("5-120", str(e.exception))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse("gpu", "price", "--minutes", "7.5")

    def test_run_finds_a_card_by_its_number(self):            # r2-gpu-run-5090-says-not-free
        api = lambda *a, **k: {"models": [{"gpu": "RTX 5090", "median_credits_h": 60.0, "available": 42}]}
        about, most = gpurun.estimate(api, "5090", 5)
        self.assertEqual((about, most), (5, 7))
        with self.assertRaises(LpError) as e:
            gpurun.estimate(api, "9999", 5)
        self.assertIn("no GPU called 9999", str(e.exception))


class Launch(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)

    def test_credits_launch_no_grant_words(self):             # r3-gpu-credits-launch-grant-notice
        a = parse("gpu", "launch", "--credits", "--gpu", "3060", "--minutes", "10")
        with mock.patch.object(util, "home", return_value=self.home), mock.patch.object(gpu, "_signed_in", return_value="t"), \
                mock.patch.object(gpu, "pick_key", return_value=(None, "ssh-ed25519 AAAA x")), mock.patch.object(gpu, "_launch_sponsored", return_value={"id": "gl_1", "state": "creating", "gpu": "RTX 3060", "minutes": 10, "credits_per_hour": 10}):
            rc, out, err = run(gpu.cmd_launch, a)
        self.assertNotIn("Grant GPUs", err)
        self.assertNotIn("Free compute", err)
        self.assertIn("independent GPU cloud hosts", err)

    def test_signed_out_says_so_first(self):                  # r5-gpu-launch-signed-out-message
        a = parse("gpu", "launch", "--credits", "--gpu", "3060", "--minutes", "5")
        with mock.patch.object(util, "home", return_value=self.home), mock.patch.object(gpu, "_signed_in", return_value=None), \
                mock.patch.object(gpu, "pick_key", side_effect=AssertionError("key read")):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(LpError) as e:
                gpu.cmd_launch(a)
        self.assertIn("not signed in", str(e.exception))
        self.assertEqual(err.getvalue(), "")

    def test_a_grant_that_does_not_exist(self):               # r5-gpu-launch-signed-out-message
        a = parse("gpu", "launch", "--grant", "gg_doesnotexist0000000", "--gpu", "3060", "--minutes", "5")
        e404 = LpError("LogicPacks GPU: no such grant", code=2)
        e404.http = 404
        with mock.patch.object(util, "home", return_value=self.home), mock.patch.object(gpu, "_signed_in", return_value="t"), \
                mock.patch.object(gpu, "api", side_effect=e404), mock.patch.object(gpu, "pick_key", side_effect=AssertionError("key read")):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(LpError) as e:
                gpu.cmd_launch(a)
        self.assertIn("there is no grant gg_doesnotexist0000000", str(e.exception))


class Small(unittest.TestCase):
    def test_stop_of_a_name_that_is_no_gpu(self):              # r2-gpu-cli-small-inconsistencies
        from lp.machine import core, store
        with mock.patch.object(store, "live_records", return_value=[]), mock.patch.object(core, "down", side_effect=AssertionError("down")):
            with self.assertRaises(LpError) as e:
                gpu.cmd_stop(parse("gpu", "stop", "banana"))
        self.assertIn("no GPU banana", str(e.exception))
        self.assertNotIn("lp machine ls", str(e.exception))

    def test_doctor_makes_no_key(self):                        # r2-gpu-cli-small-inconsistencies
        home, lph = tempfile.mkdtemp(), tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, {"HOME": home}), mock.patch.object(util, "home", return_value=lph):
                os.environ.pop("LP_GPU_KEY", None)
                self.assertEqual(gpu.pick_key(None, make=False), (None, None))
            self.assertFalse(os.path.exists(os.path.join(lph, "gpu")))
        finally:
            shutil.rmtree(home)
            shutil.rmtree(lph)

    def test_doctor_names_one_sign_in(self):                   # r4-gpu-bad-token-deploy-message
        e = LpError("LogicPacks GPU: this sign-in is not known (signed out, switched off, or mistyped). Sign in again: `logicpacks login` (opens the browser).", code=2)
        with mock.patch.object(gpu, "api", side_effect=e):
            ok, text = gpu._signed_in_check()
        self.assertFalse(ok)
        self.assertNotIn("`lp login`", text)

    def test_json_errors_are_json(self):                       # r3-gpu-json-errors-run-key-403-rights
        a = parse("gpu", "status", "gl_zzz", "--json")
        with mock.patch.object(gpu, "api", side_effect=LpError("LogicPacks GPU: no such launch", code=2)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(LpError):
                gpu.run(a)
        self.assertEqual(json.loads(out.getvalue().strip().splitlines()[-1])["error"], "LogicPacks GPU: no such launch")

    def test_origin_offline_said_for_a_person(self):           # r5-gpu-origin-offline-raw-code
        with mock.patch.object(D, "http", return_value=(503, {"error": "origin_offline"})):
            with self.assertRaises(LpError) as e:
                gpu.api("GET", "/prices", auth=False)
        self.assertNotIn("origin_offline", str(e.exception))
        self.assertIn("again", str(e.exception))

    def test_mcp_and_sdk_have_doctor_job_credits(self):        # r4-gpu-mcp-missing-exec-doctor
        names = {t["name"] for t in gpu.MCP_TOOLS}
        self.assertTrue({"gpu_doctor", "gpu_job"} <= names)
        M = mock.Mock()
        h = gpu.mcp_handlers(M)
        self.assertTrue({"gpu_doctor", "gpu_job"} <= set(h))
        import logicpacks.gpu as sdk
        self.assertTrue(callable(getattr(sdk, "credits", None)))


if __name__ == "__main__":
    unittest.main()
