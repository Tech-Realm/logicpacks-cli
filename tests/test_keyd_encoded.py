"""keyd scrubs the sealed key out of ENCODED responses too (e2e-swarm r1-packs-keyd-gzip-body-leaks-sealed-key).

An allowed host that compresses no matter what Accept-Encoding says (httpbin /gzip) and echoes the request headers used to
hand the real value to the child: scrub() only looked at the still-compressed bytes. keyd now decodes Content-Encoding
(gzip, x-gzip, deflate, zstd when this Python has it, stacked codings), scrubs, and passes the plain body on without the
Content-Encoding header. A coding it cannot decode (br without a brotli module, anything unknown, a transfer coding other
than chunked, a corrupt or oversized stream) is refused: nothing of that body reaches the child."""
import gzip
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT, Registry, User, free_port  # noqa: E402

sys.path.insert(0, ROOT)
from lp import keyd  # noqa: E402

VAL = "qa-" + "fake" + "-value-" + "7Hk2mQ9vB3nT"   # fake, built at runtime
PH = "lp_sealed_" + "a" * 20

try:
    from compression import zstd as _zstd   # Python 3.14+
except ImportError:
    _zstd = None


def zstd_compress(b):
    """zstd data; without a zstd module (Python < 3.14) the frame magic and junk, which keyd must refuse either way."""
    return _zstd.compress(b) if _zstd else b"(\xb5/\xfd" + b[::-1]


def raw_deflate(b):
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return c.compress(b) + c.flush()


