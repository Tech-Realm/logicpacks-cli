"""Stand-ins for the image and video providers lpc talks to with your own key (OpenAI, Google, Replicate, fal): nothing is paid.

    python3 tests/fake_media_providers.py 18991            serve on 127.0.0.1:18991 until killed (prints "ready")
    srv = Fake().start(); srv.base("openai") ...; srv.stop()   in-process (unit tests)

Bases: http://127.0.0.1:<port>/openai/v1, /google/v1beta, /replicate/v1, /fal. Point lp/m70 at them with LP_OWN_BASE_<PROVIDER>.
Each checks its auth header against KEYS and answers 401 with the key in the text (the clients must take it out before showing it).
Prompts with "REFUSE" are refused (400), "FAIL" makes the job fail, "SLOW" keeps a job running for 3 looks. SEEN keeps every request.
"""
import base64
import json
import os
import struct
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEYS = {"openai": "sk-test-openai-0123456789abcdef", "google": "AIzaTEST-google-0123456789abcdef",  # lp-scan: allow (made-up test value)
        "replicate": "r8_test_replicate_0123456789abcdef", "fal": "fal_test_0123456789abcdef"}


def png(w=8, h=6, rgb=(200, 60, 40)):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 64 + b"\xff\xd9"
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00\x00\x00\x08free" + b"\x00" * 256


class Seen(list):
    """The requests seen; with .out set, also written to that file after each one (the m70 e2e reads it from another process)."""
    out = None

    def append(self, x):
        list.append(self, x)
        if self.out:
            with open(self.out + ".part", "w") as fh:
                json.dump(list(self), fh)
            os.replace(self.out + ".part", self.out)


class State:
    def __init__(self):
        self.seen = Seen()
        self.jobs = {}      # id -> {looks, prompt, kind, fail}
        self.n = 0
        self.lock = threading.Lock()

    def new(self, kind, prompt):
        with self.lock:
            self.n += 1
            jid = "job%04d" % self.n
            self.jobs[jid] = {"looks": 0, "kind": kind, "prompt": prompt, "slow": "SLOW" in prompt, "fail": "FAIL" in prompt}
            return jid

    def look(self, jid):
        """None (no such job), "making", "failed" or "done"."""
        with self.lock:
            j = self.jobs.get(jid)
            if not j:
                return None, None
            j["looks"] += 1
            need = 3 if j["slow"] else 1
            if j["looks"] < need:
                return "making", j
            return ("failed" if j["fail"] else "done"), j


