"""lp/mediaprov/kling.py against a fake Kling server on 127.0.0.1 (stdlib only, no network, no paid calls).

The fake server checks every request's HS256 JWT the way Kling does: signature with the secret key, iss = access key,
exp in the future (and at most 30 min ahead), nbf not in the future.
"""
import base64
import hashlib
import hmac
import io
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if "pytest" in sys.modules:   # run by pytest itself
    import pytest
else:                         # python -m unittest (CI, x86 suite) has no pytest: tests/pytest_compat.py runs these
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import pytest_compat as pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import kling  # noqa: E402

ACCESS = "AKfakeAccessHalf7c1d9e"
SECRET = "SKfakeSecretHalf0b2a8f44"  # fake test value; lp-scan: allow
KEY = ACCESS + ":" + SECRET
VIDEO = b"\x00\x00\x00\x18ftypmp42fake-kling-video"


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Fake(object):
    """State of one fake Kling: script of statuses per task, every request seen, JWT checks."""

    def __init__(self):
        self.statuses = ["processing", "succeed"]   # what successive GETs answer
        self.submit_status = 200
        self.submit_body = None
        self.fail_msg = "content risk"
        self.requests = []
        self.jwts = []
        self.jwt_errors = []
        self.polls = 0
        self.lock = threading.Lock()

    def check_jwt(self, auth):
        if not auth.startswith("Bearer "):
            return "no bearer"
        tok = auth[7:]
        parts = tok.split(".")
        if len(parts) != 3:
            return "not 3 parts"
        head, body = json.loads(_unb64(parts[0])), json.loads(_unb64(parts[1]))
        if head != {"alg": "HS256", "typ": "JWT"}:
            return "bad header %r" % head
        want = hmac.new(SECRET.encode(), (parts[0] + "." + parts[1]).encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(want, _unb64(parts[2])):
            return "bad signature"
        t = time.time()
        if body.get("iss") != ACCESS:
            return "bad iss"
        if not (t < body["exp"] <= t + 1800 + 5):
            return "bad exp"
        if body["nbf"] > t:
            return "nbf in future"
        self.jwts.append((head, body))
        return None


def make_handler(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, obj=None, raw=None, ctype="application/json"):
            b = raw if raw is not None else json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _auth(self):
            err = fake.check_jwt(self.headers.get("Authorization", ""))
            if err:
                fake.jwt_errors.append(err)
                self._send(401, {"code": 1004, "message": "Auth failed: " + err, "request_id": "r"})
                return False
            return True

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            with fake.lock:
                fake.requests.append(("POST", self.path, dict(self.headers), body))
            if not self._auth():
                return
            if self.path not in ("/v1/videos/text2video", "/v1/videos/image2video"):
                return self._send(404, {"code": 1200, "message": "no route"})
            if fake.submit_status != 200:
                return self._send(fake.submit_status, fake.submit_body or {"code": 1, "message": "x"})
            self._send(200, {"code": 0, "message": "SUCCEED", "request_id": "r1",
                             "data": {"task_id": "task-123", "task_status": "submitted"}})

        def do_GET(self):
            with fake.lock:
                fake.requests.append(("GET", self.path, dict(self.headers), None))
            if self.path == "/cdn/video.mp4":
                return self._send(200, raw=VIDEO, ctype="video/mp4")
            if not self._auth():
                return
            fake.polls += 1
            st = fake.statuses[min(fake.polls - 1, len(fake.statuses) - 1)]
            data = {"task_id": "task-123", "task_status": st}
            if st == "succeed":
                host = "http://%s:%d" % self.server.server_address[:2]
                data["task_result"] = {"videos": [{"id": "v1", "url": host + "/cdn/video.mp4", "duration": "5.1"}]}
            if st == "failed":
                data["task_status_msg"] = fake.fail_msg
            self._send(200, {"code": 0, "message": "SUCCEED", "request_id": "r2", "data": data})
    return H


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(f))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    f.base = "http://127.0.0.1:%d" % srv.server_address[1]
    monkeypatch.setenv("LP_MEDIAPROV_KLING_BASE", f.base)
    monkeypatch.delenv("KLING_ACCESS_KEY", raising=False)
    monkeypatch.delenv("KLING_SECRET_KEY", raising=False)
    yield f
    srv.shutdown()
    srv.server_close()


