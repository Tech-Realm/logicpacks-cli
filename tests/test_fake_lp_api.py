"""The fake LogicPacks API (tests/fakes/fake_lp_api.py): every endpoint and mode, plus lp's own login code against it end to end."""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.fakes.fake_lp_api import FAILURE_MODES, IMAGE_PRICES, MODES, SHARE_DOMAIN, TINY_MP4, TINY_PNG, VIDEO_PRICES, FakeLpApi, pointed_at, start_fake_api  # noqa: E402,E501


_NO_AUTO_DEPS = [None]


def setUpModule():
    # lp's vault and signatures need `cryptography` (declared in pyproject). Without it lp would pip-install it mid-test (a network
    # download): fail plainly instead. Checked through lp.deps (its folder first on sys.path, like lp itself): a bare
    # `import cryptography` can find an empty namespace folder, which lp.deps then "repairs" with a pip install.
    _NO_AUTO_DEPS[0] = os.environ.get("LP_NO_AUTO_DEPS")
    os.environ["LP_NO_AUTO_DEPS"] = "1"
    from lp import deps
    deps.activate()
    if not deps.version():
        deps._forget()           # an empty namespace `cryptography` imported before lp's folder was on sys.path
    if not (deps.version() and deps.version() >= deps.MIN):
        raise RuntimeError("tests/test_fake_lp_api.py needs the `cryptography` package (a logicpacks dependency): "
                           "pip install cryptography, or pip install -e . in this repo, or python3 -m lp.deps")


def tearDownModule():
    if _NO_AUTO_DEPS[0] is None:
        os.environ.pop("LP_NO_AUTO_DEPS", None)
    else:
        os.environ["LP_NO_AUTO_DEPS"] = _NO_AUTO_DEPS[0]


def call(url, method="GET", body=None, key=None, headers=None, timeout=10):
    """(status, parsed JSON or raw bytes, headers) without lp's own client code."""
    h = dict(headers or {})
    if key:
        h["Authorization"] = "Bearer " + key
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, code, hd = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        raw, code, hd = e.read(), e.code, e.headers
    try:
        return code, json.loads(raw.decode()), hd
    except (ValueError, UnicodeDecodeError):
        return code, raw, hd


class Modes(unittest.TestCase):
    def test_all_modes_known(self):
        self.assertEqual(MODES, ("ok", "down", "slow", "err5xx", "signed_out", "rate_limited", "expired", "no_credits", "partial"))
        self.assertTrue(set(FAILURE_MODES) <= set(MODES))
        with self.assertRaises(ValueError):
            FakeLpApi(mode="weird")

    def test_ok_health_and_unpacking(self):
        with start_fake_api("ok") as api:
            url, env = api
            self.assertEqual(url, api.url)
            self.assertTrue(url.startswith("http://127.0.0.1:"))
            for k in ("LP_ACCESS_API", "LP_REGISTRY", "LPC_API_BASE", "LPD_API"):
                self.assertEqual(env[k], url)
            self.assertEqual(env["LP_AI_URL"], url + "/ai")
            self.assertEqual(env["LOGICPACKS_BASE_URL"], url + "/ai/v1")
            code, d, _ = call(url + "/v1/health")
            self.assertEqual((code, d["ok"]), (200, True))
            self.assertEqual(api.find("GET", "/v1/health")[0]["status"], 200)

    def test_down_is_connection_refused_and_comes_back(self):
        with start_fake_api("down") as api:
            with self.assertRaises(urllib.error.URLError) as cm:      # Windows retries a refused SYN for ~2 s: room for that
                call(api.url + "/v1/health", timeout=10)
            self.assertIsInstance(cm.exception.reason, ConnectionRefusedError)
            api.set_mode("ok")
            self.assertEqual(call(api.url + "/v1/health")[0], 200)
            api.set_mode("down")
            with self.assertRaises(urllib.error.URLError):
                call(api.url + "/v1/health", timeout=10)
            s = socket.socket()
            try:
                self.assertNotEqual(s.connect_ex(("127.0.0.1", api.port)), 0)
            finally:
                s.close()

    def test_slow_sleeps_and_times_out_a_short_client(self):
        with start_fake_api("slow", slow_s=1.0) as api:
            t0 = time.time()
            self.assertEqual(call(api.url + "/v1/health", timeout=5)[0], 200)
            self.assertGreaterEqual(time.time() - t0, 0.95)
            with self.assertRaises((urllib.error.URLError, socket.timeout, TimeoutError)):
                call(api.url + "/v1/health", timeout=0.3)
            api.set_mode("ok")
            t0 = time.time()
            call(api.url + "/v1/health")
            self.assertLess(time.time() - t0, 0.9)

    def test_slow_then_down_resets_the_open_request(self):
        with start_fake_api("slow", slow_s=5.0) as api:
            box = {}

            def ask():
                t0 = time.time()
                try:
                    box["r"] = call(api.url + "/v1/health", timeout=10)
                except Exception as e:          # noqa: BLE001 - what the client sees is the point
                    box["e"] = e
                box["t"] = time.time() - t0
            th = threading.Thread(target=ask)
            th.start()
            api.wait_for("GET", "/v1/health", timeout=5)
            api.set_mode("down")
            th.join(10)
            self.assertNotIn("r", box, "a request open while the fake went down must not get a 200")
            self.assertIsInstance(box["e"], (urllib.error.URLError, ConnectionError, OSError))
            self.assertLess(box["t"], 4.5)                       # cut off, not answered after the sleep
            self.assertEqual(api.find("GET", "/v1/health")[0]["status"], "reset")

    def test_err5xx(self):
        with start_fake_api("err5xx") as api:
            code, d, _ = call(api.url + "/v1/health")
            self.assertEqual((code, d["error"]["code"]), (500, "fake_5xx"))
            api.set_mode("err5xx", err_code=503)
            self.assertEqual(call(api.url + "/v1/lpc/account", key=api.mint_key())[0], 503)

    def test_signed_out(self):
        with start_fake_api("signed_out") as api:
            k = api.mint_key()
            code, d, _ = call(api.url + "/v1/me", key=k)
            self.assertEqual((code, d["kind"]), (401, "signed_out"))
            code, d, _ = call(api.url + "/v1/lpc/account", key=k)                  # lpd's own shape: plain error + kind
            self.assertEqual((code, d["kind"], d["error"]), (401, "invalid_token", "That key is switched off."))
            self.assertEqual(call(api.url + "/v1/health")[0], 200)                  # the probe still answers
            self.assertEqual(call(api.url + "/v1/gpu/prices")[0], 200)              # public routes too
            code, d, _ = call(api.url + "/v1/web/access/device/start", "POST", {"client": "t"})
            self.assertEqual(code, 200)                                             # signing in again works

    def test_control_routes_switch_modes(self):
        with start_fake_api("ok") as api:
            self.assertEqual(call(api.url + "/__fake/mode", "POST", {"mode": "err5xx"})[0], 200)
            self.assertEqual(call(api.url + "/v1/health")[0], 500)
            self.assertEqual(call(api.url + "/__fake/mode", "POST", {"mode": "ok"})[0], 200)
            self.assertEqual(call(api.url + "/v1/health")[0], 200)
            self.assertEqual(call(api.url + "/__fake/mode", "POST", {"mode": "down"})[0], 400)
            code, d, _ = call(api.url + "/__fake/requests")
            self.assertTrue(all(not r["path"].startswith("/__fake/") for r in d["requests"]))