def make_handler(st):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", extra=None):
            b = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            ct = self.headers.get("Content-Type") or ""
            if ct.startswith("application/json"):
                try:
                    return json.loads(raw or b"{}"), raw
                except ValueError:
                    return {}, raw
            return {}, raw

        def _auth(self, p):
            want = {"openai": "Bearer " + KEYS["openai"], "replicate": "Bearer " + KEYS["replicate"], "fal": "Key " + KEYS["fal"]}
            if p == "google":
                ok = self.headers.get("x-goog-api-key") == KEYS["google"]
                got = self.headers.get("x-goog-api-key") or ""
            else:
                got = self.headers.get("Authorization") or ""
                ok = got == want[p]
            if not ok:
                self._send(401, {"error": {"message": "Incorrect API key provided: %s. You can find your key in your dashboard." % got.split(" ")[-1]}})
            return ok

        def _host(self):
            return "http://%s" % self.headers.get("Host")

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def _route(self, method):
            path = self.path.split("?")[0]
            body, raw = self._body() if method == "POST" else ({}, b"")
            st.seen.append({"method": method, "path": path, "body": body, "raw_len": len(raw), "ctype": self.headers.get("Content-Type"),
                            "prefer": self.headers.get("Prefer"), "auth": bool(self.headers.get("Authorization") or self.headers.get("x-goog-api-key")),
                            "raw_head": raw[:2000].decode("latin-1")})
            if path.startswith("/files/"):          # results, public (no key)
                if self.headers.get("Authorization") or self.headers.get("x-goog-api-key"):
                    return self._send(400, {"error": "a key was sent to a public file address"})
                if path.endswith(".mp4"):
                    return self._send(200, MP4, "video/mp4")
                if path.endswith(".jpg"):
                    return self._send(200, JPG, "image/jpeg")
                return self._send(200, png(), "image/png")
            if path == "/redirect/file.png":
                return self._send(302, b"", "text/plain", {"Location": self._host() + "/files/moved.png"})
            prov = path.split("/")[1] if path.count("/") >= 1 else ""
            if prov not in KEYS:
                return self._send(404, {"error": "no such provider"})
            if not self._auth(prov):
                return
            prompt = str(body.get("prompt") or (body.get("input") or {}).get("prompt") or
                         (((body.get("contents") or [{}])[0].get("parts") or [{}])[0].get("text")) or
                         ((body.get("instances") or [{}])[0].get("prompt")) or raw.decode("latin-1"))
            if "REFUSE" in prompt and method == "POST":
                return self._send(400, {"error": {"message": "Your request was rejected by the safety system."}})
            getattr(self, "p_" + prov)(method, path[len(prov) + 1:], body, raw, prompt)

        # ---------------------------------------------------------- OpenAI
        def p_openai(self, method, path, body, raw, prompt):
            if method == "POST" and path in ("/v1/images/generations", "/v1/images/edits"):
                return self._send(200, {"created": 1, "data": [{"b64_json": base64.b64encode(png()).decode()}]})
            if method == "POST" and path == "/v1/videos":
                jid = st.new("video", prompt)
                return self._send(200, {"id": "video_" + jid, "status": "queued", "progress": 0})
            if method == "POST" and path == "/v1/chat/completions":
                said = ((body.get("messages") or [{}])[-1].get("content") or "")[:30]
                return self._send(200, {"choices": [{"message": {"content": "A vivid prompt about " + said}, "finish_reason": "stop"}]})
            if method == "GET" and path.startswith("/v1/videos/"):
                rest = path[len("/v1/videos/"):]
                jid = rest.split("/")[0].replace("video_", "")
                if rest.endswith("/content"):
                    return self._send(200, MP4, "video/mp4")
                s, j = st.look(jid)
                if s is None:
                    return self._send(404, {"error": {"message": "no such video"}})
                return self._send(200, {"id": "video_" + jid, "status": {"making": "in_progress", "failed": "failed", "done": "completed"}[s], "progress": 40,
                                        "error": {"message": "the video could not be made"} if s == "failed" else None})
            self._send(404, {"error": {"message": "unknown path " + path}})

        # ---------------------------------------------------------- Google
        def p_google(self, method, path, body, raw, prompt):
            if method == "POST" and path.endswith(":generateContent"):
                if "BLOCK" in prompt:
                    return self._send(200, {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}})
                return self._send(200, {"candidates": [{"content": {"parts": [{"text": "here"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png()).decode()}}]}}]})
            if method == "POST" and path.endswith(":predict"):
                return self._send(200, {"predictions": [{"bytesBase64Encoded": base64.b64encode(png()).decode(), "mimeType": "image/png"}]})
            if method == "POST" and path.endswith(":predictLongRunning"):
                jid = st.new("video", prompt)
                return self._send(200, {"name": "models/veo/operations/" + jid})
            if method == "POST" and path == "/v1beta/openai/chat/completions":
                return self._send(200, {"choices": [{"message": {"content": "A vivid prompt"}, "finish_reason": "stop"}]})
            if method == "GET" and "/operations/" in path:
                s, j = st.look(path.rsplit("/", 1)[1])
                if s is None:
                    return self._send(404, {"error": {"message": "no such operation"}})
                if s == "making":
                    return self._send(200, {"name": path, "done": False})
                if s == "failed":
                    return self._send(200, {"name": path, "done": True, "error": {"code": 3, "message": "video generation failed"}})
                return self._send(200, {"name": path, "done": True, "response": {"generateVideoResponse": {"generatedSamples": [
                    {"video": {"uri": self._host() + "/google/v1beta/files/vid1:download?alt=media"}}]}}})
            if method == "GET" and path.startswith("/v1beta/files/"):
                return self._send(200, MP4, "video/mp4")
            self._send(404, {"error": {"message": "unknown path " + path}})

        # ---------------------------------------------------------- Replicate
        def p_replicate(self, method, path, body, raw, prompt):
            if method == "POST" and path == "/v1/files":
                return self._send(201, {"id": "file1", "urls": {"get": self._host() + "/replicate/v1/files/file1"}})
            if method == "POST" and path.startswith("/v1/models/") and path.endswith("/predictions"):
                model = path[len("/v1/models/"):-len("/predictions")]
                video = "seedance" in model or "video" in model
                jid = st.new("video" if video else "image", prompt)
                if self.headers.get("Prefer", "").startswith("wait") and "SLOW" not in prompt and "FAIL" not in prompt:
                    st.jobs[jid]["looks"] = 99
                    return self._send(201, {"id": jid, "status": "succeeded", "output": [self._host() + "/files/%s.png" % jid]})
                return self._send(201, {"id": jid, "status": "starting", "output": None})
            if method == "GET" and path.startswith("/v1/predictions/"):
                jid = path.rsplit("/", 1)[1]
                s, j = st.look(jid)
                if s is None:
                    return self._send(404, {"detail": "Not found."})
                ext = "mp4" if j["kind"] == "video" else "png"
                return self._send(200, {"id": jid, "status": {"making": "processing", "failed": "failed", "done": "succeeded"}[s],
                                        "output": (self._host() + "/files/%s.%s" % (jid, ext)) if s == "done" else None,
                                        "error": "E005: the model could not finish" if s == "failed" else None})
            self._send(404, {"detail": "unknown path " + path})

        # ---------------------------------------------------------- fal
        def p_fal(self, method, path, body, raw, prompt):
            if method == "POST" and not path.startswith("/requests") and "/requests/" not in path:
                model = path.lstrip("/")
                jid = st.new("video" if "video" in model else "image", prompt)
                root = "/".join(model.split("/")[:2])
                b = self._host() + "/fal/" + root + "/requests/" + jid
                if "EVIL" in prompt:
                    return self._send(200, {"request_id": jid, "status_url": "http://evil.example/" + jid, "response_url": b})
                return self._send(200, {"request_id": jid, "status_url": b + "/status", "response_url": b})
            if method == "GET" and "/requests/" in path:
                jid = path.split("/requests/")[1].split("/")[0]
                if path.endswith("/status"):
                    s, j = st.look(jid)
                    if s is None:
                        return self._send(404, {"detail": "no such request"})
                    return self._send(200, {"status": "IN_PROGRESS" if s == "making" else "COMPLETED"})
                j = st.jobs.get(jid)
                if not j:
                    return self._send(404, {"detail": "no such request"})
                if j["fail"]:
                    return self._send(422, {"detail": [{"msg": "the model could not make this"}]})
                if j["kind"] == "video":
                    return self._send(200, {"video": {"url": self._host() + "/files/%s.mp4" % jid}})
                return self._send(200, {"images": [{"url": self._host() + "/files/%s.jpg" % jid, "content_type": "image/jpeg"}]})
            self._send(404, {"detail": "unknown path " + path})
    return H


class Fake:
    def __init__(self, port=0):
        self.state = State()
        self.srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(self.state))
        self.port = self.srv.server_address[1]

    def start(self):
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def base(self, p):
        return "http://127.0.0.1:%d/%s" % (self.port, {"openai": "openai/v1", "google": "google/v1beta", "replicate": "replicate/v1", "fal": "fal"}[p])

    def env(self, keys=True):
        e = {"LP_OWN_BASE_%s" % p.upper(): self.base(p) for p in KEYS}
        if keys:
            e.update({"OPENAI_API_KEY": KEYS["openai"], "GEMINI_API_KEY": KEYS["google"], "REPLICATE_API_TOKEN": KEYS["replicate"], "FAL_KEY": KEYS["fal"]})
        return e

    @property
    def seen(self):
        return self.state.seen


if __name__ == "__main__":
    f = Fake(int(sys.argv[1]) if len(sys.argv) > 1 else 0)
    print("ready %d" % f.port, flush=True)
    if len(sys.argv) > 2:
        f.state.seen.out = sys.argv[2]
    f.srv.serve_forever()