def nosleep(_s):
    pass


def assert_no_key(*texts):
    for t in texts:
        t = t if isinstance(t, str) else json.dumps(t, default=str)
        assert ACCESS not in t and SECRET not in t, "a key half leaked: %s" % t[:200]


# ------------------------------------------------------------------ contract shape
def test_contract_shape():
    assert kling.PROVIDER["id"] == "kling"
    assert tuple(kling.PROVIDER["keys"]) == ("KLING_ACCESS_KEY", "KLING_SECRET_KEY")
    assert kling.PROVIDER["env_base"] == "LP_MEDIAPROV_KLING_BASE"
    assert kling.MODELS and all(m.startswith("own:kling/") for m in kling.MODELS)
    assert all(v["kind"] == "video" for v in kling.MODELS.values())
    e = kling.ProviderError("auth", "x", status=401)
    assert isinstance(e, Exception) and e.code == "auth" and e.status == 401
    for c in ("no_key", "auth", "failed", "timeout", "bad_request", "bad_model", "network"):
        assert c in kling.ERROR_CODES


def test_jwt_shape_and_expiry_offline():
    tok = kling.make_jwt(ACCESS, SECRET, now=lambda: 1_700_000_000)
    h, b, s = tok.split(".")
    assert json.loads(_unb64(h)) == {"alg": "HS256", "typ": "JWT"}
    body = json.loads(_unb64(b))
    assert body == {"iss": ACCESS, "exp": 1_700_000_000 + 1800, "nbf": 1_700_000_000 - 5}
    assert _unb64(s) == hmac.new(SECRET.encode(), (h + "." + b).encode(), hashlib.sha256).digest()
    assert "=" not in tok and SECRET not in tok


@pytest.mark.parametrize("key", [KEY, {"KLING_ACCESS_KEY": ACCESS, "KLING_SECRET_KEY": SECRET},
                                 {"access": ACCESS, "secret": SECRET}, (ACCESS, SECRET)])
def test_key_forms(key):
    assert kling.split_key(key) == (ACCESS, SECRET)


def test_key_from_env(monkeypatch):
    monkeypatch.setenv("KLING_ACCESS_KEY", ACCESS)
    monkeypatch.setenv("KLING_SECRET_KEY", SECRET)
    assert kling.split_key(None) == (ACCESS, SECRET)


@pytest.mark.parametrize("key", ["", "onlyonehalf", {"access": ACCESS}, ":" + SECRET, ACCESS + ":"])
def test_missing_key_half(key, monkeypatch):
    monkeypatch.delenv("KLING_ACCESS_KEY", raising=False)
    monkeypatch.delenv("KLING_SECRET_KEY", raising=False)
    with pytest.raises(kling.ProviderError) as ei:
        kling.split_key(key)
    assert ei.value.code == "no_key"
    assert_no_key(str(ei.value))


# ------------------------------------------------------------------ end to end against the fake server
def test_text2video_success(fake, tmp_path):
    r = kling.generate("own:kling/kling-v1-6", "a red fox in snow",
                       {"mode": "pro", "duration": 10, "aspect_ratio": "9:16", "out_dir": str(tmp_path)},
                       KEY, sleep=nosleep)
    assert fake.jwt_errors == []
    assert len(fake.jwts) == 1 + fake.polls == 3          # one JWT on submit, one per poll
    m, path, headers, body = fake.requests[0]
    assert (m, path) == ("POST", "/v1/videos/text2video")
    assert body == {"model_name": "kling-v1-6", "mode": "pro", "duration": "10", "prompt": "a red fox in snow",
                    "aspect_ratio": "9:16"}
    assert [p for (mm, p, _, _) in fake.requests if mm == "GET"][:2] == ["/v1/videos/text2video/task-123"] * 2
    # the download to the CDN host carries no Authorization header
    cdn = [h for (mm, p, h, _) in fake.requests if p == "/cdn/video.mp4"]
    assert cdn and all("Authorization" not in h for h in cdn)
    job, files = r["job"], r["files"]
    assert job["status"] == "succeed" and job["id"] == "task-123" and job["provider"] == "kling"
    assert job["model"] == "own:kling/kling-v1-6" and job["polls"] == 2 and job["endpoint"] == "text2video"
    assert len(files) == 1 and files[0]["kind"] == "video" and files[0]["url"].endswith("/cdn/video.mp4")
    assert open(files[0]["path"], "rb").read() == VIDEO and files[0]["bytes"] == len(VIDEO)
    assert_no_key(r)


