"""lp/mediaprov/ideogram.py against a stdlib fake Ideogram server (real urllib, real sockets, no network)."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if "pytest" in sys.modules:   # run by pytest itself
    import pytest
else:                         # python -m unittest (CI, x86 suite) has no pytest: tests/pytest_compat.py runs these
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import pytest_compat as pytest

from lp.mediaprov import ideogram as ig

KEY = "ideo-sk-TESTKEY-0123456789abcdef"  # gitleaks:allow (fake test key); lp-scan: allow
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _parse_multipart(ctype, body):
    b = ctype.split("boundary=", 1)[1].encode()
    out = {}
    for part in body.split(b"--" + b)[1:]:
        if part.startswith(b"--"):
            break
        head, _, val = part.lstrip(b"\r\n").partition(b"\r\n\r\n")
        val = val[:-2] if val.endswith(b"\r\n") else val
        name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        if b"filename=" in head:
            out.setdefault(name, []).append(val)
        else:
            out[name] = val.decode()
    return out


class Fake:
    """Scripted answers per path; records every request."""

    def __init__(self):
        self.seen = []
        self.answers = {}  # path -> list of (status, headers, body); last one repeats

    def answer(self, path, status, body, headers=None):
        self.answers.setdefault(path, []).append((status, headers or {}, body))


@pytest.fixture
def fake(monkeypatch):
    f = Fake()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            path = self.path.split("?")[0]
            f.seen.append({"method": self.command, "path": path, "headers": dict(self.headers.items()), "body": body})
            q = f.answers.get(path) or [(404, {}, b'{"detail":"no such path"}')]
            status, hdrs, out = q.pop(0) if len(q) > 1 else q[0]
            if callable(out):
                out = out(srv)
            if isinstance(out, (dict, list)):
                out = json.dumps(out).encode()
            self.send_response(status)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_POST = _do

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    f.base = "http://127.0.0.1:%d" % srv.server_address[1]
    monkeypatch.setenv("LP_MEDIAPROV_IDEOGRAM_BASE", f.base)
    yield f
    srv.shutdown()
    srv.server_close()


def _ok(base, n=1, safe=True):
    return {"created": "2026-12-31T00:00:00Z",
            "data": [{"url": base + "/ephemeral/img%d.png?sig=abc" % i, "is_image_safe": safe, "seed": 7 + i,
                      "resolution": "1312x736", "style_type": "GENERAL", "prompt": "a sign"} for i in range(n)]}


GEN = "/v1/ideogram-v3/generate"


def test_contract_shape():
    assert set(ig.PROVIDER) == {"id", "label", "keys", "base"}
    assert ig.PROVIDER["id"] == "ideogram" and "IDEOGRAM_API_KEY" in ig.PROVIDER["keys"]
    for m in ig.MODELS:
        assert m["id"] == "own:ideogram/" + m["model"]
        assert {"id", "provider", "api", "model", "kind", "label", "note", "ratios", "images"} <= set(m)
        assert m["provider"] == "ideogram" and m["kind"] == "image" and "16:9" in m["ratios"]
    assert ig.find_model("own:ideogram/v3")["speed"] == "DEFAULT"
    assert ig.find_model("v3-turbo")["speed"] == "TURBO"
    assert ig.find_model("nope") is None
    e = ig.ProviderError("weird", "x")
    assert e.code == "provider"


def test_success_url_and_request_shape(fake):
    fake.answer(GEN, 200, lambda s: _ok(fake.base))
    r = ig.generate("own:ideogram/v3-turbo", "a neon sign that says LPC", {"ratio": "16:9", "style": "design", "seed": 5},
                    KEY, sleep=lambda s: None)
    assert r["files"] == [{"url": fake.base + "/ephemeral/img0.png?sig=abc", "mime": "image/png"}]
    assert r["job"]["model"] == "own:ideogram/v3-turbo" and r["job"]["speed"] == "TURBO"
    assert r["job"]["items"][0]["seed"] == 7
    req = fake.seen[0]
    assert req["method"] == "POST" and req["path"] == GEN
    assert req["headers"]["Api-Key"] == KEY
    form = _parse_multipart(req["headers"]["Content-Type"], req["body"])
    assert form["prompt"] == "a neon sign that says LPC"
    assert form["rendering_speed"] == "TURBO"
    assert form["aspect_ratio"] == "16x9"
    assert form["style_type"] == "DESIGN"
    assert form["magic_prompt"] == "OFF"  # off by default
    assert form["seed"] == "5" and form["num_images"] == "1"
    assert KEY not in json.dumps(r["job"])


def test_speed_override_magic_on_and_refs(fake, tmp_path):
    fake.answer(GEN, 200, lambda s: _ok(fake.base, n=2))
    p = tmp_path / "ref.png"
    p.write_bytes(PNG)
    r = ig.generate("v3", "poster", {"speed": "quality", "magic_prompt": True, "n": 2, "images": [str(p), b"\xff\xd8\xff\xe0jpg"]},
                    KEY)
    assert len(r["files"]) == 2
    form = _parse_multipart(fake.seen[0]["headers"]["Content-Type"], fake.seen[0]["body"])
    assert form["rendering_speed"] == "QUALITY" and form["magic_prompt"] == "ON" and form["num_images"] == "2"
    assert form["style_reference_images"] == [PNG, b"\xff\xd8\xff\xe0jpg"]
    assert b'filename="ref2.jpg"' in fake.seen[0]["body"]


def test_download_fetches_bytes_inside_the_call(fake):
    fake.answer(GEN, 200, lambda s: _ok(fake.base))
    fake.answer("/ephemeral/img0.png", 200, PNG, {"Content-Type": "image/png"})
    r = ig.generate("v3", "a cat", {"download": True}, KEY)
    assert r["files"][0]["bytes"] == PNG and r["files"][0]["mime"] == "image/png"
    get = [s for s in fake.seen if s["method"] == "GET"][0]
    assert "Api-Key" not in get["headers"]  # signed URL: the key is not sent to the file host


def test_expired_url(fake):
    fake.answer(GEN, 200, lambda s: _ok(fake.base))
    fake.answer("/ephemeral/img0.png", 403, b"<Error><Code>AccessDenied</Code><Message>Request has expired</Message></Error>")
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "a cat", {"download": True}, KEY)
    assert ei.value.code == "provider" and ei.value.expired and "expired" in str(ei.value)
    # the helper alone, on a link that is gone
    with pytest.raises(ig.ProviderError) as ei2:
        ig.fetch(fake.base + "/ephemeral/gone.png")
    assert ei2.value.expired and ei2.value.status == 404


@pytest.mark.parametrize("status,body,code", [
    (401, {"detail": "Unauthorized: bad Api-Key " + KEY}, "auth"),
    (402, {"detail": "Insufficient credits"}, "quota"),
    (422, {"detail": "Prompt failed the safety check"}, "refused"),
    (422, {"detail": [{"loc": ["aspect_ratio"], "msg": "invalid"}]}, "bad_input"),
    (429, {"detail": "Too many requests"}, "quota"),
    (500, b"boom", "provider"),
    (504, b"", "timeout"),
])
def test_status_mapping(fake, status, body, code):
    fake.answer(GEN, status, body)
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {"retries": 0}, KEY, sleep=lambda s: None)
    assert ei.value.code == code and ei.value.status == status
    assert KEY not in str(ei.value) and KEY not in repr(ei.value)


def test_429_retries_with_retry_after(fake):
    fake.answer(GEN, 429, {"detail": "slow down"}, {"Retry-After": "3"})
    fake.answer(GEN, 200, lambda s: _ok(fake.base))
    waits = []
    r = ig.generate("v3", "x", {}, KEY, sleep=waits.append)
    assert waits == [3.0] and r["job"]["attempts"] == 2 and len(fake.seen) == 2


def test_unsafe_images_are_refused(fake):
    fake.answer(GEN, 200, lambda s: _ok(fake.base, safe=False))
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {}, KEY)
    assert ei.value.code == "refused"


def test_bad_input_before_any_call(fake):
    for model, prompt, opts, key, code in [
        ("v9", "x", {}, KEY, "bad_input"),
        ("v3", "  ", {}, KEY, "bad_input"),
        ("v3", "x", {"ratio": "7:5"}, KEY, "bad_input"),
        ("v3", "x", {"speed": "warp"}, KEY, "bad_input"),
        ("v3", "x", {"n": 9}, KEY, "bad_input"),
        ("v3", "x", {"images": [PNG] * 4}, KEY, "bad_input"),
        ("v3", "x", {}, "", "auth"),
    ]:
        with pytest.raises(ig.ProviderError) as ei:
            ig.generate(model, prompt, opts, key)
        assert ei.value.code == code, (model, opts)
    assert fake.seen == []


def test_unreachable_and_timeout_injected():
    def down(method, url, headers, body):
        raise OSError("connection refused to host with " + headers.get("Api-Key", ""))

    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {}, KEY, http=down)
    assert ei.value.code == "provider" and KEY not in str(ei.value) and "[redacted]" in str(ei.value)

    def slow(method, url, headers, body):
        raise TimeoutError("timed out")

    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {}, KEY, http=slow)
    assert ei.value.code == "timeout"


def test_injected_http_and_default_base(monkeypatch):
    monkeypatch.delenv("LP_MEDIAPROV_IDEOGRAM_BASE", raising=False)
    calls = []

    def http(method, url, headers, body):
        calls.append(url)
        return 200, {}, json.dumps(_ok("https://ideogram.ai/api/images")).encode()

    r = ig.generate("own:ideogram/v3", "x", None, KEY, http=http)
    assert calls == ["https://api.ideogram.ai/v1/ideogram-v3/generate"]
    assert r["files"][0]["url"].startswith("https://ideogram.ai/")


def test_real_timeout_against_slow_server(monkeypatch):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)  # accepts the connection, never answers
    try:
        monkeypatch.setenv("LP_MEDIAPROV_IDEOGRAM_BASE", "http://127.0.0.1:%d" % s.getsockname()[1])
        with pytest.raises(ig.ProviderError) as ei:
            ig.generate("v3", "x", {"retries": 0}, KEY, timeout=0.5)
        assert ei.value.code == "timeout"
    finally:
        s.close()


def test_end_to_end_subprocess_no_key_in_output(fake, tmp_path):
    """A fresh interpreter runs generate(download) against the fake server; nothing it prints holds the key."""
    fake.answer(GEN, 200, lambda s: _ok(fake.base))
    fake.answer("/ephemeral/img0.png", 200, PNG, {"Content-Type": "image/png"})
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = (
        "import json,os,sys\n"
        "from lp.mediaprov import ideogram as ig\n"
        "k=os.environ['IDEOGRAM_API_KEY']\n"
        "r=ig.generate('own:ideogram/v3-turbo','a red cube',{'download':True,'ratio':'1:1'},k)\n"
        "open(sys.argv[1],'wb').write(r['files'][0]['bytes'])\n"
        "print(json.dumps({'mime':r['files'][0]['mime'],'job':r['job']}))\n"
        "try:\n"
        "    ig.generate('v3','x',{'retries':0},k,http=lambda m,u,h,b:(401,{},json.dumps({'detail':'bad key '+k}).encode()))\n"
        "except ig.ProviderError as e:\n"
        "    print('ERR', e.code, e)\n"
    )
    out = tmp_path / "out.png"
    env = dict(os.environ, IDEOGRAM_API_KEY=KEY, LP_MEDIAPROV_IDEOGRAM_BASE=fake.base, PYTHONPATH=root)
    p = subprocess.run([sys.executable, "-c", code, str(out)], env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert out.read_bytes() == PNG
    lines = p.stdout.strip().splitlines()
    assert json.loads(lines[0])["mime"] == "image/png"
    assert lines[1].startswith("ERR auth")
    assert KEY not in p.stdout and KEY not in p.stderr


# ---- review fixes: secrets, broken answers, bad options -------------------------------------------------

def _never(method, url, headers, body):
    raise AssertionError("no call expected")


@pytest.mark.parametrize("bad", [
    "ideo-sk-SECRET\nKEYabcdef0123",
    "ideo-sk-SECRET\rKEYabcdef0123",
    "ideo-sk-SECRET KEYabcdef0123",
    "ideo-sk-SECRET\u2013KEYabcdef0123",
    "ideo-sk-SECRET\x00KEYabcdef0123",
    "abc",
    b"\xffideo-sk-0123456789",
    12345678,
])
def test_bad_keys_refused_before_any_call_without_echo(bad):
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {}, bad, http=_never)
    assert ei.value.code == "auth"
    text = str(ei.value) + repr(ei.value)
    assert "SECRET" not in text and "KEYabcdef" not in text and "0123456789" not in text


def test_bad_key_through_real_urllib_never_leaks(monkeypatch, fake):
    # even if a key got past the check, http.client's ValueError is caught and redacted
    monkeypatch.setattr(ig, "_check_key", lambda k: k)
    leaky = "ideo-sk-SECRET\nKEYabcdef0123"
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {"retries": 0}, leaky)
    assert ei.value.code == "provider" and "SECRET" not in str(ei.value) and "KEYabcdef" not in str(ei.value)
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {"retries": 0}, "ideo-sk-SECRET\u2013KEY0123")
    assert ei.value.code == "provider" and "SECRET" not in str(ei.value)


@pytest.mark.parametrize("exc", [
    lambda: __import__("http.client").client.IncompleteRead(b"partial", 100),
    lambda: __import__("http.client").client.BadStatusLine("garbage " + KEY),
    lambda: __import__("http.client").client.RemoteDisconnected("gone"),
    lambda: ValueError("Invalid header value b'" + KEY + "'"),
    lambda: UnicodeEncodeError("latin-1", KEY, 0, 1, "bad"),
])
def test_broken_transport_maps_to_provider(exc):
    def http(method, url, headers, body):
        raise exc()

    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {"retries": 0}, KEY, http=http)
    assert ei.value.code == "provider" and KEY not in str(ei.value)
    with pytest.raises(ig.ProviderError) as ei:
        ig.fetch("https://ideogram.ai/x.png", http=http, key=KEY)
    assert ei.value.code == "provider" and KEY not in str(ei.value)


def test_incomplete_read_from_real_server(monkeypatch):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)

    def serve():
        c, _ = s.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\nContent-Type: application/json\r\n\r\n{\"data\":")
        c.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("LP_MEDIAPROV_IDEOGRAM_BASE", "http://127.0.0.1:%d" % s.getsockname()[1])
        with pytest.raises(ig.ProviderError) as ei:
            ig.generate("v3", "x", {"retries": 0}, KEY, timeout=5)
        assert ei.value.code == "provider"
    finally:
        t.join(2)
        s.close()


@pytest.mark.parametrize("opts,timeout", [
    ({"retries": "x"}, 600), ({"retries": -1}, 600), ({"retries": 1.5}, 600), ({"retries": True}, 600),
    ({}, "abc"), ({}, None), ({}, 0), ({}, -5), ({}, float("nan")),
    ({"n": 0}, 600), ({"n": False}, 600), ({"n": True}, 600), ({"n": "x"}, 600),
    ({"style": True}, 600), ({"speed": False}, 600),
])
def test_bad_options_are_bad_input(opts, timeout):
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", opts, KEY, http=_never, timeout=timeout)
    assert ei.value.code == "bad_input", (opts, timeout)


def test_unset_cli_flags_as_none_use_defaults():
    calls = []

    def http(method, url, headers, body):
        calls.append(body)
        return 200, {}, json.dumps(_ok("https://ideogram.ai/api/images")).encode()

    opts = {k: None for k in ("retries", "n", "num_images", "style", "speed", "magic_prompt", "ratio", "seed",
                              "negative", "images", "download")}
    r = ig.generate("v3", "x", opts, KEY, http=http)
    assert len(r["files"]) == 1 and len(calls) == 1
    assert b'name="num_images"\r\n\r\n1\r\n' in calls[0] and b"magic_prompt\"\r\n\r\nOFF" in calls[0]


@pytest.mark.parametrize("payload", [
    {"data": [{"url": 5}]}, {"data": [{"url": ["a"]}]}, {"data": [{"url": "ftp://x/y.png"}]},
])
def test_malformed_200_is_provider(payload):
    def http(method, url, headers, body):
        return 200, {}, json.dumps(payload).encode()

    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {}, KEY, http=http)
    assert ei.value.code == "provider"


@pytest.mark.parametrize("b", ["ftp//bad", "localhost:8080", "ftp://x", "http://"])
def test_bad_base_is_clear(monkeypatch, b):
    monkeypatch.setenv("LP_MEDIAPROV_IDEOGRAM_BASE", b)
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {}, KEY, http=_never)
    assert ei.value.code == "bad_input" and "LP_MEDIAPROV_IDEOGRAM_BASE" in str(ei.value)


@pytest.mark.parametrize("detail,code", [
    ("Invalid content type for style_reference_images", "bad_input"),
    ("Value violates policy for aspect ratio format", "bad_input"),
    ("Prompt flagged by moderation", "refused"),
    ("NSFW content detected", "refused"),
])
def test_422_refusal_words(fake, detail, code):
    fake.answer(GEN, 422, {"detail": detail})
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {"retries": 0}, KEY)
    assert ei.value.code == code


def test_redact_short_and_padded_keys():
    assert ig._redact("x abc y", "abc") == "x [redacted] y"
    assert ig._redact("x ideo-sk-0123456789 y", "  ideo-sk-0123456789\n") == "x [redacted] y"


def test_api_redirect_not_followed_key_not_resent(fake):
    other = Fake()
    fake.answer(GEN, 302, b"", {"Location": fake.base + "/elsewhere"})
    fake.answer("/elsewhere", 200, lambda s: _ok(fake.base))
    with pytest.raises(ig.ProviderError) as ei:
        ig.generate("v3", "x", {"retries": 0}, KEY)
    assert ei.value.code == "provider" and ei.value.status == 302
    assert [r["path"] for r in fake.seen] == [GEN]
    assert other.seen == []


def test_fetch_still_follows_redirects(fake):
    fake.answer("/ephemeral/a.png", 302, b"", {"Location": fake.base + "/ephemeral/b.png"})
    fake.answer("/ephemeral/b.png", 200, PNG, {"Content-Type": "image/png"})
    got = ig.fetch(fake.base + "/ephemeral/a.png")
    assert got["bytes"] == PNG and got["mime"] == "image/png"


load_tests = pytest.load_tests(__name__) if pytest.__name__ == "pytest_compat" else None