class FailureModes(unittest.TestCase):
    """rate_limited / expired / no_credits / partial / slow 8 s: what tests/lpc_e2e/test_api_failure_modes.py runs lpc against."""

    def test_rate_limited_429_with_retry_after_in_each_shape(self):
        with start_fake_api("rate_limited", retry_after=12) as api:
            k = api.mint_key()
            for path in ("/v1/health", "/health", "/status/api.json", "/v1/lpc/probe"):        # health checks get through
                self.assertEqual(call(api.url + path)[0], 200, path)
            code, d, h = call(api.url + "/v1/lpc/account", key=k)                              # lpd's shape
            self.assertEqual((code, h["Retry-After"], d["kind"], d["retry_after"]), (429, "12", "rate_limited", 12))
            self.assertIn("Wait 12 s", d["error"])
            code, d, h = call(api.url + "/ai/v1/check", key=k)                                 # the gateway's shape
            self.assertEqual((code, h["Retry-After"], d["error"]["code"], d["error"]["retry_after"]), (429, "12", "rate_limited", 12))
            self.assertEqual(call(api.url + "/v1/gpu/prices")[0], 429)                         # public routes are limited too
            self.assertEqual(call(api.url + "/v1/web/access/device/start", "POST", {"client": "t"})[0], 429)
            self.assertEqual(api.limited, 4)
            self.assertEqual(api.find("GET", "/v1/lpc/account")[-1]["status"], 429)
            api.set_mode("rate_limited", retry_after=3)
            self.assertEqual(call(api.url + "/v1/me", key=k)[2]["Retry-After"], "3")
            api.set_mode("ok")
            self.assertEqual(call(api.url + "/v1/lpc/account", key=k)[0], 200)

    def test_rate_limit_counts_calls_in_a_window(self):
        with start_fake_api("ok", rate_limit=(2, 60)) as api:
            k = api.mint_key()
            self.assertEqual(call(api.url + "/v1/health")[0], 200)                 # not counted
            self.assertEqual(call(api.url + "/v1/me", key=k)[0], 200)
            self.assertEqual(call(api.url + "/v1/credits", key=k)[0], 200)
            code, d, h = call(api.url + "/v1/me", key=k)
            self.assertEqual((code, d["kind"]), (429, "rate_limited"))
            self.assertTrue(1 <= int(h["Retry-After"]) <= 60)
            self.assertEqual(call(api.url + "/v1/health")[0], 200)
            api.rate_limit = None
            self.assertEqual(call(api.url + "/v1/me", key=k)[0], 200)

    def test_expired_401_token_expired_where_a_sign_in_is_needed(self):
        with start_fake_api("expired") as api:
            k = api.mint_key()
            code, d, _ = call(api.url + "/v1/lpc/account", key=k)                  # lpd: plain error + kind
            self.assertEqual((code, d["kind"], d["error"]), (401, "token_expired", "That LogicPacks key has expired."))
            code, d, _ = call(api.url + "/ai/v1/check", key=k)                     # gateway: error.code
            self.assertEqual((code, d["error"]["code"]), (401, "token_expired"))
            self.assertIn("lpc login", d["error"]["message"])
            code, d, _ = call(api.url + "/v1/gen/models", key=k)                   # lpd passes the gateway's refusal through
            self.assertEqual((code, d["error"]["code"]), (401, "token_expired"))
            handle, sk = api.new_identity()
            code, d, _ = call(api.url + "/v1/ledgers", headers=api.sign_headers(handle, sk, "GET", "/v1/ledgers"))
            self.assertEqual((code, d["kind"]), (401, "token_expired"))             # a valid signature is too old as well
            self.assertTrue(d["error"].startswith("signature expired"))
            code, d, _ = call(api.url + "/v1/lpc/probe", key=k)
            self.assertEqual((code, d["refused"], d["signed_in"]), (200, 401, False))
            self.assertEqual(call(api.url + "/v1/gpu/prices")[0], 200)              # public routes answer
            self.assertEqual(call(api.url + "/v1/web/access/device/start", "POST", {"client": "t"})[0], 200)
            api.set_mode("ok")
            self.assertEqual(call(api.url + "/v1/lpc/account", key=k)[0], 200)

    def test_no_credits_zero_balances_and_402_then_back(self):
        with start_fake_api("ok", studio_usd=2.0, gpu_credits=30.0) as api:
            k = api.mint_key()
            api.set_mode("no_credits")
            code, a, _ = call(api.url + "/v1/lpc/account", key=k)
            self.assertEqual(code, 200)
            self.assertEqual({v for v in a["credits"].values() if v is not None}, {0.0})
            self.assertEqual(call(api.url + "/ai/v1/check", key=k)[1]["balance_usd"], 0.0)
            self.assertEqual(call(api.url + "/v1/gpu/credits", key=k)[1]["credits"], 0.0)
            code, d, _ = call(api.url + "/ai/v1/images/generations", "POST", {"prompt": "x"}, key=k)
            self.assertEqual((code, d["error"]["code"]), (402, "out_of_credits"))
            code, d, _ = call(api.url + "/v1/gpu/launch", "POST", {"gpu": "RTX 3060", "minutes": 5, "ssh_key": "ssh-ed25519 AAAA"}, key=k)
            self.assertEqual(code, 402)
            self.assertIn("not enough GPU credits", d["error"])
            self.assertEqual(api.usage, [])
            api.set_mode("ok")                                                   # the real balances come back
            self.assertEqual(api.credits["studio_usd"], 2.0)
            self.assertEqual(call(api.url + "/ai/v1/images/generations", "POST", {"prompt": "x"}, key=k)[0], 200)
        with start_fake_api("no_credits") as api:                                # constructed in the mode: zero from the start
            self.assertEqual(set(api.credits.values()), {0.0})

    def test_partial_outage_health_ok_account_503(self):
        with start_fake_api("partial", retry_after=9) as api:
            k = api.mint_key()
            self.assertEqual(call(api.url + "/v1/health")[0], 200)
            code, d, h = call(api.url + "/v1/lpc/account", key=k)
            self.assertEqual((code, d["kind"], h["Retry-After"]), (503, "unavailable", "9"))
            self.assertEqual(call(api.url + "/ai/v1/check", key=k)[0], 200)      # the rest answers
            self.assertEqual(call(api.url + "/v1/gpu/prices")[0], 200)
            api.set_mode("partial", outage_paths=["/ai/v1/check"])
            self.assertEqual(call(api.url + "/v1/lpc/account", key=k)[0], 200)
            self.assertEqual(call(api.url + "/ai/v1/check", key=k)[0], 503)

    def test_slow_8s_answer(self):
        with start_fake_api("ok") as api:
            api.set_mode("slow", slow_s=8)
            self.assertEqual(api.slow_s, 8.0)
            t0 = time.time()
            with self.assertRaises((urllib.error.URLError, socket.timeout, TimeoutError)):
                call(api.url + "/v1/health", timeout=0.5)
            self.assertLess(time.time() - t0, 3)
            self.assertEqual(call(api.url + "/__fake/requests")[0], 200)         # controls never wait
        # (the server's sleeping handler is woken by stop(): the with block ends at once)

    def test_control_route_sets_failure_modes(self):
        with start_fake_api("ok") as api:
            k = api.mint_key()
            code, d, _ = call(api.url + "/__fake/mode", "POST", {"mode": "rate_limited", "retry_after": 5})
            self.assertEqual((code, d["mode"]), (200, "rate_limited"))
            self.assertEqual(call(api.url + "/v1/me", key=k)[2]["Retry-After"], "5")
            self.assertEqual(call(api.url + "/__fake/mode", "POST", {"mode": "partial", "outage_paths": ["/v1/me"]})[0], 200)
            self.assertEqual(call(api.url + "/v1/me", key=k)[0], 503)
            self.assertEqual(call(api.url + "/__fake/mode", "POST", {"mode": "expired"})[0], 200)
            self.assertEqual(call(api.url + "/v1/me", key=k)[1]["kind"], "token_expired")
            self.assertEqual(call(api.url + "/__fake/mode", "POST", {"mode": "ok"})[0], 200)
            self.assertEqual(call(api.url + "/v1/me", key=k)[0], 200)