def test_image2video_success_with_local_file_and_short_model_name(fake, tmp_path):
    img = tmp_path / "in.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfakeimage")
    r = kling.generate("kling-v2-master", "make it move", {"image": str(img)}, {"access": ACCESS, "secret": SECRET},
                       sleep=nosleep)
    m, path, _, body = fake.requests[0]
    assert path == "/v1/videos/image2video"
    assert body["image"] == base64.b64encode(img.read_bytes()).decode()
    assert body["mode"] == "std" and body["duration"] == "5" and "aspect_ratio" not in body
    assert r["job"]["endpoint"] == "image2video" and r["job"]["model"] == "own:kling/kling-v2-master"
    assert "path" not in r["files"][0]                     # no out_dir: URL only
    assert fake.jwt_errors == []


def test_data_url_image_is_stripped(fake):
    kling.generate("own:kling/kling-v1", "", {"image": "data:image/png;base64,QUJDRA=="}, KEY, sleep=nosleep)
    assert fake.requests[0][3]["image"] == "QUJDRA=="
    assert "prompt" not in fake.requests[0][3]


def test_task_failed(fake):
    fake.statuses = ["processing", "failed"]
    fake.fail_msg = "Failure to pass the risk control system " + SECRET   # even an echoed key is scrubbed
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, KEY, sleep=nosleep)
    e = ei.value
    assert e.code == "failed" and e.job["status"] == "failed" and e.job["id"] == "task-123"
    assert "risk control" in str(e)
    assert_no_key(str(e), e.to_dict())


def test_401_wrong_secret(fake):
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, ACCESS + ":wrong-secret-zzz", sleep=nosleep)
    e = ei.value
    assert e.code == "auth" and e.status == 401
    assert fake.jwt_errors == ["bad signature"]
    assert len(fake.requests) == 1                          # nothing retried, no poll
    assert_no_key(str(e), e.to_dict())
    assert "wrong-secret-zzz" not in str(e)


def test_401_from_server_body_with_key_echo(fake):
    fake.submit_status = 401
    fake.submit_body = {"code": 1002, "message": "access key %s is invalid" % ACCESS}
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, KEY, sleep=nosleep)
    assert ei.value.code == "auth"
    assert_no_key(str(ei.value), ei.value.to_dict())


@pytest.mark.parametrize("status,body,code", [
    (429, {"code": 1302, "message": "too fast"}, "rate_limit"),
    (429, {"code": 1102, "message": "balance not enough"}, "no_credit"),
    (400, {"code": 1201, "message": "bad param"}, "bad_request"),
    (500, {"code": 5000, "message": "oops"}, "server"),
])
def test_other_errors(fake, status, body, code):
    fake.submit_status, fake.submit_body = status, body
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, KEY, sleep=nosleep)
    assert ei.value.code == code and ei.value.status == status


def test_timeout_via_injected_sleep_and_clock(fake):
    fake.statuses = ["processing"]                          # never finishes
    clock = [1000.0]
    slept = []

    def fsleep(s):
        slept.append(s)
        clock[0] += s

    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {"poll_every": 7}, KEY, sleep=fsleep,
                       timeout=30, now=lambda: clock[0])
    e = ei.value
    assert e.code == "timeout" and e.job["id"] == "task-123" and e.job["status"] == "processing"
    assert slept == [7, 7, 7, 7, 7] and fake.polls == 5     # 35 s of fake time >= 30 s, no real waiting
    assert_no_key(str(e), e.to_dict())


