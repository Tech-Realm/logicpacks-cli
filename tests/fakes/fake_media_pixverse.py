"""A fake PixVerse platform API on 127.0.0.1 (stdlib only, no network, no key ever real, no spend).

Answers what lp/mediaprov/pixverse.py calls:
    POST /openapi/v2/image/upload            multipart "image" file or "image_url" field -> Resp {img_id, img_url}
    POST /openapi/v2/video/text/generate     JSON -> Resp {video_id}
    POST /openapi/v2/video/img/generate      JSON with img_id -> Resp {video_id}
    GET  /openapi/v2/video/result/<id>       Resp {id, status, url, ...}: 5 generating, 1 done, 7 moderated, 8 failed,
                                             6 deleted
    GET  /files/<id>.mp4                     the video (a tiny real-looking MP4), no key needed (a key here is recorded)
Every answer is PixVerse's envelope {"ErrCode": 0, "ErrMsg": "success", "Resp": {...}}. A wrong API-KEY gets
HTTP 200 with ErrCode 10005 (or 401 when fail_auth_http is set).

Scenarios, picked per job by a tag in the prompt ("[failed]", "[moderated]", "[deleted]", "[slow]", "[nourl]",
"[unknown]") or by fake.scenario for the next create:
    ok         generating for `polls_before_done` polls, then done with a url
    failed     generating once, then 8          moderated  generating once, then 7
    deleted    6 at once                         slow       generating forever
    nourl      done without a url               unknown    status 3 (not documented) forever

Failure knobs (counts are used up one by one):
    create_fail = (http_status, errcode, errmsg)   the next create answers this (once)
    create_drop = True                             the next create closes the connection without an answer
    poll_fail = n                                  the next n polls answer 503
    download_fail = n                              the next n downloads answer 503
    upload_fail = (http_status, errcode, errmsg)   the next upload answers this (once)

    with FakePixverse() as fp:
        os.environ["LP_MEDIAPROV_PIXVERSE_BASE"] = fp.base
        ...
        fp.creates, fp.polls, fp.downloads, fp.uploads   counters
        fp.requests                                      [{method, path, key_ok, had_key, trace_id, body}]; keys never kept

Run alone (for an end-to-end test from another process): `python -m tests.fakes.fake_media_pixverse --port 0 --key K`
prints one JSON line {"base"} and serves until killed.
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAKE_KEY = "pv_fake_KEY_0123456789abcdefXYZ"
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
TAGS = ("failed", "moderated", "deleted", "slow", "nourl", "unknown")


class FakePixverse(object):
    def __init__(self, key=FAKE_KEY, port=0):
        self.key = key
        self.port = port
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.requests = []
        self.jobs = {}
        self.next_id = 300000001
        self.creates = self.polls = self.downloads = self.uploads = 0
        self.scenario = None
        self.polls_before_done = 2
        self.create_fail = None
        self.create_drop = False
        self.poll_fail = 0
        self.download_fail = 0
        self.upload_fail = None
        self.fail_auth_http = False
        self.download_with_key = 0

    # ---------------------------------------------------------- server
    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    def start(self):
        fake = self

        class H(_Handler):
            pass
        H.fake = fake
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self.server.daemon_threads = True
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # ---------------------------------------------------------- job logic
    def new_job(self, payload):
        with self.lock:
            vid = self.next_id
            self.next_id += 1
        prompt = str(payload.get("prompt") or "")
        scen = self.scenario or "ok"
        for t in TAGS:
            if "[%s]" % t in prompt:
                scen = t
        self.scenario = None
        self.jobs[vid] = {"scenario": scen, "polls": 0, "payload": payload}
        return vid

    def state(self, vid):
        j = self.jobs.get(vid)
        if j is None:
            return None
        j["polls"] += 1
        n, s = j["polls"], j["scenario"]
        st, url = 5, ""
        if s == "ok":
            if n > self.polls_before_done:
                st, url = 1, "%s/files/%d.mp4" % (self.base, vid)
        elif s in ("failed", "moderated"):
            if n > 1:
                st = 8 if s == "failed" else 7
        elif s == "deleted":
            st = 6
        elif s == "nourl":
            st = 1
        elif s == "unknown":
            st = 3
        return {"id": vid, "status": st, "url": url, "prompt": j["payload"].get("prompt", ""),
                "outputWidth": 960, "outputHeight": 540, "seed": 7, "size": len(MP4) if url else 0,
                "create_time": "2027-01-02T00:00:00Z"}


def env(status, errcode=0, msg="success", resp=None):
    return status, {"ErrCode": errcode, "ErrMsg": msg, "Resp": resp if resp is not None else {}}


class _Handler(BaseHTTPRequestHandler):
    fake = None

    def log_message(self, *a):
        pass

    def _send(self, status, obj=None, raw=None, ctype="application/json"):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _rec(self, body=None):
        f = self.fake
        k = self.headers.get("API-KEY")
        r = {"method": self.command, "path": self.path, "had_key": bool(k), "key_ok": k == f.key,
             "trace_id": self.headers.get("Ai-trace-id"), "ctype": self.headers.get("Content-Type"), "body": body}
        f.requests.append(r)
        return r

    def _auth(self, r):
        if r["key_ok"]:
            return True
        if self.fake.fail_auth_http:
            self._send(401, {"ErrCode": 10005, "ErrMsg": "Unauthorized: bad API-KEY %s" % self.headers.get("API-KEY")})
        else:   # PixVerse echoes nothing useful; an echo of the key here proves the adapter redacts it
            self._send(*env(200, 10005, "API key %s is invalid" % self.headers.get("API-KEY")))
        return False

    def do_POST(self):
        f = self.fake
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        path = self.path.split("?")[0]
        if path == "/openapi/v2/image/upload":
            r = self._rec({"size": len(raw), "has_file": b'name="image"; filename=' in raw,
                           "has_url": b'name="image_url"' in raw})
            if not self._auth(r):
                return
            f.uploads += 1
            if f.upload_fail:
                st, code, msg = f.upload_fail
                f.upload_fail = None
                return self._send(*env(st, code, msg))
            if not (r["body"]["has_file"] or r["body"]["has_url"]):
                return self._send(*env(400, 400017, "image is required"))
            return self._send(*env(200, resp={"img_id": 7000 + f.uploads, "img_url": f.base + "/img/x.png"}))
        m = re.match(r"^/openapi/v2/video/(text|img)/generate$", path)
        if not m:
            self._rec()
            return self._send(404, {"ErrCode": 404, "ErrMsg": "not found"})
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        r = self._rec(body)
        if not self._auth(r):
            return
        f.creates += 1
        if f.create_drop:
            f.create_drop = False
            self.close_connection = True
            try:
                self.connection.shutdown(2)
            except OSError:
                pass
            return
        if f.create_fail:
            st, code, msg = f.create_fail
            f.create_fail = None
            return self._send(*env(st, code, msg))
        if not isinstance(body, dict) or body.get("model") not in ("v3.5", "v4", "v4.5", "v5"):
            return self._send(*env(200, 400017, "Invalid parameter: model"))
        if m.group(1) == "img" and not body.get("img_id"):
            return self._send(*env(200, 400017, "Invalid parameter: img_id"))
        if m.group(1) == "text" and not body.get("prompt"):
            return self._send(*env(200, 400017, "Invalid parameter: prompt"))
        vid = f.new_job(body)
        self._send(*env(200, resp={"video_id": vid, "credits": 30}))

    def do_GET(self):
        f = self.fake
        path = self.path.split("?")[0]
        m = re.match(r"^/files/(\d+)\.mp4$", path)
        if m:
            r = self._rec()
            f.downloads += 1
            if r["had_key"]:
                f.download_with_key += 1
            if f.download_fail > 0:
                f.download_fail -= 1
                return self._send(503, raw=b"busy", ctype="text/plain")
            return self._send(200, raw=MP4, ctype="video/mp4")
        m = re.match(r"^/openapi/v2/video/result/(\d+)$", path)
        r = self._rec()
        if not m:
            return self._send(404, {"ErrCode": 404, "ErrMsg": "not found"})
        if not self._auth(r):
            return
        f.polls += 1
        if f.poll_fail > 0:
            f.poll_fail -= 1
            return self._send(503, raw=b"<html>503 busy</html>", ctype="text/html")
        st = f.state(int(m.group(1)))
        if st is None:
            return self._send(*env(200, 500030, "video not found"))
        self._send(*env(200, resp=st))


def main(argv=None):
    import argparse
    import time
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--key", default=FAKE_KEY)
    ap.add_argument("--polls-before-done", type=int, default=1)
    a = ap.parse_args(argv)
    fp = FakePixverse(key=a.key, port=a.port).start()
    fp.polls_before_done = a.polls_before_done
    print(json.dumps({"base": fp.base}), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        fp.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
