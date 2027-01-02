"""One result contract for every lp/mediaprov adapter (lp/mediaprov/contract.py + registry.py + models.json).

  - the catalog: models.json is what the adapters say; every adapter has the shared surface
  - conformance: each adapter's own answer shape and each of its own error codes come out in the ONE shape
  - the real command end to end: `python -m lp.mediaprov gen ... --json` against fake providers on 127.0.0.1
    (stability: bytes, bfl: the adapter saves, luma: the contract downloads), errors with lpc exit codes,
    the key never printed, a download never carries the key, the LogicPacks API down changes nothing
No real provider, no LogicPacks API, no paid call. Stdlib unittest (pytest runs it too).
"""
import json
import os
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract, registry  # noqa: E402
from lp.lpc import out  # noqa: E402

KEY = "sk-TESTKEY-0123456789abcdefghijklmnop"  # gitleaks:allow (fake test key); lp-scan: allow
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


def _clean_env(home):
    env = {k: v for k, v in os.environ.items()
           if not (k.endswith(("_API_KEY", "_KEY", "_TOKEN", "_SECRET")) or k.startswith(("LP_MEDIAPROV_", "LPC_")))}
    env.update({"LP_HOME": home, "HOME": home, "USERPROFILE": home, "LP_MEDIAPROV_NO_VAULT": "1", "LPC_API_OFF": "1",
                "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1"})
    return env


# ------------------------------------------------------------------ catalog
class CatalogTest(unittest.TestCase):
    def test_models_json_matches_the_adapters(self):
        with open(registry.CATALOG, encoding="utf-8") as f:
            self.assertEqual(json.load(f), registry.build_catalog(),
                             "lp/mediaprov/models.json is stale: python -m lp.mediaprov.registry --write")

    def test_every_adapter_has_the_shared_surface(self):
        for pid in registry.ADAPTERS:
            mod = registry.adapter(pid)
            for name in ("PROVIDER", "MODELS", "ProviderError", "generate"):
                self.assertTrue(hasattr(mod, name), "%s lacks %s" % (pid, name))
            self.assertTrue(issubclass(mod.ProviderError, Exception))
            self.assertTrue(mod.MODELS, pid)

    def test_catalog_shape(self):
        cat = registry.catalog()
        self.assertEqual(sorted(cat["providers"]), sorted(registry.ADAPTERS))
        ids = [m["id"] for m in cat["models"]]
        self.assertEqual(len(ids), len(set(ids)), "model ids are unique")
        for m in cat["models"]:
            self.assertIn(m["provider"], registry.ADAPTERS)
            self.assertIn(m["kind"], ("image", "video"))
            self.assertIn(m["kind"], m["kinds"])
            self.assertTrue(m["label"] and isinstance(m["label"], str))
            self.assertTrue(m["id"].startswith(("own:%s/" % m["provider"], "local:")), m["id"])
        for pid, p in cat["providers"].items():
            self.assertEqual(p["local"], not p["keys"], pid)
            for k in p["keys"]:
                self.assertRegex(k, r"^[A-Z][A-Z0-9_]+$")
        self.assertEqual(len(cat["models"]), 32)

    def test_find(self):
        self.assertEqual(registry.find("own:bfl/flux-dev")["provider"], "bfl")
        self.assertEqual(registry.find("bfl/flux-dev")["id"], "own:bfl/flux-dev")
        self.assertEqual(registry.find("ray-2")["id"], "own:luma/ray-2")
        self.assertEqual(registry.find("local:comfyui/sdxl.safetensors")["provider"], "localgen")
        with self.assertRaises(contract.MediaError) as c:
            registry.find("own:bfl/nope")
        self.assertEqual((c.exception.code, c.exception.exit_code), ("not_found", 6))

    def test_listing_imports_no_adapter(self):
        code = ("import sys; from lp.mediaprov import registry; registry.models(); registry.providers(); "
                "bad=[m for m in sys.modules if m.startswith('lp.mediaprov.') and m.split('.')[-1] in registry.ADAPTERS]; "
                "print(bad)")
        with tempfile.TemporaryDirectory() as home:
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=_clean_env(home),
                               cwd=ROOT, timeout=60)
        self.assertEqual(r.stdout.strip(), "[]", r.stderr)

    def test_keys(self):
        env = {"BFL_KEY": KEY, "KLING_ACCESS_KEY": "ak-123456789"}
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_NO_VAULT": "1"}):
            self.assertEqual(registry.key_for("bfl", env=env), KEY)
            self.assertIsNone(registry.key_for("kling", env=env), "kling needs both halves")
            env["KLING_SECRET_KEY"] = "sk-987654321"
            self.assertEqual(registry.key_for("kling", env=env),
                             {"KLING_ACCESS_KEY": "ak-123456789", "KLING_SECRET_KEY": "sk-987654321"})  # gitleaks:allow (fake test key)
            self.assertIsNone(registry.key_for("localgen", env=env))
            self.assertIsNone(registry.key_for("luma", env={"LUMAAI_API_KEY": "bad key with spaces"}))
            ps = {p["id"]: p for p in registry.providers(env=env)}
            self.assertTrue(ps["bfl"]["has_key"] and ps["kling"]["has_key"] and ps["localgen"]["has_key"])
            self.assertFalse(ps["luma"]["has_key"])
            self.assertNotIn(KEY, json.dumps(ps))


