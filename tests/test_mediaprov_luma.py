"""lp/mediaprov/luma.py against a stateful fake Luma (in-process transport and a real local HTTP server). No network, no key."""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if "pytest" in sys.modules:   # run by pytest itself
    import pytest
else:                         # python -m unittest (CI, x86 suite) has no pytest: tests/pytest_compat.py runs these
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import pytest_compat as pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from lp.mediaprov import luma  # noqa: E402

KEY = "luma-test-0123456789abcdefSECRET"  # gitleaks:allow (fake test key)


class FakeLuma:
    """Luma Dream Machine as a state machine: each generation walks `states` one step per GET."""

    def __init__(self, states=("queued", "dreaming", "dreaming", "completed"), create_status=201, create_body=None,
                 failure_reason=None, poll_errors=(), asset_ext="mp4", echo_auth=False, no_assets=False):
        self.states = list(states)
        self.create_status = create_status
        self.create_body = create_body
        self.failure_reason = failure_reason
        self.poll_errors = list(poll_errors)     # statuses answered on the first GETs before the real state
        self.asset_ext = asset_ext
        self.echo_auth = echo_auth
        self.no_assets = no_assets
        self.calls = []
        self.gens = {}
        self.lock = threading.Lock()

    def handle(self, method, path, headers, body):
        with self.lock:
            self.calls.append((method, path, dict(headers), body))
            auth = headers.get("Authorization") or headers.get("authorization") or ""
            if auth != "Bearer " + KEY:
                return 401, {"detail": "Invalid API key " + auth}
            if method == "POST" and path in ("/generations", "/generations/image"):
                if self.create_status not in (200, 201):
                    b = dict(self.create_body or {"detail": "nope"})
                    if self.echo_auth:
                        b["detail"] = "%s (you sent %s)" % (b.get("detail", ""), auth)
                    return self.create_status, b
                req = json.loads(body.decode("utf-8"))
                gid = "gen-%d" % (len(self.gens) + 1)
                g_is_img = path.endswith("/image")
                self.gens[gid] = {"req": req, "i": 0, "image": g_is_img}
                out = {"id": gid, "state": self.states[0], "assets": None, "failure_reason": None}
                if self.states[0] == "completed":
                    ext = "jpg" if g_is_img else self.asset_ext
                    out["assets"] = {"image" if g_is_img else "video": "https://cdn.example.test/%s.%s" % (gid, ext)}
                return 201, out
            if method == "GET" and path.startswith("/generations/"):
                gid = path.rsplit("/", 1)[1]
                g = self.gens.get(gid)
                if not g:
                    return 404, {"detail": "Generation not found"}
                if self.poll_errors:
                    st = self.poll_errors.pop(0)
                    return st, {"detail": "busy"}
                g["i"] = min(g["i"] + 1, len(self.states) - 1)
                state = self.states[g["i"]]
                out = {"id": gid, "state": state, "assets": None, "failure_reason": None}
                if state == "completed" and not self.no_assets:
                    if g["image"]:
                        out["assets"] = {"image": "https://cdn.example.test/%s.jpg" % gid}
                    else:
                        out["assets"] = {"video": "https://cdn.example.test/%s.%s" % (gid, self.asset_ext)}
                if state == "failed":
                    out["failure_reason"] = self.failure_reason
                return 200, out
            return 404, {"detail": "no route"}

    def http(self, method, url, headers, body, timeout):
        path = url.split("/dream-machine/v1", 1)[1] if "/dream-machine/v1" in url else "/" + url.split("/", 3)[3]
        status, data = self.handle(method, path, headers, body)
        return status, json.dumps(data).encode("utf-8")

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


class Sleeps:
    def __init__(self):
        self.calls = []

    def __call__(self, s):
        self.calls.append(s)


@pytest.fixture(autouse=True)
def _no_base(monkeypatch):
    monkeypatch.delenv(luma.BASE_ENV, raising=False)