def test_jwt_uses_wall_clock_not_the_poll_clock(fake):
    # now() only drives the deadline: a far-off fake clock still yields JWTs the server accepts (exp/nbf vs real time).
    kling.generate("own:kling/kling-v1-6", "x", {}, KEY, sleep=nosleep, now=lambda: 12345.0)
    assert fake.jwt_errors == [] and len(fake.jwts) == 3
    for _h, body in fake.jwts:
        assert abs(body["exp"] - 1800 - time.time()) < 60


def test_jwt_fresh_per_request(fake):
    kling.generate("own:kling/kling-v1-6", "x", {}, KEY, sleep=nosleep)
    toks = [h["Authorization"] for (m, p, h, _) in fake.requests if "Authorization" in h]
    assert len(toks) == 3 and all(t.startswith("Bearer ") and t.count(".") == 2 for t in toks)


def test_network_error_is_plain_and_keyless(monkeypatch):
    monkeypatch.setenv("LP_MEDIAPROV_KLING_BASE", "http://127.0.0.1:9")

    def boom(*a):
        raise OSError("connection refused for " + SECRET)

    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, KEY, http=boom, sleep=nosleep)
    assert ei.value.code == "network"
    assert_no_key(str(ei.value))


@pytest.mark.parametrize("model,opts", [
    ("own:kling/nope", {}), ("own:kling/kling-v1-6", {"mode": "ultra"}),
    ("own:kling/kling-v1-6", {"duration": 7}), ("own:kling/kling-v1-6", {"aspect_ratio": "4:3"}),
    ("own:kling/kling-v1-6", {"cfg_scale": 3}),
])
def test_bad_input_fails_before_any_request(model, opts):
    def never(*a):
        raise AssertionError("no request expected")
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate(model, "x", opts, KEY, http=never, sleep=nosleep)
    assert ei.value.code in ("bad_model", "bad_request")


def test_plain_http_refused_off_localhost(monkeypatch):
    monkeypatch.setenv("LP_MEDIAPROV_KLING_BASE", "http://example.com")
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, KEY, http=lambda *a: (200, b"{}"), sleep=nosleep)
    assert ei.value.code == "bad_request"


def test_main_json_in_process(fake, monkeypatch):
    monkeypatch.setenv("KLING_ACCESS_KEY", ACCESS)
    monkeypatch.setenv("KLING_SECRET_KEY", SECRET)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = kling.main(["a cat", "--poll-every", "0"])
    out = json.loads(buf.getvalue())
    assert rc == 0 and out["ok"] and out["job"]["status"] == "succeed"
    assert_no_key(buf.getvalue())


def test_e2e_real_command_subprocess(fake, tmp_path):
    """The real `python -m lp.mediaprov.kling` process against the fake server: success, then wrong key -> exit 3."""
    env = dict(os.environ, KLING_ACCESS_KEY=ACCESS, KLING_SECRET_KEY=SECRET,
               LP_MEDIAPROV_KLING_BASE=fake.base, PYTHONPATH=ROOT)
    cmd = [sys.executable, "-m", "lp.mediaprov.kling", "a lighthouse at dusk", "--model", "own:kling/kling-v2-1-master",
           "--mode", "pro", "--poll-every", "0", "--out-dir", str(tmp_path), "--json"]
    p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, cwd=str(tmp_path))
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["ok"] and out["job"]["model"] == "own:kling/kling-v2-1-master"
    assert open(out["files"][0]["path"], "rb").read() == VIDEO
    assert_no_key(p.stdout, p.stderr)
    env["KLING_SECRET_KEY"] = "not-the-secret"
    p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, cwd=str(tmp_path))
    assert p.returncode == 3
    assert json.loads(p.stdout)["error"]["code"] == "auth"
    assert_no_key(p.stdout, p.stderr)
    assert "not-the-secret" not in p.stdout + p.stderr
    env.pop("KLING_SECRET_KEY")
    p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, cwd=str(tmp_path))
    assert p.returncode == 2 and json.loads(p.stdout)["error"]["code"] == "no_key"