# ------------------------------------------------------------------ conformance
def _native_answer(pid, out_dir):
    """What each adapter really returns (see its docstring), made with files on disk where it writes them."""
    p = os.path.join(out_dir, "%s-native.png" % pid)
    with open(p, "wb") as f:
        f.write(PNG)
    v = os.path.join(out_dir, "%s-native.mp4" % pid)
    with open(v, "wb") as f:
        f.write(MP4)
    return {
        "bfl": {"files": [p], "job": "b-1", "urls": ["https://x/s.png"], "model": "own:bfl/flux-dev"},
        "ideogram": {"files": [{"bytes": PNG, "mime": "image/png", "url": "https://ideogram.example/r.png"}],
                     "job": {"provider": "ideogram", "created": "t", "items": [{"seed": 1}], "attempts": 1}},
        "kling": {"files": [{"kind": "video", "mime": "video/mp4", "url": "https://k/v.mp4", "path": v, "bytes": len(MP4)}],
                  "job": {"provider": "kling", "id": "task-9", "status": "succeed", "polls": 2}},
        "localgen": {"files": [{"kind": "image", "mime": "image/png", "path": p, "bytes": len(PNG)}], "job": None,
                     "provider": "localgen"},
        "luma": {"files": [{"url": "https://luma.example/r/gen-5.png", "mime": "image/png"}], "job": "gen-5", "provider": "luma"},
        "minimax": {"files": [{"url": "https://m/v.mp4", "mime": "video/mp4", "bytes": len(MP4), "ext": "mp4",
                               "name": "v.mp4", "path": v}], "job": "mm-1", "provider": "minimax"},
        "recraft": {"files": [{"url": "https://r/i.png", "mime": "image/png", "bytes": len(PNG), "path": p}],
                    "job": "r1,r2", "provider": "recraft"},
        "runway": {"files": [{"url": "https://rw/v.mp4", "mime": "video/mp4", "path": v}], "job": "rw-7",
                   "provider": "runway"},
        "stability": {"files": [{"bytes": PNG, "mime": "image/png"}], "job": "req-3"},
    }[pid]


class ConformanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.addCleanup(self.tmp.cleanup)

    def _check_result(self, r, pid):
        self.assertEqual(set(r) - {"job_detail", "elapsed_s"},
                         {"ok", "provider", "model", "kind", "route", "files", "job", "credits",
                          "job_id", "cost_hint", "raw_ref"})          # + lp/mediaprov/result.py (MediaResult)
        self.assertIs(r["ok"], True)
        self.assertEqual((r["provider"], r["route"], r["credits"]), (pid, "own", 0))
        self.assertTrue(r["job"] is None or isinstance(r["job"], str))
        self.assertTrue(r["files"])
        for f in r["files"]:
            self.assertTrue(os.path.isabs(f["path"]) and os.path.isfile(f["path"]), f)
            self.assertEqual(f["bytes"], os.path.getsize(f["path"]))
            self.assertIn(f["kind"], ("image", "video"))
            self.assertTrue(f["mime"].startswith(f["kind"] + "/"), f)
        json.dumps(r)                                          # JSON-safe: no bytes left in it
        self.assertNotIn(KEY, json.dumps(r))

    def test_every_adapter_answer_gives_the_one_result(self):
        model_of = {pid: registry.models(provider=pid)[0]["id"] for pid in registry.ADAPTERS}
        for pid in registry.ADAPTERS:
            with self.subTest(pid=pid):
                raw = _native_answer(pid, self.dir)
                mod = registry.adapter(pid)
                seen = {}

                def fake_generate(model, prompt, opts, key, **kw):
                    seen.update(model=model, opts=dict(opts), key=key, kw=kw)
                    return raw

                fetch = lambda url, path: (open(path, "wb").write(PNG), "image/png")  # noqa: E731
                with mock.patch.object(mod, "generate", fake_generate), \
                        mock.patch.object(contract, "download", fetch), \
                        mock.patch.object(registry, "key_for", lambda p, **k: None if p == "localgen" else KEY):
                    r = registry.generate(model_of[pid], "a red fox", {"ratio": "16:9", "seconds": 5},
                                          out_dir=self.dir, timeout=30)
                self._check_result(r, pid)
                self.assertEqual(r["model"], model_of[pid])
                if pid == "stability":
                    self.assertIsInstance(seen["model"], dict, "stability takes its MODELS entry")
                if pid == "kling":
                    self.assertEqual(r["job"], "task-9")
                    self.assertEqual(r["job_detail"]["polls"], 2)
                    self.assertEqual(seen["opts"]["aspect_ratio"], "16:9")
                    self.assertEqual(seen["opts"]["duration"], 5)
                if pid == "luma":
                    self.assertEqual(seen["opts"]["aspect_ratio"], "16:9")
                if pid == "runway":
                    self.assertIn(seen["opts"]["ratio"], ("1280:720", "1920:1080"))
                if pid == "ideogram":
                    self.assertIs(seen["opts"]["download"], True)
                    self.assertIsNone(r["job"])
                if pid in ("bfl", "kling", "minimax", "recraft", "runway", "localgen"):
                    self.assertEqual(seen["opts"]["out_dir"], os.path.abspath(self.dir))
                self.assertEqual(seen["kw"]["timeout"], 30)

    def _errors_of(self, pid):
        mod = registry.adapter(pid)
        codes = getattr(mod, "ERROR_CODES", None) or mod.CODES
        return mod, codes

    def test_every_adapter_error_gives_the_one_error(self):
        kling_map = {"no_key": "no_key", "bad_model": "not_found", "bad_request": "bad_input", "auth": "auth",
                     "no_credit": "quota", "rate_limit": "quota", "failed": "provider", "timeout": "timeout",
                     "network": "network", "bad_response": "provider", "server": "provider"}
        for pid in registry.ADAPTERS:
            mod, codes = self._errors_of(pid)
            for code in codes:
                with self.subTest(pid=pid, code=code):
                    exc = mod.ProviderError(code, "it broke for key %s" % KEY, status=418, job="job-1")

                    def boom(*a, **k):
                        raise exc

                    with mock.patch.object(mod, "generate", boom), \
                            mock.patch.object(registry, "key_for", lambda p, **k: None if p == "localgen" else KEY):
                        with self.assertRaises(contract.MediaError) as c:
                            registry.generate(registry.models(provider=pid)[0]["id"], "x", out_dir=self.dir)
                    e = c.exception
                    want = kling_map[code] if pid == "kling" else code
                    self.assertEqual(e.code, want)
                    self.assertIn(e.code, contract.CODES)
                    self.assertEqual(e.exit_code, out.CODE[e.lpc_code], "exit codes follow lp/lpc/out.py")
                    self.assertEqual((e.provider, e.status, e.job), (pid, 418, "job-1"))
                    if pid != "localgen":                       # localgen has no key to hide
                        self.assertNotIn(KEY, e.message)
                        self.assertNotIn(KEY, json.dumps(e.to_dict()))
                    self.assertTrue(e.hint)

    def test_other_exceptions_are_mapped_not_raised(self):
        cases = [(TimeoutError("slow"), "timeout"), (ConnectionRefusedError(61, "refused"), "network"),
                 (KeyError("boom " + KEY), "provider"), (ValueError(KEY), "provider")]
        for exc, want in cases:
            with self.subTest(exc=type(exc).__name__):
                def boom(*a, **k):
                    raise exc
                with mock.patch.object(registry.adapter("bfl"), "generate", boom):
                    with self.assertRaises(contract.MediaError) as c:
                        registry.generate("own:bfl/flux-dev", "x", key=KEY, out_dir=self.dir)
                self.assertEqual(c.exception.code, want)
                self.assertNotIn(KEY, str(c.exception))

    def test_special_signals(self):
        st = registry.adapter("stability")
        e = contract.error_from(st.ProviderError("provider", "Could not reach", unreachable=True), "stability")
        self.assertEqual(e.code, "network")
        lg = registry.adapter("localgen")
        e = contract.error_from(lg.ProviderError("provider", "no local image server answers", exit=3), "localgen")
        self.assertEqual((e.code, e.exit_code), ("no_server", 9))
        e = contract.error_from(registry.adapter("luma").ProviderError("provider", "blocked by moderation"), "luma")
        self.assertEqual(e.code, "refused")

    def test_bad_inputs_before_any_call(self):
        mod = registry.adapter("bfl")
        with mock.patch.object(mod, "generate", side_effect=AssertionError("must not be called")):
            for prompt in ("", "   ", None):
                with self.assertRaises(contract.MediaError) as c:
                    registry.generate("own:bfl/flux-dev", prompt, key=KEY, out_dir=self.dir)
                self.assertEqual(c.exception.code, "bad_input")
            blocker = os.path.join(self.dir, "file")
            open(blocker, "w").close()
            with self.assertRaises(contract.MediaError) as c:
                registry.generate("own:bfl/flux-dev", "x", key=KEY, out_dir=os.path.join(blocker, "sub"))
            self.assertEqual(c.exception.code, "bad_input")
            with mock.patch.dict(os.environ, {"LP_MEDIAPROV_NO_VAULT": "1", "LPC_API_OFF": "1"}), \
                    mock.patch.object(registry, "key_for", lambda p, **k: None):
                with self.assertRaises(contract.MediaError) as c:
                    registry.generate("own:bfl/flux-dev", "x", out_dir=self.dir)
            self.assertEqual((c.exception.code, c.exception.exit_code), ("no_key", 9))
            self.assertIn("BFL_API_KEY or BFL_KEY", c.exception.message)

    def test_scrub(self):
        self.assertEqual(contract.scrub("key %s end" % KEY, [KEY]), "key *** end")
        self.assertEqual(contract.scrub("cut " + KEY[:12], [KEY]), "cut ***")
        self.assertEqual(contract.scrub("abc1 abc12", ["abc1"]), "*** abc12")
        self.assertEqual(sorted(contract.secrets_of("ak-1:sk-2")), ["ak-1", "ak-1:sk-2", "sk-2"])

    def test_download_refuses_plain_http_off_this_computer(self):
        with self.assertRaises(ValueError):
            contract.download("http://example.com/a.png", os.path.join(self.dir, "a.png"))
        with self.assertRaises(ValueError):
            contract.download("file:///etc/passwd", os.path.join(self.dir, "b.png"))

    def test_no_posix_only_imports(self):
        for name in ("contract.py", "registry.py", "__main__.py"):
            with open(os.path.join(ROOT, "lp", "mediaprov", name), encoding="utf-8") as f:
                src = f.read()
            self.assertIsNone(re.search(r"^\s*(import|from)\s+(fcntl|pwd|grp|termios|resource)\b", src, re.M), name)


