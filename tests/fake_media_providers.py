"""Stand-ins for the image and video providers lpc talks to with your own key (OpenAI, Google, Replicate, fal): nothing is paid.

    python3 tests/fake_media_providers.py 18991            serve on 127.0.0.1:18991 until killed (prints "ready")
    srv = Fake().start(); srv.base("openai") ...; srv.stop()   in-process (unit tests)

Bases: http://127.0.0.1:<port>/openai/v1, /google/v1beta, /replicate/v1, /fal. Point lp/m70 at them with LP_OWN_BASE_<PROVIDER>.
Each checks its auth header against KEYS and answers 401 with the key in the text (the clients must take it out before showing it).
Prompts with "REFUSE" are refused (400), "FAIL" makes the job fail, "SLOW" keeps a job running for 3 looks. SEEN keeps every request.

The lp/mediaprov own-key and local providers are here too, one fake per protocol, under /mp/<provider>:
bfl, ideogram, kling, luma, minimax, recraft, runway, stability, plus local ComfyUI (/mp/comfyui) and A1111 (/mp/a1111).
srv.mediaprov_env() gives their LP_MEDIAPROV_*_BASE / LP_COMFYUI_URL / LP_A1111_URL and MP_KEYS under the real key names.
Their results are public files at http://localhost:<port>/mpfiles/... (another origin than the API, so no key may go
there: a keyed download answers 400). Images are PNG MP_IMAGE_WH; videos are real MP4 headers MP_VIDEO (w, h, seconds).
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

# ------------------------------------------------------------------ lp/mediaprov providers (made-up test values)
MP_KEYS = {"bfl": "bfl-test-0123456789abcdef", "ideogram": "ideo-test-0123456789abcdef",  # lp-scan: allow (made-up test value)
           "kling": ("ak-test-0123456789abcdef", "sk-test-0123456789abcdef"), "luma": "luma-test-0123456789abcdef",  # lp-scan: allow (made-up test value)
           "minimax": "mm-test-0123456789abcdef", "recraft": "rc-test-0123456789abcdef",
           "runway": "rw-test-0123456789abcdef", "stability": "sk-st-test-0123456789abcdef"}  # lp-scan: allow (made-up test value)
MP_ENV_KEYS = {"bfl": "BFL_API_KEY", "ideogram": "IDEOGRAM_API_KEY", "luma": "LUMAAI_API_KEY",
               "minimax": "MINIMAX_API_KEY", "recraft": "RECRAFT_API_TOKEN", "runway": "RUNWAYML_API_SECRET",
               "stability": "STABILITY_API_KEY"}
MP_IMAGE_WH = (64, 48)
MP_VIDEO = (1280, 720, 5.0)


def _box(typ, payload):
    return struct.pack(">I", 8 + len(payload)) + typ + payload


def mp4(w=1280, h=720, seconds=5.0):
    """A small MP4 whose moov says its size and length (mvhd + one video trak/tkhd), like a real result file."""
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    scale = 1000
    mvhd = _box(b"mvhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, scale, int(seconds * scale)) +
                struct.pack(">IH", 0x10000, 0x100) + b"\x00" * 10 + matrix + b"\x00" * 24 + struct.pack(">I", 2))
    tkhd = _box(b"tkhd", b"\x00\x00\x00\x07" + struct.pack(">IIIII", 0, 0, 1, 0, int(seconds * scale)) + b"\x00" * 8 +
                struct.pack(">HHHH", 0, 0, 0, 0) + matrix + struct.pack(">II", w << 16, h << 16))
    return (_box(b"ftyp", b"mp42\x00\x00\x00\x00mp42isom") + _box(b"moov", mvhd + _box(b"trak", tkhd)) +
            _box(b"mdat", b"\x00" * 64))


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
            if path.startswith("/mpfiles/"):       # lp/mediaprov results, public (no key may come here)
                return self._mp_file(path)
            if path.startswith("/mp/"):
                return self._mp(method, path, body, raw)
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

        # ---------------------------------------------------------- lp/mediaprov providers
        def _mp_file(self, path):
            if self.headers.get("Authorization") or self.headers.get("x-key") or self.headers.get("Api-Key"):
                return self._send(400, {"error": "a key was sent to a public file address"})
            if path.endswith(".mp4"):
                return self._send(200, mp4(*MP_VIDEO), "video/mp4")
            return self._send(200, png(*MP_IMAGE_WH), "image/png")

        def _mp_url(self, name):
            return "http://localhost:%d/mpfiles/%s" % (self.server.server_address[1], name)

        def _mp_api(self, pid):
            return "http://127.0.0.1:%d/mp/%s" % (self.server.server_address[1], pid)

        def _mp_auth(self, pid):
            if pid in ("comfyui", "a1111"):
                return True
            if pid == "bfl":
                got = self.headers.get("x-key") or ""
                ok = got == MP_KEYS["bfl"]
            elif pid == "ideogram":
                got = self.headers.get("Api-Key") or ""
                ok = got == MP_KEYS["ideogram"]
            elif pid == "kling":                   # a fresh JWT per request (header.payload.signature)
                got = (self.headers.get("Authorization") or "")[len("Bearer "):]
                ok = got.count(".") == 2
            else:
                got = (self.headers.get("Authorization") or "")[len("Bearer "):]
                ok = got == MP_KEYS[pid]
            if not ok:
                self._send(401, {"message": "Invalid API key: %s" % got, "detail": "Invalid API key: %s" % got,
                                 "code": 1001, "base_resp": {"status_code": 1004, "status_msg": "bad key %s" % got}})
            return ok

        def _mp(self, method, path, body, raw):
            parts = path.split("/", 3)             # "", "mp", pid, rest
            pid = parts[2] if len(parts) > 2 else ""
            rest = "/" + (parts[3] if len(parts) > 3 else "")
            fn = getattr(self, "mp_" + pid, None)
            if fn is None:
                return self._send(404, {"error": "no such provider"})
            if not self._mp_auth(pid):
                return
            prompt = str(body.get("prompt") or ((body.get("input") or {}) if isinstance(body.get("input"), dict) else {}).get("prompt")
                         or raw.decode("latin-1"))
            if method == "POST" and "REFUSE" in prompt:
                return self._send(400, {"message": "Prompt blocked by the safety filter (moderation)",
                                        "detail": "Prompt blocked by the safety filter (moderation)", "code": 1301,
                                        "base_resp": {"status_code": 1026, "status_msg": "sensitive content"}})
            fn(method, rest, body, raw, prompt)

        def mp_bfl(self, method, rest, body, raw, prompt):
            if method == "POST" and rest.startswith("/v1/") and rest != "/v1/get_result":
                jid = st.new("image", prompt)
                return self._send(200, {"id": "bfl-" + jid, "polling_url": self._mp_api("bfl") + "/v1/get_result?id=bfl-" + jid})
            if method == "GET" and rest == "/v1/get_result":
                jid = self.path.split("id=", 1)[-1].replace("bfl-", "")
                s, j = st.look(jid)
                if s is None:
                    return self._send(200, {"status": "Task not found"})
                if s == "making":
                    return self._send(200, {"status": "Pending"})
                if s == "failed":
                    return self._send(200, {"status": "Error", "details": "the model could not finish"})
                return self._send(200, {"status": "Ready", "result": {"sample": self._mp_url("bfl-%s.png" % jid)}})
            self._send(404, {"detail": "Not Found"})

        def mp_ideogram(self, method, rest, body, raw, prompt):
            if method == "POST" and rest == "/v1/ideogram-v3/generate":
                return self._send(200, {"created": "2027-01-01T00:00:00Z", "data": [
                    {"url": self._mp_url("ideogram-1.png"), "is_image_safe": True, "resolution": "1024x1024", "seed": 7,
                     "style_type": "GENERAL", "prompt": "a red fox"}]})
            self._send(404, {"detail": "Not Found"})

        def mp_kling(self, method, rest, body, raw, prompt):
            if method == "POST" and rest in ("/v1/videos/text2video", "/v1/videos/image2video"):
                jid = st.new("video", prompt)
                return self._send(200, {"code": 0, "message": "SUCCEED", "data": {"task_id": "kt-" + jid, "task_status": "submitted"}})
            if method == "GET" and rest.startswith("/v1/videos/"):
                jid = rest.rsplit("/", 1)[-1].replace("kt-", "")
                s, j = st.look(jid)
                if s is None:
                    return self._send(404, {"code": 1203, "message": "task not found"})
                d = {"task_id": "kt-" + jid, "task_status": {"making": "processing", "failed": "failed", "done": "succeed"}[s]}
                if s == "failed":
                    d["task_status_msg"] = "the video could not be made"
                if s == "done":
                    d["task_result"] = {"videos": [{"id": "v1", "url": self._mp_url("kling-%s.mp4" % jid), "duration": "5.1"}]}
                return self._send(200, {"code": 0, "message": "SUCCEED", "data": d})
            self._send(404, {"code": 1200, "message": "not found"})

        def mp_luma(self, method, rest, body, raw, prompt):
            if method == "POST" and rest in ("/generations", "/generations/image"):
                jid = st.new("image" if rest.endswith("/image") else "video", prompt)
                return self._send(201, {"id": "lu-" + jid, "state": "queued"})
            if method == "GET" and rest.startswith("/generations/"):
                jid = rest.rsplit("/", 1)[-1].replace("lu-", "")
                s, j = st.look(jid)
                if s is None:
                    return self._send(404, {"detail": "Generation not found"})
                if s == "making":
                    return self._send(200, {"id": "lu-" + jid, "state": "dreaming"})
                if s == "failed":
                    return self._send(200, {"id": "lu-" + jid, "state": "failed", "failure_reason": "the model could not finish"})
                ext = "mp4" if j["kind"] == "video" else "png"
                return self._send(200, {"id": "lu-" + jid, "state": "completed",
                                        "assets": {j["kind"]: self._mp_url("luma-%s.%s" % (jid, ext))}})
            self._send(404, {"detail": "Not Found"})

        def mp_minimax(self, method, rest, body, raw, prompt):
            ok = {"status_code": 0, "status_msg": "success"}
            if method == "POST" and rest == "/v1/video_generation":
                jid = st.new("video", prompt)
                return self._send(200, {"task_id": "mm-" + jid, "base_resp": ok})
            if method == "GET" and rest == "/v1/query/video_generation":
                jid = self.path.split("task_id=", 1)[-1].replace("mm-", "")
                s, j = st.look(jid)
                if s is None:
                    return self._send(200, {"base_resp": {"status_code": 2013, "status_msg": "no such task"}})
                if s == "making":
                    return self._send(200, {"task_id": "mm-" + jid, "status": "Processing", "base_resp": ok})
                if s == "failed":
                    return self._send(200, {"task_id": "mm-" + jid, "status": "Fail", "base_resp": ok})
                return self._send(200, {"task_id": "mm-" + jid, "status": "Success", "file_id": "file-" + jid,
                                        "video_width": 1366, "video_height": 768, "base_resp": ok})
            if method == "GET" and rest == "/v1/files/retrieve":
                fid = self.path.split("file_id=", 1)[-1]
                return self._send(200, {"file": {"file_id": fid, "download_url": self._mp_url("minimax-%s.mp4" % fid)},
                                        "base_resp": ok})
            self._send(404, {"base_resp": {"status_code": 404, "status_msg": "not found"}})

        def mp_recraft(self, method, rest, body, raw, prompt):
            if method == "POST" and rest == "/images/generations":
                return self._send(200, {"created": 1, "data": [{"url": self._mp_url("recraft-1.png"), "image_id": "rc-img-1"}]})
            self._send(404, {"code": "not_found", "message": "Not Found"})

        def mp_runway(self, method, rest, body, raw, prompt):
            if method == "POST" and rest in ("/text_to_image", "/image_to_video"):
                jid = st.new("image" if rest == "/text_to_image" else "video", prompt)
                return self._send(200, {"id": "rw-" + jid})
            if method == "GET" and rest.startswith("/tasks/"):
                jid = rest.rsplit("/", 1)[-1].replace("rw-", "")
                s, j = st.look(jid)
                if s is None:
                    return self._send(404, {"error": "Task not found"})
                if s == "making":
                    return self._send(200, {"id": "rw-" + jid, "status": "RUNNING"})
                if s == "failed":
                    return self._send(200, {"id": "rw-" + jid, "status": "FAILED", "failure": "the model could not finish"})
                ext = "mp4" if j["kind"] == "video" else "png"
                return self._send(200, {"id": "rw-" + jid, "status": "SUCCEEDED", "output": [self._mp_url("runway-%s.%s" % (jid, ext))]})
            self._send(404, {"error": "Not Found"})

        def mp_stability(self, method, rest, body, raw, prompt):
            if method == "POST" and rest.startswith("/v2beta/stable-image/generate/"):
                jid = st.new("image", prompt)
                return self._send(200, png(*MP_IMAGE_WH), "image/png", {"x-request-id": "st-" + jid, "finish-reason": "SUCCESS"})
            self._send(404, {"name": "not_found", "errors": ["Not Found"]})

        def mp_comfyui(self, method, rest, body, raw, prompt):
            if method == "GET" and rest == "/object_info/CheckpointLoaderSimple":
                return self._send(200, {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["sdxl_base.safetensors"]]}}}})
            if method == "GET" and rest == "/system_stats":
                return self._send(200, {"system": {"os": "posix"}, "devices": []})
            if method == "POST" and rest == "/prompt":
                wf = body.get("prompt") if isinstance(body.get("prompt"), dict) else {}
                video = any("video" in str(n.get("class_type", "")).lower() for n in wf.values() if isinstance(n, dict))
                jid = st.new("video" if video else "image", json.dumps(wf))
                return self._send(200, {"prompt_id": "cf-" + jid, "number": 1})
            if method == "GET" and rest.startswith("/history/"):
                jid = rest.rsplit("/", 1)[-1].replace("cf-", "")
                s, j = st.look(jid)
                if s is None or s == "making":
                    return self._send(200, {})
                if s == "failed":
                    return self._send(200, {"cf-" + jid: {"status": {"status_str": "error", "completed": False}, "outputs": {}}})
                out = {"videos": [{"filename": "cf-%s.mp4" % jid, "subfolder": "", "type": "output"}]} if j["kind"] == "video" \
                    else {"images": [{"filename": "cf-%s.png" % jid, "subfolder": "", "type": "output"}]}
                return self._send(200, {"cf-" + jid: {"status": {"status_str": "success", "completed": True}, "outputs": {"9": out}}})
            if method == "GET" and rest == "/view":
                if ".mp4" in self.path:
                    return self._send(200, mp4(*MP_VIDEO), "video/mp4")
                return self._send(200, png(*MP_IMAGE_WH), "image/png")
            self._send(404, {"error": "not found"})

        def mp_a1111(self, method, rest, body, raw, prompt):
            if method == "GET" and rest == "/sdapi/v1/sd-models":
                return self._send(200, [{"title": "v1-5-pruned-emaonly.safetensors [6ce0161689]", "model_name": "v1-5-pruned-emaonly",
                                         "filename": "/models/v1-5-pruned-emaonly.safetensors"}])
            if method == "POST" and rest == "/sdapi/v1/txt2img":
                return self._send(200, {"images": [base64.b64encode(png(*MP_IMAGE_WH)).decode()], "parameters": {}, "info": "{}"})
            self._send(404, {"detail": "Not Found"})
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

    def mediaprov_base(self, pid):
        return "http://127.0.0.1:%d/mp/%s" % (self.port, pid)

    def mediaprov_env(self, keys=True):
        """Env for lp/mediaprov against these fakes: every provider base, both local servers, and (keys=True) the keys."""
        e = {"LP_MEDIAPROV_%s_BASE" % p.upper(): self.mediaprov_base(p) for p in MP_KEYS}
        e.update({"LP_COMFYUI_URL": self.mediaprov_base("comfyui"), "LP_A1111_URL": self.mediaprov_base("a1111")})
        if keys:
            e.update({MP_ENV_KEYS[p]: MP_KEYS[p] for p in MP_ENV_KEYS})
            e.update({"KLING_ACCESS_KEY": MP_KEYS["kling"][0], "KLING_SECRET_KEY": MP_KEYS["kling"][1]})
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
