"""Stability AI own-key adapter (lp/mediaprov/stability.py) against a fake HTTP server on 127.0.0.1."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import stability as st  # noqa: E402

KEY = "sk-TESTKEYstab1lity0123456789abcdefSECRET"  # gitleaks:allow (fake test key); lp-scan: allow
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"fakepixels" * 20


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Fake:
    """Scripted Stability: next responses per test; records every request."""

    def __init__(self):
        self.script = []  # list of (status, headers, body, delay)
        self.requests = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                fake.requests.append({"path": self.path, "headers": dict(self.headers.items()), "body": body})
                status, headers, out, delay = fake.script.pop(0) if fake.script else (500, {}, b"{}", 0)
                if delay:
                    time.sleep(delay)
                if callable(out):
                    out = out(self)
                try:
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.srv = _Server(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def push(self, status, body=b"", headers=None, delay=0):
        self.script.append((status, headers or {}, body, delay))

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _err(name, errors):
    return json.dumps({"id": "e1d2", "name": name, "errors": errors}).encode()


def _fields(body):
    """Tiny multipart parser for asserts: {name: value}."""
    out = {}
    for part in body.split(b"--lpstab"):
        if b'name="' not in part:
            continue
        head, _, val = part.partition(b"\r\n\r\n")
        name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        out[name] = val.rsplit(b"\r\n", 1)[0].decode()
    return out


def model(name):
    m = st.find_model(name)
    assert m, name
    return m


class StabilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = Fake()
        cls._old = os.environ.get("LP_MEDIAPROV_STABILITY_BASE")
        os.environ["LP_MEDIAPROV_STABILITY_BASE"] = cls.fake.base

    @classmethod
    def tearDownClass(cls):
        cls.fake.close()
        if cls._old is None:
            os.environ.pop("LP_MEDIAPROV_STABILITY_BASE", None)
        else:
            os.environ["LP_MEDIAPROV_STABILITY_BASE"] = cls._old

    def setUp(self):
        self.fake.script[:] = []
        self.fake.requests[:] = []
        self.sleeps = []

    def gen(self, name="stable-image-core", prompt="a red fox in snow", opts=None, timeout=30, key=KEY):
        return st.generate(model(name), prompt, opts or {}, key, sleep=self.sleeps.append, timeout=timeout)

    def assertNoKey(self, *texts):
        for t in texts:
            t = t if isinstance(t, str) else repr(t)
            self.assertNotIn(KEY, t)
            self.assertNotIn(KEY[:12], t)
            self.assertNotIn(KEY[-12:], t)

    def expect(self, code, **kw):
        with self.assertRaises(st.ProviderError) as cm:
            self.gen(**kw)
        e = cm.exception
        self.assertEqual(e.code, code, str(e))
        self.assertTrue(str(e).strip())
        self.assertNoKey(str(e), repr(e), e.message, repr(e.args))
        return e

    # ---- contract shape
    def test_contract_shape(self):
        self.assertEqual(st.PROVIDER["id"], "stability")
        self.assertIn("STABILITY_API_KEY", st.PROVIDER["keys"])
        self.assertTrue(st.PROVIDER["base"].startswith("https://"))
        ids = set()
        for m in st.MODELS:
            for k in ("id", "provider", "api", "model", "kind", "label", "note", "ratios", "images"):
                self.assertIn(k, m)
            self.assertTrue(m["id"].startswith("own:stability/"))
            self.assertEqual(m["kind"], "image")
            self.assertIn("1:1", m["ratios"])
            ids.add(m["id"])
        self.assertEqual(len(ids), len(st.MODELS))
        for want in ("stable-image-core", "stable-image-ultra", "sd3.5-large", "sd3.5-medium"):
            self.assertIsNotNone(st.find_model(want))
        self.assertTrue(issubclass(st.ProviderError, Exception))
        self.assertNotIn("$", st.__doc__)  # no pricing in the docs
        with open(os.path.join(ROOT, "lp", "mediaprov", "__init__.py")) as fh:
            self.assertEqual(fh.read().strip().count("\n"), 0)

    # ---- success
    def test_core_png_bytes_and_request_shape(self):
        self.fake.push(200, PNG, {"Content-Type": "image/png", "finish-reason": "SUCCESS", "seed": "42", "x-request-id": "req-abc"})
        r = self.gen(opts={"ratio": "16:9", "seed": 42, "negative_prompt": "blurry", "style_preset": "photographic"})
        self.assertEqual(r["files"], [{"bytes": PNG, "mime": "image/png"}])
        self.assertEqual(r["job"], "req-abc")
        rq = self.fake.requests[0]
        self.assertEqual(rq["path"], "/v2beta/stable-image/generate/core")
        h = {k.lower(): v for k, v in rq["headers"].items()}
        self.assertEqual(h["authorization"], "Bearer " + KEY)
        self.assertEqual(h["accept"], "image/*")
        self.assertTrue(h["content-type"].startswith("multipart/form-data; boundary="))
        f = _fields(rq["body"])
        self.assertEqual(f["prompt"], "a red fox in snow")
        self.assertEqual(f["aspect_ratio"], "16:9")
        self.assertEqual(f["seed"], "42")
        self.assertEqual(f["negative_prompt"], "blurry")
        self.assertEqual(f["style_preset"], "photographic")
        self.assertEqual(f["output_format"], "png")
        self.assertNoKey(json.dumps({"job": r["job"], "mime": r["files"][0]["mime"]}))

    def test_sd35_sends_model_and_ultra_endpoint(self):
        self.fake.push(200, PNG, {"Content-Type": "image/png"})
        self.fake.push(200, PNG, {"Content-Type": "image/png"})
        self.gen("sd3.5-large")
        self.gen("own:stability/stable-image-ultra", opts={"aspect_ratio": "9:21"})
        a, b = self.fake.requests
        self.assertEqual(a["path"], "/v2beta/stable-image/generate/sd3")
        self.assertEqual(_fields(a["body"])["model"], "sd3.5-large")
        self.assertEqual(b["path"], "/v2beta/stable-image/generate/ultra")
        self.assertEqual(_fields(b["body"])["aspect_ratio"], "9:21")

    def test_json_answer_and_n_images(self):
        import base64
        body = json.dumps({"image": base64.b64encode(PNG).decode(), "finish_reason": "SUCCESS", "seed": 7}).encode()
        self.fake.push(200, body, {"Content-Type": "application/json"})
        self.fake.push(200, b"JPEGDATA", {"Content-Type": "image/jpeg"})
        r = self.gen(opts={"n": 2, "output_format": "jpeg"})
        self.assertEqual(len(r["files"]), 2)
        self.assertEqual(r["files"][0], {"bytes": PNG, "mime": "image/png"})  # JSON answer: mime from the bytes
        self.assertEqual(r["files"][1], {"bytes": b"JPEGDATA", "mime": "image/jpeg"})
        self.assertTrue(r["job"].startswith("stability-"))

    def test_5xx_retried_then_ok(self):
        self.fake.push(503, b"busy")
        self.fake.push(200, PNG, {"Content-Type": "image/png"})
        r = self.gen()
        self.assertEqual(r["files"][0]["bytes"], PNG)
        self.assertEqual(self.sleeps, [2])

    # ---- each error code
    def test_401_auth(self):
        self.fake.push(401, _err("unauthorized", ["Invalid API key"]))
        e = self.expect("auth")
        self.assertIn("Invalid API key", str(e))

    def test_402_quota(self):
        self.fake.push(402, _err("payment_required", ["You lack sufficient credits"]))
        self.expect("quota")

    def test_403_moderation_refused(self):
        self.fake.push(403, _err("content_moderation", ["Your request was flagged by our content moderation system"]))
        self.expect("refused")

    def test_403_other_auth(self):
        self.fake.push(403, _err("forbidden", ["no access to this model"]))
        self.expect("auth")

    def test_422_bad_input_and_moderated(self):
        self.fake.push(422, _err("invalid_parameters", ["aspect_ratio: invalid"]))
        self.expect("bad_input")
        self.fake.push(422, _err("content_moderation", ["rejected"]))
        self.expect("refused")

    def test_400_bad_input(self):
        self.fake.push(400, _err("bad_request", ["prompt: cannot be empty"]))
        self.expect("bad_input")

    def test_429_quota(self):
        self.fake.push(429, _err("rate_limit_exceeded", ["slow down"]))
        e = self.expect("quota")
        self.assertIn("rate", str(e).lower())

    def test_500_provider_after_retries(self):
        for _ in range(3):
            self.fake.push(500, _err("internal_error", ["oops"]))
        self.expect("provider")
        self.assertEqual(len(self.fake.requests), 3)
        self.assertEqual(self.sleeps, [2, 4])

    def test_content_filtered_200_refused(self):
        self.fake.push(200, PNG, {"Content-Type": "image/png", "finish-reason": "CONTENT_FILTERED"})
        self.expect("refused")

    def test_timeout(self):
        self.fake.push(200, PNG, {"Content-Type": "image/png"}, delay=2)
        t0 = time.monotonic()
        self.expect("timeout", timeout=0.4)
        self.assertLess(time.monotonic() - t0, 1.9)

    def test_unreachable_is_provider(self):
        os.environ["LP_MEDIAPROV_STABILITY_BASE"] = "http://127.0.0.1:1"
        try:
            self.expect("provider")
        finally:
            os.environ["LP_MEDIAPROV_STABILITY_BASE"] = self.fake.base

    # ---- local checks (no request made)
    def test_local_bad_input(self):
        self.expect("bad_input", prompt="  ")
        self.expect("bad_input", opts={"ratio": "4:3"})
        self.expect("bad_input", opts={"seed": -1})
        self.expect("bad_input", opts={"seed": "abc"})
        self.expect("bad_input", opts={"output_format": "gif"})
        self.expect("bad_input", opts={"n": 9})
        self.expect("bad_input", name="sd3.5-large-turbo", opts={"negative": "x"})
        self.expect("bad_input", name="sd3.5-large", opts={"style_preset": "anime"})
        self.expect("auth", key="")
        with self.assertRaises(st.ProviderError) as cm:
            st.generate({"provider": "openai", "model": "x"}, "hi", {}, KEY)
        self.assertEqual(cm.exception.code, "bad_input")
        self.assertEqual(self.fake.requests, [])

    # ---- key never leaks
    def test_key_echoed_by_server_is_redacted(self):
        def echo(h):
            return _err("unauthorized", ["bad key " + h.headers.get("Authorization", "")])
        for status in (401, 402, 403, 422, 429, 400, 418):
            self.fake.push(status, echo)
            with self.assertRaises(st.ProviderError) as cm:
                self.gen()
            self.assertNoKey(str(cm.exception), repr(cm.exception.args))
            self.assertIn("[redacted]", str(cm.exception))

    def test_key_not_in_transport_error(self):
        def boom(method, url, headers, body):
            raise ConnectionError("failed sending " + headers["Authorization"])
        with self.assertRaises(st.ProviderError) as cm:
            st.generate(model("stable-image-core"), "x", {}, KEY, http=boom)
        self.assertEqual(cm.exception.code, "provider")
        self.assertNoKey(str(cm.exception))

    def test_injected_http_and_timeout_error(self):
        calls = []

        def fake_http(method, url, headers, body):
            calls.append((method, url))
            return 200, {"content-type": "image/png", "x-request-id": "j9"}, PNG
        r = st.generate(model("sd3.5-flash"), "x", {}, KEY, http=fake_http)
        self.assertEqual(r, {"files": [{"bytes": PNG, "mime": "image/png"}], "job": "j9"})
        self.assertEqual(calls[0][0], "POST")
        self.assertTrue(calls[0][1].endswith("/v2beta/stable-image/generate/sd3"))

        def slow(method, url, headers, body):
            raise TimeoutError()
        with self.assertRaises(st.ProviderError) as cm:
            st.generate(model("sd3.5-flash"), "x", {}, KEY, http=slow)
        self.assertEqual(cm.exception.code, "timeout")

    # ---- end to end: the real command, real HTTP, fake Stability
    def _run(self, *args, key=KEY):
        env = dict(os.environ, LP_MEDIAPROV_STABILITY_BASE=self.fake.base, PYTHONPATH=ROOT)
        env.pop("STABILITY_KEY", None)
        env["STABILITY_API_KEY"] = key
        return subprocess.run([sys.executable, "-m", "lp.mediaprov.stability"] + list(args),
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)

    def test_cli_end_to_end(self):
        import tempfile
        self.fake.push(200, PNG, {"Content-Type": "image/png", "x-request-id": "e2e-1"})
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "fox.png")
            p = self._run("--prompt", "a fox", "--model", "sd3.5-medium", "--ratio", "3:2", "--out", out, "--json")
            self.assertEqual(p.returncode, 0, p.stderr)
            j = json.loads(p.stdout)
            self.assertEqual(j["ok"], True)
            self.assertEqual(j["job"], "e2e-1")
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), PNG)
            self.assertNoKey(p.stdout, p.stderr)
            self.fake.push(402, _err("payment_required", ["no credits for " + KEY]))
            p = self._run("--prompt", "a fox", "--out", os.path.join(d, "q.png"), "--json")
            self.assertEqual(p.returncode, 7)  # lpc: limit
            j = json.loads(p.stdout)
            self.assertEqual(j["ok"], False)
            self.assertEqual(j["error"]["code"], "limit")
            self.assertEqual(j["exit_code"], 7)
            self.assertEqual(j["provider_code"], "quota")
            self.assertTrue(j["error"]["message"])
            self.assertNoKey(p.stdout, p.stderr)
        p = self._run("--list", "--json")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(len(json.loads(p.stdout)["models"]), len(st.MODELS))
        p = self._run("--prompt", "x", "--out", "y.png", key="")
        self.assertEqual(p.returncode, 9)  # lpc: missing_dependency
        self.assertIn("STABILITY_API_KEY", p.stderr)

    # ---- fix pass (review of a0e47cb3)
    def test_exit_codes_match_lpc_out(self):
        from lp.lpc import out
        for name, code in st._LPC_EXIT.items():
            self.assertEqual(out.CODE[name], code, name)
        E = st.ProviderError
        self.assertEqual(st.lpc_code(E("bad_input", "x")), "usage")
        self.assertEqual(st.lpc_code(E("auth", "x")), "forbidden")
        self.assertEqual(st.lpc_code(E("quota", "x")), "limit")
        self.assertEqual(st.lpc_code(E("timeout", "x")), "timeout")
        self.assertEqual(st.lpc_code(E("provider", "x", unreachable=True)), "network")
        self.assertEqual(st.lpc_code(E("provider", "x", 503)), "network")
        self.assertEqual(st.lpc_code(E("provider", "x", 200)), "error")
        self.assertEqual(st.lpc_code(E("refused", "x")), "error")

    def test_200_html_is_not_an_image(self):
        self.fake.push(200, b"<html>captive portal</html>", {"Content-Type": "text/html"})
        e = self.expect("provider")
        self.assertIn("not an image", str(e))
        self.fake.push(200, b"", {"Content-Type": "application/json"})
        self.expect("provider")
        import base64
        self.fake.push(200, json.dumps({"image": base64.b64encode(b"<html>").decode()}).encode(),
                       {"Content-Type": "application/json"})
        self.expect("provider")

    def test_200_octet_stream_png_sniffed(self):
        self.fake.push(200, PNG, {"Content-Type": "application/octet-stream"})
        r = self.gen(opts={"output_format": "webp"})
        self.assertEqual(r["files"][0]["mime"], "image/png")

    def test_bad_key_refused_before_request_and_never_leaks(self):
        for bad in ("AAAAAAAAAAAA\nMIDDLESECRETPART\nZZZZZZZZZZZZ", "sk-abc def0123456789xyz", "sk-short",
                    "sk-tab\tinside0123456789", "sk-\x00nul0123456789abcd"):
            with self.assertRaises(st.ProviderError) as cm:
                self.gen(key=bad)
            self.assertEqual(cm.exception.code, "auth")
            self.assertNotIn("MIDDLESECRET", str(cm.exception))
        self.assertEqual(self.fake.requests, [])
        k = "AAAAAAAAAAAA\nMIDDLESECRETPART\nZZZZZZZZZZZZ"
        msg = "Invalid header value b'Bearer %s'" % repr(k.encode())[2:-1]
        self.assertNotIn("MIDDLESECRET", st._redact(msg, k))
        self.assertNotIn("MIDDLESECRET", st._redact(repr(k), k))

    def test_short_key_does_not_mangle_words(self):
        self.assertEqual(st._redact("Stability AI took too long", "k"), "Stability AI took too long")
        self.assertEqual(st._redact("unknown url type", "kn"), "unknown url type")

    def test_whole_number_checks(self):
        self.expect("bad_input", opts={"n": 0})
        self.expect("bad_input", opts={"n": True})
        self.expect("bad_input", opts={"seed": True})
        self.expect("bad_input", opts={"seed": 1.9})
        self.expect("bad_input", opts={"n": "two"})
        self.assertEqual(self.fake.requests, [])
        self.fake.push(200, PNG, {"Content-Type": "image/png"})
        self.gen(opts={"seed": 3.0, "n": "1"})
        self.assertEqual(_fields(self.fake.requests[0]["body"])["seed"], "3")

    def test_cli_json_errors_are_one_object(self):
        import tempfile
        for args, want in ((["--seed", "abc"], "usage"), (["--bogus"], "usage"), (["--n", "9"], "usage"),
                           (["--timeout", "x"], "usage"), (["--model", "nope"], "usage")):
            p = self._run("--prompt", "x", "--out", "y.png", "--json", *args)
            self.assertEqual(p.returncode, 2, (args, p.stdout, p.stderr))
            j = json.loads(p.stdout)
            self.assertEqual((j["ok"], j["error"]["code"], j["exit_code"]), (False, want, 2))
        # missing folder / unwritable folder: refused before any (paid) request
        p = self._run("--prompt", "x", "--out", "/nonexistent_dir/x.png", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stdout)["error"]["code"], "usage")
        with tempfile.TemporaryDirectory() as d:
            ro = os.path.join(d, "ro")
            os.mkdir(ro)
            os.chmod(ro, 0o500)
            try:
                if not os.access(ro, os.W_OK):  # root can write anyway
                    p = self._run("--prompt", "x", "--out", os.path.join(ro, "x.png"), "--json")
                    self.assertEqual(p.returncode, 2)
                    self.assertEqual(json.loads(p.stdout)["error"]["code"], "usage")
            finally:
                os.chmod(ro, 0o700)
        self.assertEqual(self.fake.requests, [])

    def test_cli_write_failure_is_json_not_traceback(self):
        import builtins
        import io
        import tempfile
        from unittest import mock
        self.fake.push(200, PNG, {"Content-Type": "image/png"})
        real_open = builtins.open

        def fake_open(path, mode="r", *a, **kw):
            if "w" in mode and str(path).endswith("full.png"):
                raise OSError(28, "No space left on device")
            return real_open(path, mode, *a, **kw)
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"STABILITY_API_KEY": KEY}), \
                mock.patch("builtins.open", fake_open), mock.patch("sys.stdout", buf):
            rc = st.main(["--prompt", "x", "--out", os.path.join(d, "full.png"), "--json"])
        self.assertEqual(rc, 1)
        j = json.loads(buf.getvalue())
        self.assertEqual((j["ok"], j["error"]["code"], j["exit_code"]), (False, "error", 1))
        self.assertIn("No space left", j["error"]["message"])

    def test_cli_html_200_fails_and_writes_nothing(self):
        import tempfile
        self.fake.push(200, b"<html>captive portal</html>", {"Content-Type": "text/html"})
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "x.png")
            p = self._run("--prompt", "x", "--out", out, "--json")
            self.assertEqual(p.returncode, 1)
            j = json.loads(p.stdout)
            self.assertEqual((j["ok"], j["provider_code"]), (False, "provider"))
            self.assertFalse(os.path.exists(out))

    def test_cli_n_writes_each_file(self):
        import tempfile
        self.fake.push(200, PNG, {"Content-Type": "image/png"})
        self.fake.push(200, PNG + b"2", {"Content-Type": "image/png"})
        with tempfile.TemporaryDirectory() as d:
            p = self._run("--prompt", "x", "--n", "2", "--out", os.path.join(d, "a.png"), "--json")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            j = json.loads(p.stdout)
            self.assertEqual([os.path.basename(f["out"]) for f in j["files"]], ["a-1.png", "a-2.png"])
            with open(os.path.join(d, "a-2.png"), "rb") as fh:
                self.assertEqual(fh.read(), PNG + b"2")

    def test_cli_unreachable_is_network(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env_base = self.fake.base
            self.fake.base = "http://127.0.0.1:1"
            try:
                p = self._run("--prompt", "x", "--out", os.path.join(d, "x.png"), "--json")
            finally:
                self.fake.base = env_base
        self.assertEqual(p.returncode, 12)
        self.assertEqual(json.loads(p.stdout)["error"]["code"], "network")

if __name__ == "__main__":
    unittest.main()