class Endpoints(unittest.TestCase):
    def setUp(self):
        self.cm = start_fake_api("ok", video_polls=1, gpu_polls=1)
        self.api = self.cm.__enter__()
        self.u = self.api.url
        self.k = self.api.mint_key()

    def tearDown(self):
        self.cm.__exit__(None, None, None)

    def test_auth_required_and_invalid_key(self):
        self.assertEqual(call(self.u + "/v1/me")[1]["kind"], "not_signed_in")
        code, d, _ = call(self.u + "/v1/me", key="lpk_nope")
        self.assertEqual((code, d["kind"]), (401, "invalid_key"))
        code, d, _ = call(self.u + "/v1/lpc/account", key="lpk_nope")              # lpd: {"error": "...", "kind": "invalid_token"}
        self.assertEqual((code, d["kind"], d["error"]), (401, "invalid_token", "That LogicPacks key is not valid."))
        self.assertTrue(call(self.u + "/v1/lpc/account")[1]["error"].startswith("no key or token sent"))
        r = self.api.find("GET", "/v1/lpc/account")[-2]
        self.assertEqual(r["auth"], "invalid")
        self.assertEqual(r["headers"]["Authorization"], "<other>")

    def test_verify_sigs_off_accepts_any_signature(self):
        junk = {"X-LP-User": "lpqa_fake", "X-LP-Time": "1", "X-LP-Sig": "sig"}
        self.assertEqual(call(self.u + "/v1/ledgers", headers=junk)[0], 401)          # default: verified
        with start_fake_api("ok", verify_sigs=False) as loose:
            self.assertEqual(call(loose.url + "/v1/ledgers", headers=junk)[0], 200)

    def test_records_never_hold_the_key(self):
        call(self.u + "/v1/me", key=self.k)
        r = self.api.find("GET", "/v1/me")[0]
        self.assertEqual(r["headers"]["Authorization"], "Bearer <key #1>")
        self.assertEqual(self.api.secrets_seen_in(json.dumps(self.api.requests)), [])
        self.assertEqual(self.api.secrets_seen_in("x " + self.k), [self.k])

    def test_secret_in_query_is_refused(self):
        for q in ("?key=" + self.k, "?token=abcdefgh", "?x=lpk_" + "a" * 20, "?api_key=sk-12345678abc", "?q=" + self.k):  # gitleaks:allow (fake test key)
            code, d, _ = call(self.u + "/v1/me" + q, key=self.k)
            self.assertEqual((code, d["error"]["code"]), (400, "secret_in_query"), q)
        self.assertEqual(len(self.api.violations), 5)
        self.assertEqual(call(self.u + "/v1/account/usage?by=day&days=30", key=self.k)[0], 200)    # ordinary params pass
        self.assertEqual(len(self.api.violations), 5)

    def test_device_flow_by_hand(self):
        code, d, _ = call(self.u + "/v1/web/access/device/start", "POST", {"client": "box (linux)"})
        self.assertEqual(code, 200)
        self.assertTrue(d["device_code"].startswith("lpdc_"))
        self.assertIn(d["user_code"], d["verify_url"])
        poll = lambda: call(self.u + "/v1/web/access/device/poll", "POST", {"device_code": d["device_code"]})
        self.assertEqual(poll()[1], {"status": "pending"})
        self.assertEqual(self.api.approve(d["user_code"]), [d["user_code"]])
        code, r, _ = poll()
        self.assertEqual((code, r["status"], r["handle"]), (200, "approved", "lpqa_fake"))
        self.assertTrue(r["secret"].startswith("lpk_fake"))
        self.assertEqual(poll()[0], 410)                                    # a code is used once
        self.assertEqual(call(self.u + "/v1/me", key=r["secret"])[1]["handle"], "lpqa_fake")
        # deny, unknown code
        code, d2, _ = call(self.u + "/v1/web/access/device/start", "POST", {"client": "c"})
        self.api.deny(d2["user_code"])
        self.assertEqual(call(self.u + "/v1/web/access/device/poll", "POST", {"device_code": d2["device_code"]})[0], 403)
        self.assertEqual(call(self.u + "/v1/web/access/device/poll", "POST", {"device_code": "lpdc_x"})[0], 404)
        with self.assertRaises(AssertionError):
            self.api.approve(wait=0.05)
        # approve through the control route (a test that drives a child process)
        code, d3, _ = call(self.u + "/v1/web/access/device/start", "POST", {"client": "c"})
        self.assertEqual(call(self.u + "/__fake/approve", "POST", {"user_code": d3["user_code"]})[1]["approved"], [d3["user_code"]])

    def test_revoke_self(self):
        self.assertEqual(call(self.u + "/v1/web/access/keys/revoke-self", "POST", {}, key=self.k)[1], {"ok": True})
        self.assertEqual(call(self.u + "/v1/me", key=self.k)[0], 401)

    def test_whoami_account_credits_usage(self):
        code, a, _ = call(self.u + "/v1/lpc/account", key=self.k)
        self.assertEqual(code, 200)
        self.assertEqual(a["handle"], "lpqa_fake")
        self.assertEqual(a["ai_base"], self.u + "/ai/v1")
        self.assertEqual(set(a["credits"]), {"ai_usd", "studio_usd", "gpu_credits", "compute_credits"})
        self.assertTrue(all(k["placeholder"].startswith("lp_sealed_") for k in a["keys"]))
        self.assertEqual(self.api.secrets_seen_in(json.dumps(a)), [])
        self.assertEqual(call(self.u + "/v1/me", key=self.k)[1]["handle"], "lpqa_fake")
        self.assertEqual(call(self.u + "/v1/credits", key=self.k)[1]["credits"], 30.0)
        code, c, h = call(self.u + "/ai/v1/check", key=self.k)
        self.assertEqual((c["account"], c["balance_usd"]), ("lpqa_fake", 5.0))
        self.assertEqual(h["X-LP-Balance-USD"], "5.0")
        for p in ("/v1/account/me", "/ai/v1/account/me"):
            self.assertEqual(call(self.u + p, key=self.k)[1]["credits"]["studio_usd"], 2.0)
        call(self.u + "/ai/v1/images/generations", "POST", {"prompt": "a cat"}, key=self.k)
        u = call(self.u + "/ai/v1/account/usage?days=30", key=self.k)[1]
        self.assertEqual(u["rows"][0]["kind"], "studio_usd")
        self.assertAlmostEqual(u["total_usd"], 0.04)
        self.api.lpc_account = False                    # the API before lpd adds /v1/lpc/account
        self.assertEqual(call(self.u + "/v1/lpc/account", key=self.k)[0], 404)

    def test_vault_names_only_and_placeholder_resolution(self):
        ph = self.api.add_vault_key("OPENAI_API_KEY", "sk-" + "x" * 30, provider="openai", hosts=["api.openai.com"])
        code, d, _ = call(self.u + "/v1/lpc/vault/keys", key=self.k)
        self.assertEqual(sorted(x["name"] for x in d["keys"]), ["OPENAI_API_KEY", "SHOP_API_KEY"])
        self.assertEqual(self.api.secrets_seen_in(json.dumps(d)), [])
        code, t, _ = call(self.u + "/v1/lpc/vault/resolve", "POST", {"placeholder": ph, "host": "api.openai.com"}, key=self.k)
        self.assertEqual((code, t["name"]), (200, "OPENAI_API_KEY"))
        self.assertTrue(t["ticket"].startswith("lpt_"))
        self.assertEqual(self.api.secrets_seen_in(json.dumps(t)), [])
        code, e, _ = call(self.u + "/v1/lpc/vault/resolve", "POST", {"placeholder": ph, "host": "evil.example"}, key=self.k)
        self.assertEqual((code, e["error"]["code"]), (403, "host_not_allowed"))
        self.assertEqual(call(self.u + "/v1/lpc/vault/resolve", "POST", {"placeholder": "lp_sealed_no"}, key=self.k)[0], 404)
        code, t2, _ = call(self.u + "/v1/tickets", "POST", {"key": "OPENAI_API_KEY", "host": "api.openai.com"}, key=self.k)
        self.assertEqual(code, 200)
        # keyd-style relay: the placeholder goes out, the upstream gets the value; the answer never carries it
        code, r, _ = call(self.u + "/v1/relay", "POST", {"ticket": t2["ticket"], "method": "GET", "url": "https://api.openai.com/v1/models",
                                                       "headers": [["Authorization", "Bearer " + ph]], "body": ""}, key=self.k)
        self.assertEqual((code, r["substituted"]), (200, True))
        self.assertEqual(self.api.relayed[-1]["headers"][0][1], "Bearer sk-" + "x" * 30)
        self.assertEqual(self.api.secrets_seen_in(json.dumps(r)), [])
        self.assertEqual(self.api.find("POST", "/v1/relay")[0]["body"]["bytes"] > 0, True)   # relay bodies are not recorded
        code, r, _ = call(self.u + "/v1/relay", "POST", {"ticket": t2["ticket"], "url": "https://evil.example/", "headers": []}, key=self.k)
        self.assertEqual(code, 403)
        self.assertEqual(call(self.u + "/v1/relay", "POST", {"ticket": "lpt_bad", "url": "https://api.openai.com/"}, key=self.k)[0], 403)

    def test_gen_image_and_video(self):
        code, m, _ = call(self.u + "/ai/v1/models", key=self.k)
        self.assertEqual({x["kind"] for x in m["data"]}, {"chat", "image", "video"})
        # the real gateway's shape: media prices keyed by resolution, the default one of them (lp/studio.py estimate() needs it)
        media = {x["kind"]: x for x in m["data"] if x["kind"] != "chat"}
        self.assertEqual((media["image"]["price_usd"], media["image"]["unit"]), (IMAGE_PRICES, "image"))
        self.assertEqual((media["video"]["price_usd"], media["video"]["unit"]), (VIDEO_PRICES, "second"))
        for x in media.values():
            self.assertIn(x["default_resolution"], x["price_usd"])
        from lp import studio
        with mock.patch.object(studio, "catalog", return_value={}):
            ms = studio.merge(m["data"])
            self.assertEqual(studio.estimate("image", models=ms)["resolution"], "1K")
            self.assertEqual(studio.estimate("video", seconds=4, models=ms)["resolution"], "720p")
        code, d, h = call(self.u + "/ai/v1/images/generations", "POST", {"prompt": "a cat", "model": "fake-image-1"}, key=self.k)
        self.assertEqual(code, 200)
        self.assertEqual(base64.b64decode(d["data"][0]["b64_json"]), TINY_PNG)
        self.assertEqual(h["X-LP-Charged-USD"], "0.04")
        code, d, _ = call(self.u + "/ai/v1/images/generations", "POST", {"prompt": "a dog", "response_format": "url"}, key=self.k)
        code, png, hd = call(d["data"][0]["url"], key=self.k)
        self.assertEqual((png[:8], hd["Content-Type"]), (b"\x89PNG\r\n\x1a\n", "image/png"))
        self.assertEqual(call(self.u + "/ai/v1/images/generations", "POST", {"prompt": " "}, key=self.k)[0], 400)
        code, e, _ = call(self.u + "/ai/v1/images/generations", "POST", {"prompt": "x", "resolution": "4K"}, key=self.k)
        self.assertEqual((code, e["error"]["code"]), (400, "bad_resolution"))
        code, d, h = call(self.u + "/ai/v1/images/generations", "POST", {"prompt": "big", "resolution": "2K"}, key=self.k)
        self.assertEqual((code, h["X-LP-Charged-USD"]), (200, "0.08"))
        code, j, h = call(self.u + "/ai/v1/videos", "POST", {"prompt": "waves", "seconds": 4}, key=self.k)
        self.assertEqual((code, j["status"]), (200, "queued"))
        vid = j["id"]
        self.assertEqual(call(self.u + "/ai/v1/videos/%s/content" % vid, key=self.k)[0], 409)
        self.assertEqual(call(self.u + "/ai/v1/videos/" + vid, key=self.k)[1]["status"], "in_progress")
        done = call(self.u + "/ai/v1/videos/" + vid, key=self.k)[1]
        self.assertEqual(done["status"], "completed")
        code, mp4, hd = call(done["content_url"], key=self.k)
        self.assertEqual((code, mp4, hd["Content-Type"]), (200, TINY_MP4, "video/mp4"))
        self.assertEqual(mp4[4:8], b"ftyp")
        self.assertEqual([x["id"] for x in call(self.u + "/ai/v1/videos?limit=5", key=self.k)[1]["data"]], [vid])
        self.assertEqual(call(self.u + "/ai/v1/videos/vid_nope", key=self.k)[0], 404)
        self.assertAlmostEqual(self.api.credits["studio_usd"], 2.0 - 0.04 - 0.04 - 0.08 - 0.2)
        self.api.credits["studio_usd"] = 0.01
        code, e, _ = call(self.u + "/ai/v1/images/generations", "POST", {"prompt": "x"}, key=self.k)
        self.assertEqual((code, e["error"]["code"]), (402, "out_of_credits"))

    def test_gpu_pool(self):
        code, p, _ = call(self.u + "/v1/gpu/prices")                # public, no key
        self.assertEqual(code, 200)
        self.assertIn("RTX 4090", [r["gpu"] for r in p["models"]])
        self.assertFalse(call(self.u + "/v1/gpu/config")[1]["previews"])
        self.assertEqual(call(self.u + "/v1/gpu/credits", key=self.k)[1]["credits"], 30.0)
        bad = [({"gpu": "RTX 9999", "minutes": 10, "ssh_key": "ssh-ed25519 AAA"}, 400),
               ({"gpu": "H100 SXM", "minutes": 10, "ssh_key": "ssh-ed25519 AAA"}, 409),
               ({"gpu": "RTX 4090", "minutes": 500, "ssh_key": "ssh-ed25519 AAA"}, 400),
               ({"gpu": "RTX 4090", "minutes": 10}, 400)]
        for body, want in bad:
            self.assertEqual(call(self.u + "/v1/gpu/launch", "POST", body, key=self.k)[0], want, body)
        code, l, _ = call(self.u + "/v1/gpu/launch", "POST", {"gpu": "RTX 4090", "minutes": 15, "ssh_key": "ssh-ed25519 AAA t",
                                                             "can_wait": True}, key=self.k)
        self.assertEqual((code, l["state"]), (200, "starting"))
        self.assertAlmostEqual(self.api.credits["gpu_credits"], 30.0 - 10.0)
        lid = l["id"]
        self.assertEqual(call(self.u + "/v1/gpu/launch/" + lid, key=self.k)[1]["state"], "starting")
        run = call(self.u + "/v1/gpu/launch/" + lid, key=self.k)[1]
        self.assertEqual((run["state"], run["ssh"]), ("running", "ssh -p 2222 root@127.0.0.1"))
        self.assertEqual([x["id"] for x in call(self.u + "/v1/gpu/launch", key=self.k)[1]["launches"]], [lid])
        self.assertTrue(call(self.u + "/v1/gpu/launch/%s/stop" % lid, "POST", {}, key=self.k)[1]["ok"])
        gone = call(self.u + "/v1/gpu/launch/" + lid, key=self.k)[1]
        self.assertEqual((gone["state"], gone["end_reason"]), ("destroyed", "stopped by you"))
        self.assertEqual(call(self.u + "/v1/gpu/launch/gl_nope", key=self.k)[0], 404)
        other = self.api.mint_key(handle="lpqa_other")
        self.assertEqual(call(self.u + "/v1/gpu/launch/" + lid, key=other)[0], 404)       # not someone else's
        self.api.credits["gpu_credits"] = 1.0
        self.assertEqual(call(self.u + "/v1/gpu/launch", "POST", {"gpu": "RTX 4090", "minutes": 60, "ssh_key": "ssh-ed25519 A"},
                              key=self.k)[0], 402)

    def test_share_tunnel_mint(self):
        code, t, _ = call(self.u + "/v1/share/tunnels", "POST", {"label": "My App!"}, key=self.k)
        self.assertEqual(code, 201)                                  # lpd mtunnel.py answers a mint with 201
        self.assertTrue(t["hostname"].startswith("my-app-") and t["hostname"].endswith("-lpc.example.test"))
        self.assertEqual(t["url"], "https://" + t["hostname"])
        self.assertTrue(t["token"])
        self.assertEqual(self.api.secrets_seen_in(json.dumps(self.api.requests)), [])
        b = call(self.u + "/v1/share/tunnels/%s/beat" % t["id"], "POST", {}, key=self.k)[1]
        self.assertEqual((b["ok"], b["id"]), (True, t["id"]))
        other = self.api.mint_key(handle="lpqa_other")
        self.assertEqual(call(self.u + "/v1/share/tunnels/" + t["id"], "DELETE", key=other)[0], 404)
        self.assertEqual(call(self.u + "/v1/share/tunnels/" + t["id"], "DELETE", key=self.k)[1], {"ok": True, "id": t["id"], "deleted": True})
        self.assertEqual(call(self.u + "/v1/share/tunnels/" + t["id"], "DELETE", key=self.k)[1]["deleted"], True)   # idempotent

    def test_share_through_lp_registry_client(self):
        from lp import client
        reg = client.Registry(base=self.u, timeout=5)
        t = reg.request("POST", "/v1/share/tunnels", {"label": "demo"}, bearer=self.k)
        self.assertTrue(t["hostname"].endswith("-lpc.example.test"))
        self.assertEqual(reg.request("DELETE", "/v1/share/tunnels/" + t["id"], bearer=self.k)["ok"], True)

    def test_spaces_notes_sync(self):
        # lp's signed registry calls (X-LP-Sig) are verified like the registry does
        handle, sk = self.api.new_identity()
        body = {"slug": "main", "title": "Main"}
        raw = json.dumps(body).encode()
        signed = FakeLpApi.sign_headers(handle, sk, "POST", "/v1/ledgers", raw)
        forged = dict(signed, **{"X-LP-Sig": FakeLpApi.sign_headers(handle, sk, "POST", "/v1/ledgers", b"{}")["X-LP-Sig"]})
        self.assertEqual(call(self.u + "/v1/ledgers", "POST", body, headers=forged)[0], 401)       # signed another body
        old = FakeLpApi.sign_headers(handle, sk, "POST", "/v1/ledgers", raw, ts=int(time.time()) - 3600)
        self.assertEqual(call(self.u + "/v1/ledgers", "POST", body, headers=old)[1]["error"],
                         "signature time outside the allowed window")
        stranger = FakeLpApi.sign_headers("lpqa_nobody", sk, "POST", "/v1/ledgers", raw)
        self.assertIn("unknown user", call(self.u + "/v1/ledgers", "POST", body, headers=stranger)[1]["error"])
        bad = {"X-LP-User": handle, "X-LP-Time": str(int(time.time())), "X-LP-Sig": "sig"}
        self.assertEqual(call(self.u + "/v1/ledgers", "POST", body, headers=bad)[0], 401)
        self.assertEqual(self.api.find("POST", "/v1/ledgers")[-1]["auth"], "badsig")
        self.assertEqual(call(self.u + "/v1/ledgers", "POST", body, headers=signed)[0], 200)
        q = "/v1/ledgers/lpqa_fake/main/files?since=0"            # the query string is part of what is signed
        self.assertEqual(call(self.u + q, headers=FakeLpApi.sign_headers(handle, sk, "GET", q))[0], 200)
        self.assertEqual(call(self.u + q, headers=FakeLpApi.sign_headers(handle, sk, "GET", q.split("?")[0]))[0], 401)
        self.assertEqual(call(self.u + "/v1/ledgers", "POST", {"slug": "main"}, key=self.k)[0], 409)
        self.assertEqual(call(self.u + "/v1/ledgers", "POST", {"slug": "Bad Slug"}, key=self.k)[0], 400)
        ls = call(self.u + "/v1/ledgers", key=self.k)[1]
        self.assertEqual([x["id"] for x in ls["own"]], ["lpqa_fake/main"])
        base = self.u + "/v1/ledgers/lpqa_fake/main"
        self.assertEqual(call(base, key=self.k)[1]["role"], "owner")
        push = call(base + "/files", "PUT", {"files": [{"path": "a.md", "text": "# A\n", "base": None},
                                                       {"path": "b.md", "text": "# B\n", "base": None},
                                                       {"path": "../x.md", "text": "no"}], "delete": []}, key=self.k)[1]
        self.assertEqual([w["path"] for w in push["written"]], ["a.md", "b.md"])
        self.assertEqual([c["path"] for c in push["conflicts"]], ["../x.md"])
        sha_a = push["written"][0]["sha"]
        pull = call(base + "/files?since=0", key=self.k)[1]
        self.assertEqual((pull["seq"], pull["role"], [f["path"] for f in pull["files"]]), (2, "owner", ["a.md", "b.md"]))
        # stale base -> conflict; right base -> written; delete
        r = call(base + "/files", "PUT", {"files": [{"path": "a.md", "text": "# A2\n", "base": "stale"}]}, key=self.k)[1]
        self.assertEqual(([w for w in r["written"]], r["conflicts"][0]["path"]), ([], "a.md"))
        r = call(base + "/files", "PUT", {"files": [{"path": "a.md", "text": "# A2\n", "base": sha_a}],
                                         "delete": [{"path": "b.md", "base": push["written"][1]["sha"]}]}, key=self.k)[1]
        self.assertEqual(len(r["written"]), 2)
        pull = call(base + "/files?since=2", key=self.k)[1]
        self.assertEqual(sorted((f["path"], f["deleted"]) for f in pull["files"]), [("a.md", False), ("b.md", True)])
        self.assertEqual(call(base, key=self.k)[1]["notes"], 1)
        other = self.api.mint_key(handle="lpqa_other")
        self.assertEqual(call(base + "/files?since=0", key=other)[0], 404)          # private: not shared
        self.assertEqual(call(base, "DELETE", key=self.k)[1], {"ok": True})
        self.assertEqual(call(base, key=self.k)[0], 404)


