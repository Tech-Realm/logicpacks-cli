"""A fake BytePlus ModelArk (Seedream images, Seedance video tasks) on 127.0.0.1 for offline tests. Stdlib only.

    with FakeArk() as fa:
        os.environ["LP_MEDIAPROV_ARK_BASE"] = fa.base        # http://127.0.0.1:<port>/api/v3
        fa.statuses = ["queued", "running", "succeeded"]     # what successive task polls answer
        fa.fail_next("POST", 429, "RateLimitExceeded")       # the next POST answers 429 with a ModelArk error body
        fa.requests                                          # [{method, path, auth, body}] ('auth' is True/False only)

Endpoints: POST /api/v3/images/generations, POST /api/v3/contents/generations/tasks,
GET /api/v3/contents/generations/tasks/<id>, GET /files/<name> (tiny real PNG / MP4 bytes, no key needed).
Only KEY is accepted as the Bearer key. `python -m tests.fakes.fake_media_ark` prints {"base", "key"} and serves.
"""
import base64
import json
import struct
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "ark-fake-key-5f1c0e9d2b7a44c1"


def tiny_png():
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    raw = b"\x00\xff\x00\x00"
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = tiny_png()
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 32 + b"fake-seedance-video"


class FakeArk(object):
    def __init__(self, key=KEY):
        self.key = key
        self.statuses = ["queued", "running", "succeeded"]
        self.fail_error = {"code": "OutputVideoSensitiveContentDetected", "message": "the output may be unsafe"}
        self.file_host = None          # override the host of result links (e.g. "https://evil.example")
        self.item_error = None         # an image item error dict to put in place of the first image
        self.video_url = None          # override the finished video link
        self.no_video = False
        self.bad_json = False
        self.redirect_submit = False
        self.requests = []
        self.polls = 0
        self._fails = []
        self._n = 0
        self.lock = threading.Lock()
        self.httpd = None

    # ---------------------------------------------------------- control
    def fail_next(self, method, status, code, message="fake failure", times=1):
        self._fails.append({"method": method, "status": status, "code": code, "message": message, "times": times})

    def _take_fail(self, method):
        with self.lock:
            for f in self._fails:
                if f["method"] == method and f["times"] > 0:
                    f["times"] -= 1
                    return f
        return None

    def __enter__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def root(self):
        return "http://127.0.0.1:%d" % self.httpd.server_address[1]

    @property
    def base(self):
        return self.root + "/api/v3"

    def paths(self, method=None):
        return [r["path"] for r in self.requests if method is None or r["method"] == method]

    def file_url(self, name):
        return (self.file_host or self.root) + "/files/" + name


def _handler(fa):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, obj=None, raw=None, ctype="application/json", headers=None):
            body = raw if raw is not None else json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _err(self, status, code, message):
            self._send(status, {"error": {"code": code, "message": message, "type": "fake"}})

        def _record(self, body):
            auth = self.headers.get("Authorization") or ""
            try:
                parsed = json.loads(body.decode()) if body else None
            except ValueError:
                parsed = None
            with fa.lock:
                fa.requests.append({"method": self.command, "path": self.path, "auth": bool(auth), "body": parsed,
                                    "auth_ok": auth == "Bearer " + fa.key})
            return auth, parsed

        def _authed(self, auth):
            if auth != "Bearer " + fa.key:
                self._err(401, "AuthenticationError", "The API key in the request is missing or invalid.")
                return False
            return True

        def do_GET(self):
            auth, _ = self._record(b"")
            if self.path.startswith("/files/"):
                name = self.path[len("/files/"):]
                return self._send(200, raw=MP4 if name.endswith(".mp4") else PNG,
                                  ctype="video/mp4" if name.endswith(".mp4") else "image/png")
            if not self._authed(auth):
                return
            f = fa._take_fail("GET")
            if f:
                return self._err(f["status"], f["code"], f["message"])
            pre = "/api/v3/contents/generations/tasks/"
            if self.path.startswith(pre):
                tid = self.path[len(pre):]
                with fa.lock:
                    st = fa.statuses[min(fa.polls, len(fa.statuses) - 1)]
                    fa.polls += 1
                t = {"id": tid, "model": "seedance", "status": st, "created_at": 1767300000, "updated_at": 1767300060}
                if st == "succeeded" and not fa.no_video:
                    t["content"] = {"video_url": fa.video_url or fa.file_url(tid + ".mp4")}
                    t["usage"] = {"completion_tokens": 108900, "total_tokens": 108900}
                if st == "failed":
                    t["error"] = fa.fail_error
                return self._send(200, t)
            self._err(404, "NotFound", "no such path")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            auth, d = self._record(body)
            if not self._authed(auth):
                return
            f = fa._take_fail("POST")
            if f:
                return self._err(f["status"], f["code"], f["message"])
            if fa.redirect_submit:
                return self._send(302, {}, headers={"Location": "https://elsewhere.example/steal"})
            if fa.bad_json:
                return self._send(200, raw=b"<html>gateway</html>", ctype="text/html")
            if not isinstance(d, dict) or not d.get("model"):
                return self._err(400, "InvalidParameter", "model is required")
            if self.path == "/api/v3/images/generations":
                cnt = 1
                if d.get("sequential_image_generation") == "auto":
                    cnt = int((d.get("sequential_image_generation_options") or {}).get("max_images") or 1)
                items = []
                for i in range(cnt):
                    if i == 0 and fa.item_error:
                        items.append({"error": fa.item_error})
                    elif d.get("response_format") == "b64_json":
                        items.append({"b64_json": base64.b64encode(PNG).decode(), "size": d.get("size")})
                    else:
                        items.append({"url": fa.file_url("img-%d.png" % i), "size": d.get("size")})
                return self._send(200, {"model": d["model"], "created": 1767300000, "data": items,
                                        "usage": {"generated_images": len(items), "output_tokens": 16384}})
            if self.path == "/api/v3/contents/generations/tasks":
                if not isinstance(d.get("content"), list) or not d["content"]:
                    return self._err(400, "InvalidParameter", "content is required")
                with fa.lock:
                    fa._n += 1
                    tid = "cgt-fake-%04d" % fa._n
                return self._send(200, {"id": tid})
            self._err(404, "NotFound", "no such path")

    return H


def main():
    import time
    with FakeArk() as fa:
        print(json.dumps({"base": fa.base, "key": fa.key}), flush=True)
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    main()
