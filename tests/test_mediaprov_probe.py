"""scripts/qa/mediaprov_probe.py: read-only provider probe, against fake servers (no real network, no vault values)."""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "qa", "mediaprov_probe.py")

_spec = importlib.util.spec_from_file_location("mediaprov_probe", SCRIPT)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

from lp.mediaprov import registry  # noqa: E402

ALL_KEY_NAMES = sorted({n for p in registry.catalog()["providers"].values() for n in p["keys"]})
BASE_ENVS = sorted({p["base_env"] for p in registry.catalog()["providers"].values() if p.get("base_env")})
FAKE_KEY = "fk-probe-SECRET-0123456789abcdef"  # gitleaks:allow (fake test key)
FAKE_KEY2 = "fk-probe-OTHER-SECRET-fedcba9876"  # gitleaks:allow (fake test key)
PH = "lp_sealed_0123456789abcdef01"


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ALL_KEY_NAMES and k not in BASE_ENVS
           and k not in ("LP_COMFYUI_URL", "LP_A1111_URL", "SSL_CERT_FILE") and not k.lower().endswith("_proxy")}
    env["LP_MEDIAPROV_NO_VAULT"] = "1"
    env.update(extra)
    return env


class Fake:
    """One loopback HTTP server: routes {path: (status, json-able or bytes, delay)}; records every request."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.seen = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                fake.seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body})
                status, payload, delay = fake.routes.get(self.path, (404, {"error": "no route"}, 0))
                if delay:
                    time.sleep(delay)
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                if status in (301, 302):
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _any

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


OK_BODIES = {
    "bfl": ("/v1/credits", {"credits": 12.5}),
    "luma": ("/credits", {"credit_balance": 100}),
    "minimax": ("/v1/files/list?purpose=video_generation", {"files": [], "base_resp": {"status_code": 0, "status_msg": "success"}}),
    "recraft": ("/users/me", {"id": "u1", "email": "someone@example.com", "credits": 50}),
    "runway": ("/organization", {"creditBalance": 10, "tier": {"models": {"gen4_turbo": {}, "gen4_image": {}, "act_two": {}}}}),
    "stability": ("/v1/user/balance", {"credits": 3.2}),
    "kling": ("/v1/videos/text2video?pageNum=1&pageSize=1", {"code": 0, "message": "SUCCEED", "data": []}),
}
PREFIX = {"luma": "/dream-machine/v1", "recraft": "/v1", "runway": "/v1"}


def _no_local(timeout=0.5):
    return []


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.addCleanup(self.fake.close)
        p = mock.patch.dict(os.environ, _clean_env(), clear=True)
        p.start()
        self.addCleanup(p.stop)

    def route(self, pid, status=200, body=None, delay=0):
        path, ok = OK_BODIES[pid]
        pre = PREFIX.get(pid, "")
        self.fake.routes[pre + path] = (status, ok if body is None else body, delay)
        os.environ[registry.catalog()["providers"][pid]["base_env"]] = self.fake.url + pre

    def assert_no_secret(self, text):
        for s in (FAKE_KEY, FAKE_KEY2, PH, "someone@example.com"):
            self.assertNotIn(s, text)


class TestNoKeys(Base):
    def test_everything_skipped_no_network(self):
        def boom(*a, **k):
            raise AssertionError("no network call without a key")
        rep = probe.run(get=boom, detect=_no_local)
        st = {r["id"]: r["status"] for r in rep["providers"]}
        self.assertEqual(set(st), set(registry.catalog()["providers"]))
        self.assertEqual(set(st.values()), {"skipped"})
        self.assertEqual(rep["providers"][0]["reason"], "no key")
        self.assertEqual(rep["summary"]["error"], 0)
        self.assertEqual(rep["generations"], 0)
        self.assertEqual(self.fake.seen, [])

    def test_no_vault_read_when_disabled(self):
        with mock.patch.object(probe, "_vault_names", side_effect=AssertionError("vault read")):
            probe.run(use_vault=False, detect=_no_local)
            probe.run(child=True, detect=_no_local)

    def test_vault_names_off_by_env(self):
        self.assertEqual(probe._vault_names(), set())


class TestProviders(Base):
    def test_each_provider_ok_get_only_with_its_auth(self):
        for pid in ("bfl", "luma", "minimax", "recraft", "runway", "stability"):
            with self.subTest(pid=pid):
                self.fake.seen.clear()
                self.route(pid)
                r = probe.probe_one(pid, FAKE_KEY, timeout=5)
                self.assertEqual(r["status"], "ok", r)
                self.assertEqual(r["http"], 200)
                self.assertIsInstance(r["latency_ms"], int)
                self.assertTrue(r["endpoint"].startswith("GET /"))
                self.assertEqual(len(self.fake.seen), 1)
                req = self.fake.seen[0]
                self.assertEqual(req["method"], "GET")
                self.assertEqual(req["body"], b"")
                h = {k.lower(): v for k, v in req["headers"].items()}
                if pid == "bfl":
                    self.assertEqual(h["x-key"], FAKE_KEY)
                    self.assertNotIn("authorization", h)
                else:
                    self.assertEqual(h["authorization"], "Bearer " + FAKE_KEY)
                if pid == "runway":
                    self.assertEqual(h["x-runway-version"], "2024-11-06")
                self.assert_no_secret(json.dumps(r))

    def test_only_known_read_only_paths(self):
        read_only = {"bfl": "/v1/credits", "kling": "/v1/videos/text2video?pageNum=1&pageSize=1", "luma": "/credits",
                     "minimax": "/v1/files/list?purpose=video_generation", "recraft": "/users/me",
                     "runway": "/organization", "stability": "/v1/user/balance"}
        self.assertEqual({p: s["path"] for p, s in probe.PROBES.items() if s}, read_only)
        self.assertIsNone(probe.PROBES["ideogram"])
        with open(SCRIPT, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('"POST"', src)
        self.assertNotIn("generate(", src)

    def test_runway_models_match_catalog(self):
        self.route("runway")
        r = probe.probe_one("runway", FAKE_KEY, timeout=5)
        self.assertEqual(r["status"], "ok")
        m = r["models"]
        self.assertEqual((m["catalog"], m["matched"], m["missing"]), (2, 2, []))
        self.assertEqual(m["extra"], ["act_two"])

    def test_runway_drift_when_catalog_model_not_listed(self):
        self.route("runway", body={"creditBalance": 1, "tier": {"models": {"gen4_turbo": {}}}})
        r = probe.probe_one("runway", FAKE_KEY, timeout=5)
        self.assertEqual(r["status"], "drift")
        self.assertEqual(r["models"]["missing"], ["gen4_image"])
        self.assertIn("gen4_image", r["reason"])

    def test_auth_refused_scrubs_echoed_key(self):
        self.route("recraft", status=401, body={"message": "bad key " + FAKE_KEY})
        r = probe.probe_one("recraft", FAKE_KEY, timeout=5)
        self.assertEqual(r["status"], "error")
        self.assertTrue(r["reason"].startswith("auth refused"))
        self.assert_no_secret(json.dumps(r))

    def test_placeholder_401_hints_at_key_policy(self):
        self.route("luma", status=401, body={"detail": "Invalid token " + PH})
        r = probe.probe_one("luma", PH, timeout=5)
        self.assertIn("key's policy", r["reason"])
        self.assert_no_secret(json.dumps(r))

    def test_placeholder_is_sent_as_is_for_keyd_to_swap(self):
        self.route("stability")
        r = probe.probe_one("stability", PH, timeout=5)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(self.fake.seen[0]["headers"]["Authorization"], "Bearer " + PH)

    def test_http_error_status(self):
        self.route("bfl", status=500, body={"detail": "boom"})
        r = probe.probe_one("bfl", FAKE_KEY, timeout=5)
        self.assertEqual((r["status"], r["http"]), ("error", 500))
        self.assertIn("HTTP 500: boom", r["reason"])

    def test_redirect_not_followed(self):
        self.route("stability", status=302, body={})
        r = probe.probe_one("stability", FAKE_KEY, timeout=5)
        self.assertEqual(r["status"], "error")
        self.assertEqual([s["path"] for s in self.fake.seen], ["/v1/user/balance"])

    def test_unexpected_json_is_error(self):
        self.route("luma", body={"something": "else"})
        self.assertIn("credit_balance", probe.probe_one("luma", FAKE_KEY, timeout=5)["reason"])
        self.route("luma", body=b"<html>not json</html>")
        self.assertEqual(probe.probe_one("luma", FAKE_KEY, timeout=5)["status"], "error")

    def test_minimax_base_resp_error(self):
        self.route("minimax", body={"base_resp": {"status_code": 1004, "status_msg": "login fail"}})
        r = probe.probe_one("minimax", FAKE_KEY, timeout=5)
        self.assertEqual((r["status"], r["reason"]), ("error", "provider status_code 1004"))

    def test_unreachable_is_error_not_exception(self):
        os.environ["LP_MEDIAPROV_BFL_BASE"] = "http://127.0.0.1:%d" % _closed_port()
        r = probe.probe_one("bfl", FAKE_KEY, timeout=2)
        self.assertEqual(r["status"], "error")
        self.assertTrue(r["reason"].startswith("unreachable"), r["reason"])

    def test_timeout_is_unreachable(self):
        self.route("recraft", delay=1.5)
        r = probe.probe_one("recraft", FAKE_KEY, timeout=0.3)
        self.assertEqual((r["status"], r["reason"]), ("error", "unreachable (timeout)"))

    def test_plain_http_refused_off_loopback(self):
        os.environ["LP_MEDIAPROV_RECRAFT_BASE"] = "http://example.com/v1"
        r = probe.probe_one("recraft", FAKE_KEY, timeout=1)
        self.assertEqual(r["status"], "error")
        self.assertIn("https", r["reason"])
        self.assertEqual(self.fake.seen, [])

    def test_ideogram_key_present_but_no_read_only_endpoint(self):
        r = probe.probe_one("ideogram", FAKE_KEY)
        self.assertEqual(r["status"], "skipped")
        self.assertIn("no free read-only endpoint", r["reason"])

    def test_kling_signs_jwt_with_real_env_keys(self):
        self.route("kling")
        key = {"KLING_ACCESS_KEY": FAKE_KEY, "KLING_SECRET_KEY": FAKE_KEY2}
        r = probe.probe_one("kling", key, timeout=5)
        self.assertEqual(r["status"], "ok", r)
        tok = self.fake.seen[0]["headers"]["Authorization"].split(" ", 1)[1]
        head, body, sig = tok.split(".")
        want = base64.urlsafe_b64encode(hmac.new(FAKE_KEY2.encode(), (head + "." + body).encode(), hashlib.sha256)
                                        .digest()).rstrip(b"=").decode()
        self.assertEqual(sig, want)
        self.assertEqual(json.loads(base64.urlsafe_b64decode(body + "==="))["iss"], FAKE_KEY)
        self.assert_no_secret(json.dumps(r))

    def test_kling_placeholders_cannot_sign(self):
        self.route("kling")
        r = probe.probe_one("kling", {"KLING_ACCESS_KEY": PH, "KLING_SECRET_KEY": PH + "2"})
        self.assertEqual(r["status"], "skipped")
        self.assertIn("cannot sign", r["reason"])
        self.assertEqual(self.fake.seen, [])

    def test_default_bases_are_the_adapters_https(self):
        for pid, spec in probe.PROBES.items():
            b = probe._default_base(pid)
            self.assertTrue(b.startswith("https://"), (pid, b))
        self.assertEqual(probe._default_base("runway"), registry.adapter("runway").DEFAULT_BASE)
        self.assertEqual(probe.PROBES["runway"]["auth"]("k")["X-Runway-Version"], registry.adapter("runway").API_VERSION)


class TestRun(Base):
    def test_env_keys_probed_rest_skipped(self):
        self.route("runway")
        os.environ["RUNWAYML_API_SECRET"] = FAKE_KEY
        rep = probe.run(detect=_no_local, timeout=5)
        st = {r["id"]: r["status"] for r in rep["providers"]}
        self.assertEqual(st["runway"], "ok")
        self.assertEqual(rep["summary"], {"ok": 1, "skipped": len(st) - 1, "error": 0, "drift": 0})
        self.assertIn("runway: ok", probe.one_line(rep))
        self.assertIn("bfl: skipped", probe.one_line(rep))
        self.assert_no_secret(json.dumps(rep) + probe.render(rep))

    def test_key_plan_names_only(self):
        env = {"LUMAAI_API_KEY": FAKE_KEY, "KLING_ACCESS_KEY": FAKE_KEY}
        plan = probe.key_plan(["luma", "kling", "recraft", "stability", "localgen"], env=env,
                              vault_names={"KLING_SECRET_KEY", "STABILITY_API_KEY"})
        self.assertEqual(plan["luma"], {"source": "env", "names": ["LUMAAI_API_KEY"]})
        self.assertEqual(plan["kling"]["source"], "vault")           # one half in env, the other in the vault
        self.assertEqual(plan["recraft"]["source"], None)
        self.assertEqual(plan["stability"], {"source": "vault", "names": ["STABILITY_API_KEY"]})
        self.assertNotIn("localgen", plan)
        self.assertNotIn(FAKE_KEY, json.dumps(plan))

    def test_vault_keys_go_through_lp_run_child(self):
        calls = []

        def runner(cmd, **kw):
            calls.append((cmd, kw))
            out = {"providers": [{"id": "stability", "status": "ok", "reason": "read-only call answered", "http": 200,
                                  "latency_ms": 5, "endpoint": "GET /v1/user/balance", "models": None}]}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out).encode(), b"")

        with mock.patch.object(probe, "_vault_names", return_value={"STABILITY_API_KEY"}):
            rep = probe.run(detect=_no_local, runner=runner, args=["--timeout", "3"])
        self.assertEqual(len(calls), 1)
        cmd, kw = calls[0]
        self.assertEqual(cmd[1:6], ["-m", "lp", "run", "--keys", "STABILITY_API_KEY"])
        self.assertIn("--child", cmd)
        self.assertEqual(cmd[cmd.index("--providers") + 1], "stability")
        self.assertEqual(kw["cwd"], probe.ROOT)
        self.assertTrue(kw["env"]["PYTHONPATH"].startswith(probe.ROOT))
        self.assertEqual(kw["stderr"], subprocess.DEVNULL)
        st = {r["id"]: r["status"] for r in rep["providers"]}
        self.assertEqual(st["stability"], "ok")
        self.assertEqual(st["luma"], "skipped")

    def test_lp_run_failure_is_reported_per_provider(self):
        def runner(cmd, **kw):
            raise FileNotFoundError("no python")

        with mock.patch.object(probe, "_vault_names", return_value={"LUMAAI_API_KEY", "RECRAFT_API_TOKEN"}):
            rep = probe.run(detect=_no_local, runner=runner)
        st = {r["id"]: (r["status"], r["reason"]) for r in rep["providers"]}
        self.assertEqual(st["luma"], ("error", "lp run did not start (FileNotFoundError)"))
        self.assertEqual(st["recraft"][0], "error")

    def test_child_missing_result(self):
        def runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 3, b"", b"")

        with mock.patch.object(probe, "_vault_names", return_value={"LUMAAI_API_KEY"}):
            rep = probe.run(providers=["luma"], detect=_no_local, runner=runner)
        self.assertIn("no result (exit 3)", rep["providers"][0]["reason"])

    def test_localgen_up(self):
        def detect(timeout=0.5):
            return [{"id": "comfyui", "url": "http://127.0.0.1:8188", "models": ["a.safetensors", "b.ckpt"]}]
        r = probe.probe_localgen(detect=detect)
        self.assertEqual(r["status"], "ok")
        self.assertIn("comfyui 2 models", r["reason"])

    def test_localgen_down_real_detect(self):
        os.environ["LP_COMFYUI_URL"] = "http://127.0.0.1:%d" % _closed_port()
        os.environ["LP_A1111_URL"] = "http://127.0.0.1:%d" % _closed_port()
        r = probe.probe_localgen(timeout=0.3)
        self.assertEqual(r["status"], "skipped")


class TestCommand(unittest.TestCase):
    """The real script as a subprocess (what the Mac run does), fake server only."""

    def _env(self, **extra):
        return _clean_env(LP_COMFYUI_URL="http://127.0.0.1:%d" % _closed_port(),
                          LP_A1111_URL="http://127.0.0.1:%d" % _closed_port(), **extra)

    def test_offline_no_keys_exit_0(self):
        cp = subprocess.run([sys.executable, SCRIPT, "--json"], env=self._env(), capture_output=True, timeout=60)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        rep = json.loads(cp.stdout)
        self.assertEqual(rep["summary"]["error"], 0)
        self.assertEqual({r["status"] for r in rep["providers"]}, {"skipped"})

    def test_fake_provider_end_to_end(self):
        fake = Fake({"/v1/organization": (200, OK_BODIES["runway"][1], 0),
                     "/v1/users/me": (401, {"message": "nope " + FAKE_KEY2}, 0)})
        self.addCleanup(fake.close)
        env = self._env(RUNWAYML_API_SECRET=FAKE_KEY, LP_MEDIAPROV_RUNWAY_BASE=fake.url + "/v1",
                        RECRAFT_API_TOKEN=FAKE_KEY2, LP_MEDIAPROV_RECRAFT_BASE=fake.url + "/v1")
        cp = subprocess.run([sys.executable, SCRIPT], env=env, capture_output=True, timeout=60)
        out = cp.stdout.decode() + cp.stderr.decode()
        self.assertEqual(cp.returncode, 1, out)             # recraft answered 401
        self.assertRegex(out, r"runway\s+ok  200  \d+ ms  models 2/2 in catalog")
        self.assertRegex(out, r"recraft\s+error  401")
        self.assertIn("summary: ok 1,", out)
        for s in (FAKE_KEY, FAKE_KEY2):
            self.assertNotIn(s, out)
        self.assertEqual({r["method"] for r in fake.seen}, {"GET"})
        cp = subprocess.run([sys.executable, SCRIPT, "--summary-line", "--providers", "runway,bfl"], env=env,
                            capture_output=True, timeout=60)
        self.assertEqual(cp.stdout.decode().strip(), "runway: ok, bfl: skipped")
        self.assertEqual(cp.returncode, 0)

    def test_bad_provider_usage(self):
        cp = subprocess.run([sys.executable, SCRIPT, "--providers", "nope"], env=self._env(), capture_output=True, timeout=60)
        self.assertEqual(cp.returncode, 2)


if __name__ == "__main__":
    unittest.main()
