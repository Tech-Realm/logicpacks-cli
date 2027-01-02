"""A fake Leonardo.ai REST API (stdlib http.server) for lp/mediaprov/leonardo.py tests. No network, no real key.

    with FakeLeonardo(key=KEY) as fake:          # fake.base -> http://127.0.0.1:<port>/api/rest/v1
        fake.mode = "ok"                          # see MODES
        env = {"LP_MEDIAPROV_LEONARDO_BASE": fake.base}
        ...
        fake.requests                             # [{"method", "path", "auth", "auth_header", "body"}]

Create endpoints: POST /generations (images), /generations-text-to-video (Motion 2.0), /generations-motion-svd.
Status: GET /generations/<id> -> {"generations_by_pk": {"status": PENDING | COMPLETE | FAILED, "generated_images": [...]}}.
Results: GET /files/<name> (no key needed; a keyed download is recorded so tests can prove it never happens),
/cdn/<name> redirects to /files/<name> (like a CDN hop). Error bodies echo the Authorization header they got, so the
tests prove the adapter scrubs it.
"""
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64

MODES = ("ok", "auth", "quota402", "quota429", "quota400", "refused", "refused_nsfw", "refused_failed", "malformed",
         "malformed_nojob", "malformed_poll", "malformed_nogen", "slow", "url_only", "failed", "poll_flaky", "redirect",
         "bad_request", "server_error", "empty_result", "http_result")

PREFIX = "/api/rest/v1"