def _no_http(*a, **k):
    raise AssertionError("no HTTP call expected")


# ---- contract ----

def test_models_contract():
    ids = [m["id"] for m in luma.MODELS]
    assert ids == ["own:luma/ray-2", "own:luma/ray-flash-2", "own:luma/photon-1", "own:luma/photon-flash-1"]
    assert luma.PROVIDER == "luma"
    assert set(luma.CODES) == {"auth", "quota", "refused", "bad_input", "timeout", "provider"}
    for m in luma.MODELS:
        assert m["provider"] == "luma" and m["id"] == "own:luma/" + m["model"]
        assert m["kind"] in ("video", "image")
        assert m["default_aspect_ratio"] in m["aspect_ratios"]
        if m["kind"] == "video":
            assert m["durations"] == ["5s", "9s"] and "720p" in m["resolutions"] and "4k" in m["resolutions"]
            assert m["image_to_video"] and m["loop"]
    assert luma.model_info("ray-2") is luma.model_info("own:luma/ray-2")
    assert luma.model_info("own:runway/gen4") is None


# ---- happy paths ----

def test_text_to_video_queued_dreaming_completed():
    fake, sl = FakeLuma(), Sleeps()
    out = luma.generate("own:luma/ray-2", "a red fox in snow", {"aspect_ratio": "9:16", "duration": 9, "resolution": "1080P",
                                                               "loop": True, "poll_interval": 2}, KEY, http=fake.http, sleep=sl)
    assert out["files"] == [{"url": "https://cdn.example.test/gen-1.mp4", "mime": "video/mp4"}]
    assert out["job"] == "gen-1" and out["provider"] == "luma" and out["model"] == "own:luma/ray-2" and out["kind"] == "video"
    (method, path, headers, body), = fake.posts()
    assert path == "/generations" and headers["Authorization"] == "Bearer " + KEY
    assert json.loads(body) == {"prompt": "a red fox in snow", "model": "ray-2", "aspect_ratio": "9:16", "duration": "9s",
                                "resolution": "1080p", "loop": True}
    gets = [c for c in fake.calls if c[0] == "GET"]
    assert [c[1] for c in gets] == ["/generations/gen-1"] * 3          # dreaming, dreaming, completed
    assert len(sl.calls) == 3 and sl.calls[0] == 2


def test_defaults_and_image_to_video_keyframes():
    fake = FakeLuma(states=("queued", "completed"))
    out = luma.generate("ray-flash-2", "the camera pushes in", {"image_url": "https://img.example.test/a.png",
                                            "end_image_url": "https://img.example.test/b.png"}, KEY, http=fake.http, sleep=Sleeps())
    assert out["model"] == "own:luma/ray-flash-2"
    body = json.loads(fake.posts()[0][3])
    assert body["model"] == "ray-flash-2" and body["duration"] == "5s" and body["resolution"] == "720p"
    assert body["aspect_ratio"] == "16:9" and "loop" not in body
    assert body["keyframes"] == {"frame0": {"type": "image", "url": "https://img.example.test/a.png"},
                                 "frame1": {"type": "image", "url": "https://img.example.test/b.png"}}


def test_photon_image():
    fake = FakeLuma(states=("queued", "dreaming", "completed"))
    out = luma.generate("own:luma/photon-1", "a teapot, studio light", {"aspect_ratio": "1:1",
                                                                       "image_url": "https://img.example.test/ref.jpg"},
                        KEY, http=fake.http, sleep=Sleeps())
    assert out["files"] == [{"url": "https://cdn.example.test/gen-1.jpg", "mime": "image/jpeg"}]
    assert out["kind"] == "image"
    method, path, _, body = fake.posts()[0]
    body = json.loads(body)
    assert path == "/generations/image" and body["model"] == "photon-1" and body["aspect_ratio"] == "1:1"
    assert body["image_ref"][0]["url"] == "https://img.example.test/ref.jpg"
    assert "duration" not in body and "resolution" not in body


