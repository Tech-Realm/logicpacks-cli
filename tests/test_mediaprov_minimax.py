"""lp/mediaprov/minimax.py: MiniMax Hailuo video with your own key, against a local http.server that plays the MiniMax API
(video_generation -> query -> files/retrieve) and a second one that plays the download CDN. Real urllib transport, no network."""
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import minimax as mm  # noqa: E402

KEY = "mm" + "-fake-key-0123456789abcdefWXYZ"
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64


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
    body = MP4

    def do_GET(self):
        CDN.seen.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith("/redir"):                              # a CDN that bounces the download to plain http
            return self._send(302, b"", headers=[("Location", "http://127.0.0.1:%d/files/output.mp4" % self.server.server_address[1])])
        self._send(200, CDN.body, "video/mp4")


class API(Base):
    """The MiniMax API. scenario picks the behaviour; seen records (method, path, auth, body)."""
    seen = []
    scenario = "ok"
    polls = 0
    cdn = ""

    def _ok(self, **kw):
        kw.setdefault("base_resp", {"status_code": 0, "status_msg": "success"})
        self._send(200, kw)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        API.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
        s = API.scenario
        sent = (self.headers.get("Authorization") or "")[7:]
        if sent != KEY or s == "auth_http":     # echoes the key it got, whole and in a piece, like a careless provider
            return self._send(401, {"base_resp": {"status_code": 1004, "status_msg": "bad key " + sent + " (" + sent[3:12] + ")"}})
        if s == "auth_body":
            return self._ok(task_id="", base_resp={"status_code": 2049, "status_msg": "invalid api key " + KEY})
        if s == "quota":
            return self._ok(task_id="", base_resp={"status_code": 1008, "status_msg": "insufficient balance"})
        if s == "refused_input":
            return self._ok(task_id="", base_resp={"status_code": 1026, "status_msg": "input new_sensitive"})
        if s == "bad_params":
            return self._ok(task_id="", base_resp={"status_code": 2013, "status_msg": "invalid params, duration"})
        if s == "http500":
            return self._send(500, b"<html>oops</html>", "text/html")
        if s == "redirect":
            return self._send(302, b"", headers=[("Location", API.cdn + "/stolen")])
        if s == "ratelimit":
            return self._send(429, {"base_resp": {"status_code": 1002, "status_msg": "rate limit"}})
        self._ok(task_id="1234567890")

    def do_GET(self):
        API.seen.append(("GET", self.path, self.headers.get("Authorization"), None))
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        s = API.scenario
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self._send(401, {"base_resp": {"status_code": 1004, "status_msg": "no key"}})
        if u.path == "/v1/query/video_generation":
            assert q.get("task_id") == "1234567890"
            API.polls += 1
            if s == "slow":
                return self._ok(task_id=q["task_id"], status="Processing")
            if s == "refused_output":
                return self._ok(task_id=q["task_id"], status="Fail",
                                base_resp={"status_code": 1027, "status_msg": "output video sensitive"})
            if s == "fail":
                return self._ok(task_id=q["task_id"], status="Fail", base_resp={"status_code": 0, "status_msg": "success"},
                                error_message="worker died")
            if API.polls < 3:
                return self._ok(task_id=q["task_id"], status=["Queueing", "Processing"][API.polls - 1])
            return self._ok(task_id=q["task_id"], status="Success", file_id="998877", video_width=1366, video_height=768)
        if u.path == "/v1/files/retrieve":
            assert q.get("file_id") == "998877"
            if s == "nourl":
                return self._ok(file={"file_id": 998877})
            if s == "cdn_redirect":
                return self._ok(file={"file_id": 998877, "download_url": API.cdn + "/redir/output.mp4"})
            if s == "same_host_dl":
                return self._ok(file={"file_id": 998877, "download_url": API.self_url + "/dl/video.mp4"})
            return self._ok(file={"file_id": 998877, "bytes": len(MP4), "filename": "output.mp4",
                                  "download_url": API.cdn + "/files/output.mp4?sig=abc"})
        if u.path == "/dl/video.mp4":
            return self._send(200, MP4, "video/mp4")
        self._send(404, {"base_resp": {"status_code": 1000, "status_msg": "unknown path"}})


class MinimaxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api, cls.cdn = Server(API), Server(CDN)
        API.cdn, API.self_url = cls.cdn.url, cls.api.url

    @classmethod
    def tearDownClass(cls):
        cls.api.close()
        cls.cdn.close()

    def setUp(self):
        API.seen, CDN.seen, API.polls, API.scenario, CDN.body = [], [], 0, "ok", MP4
        self.sleeps = []
        self.env = mock.patch.dict(os.environ, {mm.BASE_ENV: self.api.url})
        self.env.start()
        self.tmp = tempfile.mkdtemp(prefix="lp-mm-test-")

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp)

    def gen(self, model="MiniMax-Hailuo-02", prompt="a red fox runs through snow", opts=None, key=KEY, **kw):
        kw.setdefault("sleep", self.sleeps.append)
        return mm.generate(model, prompt, dict({"poll": 5}, **(opts or {})), key, **kw)

    def err(self, code, *a, **kw):
        with self.assertRaises(mm.ProviderError) as c:
            self.gen(*a, **kw)
        e = c.exception
        self.assertEqual(e.code, code, str(e))
        self.assertEqual(e.provider, "minimax")
        self.assertNotIn(KEY, str(e))
        self.assertNotIn(KEY[3:12], str(e))
        return e

    # ------------------------------------------------------------------ contract shape
    def test_contract_exports(self):
        self.assertEqual(mm.PROVIDER["id"], "minimax")
        self.assertEqual(mm.PROVIDER["keys"], ["MINIMAX_API_KEY"])
        self.assertEqual(mm.PROVIDER["base"], mm.DEFAULT_BASE)
        self.assertEqual(set(mm.CODES), {"auth", "quota", "refused", "bad_input", "timeout", "provider"})
        self.assertIsInstance(mm.MODELS, list)
        self.assertIn("own:minimax/MiniMax-Hailuo-02", [m["id"] for m in mm.MODELS])
        for m in mm.MODELS:
            mid = m["id"]
            self.assertEqual(mid, "own:minimax/" + m["model"])
            self.assertEqual((m["provider"], m["api"]), ("minimax", "minimax"))
            self.assertEqual(m["kind"], "video", mid)
            for k in ("label", "note", "seconds", "ratios", "frames", "last", "images", "videos", "provider"):
                self.assertIn(k, m, (mid, k))
            json.dumps(m)
        self.assertEqual(mm.DEFAULT_BASE, "https://api.minimax.io")
        self.assertEqual(mm.ProviderError("weird", "x").code, "provider")

    # ------------------------------------------------------------------ success
    def test_success_create_poll_retrieve_download(self):
        r = self.gen(opts={"seconds": 6, "resolution": "768p", "prompt_optimizer": False})
        self.assertEqual(len(r["files"]), 1)
        f = r["files"][0]
        self.assertEqual(f["bytes"], MP4)
        self.assertEqual((f["mime"], f["ext"], f["name"]), ("video/mp4", "mp4", "1234567890.mp4"))
        self.assertTrue(f["url"].startswith(self.cdn.url))
        self.assertEqual((r["provider"], r["model"], r["job"], r["kind"], r["status"]),
                         ("minimax", "own:minimax/MiniMax-Hailuo-02", "1234567890", "video", "done"))
        self.assertEqual((r["meta"]["file_id"], r["meta"]["width"], r["meta"]["height"]), ("998877", 1366, 768))
        self.assertNotIn("path", f)
        self.assertEqual(self.sleeps, [5.0, 5.0])
        post = API.seen[0]
        self.assertEqual(post[:2], ("POST", "/v1/video_generation"))
        self.assertEqual(post[3], {"model": "MiniMax-Hailuo-02", "prompt": "a red fox runs through snow", "duration": 6,
                                   "resolution": "768P", "prompt_optimizer": False})
        paths = [s[1].split("?")[0] for s in API.seen]
        self.assertEqual(paths, ["/v1/video_generation"] + ["/v1/query/video_generation"] * 3 + ["/v1/files/retrieve"])
        self.assertTrue(all(s[2] == "Bearer " + KEY for s in API.seen))
        # the key never goes to the download host
        self.assertEqual(CDN.seen, [("/files/output.mp4?sig=abc", None)])

    def test_download_on_api_host_keeps_key(self):
        API.scenario = "same_host_dl"
        r = self.gen()
        self.assertEqual(r["files"][0]["bytes"], MP4)
        self.assertEqual(API.seen[-1][1:3], ("/dl/video.mp4", "Bearer " + KEY))

    def test_first_frame_from_local_file_is_a_data_uri(self):
        p = os.path.join(self.tmp, "frame.png")
        with open(p, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nfake")
        self.gen(model="I2V-01-Director", opts={"image": p})
        b = API.seen[0][3]
        self.assertTrue(b["first_frame_image"].startswith("data:image/png;base64,"))
        self.gen(opts={"image": "https://example.com/a.jpg", "last_image": "https://example.com/b.jpg"})
        b = [s for s in API.seen if s[0] == "POST"][-1][3]
        self.assertEqual((b["first_frame_image"], b["last_frame_image"]), ("https://example.com/a.jpg", "https://example.com/b.jpg"))

    def test_injected_http_callable(self):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append((method, url, headers.get("Authorization")))
            path = urllib.parse.urlsplit(url).path
            ok = {"status_code": 0}
            if path == "/v1/video_generation":
                return 200, {}, json.dumps({"task_id": "t1", "base_resp": ok}).encode()
            if path == "/v1/query/video_generation":
                return 200, {}, json.dumps({"status": "Success", "file_id": "f1", "base_resp": ok}).encode()
            if path == "/v1/files/retrieve":
                return 200, {}, json.dumps({"file": {"download_url": "https://cdn.example/x.mp4"}, "base_resp": ok}).encode()
            return 200, {}, MP4

        with mock.patch.dict(os.environ, {mm.BASE_ENV: "https://api.example"}):
            r = mm.generate("MiniMax-Hailuo-2.3", "waves", {}, KEY, http=http, sleep=self.sleeps.append)
        self.assertEqual(r["files"][0]["bytes"], MP4)
        self.assertEqual(calls[-1], ("GET", "https://cdn.example/x.mp4", None))
        self.assertEqual(self.sleeps, [])

    # ------------------------------------------------------------------ failures
    def test_auth_http_401_redacted(self):
        API.scenario = "auth_http"
        e = self.err("auth")
        self.assertIn("401", str(e))
        self.assertIn("(your key)", str(e))

    def test_auth_wrong_key(self):
        other = "mm-some-other-key-zzzzzzzz"
        with self.assertRaises(mm.ProviderError) as c:
            self.gen(key=other)
        self.assertEqual(c.exception.code, "auth")
        self.assertNotIn(other, str(c.exception))
        self.assertNotIn(other[3:12], str(c.exception))

    def test_auth_in_base_resp(self):
        API.scenario = "auth_body"
        e = self.err("auth")
        self.assertIn("2049", str(e))

    def test_empty_key_no_call(self):
        self.err("auth", key="  ")
        self.assertEqual(API.seen, [])

    def test_quota_and_rate_limit(self):
        API.scenario = "quota"
        self.err("quota")
        API.scenario = "ratelimit"
        self.err("quota")

    def test_refused_input_and_output(self):
        API.scenario = "refused_input"
        self.err("refused")
        API.scenario = "refused_output"
        e = self.err("refused")
        self.assertIn("1234567890", str(e))

    def test_task_fail_is_provider(self):
        API.scenario = "fail"
        e = self.err("provider")
        self.assertIn("worker died", str(e))

    def test_bad_params_from_provider(self):
        API.scenario = "bad_params"
        self.err("bad_input")

    def test_bad_input_checked_before_any_call(self):
        self.err("bad_input", model="I2V-01-Director")                      # needs a first frame
        self.err("bad_input", opts={"seconds": 30})
        self.err("bad_input", opts={"seconds": "six"})
        self.err("bad_input", opts={"resolution": "4K"})
        self.err("bad_input", prompt="x" * 2001)
        self.err("bad_input", prompt="")
        self.err("bad_input", model="bad model; rm")
        self.err("bad_input", model="T2V-01-Director", opts={"last_image": "https://example.com/b.jpg"})
        self.err("bad_input", opts={"image": os.path.join(self.tmp, "missing.png")})
        self.assertEqual(API.seen, [])

    def test_timeout_counts_sleeps(self):
        API.scenario = "slow"
        e = self.err("timeout", timeout=20)
        self.assertIn("1234567890", str(e))
        self.assertEqual(self.sleeps, [5.0] * 4)

    def test_server_error_and_redirect(self):
        API.scenario = "http500"
        self.err("provider")
        API.scenario = "redirect"
        e = self.err("provider")
        self.assertIn("redirect", str(e))
        self.assertEqual(CDN.seen, [])                                      # the key did not follow the redirect

    def test_no_download_url(self):
        API.scenario = "nourl"
        self.err("provider")

    def test_download_is_a_page(self):
        CDN.body = b"<html>expired</html>"
        self.err("provider")

    def test_unreachable(self):
        s = Server(Base)
        dead = s.url
        s.close()
        with mock.patch.dict(os.environ, {mm.BASE_ENV: dead}):
            self.err("provider")

    def test_base_url_rules(self):
        for bad in ("http://api.example.com", "ftp://x", "https://u:p@api.example.com", "https://api.example.com/?a=1"):
            with mock.patch.dict(os.environ, {mm.BASE_ENV: bad}):
                self.err("bad_input")
        self.assertEqual(API.seen, [])

    def test_key_pieces_and_escapes_scrubbed(self):
        def http(method, url, headers, body, timeout):
            msg = "key %s piece %s \x1b[2Jcleared" % (KEY, KEY[5:14])
            return 401, {}, json.dumps({"base_resp": {"status_code": 1004, "status_msg": msg}}).encode()

        with mock.patch.dict(os.environ, {mm.BASE_ENV: "https://api.example"}):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http)
        s = str(c.exception)
        self.assertNotIn(KEY, s)
        self.assertNotIn(KEY[5:14], s)
        self.assertNotIn("\x1b", s)
        self.assertEqual(c.exception.code, "auth")

    def test_network_error_redacted(self):
        def http(method, url, headers, body, timeout):
            raise OSError("connection reset while sending Bearer " + KEY)

        with mock.patch.dict(os.environ, {mm.BASE_ENV: "https://api.example"}):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http)
        self.assertEqual(c.exception.code, "provider")
        self.assertNotIn(KEY, str(c.exception))

        def slow(method, url, headers, body, timeout):
            raise TimeoutError("timed out")

        with mock.patch.dict(os.environ, {mm.BASE_ENV: "https://api.example"}):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=slow)
        self.assertEqual(c.exception.code, "timeout")

    # ------------------------------------------------------------------ review fixes (31 Dec)
    def _fake(self, dl_url=None, task="t1", fid="f1", status_seq=("Success",), base="https://api.example", dl_body=MP4):
        calls = []
        seq = list(status_seq)

        def http(method, url, headers, body, timeout):
            calls.append((method, url, headers.get("Authorization")))
            path = urllib.parse.urlsplit(url).path
            ok = {"status_code": 0}
            if path == "/v1/video_generation":
                return 200, {}, json.dumps({"task_id": task, "base_resp": ok}).encode()
            if path == "/v1/query/video_generation":
                st = seq.pop(0) if len(seq) > 1 else seq[0]
                return 200, {}, json.dumps({"status": st, "file_id": fid, "base_resp": ok}).encode()
            if path == "/v1/files/retrieve":
                return 200, {}, json.dumps({"file": {"download_url": dl_url or "https://cdn.example/x.mp4"},
                                            "base_resp": ok}).encode()
            return 200, {}, dl_body

        return http, calls, mock.patch.dict(os.environ, {mm.BASE_ENV: base})

    def test_plain_http_download_never_gets_the_key(self):
        for url in ("http://api.example/dl.mp4", "http://cdn.example/x.mp4", "https://192.168.1.10/x.mp4",
                    "https://169.254.169.254/latest", "https://localhost/x.mp4", "https://u:p@cdn.example/x.mp4"):
            http, calls, env = self._fake(dl_url=url)
            with env, self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http, sleep=self.sleeps.append)
            self.assertEqual(c.exception.code, "provider", url)
            self.assertEqual(c.exception.job, "t1")
            self.assertNotIn(url, [u for _m, u, _a in calls])                 # never fetched, with or without the key

    def test_key_only_on_same_scheme_and_host(self):
        http, calls, env = self._fake(dl_url="https://api.example/dl.mp4")
        with env:
            mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http, sleep=self.sleeps.append)
        self.assertEqual(calls[-1], ("GET", "https://api.example/dl.mp4", "Bearer " + KEY))
        http, calls, env = self._fake(dl_url="https://api.example:8443/dl.mp4")
        with env:
            mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http, sleep=self.sleeps.append)
        self.assertIsNone(calls[-1][2])

    def test_server_ids_are_scrubbed(self):
        evil = "t\x1b[31m" + KEY
        # a failing task: the task id lands in the error message
        def http500(method, url, headers, body, timeout):
            if method == "POST":
                return 200, {}, json.dumps({"task_id": evil, "base_resp": {"status_code": 0}}).encode()
            return 500, {}, b"<html>oops</html>"

        with mock.patch.dict(os.environ, {mm.BASE_ENV: "https://api.example"}):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http500, sleep=self.sleeps.append)
        for text in (str(c.exception), c.exception.job):
            self.assertNotIn(KEY[3:12], text)
            self.assertNotIn("\x1b", text)
        # timeout: task id and status
        http, calls, env = self._fake(task=evil, status_seq=("Proc\x1b[2J" + KEY,))
        with env, self.assertRaises(mm.ProviderError) as c:
            mm.generate("MiniMax-Hailuo-02", "x", {"poll": 5}, KEY, http=http, sleep=self.sleeps.append, timeout=5)
        self.assertEqual(c.exception.code, "timeout")
        self.assertNotIn(KEY[3:12], str(c.exception))
        self.assertNotIn("\x1b", str(c.exception))
        # no download URL: the file id
        def nourl(method, url, headers, body, timeout):
            path = urllib.parse.urlsplit(url).path
            ok = {"status_code": 0}
            if path == "/v1/video_generation":
                return 200, {}, json.dumps({"task_id": "t1", "base_resp": ok}).encode()
            if path == "/v1/query/video_generation":
                return 200, {}, json.dumps({"status": "Success", "file_id": "\x1b]0;x\x07" + KEY, "base_resp": ok}).encode()
            return 200, {}, json.dumps({"file": {}, "base_resp": ok}).encode()

        with mock.patch.dict(os.environ, {mm.BASE_ENV: "https://api.example"}):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=nourl, sleep=self.sleeps.append)
        self.assertNotIn(KEY[3:12], str(c.exception))
        self.assertNotIn("\x1b", str(c.exception))
        # a successful run with an odd task id: the file name and job carry no key
        http, calls, env = self._fake(task=evil)
        with env:
            r = mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http, sleep=self.sleeps.append)
        self.assertNotIn(KEY[3:12], r["job"] + r["files"][0]["name"])

    def test_bad_poll_and_opts_rejected_before_submit(self):
        for opts in ({"poll": "abc"}, {"poll": float("nan")}, {"poll": [1]}):
            self.err("bad_input", opts=opts)
        for bad in (["poll"], "poll=5", 7):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", bad, KEY, sleep=self.sleeps.append)
            self.assertEqual(c.exception.code, "bad_input")
        self.assertEqual(API.seen, [])

    def test_poll_has_a_floor(self):
        API.scenario = "slow"
        self.err("timeout", opts={"poll": 0}, timeout=20)
        self.assertEqual(self.sleeps, [mm.MIN_POLL] * int(20 / mm.MIN_POLL))
        self.assertLessEqual(API.polls, 20 / mm.MIN_POLL + 1)
        self.sleeps.clear()
        API.polls = 0
        self.err("timeout", opts={"poll": -5}, timeout=4)
        self.assertTrue(all(x >= mm.MIN_POLL for x in self.sleeps))

    def test_wall_clock_bounds_the_wait(self):
        http, calls, env = self._fake(status_seq=("Processing",))
        clock = iter(range(0, 10000, 100))
        with env, mock.patch.object(mm.time, "monotonic", lambda: next(clock)):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {"poll": 5}, KEY, http=http, sleep=self.sleeps.append, timeout=250)
        self.assertEqual(c.exception.code, "timeout")
        self.assertLessEqual(len(self.sleeps), 3)                            # stopped by the clock, not by 50 sleeps

    def test_key_with_control_chars_refused_before_any_call(self):
        for bad in (KEY[:10] + "\n" + KEY[10:], KEY[:10] + " " + KEY[10:], KEY + "\u00e9"):
            e = self.err("auth", key=bad)
            self.assertIn("paste it again", str(e))
        self.assertEqual(API.seen, [])

    def test_no_key_in_traceback_chain(self):
        import traceback

        def http(method, url, headers, body, timeout):
            raise ValueError("Invalid header value %r" % headers["Authorization"].encode())

        with mock.patch.dict(os.environ, {mm.BASE_ENV: "https://api.example"}):
            with self.assertRaises(mm.ProviderError) as c:
                mm.generate("MiniMax-Hailuo-02", "x", {}, KEY, http=http)
        self.assertIsNone(c.exception.__context__)
        self.assertIsNone(c.exception.__cause__)
        text = "".join(traceback.format_exception(type(c.exception), c.exception, c.exception.__traceback__))
        self.assertNotIn(KEY, text)
        self.assertNotIn(KEY[3:12], text)

    def test_download_redirect_only_to_public_https(self):
        API.scenario = "cdn_redirect"
        e = self.err("provider")
        self.assertIn("redirect", str(e))
        self.assertEqual([p for p, _a in CDN.seen], ["/redir/output.mp4"])  # the plain-http target was not fetched

    def test_own_prefixed_model_and_out_dir(self):
        d = os.path.join(self.tmp, "out")
        r = self.gen(model="own:minimax/MiniMax-Hailuo-02", opts={"out_dir": d})
        self.assertEqual(API.seen[0][3]["model"], "MiniMax-Hailuo-02")
        f = r["files"][0]
        self.assertEqual(f["path"], os.path.join(d, "1234567890.mp4"))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)


if __name__ == "__main__":
    unittest.main()
