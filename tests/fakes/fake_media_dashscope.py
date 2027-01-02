"""A fake Alibaba DashScope (Model Studio) API for offline tests of lp/mediaprov/dashscope.py. Stdlib only, 127.0.0.1 only.

It plays the async task flow the adapter uses:
    POST /api/v1/services/aigc/text2image/image-synthesis          (needs X-DashScope-Async: enable)
    POST /api/v1/services/aigc/video-generation/video-synthesis    (same)
    GET  /api/v1/tasks/<task_id>                                    PENDING -> RUNNING -> SUCCEEDED (or the planned end)
    GET  /files/<name>.png | .mp4                                   tiny real PNG / MP4 results (no key needed)

Use:
    with FakeDashScope() as fake:
        env = {"LP_MEDIAPROV_DASHSCOPE_BASE": fake.base, "DASHSCOPE_API_KEY": fake.key}
        fake.plan(statuses=["PENDING", "RUNNING", "SUCCEEDED"])     # what each poll answers, in order
        fake.plan(submit_error=(401, "InvalidApiKey", "Invalid API-key provided."))
        fake.plan(statuses=["RUNNING", "FAILED"], fail=("DataInspectionFailed", "inappropriate content"))
        fake.plan(poll_errors=[500, 500])                           # the first polls answer 500 first
        fake.plan(result_codes=["DataInspectionFailed"])            # image results with a code instead of a url
        fake.plan(redirect=True)                                    # the create answers 302 to another path
        fake.requests                                               # [(method, path, auth, async_header, body)]
A wrong key (not fake.key) always answers 401 InvalidApiKey, like the real API. Auth values are recorded as
"Bearer <ok>" / "Bearer <wrong>" / None, never the key itself.

Alone: `python -m tests.fakes.fake_media_dashscope --port 0` prints one JSON line {"base", "key_env"} and serves.
"""
import base64
import json
import re
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
KEY = "sk-" + "fakedashscope0123456789abcdef"

T2I = "/api/v1/services/aigc/text2image/image-synthesis"
VIDEO = "/api/v1/services/aigc/video-generation/video-synthesis"


class FakeDashScope(object):
    def __init__(self, key=KEY):
        self.key = key
        self.lock = threading.Lock()
        self.requests = []
        self.tasks = {}
        self.reset_plan()
        fake = self

        class H(_Handler):
            pass
        H.fake = fake
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.root = "http://127.0.0.1:%d" % self.port
        self.base = self.root + "/api/v1"
        self._t = None

    def reset_plan(self):
        self._plan = {"statuses": ["PENDING", "RUNNING", "SUCCEEDED"], "fail": None, "submit_error": None,
                      "poll_errors": [], "result_codes": [], "redirect": False, "file_status": 200, "file_body": None,
                      "video_url": True}

    def plan(self, **kw):
        for k in kw:
            if k not in self._plan:
                raise KeyError(k)
        with self.lock:
            self._plan.update(kw)
        return self

    def start(self):
        self._t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._t.start()
        return self

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.close()

    def paths(self, method=None):
        return [r[1] for r in self.requests if method is None or r[0] == method]

    def creates(self):
        return [r for r in self.requests if r[0] == "POST"]


