"""Fake servers for the 9 lp/mediaprov providers (bfl, ideogram, kling, localgen, luma, minimax, recraft, runway,
stability): stdlib only, 127.0.0.1 only, nothing real, nothing paid.

One threaded server answers every provider under its own path prefix, with the same request/answer shapes the adapters
use against the real APIs (the adapter tests in tests/test_mediaprov_*.py pin them in detail):

    /bfl        POST /v1/<model> -> {id, polling_url}; GET /v1/get_result -> Ready + result.sample (a /files/ URL)
    /ideogram   POST /v1/ideogram-v3/generate (Api-Key header) -> data[].url
    /kling      POST /v1/videos/text2video|image2video (HS256 JWT signed with the secret half) -> task; GET -> succeed
    /luma       POST /generations[/image] -> completed at once with assets.image|video
    /minimax    POST /v1/video_generation -> task_id; GET /v1/query/video_generation -> Success; /v1/files/retrieve -> URL
    /recraft    POST /v1/images/generations -> data[].url
    /runway     POST /v1/text_to_image|image_to_video -> {id}; GET /v1/tasks/<id> -> SUCCEEDED output[]
    /stability  POST /v2beta/stable-image/generate/<core|ultra|sd3> -> the PNG bytes
    (root)      Automatic1111 (/sdapi/v1/sd-models, /sdapi/v1/txt2img) and ComfyUI (/object_info, /prompt, /history, /view)
    /files/<name>   the results (PNG or MP4 by extension), on a second server (a CDN host); no key needed, each request
                records whether one was sent

A wrong key answers 401/403 with the key it got in the text (a careless provider), so callers must scrub it.
`FakeMediaprov().start()`; .env() gives the base overrides + the fake keys; .seen holds every request (auth redacted,
with "auth" True/False). Or alone: `python -m tests.fakes.fake_mediaprov` prints one JSON line {"base", "env"}.
"""
import base64
import hashlib
import hmac
import json
import socketserver
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
       b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82")
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00\x00\x00\x08free" + b"\x00" * 64

KLING_ACCESS, KLING_SECRET = "AKfakeAccessHalf7c1d9e", "SKfakeSecretHalf0b2a8f44"  # lp-scan: allow (made-up test value)
KEYS = {  # lp-scan: allow (made-up test values)
    "BFL_API_KEY": "bfl-test-key-0123456789abcdef",  # gitleaks:allow (fake test key); lp-scan: allow
    "IDEOGRAM_API_KEY": "ideo-sk-TESTKEY-0123456789abcdef",  # gitleaks:allow (fake test key); lp-scan: allow
    "KLING_ACCESS_KEY": KLING_ACCESS,
    "KLING_SECRET_KEY": KLING_SECRET,
    "LUMAAI_API_KEY": "luma-test-0123456789abcdefSECRET",  # gitleaks:allow (fake test key); lp-scan: allow
    "MINIMAX_API_KEY": "mm-fake-key-0123456789abcdefWXYZ",  # lp-scan: allow (made-up test value)
    "RECRAFT_API_TOKEN": "rc-fake-token-0123456789abcdefWXYZ",  # lp-scan: allow (made-up test value)
    "RUNWAYML_API_SECRET": "key_runway_SECRET_0123456789abcdef",  # lp-scan: allow (made-up test value)
    "STABILITY_API_KEY": "sk-TESTKEYstab1lity0123456789abcdefSECRET",  # gitleaks:allow (fake test key); lp-scan: allow
}
PROVIDER_KEYS = {"bfl": ["BFL_API_KEY"], "ideogram": ["IDEOGRAM_API_KEY"], "kling": ["KLING_ACCESS_KEY", "KLING_SECRET_KEY"],
                 "luma": ["LUMAAI_API_KEY"], "minimax": ["MINIMAX_API_KEY"], "recraft": ["RECRAFT_API_TOKEN"],
                 "runway": ["RUNWAYML_API_SECRET"], "stability": ["STABILITY_API_KEY"], "localgen": []}