class ClaimOwnerCheck(unittest.TestCase):
    """POST /v1/users in the fake follows the registry's owner check (registry/server.py users_owner_check, lpc/wf-registry-users-owner-check)."""

    def setUp(self):
        self.cm = start_fake_api("ok")
        self.api = self.cm.__enter__()

    def tearDown(self):
        self.cm.__exit__(None, None, None)

    def claim(self, sk, handle, as_=None, key=None, auth=None):
        from lp import ed25519
        pub = base64.urlsafe_b64encode(ed25519.public_key(sk)).decode().rstrip("=")
        raw = json.dumps({"handle": handle, "pubkey": pub}).encode()
        h = FakeLpApi.sign_headers(handle if as_ is None else as_, sk, "POST", "/v1/users", raw)
        if as_ == "":
            h.pop("X-LP-User")
        if auth:
            h["Authorization"] = auth
        code, d, _ = call(self.api.url + "/v1/users", "POST", {"handle": handle, "pubkey": pub}, key=key, headers=h)
        return code, d

    def key(self):
        from lp import ed25519
        return ed25519.generate()[0]

    def test_local_localhost_me_reserved(self):
        for h in ("local", "localhost"):
            code, d = self.claim(self.key(), h)
            self.assertEqual(code, 400)
            self.assertIn("reserved", d["error"])
            self.assertFalse(call(self.api.url + "/v1/handles/check?handle=" + h)[1]["available"])
        self.assertEqual(self.claim(self.key(), "me")[0], 400)
        self.assertEqual(self.api.handles(), [])

    def test_signed_as_another_handle_is_refused(self):
        sk = self.key()
        code, d = self.claim(sk, "lpqa_b", as_="lpqa_a")
        self.assertEqual((code, d["kind"]), (403, "not_owner"))
        self.assertEqual(self.api.handles(), [])
        self.assertEqual(self.claim(sk, "lpqa_b", as_="")[0], 200)          # no X-LP-User: fine, like the registry

    def test_a_key_that_signs_as_a_makes_no_b_without_bs_account_key(self):
        sk = self.key()
        self.assertEqual(self.claim(sk, "lpqa_a")[0], 200)
        self.assertEqual(self.claim(sk, "lpqa_a")[0], 200)                  # again: idempotent
        code, d = self.claim(sk, "lpqa_b")
        self.assertEqual((code, d["kind"], d["signs_as"]), (403, "not_owner", "lpqa_a"))
        code, d = self.claim(sk, "lpqa_b", key=self.api.mint_key(handle="lpqa_a"))       # a's account key is not b's
        self.assertEqual((code, d["kind"]), (403, "not_owner"))
        self.assertEqual(self.claim(sk, "lpqa_b", key=self.api.mint_key(handle="lpqa_b"))[0], 200)
        self.assertEqual(self.api.handles(), ["lpqa_a", "lpqa_b"])

    def test_bad_account_key_and_taken_handle(self):
        code, d = self.claim(self.key(), "lpqa_c", auth="Bearer lpk_nope")
        self.assertEqual((code, d["kind"]), (401, "relogin"))
        self.api.new_identity("lpqa_c")
        code, d = self.claim(self.key(), "lpqa_c", key=self.api.mint_key(handle="lpqa_c"))   # the key never skips the approval
        self.assertEqual(code, 409)
        self.assertIn("lp device approve", d["error"])


