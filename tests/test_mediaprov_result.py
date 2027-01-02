"""One result shape for every lp/mediaprov provider (lp/mediaprov/result.py: MediaResult + normalize() per provider).

  - probe(): width/height/length read from the saved file (PNG, JPEG, GIF, WebP, SVG, MP4), None when it says nothing
  - normalize(): every provider's own answer -> the same keys; provider hints fill in only what the file does not say
  - the contract: ALL 32 models run through their REAL adapter over HTTP against tests/fake_media_providers.py
    (bfl, ideogram, kling, luma, minimax, recraft, runway, stability, local ComfyUI + A1111) and answer with exactly
    the same keys, image and video; a keyed download is refused by the fake, the key never shows up
  - the real command end to end: `python -m lp.mediaprov gen ... --json` prints the same shape (image and video)
No real provider, no LogicPacks API, no paid call.
"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from lp.mediaprov import contract, registry, result  # noqa: E402
from fake_media_providers import MP4, MP_IMAGE_WH, MP_KEYS, MP_VIDEO, Fake, mp4, png  # noqa: E402

SECRETS = [v for k in MP_KEYS.values() for v in (k if isinstance(k, tuple) else (k,))]


def _clean_env(home):
    env = {k: v for k, v in os.environ.items()
           if not (k.endswith(("_API_KEY", "_KEY", "_TOKEN", "_SECRET")) or k.startswith(("LP_MEDIAPROV_", "LPC_"))
                   or k in ("LP_COMFYUI_URL", "LP_A1111_URL"))}
    env.update({"LP_HOME": home, "HOME": home, "USERPROFILE": home, "LP_MEDIAPROV_NO_VAULT": "1", "LPC_API_OFF": "1",
                "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1"})
    return env


def _write(d, name, data):
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


def _gif(w, h):
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00\x00\x00" + b"\x3b"


def _jpeg(w, h):
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def _webp_vp8x(w, h):
    chunk = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (w - 1).to_bytes(3, "little") + \
        (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


# ------------------------------------------------------------------ probe
class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name

    def test_images(self):
        cases = {"a.png": (png(33, 21), (33, 21)), "a.gif": (_gif(17, 9), (17, 9)), "a.jpg": (_jpeg(640, 480), (640, 480)),
                 "a.webp": (_webp_vp8x(300, 200), (300, 200)),
                 "a.svg": (b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="120" height="80"/>',
                           (120, 80)),
                 "b.svg": (b'<svg viewBox="0 0 1024 512" xmlns="http://www.w3.org/2000/svg"></svg>', (1024, 512))}
        for name, (data, wh) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(result.probe(_write(self.d, name, data)), (wh[0], wh[1], None))

    def test_video(self):
        self.assertEqual(result.probe(_write(self.d, "v.mp4", mp4(1920, 1080, 7.5))), (1920, 1080, 7.5))
        self.assertEqual(result.probe(_write(self.d, "w.mp4", MP4)), (None, None, None), "no moov: nothing known")

    def test_unknown_and_missing_never_raise(self):
        self.assertEqual(result.probe(_write(self.d, "x.bin", b"hello")), (None, None, None))
        self.assertEqual(result.probe(os.path.join(self.d, "nope.png")), (None, None, None))
        self.assertEqual(result.probe(_write(self.d, "t.png", b"\x89PNG\r\n\x1a\n")), (None, None, None))


# ------------------------------------------------------------------ normalize (unit)
class NormalizeTest(unittest.TestCase):
    """Provider hints fill in only what the file does not say (these files carry no size: an MP4 without moov)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        self.v = _write(self.d, "v.mp4", MP4)
        self.blank = _write(self.d, "i.png", b"\x89PNG\r\n\x1a\n")     # a PNG whose header is cut off

    def base(self, pid, kind, path, job=None, job_detail=None):
        mime = "video/mp4" if kind == "video" else "image/png"
        b = {"ok": True, "provider": pid, "model": "own:%s/x" % pid, "kind": kind, "route": "own", "credits": 0,
             "files": [{"path": path, "mime": mime, "bytes": os.path.getsize(path), "kind": kind}], "job": job,
             "elapsed_s": 0.5}
        if job_detail is not None:
            b["job_detail"] = job_detail
        return b

    def test_each_provider_hint(self):
        kj = {"provider": "kling", "id": "t-1", "duration": 10, "status_url": "https://k/x"}
        cases = [
            ("kling", "video", self.v, {"files": [{"url": "u", "duration": "5.1"}], "job": kj}, {}, (None, None, 5.1)),
            ("minimax", "video", self.v, {"files": [], "meta": {"width": 1366, "height": 768}}, {"seconds": 6},
             (1366, 768, 6.0)),
            ("runway", "video", self.v, {"files": [], "status": "SUCCEEDED"}, {"ratio": "1280:720", "duration": 10},
             (1280, 720, 10.0)),
            ("luma", "video", self.v, {"files": []}, {"duration": "9s"}, (None, None, 9.0)),
            ("localgen", "image", self.blank, {"files": [], "width": 1024, "height": 768, "server": "comfyui"}, {},
             (1024, 768, None)),
            ("recraft", "image", self.blank, {"files": [], "meta": {"size": "1365x1024"}, "job": "a,b"}, {},
             (1365, 1024, None)),
            ("ideogram", "image", self.blank, {"files": [], "job": {"items": [{"safe": False}, {"resolution": "1024x576"}]}},
             {}, (1024, 576, None)),
            ("bfl", "image", self.blank, {"files": [], "urls": ["https://b/s.png"]}, {"width": 512, "height": 768},
             (512, 768, None)),
            ("stability", "image", self.blank, {"files": [], "job": "r1,r2"}, {}, (None, None, None)),
        ]
        for pid, kind, path, raw, opts, want in cases:
            with self.subTest(pid=pid):
                jd = raw["job"] if isinstance(raw.get("job"), dict) else None
                r = result.normalize(pid, raw, self.base(pid, kind, path, job_detail=jd), opts=opts, label=pid.title())
                f = r.files[0]
                self.assertEqual((f.w, f.h, f.duration), want)
                d = r.to_dict()
                self.assertEqual(tuple(d), result.KEYS)
                self.assertEqual(tuple(d["files"][0]), result.FILE_KEYS)
                self.assertEqual(tuple(d["cost_hint"]), result.COST_KEYS)
                json.dumps(d)
        r = result.normalize("kling", {"files": [{}], "job": kj}, self.base("kling", "video", self.v, job_detail=kj))
        self.assertNotIn("status_url", r.raw_ref["job"])
        self.assertEqual(r.files[0].duration, 10.0, "the task's duration when the video says nothing")
        r = result.normalize("ideogram", {"job": {"items": [{"safe": False}, {"resolution": "1x1"}]}},
                             self.base("ideogram", "image", self.blank))
        self.assertEqual(r.raw_ref["held_back"], 1)
        r = result.normalize("recraft", {"files": [{"untrusted": True}], "job": "a"}, self.base("recraft", "image", self.blank))
        self.assertEqual((r.raw_ref["untrusted"], r.raw_ref["image_ids"]), ([0], ["a"]))

    def test_the_file_wins_over_the_hint(self):
        p = _write(self.d, "real.png", png(40, 30))
        r = result.normalize("localgen", {"width": 1024, "height": 1024}, self.base("localgen", "image", p))
        self.assertEqual((r.files[0].w, r.files[0].h), (40, 30))
        v = _write(self.d, "real.mp4", mp4(640, 360, 4.0))
        r = result.normalize("kling", {"files": [{"duration": "9"}], "job": {}}, self.base("kling", "video", v))
        self.assertEqual((r.files[0].w, r.files[0].h, r.files[0].duration), (640, 360, 4.0))

    def test_cost_hint(self):
        p = _write(self.d, "real.png", png(4, 4))
        own = result.normalize("bfl", {}, self.base("bfl", "image", p), label="Black Forest Labs").cost_hint
        self.assertEqual((own["route"], own["billed_by"], own["credits"], own["usd"], own["unit"], own["quantity"]),
                         ("own", "Black Forest Labs", 0, None, "image", 1))
        loc = result.normalize("localgen", {}, self.base("localgen", "image", p)).cost_hint
        self.assertEqual((loc["route"], loc["usd"], loc["credits"]), ("local", 0.0, 0))
        v = _write(self.d, "real.mp4", mp4(64, 64, 5.0))
        vid = result.normalize("runway", {}, self.base("runway", "video", v), label="Runway").cost_hint
        self.assertEqual((vid["unit"], vid["quantity"]), ("second", 5.0))

    def test_raw_ref_is_scrubbed_and_has_no_bytes(self):
        key = "sk-SECRET-0123456789abcdefgh"  # gitleaks:allow (fake test key); lp-scan: allow
        p = _write(self.d, "real.png", png(4, 4))
        r = result.normalize("luma", {"files": [{"bytes": b"x"}], "job": "g", "extra": "has %s inside" % key,
                                      "blob": b"\x00\x01"},
                             self.base("luma", "image", p), secrets=[key])
        s = json.dumps(r.to_dict())
        self.assertNotIn(key, s)
        self.assertNotIn("blob", r.raw_ref)

    def test_a_broken_normalizer_never_fails_a_finished_job(self):
        p = _write(self.d, "real.png", png(8, 8))
        with mock.patch.dict(result.NORMALIZERS, {"bfl": lambda *a: 1 / 0}):
            r = result.normalize("bfl", {"urls": []}, self.base("bfl", "image", p))
        self.assertEqual((r.files[0].w, r.raw_ref), (8, {}))

    def test_from_dict_round_trip(self):
        p = _write(self.d, "real.png", png(8, 8))
        r = result.normalize("stability", {"job": "r1"}, self.base("stability", "image", p, job="r1"), label="Stability AI")
        d = r.to_dict()
        self.assertEqual(result.MediaResult.from_dict(d).to_dict(), d)
        self.assertEqual((d["job"], d["job_id"]), ("r1", "r1"))

    def test_every_adapter_has_a_normalizer(self):
        self.assertEqual(sorted(result.NORMALIZERS), sorted(registry.ADAPTERS))