AUTH = ("authorization", "x-key", "api-key")


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def kling_ok(auth):
    """True when auth is 'Bearer <HS256 JWT>' signed with the fake secret and issued by the fake access key."""
    if not auth.startswith("Bearer "):
        return False
    parts = auth[7:].split(".")
    if len(parts) != 3:
        return False
    try:
        want = hmac.new(KLING_SECRET.encode(), (parts[0] + "." + parts[1]).encode(), hashlib.sha256).digest()
        return hmac.compare_digest(want, _unb64(parts[2])) and json.loads(_unb64(parts[1])).get("iss") == KLING_ACCESS
    except Exception:
        return False


class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ------------------------------------------------------------ plumbing
    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _json(self, raw):
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def _record(self, raw):
        hdr = {k: ("[redacted]" if k.lower() in AUTH else v) for k, v in self.headers.items()}
        with self.server.lock:
            self.server.seen.append({"method": self.command, "path": self.path, "headers": hdr,
                                     "auth": any(k.lower() in AUTH for k in self.headers.keys()), "bytes": len(raw),
                                     "body": raw[:20000]})

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    @property
    def cdn(self):
        """Where result files are served: a second server (another host:port), as real providers use a CDN."""
        return getattr(self.server, "cdn", None) or self.base

    def _bearer(self, env):
        return self.headers.get("Authorization") == "Bearer " + KEYS[env]

    def _denied(self, got=None):
        got = got if got is not None else self.headers.get("Authorization") or ""
        return self._send(401, {"message": "invalid key %s" % got, "detail": "invalid key %s" % got})

    def do_GET(self):
        self._route("GET", b"")

    def do_POST(self):
        self._route("POST", self._body())

    def do_DELETE(self):
        self._route("DELETE", b"")

    # ------------------------------------------------------------ routes
    def _route(self, method, raw):
        self._record(raw)
        u = urllib.parse.urlsplit(self.path)
        path, q = u.path, dict(urllib.parse.parse_qsl(u.query))
        if path.startswith("/files/"):
            return self._send(200, MP4 if path.endswith(".mp4") else PNG, "video/mp4" if path.endswith(".mp4") else "image/png")
        parts = path.split("/", 2)
        pid, rest = (parts[1], "/" + (parts[2] if len(parts) > 2 else "")) if len(parts) > 1 else ("", "/")
        fn = getattr(self, "p_" + pid, None)
        if fn is not None:
            return fn(method, rest, q, raw)
        return self.p_local(method, path, q, raw)

    def p_bfl(self, method, path, q, raw):
        if self.headers.get("x-key") != KEYS["BFL_API_KEY"]:
            return self._send(403, {"detail": "bad key %s" % self.headers.get("x-key")})
        if method == "POST" and path.startswith("/v1/"):
            name = path[4:]
            return self._send(200, {"id": "bfl-" + name, "polling_url": self.base + "/bfl/v1/get_result?id=bfl-" + name})
        if method == "GET" and path == "/v1/get_result":
            return self._send(200, {"id": q.get("id"), "status": "Ready", "result": {"sample": self.cdn + "/files/%s.png" % q.get("id")}})
        self._send(404, {"detail": "no route"})

    def p_ideogram(self, method, path, q, raw):
        if self.headers.get("Api-Key") != KEYS["IDEOGRAM_API_KEY"]:
            return self._send(401, {"detail": "bad key %s" % self.headers.get("Api-Key")})
        if method == "POST" and path == "/v1/ideogram-v3/generate":
            return self._send(200, {"created": "2027-01-01T00:00:00Z", "data": [
                {"url": self.cdn + "/files/ideo-1.png?sig=abc", "is_image_safe": True, "seed": 7, "resolution": "1024x1024"}]})
        self._send(404, {"detail": "no route"})

    def p_kling(self, method, path, q, raw):
        if not kling_ok(self.headers.get("Authorization") or ""):
            return self._send(401, {"code": 1004, "message": "Auth failed %s" % self.headers.get("Authorization")})
        if method == "POST" and path in ("/v1/videos/text2video", "/v1/videos/image2video"):
            return self._send(200, {"code": 0, "message": "SUCCEED", "data": {"task_id": "task-k1", "task_status": "submitted"}})
        if method == "GET" and path.startswith("/v1/videos/"):
            return self._send(200, {"code": 0, "message": "SUCCEED", "data": {
                "task_id": "task-k1", "task_status": "succeed",
                "task_result": {"videos": [{"id": "v1", "url": self.cdn + "/files/kling-1.mp4", "duration": "5.0"}]}}})
        self._send(404, {"code": 1200, "message": "no route"})

    def p_luma(self, method, path, q, raw):
        if not self._bearer("LUMAAI_API_KEY"):
            return self._denied()
        if method == "POST" and path in ("/generations", "/generations/image"):
            img = path.endswith("/image")
            return self._send(201, {"id": "lu-1", "state": "completed", "failure_reason": None,
                                    "assets": {"image": self.cdn + "/files/lu-1.png"} if img else
                                    {"video": self.cdn + "/files/lu-1.mp4"}})
        if method == "GET" and path.startswith("/generations/"):
            return self._send(200, {"id": "lu-1", "state": "completed", "assets": {"video": self.cdn + "/files/lu-1.mp4"}})
        self._send(404, {"detail": "no route"})

    def p_minimax(self, method, path, q, raw):
        ok = {"status_code": 0, "status_msg": "success"}
        if not self._bearer("MINIMAX_API_KEY"):
            return self._send(401, {"base_resp": {"status_code": 1004, "status_msg": "bad key %s" % self.headers.get("Authorization")}})
        if method == "POST" and path == "/v1/video_generation":
            return self._send(200, {"task_id": "556677", "base_resp": ok})
        if method == "GET" and path == "/v1/query/video_generation":
            return self._send(200, {"task_id": q.get("task_id"), "status": "Success", "file_id": "998877", "base_resp": ok})
        if method == "GET" and path == "/v1/files/retrieve":
            return self._send(200, {"file": {"file_id": 998877, "bytes": len(MP4), "filename": "output.mp4",
                                             "download_url": self.cdn + "/files/minimax-1.mp4?sig=abc"}, "base_resp": ok})
        self._send(404, {"base_resp": {"status_code": 1000, "status_msg": "unknown path"}})

    def p_recraft(self, method, path, q, raw):
        if not self._bearer("RECRAFT_API_TOKEN"):
            return self._denied()
        if method == "POST" and path == "/v1/images/generations":
            n = int(self._json(raw).get("n") or 1)
            return self._send(200, {"created": 1, "data": [{"url": self.cdn + "/files/rc-%d.png" % i, "image_id": "rc-%d" % i}
                                                           for i in range(n)]})
        self._send(404, {"code": "not_found", "message": "no such path"})

    def p_runway(self, method, path, q, raw):
        if not self._bearer("RUNWAYML_API_SECRET"):
            return self._denied()
        if method == "POST" and path in ("/v1/text_to_image", "/v1/image_to_video", "/v1/text_to_video"):
            kind = "png" if path.endswith("image") else "mp4"
            return self._send(200, {"id": "rw-" + kind})
        if method == "GET" and path.startswith("/v1/tasks/"):
            tid = path.rsplit("/", 1)[1]
            ext = "png" if tid.endswith("png") else "mp4"
            return self._send(200, {"id": tid, "status": "SUCCEEDED", "output": [self.cdn + "/files/%s.%s" % (tid, ext)]})
        self._send(404, {"error": "no route"})

    def p_stability(self, method, path, q, raw):
        if not self._bearer("STABILITY_API_KEY"):
            return self._send(401, {"name": "unauthorized", "errors": ["bad key %s" % self.headers.get("Authorization")]})
        if method == "POST" and path.startswith("/v2beta/stable-image/generate/"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG)))
            self.send_header("x-request-id", "req-st1")
            self.end_headers()
            return self.wfile.write(PNG)
        self._send(404, {"name": "not_found", "errors": ["no route"]})

    def p_local(self, method, path, q, raw):
        """Automatic1111 and ComfyUI at the root (no key)."""
        if method == "GET" and path == "/sdapi/v1/sd-models":
            return self._send(200, [{"title": "sd_xl_base_1.0.safetensors [31e35c80fc]", "model_name": "sd_xl_base_1.0"}])
        if method == "POST" and path == "/sdapi/v1/txt2img":
            return self._send(200, {"images": [base64.b64encode(PNG).decode()], "parameters": {}, "info": "{}"})
        if method == "GET" and path == "/object_info/CheckpointLoaderSimple":
            return self._send(200, {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["sd_xl_base_1.0.safetensors"], {}]}}}})
        if method == "GET" and path == "/system_stats":
            return self._send(200, {"system": {"os": "posix"}})
        if method == "POST" and path == "/prompt":
            return self._send(200, {"prompt_id": "p-1", "number": 1, "node_errors": {}})
        if method == "GET" and path == "/history/p-1":
            return self._send(200, {"p-1": {"outputs": {"9": {"images": [{"filename": "lpc_00001_.png", "subfolder": "", "type": "output"}]}},
                                            "status": {"status_str": "success", "completed": True, "messages": []}}})
        if method == "GET" and path == "/view":
            return self._send(200, PNG, "image/png")
        self._send(404, {"detail": "Not Found"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):                                  # no slow reverse DNS (socket.getfqdn) on macOS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class FakeMediaprov:
    def __init__(self, port=0):
        self.srv = _Server(("127.0.0.1", port), _H)
        self.cdn_srv = _Server(("127.0.0.1", 0), _H)          # the result files' host (same handler, /files/ only used)
        self.srv.seen, self.srv.lock = [], threading.Lock()
        self.cdn_srv.seen, self.cdn_srv.lock = self.srv.seen, self.srv.lock
        self.base = "http://127.0.0.1:%d" % self.srv.server_port
        self.srv.cdn = self.cdn_srv.cdn = "http://127.0.0.1:%d" % self.cdn_srv.server_port

    def start(self):
        for s in (self.srv, self.cdn_srv):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        return self

    def stop(self):
        for s in (self.srv, self.cdn_srv):
            s.shutdown()
            s.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    @property
    def seen(self):
        return self.srv.seen

    def env(self, keys=True):
        """The base overrides every adapter reads (+ the fake keys unless keys=False)."""
        b = self.base
        e = {"LP_MEDIAPROV_BFL_BASE": b + "/bfl", "LP_MEDIAPROV_IDEOGRAM_BASE": b + "/ideogram",
             "LP_MEDIAPROV_KLING_BASE": b + "/kling", "LP_MEDIAPROV_LUMA_BASE": b + "/luma",
             "LP_MEDIAPROV_MINIMAX_BASE": b + "/minimax", "LP_MEDIAPROV_RECRAFT_BASE": b + "/recraft/v1",
             "LP_MEDIAPROV_RUNWAY_BASE": b + "/runway/v1", "LP_MEDIAPROV_STABILITY_BASE": b + "/stability",
             "LP_A1111_URL": b, "LP_COMFYUI_URL": b}
        if keys:
            e.update(KEYS)
        return e


if __name__ == "__main__":
    f = FakeMediaprov(int(sys.argv[1]) if len(sys.argv) > 1 else 0).start()
    print(json.dumps({"base": f.base, "env": f.env()}), flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        f.stop()
