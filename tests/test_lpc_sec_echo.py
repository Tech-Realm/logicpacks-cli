"""Secrets are never echoed back (lpc/sec-echo; the no-secrets audit's usage-echoes-argv, cf-error-echoes-token and
vast-error-echoes-key):
  * a key pasted on lpc's command line is not repeated by a usage error, any stderr line or the --json error, for every command;
  * an unknown --opt=value never repeats the value;
  * Cloudflare / GitHub / Vast error texts that echo the credential (fake providers below do) are redacted before they are raised.
Canaries are random made-up values; nothing leaves 127.0.0.1.
"""
import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lp import scan  # noqa: E402
from lp.lpc import conn, out  # noqa: E402
from lp.lpc.main import COMMANDS  # noqa: E402
from lp.machine import vastapi  # noqa: E402
from lp.util import LpError  # noqa: E402

ALNUM = string.ascii_letters + string.digits


def _rand(n):
    while True:
        v = "".join(secrets.choice(ALNUM) for _ in range(n))
        if any(c.isdigit() for c in v) and any(c.isalpha() for c in v):
            return v


def _runs(canary, text):
    """Is the canary, or any 12-character run of it, in text?"""
    return any(canary[i:i + 12] in text for i in range(0, len(canary) - 11))


# ------------------------------------------------------------------ a provider that echoes the credential
class EchoProvider:
    """401 for every call; the body repeats the bearer token (whole and a piece) in the provider's own error shape:
    /cf/... Cloudflare {"success": false, "errors": [...]}, /gh/... GitHub {"message": ...}, /vast/... plain text."""

    OTHER = "sk-ant-api03-" + _rand(40)       # some other key in the provider's text: lp.scan's rules catch it

    def __init__(self):
        self.seen = []

    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self):
                tok = (self.headers.get("Authorization") or "").split(" ", 1)[-1]
                fake.seen.append(self.path)
                if self.path.startswith("/cf/"):
                    body = json.dumps({"success": False, "errors": [{"code": 10000, "message": "Authentication error for %s (starts %s)"
                                                                     % (tok, tok[:14])}]})
                    code = 401
                elif self.path.startswith("/gh/"):
                    body = json.dumps({"message": "Bad credentials: %s" % tok, "errors": [{"message": "token ends %s" % tok[-14:]}]})
                    code = 401
                else:
                    code = 500 if "/boom" in self.path else 401
                    body = "invalid api key %s; also saw %s and the start %s" % (tok, fake.OTHER, tok[:24])
                raw = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_DELETE = _go

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % self.srv.server_address[1]

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class Redact(unittest.TestCase):
    def test_redact_whole_pieces_and_rules(self):
        key = _rand(40)
        other = "ghp_" + _rand(36)
        t = scan.redact("a %s b %s c %s d" % (key, key[5:25], other), [key])
        self.assertFalse(_runs(key, t), t)
        self.assertNotIn(other, t)
        self.assertIn("[hidden]", t)
        self.assertEqual(scan.redact("nothing secret here", []), "nothing secret here")
        self.assertEqual(scan.redact(None), "")

    def test_redact_private_key_block(self):
        body = _rand(60)
        t = scan.redact("x -----BEGIN OPENSSH PRIVATE" + " KEY-----\n%s\n-----END OPENSSH PRIVATE KEY----- y" % body)  # lp-scan: allow
        self.assertNotIn(body, t)


class ArgvWords(unittest.TestCase):
    def test_looks_secret(self):
        for w in (_rand(64), "sk-ant-api03-" + _rand(40), "ghp_" + _rand(36), "r8_" + _rand(37), _rand(24)):
            self.assertTrue(out.looks_secret(w), "not seen as a secret (%d chars)" % len(w))
        for w in ("/home/agent/projects/site", "my-project-folder", "a-red-fox-in-the-snow", "fox-20261231.png", "--no-open",
                  "lp_sealed_" + "a1" * 12, "https://example.com/some/long/path", "image", "own:openai/gpt-image-1", "16:9",
                  "example.com", "OPENAI_API_KEY"):
            self.assertFalse(out.looks_secret(w), w)

    def test_shown_arg(self):
        self.assertEqual(out.shown_arg("--key=hello"), "--key=[hidden]")
        self.assertEqual(out.shown_arg("--bogus"), "--bogus")
        self.assertEqual(out.shown_arg(_rand(48)), "[hidden]")
        self.assertEqual(out.shown_arg("folder"), "folder")

    def test_clean_usage_and_hide(self):
        key = _rand(50)
        try:
            out.set_argv(["login", key, "--x=plainvalue"])
            m = out.clean_usage("unrecognized arguments: %s --x=plainvalue" % key)
            self.assertNotIn(key, m)
            self.assertNotIn("plainvalue", m)
            self.assertIn("--x=[hidden]", m)
            self.assertEqual(out.hide("argument KIND: invalid choice: %r" % key), "argument KIND: invalid choice: '[hidden]'")
        finally:
            out.set_argv([])

    def test_parser_error_in_process(self):
        from lp.lpc import _args
        key = "sk-ant-api03-" + _rand(50)
        p = _args.Parser(prog="lpc x")
        p.add_argument("--ok")
        with self.assertRaises(out.Fail) as cm:
            _args.parse(p, ["--nope=" + key, key])
        self.assertNotIn(key, cm.exception.message)
        self.assertFalse(_runs(key[13:], cm.exception.message))