def gzip_members(b):
    """The same data as two gzip members back to back (legal; gunzip reads both)."""
    return gzip.compress(b[:len(b) // 2]) + gzip.compress(b[len(b) // 2:])


class Compressing:
    """An upstream that echoes the request headers (like httpbin /gzip) and encodes the answer whatever Accept-Encoding says."""

    def __init__(self):
        outer = self
        self.seen = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                hd = dict(self.headers)
                outer.seen.append(hd)
                plain = json.dumps({"headers": hd, "gzipped": True}, indent=1).encode()
                path = self.path.split("?")[0]
                te = None
                if path == "/gzip":
                    ce, body = "gzip", gzip.compress(plain)
                elif path == "/xgzip":
                    ce, body = "x-gzip", gzip.compress(plain)
                elif path == "/gzip2":
                    ce, body = "gzip", gzip_members(plain)
                elif path == "/deflate":
                    ce, body = "deflate", zlib.compress(plain)
                elif path == "/rawdeflate":
                    ce, body = "deflate", raw_deflate(plain)
                elif path == "/stacked":   # deflate first, then gzip: "Content-Encoding: deflate, gzip"
                    ce, body = "deflate, gzip", gzip.compress(zlib.compress(plain))
                elif path == "/zstd":
                    ce, body = "zstd", zstd_compress(plain)
                elif path == "/br":   # not really brotli: keyd must refuse it either way (no decoder, or a corrupt stream)
                    ce, body = "br", gzip.compress(plain)
                elif path == "/weird":
                    ce, body = "x-lp-custom", plain[::-1]
                elif path == "/corrupt":
                    ce, body = "gzip", gzip.compress(plain)[:12] + b"\x00garbage" + plain
                elif path == "/plain-labelled-identity":
                    ce, body = "identity", plain
                elif path == "/chunked-gzip":   # gzip sent chunked in 7-byte pieces: the value is split across chunks
                    ce, body, te = "gzip", gzip.compress(plain, 1), "chunked"
                elif path == "/te-gzip":   # gzip as a TRANSFER coding: keyd cannot see inside, so it must refuse
                    ce, body, te = None, gzip.compress(plain), "gzip"
                else:
                    ce, body = None, plain
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if ce:
                    self.send_header("Content-Encoding", ce)
                if te == "chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for i in range(0, len(body), 7):
                        c = body[i:i + 7]
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(c), c))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    return
                if te == "gzip":
                    self.send_header("Transfer-Encoding", "gzip")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    self.close_connection = True
                    return
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        class S(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass   # keyd hangs up on refused bodies: a reset here is expected

        self.srv = S(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


# The child: sends the placeholder in a header, gets the response through keyd, and prints the body AND every decoding of
# it it can make (gunzip, inflate, raw inflate, zstd), the way an agent piping into gunzip would see it.
CHILD = r"""
import os, sys, json, gzip, zlib, urllib.request, urllib.error
k = os.environ.get("QA_TOKEN", "")
req = urllib.request.Request(sys.argv[1], headers={"X-Q": k, "Accept-Encoding": "gzip, deflate, br, zstd"})
try:
    r = urllib.request.urlopen(req, timeout=60)
    status, ce, b = r.status, r.headers.get("Content-Encoding"), r.read()
except urllib.error.HTTPError as e:
    status, ce, b = e.code, e.headers.get("Content-Encoding"), e.read()
views = [b]
for f in (gzip.decompress, zlib.decompress, lambda x: zlib.decompress(x, -15), lambda x: zlib.decompress(x, 47)):
    try:
        views.append(f(b))
    except Exception:
        pass
try:
    from compression import zstd
    views.append(zstd.decompress(b))
except Exception:
    pass
print(json.dumps({"status": status, "ce": ce, "env": k, "views": [v.decode("latin-1") for v in views]}))
"""


class BodyDecoderUnits(unittest.TestCase):
    PLAIN = (b'{"headers": {"X-Q": "' + VAL.encode() + b'"}}\n') * 40

    def roundtrip(self, ce, data, step=None):
        d = keyd.BodyDecoder(ce)
        if step:
            out = b"".join(d.feed(data[i:i + step]) for i in range(0, len(data), step)) + d.flush()
        else:
            out = d.feed(data) + d.flush()
        return out

    def test_codings_decode_whole_and_byte_by_byte(self):
        cases = [("gzip", gzip.compress(self.PLAIN)), ("x-gzip", gzip.compress(self.PLAIN)), ("GZip", gzip.compress(self.PLAIN)),
                 ("gzip", gzip_members(self.PLAIN)), ("deflate", zlib.compress(self.PLAIN)),
                 ("deflate", raw_deflate(self.PLAIN)), ("deflate, gzip", gzip.compress(zlib.compress(self.PLAIN))),
                 ("identity", self.PLAIN), ("", self.PLAIN), ("gzip, identity", gzip.compress(self.PLAIN))]
        if _zstd:
            cases.append(("zstd", zstd_compress(self.PLAIN)))
            cases.append(("zstd", zstd_compress(self.PLAIN[:100]) + zstd_compress(self.PLAIN[100:])))
        for ce, data in cases:
            for step in (None, 1, 5, 64):
                self.assertEqual(self.roundtrip(ce, data, step), self.PLAIN, (ce, step))

    def test_unknown_or_corrupt_is_refused(self):
        bad = [("x-lp-custom", self.PLAIN), ("gzip", b"\x1f\x8b\x08\x00garbage" + self.PLAIN), ("compress", self.PLAIN),
               ("deflate", b"not deflate at all" * 3), ("gzip", gzip.compress(self.PLAIN)[:-12])]   # last: truncated
        if not keyd.brotli_module():
            bad.append(("br", gzip.compress(self.PLAIN)))
        if not _zstd:
            bad.append(("zstd", b"(\xb5/\xfd" + self.PLAIN))
        for ce, data in bad:
            with self.assertRaises(keyd.Undecodable, msg=ce):
                self.roundtrip(ce, data)

    def test_bomb_is_refused(self):
        bomb = gzip.compress(b"\0" * (8 * 1024 * 1024))
        d = keyd.BodyDecoder("gzip", limit=1024 * 1024)
        with self.assertRaises(keyd.Undecodable):
            d.feed(bomb)
            d.flush()

    def test_stream_value_split_across_compressed_chunks(self):
        data = gzip.compress(self.PLAIN, 1)
        for step in (1, 3, 7, 50):
            chunks = [data[i:i + step] for i in range(0, len(data), step)]
            out = b"".join(keyd.decode_scrub_chunks(iter(chunks), "gzip", [(VAL, PH)]))
            self.assertNotIn(VAL.encode(), out)
            self.assertEqual(out, self.PLAIN.replace(VAL.encode(), PH.encode()))

    def test_stream_refuses_undecodable(self):
        with self.assertRaises(keyd.Undecodable):
            list(keyd.decode_scrub_chunks(iter([b"abc", VAL.encode()]), "x-lp-custom", [(VAL, PH)]))

    def test_transfer_coding_check(self):
        self.assertIsNone(keyd.bad_transfer_coding([("Transfer-Encoding", "chunked")]))
        self.assertIsNone(keyd.bad_transfer_coding([]))
        self.assertEqual(keyd.bad_transfer_coding([("Transfer-Encoding", "gzip, chunked")]), "gzip, chunked")


class EncodedResponsesThroughRun(unittest.TestCase):
    """End to end: lp run --keys QA_TOKEN, the child reads an echo of its own header from a compressing upstream."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-keyd-enc-")
        cls.up = Compressing()
        cls.u = User("enc", "http://127.0.0.1:%d" % free_port(), cls.base)   # no registry: nothing leaves the machine
        cls.u.lp("key", "add", "QA_TOKEN", "--hosts", "127.0.0.1", "--no-sync", input=VAL + "\n")
        cls.u.lp("keyd", "start")

    @classmethod
    def tearDownClass(cls):
        cls.u.stop()
        cls.up.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def fetch(self, path):
        p = self.u.lp("run", "--keys", "QA_TOKEN", "--", sys.executable, "-c", CHILD, self.up.url + path, check=False,
                      timeout=120)
        self.assertNotIn(VAL, p.stdout + p.stderr, path)   # THE leak check: no view of the body holds the value
        self.assertEqual(p.returncode, 0, p.stderr[-500:])
        out = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(out["env"].startswith("lp_sealed_"))
        self.assertEqual(self.up.seen[-1]["X-Q"], VAL)            # upstream got the real value
        self.assertEqual(self.up.seen[-1].get("Accept-Encoding"), "identity")
        return out

    def test_plain_still_scrubbed(self):
        out = self.fetch("/plain")
        self.assertEqual(out["status"], 200)
        self.assertIn('"X-Q": "%s"' % out["env"], out["views"][0])

    def test_decodable_codings_come_back_plain_and_scrubbed(self):
        paths = ["/gzip", "/xgzip", "/gzip2", "/deflate", "/rawdeflate", "/stacked", "/chunked-gzip", "/plain-labelled-identity"]
        if _zstd:
            paths.append("/zstd")
        for path in paths:
            out = self.fetch(path)
            self.assertEqual(out["status"], 200, path)
            self.assertIn(out["ce"], (None, "identity"), path)   # decoded: no Content-Encoding header any more
            body = json.loads(out["views"][0])
            self.assertEqual(body["headers"]["X-Q"], out["env"], path)

    def test_undecodable_codings_are_refused(self):
        paths = ["/weird", "/corrupt", "/te-gzip"]
        if not keyd.brotli_module():
            paths.append("/br")
        if not _zstd:
            paths.append("/zstd")
        for path in paths:
            out = self.fetch(path)
            self.assertEqual(out["status"], 502, path)
            self.assertIn("encoded_response", out["views"][0], path)


class EncodedResponsesThroughRelay(unittest.TestCase):
    """The teammate path: bob uses alice's shared key; alice's keyd (relay) must decode + scrub, or refuse."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-keyd-enc-relay-")
        cls.reg = Registry()
        cls.up = Compressing()
        cls.alice = User("alice", cls.reg.url, cls.base)
        cls.bob = User("bob", cls.reg.url, cls.base)
        cls.alice.lp("login", "--handle", "lpqa_enc_a")
        cls.bob.lp("login", "--handle", "lpqa_enc_b")
        cls.alice.lp("key", "add", "QA_TOKEN", "--hosts", "127.0.0.1", input=VAL + "\n")
        cls.alice.lp("keyd", "start")
        cls.bob.lp("keyd", "start")
        with open(os.path.join(cls.alice.home, "keyd.json")) as f:
            cls.relay = "http://127.0.0.1:%d" % json.load(f)["relay_port"]
        cls.alice.lp("host", "up", "--url", cls.relay)
        cls.alice.lp("share", "QA_TOKEN", "@lpqa_enc_b", "--ttl", "1h")
        assert len(cls.bob.accept_invites()) == 1

    @classmethod
    def tearDownClass(cls):
        cls.alice.stop()
        cls.bob.stop()
        cls.up.close()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def fetch(self, path):
        p = self.bob.lp("run", "--keys", "QA_TOKEN", "--", sys.executable, "-c", CHILD, self.up.url + path, check=False,
                        timeout=120)
        self.assertNotIn(VAL, p.stdout + p.stderr, path)
        self.assertNotIn(VAL.encode(), self.bob.files_text())
        return p

    def test_stream_relay_decodes_or_refuses(self):
        for path in ("/gzip", "/chunked-gzip", "/stacked", "/deflate"):
            p = self.fetch(path)
            self.assertEqual(p.returncode, 0, p.stderr[-500:])
            out = json.loads(p.stdout.strip().splitlines()[-1])
            self.assertEqual(out["status"], 200, path)
            self.assertIn(out["ce"], (None, "identity"), path)
            self.assertEqual(self.up.seen[-1]["X-Q"], VAL)
            self.assertTrue(json.loads(out["views"][0])["headers"]["X-Q"].startswith("lp_sealed_"), path)
        for path in ("/weird", "/te-gzip"):   # refused before any of the body is read
            p = self.fetch(path)
            out = json.loads(p.stdout.strip().splitlines()[-1])
            self.assertEqual(out["status"], 502, path)
            self.assertIn("encoded_response", out["views"][0], path)
        p = self.fetch("/corrupt")   # corrupt mid-stream: the stream is cut (the child gets an error, never the rest)
        self.assertTrue(p.returncode != 0 or '"status": 502' in p.stdout, p.stdout[-300:] + p.stderr[-300:])


if __name__ == "__main__":
    unittest.main()
