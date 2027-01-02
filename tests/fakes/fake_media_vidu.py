"""A fake Vidu API (https://api.vidu.com/ent/v2 shape) on 127.0.0.1 for offline tests. Stdlib only, no real key.

    with FakeVidu(key="vk_...") as fv:
        os.environ["LP_MEDIAPROV_VIDU_BASE"] = fv.base        # http://127.0.0.1:<port>/ent/v2
        fv.polls = [{"state": "queueing"}, {"state": "success"}]   # GET /tasks/<id>/creations answers in order (last repeats)
        fv.create = (402, {"reason": "CreditInsufficient"})        # the next create answers this
        fv.create_429 = 2                                          # the next 2 creates answer 429 first
        fv.poll_fail = [503, 503]                                  # the next polls answer these statuses first
        fv.download_status = 404 ; fv.download_redirect = "http://example.com/x.mp4"
        fv.requests          every call: method, path, auth ("[redacted]" / None), body (images cut short)

Endpoints: POST /ent/v2/{text2video,img2video,reference2video,start-end2video}, GET /ent/v2/tasks/<id>/creations,
POST /ent/v2/tasks/<id>/cancel, GET /files/<name>.mp4 (the result; must come WITHOUT Authorization, else 400).
Auth: "Authorization: Token <key>", else 401 {"code":401,"reason":"UnAuthorized"}.
Run alone: python -m tests.fakes.fake_media_vidu --port 0   (prints {"base", "key"} and serves until killed).
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
DEFAULT_KEY = "vk_fake_vidu_SECRET_0123456789abcdef"
CREATE_PATHS = ("text2video", "img2video", "reference2video", "start-end2video")


class FakeVidu:
    def __init__(self, key=DEFAULT_KEY, port=0):
        self.key = key
        self._lock = threading.Lock()
        self.reset()
        fake = self

        class H(_Handler):
            state = fake

        self.server = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.root = "http://127.0.0.1:%d" % self.port
        self.base = self.root + "/ent/v2"
        self._thread = None

    def reset(self):
        self.requests = []
        self.create = None            # (status, body) for the next create, or None for a normal task
        self.create_429 = 0
        self.poll_fail = []           # statuses answered (in order) before the real poll answers
        self.polls = [{"state": "success"}]
        self.poll_status = 200
        self.cancel_status = 200
        self.download_status = 200
        self.download_redirect = None
        self.download_fail = 0        # first N downloads answer 503
        self.creations = None         # override the creations list in a success answer
        self.tasks = {}               # task id -> {"n": polls seen, "endpoint", "body"}
        self.cancelled = []
        self._seq = 0

    def __enter__(self):
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()

    def file_url(self, name):
        return "%s/files/%s" % (self.root, name)

    def calls(self, method=None, prefix=""):
        return [r for r in self.requests if (method is None or r["method"] == method) and r["path"].startswith(prefix)]


class _Handler(BaseHTTPRequestHandler):
    state = None

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, raw=None, ctype="application/json", headers=None):
        body = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _record(self, body):
        s = self.state
        auth = self.headers.get("Authorization")
        short = body
        if isinstance(body, dict) and isinstance(body.get("images"), list):
            short = dict(body, images=[str(i)[:40] for i in body["images"]])
        with s._lock:
            s.requests.append({"method": self.command, "path": self.path, "auth": "[redacted]" if auth else None,
                               "auth_ok": auth == "Token " + s.key, "body": short, "full_body": body})

    def _authed(self):
        return self.headers.get("Authorization") == "Token " + self.state.key

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {"_raw": raw[:100].decode("latin-1")}

    def do_POST(self):
        s = self.state
        body = self._body()
        self._record(body)
        parts = self.path.strip("/").split("/")
        if not self._authed():
            return self._send(401, {"code": 401, "reason": "UnAuthorized",
                                    "message": "invalid token " + (self.headers.get("Authorization") or "")})
        if parts[:2] == ["ent", "v2"] and len(parts) == 3 and parts[2] in CREATE_PATHS:
            if s.create_429 > 0:
                s.create_429 -= 1
                return self._send(429, {"code": 429, "reason": "TooManyRequests"}, headers={"Retry-After": "1"})
            if s.create is not None:
                st, b = s.create
                s.create = None
                return self._send(st, b)
            with s._lock:
                s._seq += 1
                tid = "8%017d" % s._seq
                s.tasks[tid] = {"n": 0, "endpoint": parts[2], "body": body}
            return self._send(200, {"task_id": tid, "state": "created", "model": body.get("model"),
                                    "prompt": body.get("prompt", ""), "credits": 4, "created_at": "2027-01-02T00:00:00Z"})
        if parts[:3] == ["ent", "v2", "tasks"] and len(parts) == 5 and parts[4] == "cancel":
            s.cancelled.append(parts[3])
            if s.cancel_status != 200:
                return self._send(s.cancel_status, {"reason": "TaskCannotCancel"})
            return self._send(200, {})
        self._send(404, {"reason": "NotFound"})

    def do_GET(self):
        s = self.state
        self._record(None)
        parts = self.path.strip("/").split("/")
        if parts[0] == "files":
            if self.headers.get("Authorization"):
                return self._send(400, {"reason": "a key was sent to the file host"})
            if s.download_redirect:
                return self._send(302, {}, headers={"Location": s.download_redirect})
            if s.download_fail > 0:
                s.download_fail -= 1
                return self._send(503, {"reason": "busy"})
            if s.download_status != 200:
                return self._send(s.download_status, {"reason": "expired"})
            return self._send(200, raw=MP4, ctype="video/mp4")
        if not self._authed():
            return self._send(401, {"code": 401, "reason": "UnAuthorized"})
        if parts[:3] == ["ent", "v2", "tasks"] and len(parts) == 5 and parts[4] == "creations":
            tid = parts[3]
            if s.poll_fail:
                st = s.poll_fail.pop(0)
                return self._send(st, {"reason": "InternalServiceFailure"})
            t = s.tasks.get(tid)
            if t is None:
                return self._send(404, {"code": 404, "reason": "TaskNotFound"})
            if s.poll_status != 200:
                return self._send(s.poll_status, {"reason": "Forbidden"})
            ans = dict(s.polls[min(t["n"], len(s.polls) - 1)])
            t["n"] += 1
            ans.setdefault("id", tid)
            ans.setdefault("credits", 4)
            if ans.get("state") == "success" and "creations" not in ans:
                ans["creations"] = s.creations if s.creations is not None else [
                    {"id": "c1", "url": s.file_url("%s.mp4" % tid), "cover_url": "https://cdn.example/cover.jpg"}]
            return self._send(200, ans)
        self._send(404, {"reason": "NotFound"})


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m tests.fakes.fake_media_vidu")
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args(argv)
    fv = FakeVidu(port=a.port)
    print(json.dumps({"base": fv.base, "key": fv.key}))
    sys.stdout.flush()
    try:
        fv.server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