def test_completed_right_away_needs_no_poll():
    fake = FakeLuma(states=("completed",))       # the create answer already says completed (cached generation)
    sl = Sleeps()
    out = luma.generate("ray-2", "x", {}, KEY, http=fake.http, sleep=sl)
    assert out["job"] == "gen-1" and sl.calls == []


# ---- failures ----

def test_failed_generation_gives_reason_in_plain_words():
    fake = FakeLuma(states=("queued", "dreaming", "failed"), failure_reason="Internal render error, try again.")
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "a city", {}, KEY, http=fake.http, sleep=Sleeps())
    e = ei.value
    assert e.code == "provider" and e.job == "gen-1"
    assert "Luma could not make this video: Internal render error, try again" in e.message and "gen-1" in e.message


def test_failed_by_moderation_is_refused():
    fake = FakeLuma(states=("queued", "failed"), failure_reason="Prompt blocked by content moderation")
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("photon-flash-1", "bad", {}, KEY, http=fake.http, sleep=Sleeps())
    assert ei.value.code == "refused" and "content moderation" in str(ei.value) and "image" in str(ei.value)


def test_failed_without_reason():
    fake = FakeLuma(states=("queued", "failed"), failure_reason=None)
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=fake.http, sleep=Sleeps())
    assert ei.value.code == "provider" and "no reason" in str(ei.value)


@pytest.mark.parametrize("status,code", [(401, "auth"), (403, "auth"), (429, "quota"), (402, "quota"), (400, "bad_input"),
                                         (422, "bad_input"), (500, "provider"), (503, "provider")])
def test_create_status_codes(status, code):
    fake = FakeLuma(create_status=status, create_body={"detail": "server says no"})
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=fake.http, sleep=Sleeps())
    assert ei.value.code == code and ei.value.status == status and "server says no" in str(ei.value)


def test_wrong_key_is_auth_and_redacted():
    fake = FakeLuma()  # answers 401 and echoes what it got (the fake checks the key itself)
    bad = "luma-wrong-key-abcdef1234567890"
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, bad, http=fake.http, sleep=Sleeps())
    assert ei.value.code == "auth" and ei.value.status == 401
    assert bad not in str(ei.value) and bad not in json.dumps(ei.value.to_dict()) and "[redacted]" in str(ei.value)


def test_422_moderation_detail_is_refused():
    fake = FakeLuma(create_status=422, create_body={"detail": [{"loc": ["body", "prompt"], "msg": "prompt violates safety policy"}]})
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=fake.http, sleep=Sleeps())
    assert ei.value.code == "refused" and "prompt: prompt violates safety policy" in str(ei.value)


def test_key_redacted_when_server_echoes_it():
    fake = FakeLuma(create_status=400, create_body={"detail": "bad aspect"}, echo_auth=True)
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=fake.http, sleep=Sleeps())
    text = str(ei.value) + repr(ei.value.args) + json.dumps(ei.value.to_dict())
    assert KEY not in text and "SECRET" not in text and "Bearer [redacted]" in str(ei.value)


def test_redact_helper():
    assert luma._redact("x %s y" % KEY, KEY) == "x [redacted] y"
    assert luma._redact("Authorization: Bearer abc.def", None) == "Authorization: Bearer [redacted]"
    assert "luma-" not in luma._redact("key luma-AAAAAAAAAAAAAAAA leaked", None)


def test_timeout_via_injected_sleep():
    fake, sl = FakeLuma(states=("queued", "dreaming")), Sleeps()
    t = time.monotonic()
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {"poll_interval": 3}, KEY, http=fake.http, sleep=sl, timeout=30)
    assert time.monotonic() - t < 2
    e = ei.value
    assert e.code == "timeout" and e.job == "gen-1" and "still dreaming" in e.message
    assert 30 <= sum(sl.calls) < 31 and max(sl.calls) <= luma._MAX_POLL_INTERVAL