# ------------------------------------------------------------------ review fixes
def _scripted(answers):
    """http mock: answers is a list of (status, body_obj) or exceptions, consumed in order."""
    calls = []

    def http(method, url, headers, body, timeout):
        calls.append((method, url))
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        st, obj = a
        return st, (obj if isinstance(obj, bytes) else json.dumps(obj).encode())
    http.calls = calls
    return http


def _ok(data):
    return 200, {"code": 0, "message": "SUCCEED", "data": data}


VID = {"videos": [{"id": "v", "url": "https://cdn.example/v.mp4", "duration": "5"}]}


def test_submit_already_succeeded_returns_without_poll(fake):
    http = _scripted([_ok({"task_id": "T9", "task_status": "succeed", "task_result": VID})])
    r = kling.generate("own:kling/kling-v1-6", "x", {}, KEY, http=http, sleep=nosleep)
    assert r["job"]["id"] == "T9" and r["job"]["polls"] == 0
    assert r["files"][0]["url"] == "https://cdn.example/v.mp4" and len(http.calls) == 1


def test_poll_network_blip_and_5xx_are_retried(fake):
    http = _scripted([_ok({"task_id": "T1", "task_status": "submitted"}),
                      OSError("blip"), (502, b"bad gateway"),
                      _ok({"task_id": "T1", "task_status": "succeed", "task_result": VID})])
    r = kling.generate("own:kling/kling-v1-6", "x", {}, KEY, http=http, sleep=nosleep)
    assert r["job"]["status"] == "succeed" and len(http.calls) == 4


def test_poll_network_down_keeps_the_task_id(fake):
    http = _scripted([_ok({"task_id": "T123", "task_status": "submitted"})] + [OSError("down")] * 10)
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, KEY, http=http, sleep=nosleep)
    e = ei.value
    assert e.code == "network" and e.job["id"] == "T123" and e.job["status_url"].endswith("/T123")
    assert e.to_dict()["job"]["id"] == "T123"
    assert len(http.calls) == 1 + 1 + kling.TRANSIENT_RETRIES


def test_download_failure_keeps_task_and_video_url(fake, tmp_path):
    http = _scripted([_ok({"task_id": "T5", "task_status": "succeed", "task_result": VID})] + [(503, b"")] * 10)
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {"out_dir": str(tmp_path)}, KEY, http=http, sleep=nosleep)
    e = ei.value
    assert e.job["id"] == "T5" and e.job["urls"] == ["https://cdn.example/v.mp4"]
    http = _scripted([_ok({"task_id": "T6", "task_status": "succeed", "task_result": VID}), (404, b"")])
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {"out_dir": str(tmp_path)}, KEY, http=http, sleep=nosleep)
    assert ei.value.code == "bad_response" and ei.value.job["urls"] == ["https://cdn.example/v.mp4"]


def test_unwritable_out_dir_fails_before_submit(fake, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")

    def never(*a):
        raise AssertionError("no paid request expected")
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {"out_dir": str(blocker / "sub")}, KEY, http=never, sleep=nosleep)
    assert ei.value.code == "bad_request"


def test_save_oserror_after_success_is_a_provider_error(fake, tmp_path, monkeypatch):
    http = _scripted([_ok({"task_id": "T7", "task_status": "succeed", "task_result": VID}), (200, b"video")])
    real_open = open

    def bad_open(path, mode="r", *a, **k):
        if "w" in mode and str(path).endswith(".mp4"):
            raise OSError(28, "No space left on device")
        return real_open(path, mode, *a, **k)
    monkeypatch.setattr("builtins.open", bad_open)
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {"out_dir": str(tmp_path)}, KEY, http=http, sleep=nosleep)
    assert ei.value.code == "bad_request" and ei.value.job["id"] == "T7"
    assert ei.value.job["urls"] == ["https://cdn.example/v.mp4"]


@pytest.mark.parametrize("opts", [{"poll_every": "x"}, {"request_timeout": "x"}, {"poll_every": -1},
                                  {"request_timeout": float("nan")}])
def test_non_numeric_opts_are_bad_request(opts):
    def never(*a):
        raise AssertionError("no request expected")
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", opts, KEY, http=never, sleep=nosleep)
    assert ei.value.code == "bad_request"