class LpClientsAgainstFake(unittest.TestCase):
    """lp's own client code (login, gateway, studio-style media) pointed at the fake in this process."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="fakelp-")
        self.cm = start_fake_api("ok", video_polls=1)
        self.api = self.cm.__enter__()
        self.pt = pointed_at(self.api, home=os.path.join(self.home, ".logicpacks"))
        self.pt.__enter__()

    def tearDown(self):
        self.pt.__exit__(None, None, None)
        self.cm.__exit__(None, None, None)
        shutil.rmtree(self.home, ignore_errors=True)

    def test_lplogin_start_wait_store_and_logout(self):
        from lp import lplogin
        self.assertEqual(lplogin.API, self.api.url)
        d = lplogin.start()
        self.assertIn(d["user_code"], d["verify_url"])
        threading.Timer(0.3, lambda: self.api.approve(d["user_code"])).start()
        r = lplogin.wait(d)
        self.assertEqual(r["handle"], "lpqa_fake")
        self.assertNotIn("secret", r)
        key = lplogin.stored_key()
        self.assertTrue(key and key.startswith("lpk_fake"))
        self.assertEqual(self.api.keys()[0]["handle"], "lpqa_fake")
        # the stored key works for the gateway client lp uses for credits
        from lp import credits
        self.assertEqual(credits.call("GET", "/v1/check", token=key)["account"], "lpqa_fake")
        # media through lp's shared gateway client (the SDK's): picture + video job to the end
        from lp import aiapi
        aiapi.use_opener(None)
        g = aiapi.gateway(fresh=True)
        g.resolve()
        self.assertEqual(g.base, self.api.url + "/ai/v1")
        img = aiapi.image("a red square", model="fake-image-1")
        self.assertEqual(base64.b64decode(img["b64_json"]), TINY_PNG)
        self.assertAlmostEqual(img["charged_usd"], 0.04)
        job = aiapi.video_start("waves", model="fake-video-1", seconds=2)
        self.assertEqual(aiapi.video_state(job["id"])["status"], "in_progress")
        self.assertEqual(aiapi.video_state(job["id"])["status"], "completed")
        self.assertEqual(aiapi.video_content(job["id"]), TINY_MP4)
        # logout switches the key off on the fake (revoke-self) and forgets it here
        import argparse
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            lplogin.logout(argparse.Namespace())
        self.assertIsNone(lplogin.stored_key())
        self.assertTrue(self.api.keys()[0]["revoked"])
        self.assertEqual(self.api.find("POST", "/v1/web/access/keys/revoke-self")[0]["status"], 200)

    def test_lplogin_says_plainly_when_down(self):
        from lp import lplogin
        from lp.util import LpError
        self.api.set_mode("down")
        with self.assertRaises(LpError) as cm:
            lplogin.start()
        self.assertIn("cannot reach 127.0.0.1", str(cm.exception))

    def test_lplogin_err5xx(self):
        from lp import lplogin
        from lp.util import LpError
        self.api.set_mode("err5xx")
        with self.assertRaises(LpError) as cm:
            lplogin.start()
        self.assertIn("LogicPacks sign-in", str(cm.exception))


class LoginEndToEnd(unittest.TestCase):
    """The real `lp login` command (python -m lp) in a child process, approved through the fake, then `lp whoami`."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="fakelp-e2e-")

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def run_lp(self, api, *args, timeout=60):
        return subprocess.run([sys.executable, "-m", "lp"] + list(args), cwd=ROOT, env=api.child_env(home=self.home),
                              capture_output=True, text=True, timeout=timeout)

    def test_login_then_whoami(self):
        with start_fake_api("ok") as api:
            p = subprocess.Popen([sys.executable, "-m", "lp", "login", "--no-browser", "--json"], cwd=ROOT,
                                 env=api.child_env(home=self.home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                api.wait_for("POST", "/v1/web/access/device/start", timeout=30)
                api.approve(wait=5)
                out, err = p.communicate(timeout=60)
            finally:
                if p.poll() is None:
                    p.kill()
            self.assertEqual(p.returncode, 0, err)
            # `lp login --json` (lp's own CLI, older than lpc) prints the link line on stdout before the JSON: that is lp's
            # behaviour, not a contract. `lpc login --json` is pure JSON on stdout (LpcEndToEnd checks that strictly).
            d = json.loads(out[out.index("{"):])
            self.assertEqual((d["ok"], d["handle"]), (True, "lpqa_fake"))
            self.assertEqual(api.secrets_seen_in(out + err), [])        # the key is never printed
            self.assertGreaterEqual(len(api.find("POST", "/v1/web/access/device/poll")), 1)
            w = self.run_lp(api, "whoami", "--json")
            self.assertEqual(w.returncode, 0, w.stderr)
            self.assertIn("lpqa_fake", w.stdout)
            self.assertEqual(api.secrets_seen_in(w.stdout + w.stderr), [])
            self.assertTrue(api.find("GET", "/v1/me") and api.find("GET", "/v1/me")[-1]["auth"] == "bearer")
            self.assertEqual(api.violations, [])

    def test_agent_flow_start_finish(self):
        with start_fake_api("ok") as api:
            s = self.run_lp(api, "login", "--start")
            self.assertEqual(s.returncode, 0, s.stderr)
            code = json.loads(s.stdout)["user_code"]
            threading.Timer(0.5, lambda: api.approve(code)).start()
            f = self.run_lp(api, "login", "--finish", "--json")
            self.assertEqual(f.returncode, 0, f.stderr)
            self.assertEqual(json.loads(f.stdout)["handle"], "lpqa_fake")

    def test_login_api_down_is_plain_json_error(self):
        with start_fake_api("down") as api:
            r = self.run_lp(api, "login", "--start")
            self.assertNotEqual(r.returncode, 0)
            d = json.loads(r.stdout)
            self.assertFalse(d["ok"])
            self.assertIn("cannot reach", d["error"])


SEED_IDENTITY = r"""
import sys
from lp import client, util
h, sk, pk = client.identity(create=True, device=True)      # what `lp login --handle` keeps: a signing key in the local vault
c = util.config()
c["handle"] = sys.argv[1]
util.save_config(c)
print(client.b64e(pk))
"""


class LpcEndToEnd(unittest.TestCase):
    """The real `lpc` (python -m lp.lpc.main, separate processes) against the fake: login, whoami, gen image/video, spaces/notes,
    and the degrade paths (API down, signed out, 5xx). Every stdout is one JSON object; no fake secret is ever printed."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="fakelp-lpc-")
        self.outputs = []

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def env(self, api):
        return api.child_env(home=self.home, PYTHONPATH=ROOT, LPC_NO_BROWSER="1", NO_PROXY="127.0.0.1,localhost")

    def lpc(self, api, *args, timeout=120):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=self.home, env=self.env(api),
                           capture_output=True, text=True, timeout=timeout)
        self.outputs.append(r.stdout + r.stderr)
        return r

    def js(self, r):
        return json.loads(r.stdout)                 # strict: the whole stdout is one JSON object

    def login(self, api):
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "login", "--no-open", "--json"], cwd=self.home, env=self.env(api),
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

    def test_login_whoami_gen_image_and_video(self):
        with start_fake_api("ok", video_polls=0, account_vault_keys=True) as api:     # the registry-grant path: keys listed
            d = self.login(api)
            self.assertEqual((d["ok"], d["handle"], d["exit_code"]), (True, "lpqa_fake", 0))
            self.assertEqual(d["credits"]["studio_usd"], 2.0)
            self.assertEqual(d["account_keys"], ["SHOP_API_KEY"])
            w = self.lpc(api, "whoami", "--json")
            self.assertEqual(w.returncode, 0, w.stderr)
            w = self.js(w)
            self.assertEqual((w["handle"], w["source"], w["api"]), ("lpqa_fake", "lpc/account", True))
            self.assertTrue(api.find("GET", "/v1/lpc/account"))
            png = os.path.join(self.home, "red.png")
            r = self.lpc(api, "gen", "image", "a red square", "--json", "-o", png)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            g = self.js(r)
            self.assertEqual((g["ok"], g["model"], g["resolution"], g["file"]), (True, "fake-image-1", "1K", png))
            with open(png, "rb") as f:
                self.assertEqual(f.read(), TINY_PNG)
            req = api.find("POST", "/ai/v1/images/generations")[-1]
            self.assertEqual((req["auth"], req["body"]["resolution"], req["status"]), ("bearer", "1K", 200))
            mp4 = os.path.join(self.home, "waves.mp4")
            r = self.lpc(api, "gen", "video", "waves", "--json", "-o", mp4)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            v = self.js(r)
            self.assertEqual((v["status"], v["model"], v["resolution"], v["seconds"]), ("completed", "fake-video-1", "720p", 4))
            with open(mp4, "rb") as f:
                self.assertEqual(f.read(), TINY_MP4)
            self.assertAlmostEqual(api.credits["studio_usd"], 2.0 - IMAGE_PRICES["1K"] - VIDEO_PRICES["720p"] * 4)
            # a resolution the model does not list: refused before anything is sent or charged
            n = len(api.find("POST", "/ai/v1/images/generations"))
            r = self.lpc(api, "gen", "image", "x", "--size", "4K", "--json", "-o", os.path.join(self.home, "no.png"))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("1K / 2K", self.js(r)["error"]["message"])
            self.assertEqual(len(api.find("POST", "/ai/v1/images/generations")), n)
            self.assert_no_leak(api)

    def test_degrade_down_signed_out_5xx(self):
        with start_fake_api("ok") as api:
            self.login(api)
            api.set_mode("down")
            w = self.lpc(api, "whoami", "--json")
            self.assertEqual(w.returncode, 0, w.stderr)
            w = self.js(w)
            self.assertEqual((w["handle"], w["api"]), ("lpqa_fake", False))          # the cached account, said plainly
            self.assertIn("not answering", w["note"])
            r = self.lpc(api, "gen", "image", "x", "--json", "-o", os.path.join(self.home, "down.png"))
            self.assertEqual(r.returncode, 4, r.stdout + r.stderr)      # api_unavailable: signed in, credits off (OFF-09/11)
            self.assertIn("not answering", self.js(r)["error"]["message"])
            api.set_mode("signed_out")
            w = self.js(self.lpc(api, "whoami", "--json"))
            self.assertIn("lpc login --force", w["note"])
            api.set_mode("err5xx")
            r = self.lpc(api, "login", "--start", "--json")
            self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
            self.assertEqual(self.js(r)["error"]["code"], "api_unavailable")
            self.assert_no_leak(api)

    def seed_identity(self, api, register=True):
        r = subprocess.run([sys.executable, "-c", SEED_IDENTITY, "lpqa_fake"], cwd=self.home, env=self.env(api), capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        if register:
            api.add_identity("lpqa_fake", r.stdout.strip())

    def test_spaces_and_notes_sync_with_real_signatures(self):
        with start_fake_api("ok") as api:
            self.seed_identity(api)
            r = self.lpc(api, "spaces", "new", "demo", "--sync", "--json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((self.js(r)["space"], self.js(r)["synced"]), ("lpqa_fake/demo", True))
            r = self.lpc(api, "note", "new", "Hello", "--body", "hi there", "--space", "lpqa_fake/demo", "--json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.js(r)["sync"], "ok")
            r = self.lpc(api, "spaces", "ls", "--json", "--refresh")
            self.assertEqual(r.returncode, 0, r.stderr)
            ls = self.js(r)
            self.assertEqual((ls["api"], ls["signed_in"], ls["handle"]), ("online", True, "lpqa_fake"))
            demo = next(x for x in ls["spaces"] if x["id"] == "lpqa_fake/demo")
            self.assertEqual((demo["role"], demo["remote_notes"]), ("owner", 1))
            ledger = api._ledgers["lpqa_fake/demo"]
            self.assertIn("hi there", ledger["files"]["hello.md"]["text"])
            ledger_calls = api.find(None, "/v1/ledgers*")
            self.assertTrue(ledger_calls)
            self.assertEqual({x["auth"] for x in ledger_calls}, {"signed"})
            self.assertEqual({x["status"] for x in ledger_calls}, {200})
            self.assert_no_leak(api)

    def test_spaces_with_an_unregistered_key_is_refused(self):
        with start_fake_api("ok") as api:
            self.seed_identity(api, register=False)          # signs, but the fake does not know the key: like a signing bug
            r = self.lpc(api, "spaces", "ls", "--json", "--refresh")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.js(r)["api"], "offline")
            self.assertEqual(api.find("GET", "/v1/ledgers")[-1]["status"], 401)
            r = self.lpc(api, "spaces", "new", "demo2", "--sync", "--json")
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("lpqa_fake/demo2", api._ledgers)


if __name__ == "__main__":
    unittest.main()