class _Handler(BaseHTTPRequestHandler):
    fake = None

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=()):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        for h in headers:
            self.send_header(*h)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _err(self, status, code, message):
        self._send(status, {"code": code, "message": message, "request_id": str(uuid.uuid4())})

    def _record(self, body=None):
        f = self.fake
        auth = self.headers.get("Authorization")
        if auth is not None:
            auth = "Bearer <ok>" if auth == "Bearer " + f.key else "Bearer <wrong>"
        with f.lock:
            f.requests.append((self.command, self.path, auth, self.headers.get("X-DashScope-Async"), body))
        return auth

    def _authed(self, auth):
        if auth != "Bearer <ok>":
            self._err(401, "InvalidApiKey", "Invalid API-key provided.")
            return False
        return True

    def do_POST(self):
        f = self.fake
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw.decode()) if raw else None
        except ValueError:
            body = None
        auth = self._record(body)
        if self.path not in (T2I, VIDEO):
            return self._err(404, "NotFound", "no such path")
        if not self._authed(auth):
            return
        p = f._plan
        if p["redirect"]:
            return self._send(302, b"", headers=[("Location", "http://127.0.0.1:1/steal")])
        if p["submit_error"]:
            st, code, msg = p["submit_error"]
            return self._err(st, code, msg)
        if self.headers.get("X-DashScope-Async") != "enable":
            return self._err(403, "AccessDenied", "current user api does not support synchronous calls")
        if not isinstance(body, dict) or not body.get("model") or not isinstance(body.get("input"), dict):
            return self._err(400, "InvalidParameter", "model and input are required")
        kind = "image" if self.path == T2I else "video"
        tid = str(uuid.uuid4())
        with f.lock:
            f.tasks[tid] = {"kind": kind, "body": body, "i": 0}
        self._send(200, {"output": {"task_status": "PENDING", "task_id": tid}, "request_id": str(uuid.uuid4())})

    def do_GET(self):
        f = self.fake
        auth = self._record()
        m = re.match(r"^/files/([A-Za-z0-9_-]+)\.(png|mp4)$", self.path)
        if m:
            p = f._plan
            if p["file_status"] != 200:
                return self._send(p["file_status"], b"expired", "text/plain")
            data = p["file_body"] if p["file_body"] is not None else (PNG if m.group(2) == "png" else MP4)
            return self._send(200, data, "image/png" if m.group(2) == "png" else "video/mp4")
        m = re.match(r"^/api/v1/tasks/([A-Za-z0-9._:-]+)$", self.path)
        if not m:
            return self._err(404, "NotFound", "no such path")
        if not self._authed(auth):
            return
        p = f._plan
        with f.lock:
            if p["poll_errors"]:
                st = p["poll_errors"].pop(0)
                return self._err(st, "InternalError", "a blip")
            t = f.tasks.get(m.group(1))
            if t is None:
                return self._send(200, {"output": {"task_id": m.group(1), "task_status": "UNKNOWN"},
                                        "request_id": str(uuid.uuid4())})
            seq = p["statuses"]
            st = seq[min(t["i"], len(seq) - 1)]
            t["i"] += 1
        tid = m.group(1)
        out = {"task_id": tid, "task_status": st}
        usage = None
        if st == "FAILED" and p["fail"]:
            out["code"], out["message"] = p["fail"]
        if st == "SUCCEEDED":
            if t["kind"] == "image":
                n = int((t["body"].get("parameters") or {}).get("n") or 1)
                res = []
                codes = list(p["result_codes"])
                for i in range(n):
                    if codes:
                        res.append({"code": codes.pop(0), "message": "held back"})
                    else:
                        res.append({"url": "%s/files/%s-%d.png" % (f.root, tid.replace("-", ""), i),
                                    "orig_prompt": t["body"]["input"].get("prompt", "")})
                out["results"] = res
                usage = {"image_count": sum(1 for r in res if "url" in r)}
            else:
                if p["video_url"]:
                    out["video_url"] = "%s/files/%s.mp4" % (f.root, tid.replace("-", ""))
                usage = {"video_duration": (t["body"].get("parameters") or {}).get("duration", 5), "video_count": 1}
        d = {"output": out, "request_id": str(uuid.uuid4())}
        if usage:
            d["usage"] = usage
        self._send(200, d)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m tests.fakes.fake_media_dashscope")
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args(argv)
    fake = FakeDashScope()
    if a.port:
        fake.close()
        raise SystemExit("only --port 0 is supported")
    fake.start()
    print(json.dumps({"base": fake.base, "key_env": "DASHSCOPE_API_KEY"}))
    sys.stdout.flush()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    fake.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