# ------------------------------------------------------------------ the real command against fake providers
class _Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _record(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        self.server.log.append({"method": self.command, "path": self.path, "headers": dict(self.headers.items())})
        return body

    def do_POST(self):
        self._record()
        s = self.server
        base = "http://127.0.0.1:%d" % s.server_port
        if s.mode == "down":
            return self._send(503, {"message": "down"})
        if self.path.startswith("/v2beta/stable-image/generate/"):             # stability: sync, image bytes
            if self.headers.get("Authorization") != "Bearer " + KEY:
                return self._send(401, {"name": "unauthorized", "errors": ["bad key " + KEY]})
            if s.mode == "quota":
                return self._send(402, {"name": "payment_required", "errors": ["no credits"]})
            return self._send(200, PNG, "image/png", {"x-request-id": "req-42"})
        if self.path == "/v1/flux-dev":                                       # bfl: async, the adapter saves
            if self.headers.get("x-key") != KEY:
                return self._send(403, {"detail": "bad key"})
            return self._send(200, {"id": "bfl-7", "polling_url": base + "/v1/get_result?id=bfl-7"})
        if self.path == "/generations/image":                                 # luma: URL only, the contract downloads
            if self.headers.get("Authorization") != "Bearer " + KEY:
                return self._send(401, {"detail": "bad key"})
            return self._send(201, {"id": "lu-3", "state": "completed", "assets": {"image": base + "/files/lu-3.png"}})
        self._send(404, {"detail": "no route"})

    def do_GET(self):
        self._record()
        base = "http://127.0.0.1:%d" % self.server.server_port
        if self.path.startswith("/v1/get_result"):
            return self._send(200, {"status": "Ready", "result": {"sample": base + "/files/bfl-7.png"}})
        if self.path.startswith("/files/"):
            return self._send(200, PNG, "image/png")
        self._send(404, {"detail": "no route"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):                                  # no slow reverse DNS (socket.getfqdn) on macOS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class CommandEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = _Server(("127.0.0.1", 0), _Fake)
        cls.srv.log, cls.srv.mode = [], "ok"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.srv.log.clear()
        self.srv.mode = "ok"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.outd = os.path.join(self.tmp.name, "out")
        os.makedirs(self.home)

    def lpm(self, *args, env=None, timeout=60):
        e = _clean_env(self.home)
        e.update({"LP_MEDIAPROV_STABILITY_BASE": self.base, "LP_MEDIAPROV_BFL_BASE": self.base,
                  "LP_MEDIAPROV_LUMA_BASE": self.base})
        for k, v in (env or {}).items():                 # None removes a variable
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        t = time.monotonic()
        r = subprocess.run([sys.executable, "-m", "lp.mediaprov"] + list(args), capture_output=True, text=True,
                           env=e, cwd=self.tmp.name, timeout=timeout)
        r.elapsed = time.monotonic() - t
        self.assertNotIn(KEY, r.stdout + r.stderr, "the key must never be printed")
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        return r

    def one_json(self, r):
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, "--json prints exactly one JSON object: %r / %r" % (r.stdout, r.stderr))
        return json.loads(lines[0])

    def _gen_ok(self, model, env, saved_by):
        r = self.lpm("gen", model, "a red fox in snow", "--ratio", "1:1", "--out-dir", self.outd, "--json", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = self.one_json(r)
        self.assertTrue(d["ok"])
        self.assertEqual(d["model"], model)
        self.assertEqual(d["route"], "own")
        self.assertEqual(len(d["files"]), 1)
        f = d["files"][0]
        self.assertTrue(f["path"].startswith(os.path.realpath(self.outd)) or f["path"].startswith(self.outd), f)
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), PNG)
        self.assertEqual((f["mime"], f["bytes"], f["kind"]), ("image/png", len(PNG), "image"))
        return d

    def test_stability_bytes_are_saved_by_the_contract(self):
        d = self._gen_ok("own:stability/stable-image-core", {"STABILITY_API_KEY": KEY}, "contract")
        self.assertEqual(d["job"], "req-42")
        self.assertTrue(os.path.basename(d["files"][0]["path"]).startswith("stability-req-42"))

    def test_bfl_the_adapter_saves(self):
        d = self._gen_ok("own:bfl/flux-dev", {"BFL_API_KEY": KEY}, "adapter")
        self.assertEqual(d["job"], "bfl-7")
        dl = [x for x in self.srv.log if x["path"].startswith("/files/")]
        self.assertTrue(dl and all("x-key" not in {k.lower() for k in x["headers"]} for x in dl), "no key on downloads")

    def test_luma_url_is_downloaded_without_the_key(self):
        d = self._gen_ok("own:luma/photon-flash-1", {"LUMAAI_API_KEY": KEY}, "contract")
        self.assertEqual(d["job"], "lu-3")
        self.assertEqual(d["files"][0]["url"], self.base + "/files/lu-3.png")
        dl = [x for x in self.srv.log if x["path"] == "/files/lu-3.png"]
        self.assertEqual(len(dl), 1)
        self.assertNotIn("authorization", {k.lower() for k in dl[0]["headers"]})

    def test_human_output_is_the_file_path(self):
        r = self.lpm("gen", "own:stability/stable-image-core", "fox", "--out-dir", self.outd,
                     env={"STABILITY_API_KEY": KEY})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(r.stdout.strip()), r.stdout)

    def test_errors_carry_lpc_exit_codes(self):
        bad = self.lpm("gen", "own:stability/stable-image-core", "fox", "--out-dir", self.outd, "--json",
                       env={"STABILITY_API_KEY": KEY[::-1]})
        d = self.one_json(bad)
        self.assertEqual((bad.returncode, d["exit_code"], d["error"]["code"], d["provider_code"]),
                         (13, 13, "forbidden", "auth"))
        self.assertNotIn(KEY[::-1], bad.stdout + bad.stderr)
        self.srv.mode = "quota"
        q = self.lpm("gen", "own:stability/stable-image-core", "fox", "--out-dir", self.outd, "--json",
                     env={"STABILITY_API_KEY": KEY})
        self.assertEqual((q.returncode, self.one_json(q)["provider_code"]), (7, "quota"))
        nk = self.lpm("gen", "own:luma/ray-2", "fox", "--json")
        d = self.one_json(nk)
        self.assertEqual((nk.returncode, d["error"]["code"], d["provider_code"]), (9, "missing_dependency", "no_key"))
        self.assertIn("LUMAAI_API_KEY", d["error"]["message"] + d["error"]["hint"])
        nf = self.lpm("gen", "own:nobody/none", "fox", "--json")
        self.assertEqual((nf.returncode, self.one_json(nf)["error"]["code"]), (6, "not_found"))
        us = self.lpm("gen", "--json")
        self.assertEqual((us.returncode, self.one_json(us)["error"]["code"]), (2, "usage"))
        us2 = self.lpm("fly", "--json")
        self.assertEqual(us2.returncode, 2)

    def test_provider_unreachable_is_network(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                                        # nothing listens there now
        r = self.lpm("gen", "own:stability/stable-image-core", "fox", "--out-dir", self.outd, "--json",
                     env={"STABILITY_API_KEY": KEY, "LP_MEDIAPROV_STABILITY_BASE": "http://127.0.0.1:%d" % port})
        d = self.one_json(r)
        self.assertEqual((r.returncode, d["error"]["code"], d["provider_code"]), (12, "network", "network"))

    def test_logicpacks_api_down_changes_nothing(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = "http://127.0.0.1:%d" % s.getsockname()[1]
        s.close()
        env = {"LPC_API_BASE": dead, "LP_REGISTRY": dead, "LP_AI_URL": dead + "/ai/v1", "STABILITY_API_KEY": KEY}
        env_probe = dict(env, LPC_API_OFF=None)              # a real probe of a dead API, not the off switch
        r = self.lpm("gen", "own:stability/stable-image-core", "fox", "--out-dir", self.outd, "--json", env=env_probe)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.one_json(r)["ok"])
        self.assertLess(r.elapsed, 20)
        # no key + API down: says so plainly, still the no-key exit
        r = self.lpm("gen", "own:bfl/flux-dev", "fox", "--json", env={"LPC_API_BASE": dead})   # LPC_API_OFF=1: known down
        d = self.one_json(r)
        self.assertEqual(r.returncode, 9)
        self.assertIn("not answering", d["error"]["message"])
        ls = self.lpm("list", "--json", env={"LPC_API_BASE": dead})
        self.assertEqual(ls.returncode, 0)
        self.assertEqual(self.one_json(ls)["count"], 32)

    def test_list_and_providers(self):
        r = self.lpm("list", "--kind", "video", "--provider", "kling", "--json")
        d = self.one_json(r)
        self.assertTrue(d["ok"] and d["count"] == 6 and all(m["kind"] == "video" for m in d["models"]))
        r = self.lpm("providers", "--json", env={"RUNWAYML_API_SECRET": KEY})
        ps = {p["id"]: p for p in self.one_json(r)["providers"]}
        self.assertTrue(ps["runway"]["has_key"])
        self.assertFalse(ps["bfl"]["has_key"])
        r = self.lpm("list", "--provider", "nope", "--json")
        self.assertEqual(r.returncode, 6)
        r = self.lpm("list")
        self.assertEqual(r.returncode, 0)
        self.assertIn("own:bfl/flux-dev", r.stdout)


if __name__ == "__main__":
    unittest.main()
