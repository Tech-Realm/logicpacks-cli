"""A stand-in for Together AI's image API (POST /v1/images/generations) on 127.0.0.1: nothing is paid, no network.

    python3 tests/fakes/fake_media_together.py [port]      serve until killed (prints "ready <base>")
    f = FakeTogether().start(); f.base ...; f.stop()       in-process (unit tests)

Checks "Authorization: Bearer <KEY>"; a wrong key gets 401 with the key in the text (the adapter must take it out).
The prompt picks the answer:
    REFUSE    422 {"error": {"message": "NSFW content detected ..."}}
    FLAGALL   200, every image flagged (has_nsfw_concept all true, black image)
    FLAGONE   200 with n images, the first flagged
    NOCREDIT  402 credit limit            RATE   429 (Retry-After 0) then 200 once     RATEALL  429 always
    BADREQ    400 invalid model options   MALFORMED  200 that is not JSON                NODATA   200 {"data": []}
    BADB64    200 with b64_json that is not base64                                   HTTPURL  200 url to a plain-http host
    SLOW      sleeps 2 s before answering  BOOM   500                                 REDIRECT 302 to /elsewhere
Otherwise 200: response_format "url" -> data[].url = <base>/files/<id>-<i>.png (served without any auth, the
request headers are recorded in .downloads), else data[].b64_json. Every request is kept in .seen.
"""
import base64
import json
import os
import struct
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "tgp_v1_TESTKEY-together-0123456789abcdef"  # lp-scan: allow (made-up test value)  # gitleaks:allow (made-up test value)


def png(w=8, h=6, rgb=(40, 120, 200)):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


PNG = png()


class FakeTogether:
    def __init__(self, key=KEY):
        self.key = key
        self.seen = []
        self.downloads = []
        self.files = {}
        self.n = 0
        self.rate_left = {}
        self.lock = threading.Lock()
        self.srv = None

    # ---------------------------------------------------------------- server
    def start(self, port=0):
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, status, body, ctype="application/json", extra=None):
                if isinstance(body, (dict, list)):
                    body = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?")[0]
                fake.downloads.append({"path": path, "headers": {k.lower(): v for k, v in self.headers.items()}})
                data = fake.files.get(path)
                if data is None:
                    return self._send(404, {"error": {"message": "not found"}})
                self._send(200, data, "image/png")

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                path = self.path.split("?")[0]
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = None
                fake.seen.append({"path": path, "headers": hdrs, "body": body})
                if path != "/v1/images/generations":
                    return self._send(404, {"error": {"message": "no such path"}})
                auth = hdrs.get("authorization", "")
                if auth != "Bearer " + fake.key:
                    return self._send(401, {"error": {"message": "Invalid API key provided: %s" % auth[7:],
                                                      "type": "invalid_request_error", "code": "invalid_api_key"}})
                if not isinstance(body, dict):
                    return self._send(400, {"error": {"message": "body is not JSON"}})
                p = str(body.get("prompt") or "")
                if "SLOW" in p:
                    time.sleep(2.0)
                if "REFUSE" in p:
                    return self._send(422, {"error": {"message": "NSFW content detected in the prompt. Try again.",
                                                      "type": "invalid_request_error"}})
                if "NOCREDIT" in p:
                    return self._send(402, {"error": {"message": "Credit limit exceeded. Add credits to continue.",
                                                      "type": "credit_limit"}})
                if "RATEALL" in p:
                    return self._send(429, {"error": {"message": "rate limit exceeded"}}, extra={"Retry-After": "0"})
                if "RATE" in p:
                    with fake.lock:
                        left = fake.rate_left.setdefault(p, 1)
                        fake.rate_left[p] = left - 1
                    if left > 0:
                        return self._send(429, {"error": {"message": "rate limit exceeded"}},
                                          extra={"Retry-After": "0"})
                if "BADREQ" in p:
                    return self._send(400, {"error": {"message": "steps must be <= 12 for this model",
                                                      "type": "invalid_request_error"}})
                if "BOOM" in p:
                    return self._send(500, {"error": {"message": "internal error"}})
                if "REDIRECT" in p:
                    return self._send(302, b"", extra={"Location": "http://127.0.0.1:9/elsewhere"})
                if "MALFORMED" in p:
                    return self._send(200, b"<html>oops</html>", "text/html")
                with fake.lock:
                    fake.n += 1
                    jid = "tgr-%04d" % fake.n
                if "NODATA" in p:
                    return self._send(200, {"id": jid, "object": "list", "data": []})
                count = int(body.get("n") or 1)
                items, nsfw = [], []
                for i in range(count):
                    flagged = "FLAGALL" in p or ("FLAGONE" in p and i == 0)
                    nsfw.append(flagged)
                    img = png(rgb=(0, 0, 0)) if flagged else PNG
                    if "BADB64" in p:
                        items.append({"index": i, "b64_json": "%%%not base64%%%"})
                    elif "HTTPURL" in p:
                        items.append({"index": i, "url": "http://images.example.com/%s.png" % jid})
                    elif body.get("response_format") == "url":
                        fp = "/files/%s-%d.png" % (jid, i)
                        fake.files[fp] = img
                        items.append({"index": i, "url": fake.base + fp})
                    else:
                        items.append({"index": i, "b64_json": base64.b64encode(img).decode()})
                out = {"id": jid, "model": body.get("model"), "object": "list", "data": items}
                if "FLAG" in p:
                    out["has_nsfw_concept"] = nsfw
                self._send(200, out)

        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.srv.daemon_threads = True
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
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


if __name__ == "__main__":
    f = FakeTogether().start(int(sys.argv[1]) if len(sys.argv) > 1 else 0)
    print("ready %s" % f.base, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        f.stop()
        os._exit(0)