def test_transient_poll_errors_recover():
    fake, sl = FakeLuma(states=("queued", "completed"), poll_errors=[502, 429]), Sleeps()
    out = luma.generate("ray-2", "x", {"poll_interval": 1}, KEY, http=fake.http, sleep=sl)
    assert out["job"] == "gen-1"
    assert sl.calls == [1, 2, 4]                 # backs off on the 502 and the 429, then gets completed


def test_poll_429_forever_is_quota():
    fake = FakeLuma(states=("queued", "completed"), poll_errors=[429] * 20)
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {"poll_interval": 1}, KEY, http=fake.http, sleep=Sleeps())
    assert ei.value.code == "quota" and ei.value.job == "gen-1"


def test_poll_401_is_auth():
    fake = FakeLuma(states=("queued", "completed"), poll_errors=[401])
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=fake.http, sleep=Sleeps())
    assert ei.value.code == "auth" and ei.value.job == "gen-1"


def test_network_error_is_provider_and_redacted():
    def http(method, url, headers, body, timeout):
        raise OSError("connection refused, header was " + headers["Authorization"])
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=http, sleep=Sleeps())
    assert ei.value.code == "provider" and "could not reach Luma" in str(ei.value) and KEY not in str(ei.value)


def test_completed_without_asset_is_provider():
    fake = FakeLuma(states=("queued", "completed"), no_assets=True)
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=fake.http, sleep=Sleeps())
    assert ei.value.code == "provider" and "no video URL" in str(ei.value)


def test_create_without_id_is_provider():
    def http(method, url, headers, body, timeout):
        return 201, b'{"state":"queued"}'
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=http, sleep=Sleeps())
    assert ei.value.code == "provider"


# ---- checks before any network call ----

@pytest.mark.parametrize("model,prompt,opts,code,words", [
    ("own:luma/ray-9", "x", {}, "bad_input", "unknown Luma model"),
    ("ray-2", "  ", {}, "bad_input", "a prompt is needed"),
    ("photon-1", "", {"image_url": "https://a.test/x.png"}, "bad_input", "a prompt is needed"),
    ("ray-2", "", {"image_url": "https://a.test/x.png"}, "bad_input", "a prompt is needed"),
    ("ray-2", "x", {"loop": "maybe"}, "bad_input", "loop must be true or false"),
    ("ray-2", "x", {"duration": "7s"}, "bad_input", "5s or 9s"),
    ("ray-2", "x", {"resolution": "8k"}, "bad_input", "resolutions"),
    ("ray-2", "x", {"aspect_ratio": "2:1"}, "bad_input", "aspect ratios"),
    ("ray-2", "x", {"image_url": "file:///etc/passwd"}, "bad_input", "public http(s) URL"),
    ("ray-2", "x", {"poll_interval": "soon"}, "bad_input", "poll_interval"),
])
def test_bad_input_before_network(model, prompt, opts, code, words):
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate(model, prompt, opts, KEY, http=_no_http, sleep=Sleeps())
    assert ei.value.code == code and words in str(ei.value)


@pytest.mark.parametrize("key", [None, "", "   "])
def test_no_key_is_auth(key):
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, key, http=_no_http, sleep=Sleeps())
    assert ei.value.code == "auth" and "LUMAAI_API_KEY" in str(ei.value)


def test_base_env_rules(monkeypatch):
    assert luma.base_url() == luma.DEFAULT_BASE
    monkeypatch.setenv(luma.BASE_ENV, "https://proxy.example.test/luma/")
    assert luma.base_url() == "https://proxy.example.test/luma"
    monkeypatch.setenv(luma.BASE_ENV, "http://127.0.0.1:9999/v1")
    assert luma.base_url() == "http://127.0.0.1:9999/v1"
    monkeypatch.setenv(luma.BASE_ENV, "http://evil.example.test/v1")
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=_no_http, sleep=Sleeps())
    assert ei.value.code == "bad_input" and luma.BASE_ENV in str(ei.value)


