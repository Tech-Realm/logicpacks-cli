"""A fake OpenRouter for image-output models (stdlib only, 127.0.0.1 only, no real key ever needed).

    POST /api/v1/chat/completions   answers like OpenRouter does for modalities ["image", "text"]: the image is a
                                    base64 PNG data URL in choices[0].message.images[] (a real, tiny PNG)
    GET  /_fake/requests            what was asked (Authorization is "[redacted]"; has_auth says if one came)
    POST /_fake/script              {"answers": [{"status", "body", "headers"}]}: the next calls answer these, in order
    POST /_fake/reset

Models decide the default answer (so a subprocess test can pick a path by model id alone):
    */*text-only*        a text answer with no image            */*content-part*  the image as a message.content part
    */*two*              two images in one answer               */*https-link*    an https image link (not a data URL)
    */*filtered*         finish_reason content_filter, no image */*slow*          waits 2 s first
    anything else        one PNG in message.images, usage.cost 0.0039

Use in a test:
    with FakeOpenRouter() as f:
        env = {"LP_MEDIAPROV_OPENROUTER_BASE": f.base, "OPENROUTER_API_KEY": "sk-or-..."}
        f.script(402, {"error": {"code": 402, "message": "Insufficient credits"}})
        f.requests()
Or alone: python -m tests.fakes.fake_media_openrouter --port 0   (prints one JSON line {"base"} and serves until killed).
"""
import base64
import json
import struct
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def tiny_png(r=200, g=30, b=30, w=2, h=2):
    """A real PNG (w x h, one colour)."""
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    raw = b"".join(b"\x00" + bytes([r, g, b]) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = tiny_png()
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")


def completion(model, images=(DATA_URL,), text="Here is your image.", finish="stop", cost=0.0039, where="images"):
    msg = {"role": "assistant", "content": text}
    parts = [{"type": "image_url", "image_url": {"url": u}} for u in images]
    if where == "images":
        msg["images"] = parts
    elif parts:
        msg["content"] = ([{"type": "text", "text": text}] if text else []) + parts
    return {"id": "gen-fake-%d" % int(time.time() * 1000), "provider": "FakeProvider", "model": model,
            "object": "chat.completion", "created": int(time.time()),
            "choices": [{"index": 0, "finish_reason": finish, "native_finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 1290, "total_tokens": 1299, "cost": cost}}


class FakeOpenRouter:
    def __init__(self, port=0):
        self._lock = threading.Lock()
        self._seen = []
        self._answers = []
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, status, body, headers=None):
                data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
                self.send_response(status)
                hs = {"Content-Type": "application/json"}
                hs.update(headers or {})
                for k, v in hs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/_fake/requests":
                    return self._send(200, {"requests": fake.requests()})
                if self.path == "/_fake/health":
                    return self._send(200, {"ok": True})
                return self._send(404, {"error": {"code": 404, "message": "not found"}})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                if self.path == "/_fake/reset":
                    fake.reset()
                    return self._send(200, {"ok": True})
                if self.path == "/_fake/script":
                    for a in json.loads(raw or b"{}").get("answers", []):
                        fake.script(a.get("status", 200), a.get("body"), a.get("headers"))
                    return self._send(200, {"ok": True})
                auth = self.headers.get("Authorization") or ""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = None
                with fake._lock:
                    fake._seen.append({"path": self.path, "has_auth": auth.startswith("Bearer ") and len(auth) > 7,
                                       "auth_sha": _sha(auth[7:]) if auth.startswith("Bearer ") else None,
                                       "headers": {k: ("[redacted]" if k.lower() == "authorization" else v)
                                                   for k, v in self.headers.items()},
                                       "body": body})
                    scripted = fake._answers.pop(0) if fake._answers else None
                if self.path != "/api/v1/chat/completions":
                    return self._send(404, {"error": {"code": 404, "message": "No such route"}})
                if not auth.startswith("Bearer ") or len(auth) < 15:
                    return self._send(401, {"error": {"code": 401, "message": "No auth credentials found"}})
                if scripted is not None:
                    st, b, hs = scripted
                    return self._send(st, b if b is not None else {}, hs)
                if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
                    return self._send(400, {"error": {"code": 400, "message": "messages is required"}})
                model = str(body.get("model") or "")
                if "image" not in (body.get("modalities") or []):
                    return self._send(200, completion(model, images=(), text="text only"))
                if "slow" in model:
                    time.sleep(2)
                if "text-only" in model:
                    return self._send(200, completion(model, images=(), text="I can only write text."))
                if "filtered" in model:
                    return self._send(200, completion(model, images=(), text="", finish="content_filter"))
                if "two" in model:
                    return self._send(200, completion(model, images=(DATA_URL, "data:image/png;base64,"
                                                                     + base64.b64encode(tiny_png(0, 0, 255)).decode())))
                if "https-link" in model:
                    return self._send(200, completion(model, images=("https://img.example.invalid/a.png",)))
                if "content-part" in model:
                    return self._send(200, completion(model, where="content"))
                return self._send(200, completion(model))

        self.server = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.server.daemon_threads = True
        self.base = "http://127.0.0.1:%d/api/v1" % self.server.server_address[1]
        self._t = None

    def start(self):
        self._t = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._t.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    def script(self, status, body=None, headers=None):
        with self._lock:
            self._answers.append((status, body, headers))

    def reset(self):
        with self._lock:
            self._seen.clear()
            self._answers.clear()

    def requests(self):
        with self._lock:
            return json.loads(json.dumps(self._seen))


def _sha(s):
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    port = int(argv[argv.index("--port") + 1]) if "--port" in argv else 0
    f = FakeOpenRouter(port).start()
    sys.stdout.write(json.dumps({"base": f.base}) + "\n")
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        f.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