def test_poll_every_none_uses_default(fake):
    http = _scripted([_ok({"task_id": "T", "task_status": "succeed", "task_result": VID})])
    kling.generate("own:kling/kling-v1-6", "x", {"poll_every": None}, KEY, http=http, sleep=nosleep)


@pytest.mark.parametrize("kcode,code", [(1304, "auth"), (1103, "auth"), (1303, "rate_limit")])
def test_kling_code_mapping(fake, kcode, code):
    fake.submit_status, fake.submit_body = 429 if code == "rate_limit" else 403, {"code": kcode, "message": "m"}
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {}, KEY, sleep=nosleep)
    assert ei.value.code == code


@pytest.mark.parametrize("img", [
    "/Users/someone/Pictures/my/long/folder/structure/without/dots/photo",
    "Users/someone/Pictures/my/long/folder/structure/without/dots/photo",
    "C:/Users/someone/Pictures/my/long/folder/structure/without/dots/ph",
    "~/Pictures/my/long/folder/structure/without/dots/and/more/and/more/photo",
    "A" * 80,
])
def test_missing_image_path_is_never_sent(img):
    def never(*a):
        raise AssertionError("no request expected")
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v1-6", "x", {"image": img}, KEY, http=never, sleep=nosleep)
    assert ei.value.code == "bad_request" and img not in str(ei.value)


def test_raw_base64_image_is_accepted(fake):
    b = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64).decode()
    kling.generate("own:kling/kling-v1", "", {"image": b}, KEY, sleep=nosleep)
    assert fake.requests[0][3]["image"] == b


@pytest.mark.parametrize("key", [(123, None), (None, None), {"access": 1, "secret": 2}, ("a", 5), 42])
def test_split_key_odd_types_are_no_key(key, monkeypatch):
    with pytest.raises(kling.ProviderError) as ei:
        kling.split_key(key)
    assert ei.value.code == "no_key"


def test_scrub_short_secret_only_whole_token():
    assert kling.scrub("a bad answer", ["a"]) == "*** bad answer"
    assert kling.scrub("key " + SECRET + "x", [SECRET]) == "key ***x"


def test_text2video_on_image_only_model_is_rejected():
    assert kling.MODELS["own:kling/kling-v2-1"]["text2video"] is False
    assert kling.MODELS["own:kling/kling-v2-1"]["image2video"] is True
    with pytest.raises(kling.ProviderError) as ei:
        kling.generate("own:kling/kling-v2-1", "x", {}, KEY, http=lambda *a: 1 / 0, sleep=nosleep)
    assert ei.value.code == "bad_request" and "image2video" in str(ei.value)


def test_cli_json_flag_and_usage_errors_are_json():
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = kling.main(["--list-models", "--json"])
    out = json.loads(buf.getvalue())
    assert rc == 0 and out["ok"] and out["capabilities"]["own:kling/kling-v2-1"]["text2video"] is False
    buf = io.StringIO()
    with redirect_stdout(buf), pytest.raises(SystemExit) as se:
        kling.main(["--duration", "7"])
    assert se.value.code == 2 and json.loads(buf.getvalue())["error"]["code"] == "bad_request"


def test_cli_unwritable_out_dir_is_json_not_traceback(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    env = dict(os.environ, KLING_ACCESS_KEY=ACCESS, KLING_SECRET_KEY=SECRET,
               LP_MEDIAPROV_KLING_BASE="http://127.0.0.1:9", PYTHONPATH=ROOT)
    p = subprocess.run([sys.executable, "-m", "lp.mediaprov.kling", "x", "--out-dir", str(blocker / "d"), "--json"],
                       env=env, capture_output=True, text=True, timeout=60, cwd=str(tmp_path))
    assert p.returncode == 2 and json.loads(p.stdout)["error"]["code"] == "bad_request"
    assert "Traceback" not in p.stderr
    assert_no_key(p.stdout, p.stderr)


load_tests = pytest.load_tests(__name__) if pytest.__name__ == "pytest_compat" else None
