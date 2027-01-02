"""perf/lpc/doctor_time.py: numbers, resolver summary (counts only), the network breakdown against a local server and an
unresolvable host, and an end-to-end run of the real `lpc doctor` from this checkout against a local fake API."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "perf", "lpc", "doctor_time.py")
_spec = importlib.util.spec_from_file_location("lpc_doctor_time", TOOL)
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)


class _Health(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'{"ok": true}' if self.path == "/v1/health" else b"no"
        self.send_response(200 if self.path == "/v1/health" else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeApi:
    def __enter__(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % self.srv.server_address[1]

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


class TestBits(unittest.TestCase):
    def test_summarize(self):
        self.assertEqual(D.summarize([]), {"n": 0})
        s = D.summarize([1.0, 2.0, 3.0, 4.0])
        self.assertEqual((s["n"], s["p50"], s["min"], s["max"]), (4, 2.5, 1.0, 4.0))

    def test_resolver_counts_only(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write("# c\nnameserver 10.1.2.3\nnameserver 10.1.2.4\nsearch corp.example lan\noptions timeout:2 attempts:1\n")
        self.addCleanup(os.remove, f.name)
        r = D.resolver(f.name)
        self.assertEqual(r, {"nameservers": 2, "search_domains": 2, "options": ["timeout:2", "attempts:1"]})
        self.assertNotIn("10.1.2.3", json.dumps(r))
        self.assertNotIn("corp.example", json.dumps(r))
        self.assertIsNone(D.resolver(f.name + ".missing"))

    def test_machine_fields(self):
        m = D.machine()
        self.assertEqual(set(m), {"os", "os_release", "arch", "libc", "python", "resolver"})
        self.assertNotEqual(m["libc"], "")

    def test_api_base(self):
        self.assertEqual(D.api_base("http://x.example/"), "http://x.example")


class TestNet(unittest.TestCase):
    def test_breakdown_against_local_server(self):
        with FakeApi() as base:
            r = D.net_breakdown(base)
        self.assertEqual(r["errors"], {})
        self.assertEqual(r["status"], 200)
        self.assertEqual(r["family"], "ipv4")
        for k in ("dns_ms", "connect_ms", "http_ms"):
            self.assertIsNotNone(r[k], k)
            self.assertGreaterEqual(r[k], 0, k)
        self.assertIsNone(r["tls_ms"])                       # plain http: no TLS step

    def test_unresolvable_host_is_timed_and_stops(self):
        r = D.net_breakdown("https://no-such-host.invalid")
        self.assertIn("dns_ms", r["errors"])
        self.assertIsNotNone(r["dns_ms"])
        self.assertIsNone(r["connect_ms"])
        self.assertIsNone(r["status"])

    def test_refused_connect_is_an_error(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                           # nothing listens there now
        r = D.net_breakdown("http://127.0.0.1:%d" % port)
        self.assertIn("connect_ms", r["errors"])
        self.assertIsNone(r["http_ms"])


class TestEndToEnd(unittest.TestCase):
    def _run(self, args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_")}
        return subprocess.run([sys.executable, TOOL] + args, cwd=ROOT, env=env, capture_output=True, timeout=240)

    def test_real_doctor_against_fake_api(self):
        with FakeApi() as base:
            r = self._run(["--lpc", ROOT, "-n", "2", "--warmup", "0", "--base", base, "--label", "t"])
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        d = json.loads(r.stdout)
        self.assertEqual(d["errors"], [])
        self.assertEqual(d["label"], "t")
        self.assertEqual(d["api_host"], "127.0.0.1")
        for k in ("doctor_ms", "doctor_api_off_ms", "api_probe_ms", "dns_ms", "connect_ms", "http_ms"):
            self.assertEqual(d["metrics"][k]["n"], 2, k)
        self.assertEqual(d["http_status"], [200])
        self.assertTrue(d["doctor_api_row"]["ok"], d["doctor_api_row"])
        self.assertIn("lpc doctor on", r.stderr.decode())

    def test_api_down_is_measured_not_a_failure(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        r = self._run(["--lpc", ROOT, "-n", "1", "--warmup", "0", "--base", "http://127.0.0.1:%d" % port, "-q"])
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        d = json.loads(r.stdout)
        self.assertFalse(d["doctor_api_row"]["ok"])
        self.assertIn("connect_ms", d["net_errors"])

    def test_not_a_checkout_exits_2(self):
        with tempfile.TemporaryDirectory() as t:
            r = self._run(["--lpc", t, "-q"])
        self.assertEqual(r.returncode, 2)
        self.assertFalse(json.loads(r.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
