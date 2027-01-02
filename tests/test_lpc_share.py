"""lpc share (lp/lpc/share.py, lp/lpc/cloudflared.py): cloudflared download + sha256, where the link comes from (LogicPacks API ->
named, else quick with the plain note, --domain -> the person's own Cloudflare), clean-up on stop and on failure.
The real tunnel end to end: tests/e2e_lpc_share.py."""
import hashlib
import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp.lpc import cloudflared, share  # noqa: E402


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class CloudflaredTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-share-test-")
        self.env = mock.patch.dict(os.environ, {"LP_HOME": self.home})
        self.env.start()
        os.environ.pop("LPC_CLOUDFLARED", None)

    def tearDown(self):
        self.env.stop()

    def test_every_os_arch_has_a_pinned_hash(self):
        cases = {("darwin", "arm64"): "cloudflared-darwin-arm64.tgz", ("darwin", "x86_64"): "cloudflared-darwin-amd64.tgz",
                 ("linux", "x86_64"): "cloudflared-linux-amd64", ("linux", "aarch64"): "cloudflared-linux-arm64",
                 ("win32", "AMD64"): "cloudflared-windows-amd64.exe", ("win32", "ARM64"): "cloudflared-windows-amd64.exe",
                 ("win32", "x86"): "cloudflared-windows-386.exe"}
        for (pl, m), want in cases.items():
            self.assertEqual(cloudflared.asset(pl, m), want)
            self.assertRegex(cloudflared.SHA256[want], r"^[0-9a-f]{64}$")
        with self.assertRaises(cloudflared.CfError):
            cloudflared.asset("linux", "riscv64")

    def _serve(self, payload, calls):
        def opener(req, timeout=0):
            calls.append(req.full_url)
            return Resp(payload)
        return opener

    def test_download_checked_extracted_and_cached(self):
        exe = b"#!/bin/sh\necho cloudflared fake\n"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            ti = tarfile.TarInfo("cloudflared")
            ti.size = len(exe)
            t.addfile(ti, io.BytesIO(exe))
        tgz = buf.getvalue()
        calls = []
        with mock.patch.object(cloudflared, "asset", return_value="cloudflared-darwin-arm64.tgz"), \
                mock.patch.dict(cloudflared.SHA256, {"cloudflared-darwin-arm64.tgz": hashlib.sha256(tgz).hexdigest()}):
            p = cloudflared.ensure(opener=self._serve(tgz, calls))
            self.assertEqual(open(p, "rb").read(), exe)
            self.assertTrue(calls[0].endswith("/%s/cloudflared-darwin-arm64.tgz" % cloudflared.VERSION))
            self.assertTrue(p.startswith(os.path.join(self.home, "bin")))
            cloudflared.ensure(opener=self._serve(tgz, calls))
            self.assertEqual(len(calls), 1, "a verified cache is used as it is")
            with open(p, "ab") as f:
                f.write(b"tampered")
            p2 = cloudflared.ensure(opener=self._serve(tgz, calls))
            self.assertEqual(len(calls), 2, "a changed cached binary is fetched again")
            self.assertEqual(open(p2, "rb").read(), exe)

    def test_wrong_hash_is_refused_and_deleted(self):
        calls = []
        with mock.patch.object(cloudflared, "asset", return_value="cloudflared-linux-amd64"):
            with self.assertRaises(cloudflared.CfError) as c:
                cloudflared.ensure(opener=self._serve(b"evil", calls))
        self.assertIn("sha256", str(c.exception))
        self.assertEqual([f for f in os.listdir(os.path.join(self.home, "bin")) if f.startswith("cloudflared")], [])

    def test_network_errors_in_plain_words(self):
        """OFF-04: urllib's text never reaches the person; the words still say 'download' (share maps that to exit 12)."""
        import urllib.error

        def refused(req, timeout=0):
            raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))

        def tunnel503(req, timeout=0):
            raise urllib.error.URLError(OSError("Tunnel connection failed: 503 Service Unavailable"))
        with mock.patch.object(cloudflared, "asset", return_value="cloudflared-linux-amd64"):
            for op, word in ((refused, "not answering"), (tunnel503, "cannot reach github.com")):
                with self.assertRaises(cloudflared.CfError) as c:
                    cloudflared.ensure(opener=op)
                msg = str(c.exception)
                self.assertIn(word, msg)
                self.assertIn("could not download cloudflared", msg)
                self.assertNotRegex(msg, r"<urlopen error|\[Errno|HTTP Error|Tunnel connection failed")
                with self.assertRaises(share._out().Fail) as f:
                    share._fail(c.exception)
                self.assertEqual(f.exception.code, "network")

    def test_real_sockets_blackhole_in_budget_and_tampered_refused(self):
        """OFF-05 + ACCEPT: no test opener, real urllib through netfetch. A server that accepts and never answers is given
        up on in under 12 s (default timeouts); a served file with the wrong bytes is refused, nothing left in bin/."""
        import http.server
        import threading
        import time
        from tests.test_lpc_netfetch import Blackhole

        class Evil(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(b"evil")

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Evil)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        hole = Blackhole()
        clean = {k: "" for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")}
        clean.update(no_proxy="127.0.0.1", NO_PROXY="127.0.0.1")
        try:
            with mock.patch.dict(os.environ, clean), \
                    mock.patch.object(cloudflared, "asset", return_value="cloudflared-linux-amd64"):
                for k in ("LPC_NET_CONNECT_S", "LPC_NET_FIRST_S", "LPC_NET_IDLE_S", "LPC_NET_TOTAL_S"):
                    os.environ.pop(k, None)
                with mock.patch.object(cloudflared, "URL", "http://127.0.0.1:%d/{version}/{asset}" % hole.port):
                    t0 = time.monotonic()
                    with self.assertRaises(cloudflared.CfError) as c:
                        cloudflared.ensure()
                    self.assertLess(time.monotonic() - t0, 12)
                    self.assertIn("did not answer", str(c.exception))
                    with self.assertRaises(share._out().Fail) as f:
                        share._fail(c.exception)
                    self.assertEqual(f.exception.code, "network")
                with mock.patch.object(cloudflared, "URL", "http://127.0.0.1:%d/{version}/{asset}" % srv.server_address[1]):
                    with self.assertRaises(cloudflared.CfError) as c:
                        cloudflared.ensure()
                    self.assertIn("sha256", str(c.exception))
                    self.assertEqual([x for x in os.listdir(os.path.join(self.home, "bin")) if x.startswith("cloudflared")], [])
        finally:
            hole.close()
            srv.shutdown()
            srv.server_close()

    def test_slow_download_says_it_is_moving(self):
        """A slow link: `say` gets progress lines (MB so far of MB), so `lpc share` never looks hung while cloudflared comes."""
        from lp.lpc import netfetch
        lines = []

        def slow(url, dest, sha, op, progress):
            progress(7_700_000, 38_000_000)
            progress(9_000_000, None)
            raise netfetch.NetError("timeout", "the download from github.com stalled (no data for 10 s)")
        with mock.patch.object(cloudflared, "asset", return_value="cloudflared-linux-amd64"), \
                mock.patch.object(cloudflared, "_fetch", side_effect=slow):
            with self.assertRaises(cloudflared.CfError):
                cloudflared.ensure(say=lines.append)
        self.assertEqual(lines[1:], ["  cloudflared: 7.7 MB of 38.0 MB so far", "  cloudflared: 9.0 MB so far"])

    def test_own_binary_env(self):
        f = os.path.join(self.home, "mycf")
        open(f, "w").close()
        with mock.patch.dict(os.environ, {"LPC_CLOUDFLARED": f}):
            self.assertEqual(cloudflared.ensure(), f)


class FakeCF:
    def __init__(self, zones=None, existing=None, fail_dns=False):
        self.calls, self.zones, self.existing, self.fail_dns = [], zones or [], existing or [], fail_dns

    def __call__(self, method, path, body=None, query=None):
        self.calls.append((method, path, body))
        if path == "/zones":
            return self.zones
        if path.endswith("/dns_records") and method == "GET":
            return self.existing
        if path.endswith("/cfd_tunnel") and method == "POST":
            assert body["config_src"] == "local"
            return {"id": "tun-1"}
        if path.endswith("/dns_records") and method == "POST":
            if self.fail_dns:
                raise RuntimeError("dns refused")
            return {"id": "rec-1"}
        if path.endswith("/token"):
            return "TOKEN-xyz"
        return {}


class DomainTest(unittest.TestCase):
    Z = [{"id": "z1", "name": "example.com"}, {"id": "z2", "name": "shop.example.com"}]

    def test_zone_for_takes_the_longest(self):
        self.assertEqual(share.zone_for("a.shop.example.com", self.Z)["id"], "z2")
        self.assertEqual(share.zone_for("app.example.com", self.Z)["id"], "z1")
        self.assertIsNone(share.zone_for("app.example.org", self.Z))
        self.assertIsNone(share.zone_for("badexample.com", self.Z))

    def test_tunnel_and_cname_in_their_account(self):
        cf = FakeCF(self.Z)
        t = share.domain_tunnel("app.example.com", cf, "acc")
        self.assertEqual((t["id"], t["token"], t["url"], t["zone"], t["dns"]), ("tun-1", "TOKEN-xyz", "https://app.example.com", "z1", "rec-1"))
        dns = [c for c in cf.calls if c[0] == "POST" and c[1].endswith("/dns_records")][0][2]
        self.assertEqual((dns["type"], dns["name"], dns["content"], dns["proxied"]), ("CNAME", "app.example.com", "tun-1.cfargotunnel.com", True))
        share.domain_cleanup(t, cf)
        dels = [c[1] for c in cf.calls if c[0] == "DELETE"]
        self.assertEqual(dels, ["/zones/z1/dns_records/rec-1", "/accounts/acc/cfd_tunnel/tun-1/connections", "/accounts/acc/cfd_tunnel/tun-1"])

    def test_refusals_and_rollback(self):
        with self.assertRaises(share.ShareError):
            share.domain_tunnel("not a host", FakeCF(self.Z), "acc")
        with self.assertRaises(share.ShareError):
            share.domain_tunnel("app.example.org", FakeCF(self.Z), "acc")
        with self.assertRaises(share.ShareError):
            share.domain_tunnel("app.example.com", FakeCF(self.Z, existing=[{"id": "x"}]), "acc")
        cf = FakeCF(self.Z, fail_dns=True)
        with self.assertRaises(RuntimeError):
            share.domain_tunnel("app.example.com", cf, "acc")
        self.assertIn(("DELETE", "/accounts/acc/cfd_tunnel/tun-1", None), cf.calls, "a half-made tunnel is removed")


class FakeOwner:
    def __init__(self, ent, cookie=None):
        self.calls = []
        self.url = None
        FakeOwner.last = self

    def start(self):
        self.calls.append("start")
        return {"port": 4242, "host": "sec.lpshare.internal"}

    def set_url(self, url):
        self.calls.append(("url", url))
        self.url = url

    def invite(self, role, name):
        self.calls.append(("invite", role, name))
        return {"link": "%s/pair#token=TOK-%s" % (self.url, role)}

    def people(self):
        return []

    def stop(self):
        self.calls.append("stop")


class FakeProc:
    pid = 0

    def poll(self):
        return None


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-share-flow-")
        self.dir = tempfile.mkdtemp(prefix="lpc-share-dir-")
        self.p = [mock.patch.dict(os.environ, {"LP_HOME": self.home}),
                  mock.patch.object(share.cloudflared, "ensure", return_value="/bin/cloudflared"),
                  mock.patch.object(share, "ensure_lpws", return_value={"port": 1, "bin": "lpws", "state": self.home, "ours": False}),
                  mock.patch.object(share, "Owner", FakeOwner)]
        for x in self.p:
            x.start()
        self.cf = mock.patch.object(share, "start_cloudflared", return_value=(FakeProc(), "https://abc-def.trycloudflare.com"))
        self.started = self.cf.start()

    def tearDown(self):
        for x in self.p + [self.cf]:
            x.stop()
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_api_offline_quick_tunnel_says_so(self):
        with mock.patch.object(share, "api_tunnel", return_value=None):
            s = share.share(self.dir)
        self.assertEqual((s.mode, s.url, s.note), ("quick", "https://abc-def.trycloudflare.com", share.TEMP_NOTE))
        self.assertEqual(share.TEMP_NOTE, "temporary link (trycloudflare), our own links come back when LogicPacks API is online")
        self.assertEqual(s.links["viewer"], "https://abc-def.trycloudflare.com/pair#token=TOK-viewer")
        self.assertIn(("url", "https://abc-def.trycloudflare.com"), FakeOwner.last.calls, "the tunnel address goes to lpws before any invite")
        self.assertIn("developer", s.links)
        args = self.started.call_args
        self.assertEqual(args[0][1:3], (4242, "sec.lpshare.internal"), "cloudflared points at the share port with the Host secret")
        self.assertIsNone(args[1]["token"])
        self.assertTrue(os.path.isfile(share.state_file(share.folder_of(self.dir))))
        rec = share._read(share.state_file(share.folder_of(self.dir)))
        share._write(share.state_file(share.folder_of(self.dir)), dict(rec, pid=os.getppid()))
        with self.assertRaises(share.ShareError):
            share.share(self.dir)   # another live lpc share holds this folder
        share._write(share.state_file(share.folder_of(self.dir)), rec)
        s.stop()
        self.assertIn("stop", FakeOwner.last.calls)
        self.assertFalse(os.path.isfile(share.state_file(share.folder_of(self.dir))))

    def test_api_named_tunnel(self):
        t = {"id": "t9", "token": "TT", "hostname": "brave-otter-7k2q-lpc.share.example", "url": "https://brave-otter-7k2q-lpc.share.example"}
        with mock.patch.object(share, "api_tunnel", return_value=t), mock.patch.object(share, "api_delete") as d:
            s = share.share(self.dir, role="viewer")
            self.assertEqual((s.mode, s.note, s.url), ("named", "", t["url"]))
            self.assertEqual(self.started.call_args[1]["token"], "TT")
            self.assertEqual(list(s.links), ["viewer", "developer"])
            s.stop()
            d.assert_called_once_with("t9")

    def test_cloudflared_failure_closes_the_share_port_and_the_api_tunnel(self):
        t = {"id": "t9", "token": "TT", "hostname": "h", "url": "https://h"}
        self.started.side_effect = share.ShareError("cloudflared exited")
        with mock.patch.object(share, "api_tunnel", return_value=t), mock.patch.object(share, "api_delete") as d:
            with self.assertRaises(share.ShareError):
                share.share(self.dir)
            d.assert_called_once_with("t9")
        self.assertEqual(FakeOwner.last.calls[-1], "stop")


class ApiTest(unittest.TestCase):
    def test_api_never_blocks_the_share(self):
        with mock.patch.dict(os.environ, {"LPC_SHARE_NO_API": "1"}):
            self.assertIsNone(share.api_tunnel("x"))
        os.environ.pop("LPC_SHARE_NO_API", None)
        with mock.patch.object(share, "_registry", side_effect=OSError("offline")):
            self.assertIsNone(share.api_tunnel("x"))
        reg = mock.Mock()
        reg.post.return_value = {"error": "nope"}
        with mock.patch.object(share, "_registry", return_value=reg):
            self.assertIsNone(share.api_tunnel("x"))
        reg.post.return_value = {"id": "a", "token": "b", "hostname": "n-lpc.share.example"}
        with mock.patch.object(share, "_registry", return_value=reg):
            self.assertEqual(share.api_tunnel("x")["url"], "https://n-lpc.share.example")
        self.assertEqual(reg.post.call_args[0][0], "/v1/share/tunnels")

    def test_api_down_says_why(self):
        # signed in, the API refuses / times out / says 5xx: the quick link's "why" names it (was null: cross e2e hub+share+zones)
        os.environ.pop("LPC_SHARE_NO_API", None)
        reg = mock.Mock()
        reg.post.side_effect = OSError("connection refused")
        with mock.patch.object(share, "_registry", return_value=reg):
            self.assertIsNone(share.api_tunnel("x"))
        self.assertEqual(share.WHY["text"], share.API_DOWN)
        reg.post.side_effect = None
        reg.post.return_value = {"error": "nope"}
        with mock.patch.object(share, "_registry", return_value=reg):
            self.assertIsNone(share.api_tunnel("x"))
        self.assertEqual(share.WHY["text"], share.API_NO_LINK)
        reg.post.return_value = {"id": "a", "token": "b", "hostname": "n-lpc.share.example"}
        with mock.patch.object(share, "_registry", return_value=reg):
            share.api_tunnel("x")
        self.assertIsNone(share.WHY["text"])


class AccountTest(unittest.TestCase):
    """lp.lpc.account (M14a contract): credentials("share") decides; route credits -> Bearer headers at its api_base."""

    def _fake(self, route, why=None):
        import types
        m = types.ModuleType("lp.lpc.account")
        c = types.SimpleNamespace(route=route, why=why, api_base="https://api.example.test/", headers=lambda: {"Authorization": "Bearer lpk_x"})
        m.credentials = lambda feature: (self.assertEqual(feature, "share"), c)[1]
        return mock.patch.dict(sys.modules, {"lp.lpc.account": m})

    def test_credits_route_uses_the_account(self):
        with self._fake("credits"):
            r = share._registry()
        self.assertIsInstance(r, share._AccountApi)
        self.assertEqual((r.base, r.h), ("https://api.example.test", {"Authorization": "Bearer lpk_x"}))

    def test_no_route_means_quick_and_says_why(self):
        with self._fake("none", "Sign in first: lpc login."), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LPC_SHARE_NO_API", None)
            self.assertIsNone(share.api_tunnel("x"))
        self.assertEqual(share.WHY["text"], "Sign in first: lpc login.")


def _wait_until_zombie(tc, pid, secs=60):
    """Block until the child has ended, without reaping it (it stays a zombie for the code under test to reap)."""
    if hasattr(os, "waitid"):                           # Linux, and macOS from Python 3.13
        import threading
        t = threading.Thread(target=os.waitid, args=(os.P_PID, pid, os.WEXITED | os.WNOWAIT), daemon=True)
        t.start()
        t.join(secs)                                     # waitid has no timeout of its own: a child that never ends fails here
        if t.is_alive():
            tc.fail("child %d did not end in %d s" % (pid, secs))
        return
    import subprocess
    import time
    end = time.time() + secs
    while time.time() < end:                            # macOS before 3.13: ps says Z
        st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if st.startswith("Z"):
            return
        time.sleep(0.02)
    tc.fail("child %d did not end in %d s" % (pid, secs))


class FixesTest(unittest.TestCase):
    """e2e-share-mtunnel: what tests/lpc_e2e/test_e2e_share_named.py found."""

    def test_domain_uses_lpc_conn(self):
        from lp.lpc import conn
        self.assertIs(share._conn(), conn)

    def test_api_refusal_keeps_its_plain_sentence(self):
        import urllib.error
        body = io.BytesIO(b'{"error": "Share links on our domain are switched off right now.", "kind": "share_off"}')
        e = urllib.error.HTTPError("http://x/v1/share/tunnels", 503, "x", {}, body)
        self.assertEqual(share._api_why(e), "Share links on our domain are switched off right now.")
        e = urllib.error.HTTPError("http://x", 502, "x", {}, io.BytesIO(b"<html>"))
        self.assertIn("502", share._api_why(e))
        self.assertEqual(share._api_why(urllib.error.URLError("refused")), share.API_DOWN)

    def test_kill_reaps_our_own_child_at_once(self):
        import subprocess
        import time
        if share.IS_WIN:
            self.skipTest("zombies are a POSIX thing")
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        _wait_until_zombie(self, p.pid)     # ended, not waited for: a zombie (not "0.5 s is enough to start and end python")
        t0 = time.time()
        share.kill(p.pid)
        self.assertLess(time.time() - t0, 1.0)
        self.assertFalse(share.pid_alive(p.pid))
        p.returncode = 0                    # reaped by share.kill, not by Popen

    def test_domain_cleanup_stops_on_404(self):
        calls = []

        class Gone(Exception):
            http = 404

        def cf(m, p, body=None, query=None):
            calls.append(p)
            raise Gone()
        share.domain_cleanup({"zone": "z", "dns": "r", "account": "a", "id": "t"}, cf)
        self.assertEqual(len(calls), 3, "one try per step when it is gone already")

    def test_lp_errors_map_to_lpc_exits(self):
        from lp.lpc import out
        from lp.util import LpError
        for code, name in ((12, "network"), (9, "missing_dependency"), (13, "forbidden"), (1, "error")):
            with self.assertRaises(out.Fail) as c:
                share._fail(LpError("x", code=code))
            self.assertEqual(c.exception.code, name)
        with self.assertRaises(out.Fail) as c:
            share._fail(share.ShareError("app.x.com already has a DNS record in your account; pick a new name or remove it first"))
        self.assertEqual(c.exception.code, "conflict")


if __name__ == "__main__":
    unittest.main()