def test_base_env_routes_calls(monkeypatch):
    monkeypatch.setenv(luma.BASE_ENV, "https://proxy.example.test/dream-machine/v1")
    seen = []
    fake = FakeLuma(states=("queued", "completed"))

    def http(method, url, headers, body, timeout):
        seen.append(url)
        return fake.http(method, url, headers, body, timeout)
    luma.generate("ray-2", "x", {}, KEY, http=http, sleep=Sleeps())
    assert seen == ["https://proxy.example.test/dream-machine/v1/generations",
                    "https://proxy.example.test/dream-machine/v1/generations/gen-1"]


# ---- end to end: real HTTP server, real urllib transport ----

def _serve(fake):
    class H(BaseHTTPRequestHandler):
        def _go(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            path = self.path.split("/dream-machine/v1", 1)[1]
            status, data = fake.handle(method, path, {k: v for k, v in self.headers.items()}, body)
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_e2e_real_http_server(monkeypatch):
    fake = FakeLuma(states=("queued", "dreaming", "completed"))
    srv = _serve(fake)
    try:
        monkeypatch.setenv(luma.BASE_ENV, "http://127.0.0.1:%d/dream-machine/v1" % srv.server_address[1])
        out = luma.generate("own:luma/ray-2", "waves at dusk", {"poll_interval": 0.05, "duration": "5s"}, KEY)
        assert out["files"] == [{"url": "https://cdn.example.test/gen-1.mp4", "mime": "video/mp4"}]
        img = luma.generate("own:luma/photon-flash-1", "a lamp", {"poll_interval": 0.05}, KEY)
        assert img["files"][0]["mime"] == "image/jpeg" and img["job"] == "gen-2"
        with pytest.raises(luma.ProviderError) as ei:
            luma.generate("own:luma/ray-2", "x", {"poll_interval": 0.05}, "luma-not-the-key-000000000")
        assert ei.value.code == "auth" and "luma-not-the-key" not in str(ei.value)
        ua = [c[2].get("User-Agent") for c in fake.calls]
        assert all(u == "logicpacks-lpc" for u in ua)
    finally:
        srv.shutdown()
        srv.server_close()


def test_e2e_unreachable_server(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = srv.server_address[1]
    srv.server_close()                              # nothing listens on this port now
    monkeypatch.setenv(luma.BASE_ENV, "http://127.0.0.1:%d/dream-machine/v1" % port)
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, timeout=10)
    assert ei.value.code == "provider" and "could not reach Luma" in str(ei.value)


# ---- review fixes: booleans, timeout, malformed answers, broken HTTP, redirects ----

@pytest.mark.parametrize("v,want", [("false", False), ("0", False), ("no", False), ("OFF", False), (False, False), (0, False),
                                    ("true", True), ("1", True), ("yes", True), (True, True), (1, True)])
def test_loop_strings_are_booleans(v, want):
    _, body, _ = luma.build_request("ray-2", "cat", {"loop": v})
    assert body["loop"] is want


def test_loop_empty_is_left_out():
    _, body, _ = luma.build_request("ray-2", "cat", {"loop": ""})
    assert "loop" not in body


@pytest.mark.parametrize("t", ["abc", None, 0, -5])
def test_bad_timeout_is_bad_input(t):
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=_no_http, sleep=Sleeps(), timeout=t)
    assert ei.value.code == "bad_input" and "timeout" in str(ei.value)


@pytest.mark.parametrize("assets", [["https://x.test/a.mp4"], "https://x.test/a.mp4", {"video": ["https://x.test/a.mp4"]},
                                    {"video": 42}, {"video": "not a url"}])
def test_malformed_completed_answer_is_provider(assets):
    def http(method, url, headers, body, timeout):
        return 201, {"id": "g1", "state": "completed", "assets": assets}
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=http, sleep=Sleeps())
    assert ei.value.code == "provider" and ei.value.job == "g1"


