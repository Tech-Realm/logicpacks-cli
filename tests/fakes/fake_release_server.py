"""A fake binaries release server for `lpc update` / `lpc doctor --fetch` tests: one threaded stdlib HTTP server on
127.0.0.1 serving a binaries manifest (lp/lpc/binaries.py format) and the files it names. Nothing real is downloaded.

    from tests.fakes.fake_release_server import start_fake_release

    with start_fake_release("good", version="9.9.9") as rel:
        env["LPC_MANIFEST_URL"] = rel.manifest_url        # http://127.0.0.1:<port>/manifest.json
        ... run lpc update ...
        rel.set_mode("tampered")                          # switch at any time (the next request sees it)
        rel.requests                                      # [{"method", "path", "range", "status", "sent"}]
        rel.blob("lpws")                                  # the bytes a good download of lpws must give

Modes (what a file request gets; the manifest is always served unless the mode is "404" or "slow_manifest"):
  good            200 with the right bytes; a Range: bytes=N- request gets 206 with the rest (resume)
  tampered        the same size, one byte flipped: the manifest sha256 no longer matches
  truncated       a clean, shorter answer (Content-Length says the short length): the size check must refuse it
  cut             Content-Length says the full (rest of the) file, CUT_AT bytes are sent, then the connection is closed
  slow            the answer headers come after `slow_s` seconds (the first byte is late), then the good bytes
  slow_manifest   like slow, for the manifest too
  404             every path 404 (manifest included): a version that was never released
  404_file        the manifest is served, every file 404
  resume          the first `cuts` file requests are cut like "cut", every one after is "good" (Range honoured)

Manifest: {"schema": 1, "version": V, "files": {"<name>-<os>-<arch>": {"url": "files/<name>-<os>-<arch>",
"sha256", "size"}}} for every name in `names` and every os/arch lpc knows, so the computer running the test always finds
its own key. The files are small POSIX shell scripts (they print "<name> <version>" and exit 0), padded to `size`
bytes so a download takes several reads.
"""
import hashlib
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OSES = ("darwin", "linux", "windows")
ARCHES = ("arm64", "x64")
MODES = ("good", "tampered", "truncated", "cut", "slow", "slow_manifest", "404", "404_file", "resume")
CUT_AT = 40 * 1024


def make_blob(name, version, size):
    head = ("#!/bin/sh\n# fake %s from tests/fakes/fake_release_server.py\necho '%s %s'\nexit 0\n" % (name, name, version)).encode()
    pad = b"#" + b"x" * 78 + b"\n"
    body = head + pad * ((max(size, len(head)) - len(head)) // len(pad) + 1)
    return body[:max(size, len(head))]


class FakeRelease:
    def __init__(self, mode="good", version="9.9.9", names=("lpws", "m70"), size=300 * 1024, slow_s=3.0, cuts=1,
                 manifest_version=None):
        self.mode = mode
        self.version = version
        self.manifest_version = manifest_version      # None: the same as `version` (a lying manifest otherwise)
        self.names = tuple(names)
        self.size = size
        self.slow_s = slow_s
        self.cuts = cuts
        self.requests = []
        self._lock = threading.Lock()
        self._file_reqs = 0
        self._blobs = {n: make_blob(n, version, size) for n in self.names}
        self._srv = None
        self._thread = None
        self.url = None

    # ---- what the tests read
    def set_mode(self, mode, **kw):
        if mode not in MODES:
            raise ValueError("unknown mode %r" % mode)
        with self._lock:
            self.mode = mode
            self._file_reqs = 0
            for k, v in kw.items():
                setattr(self, k, v)

    def blob(self, name):
        return self._blobs[name]

    def sha256(self, name):
        return hashlib.sha256(self._blobs[name]).hexdigest()

    @property
    def manifest_url(self):
        return self.url + "/manifest.json"

    def manifest(self):
        files = {}
        for n in self.names:
            for o in OSES:
                for a in ARCHES:
                    k = "%s-%s-%s" % (n, o, a)
                    files[k] = {"url": "files/" + k, "sha256": self.sha256(n), "size": len(self._blobs[n])}
        return {"schema": 1, "version": self.manifest_version or self.version, "files": files}

    def file_requests(self):
        return [r for r in self.requests if r["path"].startswith("/files/")]

    # ---- server
    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                fake._handle(self)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    # ---- one request
    def _log(self, h, status, sent):
        with self._lock:
            self.requests.append({"method": h.command, "path": h.path.split("?", 1)[0], "range": h.headers.get("Range"),
                                  "status": status, "sent": sent, "t": time.time()})

    def _send(self, h, status, body, headers=()):
        h.send_response(status)
        for k, v in headers:
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(body)
        h.close_connection = True
        self._log(h, status, len(body))

    def _handle(self, h):
        path = h.path.split("?", 1)[0]
        with self._lock:
            mode = self.mode
            if path.startswith("/files/"):
                self._file_reqs += 1
                nth = self._file_reqs
        if mode == "404":
            return self._send(h, 404, b"Not Found")
        if path.endswith("/manifest.json"):
            if mode == "slow_manifest":
                time.sleep(self.slow_s)
            return self._send(h, 200, json.dumps(self.manifest()).encode(), [("Content-Type", "application/json")])
        if not path.startswith("/files/"):
            return self._send(h, 404, b"Not Found")
        key = path[len("/files/"):]
        name = key.split("-", 1)[0]
        if name not in self._blobs or key.count("-") != 2:
            return self._send(h, 404, b"Not Found")
        if mode == "404_file":
            return self._send(h, 404, b"Not Found")
        if mode == "resume":
            mode = "cut" if nth <= self.cuts else "good"
        if mode in ("slow", "slow_manifest"):
            time.sleep(self.slow_s)
            mode = "good"
        data = self._blobs[name]
        start = 0
        rng = h.headers.get("Range") or ""
        if rng.startswith("bytes=") and rng.endswith("-") and mode in ("good", "cut"):
            try:
                start = int(rng[6:-1])
            except ValueError:
                start = 0
            if start >= len(data):
                return self._send(h, 416, b"", [("Content-Range", "bytes */%d" % len(data))])
        part = data[start:]
        status = 206 if start else 200
        extra = [("Content-Type", "application/octet-stream"), ("Accept-Ranges", "bytes")]
        if start:
            extra.append(("Content-Range", "bytes %d-%d/%d" % (start, len(data) - 1, len(data))))
        if mode == "good":
            return self._send(h, status, part, extra)
        if mode == "tampered":
            bad = bytearray(data)
            bad[len(bad) // 2] ^= 0x01
            return self._send(h, 200, bytes(bad), extra)
        if mode == "truncated":
            return self._send(h, 200, data[:len(data) // 2], extra)
        if mode == "cut":
            h.send_response(status)
            for k, v in extra:
                h.send_header(k, v)
            h.send_header("Content-Length", str(len(part)))
            h.send_header("Connection", "close")
            h.end_headers()
            n = min(CUT_AT, len(part) - 1)
            h.wfile.write(part[:n])
            h.wfile.flush()
            try:
                h.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            h.close_connection = True
            self._log(h, status, n)
            return
        return self._send(h, 500, b"unknown mode")


def start_fake_release(mode="good", **kw):
    """A started FakeRelease (use it as a context manager: the server stops at the end)."""
    return FakeRelease(mode, **kw)
