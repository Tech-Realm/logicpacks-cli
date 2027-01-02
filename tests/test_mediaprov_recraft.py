"""lp/mediaprov/recraft.py: Recraft images with your own key, against a local http.server that plays the Recraft API
(OpenAI-style /v1/images/generations) and a second one that plays the image CDN (PNG, WEBP and SVG). Real urllib, no network."""
import base64
import http.server
import json
import os
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import recraft as rc  # noqa: E402

KEY = "rc" + "-fake-token-0123456789abcdefWXYZ"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24
SVG = b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'


class Server:
    def __init__(self, handler):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Base(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=()):
        b = json.dumps(body).encode() if not isinstance(body, bytes) else body
        self.send_response(code)
        for h in headers:
            self.send_header(*h)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


class CDN(Base):
    seen = []
    files = {"/a.svg": (SVG, "image/svg+xml"), "/a.png": (PNG, "image/png"), "/b.webp": (WEBP, "image/webp"),
             "/page.png": (b"<html>expired</html>", "text/html"), "/odd.svg": (b"%PDF-1.4 not svg", "application/pdf")}

    def do_GET(self):
        CDN.seen.append((self.path, self.headers.get("Authorization")))
        body, ctype = CDN.files.get(self.path, (b"", "text/plain"))
        self._send(200 if body else 404, body, ctype)


class API(Base):
    seen = []
    scenario = "ok"
    cdn = ""

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        API.seen.append((self.path, self.headers.get("Authorization"), body))
        sent = (self.headers.get("Authorization") or "")[7:]
        s = API.scenario
        if self.path != "/v1/images/generations":
            return self._send(404, {"code": "not_found", "message": "no such path"})
        if sent != KEY:
            return self._send(401, {"code": "unauthorized", "message": "token %s (%s...) is not valid" % (sent, sent[:9])})
        if s == "credits":
            return self._send(400, {"code": "not_enough_credits", "message": "Not enough credits"})
        if s == "402":
            return self._send(402, {"error": {"message": "payment required"}})
        if s == "429":
            return self._send(429, {"message": "Too many requests"})
        if s == "moderation":
            return self._send(400, {"code": "content_moderation", "message": "The prompt was flagged by moderation"})
        if s == "422":
            return self._send(422, {"detail": "size must be one of the listed sizes"})
        if s == "500":
            return self._send(500, b"Internal Server Error", "text/plain")
        if s == "redirect":
            return self._send(307, b"", headers=[("Location", API.cdn + "/a.png")])
        if s == "b64":
            return self._send(200, {"created": 1, "data": [{"b64_json": base64.b64encode(PNG).decode(), "image_id": "b64-1"}]})
        if s == "page":
            return self._send(200, {"data": [{"url": API.cdn + "/page.png"}]})
        if s == "badvector":
            return self._send(200, {"data": [{"url": API.cdn + "/odd.svg"}]})
        if s == "empty":
            return self._send(200, {"data": []})
        if s == "notjson":
            return self._send(200, b"<html>hi</html>", "text/html")
        if body.get("style") in ("vector_illustration", "icon"):
            return self._send(200, {"created": 1, "data": [{"url": API.cdn + "/a.svg", "image_id": "vec-1"}]})
        data = [{"url": API.cdn + ("/a.png" if i % 2 == 0 else "/b.webp"), "image_id": "img-%d" % (i + 1)}
                for i in range(body.get("n", 1))]
        self._send(200, {"created": 1, "data": data})


class RecraftTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api, cls.cdn = Server(API), Server(CDN)
        API.cdn = cls.cdn.url

    @classmethod
    def tearDownClass(cls):
        cls.api.close()
        cls.cdn.close()

    def setUp(self):
        API.seen, CDN.seen, API.scenario = [], [], "ok"
        self.env = mock.patch.dict(os.environ, {rc.BASE_ENV: self.api.url + "/v1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def gen(self, model="recraftv3", prompt="a lighthouse at dusk", opts=None, key=KEY, **kw):
        return rc.generate(model, prompt, opts or {}, key, **kw)

    def err(self, code, *a, **kw):
        with self.assertRaises(rc.ProviderError) as c:
            self.gen(*a, **kw)
        e = c.exception
        self.assertEqual(e.code, code, str(e))
        self.assertEqual(e.provider, "recraft")
        self.assertNotIn(KEY, str(e))
        self.assertNotIn(KEY[3:12], str(e))
        return e

    # ------------------------------------------------------------------ contract shape
    def test_contract_exports(self):
        self.assertEqual(rc.PROVIDER["id"], "recraft")
        self.assertEqual(rc.PROVIDER["keys"], ["RECRAFT_API_TOKEN"])
        self.assertEqual(rc.PROVIDER["base"], rc.DEFAULT_BASE)
        self.assertEqual(set(rc.CODES), {"auth", "quota", "refused", "bad_input", "timeout", "provider"})
        self.assertIsInstance(rc.MODELS, list)
        for m in rc.MODELS:
            mid = m["id"]
            self.assertEqual(mid, "own:recraft/" + m["model"])
            self.assertEqual((m["provider"], m["api"]), ("recraft", "recraft"))
            self.assertEqual(m["kind"], "image", mid)
            for k in ("label", "note", "ratios", "images", "provider", "styles"):
                self.assertIn(k, m, (mid, k))
            self.assertIn("vector_illustration", m["styles"])
            json.dumps(m)
        self.assertEqual(rc.DEFAULT_BASE, "https://external.api.recraft.ai/v1")

    # ------------------------------------------------------------------ success
    def test_realistic_png(self):
        r = self.gen(opts={"style": "realistic_image", "ratio": "16:9"})
        f = r["files"][0]
        self.assertEqual((f["bytes"], f["mime"], f["ext"], f["name"]), (PNG, "image/png", "png", "img-1.png"))
        self.assertEqual(API.seen[0][2], {"prompt": "a lighthouse at dusk", "model": "recraftv3", "style": "realistic_image",
                                          "size": "1820x1024", "n": 1, "response_format": "url"})
        self.assertEqual(API.seen[0][1], "Bearer " + KEY)
        self.assertEqual(CDN.seen, [("/a.png", None)])                     # the key never goes to the image host
        self.assertEqual((r["provider"], r["model"], r["job"], r["kind"], r["status"]),
                         ("recraft", "own:recraft/recraftv3", "img-1", "image", "done"))
        self.assertEqual(r["meta"], {"style": "realistic_image", "size": "1820x1024", "n": 1})
        self.assertNotIn("untrusted", f)
        self.assertNotIn("path", f)

    def test_vector_is_svg(self):
        r = self.gen(opts={"style": "vector_illustration", "substyle": "line_art"})
        f = r["files"][0]
        self.assertEqual((f["bytes"], f["mime"], f["ext"], f["name"]), (SVG, "image/svg+xml", "svg", "vec-1.svg"))
        self.assertIs(f["untrusted"], True)
        self.assertEqual(API.seen[0][2]["substyle"], "line_art")
        r = self.gen(model="recraftv2", opts={"style": "icon"})
        self.assertEqual(r["files"][0]["mime"], "image/svg+xml")

    def test_digital_illustration_many_and_webp(self):
        r = self.gen(opts={"style": "digital_illustration", "n": 2, "size": "1024X1365", "negative_prompt": "text"})
        self.assertEqual([f["mime"] for f in r["files"]], ["image/png", "image/webp"])
        self.assertEqual(r["job"], "img-1,img-2")
        b = API.seen[0][2]
        self.assertEqual((b["size"], b["n"], b["negative_prompt"]), ("1024x1365", 2, "text"))

    def test_b64_json(self):
        API.scenario = "b64"
        r = self.gen()
        self.assertEqual((r["files"][0]["bytes"], r["files"][0]["mime"], r["files"][0]["url"]), (PNG, "image/png", None))
        self.assertEqual(CDN.seen, [])

    def test_injected_http_and_svg_without_xml_header(self):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append((method, url, headers.get("Authorization")))
            if method == "POST":
                return 200, {}, json.dumps({"data": [{"url": "https://img.example/v.svg"}]}).encode()
            return 200, {}, b"\n  <svg xmlns='http://www.w3.org/2000/svg'/>"

        with mock.patch.dict(os.environ, {rc.BASE_ENV: "https://external.example/v1"}):
            r = rc.generate("recraftv3", "logo", {"style": "vector_illustration"}, KEY, http=http)
        self.assertEqual((r["files"][0]["mime"], r["files"][0]["name"]), ("image/svg+xml", "image-1.svg"))
        self.assertEqual(calls, [("POST", "https://external.example/v1/images/generations", "Bearer " + KEY),
                                 ("GET", "https://img.example/v.svg", None)])

    # ------------------------------------------------------------------ failures
    def test_auth_redacted(self):
        e = self.err("auth", key=KEY[:-4] + "0000")
        self.assertIn("401", str(e))
        self.assertNotIn(KEY[:-4], str(e))
        self.err("auth", key="")
        self.assertEqual(len(API.seen), 1)                                  # the empty key made no call

    def test_quota(self):
        for s in ("credits", "402", "429"):
            API.scenario = s
            self.err("quota")

    def test_refused(self):
        API.scenario = "moderation"
        e = self.err("refused")
        self.assertIn("moderation", str(e))

    def test_bad_input_from_provider(self):
        API.scenario = "422"
        self.err("bad_input")

    def test_bad_input_checked_before_any_call(self):
        self.err("bad_input", opts={"style": "watercolor"})
        self.err("bad_input", model="recraftv3", opts={"style": "icon"})   # icons are V2 only
        self.err("bad_input", opts={"ratio": "7:3"})
        self.err("bad_input", opts={"size": "big"})
        self.err("bad_input", opts={"n": 7})
        self.err("bad_input", opts={"n": "two"})
        self.err("bad_input", prompt=" ")
        self.err("bad_input", prompt="x" * 1001)
        self.err("bad_input", model="../etc")
        self.assertEqual(API.seen, [])

    def test_provider_errors(self):
        for s in ("500", "page", "badvector", "empty", "notjson"):
            API.scenario = s
            self.err("provider", opts={"style": "vector_illustration"} if s == "badvector" else None)

    def test_redirect_not_followed_with_key(self):
        API.scenario = "redirect"
        e = self.err("provider")
        self.assertIn("redirect", str(e))
        self.assertEqual(CDN.seen, [])

    def test_unreachable_and_timeout(self):
        s = Server(Base)
        dead = s.url
        s.close()
        with mock.patch.dict(os.environ, {rc.BASE_ENV: dead + "/v1"}):
            self.err("provider")

        def slow(method, url, headers, body, timeout):
            raise TimeoutError("timed out")

        with self.assertRaises(rc.ProviderError) as c:
            rc.generate("recraftv3", "x", {}, KEY, http=slow, timeout=5)
        self.assertEqual(c.exception.code, "timeout")

    def test_base_url_rules(self):
        for bad in ("http://external.api.recraft.ai/v1", "https://a:b@x.example/v1", "https://x.example/v1#f", "file:///etc"):
            with mock.patch.dict(os.environ, {rc.BASE_ENV: bad}):
                self.err("bad_input")
        self.assertEqual(API.seen, [])

    def test_key_pieces_masks_and_escapes_scrubbed(self):
        def http(method, url, headers, body, timeout):
            msg = "bad %s, piece %s, mask %s***%s \x1b]0;pwned\x07" % (KEY, KEY[6:15], KEY[:5], KEY[-4:])
            return 403, {}, json.dumps({"error": {"code": "forbidden", "message": msg}}).encode()

        with self.assertRaises(rc.ProviderError) as c:
            rc.generate("recraftv3", "x", {}, KEY, http=http)
        s = str(c.exception)
        self.assertEqual(c.exception.code, "auth")
        for bad in (KEY, KEY[6:15], KEY[-4:] + " ", "\x1b", "pwned"):
            self.assertNotIn(bad, s)

    def test_network_error_redacted(self):
        def http(method, url, headers, body, timeout):
            raise OSError("reset; header was Bearer " + KEY)

        with self.assertRaises(rc.ProviderError) as c:
            rc.generate("recraftv3", "x", {}, KEY, http=http)
        self.assertEqual(c.exception.code, "provider")
        self.assertNotIn(KEY, str(c.exception))

    # ------------------------------------------------------------------ review fixes (31 Dec)
    def _fake(self, image_url, img=PNG, base="https://external.example/v1"):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append((method, url, headers.get("Authorization")))
            if method == "POST":
                return 200, {}, json.dumps({"data": [{"url": image_url}]}).encode()
            return 200, {}, img

        return http, calls, mock.patch.dict(os.environ, {rc.BASE_ENV: base})

    def test_plain_http_image_link_refused_and_key_never_in_clear(self):
        for url in ("http://external.example/v1/img.png", "http://cdn.example/img.png", "https://10.0.0.5/img.png",
                    "https://169.254.169.254/latest", "https://127.0.0.1/img.png", "ftp://cdn.example/a.png"):
            http, calls, env = self._fake(url)
            with env, self.assertRaises(rc.ProviderError) as c:
                rc.generate("recraftv3", "x", {}, KEY, http=http)
            self.assertEqual(c.exception.code, "provider", url)
            self.assertEqual([m for m, _u, _a in calls], ["POST"], url)        # never fetched

    def test_key_only_on_same_scheme_and_host(self):
        http, calls, env = self._fake("https://external.example/v1/files/a.png")
        with env:
            rc.generate("recraftv3", "x", {}, KEY, http=http)
        self.assertEqual(calls[-1], ("GET", "https://external.example/v1/files/a.png", "Bearer " + KEY))
        http, calls, env = self._fake("https://external.example:8443/a.png")
        with env:
            rc.generate("recraftv3", "x", {}, KEY, http=http)
        self.assertIsNone(calls[-1][2])

    def test_svg_refused_for_raster_styles(self):
        evil = base64.b64encode(b"<svg onload=alert(1)>").decode()

        def http(method, url, headers, body, timeout):
            return 200, {}, json.dumps({"data": [{"b64_json": evil}]}).encode()

        for style in ("realistic_image", "digital_illustration", "any"):
            with self.assertRaises(rc.ProviderError) as c:
                rc.generate("recraftv3", "x", {"style": style}, KEY, http=http)
            self.assertEqual(c.exception.code, "provider")
            self.assertIn("SVG", str(c.exception))

    def test_opts_must_be_a_dict(self):
        for bad in (["style"], "style=icon", 3):
            with self.assertRaises(rc.ProviderError) as c:
                rc.generate("recraftv3", "x", bad, KEY)
            self.assertEqual(c.exception.code, "bad_input")
        self.assertEqual(API.seen, [])

    def test_key_with_control_chars_refused_before_any_call(self):
        bad = KEY[:10] + "\n" + KEY[10:]
        with self.assertRaises(rc.ProviderError) as c:
            rc.generate("recraftv3", "x", {}, bad)
        self.assertEqual(c.exception.code, "auth")
        self.assertNotIn(KEY[3:12], str(c.exception))
        self.assertEqual(API.seen, [])

    def test_no_key_in_traceback_chain(self):
        import traceback

        def http(method, url, headers, body, timeout):
            raise ValueError("Invalid header value %r" % headers["Authorization"].encode())

        with self.assertRaises(rc.ProviderError) as c:
            rc.generate("recraftv3", "x", {}, KEY, http=http)
        self.assertIsNone(c.exception.__context__)
        self.assertIsNone(c.exception.__cause__)
        text = "".join(traceback.format_exception(type(c.exception), c.exception, c.exception.__traceback__))
        self.assertNotIn(KEY, text)
        self.assertNotIn(KEY[3:12], text)

    def test_own_prefixed_model_id_and_out_dir(self):
        import tempfile, shutil
        d = tempfile.mkdtemp(prefix="lp-rc-test-")
        try:
            r = self.gen(model="own:recraft/recraftv3", opts={"n": 2, "out_dir": d})
            self.assertEqual(API.seen[0][2]["model"], "recraftv3")
            for f in r["files"]:
                with open(f["path"], "rb") as fh:
                    self.assertEqual(fh.read(), f["bytes"])
                self.assertEqual(os.path.dirname(f["path"]), d)
        finally:
            shutil.rmtree(d)

    def test_image_id_from_server_is_cleaned(self):
        def http(method, url, headers, body, timeout):
            return 200, {}, json.dumps({"data": [{"b64_json": base64.b64encode(PNG).decode(),
                                                  "image_id": "../\x1b[31m" + KEY}]}).encode()

        r = rc.generate("recraftv3", "x", {}, KEY, http=http)
        self.assertNotIn(KEY[3:12], r["job"] + r["files"][0]["name"])
        self.assertNotIn("/", r["files"][0]["name"])


if __name__ == "__main__":
    unittest.main()
