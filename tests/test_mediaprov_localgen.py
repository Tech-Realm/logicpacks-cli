"""lp/mediaprov/localgen against a fake ComfyUI and a fake Automatic1111: detect is fast and returns [] when nothing runs,
public hosts are refused in plain words, the ComfyUI job goes /prompt -> /history -> /view with the built-in txt2img workflow,
A1111 goes /sdapi/v1/txt2img with base64 out, and `python -m lp.mediaprov.localgen` works end to end (exit codes, --json)."""
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp.mediaprov import localgen  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24 + b"fake-png"
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Fake:
    """One fake server; handler(method, path, body) -> (status, bytes|obj)."""

    def __init__(self, handler):
        self.calls = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def _do(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                fake.calls.append((method, self.path, body))
                st, out = handler(method, self.path, body)
                raw = out if isinstance(out, bytes) else json.dumps(out).encode()
                self.send_response(st)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._do("GET")

            def do_POST(self):
                self._do("POST")

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def comfy_handler(ckpts=("sd_xl_base_1.0.safetensors", "v1-5-pruned.safetensors"), new_format=False, polls_before_done=1,
                  fail=None, output=("images", "lpc_00001_.png", PNG)):
    state = {"polls": 0}

    def h(method, path, body):
        u = urllib.parse.urlsplit(path)
        if method == "GET" and u.path == "/object_info/CheckpointLoaderSimple":
            spec = ["COMBO", {"options": list(ckpts)}] if new_format else [list(ckpts), {}]
            return 200, {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": spec}}}}
        if method == "GET" and u.path == "/system_stats":
            return 200, {"system": {"os": "posix"}}
        if method == "POST" and u.path == "/prompt":
            if fail == "refuse":
                return 400, {"error": {"message": "Prompt outputs failed validation"},
                             "node_errors": {"4": {"errors": [{"message": "x", "details": "ckpt_name not in list"}]}}}
            state["wf"] = body["prompt"]
            return 200, {"prompt_id": "p-123", "number": 1, "node_errors": {}}
        if method == "GET" and u.path == "/history/p-123":
            state["polls"] += 1
            if state["polls"] <= polls_before_done:
                return 200, {}
            if fail == "exec":
                return 200, {"p-123": {"outputs": {}, "status": {"status_str": "error", "completed": False, "messages": [
                    ["execution_error", {"exception_message": "CUDA out of memory"}]]}}}
            key, name, _ = output
            return 200, {"p-123": {"outputs": {"9": {key: [{"filename": name, "subfolder": "", "type": "output"}]}},
                                   "status": {"status_str": "success", "completed": True, "messages": []}}}
        if method == "GET" and u.path == "/view":
            q = urllib.parse.parse_qs(u.query)
            if q.get("filename") == [output[1]] and q.get("type") == ["output"]:
                return 200, output[2]
            return 404, b"nope"
        return 404, b"not found"

    h.state = state
    return h


def a1111_handler(models=("sd_xl_base_1.0.safetensors [31e35c80fc]",), with_prefix=False):
    state = {}

    def h(method, path, body):
        if method == "GET" and path == "/sdapi/v1/sd-models":
            return 200, [{"title": t, "model_name": t.split(" ")[0]} for t in models]
        if method == "POST" and path == "/sdapi/v1/txt2img":
            state["body"] = body
            img = base64.b64encode(PNG).decode()
            return 200, {"images": [("data:image/png;base64," + img) if with_prefix else img], "parameters": {}, "info": "{}"}
        return 404, b"{\"detail\":\"Not Found\"}"

    h.state = state
    return h


class Env:
    def __init__(self, **kv):
        self.kv, self.old = kv, {}

    def __enter__(self):
        for k, v in self.kv.items():
            self.old[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        localgen._MODELS = None

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        localgen._MODELS = None


def dead_urls():
    return {"LP_COMFYUI_URL": "http://127.0.0.1:%d" % free_port(), "LP_A1111_URL": "http://127.0.0.1:%d" % free_port()}


class TestCheckUrl(unittest.TestCase):
    def test_private_and_loopback_allowed(self):
        for u in ("http://127.0.0.1:8188", "http://localhost:7860/", "http://[::1]:8188", "http://192.168.1.20:8188",
                  "http://10.0.0.5:7860", "http://172.16.3.4:8188", "http://100.101.102.103:8188", "http://[fd12::5]:8188"):
            self.assertTrue(localgen.check_url(u).startswith("http"), u)
        for u in ("http://gpu-box.local:8188", "http://desk.tail1234.ts.net:8188"):     # names: syntax only, unresolved
            self.assertTrue(localgen.check_url(u, resolve=False).startswith("http"), u)
        self.assertEqual(localgen.check_url("http://LOCALHOST:7860/"), "http://localhost:7860")

    def test_public_refused_in_plain_words(self):
        for u in ("http://8.8.8.8:8188", "https://comfy.example-public.com", "http://169.254.169.254/latest",
                  "http://[2001:4860:4860::8888]:8188", "http://0.0.0.0:8188"):
            with self.assertRaises(localgen.ProviderError) as c:
                localgen.check_url(u)
            msg = str(c.exception)
            self.assertTrue("not on this computer or your private network" in msg or "can't be looked up" in msg, msg)

    def test_bad_shapes(self):
        for u in ("ftp://127.0.0.1", "127.0.0.1:8188", "http://u:p@127.0.0.1:8188", "http://127.0.0.1:8188/?x=1", ""):
            with self.assertRaises(localgen.ProviderError):
                localgen.check_url(u)

    def test_generate_refuses_public_env_url(self):
        with Env(LP_COMFYUI_URL="http://8.8.8.8:8188", LP_A1111_URL=dead_urls()["LP_A1111_URL"]):
            with self.assertRaises(localgen.ProviderError) as c:
                localgen.make("a fox", http=lambda *a: self.fail("no request may be made"))
            self.assertIn("not on this computer or your private network", str(c.exception))
            # and detect never probes it
            self.assertEqual(localgen.detect(http=lambda m, u, h, b, t: self.fail("probed %s" % u)
                                             if "8.8.8.8" in u else (0, b"refused")), [])


class TestDetect(unittest.TestCase):
    def test_nothing_running_is_empty_and_fast(self):
        with Env(**dead_urls()):
            t = time.monotonic()
            self.assertEqual(localgen.detect(), [])
            self.assertLess(time.monotonic() - t, 1.0)
            self.assertEqual(localgen.models(refresh=True), [])
            self.assertEqual([m["id"] for m in localgen.MODELS], ["local:comfyui", "local:a1111"])   # static

    def test_defaults_without_env_are_fast(self):
        with Env(LP_COMFYUI_URL=None, LP_A1111_URL=None):
            t = time.monotonic()
            found = localgen.detect()
            self.assertLess(time.monotonic() - t, 1.5)
            self.assertIsInstance(found, list)

    def test_hanging_server_never_hangs_detect(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(5)                      # accepts the TCP connection, never answers
        try:
            url = "http://127.0.0.1:%d" % s.getsockname()[1]
            with Env(LP_COMFYUI_URL=url, LP_A1111_URL=url):
                t = time.monotonic()
                self.assertEqual(localgen.detect(timeout=0.3), [])
                self.assertLess(time.monotonic() - t, 1.0)
        finally:
            s.close()

    def test_both_found_with_models(self):
        c, a = Fake(comfy_handler()), Fake(a1111_handler())
        try:
            with Env(LP_COMFYUI_URL=c.url, LP_A1111_URL=a.url):
                found = localgen.detect()
                self.assertEqual([s["id"] for s in found], ["comfyui", "a1111"])
                self.assertEqual(found[0]["url"], c.url)
                self.assertEqual(found[0]["models"], ["sd_xl_base_1.0.safetensors", "v1-5-pruned.safetensors"])
                self.assertEqual(found[1]["models"], ["sd_xl_base_1.0.safetensors"])      # no [hash] on the CLI
                live = localgen.models(refresh=True)
                ids = [m["id"] for m in live]
                self.assertIn("local:comfyui/sd_xl_base_1.0.safetensors", ids)
                self.assertIn("local:a1111/sd_xl_base_1.0.safetensors", ids)
                self.assertTrue(all(m["charged_usd"] == 0.0 and m["keys"] == [] for m in live))
                self.assertEqual(localgen.PROVIDER["keys"], [])
        finally:
            c.close()
            a.close()

    def test_new_combo_format_and_a1111_without_api(self):
        c = Fake(comfy_handler(new_format=True))
        no_api = Fake(lambda m, p, b: (404, b"{\"detail\":\"Not Found\"}"))
        try:
            with Env(LP_COMFYUI_URL=c.url, LP_A1111_URL=no_api.url):
                found = localgen.detect()
                self.assertEqual([s["id"] for s in found], ["comfyui"])
                self.assertEqual(found[0]["models"][0], "sd_xl_base_1.0.safetensors")
        finally:
            c.close()
            no_api.close()


class TestGenerate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lg-test-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_comfy_success(self):
        h = comfy_handler(polls_before_done=2)
        c = Fake(h)
        try:
            with Env(LP_COMFYUI_URL=c.url, LP_A1111_URL=dead_urls()["LP_A1111_URL"]):
                seen = []
                r = localgen.make("a red fox in snow", out=os.path.join(self.tmp, "fox"), seed=42, ratio="16:9",
                                      poll=0.01, on_progress=seen.append)
            self.assertEqual(r["file"], os.path.join(self.tmp, "fox.png"))
            with open(r["file"], "rb") as f:
                self.assertEqual(f.read(), PNG)
            self.assertEqual((r["model"], r["server"], r["charged_usd"], r["kind"], r["mime"]),
                             ("local:comfyui/sd_xl_base_1.0.safetensors", "comfyui", 0.0, "image", "image/png"))
            wf = h.state["wf"]
            self.assertEqual(wf["4"]["inputs"]["ckpt_name"], "sd_xl_base_1.0.safetensors")
            self.assertEqual(wf["6"]["inputs"]["text"], "a red fox in snow")
            self.assertEqual(wf["3"]["inputs"]["seed"], 42)
            w, hh = wf["5"]["inputs"]["width"], wf["5"]["inputs"]["height"]
            self.assertTrue(w > hh and w % 64 == 0 and hh % 64 == 0, (w, hh))       # XL edge 1024, 16:9
            self.assertEqual(h.state["polls"], 3)
            self.assertEqual([s["state"] for s in seen][0], "started")
            self.assertEqual(seen[-1]["state"], "done")
            self.assertFalse(os.path.exists(r["file"] + ".part"))
        finally:
            c.close()

    def test_comfy_pick_checkpoint_and_errors(self):
        h = comfy_handler()
        c = Fake(h)
        try:
            with Env(LP_COMFYUI_URL=c.url, LP_A1111_URL=dead_urls()["LP_A1111_URL"]):
                r = localgen.make("x", model="v1-5-pruned.safetensors", out=os.path.join(self.tmp, "a.png"), poll=0.01)
                self.assertEqual(r["model"], "local:comfyui/v1-5-pruned.safetensors")
                self.assertEqual((r["width"], r["height"]), (512, 512))                  # SD 1.5 default edge
                with self.assertRaises(localgen.ProviderError) as e:
                    localgen.make("x", model="local:comfyui/missing.ckpt", poll=0.01)
                self.assertIn("no checkpoint", str(e.exception))
                with self.assertRaises(localgen.ProviderError) as e:
                    localgen.make("x", model="local:a1111", poll=0.01)
                self.assertIn("does not answer", str(e.exception))
                self.assertEqual(e.exception.exit, localgen.NO_SERVER_EXIT)
                with self.assertRaises(localgen.ProviderError) as e:
                    localgen.make("x", kind="video", poll=0.01)
                self.assertIn("workflow", str(e.exception))
                with self.assertRaises(localgen.ProviderError):
                    localgen.make("  ")
        finally:
            c.close()

    def test_comfy_refused_and_exec_error_and_timeout(self):
        for fail, words in (("refuse", "ckpt_name not in list"), ("exec", "CUDA out of memory")):
            c = Fake(comfy_handler(fail=fail))
            try:
                with Env(LP_COMFYUI_URL=c.url, LP_A1111_URL=dead_urls()["LP_A1111_URL"]):
                    with self.assertRaises(localgen.ProviderError) as e:
                        localgen.make("x", out=os.path.join(self.tmp, "x.png"), poll=0.01)
                    self.assertIn(words, str(e.exception))
            finally:
                c.close()
        c = Fake(comfy_handler(polls_before_done=10 ** 6))
        try:
            with Env(LP_COMFYUI_URL=c.url, LP_A1111_URL=dead_urls()["LP_A1111_URL"]):
                t = time.monotonic()
                with self.assertRaises(localgen.ProviderError) as e:
                    localgen.make("x", timeout=0.3, poll=0.05)
                self.assertIn("did not finish", str(e.exception))
                self.assertLess(time.monotonic() - t, 3)
        finally:
            c.close()

    def test_comfy_video_workflow(self):
        h = comfy_handler(output=("gifs", "lpc_vid_00001.mp4", MP4))
        c = Fake(h)
        wf = {"1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "{{ckpt}}"}},
              "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "cinematic, {{prompt}}", "clip": ["1", 1]}},
              "3": {"class_type": "KSampler", "inputs": {"seed": "{{seed}}"}},
              "4": {"class_type": "VHS_VideoCombine", "inputs": {"frame_rate": 8}}}
        path = os.path.join(self.tmp, "wf.json")
        with open(path, "w") as f:
            json.dump(wf, f)
        try:
            with Env(LP_COMFYUI_URL=c.url, LP_A1111_URL=dead_urls()["LP_A1111_URL"]):
                r = localgen.make("waves at dusk", kind="video", workflow=path, seed=7,
                                      out=os.path.join(self.tmp, "waves"), poll=0.01)
            self.assertEqual((r["kind"], r["ext"], r["file"]), ("video", "mp4", os.path.join(self.tmp, "waves.mp4")))
            sent = h.state["wf"]
            self.assertEqual(sent["2"]["inputs"]["text"], "cinematic, waves at dusk")
            self.assertEqual(sent["3"]["inputs"]["seed"], 7)                            # stays a number
            self.assertEqual(sent["1"]["inputs"]["ckpt_name"], "sd_xl_base_1.0.safetensors")
            with self.assertRaises(localgen.ProviderError):
                localgen.make("x", workflow={"nodes": [], "links": []})              # UI graph, not API format
        finally:
            c.close()

    def test_a1111_success(self):
        h = a1111_handler(with_prefix=True)
        a = Fake(h)
        try:
            with Env(LP_COMFYUI_URL=dead_urls()["LP_COMFYUI_URL"], LP_A1111_URL=a.url):
                r = localgen.make("a lighthouse", out=os.path.join(self.tmp, "l.png"), size="768x512", seed=5,
                                      negative="blurry", steps=12)
            with open(r["file"], "rb") as f:
                self.assertEqual(f.read(), PNG)
            self.assertEqual((r["server"], r["model"], r["charged_usd"]),
                             ("a1111", "local:a1111/sd_xl_base_1.0.safetensors", 0.0))
            b = h.state["body"]
            self.assertEqual((b["prompt"], b["negative_prompt"], b["width"], b["height"], b["seed"], b["steps"]),
                             ("a lighthouse", "blurry", 768, 512, 5, 12))
            self.assertEqual(b["override_settings"], {"sd_model_checkpoint": "sd_xl_base_1.0.safetensors [31e35c80fc]"})
        finally:
            a.close()

    def test_no_server_says_so(self):
        with Env(**dead_urls()):
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.make("x")
            self.assertIn("no local image server answers", str(e.exception))
            self.assertEqual(e.exception.exit, localgen.NO_SERVER_EXIT)

    def test_dims(self):
        self.assertEqual(localgen.dims("1024x768"), (1024, 768))
        self.assertEqual(localgen.dims("2K"), (2048, 2048))
        self.assertEqual(localgen.dims(None, "1:1", "flux1-dev.safetensors"), (1024, 1024))
        w, h = localgen.dims(None, "9:16", "sdxl")
        self.assertTrue(h > w)
        for bad in ("huge", "10x10", "99999x5"):
            with self.assertRaises(localgen.ProviderError):
                localgen.dims(bad)
        with self.assertRaises(localgen.ProviderError):
            localgen.dims(None, "wide")


def stub(handler):
    """An in-process transport in the shared contract shape: http(method, url, headers, body, timeout) -> (status, bytes)."""
    calls = []

    def http(method, url, headers, body, timeout):
        u = urllib.parse.urlsplit(url)
        path = u.path + ("?" + u.query if u.query else "")
        b = json.loads(body) if body else None
        calls.append((method, path, b))
        st, out = handler(method, path, b)
        return st, (out if isinstance(out, bytes) else json.dumps(out).encode())

    http.calls = calls
    return http


class TestContract(unittest.TestCase):
    """The shared lp/mediaprov shape the 7 own-key adapters use: generate(model, prompt, opts, key) -> {files, job}."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lg-contract-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_generate_contract_shape(self):
        h = comfy_handler()
        env = {"LP_COMFYUI_URL": "http://127.0.0.1:8188", "LP_A1111_URL": "http://127.0.0.1:7860"}
        http = stub(h)
        with Env(**env):
            r = localgen.generate("local:comfyui/v1-5-pruned", "a red fox", {"seed": 3, "out_dir": self.tmp, "poll": 0},
                                  None, http=http, sleep=lambda s: None)
        self.assertEqual(r["job"], "p-123")
        self.assertEqual(r["model"], "local:comfyui/v1-5-pruned.safetensors")
        self.assertEqual(len(r["files"]), 1)
        f = r["files"][0]
        self.assertEqual((f["kind"], f["mime"], f["bytes"]), ("image", "image/png", len(PNG)))
        self.assertEqual(os.path.dirname(f["path"]), self.tmp)
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), PNG)
        self.assertEqual(h.state["wf"]["6"]["inputs"]["text"], "a red fox")        # the prompt is the prompt, not the model
        self.assertEqual(h.state["wf"]["4"]["inputs"]["ckpt_name"], "v1-5-pruned.safetensors")
        self.assertIsInstance(localgen.MODELS, list)
        self.assertTrue(all(m["id"].startswith("local:") for m in localgen.MODELS))

    def test_contract_errors_have_string_codes(self):
        with Env(LP_COMFYUI_URL="http://127.0.0.1:8188", LP_A1111_URL="http://127.0.0.1:7860"):
            dead = stub(lambda m, p, b: (0, b"connection refused"))
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate(None, "x", {"out_dir": self.tmp}, None, http=dead)
            self.assertEqual((e.exception.code, e.exception.exit), ("provider", 3))
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate(None, "  ", {}, None, http=dead)
            self.assertEqual((e.exception.code, e.exception.exit), ("bad_input", 2))
            raising = stub(lambda m, p, b: (_ for _ in ()).throw(OSError("boom")))
            with self.assertRaises(localgen.ProviderError) as e:                 # OSError from a transport is no server
                localgen.generate(None, "x", {"out_dir": self.tmp}, None, http=raising)
            self.assertEqual(e.exception.code, "provider")
            self.assertEqual(localgen.ProviderError("weird", "m").code, "provider")

    def test_comfy_dies_mid_job_stops_soon_and_says_so(self):
        h = comfy_handler(polls_before_done=10 ** 6)

        def handler(m, p, b):
            if p.startswith("/history/"):
                return 0, b"connection refused"
            return h(m, p, b)
        http = stub(handler)
        with Env(LP_COMFYUI_URL="http://127.0.0.1:8188", LP_A1111_URL="http://127.0.0.1:7860"):
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate(None, "x", {"out_dir": self.tmp, "poll": 1}, None, http=http, sleep=lambda s: None,
                                  timeout=600)
        self.assertIn("stopped answering", str(e.exception))
        self.assertEqual(e.exception.job, "p-123")
        self.assertEqual(sum(1 for c in http.calls if c[1].startswith("/history/")), localgen.MAX_DEAD_POLLS)

    def test_fake_sleep_counts_toward_timeout(self):
        h = comfy_handler(polls_before_done=10 ** 6)
        with Env(LP_COMFYUI_URL="http://127.0.0.1:8188", LP_A1111_URL="http://127.0.0.1:7860"):
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate(None, "x", {"out_dir": self.tmp, "poll": 10}, None, http=stub(h),
                                  sleep=lambda s: None, timeout=60)
        self.assertEqual(e.exception.code, "timeout")

    def test_odd_history_shapes_never_crash(self):
        shapes = iter([{"p-123": {"status": "running", "outputs": []}}, {"p-123": {"status": None, "outputs": 5}},
                       {"p-123": {"outputs": {"9": {"images": "nope"}}, "status": {"messages": 3}}}])

        def handler(m, p, b):
            if p.startswith("/history/"):
                try:
                    return 200, next(shapes)
                except StopIteration:
                    return 200, {}
            return comfy_handler()(m, p, b)
        with Env(LP_COMFYUI_URL="http://127.0.0.1:8188", LP_A1111_URL="http://127.0.0.1:7860"):
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate(None, "x", {"out_dir": self.tmp, "poll": 1}, None, http=stub(handler),
                                  sleep=lambda s: None, timeout=5)
        self.assertEqual(e.exception.code, "timeout")

    def test_a1111_matches_filename_stem_and_model_name(self):
        title = "v1-5-pruned-emaonly.safetensors [6ce0161689]"
        h = a1111_handler(models=("sd_xl_base_1.0.safetensors [31e35c80fc]", title))
        with Env(LP_COMFYUI_URL="http://127.0.0.1:8188", LP_A1111_URL="http://127.0.0.1:7860"):
            for asked in ("v1-5-pruned-emaonly.safetensors", "local:a1111/v1-5-pruned-emaonly", title,
                          "local:a1111/" + title, "V1-5-PRUNED-EMAONLY"):
                def http(method, url, headers, body, timeout):
                    if ":8188" in url:
                        return 0, b"refused"
                    return stub(h)(method, url, headers, body, timeout)
                r = localgen.generate(asked, "x", {"out_dir": self.tmp}, None, http=http)
                self.assertEqual(h.state["body"]["override_settings"], {"sd_model_checkpoint": title}, asked)
                self.assertEqual(r["model"], "local:a1111/v1-5-pruned-emaonly.safetensors")
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate("local:a1111/nothing-like-it", "x", {"out_dir": self.tmp}, None, http=http)
            self.assertEqual(e.exception.code, "bad_input")

    def test_server_model_names_cannot_inject_escapes(self):
        evil = "evil\x1b]0;PWNED\x07\x1b[2J.safetensors [abcdef1234]"
        h = a1111_handler(models=(evil,))

        def http(method, url, headers, body, timeout):
            if ":8188" in url:
                return 0, b"refused"
            return stub(h)(method, url, headers, body, timeout)
        with Env(LP_COMFYUI_URL="http://127.0.0.1:8188", LP_A1111_URL="http://127.0.0.1:7860"):
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate("local:a1111/other", "x", {"out_dir": self.tmp}, None, http=http)
            self.assertNotIn("\x1b", str(e.exception))
            self.assertNotIn("\x07", str(e.exception))
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.generate("other", "x", {"out_dir": self.tmp}, None, http=http)
            self.assertNotIn("\x1b", str(e.exception))


class TestPrivateOnly(unittest.TestCase):
    def setUp(self):
        localgen._ADDR_CACHE.clear()

    def tearDown(self):
        localgen._ADDR_CACHE.clear()

    def test_metadata_and_broadcast_refused(self):
        for u in ("http://metadata.google.internal", "http://255.255.255.255:8188", "http://192.0.2.10:8188",
                  "http://198.18.0.1:8188", "http://0.1.2.3:8188", "http://[fe80::1]:8188"):
            for resolve in (True, False):
                with self.assertRaises(localgen.ProviderError, msg=u):
                    localgen.check_url(u, resolve=resolve)

    def test_private_suffix_names_are_resolved_and_checked(self):
        old = localgen._lookup
        try:
            localgen._lookup = lambda host, timeout=2.0: ["169.254.169.254"]
            with self.assertRaises(localgen.ProviderError):
                localgen.check_url("http://gpu.lan:8188")
            localgen._ADDR_CACHE.clear()
            localgen._lookup = lambda host, timeout=2.0: ["192.168.1.9", "8.8.8.8"]
            with self.assertRaises(localgen.ProviderError):                        # one public answer is enough to refuse
                localgen.check_url("http://box.local:8188")
            localgen._ADDR_CACHE.clear()
            localgen._lookup = lambda host, timeout=2.0: ["100.70.1.2"]
            self.assertEqual(localgen.check_url("http://desk.tail1234.ts.net:8188"), "http://desk.tail1234.ts.net:8188")
        finally:
            localgen._lookup = old

    def test_lookup_has_a_time_limit(self):
        old = socket.getaddrinfo
        try:
            socket.getaddrinfo = lambda *a, **k: time.sleep(5)
            t = time.monotonic()
            with self.assertRaises(OSError):
                localgen._lookup("never-resolves.example", timeout=0.2)
            self.assertLess(time.monotonic() - t, 1.5)
        finally:
            socket.getaddrinfo = old

    def test_requests_connect_to_the_checked_address(self):
        """No second DNS lookup between the check and the connection: the name is pinned to what was checked."""
        seen = {}

        def handler(m, p, b):
            return 200, {"ok": True}
        f = Fake(handler)
        orig = f.srv.RequestHandlerClass._do

        def spy(self, method):
            seen["host"] = self.headers.get("Host")
            return orig(self, method)
        f.srv.RequestHandlerClass._do = spy
        old = localgen._lookup
        try:
            localgen._lookup = lambda host, timeout=2.0: ["127.0.0.1"]
            port = f.srv.server_address[1]
            st, raw = localgen._http("GET", "http://pinned-box.lan:%d/x?y=1" % port)
            self.assertEqual((st, json.loads(raw)), (200, {"ok": True}))
            self.assertEqual(seen["host"], "pinned-box.lan:%d" % port)
            self.assertEqual(f.calls[-1][1], "/x?y=1")
            localgen._ADDR_CACHE.clear()
            localgen._lookup = lambda host, timeout=2.0: ["8.8.8.8"]
            st, raw = localgen._http("GET", "http://pinned-box.lan:%d/x" % port)
            self.assertEqual(st, 0)
            self.assertIn(b"not on this computer", raw)
        finally:
            localgen._lookup = old
            f.close()


class TestFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lg-files-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_names_never_collide(self):
        seen = set()
        for _ in range(5):
            p = localgen._out_path(None, self.tmp, "image", "png", False)
            self.assertNotIn(p, seen)
            open(p, "wb").close()
            seen.add(p)

    def test_existing_out_refused_unless_overwrite(self):
        p = os.path.join(self.tmp, "a.png")
        open(p, "wb").close()
        with self.assertRaises(localgen.ProviderError) as e:
            localgen._out_path(p, None, "image", "png", False)
        self.assertIn("already exists", str(e.exception))
        self.assertEqual(localgen._out_path(p, None, "image", "png", True), p)

    def test_failed_save_leaves_no_part_file(self):
        target = os.path.join(self.tmp, "gone", "a.png")
        with self.assertRaises(localgen.ProviderError) as e:
            localgen._save(target, b"x")
        self.assertIn("could not save", str(e.exception))
        d = os.path.join(self.tmp, "d")
        os.mkdir(d)
        target = os.path.join(d, "a.png")
        os.mkdir(target)                                   # os.replace onto a folder fails after the .part is written
        with self.assertRaises(localgen.ProviderError):
            localgen._save(target, b"x")
        self.assertFalse(os.path.exists(target + ".part"))

    def test_steps_zero_and_bad_numbers_refused(self):
        for kw in ({"steps": 0}, {"steps": 151}, {"seed": "abc"}):
            with self.assertRaises(localgen.ProviderError) as e:
                localgen.make("x", http=lambda *a: self.fail("no request"), **kw)
            self.assertEqual(e.exception.exit, 2, kw)

    def test_video_without_workflow_is_usage_before_detect(self):
        with self.assertRaises(localgen.ProviderError) as e:
            localgen.make("x", kind="video", http=lambda *a: self.fail("no request"))
        self.assertEqual(e.exception.exit, 2)

    def test_main_never_prints_a_traceback(self):
        import contextlib
        import io
        old = localgen.make
        try:
            def boom(*a, **k):
                raise TypeError("'int' object is not iterable")
            localgen.make = boom
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = localgen.main(["gen", "x", "--json"])
            d = json.loads(buf.getvalue())
            self.assertEqual((code, d["ok"], d["exit"]), (1, False, 1))
            self.assertIn("not iterable", d["error"])
        finally:
            localgen.make = old


class TestCommandEndToEnd(unittest.TestCase):
    """Runs the real `python -m lp.mediaprov.localgen` in a new process against the fake servers."""

    def run_cmd(self, args, env):
        e = dict(os.environ, PYTHONPATH=ROOT, **env)
        return subprocess.run([sys.executable, "-m", "lp.mediaprov.localgen"] + args, cwd=self.tmp, env=e,
                              capture_output=True, text=True, timeout=60)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lg-e2e-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_detect_and_gen(self):
        dead = dead_urls()
        p = self.run_cmd(["detect", "--json"], dead)
        self.assertEqual(p.returncode, 3, p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual((d["ok"], d["servers"], d["exit"]), (False, [], 3))
        p = self.run_cmd(["gen", "x", "--json"], dead)
        self.assertEqual(p.returncode, 3)
        self.assertIn("no local image server answers", json.loads(p.stdout)["error"])
        p = self.run_cmd(["gen", "x"], {"LP_COMFYUI_URL": "http://8.8.8.8:8188", "LP_A1111_URL": dead["LP_A1111_URL"]})
        self.assertEqual(p.returncode, 2)
        self.assertIn("not on this computer or your private network", p.stderr)
        c = Fake(comfy_handler())
        try:
            env = {"LP_COMFYUI_URL": c.url, "LP_A1111_URL": dead["LP_A1111_URL"]}
            p = self.run_cmd(["detect"], env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("ComfyUI", p.stdout)
            p = self.run_cmd(["gen", "a red fox", "-o", "fox.png", "--json", "--seed", "1"], env)
            self.assertEqual(p.returncode, 0, p.stderr)
            d = json.loads(p.stdout)
            self.assertTrue(d["ok"])
            self.assertEqual(os.path.realpath(d["file"]), os.path.realpath(os.path.join(self.tmp, "fox.png")))
            with open(d["file"], "rb") as f:
                self.assertEqual(f.read(), PNG)
        finally:
            c.close()
        p = self.run_cmd([], dead)
        self.assertEqual(p.returncode, 2)


    def test_agent_friendly_errors(self):
        dead = dead_urls()
        a = Fake(a1111_handler(models=("evil\x1b]0;PWNED\x07\x1b[2J.safetensors [abcdef1234]",)))
        try:
            env = {"LP_COMFYUI_URL": dead["LP_COMFYUI_URL"], "LP_A1111_URL": a.url}
            p = self.run_cmd(["gen", "fox", "-o", "/nonexistent_dir_xyz/a.png", "--json"], env)
            self.assertEqual(p.returncode, 2, p.stderr)
            d = json.loads(p.stdout)
            self.assertEqual((d["ok"], d["code"], d["exit"]), (False, "bad_input", 2))
            self.assertIn("does not exist", d["error"])
            self.assertNotIn("Traceback", p.stderr)
            p = self.run_cmd(["detect"], env)                                     # human output: no raw escapes
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn("\x1b", p.stdout)
            self.assertNotIn("\x07", p.stdout)
            self.assertIn("evil", p.stdout)
            p = self.run_cmd(["gen", "fox", "-m", "local:a1111/missing"], env)
            self.assertEqual(p.returncode, 2)
            self.assertNotIn("\x1b", p.stderr)
            p = self.run_cmd(["gen", "fox", "-o", "one.png", "--json"], env)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            p = self.run_cmd(["gen", "fox", "-o", "one.png", "--json"], env)      # no silent overwrite
            self.assertEqual(json.loads(p.stdout)["exit"], 2)
            p = self.run_cmd(["gen", "fox", "-o", "one.png", "--json", "--force"], env)
            self.assertEqual(p.returncode, 0, p.stdout)
        finally:
            a.close()
        for args in (["gen", "x", "--json", "--size", "huge"], ["gen", "x", "--json", "--ratio", "wide"],
                     ["gen", "x", "--json", "--steps", "0"], ["gen", "--json"], ["gen", "x", "--json", "--seed", "abc"],
                     ["bogus", "--json"], ["gen", "x", "--video", "--json"]):
            p = self.run_cmd(args, dead)
            self.assertEqual(p.returncode, 2, (args, p.stdout, p.stderr))
            d = json.loads(p.stdout)
            self.assertEqual((d["ok"], d["exit"]), (False, 2), args)
        p = self.run_cmd(["detect", "--json"], {"LP_COMFYUI_URL": "http://8.8.8.8:8188", "LP_A1111_URL": dead["LP_A1111_URL"]})
        self.assertEqual(p.returncode, 3)
        d = json.loads(p.stdout)
        self.assertFalse(d["ok"])
        self.assertEqual([r["server"] for r in d["refused"]], ["comfyui"])
        self.assertIn("not on this computer", d["refused"][0]["error"])

if __name__ == "__main__":
    unittest.main()