# ------------------------------------------------------------------ the contract: all 32 models, real adapters
class AllModelsContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = Fake().start()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = os.path.join(cls.tmp.name, "home")
        os.makedirs(cls.home)
        cls.image_in = _write(cls.tmp.name, "start.png", png(16, 16))

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()
        cls.tmp.cleanup()

    def env(self):
        e = {k: v for k, v in _clean_env(self.home).items()}
        e.update(self.fake.mediaprov_env())
        return e

    def run_model(self, m, opts=None, out_dir=None):
        o = dict(opts or {})
        if m.get("needs_image") or m["id"] == "own:bfl/flux-kontext-pro":
            o.setdefault("image", self.image_in)
        out_dir = out_dir or tempfile.mkdtemp(dir=self.tmp.name)
        with mock.patch.dict(os.environ, self.env(), clear=True):
            return registry.generate(m["id"], "a red fox in snow", o, out_dir=out_dir, timeout=60, sleep=lambda s: None)

    def check_shape(self, r, m):
        self.assertEqual(tuple(r), result.KEYS, m["id"])
        self.assertIs(r["ok"], True)
        self.assertEqual((r["provider"], r["model"], r["credits"], r["route"]), (m["provider"], m["id"], 0, "own"))
        self.assertEqual(r["job"], r["job_id"])
        self.assertTrue(r["job_id"] is None or isinstance(r["job_id"], str))
        self.assertTrue(r["job_detail"] is None or isinstance(r["job_detail"], dict))
        self.assertIsInstance(r["raw_ref"], dict)
        self.assertIsInstance(r["elapsed_s"], float)
        self.assertEqual(tuple(r["cost_hint"]), result.COST_KEYS)
        self.assertEqual(r["cost_hint"]["route"], "local" if m["provider"] == "localgen" else "own")
        self.assertTrue(r["files"])
        for f in r["files"]:
            self.assertEqual(tuple(f), result.FILE_KEYS)
            self.assertTrue(os.path.isabs(f["path"]) and os.path.isfile(f["path"]))
            self.assertEqual(f["bytes"], os.path.getsize(f["path"]))
            self.assertTrue(f["mime"].startswith(f["kind"] + "/"))
            if f["kind"] == "video":
                self.assertEqual((f["w"], f["h"], f["duration"]), MP_VIDEO, m["id"])
            else:
                self.assertEqual((f["w"], f["h"], f["duration"]), MP_IMAGE_WH + (None,), m["id"])
        self.assertEqual(r["kind"], r["files"][0]["kind"])
        s = json.dumps(r)
        for k in SECRETS:
            self.assertNotIn(k, s)

    def test_all_32_models_answer_with_the_same_keys(self):
        models = registry.models()
        self.assertEqual(len(models), 32)
        shapes, kinds, providers = set(), set(), set()
        for m in models:
            with self.subTest(model=m["id"]):
                r = self.run_model(m)
                self.check_shape(r, m)
                self.assertEqual(r["kind"], m["kind"])
                shapes.add((tuple(r), tuple(tuple(f) for f in r["files"]), tuple(r["cost_hint"])))
                kinds.add(r["kind"])
                providers.add(r["provider"])
        self.assertEqual(len(shapes), 1, "one key set for every model: %r" % shapes)
        self.assertEqual(kinds, {"image", "video"})
        self.assertEqual(providers, set(registry.ADAPTERS))
        # downloads went to the public file host without any key (the fake answers 400 to a keyed download)
        dl = [x for x in self.fake.seen if x["path"].startswith("/mpfiles/")]
        self.assertGreaterEqual(len(dl), 20)
        self.assertFalse(any(x["auth"] for x in dl))

    def test_provider_specific_extras_land_in_raw_ref(self):
        by = {m["id"]: m for m in registry.models()}
        r = self.run_model(by["own:kling/kling-v2-master"])
        self.assertTrue(r["job_id"].startswith("kt-"))
        self.assertEqual(r["raw_ref"]["job"]["id"], r["job_id"])
        self.assertEqual(r["cost_hint"]["unit"], "second")
        self.assertEqual(r["cost_hint"]["quantity"], MP_VIDEO[2])
        r = self.run_model(by["own:minimax/MiniMax-Hailuo-02"])
        self.assertEqual((r["raw_ref"]["meta"]["width"], r["raw_ref"]["meta"]["height"]), (1366, 768))
        self.assertEqual(r["files"][0]["w"], MP_VIDEO[0], "the file wins over MiniMax's meta")
        r = self.run_model(by["own:bfl/flux-dev"])
        self.assertTrue(r["raw_ref"]["urls"][0].endswith(".png"))
        r = self.run_model(by["own:stability/sd3.5-large"])
        self.assertEqual(r["raw_ref"]["request_ids"], [r["job_id"]])
        r = self.run_model(by["own:ideogram/v3"])
        self.assertIsNone(r["job_id"])
        self.assertEqual(r["raw_ref"]["job"]["items"][0]["resolution"], "1024x1024")
        r = self.run_model(by["local:a1111"])
        self.assertEqual((r["raw_ref"]["server"], r["cost_hint"]["usd"]), ("a1111", 0.0))
        r = self.run_model(by["own:recraft/recraftv3"])
        self.assertEqual(r["raw_ref"]["image_ids"], ["rc-img-1"])

    def test_local_comfyui_video_workflow_is_a_video_result(self):
        wf = {"1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "{{ckpt}}"}},
              "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{prompt}}"}},
              "9": {"class_type": "SaveVideo", "inputs": {"seconds": "{{seconds}}"}}}
        p = os.path.join(self.tmp.name, "wf.json")
        with open(p, "w") as f:
            json.dump(wf, f)
        r = self.run_model(registry.find("local:comfyui"), {"workflow": p, "seconds": 5})
        self.check_shape(r, registry.find("local:comfyui"))
        self.assertEqual((r["kind"], r["files"][0]["kind"]), ("video", "video"))
        self.assertEqual(r["cost_hint"]["unit"], "second")