class EveryCommand(unittest.TestCase):
    """`lpc <command> <key>` and `lpc <command> --zz=<key>`, plain and --json, as real commands: the key never comes back."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-sec-echo-")
        for d in ("home", "lphome"):
            os.makedirs(os.path.join(cls.tmp, d), mode=0o700)
        env = {k: v for k, v in os.environ.items() if not any(x in k.upper() for x in ("KEY", "TOKEN", "SECRET", "PASSWORD"))}
        dead = "http://127.0.0.1:9"
        env.update(HOME=os.path.join(cls.tmp, "home"), LP_HOME=os.path.join(cls.tmp, "lphome"), HTTP_PROXY=dead, HTTPS_PROXY=dead,
                   http_proxy=dead, https_proxy=dead, LPC_NO_BROWSER="1", LP_API=dead, LPC_API=dead, PYTHONPATH=ROOT,
                   PYTHONDONTWRITEBYTECODE="1")
        cls.env = env

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _lpc(self, argv):
        try:
            r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + argv, env=self.env, cwd=self.tmp, capture_output=True, text=True,
                               timeout=60, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            return None, (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or ""), ""
        return r.returncode, r.stdout, r.stderr

    def test_every_command(self):
        checked, rcs = 0, set()
        for c in list(COMMANDS) + [None]:
            key = _rand(56)
            variants = [[key], ["--zz=" + key], ["--" + key]]
            for extra in variants:
                for j in ([], ["--json"]):
                    argv = ([c] if c else []) + extra + j
                    rc, so, se = self._lpc(argv)
                    shown = " ".join(argv).replace(key, "<canary>")
                    self.assertFalse(_runs(key, so), "stdout of `lpc %s` repeats the key" % shown)
                    self.assertFalse(_runs(key, se), "stderr of `lpc %s` repeats the key" % shown)
                    checked += 1
                    rcs.add(rc)
        self.assertGreater(checked, 6 * len(COMMANDS))
        self.assertIn(2, rcs, "no run was a usage error: the commands did not really run")

    def test_unknown_option_value_never_repeated(self):
        for c in ("doctor", "update", "stop", "login", "connect", "deploy", "push", "agent-help", "version", None):
            argv = ([c] if c else []) + ["--zz=plainwordvalue", "--json"]
            rc, so, se = self._lpc(argv)
            self.assertEqual(rc, 2, "lpc %s --zz=...: exit %s" % (c, rc))
            self.assertNotIn("plainwordvalue", so + se, "lpc %s repeats an unknown option's value" % c)
            self.assertEqual(json.loads(so)["error"]["code"], "usage")


class ProviderEcho(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = EchoProvider()
        cls.base = cls.fake.start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def setUp(self):
        conn.reset()
        self.env = mock.patch.dict(os.environ, {"LPC_CF_API": self.base + "/cf/client/v4", "LPC_GH_API": self.base + "/gh",
                                                "NO_PROXY": "*", "no_proxy": "*"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(conn.reset)

    def _clean(self, key, text):
        self.assertFalse(_runs(key, text), "the provider's echo of the credential got through: %s" % text.replace(key, "<canary>"))

    def test_cloudflare_error_redacted(self):
        key = _rand(40)
        with self.assertRaises(conn.ApiError) as cm:
            conn.cf("GET", "/user/tokens/verify", token=key)
        self._clean(key, str(cm.exception))
        self.assertIn("10000", str(cm.exception))
        self.assertEqual(cm.exception.http, 401)
        self.assertIn("/cf/client/v4/user/tokens/verify", self.fake.seen)

    def test_cloudflare_refused_token_at_connect(self):
        key = _rand(40)
        with self.assertRaises(LpError) as cm:
            conn._cf_verify(key)
        self._clean(key, str(cm.exception))
        f = conn.fail_from(cm.exception)
        self.assertEqual(f.code, "forbidden")
        self._clean(key, f.message)

    def test_cloudflare_connect_token_env(self):
        key = _rand(40)
        with mock.patch.dict(os.environ, {"LPC_SEC_TEST_CF": key, "LP_HOME": tempfile.mkdtemp(prefix="lpc-sec-cf-")}):
            try:
                conn.connect_cloudflare(token_env="LPC_SEC_TEST_CF")
                self.fail("a refused token connected")
            except LpError as e:
                self._clean(key, str(e))
                self._clean(key, conn.fail_from(e).message)
            finally:
                shutil.rmtree(os.environ["LP_HOME"], ignore_errors=True)

    def test_github_error_redacted(self):
        key = "ghp_" + _rand(36)
        with self.assertRaises(conn.ApiError) as cm:
            conn.gh("GET", "/user/repos", token=key)
        self._clean(key, str(cm.exception))
        self.assertIn("HTTP 401", str(cm.exception))
        with self.assertRaises(LpError) as cm:
            conn._gh_verify(key)
        self._clean(key, str(cm.exception))

    def test_scrub_knows_run_tokens_and_pieces(self):
        key = _rand(40)
        conn._CF["token"] = key
        self._clean(key, conn.scrub("x %s y %s" % (key, key[3:20])))

    def test_vast_error_redacted(self):
        key = _rand(64)
        v = vastapi.Vast(base=self.base + "/vast", key=key)
        with self.assertRaises(vastapi.VastError) as cm:
            v.req("GET", "/bundles/", retries=0)
        self._clean(key, str(cm.exception))
        self.assertIn("HTTP 401", str(cm.exception))
        self.assertFalse(_runs(self.fake.OTHER, str(cm.exception)))

    def test_vast_retry_path_redacted(self):
        key = _rand(64)
        v = vastapi.Vast(base=self.base + "/vast", key=key)
        with mock.patch.object(vastapi.time, "sleep", lambda s: None):
            with self.assertRaises(vastapi.VastError) as cm:
                v.req("GET", "/boom/", retries=1)
        self._clean(key, str(cm.exception))
        self.assertIn("HTTP 500", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
