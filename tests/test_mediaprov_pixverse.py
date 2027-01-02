"""lp.mediaprov.pixverse against a fake PixVerse API on 127.0.0.1 (real HTTP through urllib, no network, no spend)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract, pixverse  # noqa: E402
from tests.fakes.fake_media_pixverse import FAKE_KEY, MP4, FakePixverse  # noqa: E402

KEY = FAKE_KEY
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def no_key_in(testcase, obj, key=KEY):
    s = obj if isinstance(obj, str) else json.dumps(obj, default=str)
    for i in range(len(key) - 7):
        testcase.assertNotIn(key[i:i + 8], s, "a piece of the key leaked")


class FakeSleep(object):
    def __init__(self):
        self.calls = []

    def __call__(self, s):
        self.calls.append(s)

    @property
    def total(self):
        return sum(self.calls)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fp = FakePixverse().start()

    @classmethod
    def tearDownClass(cls):
        cls.fp.stop()

    def setUp(self):
        self.fp.reset()
        self.env = {k: os.environ.get(k) for k in (pixverse.BASE_ENV, pixverse.KEY_ENV)}
        os.environ[pixverse.BASE_ENV] = self.fp.base
        os.environ.pop(pixverse.KEY_ENV, None)
        self.tmp = tempfile.mkdtemp(prefix="pv-test-")
        self.sleep = FakeSleep()

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def gen(self, prompt="a red fox running in snow", opts=None, key=KEY, timeout=120, model="own:pixverse/v4.5"):
        o = {"out_dir": self.tmp, "poll_every": 5}
        o.update(opts or {})
        return pixverse.generate(model, prompt, o, key, sleep=self.sleep, timeout=timeout)

    def err(self, *a, **k):
        with self.assertRaises(pixverse.ProviderError) as cm:
            self.gen(*a, **k)
        no_key_in(self, cm.exception.to_dict())
        no_key_in(self, str(cm.exception))
        return cm.exception

    def api(self, path_part):
        return [r for r in self.fp.requests if path_part in r["path"]]


class TestSuccess(Base):
    def test_text_to_video_end_to_end(self):
        r = self.gen(opts={"aspect_ratio": "9:16", "duration": 8, "quality": "720p", "seed": 42,
                           "negative_prompt": "blur", "style": "anime"})
        self.assertEqual(self.fp.creates, 1)
        [f] = r["files"]
        self.assertEqual(f["kind"], "video")
        self.assertEqual(f["mime"], "video/mp4")
        self.assertTrue(f["path"].startswith(self.tmp))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)
        self.assertEqual(f["bytes"], len(MP4))
        j = r["job"]
        self.assertEqual(j["state"], "done")
        self.assertEqual(j["status"], 1)
        self.assertEqual(j["model"], "own:pixverse/v4.5")
        self.assertEqual(j["endpoint"], "text_to_video")
        self.assertEqual(j["polls"], 3)
        self.assertIn(j["id"], j["status_url"])
        self.assertEqual(j["credits"], 30)
        [create] = self.api("/video/text/generate")
        self.assertEqual(create["body"], {"model": "v4.5", "duration": 8, "quality": "720p", "motion_mode": "normal",
                                          "water_mark": False, "prompt": "a red fox running in snow",
                                          "negative_prompt": "blur", "seed": 42, "style": "anime",
                                          "aspect_ratio": "9:16"})
        self.assertTrue(all(r["key_ok"] for r in self.fp.requests if "/openapi/" in r["path"]))
        self.assertEqual(self.fp.download_with_key, 0, "the key must never go to the download")
        traces = [r["trace_id"] for r in self.fp.requests if "/openapi/" in r["path"]]
        self.assertEqual(len(set(traces)), len(traces), "every request has its own Ai-trace-id")
        no_key_in(self, r)
        self.assertEqual(self.sleep.total, 15)

    def test_bare_model_name_and_no_out_dir_gives_url_only(self):
        r = pixverse.generate("v5", "a boat", {"poll_every": 1}, KEY, sleep=self.sleep)
        [f] = r["files"]
        self.assertNotIn("path", f)
        self.assertTrue(f["url"].startswith(self.fp.base + "/files/"))
        self.assertEqual(self.fp.downloads, 0)
        self.assertEqual(self.api("/generate")[0]["body"]["model"], "v5")

    def test_key_from_environment(self):
        os.environ[pixverse.KEY_ENV] = KEY
        r = self.gen(key=None)
        self.assertEqual(r["job"]["state"], "done")

    def test_image_to_video_local_file_is_uploaded(self):
        img = os.path.join(self.tmp, "start.png")
        with open(img, "wb") as f:
            f.write(PNG)
        r = self.gen("the fox turns its head", {"image": img})
        self.assertEqual(r["job"]["endpoint"], "image_to_video")
        [up] = self.api("/image/upload")
        self.assertTrue(up["body"]["has_file"])
        self.assertTrue(up["ctype"].startswith("multipart/form-data; boundary="))
        [create] = self.api("/video/img/generate")
        self.assertEqual(create["body"]["img_id"], 7001)
        self.assertNotIn("aspect_ratio", create["body"])

    def test_image_to_video_data_uri_and_url(self):
        import base64
        uri = "data:image/png;base64," + base64.b64encode(PNG).decode()
        self.gen("", {"image": uri})
        self.assertTrue(self.api("/image/upload")[0]["body"]["has_file"])
        self.fp.reset()
        self.gen("", {"image": "https://example.invalid/start.jpg"})
        self.assertTrue(self.api("/image/upload")[0]["body"]["has_url"])
        self.assertEqual(self.api("/video/img/generate")[0]["body"].get("prompt"), None)

    def test_upload_failure_makes_no_video(self):
        img = os.path.join(self.tmp, "s.png")
        with open(img, "wb") as f:
            f.write(PNG)
        self.fp.upload_fail = (200, 400018, "image too small")
        e = self.err("x", {"image": img})
        self.assertEqual(e.code, "bad_input")
        self.assertEqual(self.fp.creates, 0)


class TestJobStates(Base):
    def test_failed(self):
        e = self.err("a cat [failed]")
        self.assertEqual(e.code, "provider")
        self.assertEqual(e.job["state"], "failed")
        self.assertTrue(e.job["id"])
        self.assertEqual(contract.error_from(e, "pixverse").job, e.job["id"])

    def test_moderated_is_refused(self):
        e = self.err("a cat [moderated]")
        self.assertEqual(e.code, "refused")
        self.assertEqual(e.job["status"], 7)
        self.assertIn("moderation", e.message)
        m = contract.error_from(e, "pixverse", "own:pixverse/v4.5", contract.secrets_of(KEY), label="PixVerse")
        self.assertEqual((m.code, m.exit_code, m.job), ("refused", 1, e.job["id"]))

    def test_deleted(self):
        e = self.err("a cat [deleted]")
        self.assertEqual(e.code, "provider")
        self.assertIn("deleted", e.message)
        self.assertEqual(self.fp.downloads, 0)

    def test_done_without_url(self):
        e = self.err("a cat [nourl]")
        self.assertEqual(e.code, "provider")
        self.assertEqual(e.job["state"], "done")


class TestTimeoutAndFetch(Base):
    def test_timeout_keeps_job_then_fetch_later(self):
        e = self.err("a slow cat [slow]", timeout=30)
        self.assertEqual(e.code, "timeout")
        vid = e.job["id"]
        self.assertIn(vid, e.message)
        self.assertIn("--fetch " + vid, e.message)
        self.assertIn("--fetch " + vid, e.job["fetch"])
        self.assertLessEqual(self.sleep.total, 30)
        self.assertEqual(self.fp.creates, 1)
        m = contract.error_from(e, "pixverse")
        self.assertEqual((m.code, m.exit_code, m.job), ("timeout", 11, vid))
        # the video finishes later at PixVerse; fetch gets it without a new create
        self.fp.jobs[int(vid)]["scenario"] = "ok"
        self.fp.jobs[int(vid)]["polls"] = 99
        sleep2 = FakeSleep()
        r = pixverse.fetch(e.job, KEY, {"out_dir": self.tmp}, sleep=sleep2, timeout=60)
        self.assertEqual(self.fp.creates, 1)
        self.assertEqual(sleep2.total, 0, "the first fetch check is at once")
        self.assertEqual(r["job"]["id"], vid)
        self.assertEqual(r["job"]["model"], "own:pixverse/v4.5")
        with open(r["files"][0]["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP4)

    def test_fetch_by_plain_id_and_bad_ids(self):
        r = self.gen("x")
        vid = r["job"]["id"]
        again = pixverse.fetch(vid, KEY, {}, sleep=self.sleep)
        self.assertEqual(again["files"][0]["url"], r["files"][0]["url"])
        for bad in ("", "../x", "a b", None, True, "x" * 65):
            with self.assertRaises(pixverse.ProviderError) as cm:
                pixverse.fetch(bad, KEY, {}, sleep=self.sleep)
            self.assertEqual(cm.exception.code, "bad_input")

    def test_fetch_unknown_id(self):
        with self.assertRaises(pixverse.ProviderError) as cm:
            pixverse.fetch("123", KEY, {}, sleep=self.sleep)
        self.assertEqual(cm.exception.job["id"], "123")

    def test_unknown_state_polls_are_bounded(self):
        e = self.err("x [unknown]", {"poll_every": 2}, timeout=21)
        self.assertEqual(e.code, "timeout")
        self.assertLessEqual(e.job["polls"], 21 // 2 + 2)
        self.assertLessEqual(self.sleep.total, 21)
        self.assertIn("unknown", e.job["state"])

    def test_hard_poll_cap_when_sleep_does_nothing(self):
        e = self.err("x [slow]", {"poll_every": 5}, timeout=20)
        self.assertEqual(e.code, "timeout")
        self.assertLessEqual(self.fp.polls, 6)

    def test_poll_every_floor(self):
        self.gen("x", {"poll_every": 0})
        self.assertTrue(all(s >= 1 for s in self.sleep.calls))


class TestNoDoubleCreate(Base):
    def test_create_5xx_is_not_retried(self):
        self.fp.create_fail = (503, 0, "upstream busy")
        e = self.err()
        self.assertEqual(self.fp.creates, 1)
        self.assertEqual(e.code, "provider")
        self.assertIn("not retried", e.message)
        self.assertIsNone(e.job)

    def test_create_dropped_connection_is_not_retried(self):
        self.fp.create_drop = True
        e = self.err()
        self.assertEqual(self.fp.creates, 1)
        self.assertEqual(e.code, "network")
        self.assertIn("not retried", e.message)

    def test_poll_blips_are_retried(self):
        self.fp.poll_fail = 2
        r = self.gen()
        self.assertEqual(r["job"]["state"], "done")
        self.assertEqual(self.fp.creates, 1)

    def test_poll_outage_keeps_job(self):
        self.fp.poll_fail = 50
        e = self.err(timeout=600)
        self.assertEqual(e.code, "provider")
        self.assertEqual(e.status, 503)
        self.assertTrue(e.job["id"])
        self.assertEqual(self.fp.polls, pixverse.TRANSIENT_RETRIES + 1)

    def test_download_blips_are_retried(self):
        self.fp.download_fail = 2
        r = self.gen()
        self.assertEqual(r["files"][0]["bytes"], len(MP4))
        self.assertEqual(self.fp.downloads, 3)

    def test_download_outage_keeps_job_and_url(self):
        self.fp.download_fail = 50
        e = self.err()
        self.assertEqual(e.job["state"], "done")
        self.assertTrue(e.job["url"].endswith(".mp4"))
        self.assertEqual(self.fp.creates, 1)
        self.assertEqual(self.fp.downloads, pixverse.TRANSIENT_RETRIES + 1)
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith(".part")], [])


class TestErrors(Base):
    def test_wrong_key_is_auth_and_never_echoed(self):
        bad = "pv_WRONG_key_abcdefghijklmnop"
        with self.assertRaises(pixverse.ProviderError) as cm:
            self.gen(key=bad)
        self.assertEqual(cm.exception.code, "auth")
        no_key_in(self, cm.exception.to_dict(), bad)
        self.fp.fail_auth_http = True
        with self.assertRaises(pixverse.ProviderError) as cm:
            self.gen(key=bad)
        self.assertEqual((cm.exception.code, cm.exception.status), ("auth", 401))
        no_key_in(self, cm.exception.to_dict(), bad)

    def test_quota_and_refusal_at_create(self):
        for fail, code in (((200, 500043, "All credits have been used up"), "quota"),
                           ((200, 500044, "Reached the limit for concurrent generations"), "quota"),
                           ((429, 0, "slow down"), "quota"),
                           ((200, 500054, "The prompt contains sensitive content"), "refused"),
                           ((200, 400017, "Invalid parameter"), "bad_input")):
            self.fp.reset()
            self.fp.create_fail = fail
            e = self.err()
            self.assertEqual(e.code, code, fail)
            self.assertEqual(self.fp.creates, 1)
            self.assertEqual(contract.error_from(e, "pixverse").code, code)

    def test_error_message_with_key_is_redacted(self):
        self.fp.create_fail = (400, 400017, "bad request for API-KEY %s tail %s" % (KEY, KEY[:12]))
        e = self.err()
        self.assertIn("***", e.message)

    def test_no_key(self):
        e = self.err(key=None)
        self.assertEqual(e.code, "no_key")
        self.assertEqual(self.fp.requests, [])
        self.assertEqual(contract.error_from(e, "pixverse").exit_code, 9)
        self.assertEqual(self.err(key="has space inside").code, "no_key")

    def test_bad_input_never_calls(self):
        cases = [({"quality": "1080p", "duration": 8}, "1080p"), ({"motion_mode": "fast", "duration": 8}, "fast"),
                 ({"motion_mode": "fast", "quality": "1080p"}, "fast"), ({"aspect_ratio": "2:1"}, "aspect_ratio"),
                 ({"duration": 6}, "duration"), ({"quality": "4k"}, "quality"), ({"seed": -1}, "seed"),
                 ({"seed": "abc"}, "seed"), ({"style": "noir"}, "style"), ({"motion_mode": "slow"}, "motion"),
                 ({"image": "/no/such/file.png"}, "not found"), ({"poll_every": "x"}, "poll_every"),
                 ({"request_timeout": 0}, "request_timeout")]
        for opts, word in cases:
            e = self.err(opts=opts)
            self.assertEqual(e.code, "bad_input", opts)
            self.assertIn(word, e.message)
        self.assertEqual(self.err("").code, "bad_input")
        self.assertEqual(self.err("x" * 2049).code, "bad_input")
        self.assertEqual(self.err(model="own:pixverse/v9").code, "not_found")
        self.assertEqual(self.err(timeout="soon").code, "bad_input")
        self.assertEqual(self.err(timeout=0).code, "bad_input")
        txt = os.path.join(self.tmp, "notes.txt")
        with open(txt, "w") as f:
            f.write("not an image")
        self.assertIn("PNG, JPEG or WEBP", self.err(opts={"image": txt}).message)
        self.assertEqual(self.fp.requests, [])

    def test_out_dir_checked_before_create(self):
        blocker = os.path.join(self.tmp, "a-file")
        with open(blocker, "w") as f:
            f.write("x")
        e = self.err(opts={"out_dir": os.path.join(blocker, "sub")})
        self.assertEqual(e.code, "bad_input")
        self.assertEqual(self.fp.creates, 0)

    def test_base_must_be_https_off_loopback(self):
        os.environ[pixverse.BASE_ENV] = "http://pixverse.example.com"
        self.assertEqual(self.err().code, "bad_input")
        os.environ[pixverse.BASE_ENV] = "ftp://x"
        self.assertEqual(self.err().code, "bad_input")
        os.environ.pop(pixverse.BASE_ENV)
        self.assertEqual(pixverse.base_url(), "https://app-api.pixverse.ai")

    def test_redirect_and_garbage_answers(self):
        def redirect(method, url, headers, body, timeout):
            return 302, b""
        with self.assertRaises(pixverse.ProviderError) as cm:
            pixverse.generate("v4.5", "x", {}, KEY, http=redirect, sleep=self.sleep)
        self.assertEqual(cm.exception.code, "provider")
        self.assertIn("redirect", cm.exception.message)

        def garbage(method, url, headers, body, timeout):
            return 200, b"<html>hi</html>"
        with self.assertRaises(pixverse.ProviderError) as cm:
            pixverse.generate("v4.5", "x", {}, KEY, http=garbage, sleep=self.sleep)
        self.assertEqual(cm.exception.code, "provider")

        def no_id(method, url, headers, body, timeout):
            return 200, json.dumps({"ErrCode": 0, "Resp": {"video_id": True}}).encode()
        with self.assertRaises(pixverse.ProviderError) as cm:
            pixverse.generate("v4.5", "x", {}, KEY, http=no_id, sleep=self.sleep)
        self.assertIn("video id", cm.exception.message)

    def test_non_https_result_link_refused(self):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append((method, url, dict(headers)))
            if "/generate" in url:
                return 200, json.dumps({"ErrCode": 0, "Resp": {"video_id": 5}}).encode()
            return 200, json.dumps({"ErrCode": 0, "Resp": {"id": 5, "status": 1, "url": "http://cdn.example/x.mp4"}}).encode()
        with self.assertRaises(pixverse.ProviderError) as cm:
            pixverse.generate("v4.5", "x", {"out_dir": self.tmp}, KEY, http=http, sleep=self.sleep)
        self.assertIn("not https", cm.exception.message)
        self.assertEqual(cm.exception.job["id"], "5")
        self.assertTrue(all(h["API-KEY"] == KEY for _, u, h in calls))
        self.assertTrue(all(u.startswith("https://app-api.pixverse.ai/") or u.startswith(self.fp.base)
                            for _, u, _h in calls))


class TestContractAndWiring(Base):
    def test_result_from_gives_the_shared_shape(self):
        raw = self.gen()
        out = contract.result_from(raw, "pixverse", "own:pixverse/v4.5", "video", self.tmp,
                                   contract.secrets_of(KEY), label="PixVerse", keys=pixverse.PROVIDER["keys"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["job"], raw["job"]["id"])
        self.assertEqual(out["files"][0]["kind"], "video")
        self.assertEqual(out["files"][0]["bytes"], len(MP4))
        self.assertEqual(out["route"], "own")

    def test_codes_and_exit_codes_match_the_contract(self):
        self.assertTrue(set(pixverse.CODES) <= set(contract.CODES))
        for code, n in pixverse._EXIT.items():
            self.assertEqual(contract.EXIT_FOR[code][1], n, code)

    def test_registry_can_read_the_catalog_entries(self):
        from lp.mediaprov import registry
        models = registry._models_of("pixverse", pixverse)
        self.assertEqual([m["id"] for m in models], ["own:pixverse/v3.5", "own:pixverse/v4", "own:pixverse/v4.5",
                                                     "own:pixverse/v5"])
        self.assertTrue(all(m["kind"] == "video" and m["provider"] == "pixverse" for m in models))
        self.assertEqual(pixverse.PROVIDER["keys"], ["PIXVERSE_API_KEY"])
        self.assertEqual(pixverse.PROVIDER["env_base"], pixverse.BASE_ENV)


class TestCli(Base):
    """The real command in a child process against the fake server."""

    def run_cli(self, *args, key=KEY, timeout=60):
        env = dict(os.environ)
        env[pixverse.BASE_ENV] = self.fp.base
        env.pop(pixverse.KEY_ENV, None)
        if key:
            env[pixverse.KEY_ENV] = key
        env["PYTHONPATH"] = ROOT
        p = subprocess.run([sys.executable, "-m", "lp.mediaprov.pixverse"] + list(args), cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=timeout)
        no_key_in(self, p.stdout + p.stderr)
        self.assertEqual(p.stderr.strip(), "")
        return p.returncode, json.loads(p.stdout)

    def test_generate_timeout_fetch_and_errors(self):
        self.fp.polls_before_done = 0
        rc, out = self.run_cli("a fox", "--out-dir", self.tmp, "--poll-every", "1", "--json")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(out["files"][0]["path"]))
        rc, out = self.run_cli("a fox [slow]", "--out-dir", self.tmp, "--poll-every", "1", "--timeout", "2")
        self.assertEqual(rc, 11)
        vid = out["error"]["job"]["id"]
        self.fp.jobs[int(vid)]["scenario"] = "ok"
        rc, out = self.run_cli("--fetch", vid, "--out-dir", self.tmp)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["job"]["id"], vid)
        self.assertEqual(self.fp.creates, 2)
        rc, out = self.run_cli("a fox", key=None)
        self.assertEqual((rc, out["error"]["code"]), (9, "no_key"))
        rc, out = self.run_cli("a fox", "--quality", "8k")
        self.assertEqual((rc, out["error"]["code"]), (2, "bad_input"))
        rc, out = self.run_cli("a fox [moderated]", "--poll-every", "1")
        self.assertEqual((rc, out["error"]["code"]), (1, "refused"))
        rc, out = self.run_cli("a fox", key="pv_WRONG_key_abcdefghijklmnop")
        self.assertEqual((rc, out["error"]["code"]), (13, "auth"))
        rc, out = self.run_cli("--list-models")
        self.assertEqual(rc, 0)
        self.assertEqual(len(out["models"]), 4)


if __name__ == "__main__":
    unittest.main()