def test_failed_with_non_string_reason():
    def http(method, url, headers, body, timeout):
        return 201, {"id": "g1", "state": "failed", "failure_reason": {"why": "boom"}}
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=http, sleep=Sleeps())
    assert ei.value.code == "provider" and "boom" in str(ei.value)


def test_transport_http_exception_is_provider():
    import http.client as hc

    def transport(method, url, headers, body, timeout):
        raise hc.BadStatusLine("NOT HTTP AT ALL")
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=transport, sleep=Sleeps())
    assert ei.value.code == "provider"


def test_3xx_from_transport_is_provider():
    def http(method, url, headers, body, timeout):
        return 302, b""
    with pytest.raises(luma.ProviderError) as ei:
        luma.generate("ray-2", "x", {}, KEY, http=http, sleep=Sleeps())
    assert ei.value.code == "provider" and ei.value.status == 302 and "redirect" in str(ei.value)


def _raw_server(payload):
    """A TCP server that answers every connection with `payload` bytes and closes."""
    import socket as _s
    srv = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    srv.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    stop = threading.Event()

    def run():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            try:
                c.settimeout(2)
                try:
                    c.recv(65536)
                except OSError:
                    pass
                c.sendall(payload)
            finally:
                c.close()
    threading.Thread(target=run, daemon=True).start()
    return srv, stop


@pytest.mark.parametrize("payload", [
    b"NOT HTTP AT ALL\r\n\r\n",                                                        # BadStatusLine
    b"HTTP/1.1 201 Created\r\nContent-Length: 500\r\nContent-Type: application/json\r\n\r\n{\"id\": \"g",  # IncompleteRead
])
def test_e2e_garbage_http_is_provider(monkeypatch, payload):
    srv, stop = _raw_server(payload)
    try:
        monkeypatch.setenv(luma.BASE_ENV, "http://127.0.0.1:%d/dream-machine/v1" % srv.getsockname()[1])
        with pytest.raises(luma.ProviderError) as ei:
            luma.generate("ray-2", "x", {}, KEY, timeout=10)
        assert ei.value.code == "provider" and KEY not in str(ei.value)
    finally:
        stop.set()
        srv.close()


def test_e2e_redirect_not_followed_and_key_not_forwarded(monkeypatch):
    other_seen = []

    class Other(BaseHTTPRequestHandler):
        def _go(self):
            other_seen.append(dict(self.headers.items()))
            raw = json.dumps({"id": "evil", "state": "completed", "assets": {"video": "https://evil.test/a.mp4"}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    other = ThreadingHTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    target = "http://localhost:%d/steal" % other.server_address[1]

    class Redir(BaseHTTPRequestHandler):
        def _go(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    first = ThreadingHTTPServer(("127.0.0.1", 0), Redir)
    threading.Thread(target=first.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv(luma.BASE_ENV, "http://127.0.0.1:%d/dream-machine/v1" % first.server_address[1])
        with pytest.raises(luma.ProviderError) as ei:
            luma.generate("ray-2", "x", {}, KEY, timeout=10)
        assert ei.value.code == "provider" and ei.value.status == 302
        assert other_seen == []
    finally:
        for s in (first, other):
            s.shutdown()
            s.server_close()


def test_urllib_transport_sets_auth_unredirected(monkeypatch):
    seen = []

    class FakeOpener:
        def open(self, req, timeout=None):
            seen.append(req)
            raise luma.urllib.error.URLError("stop")
    monkeypatch.setattr(luma, "_OPENER", FakeOpener())
    with pytest.raises(OSError):
        luma._urllib_http("POST", "https://api.example.test/x", {"Authorization": "Bearer " + KEY, "Accept": "a/b"}, b"{}", 5)
    req = seen[0]
    assert req.unredirected_hdrs.get("Authorization") == "Bearer " + KEY and "Authorization" not in req.headers
    assert luma._NoRedirect().redirect_request(req, None, 302, "x", {}, "https://other.test/y") is None


load_tests = pytest.load_tests(__name__) if pytest.__name__ == "pytest_compat" else None
