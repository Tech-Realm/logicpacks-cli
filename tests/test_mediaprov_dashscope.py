"""lp/mediaprov/dashscope.py: Alibaba Wan images/videos with your own DashScope key, against tests/fakes/fake_media_dashscope.py
(a real local HTTP server playing the async task API). Real urllib transport, no network, no real key."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import shutil
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract  # noqa: E402
from lp.mediaprov import dashscope as ds  # noqa: E402
from tests.fakes.fake_media_dashscope import FakeDashScope, PNG, KEY  # noqa: E402

CLEAN_ENV = {k: "" for k in ("LP_MEDIAPROV_DASHSCOPE_BASE", "DASHSCOPE_BASE_HTTP_API_URL", "DASHSCOPE_REGION",
                             "LP_MEDIAPROV_DASHSCOPE_REGION", "DASHSCOPE_API_KEY")}


class _Fake(unittest.TestCase):
    def setUp(self):
        self.fake = FakeDashScope().start()
        self.addCleanup(self.fake.close)
        env = dict(CLEAN_ENV, LP_MEDIAPROV_DASHSCOPE_BASE=self.fake.base)
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.tmp = tempfile.mkdtemp(prefix="lp-ds-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sleeps = []

    def gen(self, model="own:dashscope/wan2.2-t2i-flash", prompt="a red fox in snow", opts=None, key=KEY, **kw):
        kw.setdefault("sleep", self.sleeps.append)
        return ds.generate(model, prompt, dict({"poll_every": 1}, **(opts or {})), key, **kw)

    def err(self, *a, **kw):
        with self.assertRaises(ds.ProviderError) as c:
            self.gen(*a, **kw)
        e = c.exception
        self.assertNotIn(KEY, json.dumps(e.to_dict()))
        self.assertNotIn(KEY, str(e))
        return e


class TaskFlow(_Fake):
    def test_image_pending_running_succeeded(self):
        r = self.gen(opts={"out_dir": self.tmp, "n": 2, "size": "1024x768", "seed": 7, "negative_prompt": "blurry"})
        self.assertEqual(r["job"]["status"], "SUCCEEDED")
        self.assertEqual(r["job"]["polls"], 3)                     # create -> PENDING -> RUNNING -> SUCCEEDED
        self.assertEqual(len(r["files"]), 2)
        for f in r["files"]:
            self.assertEqual(f["kind"], "image")
            self.assertEqual(f["mime"], "image/png")
            with open(f["path"], "rb") as fh:
                self.assertEqual(fh.read(), PNG)
            self.assertTrue(f["path"].startswith(self.tmp))
        posts = self.fake.creates()
        self.assertEqual(len(posts), 1)
        method, path, auth, async_h, body = posts[0]
        self.assertEqual(path, "/api/v1/services/aigc/text2image/image-synthesis")
        self.assertEqual(auth, "Bearer <ok>")
        self.assertEqual(async_h, "enable")
        self.assertEqual(body["model"], "wan2.2-t2i-flash")
        self.assertEqual(body["input"], {"prompt": "a red fox in snow", "negative_prompt": "blurry"})
        self.assertEqual(body["parameters"], {"size": "1024*768", "n": 2, "seed": 7, "watermark": False})
        self.assertEqual(self.sleeps, [1.0, 1.0, 1.0])
        # downloads carry no key; polls do
        for m, p, a, _, _ in self.fake.requests:
            if p.startswith("/files/"):
                self.assertIsNone(a)
            elif p.startswith("/api/v1/tasks/"):
                self.assertEqual(a, "Bearer <ok>")

    def test_image_without_out_dir_gives_urls(self):
        r = self.gen()
        self.assertEqual(len(r["files"]), 1)
        self.assertTrue(r["files"][0]["url"].startswith(self.fake.root + "/files/"))
        self.assertNotIn("path", r["files"][0])
        self.assertFalse([p for p in self.fake.paths() if p.startswith("/files/")])
        self.assertEqual(r["job"]["usage"], {"image_count": 1})

    def test_text_to_video(self):
        r = self.gen("wan2.2-t2v-plus", "waves at dusk", {"out_dir": self.tmp, "size": "9:16"})
        self.assertEqual(r["files"][0]["kind"], "video")
        self.assertEqual(r["files"][0]["mime"], "video/mp4")
        self.assertTrue(os.path.getsize(r["files"][0]["path"]) > 0)
        body = self.fake.creates()[0][4]
        self.assertEqual(self.fake.creates()[0][1], "/api/v1/services/aigc/video-generation/video-synthesis")
        self.assertEqual(body["parameters"]["size"], "1080*1920")
        self.assertEqual(body["parameters"]["duration"], 5)
        self.assertNotIn("img_url", body["input"])

    def test_image_to_video_local_file_as_data_url(self):
        img = os.path.join(self.tmp, "first.png")
        with open(img, "wb") as f:
            f.write(PNG)
        r = self.gen("dashscope/wanx2.1-i2v-turbo", "the fox runs",
                     {"image": img, "resolution": "480p", "duration": 3, "out_dir": self.tmp})
        self.assertEqual(r["job"]["api"], "i2v")
        body = self.fake.creates()[0][4]
        self.assertEqual(body["input"]["img_url"], "data:image/png;base64," + base64.b64encode(PNG).decode())
        self.assertEqual(body["parameters"]["resolution"], "480P")
        self.assertEqual(body["parameters"]["duration"], 3)
        self.assertNotIn(img, json.dumps(body))

    def test_image_to_video_https_link_passes_through(self):
        self.gen("wan2.2-i2v-flash", "", {"image": "https://example.com/a.png"})
        self.assertEqual(self.fake.creates()[0][4]["input"], {"img_url": "https://example.com/a.png"})

    def test_failed_task_plain_provider_error_keeps_job(self):
        self.fake.plan(statuses=["RUNNING", "FAILED"], fail=("InternalError.Algo", "the model crashed"))
        e = self.err()
        self.assertEqual(e.code, "provider")
        self.assertIn("InternalError.Algo", e.message)
        self.assertEqual(e.job["status"], "FAILED")
        self.assertTrue(e.job["id"])
        self.assertEqual(len(self.fake.creates()), 1)             # never resubmitted

    def test_failed_data_inspection_is_refused(self):
        self.fake.plan(statuses=["RUNNING", "FAILED"], fail=("DataInspectionFailed", "Output data may contain "
                                                                                      "inappropriate content."))
        e = self.err()
        self.assertEqual(e.code, "refused")
        self.assertEqual(e.job["error"], "DataInspectionFailed")
        me = contract.error_from(e, "dashscope", "own:dashscope/wan2.2-t2i-flash", [KEY])
        self.assertEqual((me.code, me.exit_code), ("refused", 1))
        self.assertEqual(me.job, e.job["id"])

    def test_failed_throttling_is_quota(self):
        self.fake.plan(statuses=["FAILED"], fail=("Throttling.AllocationQuota", "quota used up"))
        self.assertEqual(self.err().code, "quota")

    def test_image_result_with_code_only_is_refused(self):
        self.fake.plan(result_codes=["DataInspectionFailed"])
        e = self.err()
        self.assertEqual(e.code, "refused")
        self.assertEqual(e.job["skipped"], ["DataInspectionFailed"])

    def test_partial_image_results_keep_the_good_one(self):
        self.fake.plan(result_codes=["DataInspectionFailed"])
        r = self.gen(opts={"n": 2, "out_dir": self.tmp})
        self.assertEqual(len(r["files"]), 1)
        self.assertEqual(r["job"]["skipped"], ["DataInspectionFailed"])

    def test_canceled_and_unknown(self):
        self.fake.plan(statuses=["CANCELED"])
        self.assertEqual(self.err().code, "provider")
        self.fake.plan(statuses=["UNKNOWN"])
        e = self.err()
        self.assertIn("no longer knows", e.message)

    def test_timeout_keeps_task(self):
        clock = [0.0]

        def sleep(s):
            clock[0] += s
        self.fake.plan(statuses=["RUNNING"])
        e = self.err(opts={"poll_every": 10}, timeout=25, sleep=sleep, now=lambda: clock[0])
        self.assertEqual(e.code, "timeout")
        self.assertEqual(e.job["status"], "RUNNING")
        self.assertEqual(e.job["polls"], 3)
        self.assertEqual(contract.error_from(e, "dashscope").exit_code, 11)

    def test_poll_blips_are_retried_create_is_not(self):
        self.fake.plan(poll_errors=[500, 503])
        r = self.gen()
        self.assertEqual(r["job"]["status"], "SUCCEEDED")
        self.assertEqual(len(self.fake.creates()), 1)

    def test_succeeded_video_without_url(self):
        self.fake.plan(video_url=False)
        e = self.err("wan2.2-t2v-plus")
        self.assertEqual(e.code, "provider")
        self.assertIn("gave no video", e.message)

    def test_expired_download(self):
        self.fake.plan(file_status=404)
        e = self.err(opts={"out_dir": self.tmp})
        self.assertEqual(e.code, "provider")
        self.assertIn("24 h", e.message)
        self.assertTrue(e.job["urls"])

    def test_download_not_an_image(self):
        self.fake.plan(file_body=b"<html>nope</html>")
        e = self.err(opts={"out_dir": self.tmp})
        self.assertIn("not an image", e.message)


class SubmitErrors(_Fake):
    def test_invalid_api_key_is_auth(self):
        e = self.err(key="sk-wrongwrongwrong123456")  # gitleaks:allow (made-up test value)  # lp-scan: allow (made-up test value)
        self.assertEqual(e.code, "auth")
        self.assertEqual(e.status, 401)
        self.assertIn("InvalidApiKey", e.message)
        self.assertIn("region", e.message)
        self.assertNotIn("sk-wrongwrongwrong123456", e.message)  # lp-scan: allow (made-up test value)
        self.assertEqual(contract.error_from(e, "dashscope").exit_code, 13)

    def test_data_inspection_on_submit_is_refused(self):
        self.fake.plan(submit_error=(400, "DataInspectionFailed", "Input data may contain inappropriate content."))
        e = self.err()
        self.assertEqual((e.code, e.status), ("refused", 400))

    def test_throttling_is_quota(self):
        self.fake.plan(submit_error=(429, "Throttling.RateQuota", "Requests rate limit exceeded"))
        e = self.err()
        self.assertEqual(e.code, "quota")
        self.assertEqual(contract.error_from(e, "dashscope").exit_code, 7)

    def test_arrearage_is_quota(self):
        self.fake.plan(submit_error=(400, "Arrearage", "Access denied, please make sure your account is in good standing."))
        self.assertEqual(self.err().code, "quota")

    def test_access_denied_is_auth(self):
        self.fake.plan(submit_error=(403, "AccessDenied.Unpurchased", "not purchased"))
        self.assertEqual(self.err().code, "auth")

    def test_invalid_parameter_is_bad_input(self):
        self.fake.plan(submit_error=(400, "InvalidParameter", "size is invalid"))
        self.assertEqual(self.err().code, "bad_input")

    def test_model_not_found(self):
        self.fake.plan(submit_error=(404, "ModelNotFound", "Model not exist."))
        self.assertEqual(self.err().code, "not_found")

    def test_server_error_not_retried_on_create(self):
        self.fake.plan(submit_error=(500, "InternalError", "boom"))
        e = self.err()
        self.assertEqual(e.code, "provider")
        self.assertEqual(len(self.fake.creates()), 1)

    def test_redirect_never_followed_with_key(self):
        self.fake.plan(redirect=True)
        e = self.err()
        self.assertEqual(e.code, "provider")
        self.assertIn("redirect", e.message)

    def test_server_echoing_the_key_is_scrubbed(self):
        self.fake.plan(submit_error=(400, "InvalidParameter", "bad header Bearer %s here" % KEY))
        e = self.err()
        self.assertNotIn(KEY[5:20], e.message)

    def test_unreachable_is_network(self):
        self.fake.close()
        e = self.err()
        self.assertEqual(e.code, "network")


class Checks(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, CLEAN_ENV)
        p.start()
        self.addCleanup(p.stop)

    def bad(self, model, prompt, opts, code="bad_input"):
        calls = []
        with self.assertRaises(ds.ProviderError) as c:
            ds.generate(model, prompt, opts, KEY, http=lambda *a: calls.append(a) or (200, b"{}"))
        self.assertEqual(c.exception.code, code)
        self.assertEqual(calls, [])                                # nothing sent before the checks pass
        return c.exception

    def test_option_checks_before_any_call(self):
        self.bad("wan2.2-t2i-flash", "", {})
        self.bad("wan2.2-t2i-flash", "x" * 801, {})
        self.bad("wan2.2-t2i-flash", "x", {"size": "4000*4000"})
        self.bad("wan2.2-t2i-flash", "x", {"n": 5})
        self.bad("wan2.2-t2i-flash", "x", {"n": "two"})
        self.bad("wan2.2-t2i-flash", "x", {"seed": -1})
        self.bad("wan2.2-t2i-flash", "x", {"image": "https://e.com/a.png"})
        self.bad("wan2.2-t2i-flash", "x", {"prompt_extend": "maybe"})
        self.bad("wan2.2-t2v-plus", "x", {"size": "1280*720"})
        self.bad("wan2.2-t2v-plus", "x", {"duration": 10})
        self.bad("wan2.2-t2v-plus", "x", {"image": "https://e.com/a.png"})
        self.bad("wan2.2-i2v-plus", "x", {})
        self.bad("wan2.2-i2v-plus", "x", {"image": "http://e.com/a.png"})
        self.bad("wan2.2-i2v-plus", "x", {"image": "/no/such/file.png"})
        self.bad("wan2.2-i2v-plus", "x", {"image": "https://e.com/a.png", "resolution": "720P"})
        self.bad("wan2.2-i2v-plus", "x", {"image": "data:text/html;base64,PGI+"})
        self.bad("wan2.2-t2i-flash", "x", {"poll_every": "soon"})
        self.bad("wan9-nope", "x", {}, code="not_found")

    def test_out_dir_checked_before_paid_task(self):
        d = tempfile.mkdtemp(prefix="lp-ds-ro-")
        self.addCleanup(shutil.rmtree, d, True)
        blocker = os.path.join(d, "file")
        with open(blocker, "w") as f:
            f.write("x")
        self.bad("wan2.2-t2i-flash", "x", {"out_dir": os.path.join(blocker, "sub")})

    def test_no_key(self):
        with self.assertRaises(ds.ProviderError) as c:
            ds.generate("wan2.2-t2i-flash", "x", {}, None, http=lambda *a: (200, b"{}"))
        self.assertEqual(c.exception.code, "no_key")
        self.assertEqual(contract.error_from(c.exception, "dashscope").exit_code, 9)
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-abc def"}):
            with self.assertRaises(ds.ProviderError) as c:
                ds.generate("wan2.2-t2i-flash", "x", {}, None, http=lambda *a: (200, b"{}"))
            self.assertEqual(c.exception.code, "no_key")

    def test_regions_and_https_only(self):
        self.assertEqual(ds.base_url(), "https://dashscope-intl.aliyuncs.com/api/v1")
        with mock.patch.dict(os.environ, {"DASHSCOPE_REGION": "cn"}):
            self.assertEqual(ds.base_url(), "https://dashscope.aliyuncs.com/api/v1")
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_DASHSCOPE_REGION": "Singapore", "DASHSCOPE_REGION": "cn"}):
            self.assertEqual(ds.base_url(), ds.BASES["intl"])
        with mock.patch.dict(os.environ, {"DASHSCOPE_REGION": "mars"}):
            with self.assertRaises(ds.ProviderError) as c:
                ds.base_url()
            self.assertEqual(c.exception.code, "bad_input")
        for bad in ("http://dashscope.aliyuncs.com/api/v1", "ftp://x/api", "https://u:p@x.com/api/v1",
                    "https://x.com/api/v1?k=1", "not a url"):
            with mock.patch.dict(os.environ, {"LP_MEDIAPROV_DASHSCOPE_BASE": bad}):
                with self.assertRaises(ds.ProviderError, msg=bad):
                    ds.base_url()
        with mock.patch.dict(os.environ, {"DASHSCOPE_BASE_HTTP_API_URL": "https://dashscope.aliyuncs.com/api/v1/"}):
            self.assertEqual(ds.base_url(), "https://dashscope.aliyuncs.com/api/v1")
        with mock.patch.dict(os.environ, {"LP_MEDIAPROV_DASHSCOPE_BASE": "http://127.0.0.1:9/api/v1"}):
            self.assertEqual(ds.base_url(), "http://127.0.0.1:9/api/v1")

    def test_result_link_must_be_https(self):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append(url)
            if method == "POST":
                return 200, json.dumps({"output": {"task_id": "t1", "task_status": "PENDING"}}).encode()
            return 200, json.dumps({"output": {"task_id": "t1", "task_status": "SUCCEEDED",
                                               "results": [{"url": "http://evil.example/a.png"}]}}).encode()
        with self.assertRaises(ds.ProviderError) as c:
            ds.generate("wan2.2-t2i-flash", "x", {}, KEY, http=http, sleep=lambda s: None)
        self.assertIn("not https", c.exception.message)
        self.assertEqual(c.exception.job["id"], "t1")
        self.assertTrue(all(u.startswith("https://dashscope-intl.aliyuncs.com/") for u in calls))

    def test_models_shape(self):
        ids = [m["id"] for m in ds.MODELS]
        self.assertEqual(len(ids), len(set(ids)))
        for m in ds.MODELS:
            self.assertTrue(m["id"].startswith("own:dashscope/"))
            self.assertIn(m["kind"], ("image", "video"))
            self.assertEqual(bool(m.get("needs_image")), m["api"] == "i2v")
        self.assertEqual(ds.PROVIDER["keys"], ["DASHSCOPE_API_KEY"])
        self.assertTrue(set(ds.CODES) <= set(contract.CODES))

    def test_registry_can_read_it(self):
        from lp.mediaprov import registry
        ms = registry._models_of("dashscope", ds)
        self.assertEqual({m["kind"] for m in ms}, {"image", "video"})
        self.assertTrue(all(m["needs_image"] for m in ms if "i2v" in m["model"]))
        self.assertEqual(registry._provider_entry("dashscope", ds)["keys"], ["DASHSCOPE_API_KEY"])

    def test_contract_result_from(self):
        raw = {"files": [{"kind": "image", "mime": "image/png", "url": "https://x/a.png", "path": __file__, "bytes": 1}],
               "job": {"id": "t1", "status": "SUCCEEDED"}}
        r = contract.result_from(raw, "dashscope", "own:dashscope/wan2.2-t2i-flash", "image", tempfile.gettempdir())
        self.assertEqual(r["job"], "t1")
        self.assertEqual(r["files"][0]["path"], os.path.abspath(__file__))


class EndToEnd(unittest.TestCase):
    """The real command, python -m lp.mediaprov.dashscope, in a child process against the fake."""

    def setUp(self):
        self.fake = FakeDashScope().start()
        self.addCleanup(self.fake.close)
        self.tmp = tempfile.mkdtemp(prefix="lp-ds-e2e-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, *args, key=KEY):
        env = dict(os.environ, **CLEAN_ENV)
        env.update(LP_MEDIAPROV_DASHSCOPE_BASE=self.fake.base, PYTHONPATH=ROOT)
        if key:
            env["DASHSCOPE_API_KEY"] = key
        p = subprocess.run([sys.executable, "-m", "lp.mediaprov.dashscope"] + list(args), cwd=ROOT, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(p.stderr, b"")
        self.assertNotIn(KEY.encode(), p.stdout)
        return p.returncode, json.loads(p.stdout.decode())

    def test_image_and_video_end_to_end(self):
        rc, d = self.run_cli("a lighthouse", "--out-dir", self.tmp, "--poll-every", "1", "--json")
        self.assertEqual(rc, 0, d)
        self.assertTrue(d["ok"])
        with open(d["files"][0]["path"], "rb") as f:
            self.assertEqual(f.read(), PNG)
        rc, d = self.run_cli("waves", "--model", "own:dashscope/wanx2.1-t2v-turbo", "--size", "16:9",
                             "--out-dir", self.tmp, "--poll-every", "1")
        self.assertEqual(rc, 0, d)
        self.assertEqual(d["files"][0]["mime"], "video/mp4")
        self.assertEqual(self.fake.creates()[-1][4]["parameters"]["size"], "1280*720")

    def test_exit_codes(self):
        rc, d = self.run_cli("x", key=None)
        self.assertEqual((rc, d["error"]["code"]), (9, "no_key"))
        rc, d = self.run_cli("x", key="sk-notthekey0000000000")
        self.assertEqual((rc, d["error"]["code"]), (13, "auth"))
        self.fake.plan(submit_error=(429, "Throttling", "slow down"))
        rc, d = self.run_cli("x")
        self.assertEqual((rc, d["error"]["code"]), (7, "quota"))
        self.fake.plan(submit_error=None, statuses=["FAILED"], fail=("DataInspectionFailed", "no"))
        rc, d = self.run_cli("x", "--poll-every", "1")
        self.assertEqual((rc, d["error"]["code"]), (1, "refused"))
        self.assertTrue(d["error"]["job"]["id"])
        rc, d = self.run_cli("x", "--model", "nope")
        self.assertEqual((rc, d["error"]["code"]), (6, "not_found"))
        rc, d = self.run_cli("x", "--bogus-flag")
        self.assertEqual((rc, d["error"]["code"]), (2, "bad_input"))
        rc, d = self.run_cli("--list-models")
        self.assertEqual(rc, 0)
        self.assertEqual(len(d["models"]), len(ds.MODELS))


if __name__ == "__main__":
    unittest.main()