class _Handler(BaseHTTPRequestHandler):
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
            body = raw
        f = self.server.fake
        auth = self.headers.get("Authorization") or ""
        rec = {"method": self.command, "path": self.path, "auth": auth == "Bearer " + f.key,
               "auth_header": bool(auth), "body": body}
        with f.lock:
            f.requests.append(rec)
        return rec

    # ---------------------------------------------------------- create
    def do_POST(self):
        rec = self._record()
        f = self.server.fake
        path = self.path[len(PREFIX):] if self.path.startswith(PREFIX) else None
        kinds = {"/generations": ("sdGenerationJob", "image"),
                 "/generations-text-to-video": ("motionVideoGenerationJob", "video"),
                 "/generations-motion-svd": ("motionSvdGenerationJob", "video")}
        if path not in kinds:
            return self._send(404, {"error": "no route"})
        got = self.headers.get("Authorization") or ""
        if not rec["auth"] or f.mode == "auth":
            return self._send(401, {"error": "Invalid token: %s" % got, "code": "invalid-jwt"})
        m = f.mode
        if m == "quota402":
            return self._send(402, {"error": "Payment required, key %s" % got})
        if m == "quota429":
            return self._send(429, {"error": "Too many requests"}, headers={"Retry-After": "1"})
        if m == "quota400":
            return self._send(400, {"error": "You do not have enough API tokens to complete this request"})
        if m == "refused":
            return self._send(400, {"error": "content moderation filter: prompt flagged (%s)" % got})
        if m == "bad_request":
            return self._send(400, {"error": "width must be less than or equal to 1536"})
        if m == "server_error":
            return self._send(500, {"error": "internal"})
        if m == "redirect":
            return self._send(302, b"", headers={"Location": "https://evil.example/steal"})
        if m == "malformed":
            return self._send(200, b"<html>gateway hiccup</html>", "text/html")
        if m == "malformed_nojob":
            return self._send(200, {"sdGenerationJob": {"apiCreditCost": 3}})
        jobkey, kind = kinds[path]
        with f.lock:
            f.n += 1
            gid = "gen-%04d-aaaa-bbbb" % f.n
            f.gens[gid] = {"kind": kind, "polls": 0, "body": rec["body"]}
        return self._send(200, {jobkey: {"generationId": gid, "apiCreditCost": 7}})

    # ---------------------------------------------------------- status + files
    def do_GET(self):
        rec = self._record()
        f = self.server.fake
        base = "http://127.0.0.1:%d" % self.server.server_port
        if self.path.startswith("/files/"):
            data = MP4 if self.path.endswith(".mp4") else PNG
            return self._send(200, data, "video/mp4" if self.path.endswith(".mp4") else "image/png")
        if self.path.startswith("/cdn/"):
            return self._send(302, b"", headers={"Location": base + "/files/" + self.path[len("/cdn/"):]})
        if not self.path.startswith(PREFIX + "/generations/"):
            return self._send(404, {"error": "no route"})
        if not rec["auth"]:
            return self._send(401, {"error": "Invalid token"})
        gid = self.path[len(PREFIX + "/generations/"):]
        with f.lock:
            g = f.gens.get(gid)
            if g is None:
                return self._send(404, {"error": "no such generation"})
            g["polls"] += 1
            n = g["polls"]
        m = f.mode
        if m == "poll_flaky" and n <= 2:
            return self._send(503, {"error": "busy"})
        if m == "malformed_poll":
            return self._send(200, b"not json at all", "text/plain")
        if m == "malformed_nogen":
            return self._send(200, {"generations_by_pk": None})
        if m == "slow" or n <= f.pending_polls:
            return self._send(200, {"generations_by_pk": {"id": gid, "status": "PENDING", "generated_images": []}})
        if m == "failed":
            return self._send(200, {"generations_by_pk": {"id": gid, "status": "FAILED", "generated_images": []}})
        if m == "refused_failed":
            return self._send(200, {"generations_by_pk": {"id": gid, "status": "FAILED",
                                                          "failureReason": "NSFW content detected"}})
        vid = g["kind"] == "video"
        imgs = []
        num = 1 if vid else int((g["body"] or {}).get("num_images") or 1)
        for i in range(num):
            name = "%s-%d.%s" % (gid, i, "mp4" if vid else "png")
            if m == "refused_nsfw":
                imgs.append({"id": "img-%d" % i, "url": None, "nsfw": True})
            elif m == "url_only":
                imgs.append({"motionMP4URL": base + "/cdn/" + name} if vid else {"url": base + "/cdn/" + name})
            elif m == "http_result":
                imgs.append({"url": "http://cdn.example.test/" + name, "motionMP4URL": "http://cdn.example.test/" + name})
            elif vid:
                imgs.append({"id": "img-%d" % i, "url": base + "/files/%s-%d.jpg" % (gid, i), "nsfw": False,
                             "motionMP4URL": base + "/files/" + name})
            else:
                imgs.append({"id": "img-%d" % i, "url": base + "/files/" + name, "nsfw": False, "likeCount": 0})
        if m == "empty_result":
            imgs = []
        return self._send(200, {"generations_by_pk": {"id": gid, "status": "COMPLETE", "generated_images": imgs,
                                                      "modelId": (g["body"] or {}).get("modelId")}})


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):                                  # no slow reverse DNS (socket.getfqdn) on macOS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class FakeLeonardo:
    def __init__(self, key, mode="ok", pending_polls=1):
        self.key, self.mode, self.pending_polls = key, mode, pending_polls
        self.requests, self.gens, self.n = [], {}, 0
        self.lock = threading.Lock()
        self.srv = None

    def start(self):
        self.srv = _Server(("127.0.0.1", 0), _Handler)
        self.srv.fake = self
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    def reset(self, mode="ok", pending_polls=1):
        with self.lock:
            self.mode, self.pending_polls = mode, pending_polls
            self.requests, self.gens = [], {}

    @property
    def root(self):
        return "http://127.0.0.1:%d" % self.srv.server_port

    @property
    def base(self):
        return self.root + PREFIX

    def creates(self):
        return [r for r in self.requests if r["method"] == "POST"]

    def downloads(self):
        return [r for r in self.requests if r["path"].startswith(("/files/", "/cdn/"))]