# ------------------------------------------------------------------ the real command
class CommandShapeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = Fake().start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def gen(self, model, *extra):
        with tempfile.TemporaryDirectory() as t:
            home = os.path.join(t, "home")
            os.makedirs(home)
            env = _clean_env(home)
            env.update(self.fake.mediaprov_env())
            start = _write(t, "start.png", png(16, 16))
            args = [sys.executable, "-m", "lp.mediaprov", "gen", model, "a red fox", "--out-dir", os.path.join(t, "out"),
                    "--json", "--timeout", "60"] + [a.replace("{start}", start) for a in extra]
            r = subprocess.run(args, capture_output=True, text=True, env=env, cwd=t, timeout=120)
            for k in SECRETS:
                self.assertNotIn(k, r.stdout + r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            lines = [x for x in r.stdout.splitlines() if x.strip()]
            self.assertEqual(len(lines), 1, r.stdout)
            d = json.loads(lines[0])
            for f in d["files"]:
                self.assertTrue(os.path.isfile(f["path"]))
            return d

    def test_image_and_video_print_the_same_shape(self):
        t = time.monotonic()
        img = self.gen("own:stability/stable-image-core")
        vid = self.gen("own:kling/kling-v2-master", "--opt", "poll_every=0.1")
        loc = self.gen("local:a1111")
        rw = self.gen("own:runway/gen4_turbo", "--image", "{start}", "--seconds", "5", "--opt", "poll_interval=0.1")
        for d in (img, vid, loc, rw):
            self.assertTrue(set(result.KEYS) <= set(d), sorted(set(result.KEYS) - set(d)))
            self.assertEqual(tuple(d["files"][0])[:len(result.FILE_KEYS)], result.FILE_KEYS)
            self.assertEqual(tuple(d["cost_hint"]), result.COST_KEYS)
        self.assertEqual((img["kind"], img["files"][0]["w"], img["files"][0]["h"]), ("image",) + MP_IMAGE_WH)
        self.assertEqual((vid["kind"], vid["files"][0]["duration"]), ("video", MP_VIDEO[2]))
        self.assertEqual((rw["kind"], rw["files"][0]["w"], rw["files"][0]["h"]), ("video",) + MP_VIDEO[:2])
        self.assertEqual(loc["cost_hint"]["route"], "local")
        self.assertLess(time.monotonic() - t, 60)


if __name__ == "__main__":
    unittest.main()
