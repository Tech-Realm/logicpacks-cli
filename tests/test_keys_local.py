"""Key safety on one machine, with no registry: vault, masking, placeholder swap, host policy, run sessions, HTTPS
interception and response scrubbing. The registry URL points at a closed local port, so nothing leaves the machine."""
import base64
import http.client
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT, Echo, User, free_port  # noqa: E402

sys.path.insert(0, ROOT)
from lp import keyd  # noqa: E402

VAL = "sk-" + "lpLOCAL" + "7q6W5e4R3t2Y1u0I9oPz981"   # fake, built at runtime
VAL2 = "xoxb-" + "9876543210" + "-zyxwvutsrqPONMLK"


def jload(path):
    with open(path) as f:
        return json.load(f)


def py_get(url, env_name):
    """A child-process script that sends the placeholder in a header, the query and the body, and prints the response."""
    return ("import os,urllib.request;k=os.environ.get('%s','');"
            "req=urllib.request.Request('%s?q='+k,data=('{\"key\":\"'+k+'\"}').encode(),headers={'Authorization':'Bearer '+k});"
            "print(urllib.request.urlopen(req,timeout=60).read().decode());print('ENV',k)") % (env_name, url)


class LocalKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-keys-local-")
        cls.echo = Echo()
        cls.u = User("solo", "http://127.0.0.1:%d" % free_port(), cls.base)   # no registry listening there
        cls.u.lp("key", "add", "ECHO_KEY", "--provider", "test", "--hosts", "127.0.0.1", input=VAL + "\n")
        cls.u.lp("key", "add", "OTHER_KEY", "--hosts", "api.example.com", input=VAL2)
        cls.u.lp("keyd", "start")

    @classmethod
    def tearDownClass(cls):
        cls.u.stop()
        cls.echo.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_01_ls_masks(self):
        out = self.u.lp("key", "ls").stdout
        self.assertIn("sk-…981", out)
        self.assertNotIn(VAL, out)
        js = json.loads(self.u.lp("key", "ls", "--json").stdout)
        self.assertNotIn(VAL, json.dumps(js))
        self.assertNotIn(VAL2, json.dumps(js))

    def test_02_value_not_on_disk_or_in_logs(self):
        blob = self.u.files_text()
        for v in (VAL, VAL2):
            self.assertNotIn(v.encode(), blob)
            self.assertNotIn(base64.b64encode(v.encode()), blob)

    def test_03_value_never_from_argv(self):
        self.assertNotEqual(self.u.lp("key", "add", "ARGV_KEY", VAL, check=False).returncode, 0)

    def test_10_swap_only_for_allowed_host_and_scrub(self):
        n = len(self.echo.seen)
        p = self.u.lp("run", "--keys", "ECHO_KEY", "--", sys.executable, "-c", py_get(self.echo.url + "/anything", "ECHO_KEY"))
        sent = self.echo.seen[n:]
        self.assertTrue(sent)
        self.assertEqual(sent[-1]["headers"]["Authorization"], "Bearer " + VAL)   # upstream got the real value
        self.assertTrue(VAL in sent[-1]["path"] or urllib.parse.quote(VAL, safe="") in sent[-1]["path"], sent[-1]["path"])
        self.assertIn(VAL, sent[-1]["body"])
        self.assertNotIn(VAL, p.stdout + p.stderr)    # the child saw only the placeholder; the echo came back scrubbed
        self.assertIn("ENV lp_sealed_", p.stdout)
        with open(os.path.join(self.u.home, "keyd.log")) as f:
            log = f.read()
        self.assertIn("swap keys=ECHO_KEY", log)
        self.assertNotIn(VAL, log)

    def test_11_no_swap_for_other_hosts(self):
        n = len(self.echo.seen)
        self.u.lp("run", "--keys", "OTHER_KEY", "--", sys.executable, "-c", py_get(self.echo.url + "/x", "OTHER_KEY"))
        got = json.dumps(self.echo.seen[n:])
        self.assertNotIn(VAL2, got)
        self.assertIn("lp_sealed_", got)

    def test_12_no_swap_without_run_session(self):
        info = jload(os.path.join(self.u.home, "keyd.json"))
        ph = jload(os.path.join(self.u.home, "keys.json"))["ECHO_KEY"]["placeholder"]
        # a plain proxy request (absolute URI) straight to keyd: urllib's ProxyHandler would skip the proxy for 127.0.0.1
        # whenever the process's no_proxy / the Windows registry says so, and then the request never reached keyd
        conn = http.client.HTTPConnection("127.0.0.1", info["proxy_port"], timeout=10)
        try:
            conn.request("GET", self.echo.url + "/nosession?k=" + ph, headers={"Host": urllib.parse.urlsplit(self.echo.url).netloc})
            status = conn.getresponse().status
        finally:
            conn.close()
        self.assertEqual(status, 407)

    def test_13_control_api_needs_secret(self):
        info = jload(os.path.join(self.u.home, "keyd.json"))
        req = urllib.request.Request("http://127.0.0.1:%d/_lp/session" % info["proxy_port"], data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)

    def test_14_https_intercept_real_upstream(self):
        if os.environ.get("LP_SKIP_NET"):
            self.skipTest("network disabled")
        self.u.lp("key", "add", "HTTPBIN_KEY", "--hosts", "httpbin.org", input=VAL + "-hb\n")
        try:
            p = self.u.lp("run", "--keys", "HTTPBIN_KEY", "--", sys.executable, "-c", py_get("https://httpbin.org/anything", "HTTPBIN_KEY"),
                          check=False, timeout=120)
            if p.returncode != 0 and any(x in p.stderr for x in ("timed out", "502", "503", "504", "Errno")):
                self.skipTest("httpbin.org unavailable: " + p.stderr[-200:])
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn(VAL, p.stdout)
            self.assertIn('"Authorization": "Bearer lp_sealed_', p.stdout)
        finally:
            self.u.lp("key", "kill", "HTTPBIN_KEY", check=False)

    def _strict(self, keys):
        info = jload(os.path.join(self.u.home, "keyd.json"))
        req = urllib.request.Request("http://127.0.0.1:%d/_lp/session" % info["proxy_port"], method="POST",
                                     data=json.dumps({"keys": keys, "strict": True}).encode(),
                                     headers={"Content-Type": "application/json", "X-LP-Control": info["control"]})
        out = json.loads(urllib.request.urlopen(req, timeout=10).read())
        self.assertIs(out["strict"], True)
        auth = "Basic " + base64.b64encode(("lp:" + out["session"]).encode()).decode()
        return info, auth

    def _via(self, info, auth, url, headers=None, body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", info["proxy_port"], timeout=20)
        c.request("POST" if body else "GET", url, body=body, headers=dict({"Proxy-Authorization": auth}, **(headers or {})))
        r = c.getresponse()
        b = r.read().decode()
        c.close()
        return r.status, b

    def test_15_strict_session_swaps_only_in_credential_places(self):
        """lpws' sandboxed keys (security review H2): a placeholder in a body, the path, the query or another header is
        refused and nothing is sent; Authorization (alone, or after a scheme) is swapped; empty names swap nothing."""
        info, auth = self._strict(["ECHO_KEY"])
        ph = jload(os.path.join(self.u.home, "keys.json"))["ECHO_KEY"]["placeholder"]
        n = len(self.echo.seen)
        st, _ = self._via(info, auth, self.echo.url + "/ok", {"Authorization": "Bearer " + ph})
        self.assertEqual(st, 200)
        self.assertEqual(self.echo.seen[-1]["headers"]["Authorization"], "Bearer " + VAL)
        n = len(self.echo.seen)
        for url, hdr, body in ((self.echo.url + "/b", {"Authorization": "Bearer " + ph}, ('{"k":"%s"}' % ph).encode()),
                               (self.echo.url + "/q?note=" + ph, {}, None),
                               (self.echo.url + "/p/" + ph, {}, None),
                               (self.echo.url + "/h", {"X-Note": ph}, None),
                               (self.echo.url + "/h2", {"Authorization": "Bearer junk " + ph}, None),
                               (self.echo.url + "/q2?key=" + ph, {}, None)):
            st, b = self._via(info, auth, url, hdr, body)
            self.assertEqual(st, 403, url)
            self.assertIn("goes only in the Authorization header", b)
        self.assertEqual(len(self.echo.seen), n, "nothing reached the host")
        self.u.lp("key", "policy", "ECHO_KEY", "--header", "x-api-key", "--query", "key")
        try:
            for url, hdr in ((self.echo.url + "/xk", {"X-Api-Key": ph}), (self.echo.url + "/qk?key=" + ph, {})):
                self.assertEqual(self._via(info, auth, url, hdr)[0], 200, url)
                self.assertIn(VAL, json.dumps(self.echo.seen[-1]))
        finally:
            self.u.lp("key", "policy", "ECHO_KEY", "--header", "", "--query", "")
        info, auth = self._strict([])
        st, _ = self._via(info, auth, self.echo.url + "/none", {"Authorization": "Bearer " + ph})
        self.assertNotIn(VAL, json.dumps(self.echo.seen[-1]))

    def test_16_intercepted_host_is_pinned(self):
        """Inside an intercepted CONNECT the Host must be the CONNECT host (security review H5)."""
        import socket
        import ssl
        info, auth = self._strict(["ECHO_KEY"])
        port = int(self.echo.url.rsplit(":", 1)[1].split("/")[0])
        s = socket.create_connection(("127.0.0.1", info["proxy_port"]), timeout=20)
        s.sendall(("CONNECT 127.0.0.1:%d HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nProxy-Authorization: %s\r\n\r\n" % (port, port, auth)).encode())
        self.assertIn(b" 200 ", s.recv(4096))
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        t = ctx.wrap_socket(s, server_hostname="127.0.0.1")
        t.sendall(b"GET / HTTP/1.1\r\nHost: evil.example\r\nConnection: close\r\n\r\n")
        self.assertIn(b" 421 ", t.recv(4096))
        t.close()

    def test_17_pack_scope_matches_the_pack_however_named(self):
        """A key with --packs works for its pack named bare, as space/pack, @handle/pack or by folder path, and not for a
        same-named pack in another space (e2e r1-packs-key-packs-scope-raw-ref-match)."""
        spaces = os.path.join(self.base, "myspaces")   # folders of your own (outside ~/.logicpacks/spaces): no consent step
        cfg = jload(os.path.join(self.u.home, "config.json")) if os.path.exists(os.path.join(self.u.home, "config.json")) else {}
        cfg.update(spaces_path=[spaces], handle="solo")
        with open(os.path.join(self.u.home, "config.json"), "w") as f:
            json.dump(cfg, f)
        for sid in ("solo-packs", "other-space"):
            os.makedirs(os.path.join(spaces, sid, "scoped"), exist_ok=True)
            with open(os.path.join(spaces, sid, "space.yaml"), "w") as f:
                f.write("id: %s\ntitle: t\nowner: solo\n" % sid)
            with open(os.path.join(spaces, sid, "scoped", "pack.yaml"), "w") as f:
                f.write("name: scoped\nversion: 0.1.0\nsummary: t\n")
        val = VAL + "-scoped"
        self.u.lp("key", "add", "SCOPED_KEY", "--hosts", "127.0.0.1", "--packs", "@solo/scoped", input=val + "\n")
        self.assertEqual(jload(os.path.join(self.u.home, "keys.json"))["SCOPED_KEY"]["packs"], ["solo-packs/scoped"])
        mine = os.path.join(spaces, "solo-packs", "scoped")
        for ref in ("solo-packs/scoped", "@solo/scoped", mine):
            n = len(self.echo.seen)
            self.u.lp("run", "--pack", ref, "--keys", "SCOPED_KEY", "--", sys.executable, "-c",
                      py_get(self.echo.url + "/scoped", "SCOPED_KEY"), check=False)
            self.assertIn(val, json.dumps(self.echo.seen[n:]), ref)
        n = len(self.echo.seen)
        p = self.u.lp("run", "--pack", "other-space/scoped", "--keys", "SCOPED_KEY", "--", sys.executable, "-c",
                      py_get(self.echo.url + "/scoped", "SCOPED_KEY"), check=False)
        self.assertNotIn(val, json.dumps(self.echo.seen[n:]))
        self.assertIn("403", p.stdout + p.stderr)   # keyd: key SCOPED_KEY is not allowed for pack other-space/scoped

    def test_90_kill_removes_value(self):
        self.u.lp("key", "add", "KILL_ME", "--hosts", "127.0.0.1", input=VAL + "-kill\n")
        self.u.lp("key", "kill", "KILL_ME")
        js = json.loads(self.u.lp("key", "ls", "--json").stdout)
        self.assertNotIn("KILL_ME", [k["name"] for k in js["keys"]])


class Scrub(unittest.TestCase):
    def test_all_encodings_scrubbed(self):
        v, ph = "sk-" + "Scrub" + "Me0123456789abcdef", "lp_sealed_cccccccccccc"
        body = ("raw=%s url=%s b64=%s" % (v, urllib.parse.quote(v, safe=""), base64.b64encode(v.encode()).decode())).encode()
        out = keyd.scrub(body, [(v, ph)])
        self.assertNotIn(v.encode(), out)
        self.assertNotIn(base64.b64encode(v.encode()), out)
        self.assertEqual(out.count(ph.encode()), 3)

    def test_host_allowed(self):
        self.assertTrue(keyd.host_allowed("api.openai.com", ["api.openai.com"]))
        self.assertTrue(keyd.host_allowed("shop.myshopify.com", ["*.myshopify.com"]))
        self.assertFalse(keyd.host_allowed("api.openai.com.evil.example", ["api.openai.com"]))
        self.assertFalse(keyd.host_allowed("anything", []))


if __name__ == "__main__":
    unittest.main()
