"""A local stand-in for the ElevenLabs API (https://api.elevenlabs.io/v1) for tests: real HTTP on 127.0.0.1, no network.

    fake = FakeElevenLabs(key=KEY).start()      # fake.base -> "http://127.0.0.1:<port>/v1"
    ... LP_MEDIAPROV_ELEVENLABS_BASE=fake.base ...
    fake.seen   [{"method", "path", "query", "key", "body"}]
    fake.close()

Behaviour (as the real API answers it):
    POST /v1/text-to-speech/<voice>?output_format=...   -> 200 audio/mpeg bytes (ID3 + MPEG frames), request-id header
    POST /v1/sound-generation                           -> 200 audio/mpeg bytes
    POST /v1/music                                      -> 200 audio/mpeg bytes
    GET  /v1/voices                                     -> {"voices": [...]}
    wrong xi-api-key                                    -> 401 {"detail": {"status": "invalid_api_key", ...}} (echoes the key
                                                           it got, like a careless API would, to prove scrubbing)
    text holding "QUOTA"                                -> 401 {"detail": {"status": "quota_exceeded"}}   (ElevenLabs' way)
    text holding "BUSY"                                 -> 429 too_many_concurrent_requests
    voice not in VOICES                                 -> 422 {"detail": {"status": "voice_not_found", ...}}
    text holding "NOTAUDIO"                             -> 200 text/html (a broken answer)
    text holding "BOOM"                                 -> 500
Run alone: python -m tests.fakes.fake_media_elevenlabs   (prints the base URL, serves until Ctrl-C)
"""
import http.server
import json
import threading
import urllib.parse

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x64" + b"\x00" * 413 + b"\xff\xfb\x90\x64" + b"\x55" * 413
VOICES = {"21m00Tcm4TlvDq8NWUAT": ("Rachel", "premade"), "JBFqnCBsd6RMkjVDRZzb": ("George", "premade"),
          "myClonedVoice0001": ("My clone", "cloned")}


class FakeElevenLabs:
    def __init__(self, key):
        self.key = key
        self.seen = []
        self.counter = 0
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json", rid=None):
                b = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                if rid:
                    self.send_header("request-id", rid)
                self.end_headers()
                self.wfile.write(b)

            def _handle(self, method):
                u = urllib.parse.urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = None
                got = self.headers.get("xi-api-key")
                fake.seen.append({"method": method, "path": u.path, "query": dict(urllib.parse.parse_qsl(u.query)),
                                  "key": got, "body": body})
                if got != fake.key:
                    return self._send(401, {"detail": {"status": "invalid_api_key",
                                                       "message": "Invalid API key: %s" % got}})
                text = ""
                if isinstance(body, dict):
                    text = str(body.get("text") or body.get("prompt") or "")
                if "QUOTA" in text:
                    return self._send(401, {"detail": {"status": "quota_exceeded", "message":
                                                       "This request exceeds your quota. You have 3 credits remaining."}})
                if "BUSY" in text:
                    return self._send(429, {"detail": {"status": "too_many_concurrent_requests",
                                                       "message": "Too many concurrent requests"}})
                if "BOOM" in text:
                    return self._send(500, b"internal error", "text/plain")
                if "NOTAUDIO" in text:
                    return self._send(200, b"<html>maintenance</html>", "text/html")
                fake.counter += 1
                rid = "req%04d" % fake.counter
                p = u.path
                if method == "GET" and p == "/v1/voices":
                    return self._send(200, {"voices": [
                        {"voice_id": vid, "name": nm, "category": cat, "labels": {"accent": "american"},
                         "preview_url": "https://storage.example/%s.mp3" % vid} for vid, (nm, cat) in VOICES.items()]})
                if method == "POST" and p.startswith("/v1/text-to-speech/"):
                    voice = p.rsplit("/", 1)[1]
                    if voice not in VOICES:
                        return self._send(422, {"detail": {"status": "voice_not_found", "message":
                                                           "A voice with the voice_id %s was not found." % voice}})
                    if not isinstance(body, dict) or not body.get("text") or not body.get("model_id"):
                        return self._send(422, {"detail": [{"loc": ["body", "text"], "msg": "field required"}]})
                    return self._send(200, MP3, "audio/mpeg", rid)
                if method == "POST" and p == "/v1/sound-generation":
                    d = (body or {}).get("duration_seconds")
                    if d is not None and not 0.5 <= d <= 30:
                        return self._send(422, {"detail": [{"msg": "duration_seconds out of range"}]})
                    return self._send(200, MP3, "audio/mpeg", rid)
                if method == "POST" and p == "/v1/music":
                    return self._send(200, MP3 + MP3, "audio/mpeg", rid)
                return self._send(404, {"detail": "Not Found"})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d/v1" % self.httpd.server_address[1]

    def start(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    f = FakeElevenLabs("el-fake-local-key-0123456789").start()
    print(f.base)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        f.close()
