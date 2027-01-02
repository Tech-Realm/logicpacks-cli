"""A fake xAI media API on 127.0.0.1 for lp/mediaprov/xai.py tests (stdlib only, no real key, no network).

    with FakeXai(key=KEY) as fx:
        os.environ["LP_MEDIAPROV_XAI_BASE"] = fx.base
        fx.mode = "b64"            # what the next calls answer (see MODES)
        ...
        fx.log                     # [{"method", "path", "auth": bool, "body": dict|None}]  (the key is never stored)

Routes: POST /v1/images/generations, POST /v1/videos/generations, GET /v1/videos/<id>, GET /files/<name> (keyless links).
"""
import base64
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64

MODES = ("b64", "url", "401", "403", "403credit", "429", "400", "400moderation", "404", "500", "500once", "malformed",
         "notjson", "empty", "badb64", "notimage", "redirect", "httpurl", "video", "video_failed", "video_moderated",
         "video_expired", "video_pending", "video_noid", "video_nourl", "video_500", "echo_key")


class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _record(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw.decode()) if raw else None
        except ValueError:
            body = None
        auth = self.headers.get("Authorization")
        self.server.log.append({"method": self.command, "path": self.path, "auth": bool(auth),
                                "auth_ok": auth == "Bearer " + self.server.key, "body": body})
        return body, auth

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    def do_POST(self):
        body, auth = self._record()
        s, mode = self.server, self.server.mode
        if auth != "Bearer " + s.key:
            return self._send(401, {"code": "unauthorized", "error": "Incorrect API key provided: %s" % (auth or "")})
        if mode == "redirect":
            return self._send(307, b"", "text/plain", {"Location": "http://127.0.0.1:%d/v1/stolen" % s.other_port})
        errs = {"401": (401, {"error": "Incorrect API key provided: " + s.key[:6] + "..." + s.key[-4:]}),
                "403": (403, {"error": "This key cannot use this model"}),
                "403credit": (403, {"code": "forbidden", "error": "Your team has no credits or licenses. Purchase "
                                                                  "credits to continue."}),
                "429": (429, {"error": "Too many requests"}),
                "400": (400, {"code": "invalid_argument", "error": "Argument not supported: quality"}),
                "400moderation": (400, {"error": "Generated image rejected by content moderation."}),
                "404": (404, {"error": "The model grok-nope does not exist or your team does not have access"}),
                "500": (500, {"error": "internal"}),
                "echo_key": (400, {"error": "bad request with key %s and Bearer %s" % (s.key, s.key)})}
        if mode in errs:
            return self._send(*errs[mode])
        if mode == "500once":
            s.mode = "b64" if self.path.startswith("/v1/images") else "video"
            return self._send(500, {"error": "hiccup"})
        if mode == "malformed":
            return self._send(200, b'{"data": [', "application/json")
        if mode == "notjson":
            return self._send(200, b"<html>captive portal</html>", "text/html")
        if self.path == "/v1/images/generations":
            n = int((body or {}).get("n") or 1)
            if mode == "empty":
                return self._send(200, {"data": []})
            if mode == "badb64":
                return self._send(200, {"data": [{"b64_json": "!!!not base64!!!"}]})
            if mode == "notimage":
                return self._send(200, {"data": [{"b64_json": base64.b64encode(b"<html>hi</html>").decode()}]})
            if mode == "httpurl":
                return self._send(200, {"data": [{"url": "http://example.com/a.png"}]})
            if mode == "url" or (body or {}).get("response_format") == "url":
                return self._send(200, {"data": [{"url": self.base + "/files/img-%d.jpg" % i} for i in range(n)]})
            return self._send(200, {"data": [{"b64_json": base64.b64encode(PNG).decode(),
                                              "revised_prompt": "a red fox, snowy forest"} for _ in range(n)]})
        if self.path == "/v1/videos/generations":
            if mode == "video_500":
                return self._send(500, {"error": "internal"})
            if mode == "video_noid":
                return self._send(200, {"ok": True})
            s.polls = 0
            return self._send(200, {"request_id": "vid-123"})
        self._send(404, {"error": "no route"})

    def do_GET(self):
        _, auth = self._record()
        s, mode = self.server, self.server.mode
        if self.path.startswith("/files/"):
            if self.path.endswith(".mp4"):
                return self._send(200, MP4, "video/mp4")
            return self._send(200, JPEG if self.path.endswith(".jpg") else PNG,
                              "image/jpeg" if self.path.endswith(".jpg") else "image/png")
        if self.path.startswith("/v1/videos/"):
            if auth != "Bearer " + s.key:
                return self._send(401, {"error": "bad key"})
            s.polls += 1
            if mode == "video_pending" or s.polls < 2:
                return self._send(200, {"status": "pending"})
            if mode == "video_failed":
                return self._send(200, {"status": "failed", "error": {"message": "generation failed"}})
            if mode == "video_moderated":
                return self._send(200, {"status": "failed", "error": "Video rejected by content moderation"})
            if mode == "video_expired":
                return self._send(200, {"status": "expired"})
            if mode == "video_nourl":
                return self._send(200, {"status": "done", "video": {}})
            return self._send(200, {"status": "done", "model": "grok-imagine-video-1.5",
                                    "video": {"url": self.base + "/files/vid-123.mp4", "duration": 6,
                                              "respect_moderation": True}})
        self._send(404, {"error": "no route"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):                                   # no slow reverse DNS (socket.getfqdn) on macOS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class FakeXai:
    def __init__(self, key):
        self.key = key
        self.srv = _Server(("127.0.0.1", 0), _H)
        self.other = _Server(("127.0.0.1", 0), _H)          # the redirect target: must never see a request
        for s in (self.srv, self.other):
            s.key, s.mode, s.log, s.polls = key, "b64", [], 0
        self.srv.other_port = self.other.server_port
        self.base = "http://127.0.0.1:%d" % self.srv.server_port

    @property
    def mode(self):
        return self.srv.mode

    @mode.setter
    def mode(self, v):
        assert v in MODES, v
        self.srv.mode = v

    @property
    def log(self):
        return self.srv.log

    @property
    def other_log(self):
        return self.other.log

    def __enter__(self):
        for s in (self.srv, self.other):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        for s in (self.srv, self.other):
            s.shutdown()
            s.server_close()
