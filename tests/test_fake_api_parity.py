"""The fake LogicPacks API answers like M12's real lpd (deployd/mlpc.py + mtunnel.py, branch lpc/api): account, probe, share tunnels
and the /v1/gen pass-through.

  * FakeMatchesLpd: the same 40 requests to the fake give what real lpd answered (tests/fakes/lpd_contract.json: status, JSON shape,
    exact fields, gateway headers). When lpd's source is at hand (LPD_SRC=<deployd folder>, or the git ref LPD_REF, default
    lpc/api, in this repo) it is run again in a child process and must still give that contract, so a change in lpd shows up here.
  * Behaviour: quotas, kill switch, key format, X-API-Key, header filtering, gateway down, signed out.
  * End to end: the real `lpc login / whoami` (separate processes), lp.lpc.share's API client, and lp's gateway client pointed at
    /v1/gen, all against the fake. No fake secret is printed and none goes in a URL.
Re-capture the contract after an lpd change: python tests/fakes/lpd_contract.py --ref lpc/api
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.fakes import lpd_contract as C  # noqa: E402
from tests.fakes.fake_lp_api import TINY_MP4, TINY_PNG, start_fake_api  # noqa: E402
from tests.fakes.lpd_contract import http_call  # noqa: E402

PY = sys.executable
KEY_RE = re.compile(r"^lpk_([a-z0-9]{16})_[A-Za-z0-9_-]{43}$")       # lpd mkeys.KEY_RE


def call(api, method, path, body=None, key=None, headers=None):
    h = dict(headers or {})
    if key:
        h["Authorization"] = "Bearer " + key
    st, raw, hd = http_call(api.url, method, path, body, h)
    try:
        d = json.loads(raw.decode() or "null")
    except (ValueError, UnicodeDecodeError):
        d = raw
    return st, d, hd


def _have_cryptography():
    try:
        import cryptography  # noqa: F401
        return True
    except ImportError:
        return False


class FakeMatchesLpd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(C.CONTRACT) as f:
            cls.contract = json.load(f)
        cls.want = cls.contract["cases"]

    def test_contract_lists_every_case(self):
        self.assertEqual(sorted(self.want), sorted(c[0] for c in C.CASES))
        self.assertIn("lpc/api", self.contract["source"])
        # what M12 promises, read off the captured answers
        self.assertEqual(self.want["share_mint"]["status"], 201)
        self.assertTrue(all(self.want[k]["status"] == 200 for k in self.want if k.startswith("probe_")), "the probe never fails")
        self.assertEqual(self.want["account_gw_down"]["exact"]["credits.ai_usd"], None)
        self.assertEqual(self.want["account"]["shape"]["keys"], [])
        self.assertNotIn("X-LP-Balance-USD", self.want["gen_image"]["headers"])

    def test_the_contract_holds_no_secret(self):
        with open(C.CONTRACT) as f:
            text = f.read()
        self.assertIsNone(re.search(r"lpk_[a-z0-9]{16}_|cf-run-token|fake-tunnel-run|lp_secret_", text))

    def test_fake_answers_like_lpd(self):
        got = C.run_fake()
        problems = {k: C.diff(self.want[k], got.get(k)) for k in self.want}
        problems = {k: v for k, v in problems.items() if v}
        self.assertEqual(problems, {}, "the fake and lpd differ (see tests/fakes/lpd_contract.py):\n" +
                         "\n".join("%s:\n  %s" % (k, "\n  ".join(v)) for k, v in problems.items()))

    def test_lpd_itself_still_gives_the_contract(self):
        if not _have_cryptography():
            self.skipTest("needs the cryptography package (a logicpacks dependency)")
        src, tmp = os.environ.get("LPD_SRC"), None
        if not src:
            ref = os.environ.get("LPD_REF") or "lpc/api"
            ok = subprocess.run(["git", "-C", ROOT, "rev-parse", "--verify", "--quiet", ref + "^{commit}"], capture_output=True)
            if ok.returncode:
                self.skipTest("lpd's source is not here (set LPD_SRC=<deployd folder> or LPD_REF=<git ref>); the checked-in "
                              "contract is used alone")
            tmp, src = C.extract(ref)
        try:
            got = C.capture(src)
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
        problems = {k: C.diff(self.want[k], got.get(k)) for k in self.want}
        problems = {k: v for k, v in problems.items() if v}
        self.assertEqual(problems, {}, "lpd changed: re-capture with python tests/fakes/lpd_contract.py --ref lpc/api, then make "
                         "the fake match:\n" + "\n".join("%s:\n  %s" % (k, "\n  ".join(v)) for k, v in problems.items()))


class Behaviour(unittest.TestCase):
    def setUp(self):
        self.cm = start_fake_api("ok", video_polls=0)
        self.api = self.cm.__enter__()
        self.k = self.api.mint_key()

    def tearDown(self):
        self.cm.__exit__(None, None, None)

    def test_keys_have_lpds_format(self):
        self.assertRegex(self.k, KEY_RE)
        self.assertTrue(self.k.startswith("lpk_fake"))

    def test_x_api_key_counts_like_lpds_bearer(self):
        st, d, _ = call(self.api, "GET", "/v1/lpc/account", headers={"X-API-Key": self.k})
        self.assertEqual((st, d["handle"]), (200, "lpqa_fake"))
        rec = self.api.find("GET", "/v1/lpc/account")[-1]
        self.assertEqual([v for k, v in rec["headers"].items() if k.lower() == "x-api-key"], ["<key #1>"])       # masked

    def test_live_and_day_quotas(self):
        self.api.share_live_max, self.api.share_day_max = 2, 3
        ids = [call(self.api, "POST", "/v1/share/tunnels", {"label": "a%d" % i}, key=self.k)[1]["id"] for i in range(2)]
        st, d, _ = call(self.api, "POST", "/v1/share/tunnels", {"label": "c"}, key=self.k)
        self.assertEqual((st, d["kind"], d["retry_after"], d["live_max"]), (429, "share_live_max", 300, 2))
        self.assertEqual(call(self.api, "DELETE", "/v1/share/tunnels/" + ids[0], key=self.k)[0], 200)
        self.assertEqual(call(self.api, "POST", "/v1/share/tunnels", {"label": "d"}, key=self.k)[0], 201)
        self.assertEqual(call(self.api, "DELETE", "/v1/share/tunnels/" + ids[1], key=self.k)[0], 200)
        st, d, _ = call(self.api, "POST", "/v1/share/tunnels", {"label": "e"}, key=self.k)      # 3 made today: the day is used up
        self.assertEqual((st, d["kind"], d["day_max"]), (429, "share_day_max", 3))
        self.assertLessEqual(d["retry_after"], 86401)
        other = self.api.mint_key(handle="lpqa_other")
        self.assertEqual(call(self.api, "POST", "/v1/share/tunnels", {"label": "f"}, key=other)[0], 201, "another account is not affected")
        lst = call(self.api, "GET", "/v1/share/tunnels", key=self.k)[1]
        self.assertEqual((lst["live_left"], lst["mints_left_today"], len(lst["tunnels"])), (1, 0, 1))
        self.assertTrue(all("token" not in t for t in lst["tunnels"]), "the run token only comes in the mint answer")

    def test_kill_switch(self):
        self.api.share_on = False
        st, d, _ = call(self.api, "POST", "/v1/share/tunnels", {"label": "x"}, key=self.k)
        self.assertEqual((st, d["kind"]), (503, "share_off"))
        self.assertIs(call(self.api, "GET", "/v1/lpc/account", key=self.k)[1]["share"]["on"], False)
        self.api.share_on = True
        self.api.share_off_for.add("lpqa_fake")
        self.assertEqual(call(self.api, "POST", "/v1/share/tunnels", {"label": "x"}, key=self.k)[1]["kind"], "share_off")
        other = self.api.mint_key(handle="lpqa_other")
        self.assertEqual(call(self.api, "POST", "/v1/share/tunnels", {"label": "x"}, key=other)[0], 201)

    def test_gen_passes_only_lpds_headers_and_the_charge(self):
        st, d, hd = call(self.api, "POST", "/v1/gen/images/generations", {"prompt": "a fox"}, key=self.k)
        self.assertEqual(st, 200)
        self.assertTrue(d["data"][0]["b64_json"])
        self.assertEqual(hd.get("X-LP-Charged-USD"), "0.04")
        self.assertNotIn("X-LP-Balance-USD", hd)                          # the gateway sends it; lpd does not pass it on
        self.assertEqual(hd.get("Access-Control-Allow-Origin"), "*")
        self.assertAlmostEqual(self.api.credits["studio_usd"], 2.0 - 0.04)
        self.assertEqual(self.api.find("POST", "/v1/gen/images/generations")[-1]["auth"], "bearer")
        self.assertEqual(call(self.api, "GET", "/v1/gen/health")[0], 200, "health needs no key")

    def test_gateway_down_then_back(self):
        self.assertEqual(call(self.api, "POST", "/__fake/gateway", {"up": False})[1]["gateway_up"], False)
        self.assertEqual(call(self.api, "GET", "/ai/v1/check", key=self.k)[0], 503)
        st, d, _ = call(self.api, "POST", "/v1/gen/videos", {"prompt": "x"}, key=self.k)
        self.assertEqual((st, d["kind"], d["retry_after"]), (503, "gateway_down", 30))
        a = call(self.api, "GET", "/v1/lpc/account", key=self.k)[1]
        self.assertEqual((a["credits"]["ai_usd"], a["credits"]["studio_usd"], a["ai_known"], a["plan"]), (None, None, False, "free"))
        self.assertEqual(a["credits"]["gpu_credits"], 30.0, "lpd's own books still answer")
        p = call(self.api, "GET", "/v1/lpc/probe", key=self.k)[1]
        self.assertEqual((p["signed_in"], p["ai_ready"], p["ai_credits_usd"]), (True, None, None))
        self.api.set_gateway(True)
        self.assertEqual(call(self.api, "GET", "/v1/lpc/account", key=self.k)[1]["credits"]["ai_usd"], 5.0)

    def test_signed_out_probe_never_fails(self):
        self.api.set_mode("signed_out")
        st, d, _ = call(self.api, "GET", "/v1/lpc/probe", key=self.k)
        self.assertEqual((st, d["signed_in"], d["refused"]), (200, False, 401))
        self.assertEqual(call(self.api, "GET", "/v1/share/tunnels", key=self.k)[0], 401)
        self.assertEqual(call(self.api, "POST", "/v1/gen/images/generations", {"prompt": "x"}, key=self.k)[1]["kind"], "signed_out")

    def test_key_routes_outside_lpc_allow_are_403(self):
        for m, p in (("POST", "/v1/lpc/account"), ("GET", "/v1/share/tunnels/tn_abc"), ("PUT", "/v1/share/tunnels")):
            st, d, _ = call(self.api, m, p, {} if m != "GET" else None, key=self.k)
            self.assertEqual((st, d["kind"]), (403, "not_for_keys"), (m, p))

    def test_tokens_never_land_in_records(self):
        t = call(self.api, "POST", "/v1/share/tunnels", {"label": "x"}, key=self.k)[1]
        self.assertTrue(t["token"])
        self.assertEqual(self.api.secrets_seen_in(json.dumps(self.api.requests, default=str)), [])
        self.assertEqual(self.api.violations, [])


@unittest.skipUnless(_have_cryptography(), "lp's vault needs the cryptography package (a logicpacks dependency)")
class EndToEnd(unittest.TestCase):
    """Real lpc / lp code in separate processes against the fake in its lpd shape."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="fakelp-parity-")
        self.outputs = []

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def env(self, api, **extra):
        return api.child_env(home=self.home, PYTHONPATH=ROOT, LPC_NO_BROWSER="1", NO_PROXY="127.0.0.1,localhost", **extra)

    def run_py(self, api, args, timeout=120, **extra):
        r = subprocess.run([PY] + list(args), cwd=self.home, env=self.env(api, **extra), capture_output=True, text=True, timeout=timeout)
        self.outputs.append(r.stdout + r.stderr)
        return r

    def login(self, api):
        p = subprocess.Popen([PY, "-m", "lp.lpc.main", "login", "--no-open", "--json"], cwd=self.home, env=self.env(api),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            api.wait_for("POST", "/v1/web/access/device/start", timeout=60)
            api.approve(wait=5)
            out, err = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                p.kill()
        self.outputs.append(out + err)
        self.assertEqual(p.returncode, 0, err)
        return json.loads(out)

    def assert_no_leak(self, api):
        self.assertEqual(api.secrets_seen_in("\n".join(self.outputs)), [])
        self.assertEqual(api.violations, [])

    def test_login_and_whoami_on_lpds_account_answer(self):
        with start_fake_api("ok") as api:
            d = self.login(api)
            self.assertEqual((d["ok"], d["handle"]), (True, "lpqa_fake"))
            self.assertEqual(d["account_keys"], [], "lpd's /v1/lpc/account lists no vault keys")
            self.assertEqual(d["credits"]["studio_usd"], 2.0)
            w = self.run_py(api, ["-m", "lp.lpc.main", "whoami", "--json"])
            self.assertEqual(w.returncode, 0, w.stderr)
            w = json.loads(w.stdout)
            self.assertEqual((w["handle"], w["source"], w["api"]), ("lpqa_fake", "lpc/account", True))
            self.assertEqual(api.find("GET", "/v1/lpc/account")[-1]["status"], 200)
            # the gateway goes away: lpd still answers the account, with AI/Studio credits unknown (null), not 0
            api.set_gateway(False)
            w = self.run_py(api, ["-m", "lp.lpc.main", "whoami", "--json"])
            self.assertEqual(w.returncode, 0, w.stdout + w.stderr)
            w = json.loads(w.stdout)
            self.assertEqual(w["handle"], "lpqa_fake")
            self.assertIsNone(w["credits"]["ai_usd"])
            self.assertIsNone(w["credits"]["studio_usd"])
            self.assertEqual(w["credits"]["gpu_credits"], 30.0)
            # a switched-off key: lpd's plain 401 ({"error": "...", "kind": "invalid_token"}) makes lpc say so
            api.set_gateway(True)
            api.set_mode("signed_out")
            w = json.loads(self.run_py(api, ["-m", "lp.lpc.main", "whoami", "--json"]).stdout)
            self.assertIn("lpc login --force", w["note"])
            self.assertIn("That key is switched off", w["note"])
            self.assert_no_leak(api)

    def test_share_client_mints_beats_and_ends_on_lpds_routes(self):
        with start_fake_api("ok") as api:
            self.login(api)
            r = self.run_py(api, ["-c", SHARE_CLIENT, "My App"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            got = json.loads(r.stdout)
            self.assertRegex(got["id"], r"^st_[a-f0-9]{16}$")
            self.assertRegex(got["hostname"], r"^my-app-[a-f0-9]{6}-lpc\.example\.test$")
            self.assertEqual(got["url"], "https://" + got["hostname"])
            self.assertTrue(got["had_token"])
            t = api._tunnels[got["id"]]
            self.assertEqual((t["state"], t["beats"], t["label"]), ("deleted", 1, "My App"))
            self.assertEqual([(x["method"], x["status"]) for x in api.find(None, "/v1/share/tunnels*")],
                             [("POST", 201), ("POST", 200), ("DELETE", 200)])
            self.assertEqual({x["auth"] for x in api.find(None, "/v1/share/tunnels*")}, {"bearer"})
            self.assert_no_leak(api)

    def test_share_client_degrades_when_lpd_says_no(self):
        with start_fake_api("ok", share_on=False) as api:
            self.login(api)
            r = self.run_py(api, ["-c", SHARE_CLIENT, "x"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout), {"tunnel": None})       # no named tunnel: lpc falls back to a quick tunnel
            self.assertEqual(api.find("POST", "/v1/share/tunnels")[-1]["status"], 503)
            self.assert_no_leak(api)

    def test_lp_gateway_client_through_v1_gen(self):
        with start_fake_api("ok", video_polls=0) as api:
            key = api.mint_key()
            r = self.run_py(api, ["-c", GEN_CLIENT], LOGICPACKS_BASE_URL=api.url + "/v1/gen", LOGICPACKS_API_KEY=key)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            got = json.loads(r.stdout)
            self.assertEqual(got["png"], TINY_PNG.hex())
            self.assertEqual(got["mp4"], TINY_MP4.hex())
            self.assertAlmostEqual(got["charged"], 0.04)
            self.assertEqual(got["states"][-1], "completed")
            gen = api.find(None, "/v1/gen/*")
            self.assertTrue(gen and all(x["status"] == 200 for x in gen), [(x["method"], x["path"], x["status"]) for x in gen])
            self.assertFalse(api.find(None, "/ai/v1/*"), "everything went through lpd's pass-through")
            self.assertTrue(any(x["path"] == "/v1/gen/videos" and x["method"] == "POST" for x in gen))
            # the gateway away: lp's client gets lpd's 503 and says so, nothing is charged
            before = dict(api.credits)
            api.set_gateway(False)
            r = self.run_py(api, ["-c", GEN_CLIENT], LOGICPACKS_BASE_URL=api.url + "/v1/gen", LOGICPACKS_API_KEY=key)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(api.credits, before)
            self.assertEqual(api.find("GET", "/v1/gen/models")[-1]["status"], 503)
            self.assertEqual(api.secrets_seen_in(r.stdout + r.stderr + "\n".join(self.outputs[:-1])), [])
            self.assertEqual(api.violations, [])


SHARE_CLIENT = r"""
import json, sys
from lp.lpc import share
t = share.api_tunnel(sys.argv[1])
if t is None:
    print(json.dumps({"tunnel": None}))
    sys.exit(0)
share.api_beat(t["id"])
share.api_delete(t["id"])
print(json.dumps({"id": t["id"], "hostname": t["hostname"], "url": t["url"], "had_token": bool(t.get("token"))}))
"""

GEN_CLIENT = r"""
import base64, json
from lp import aiapi
img = aiapi.image("a red square", model="fake-image-1")
job = aiapi.video_start("waves", model="fake-video-1", seconds=2)
states = [aiapi.video_state(job["id"])["status"]]
mp4 = aiapi.video_content(job["id"])
print(json.dumps({"png": base64.b64decode(img["b64_json"]).hex(), "charged": img["charged_usd"], "states": states, "mp4": mp4.hex()}))
"""


if __name__ == "__main__":
    unittest.main()
