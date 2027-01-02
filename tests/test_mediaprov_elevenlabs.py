"""lp/mediaprov/elevenlabs.py: ElevenLabs audio (TTS, sound effects, music) with your own key, against the local fake
ElevenLabs API (tests/fakes/fake_media_elevenlabs.py). Real urllib and a real subprocess run of the module's command;
no network, no real key."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.mediaprov import contract  # noqa: E402
from lp.mediaprov import elevenlabs as el  # noqa: E402
from tests.fakes.fake_media_elevenlabs import MP3, FakeElevenLabs  # noqa: E402

KEY = "el" + "-fake-key-0123456789abcdefQRSTUV"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeElevenLabs(KEY).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.close()

    def setUp(self):
        self.fake.seen.clear()
        self.out = tempfile.mkdtemp(prefix="el-test-")
        self.addCleanup(shutil.rmtree, self.out, True)
        p = mock.patch.dict(os.environ, {el.BASE_ENV: self.fake.base, "LP_MEDIAPROV_NO_VAULT": "1"})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop(el.VAULT, None)

    def assertNoKey(self, obj):
        s = obj if isinstance(obj, str) else json.dumps(obj, default=str)
        self.assertNotIn(KEY, s)
        for i in range(len(KEY) - 9):
            self.assertNotIn(KEY[i:i + 10], s)


class TestTTS(Base):
    def test_tts_default_voice_writes_mp3_in_contract_shape(self):
        r = el.run("own:elevenlabs/eleven_multilingual_v2", "Hello from lpc", key=KEY, out_dir=self.out)
        self.assertTrue(r["ok"])
        self.assertEqual((r["provider"], r["kind"], r["route"], r["credits"]), ("elevenlabs", "audio", "own", 0))
        self.assertEqual(r["model"], "own:elevenlabs/eleven_multilingual_v2")
        self.assertEqual(len(r["files"]), 1)
        f = r["files"][0]
        self.assertEqual((f["mime"], f["kind"]), ("audio/mpeg", "audio"))
        self.assertTrue(f["path"].endswith(".mp3") and f["path"].startswith(self.out))
        with open(f["path"], "rb") as fh:
            self.assertEqual(fh.read(), MP3)
        self.assertEqual(f["bytes"], len(MP3))
        self.assertTrue(r["job"].startswith("req"))
        self.assertEqual(r["meta"]["voice"], el.DEFAULT_VOICE)
        seen = self.fake.seen[-1]
        self.assertEqual(seen["path"], "/v1/text-to-speech/" + el.DEFAULT_VOICE)
        self.assertEqual(seen["query"], {"output_format": "mp3_44100_128"})
        self.assertEqual(seen["body"], {"text": "Hello from lpc", "model_id": "eleven_multilingual_v2"})
        self.assertEqual(seen["key"], KEY)
        self.assertNoKey(r)

    def test_voice_and_settings_options(self):
        r = el.run("eleven_flash_v2_5", "hi", {"voice": "JBFqnCBsd6RMkjVDRZzb", "stability": 0.4, "similarity": 0.8,
                                              "speed": 1.1, "language": "en", "format": "mp3_22050_32"},
                   key=KEY, out_dir=self.out)
        self.assertEqual(r["model"], "own:elevenlabs/eleven_flash_v2_5")
        seen = self.fake.seen[-1]
        self.assertEqual(seen["path"], "/v1/text-to-speech/JBFqnCBsd6RMkjVDRZzb")
        self.assertEqual(seen["query"]["output_format"], "mp3_22050_32")
        self.assertEqual(seen["body"]["voice_settings"], {"stability": 0.4, "similarity_boost": 0.8, "speed": 1.1})
        self.assertEqual(seen["body"]["language_code"], "en")

    def test_two_runs_do_not_overwrite(self):
        a = el.run("eleven_v3", "one", key=KEY, out_dir=self.out)["files"][0]["path"]
        b = el.run("eleven_v3", "two", key=KEY, out_dir=self.out)["files"][0]["path"]
        self.assertNotEqual(a, b)
        self.assertTrue(os.path.exists(a) and os.path.exists(b))

    def test_raw_generate_answer(self):
        raw = el.generate("eleven_turbo_v2_5", "raw", {"out_dir": self.out}, KEY)
        self.assertEqual(raw["kind"], "audio")
        self.assertEqual(raw["files"][0]["mime"], "audio/mpeg")
        self.assertEqual(raw["status"], "done")


class TestSfxMusic(Base):
    def test_sound_effect(self):
        r = el.run("own:elevenlabs/sound-effects", "a door creaks open", {"seconds": 2.5, "influence": 0.6},
                   key=KEY, out_dir=self.out)
        self.assertEqual(r["kind"], "audio")
        self.assertEqual(r["files"][0]["mime"], "audio/mpeg")
        seen = self.fake.seen[-1]
        self.assertEqual(seen["path"], "/v1/sound-generation")
        self.assertEqual(seen["body"], {"text": "a door creaks open", "duration_seconds": 2.5, "prompt_influence": 0.6})
        self.assertEqual(r["meta"]["task"], "sfx")

    def test_sound_effect_seconds_checked_before_any_call(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("sound-effects", "boom", {"seconds": 45}, key=KEY, out_dir=self.out)
        self.assertEqual((c.exception.code, c.exception.exit_code), ("bad_input", 2))
        self.assertEqual(self.fake.seen, [])

    def test_music(self):
        r = el.run("music_v1", "lofi beat for coding", {"seconds": 30}, key=KEY, out_dir=self.out)
        self.assertEqual(r["files"][0]["bytes"], 2 * len(MP3))
        seen = self.fake.seen[-1]
        self.assertEqual(seen["path"], "/v1/music")
        self.assertEqual(seen["body"], {"prompt": "lofi beat for coding", "model_id": "music_v1", "music_length_ms": 30000})


class TestVoices(Base):
    def test_list_voices_read_only(self):
        vs = el.voices(KEY)
        self.assertEqual({v["id"] for v in vs}, {"21m00Tcm4TlvDq8NWUAT", "JBFqnCBsd6RMkjVDRZzb", "myClonedVoice0001"})
        rachel = [v for v in vs if v["name"] == "Rachel"][0]
        self.assertEqual(rachel["category"], "premade")
        self.assertTrue(rachel["preview_url"].startswith("https://"))
        self.assertEqual([(s["method"], s["path"]) for s in self.fake.seen], [("GET", "/v1/voices")])

    def test_voices_bad_key(self):
        with self.assertRaises(el.ProviderError) as c:
            el.voices("el-wrong-key-abcdefghijklmnop")
        self.assertEqual(c.exception.code, "auth")
        self.assertNotIn("el-wrong-key-abcdefghijklmnop", str(c.exception))


class TestErrors(Base):
    def test_401_bad_key_is_auth_and_scrubbed(self):
        bad = "el-wrong-key-0123456789ZZZZ"
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_multilingual_v2", "hi", key=bad, out_dir=self.out)
        e = c.exception
        self.assertEqual((e.code, e.exit_code, e.status), ("auth", 13, 401))
        self.assertNotIn(bad, json.dumps(e.to_dict()))
        self.assertNotIn(bad[:12], e.message)
        self.assertEqual(os.listdir(self.out), [])

    def test_401_quota_exceeded_is_quota(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_multilingual_v2", "QUOTA please", key=KEY, out_dir=self.out)
        self.assertEqual((c.exception.code, c.exception.exit_code, c.exception.status), ("quota", 7, 401))
        self.assertIn("quota", c.exception.message)

    def test_429_busy_is_quota(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("sound-effects", "BUSY", key=KEY, out_dir=self.out)
        self.assertEqual((c.exception.code, c.exception.status), ("quota", 429))

    def test_422_bad_voice_names_the_voice(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_multilingual_v2", "hi", {"voice": "noSuchVoice123"}, key=KEY, out_dir=self.out)
        e = c.exception
        self.assertEqual((e.code, e.exit_code, e.status), ("bad_input", 2, 422))
        self.assertIn("noSuchVoice123", e.message)

    def test_malformed_voice_id_refused_before_call(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_multilingual_v2", "hi", {"voice": "../voices"}, key=KEY, out_dir=self.out)
        self.assertEqual(c.exception.code, "bad_input")
        self.assertEqual(self.fake.seen, [])

    def test_500_is_provider(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("music_v1", "BOOM", key=KEY, out_dir=self.out)
        self.assertEqual((c.exception.code, c.exception.status), ("provider", 500))

    def test_non_audio_answer_is_provider(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_v3", "NOTAUDIO", key=KEY, out_dir=self.out)
        self.assertEqual(c.exception.code, "provider")
        self.assertEqual(os.listdir(self.out), [])

    def test_no_key(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_v3", "hi", out_dir=self.out)
        self.assertEqual((c.exception.code, c.exception.exit_code), ("no_key", 9))
        self.assertIn("ELEVENLABS_API_KEY", c.exception.message)

    def test_unknown_model(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("own:elevenlabs/nope", "hi", key=KEY)
        self.assertEqual((c.exception.code, c.exception.exit_code), ("not_found", 6))

    def test_empty_prompt(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_v3", "  ", key=KEY)
        self.assertEqual(c.exception.code, "bad_input")

    def test_network_down(self):
        with mock.patch.dict(os.environ, {el.BASE_ENV: "http://127.0.0.1:9/v1"}):
            with self.assertRaises(contract.MediaError) as c:
                el.run("eleven_v3", "hi", key=KEY, out_dir=self.out, timeout=5)
        self.assertIn(c.exception.code, ("network", "timeout"))
        self.assertNoKey(c.exception.to_dict())

    def test_http_base_refused_off_loopback(self):
        with mock.patch.dict(os.environ, {el.BASE_ENV: "http://api.elevenlabs.io/v1"}):
            with self.assertRaises(el.ProviderError) as c:
                el.generate("eleven_v3", "hi", {}, KEY)
        self.assertEqual(c.exception.code, "bad_input")

    def test_redirect_not_followed_with_key(self):
        def http(method, url, headers, body, timeout):
            return 302, {"Location": "https://elsewhere.example/"}, b""
        with self.assertRaises(el.ProviderError) as c:
            el.generate("eleven_v3", "hi", {"out_dir": self.out}, KEY, http=http)
        self.assertEqual(c.exception.code, "provider")
        self.assertIn("redirect", c.exception.message)

    def test_key_with_newline_refused(self):
        with self.assertRaises(el.ProviderError) as c:
            el.generate("eleven_v3", "hi", {}, "abc\ndef123456")
        self.assertEqual(c.exception.code, "auth")
        self.assertNotIn("def123456", str(c.exception))


class TestContract(Base):
    def test_models_catalog_shape(self):
        ids = [m["id"] for m in el.MODELS]
        self.assertEqual(len(ids), len(set(ids)))
        for m in el.MODELS:
            self.assertTrue(m["id"].startswith("own:elevenlabs/"))
            self.assertEqual((m["kind"], m["provider"]), ("audio", "elevenlabs"))
            self.assertIn(m["task"], ("tts", "sfx", "music"))
        self.assertEqual(el.PROVIDER["keys"], ["ELEVENLABS_API_KEY"])

    def test_error_codes_are_contract_codes(self):
        self.assertTrue(set(el.CODES) <= set(contract.CODES))

    @unittest.expectedFailure
    def test_contract_result_from_byte_audio_answer_AUDIO_CONTRACT(self):
        """docs/mediaprov/AUDIO-CONTRACT.md: contract.result_from should save audio BYTES as .mp3 / audio/mpeg.
        Today it writes an audio byte answer with an image extension (.png). Passes once the contract change lands."""
        r = contract.result_from({"files": [{"bytes": MP3}]}, "elevenlabs", "own:elevenlabs/eleven_v3", "audio",
                                 self.out)
        f = r["files"][0]
        self.assertEqual((f["mime"], f["kind"]), ("audio/mpeg", "audio"))
        self.assertTrue(f["path"].endswith(".mp3"), f["path"])


class TestCommandE2E(Base):
    """Runs the real command: python -m lp.mediaprov.elevenlabs ... against the fake API."""

    def _run(self, *args, key=KEY):
        env = dict(os.environ)
        env.pop(el.VAULT, None)
        if key:
            env[el.VAULT] = key
        env["PYTHONPATH"] = ROOT
        p = subprocess.run([sys.executable, "-m", "lp.mediaprov.elevenlabs"] + list(args), cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertNoKey(p.stdout + p.stderr)
        return p

    def test_gen_tts_json(self):
        p = self._run("gen", "eleven_multilingual_v2", "hello world", "--voice", "JBFqnCBsd6RMkjVDRZzb",
                      "--out", self.out, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual((r["ok"], r["kind"]), (True, "audio"))
        with open(r["files"][0]["path"], "rb") as fh:
            self.assertEqual(fh.read()[:3], b"ID3")

    def test_gen_sfx_plain(self):
        p = self._run("gen", "sound-effects", "rain on a tin roof", "--seconds", "3", "--out", self.out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.strip().endswith(".mp3"))

    def test_voices_json(self):
        p = self._run("voices", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(json.loads(p.stdout)["voices"]), 3)

    def test_bad_key_exit_13(self):
        p = self._run("gen", "eleven_v3", "hi", "--out", self.out, "--json", key="el-wrong-" + KEY[::-1])
        self.assertEqual(p.returncode, 13)
        self.assertEqual(json.loads(p.stdout)["error"]["code"], "auth")
        self.assertNotIn(KEY[::-1], p.stdout)

    def test_quota_exit_7(self):
        p = self._run("gen", "music_v1", "QUOTA song", "--out", self.out, "--json")
        self.assertEqual(p.returncode, 7)

    def test_bad_voice_exit_2(self):
        p = self._run("gen", "eleven_v3", "hi", "--voice", "ghostVoice999", "--out", self.out)
        self.assertEqual(p.returncode, 2)
        self.assertIn("ghostVoice999", p.stderr)

    def test_no_key_exit_9(self):
        p = self._run("gen", "eleven_v3", "hi", "--json", key=None)
        self.assertEqual(p.returncode, 9)

    def test_models(self):
        p = self._run("models", "--json", key=None)
        self.assertEqual(p.returncode, 0)
        d = json.loads(p.stdout)
        self.assertEqual((d["ok"], d["provider"]), (True, "elevenlabs"))
        self.assertEqual(len(d["models"]), len(el.MODELS))

    def test_no_key_message_matches_hint(self):
        p = self._run("gen", "eleven_v3", "hi", "--json", key=None)
        err = json.loads(p.stdout)["error"]
        self.assertNotIn("lpc keys add elevenlabs", err["message"] + err["hint"])
        self.assertIn("lp keys add ELEVENLABS_API_KEY", err["message"])
        self.assertIn("lp keys add ELEVENLABS_API_KEY", err["hint"])

    def test_usage_error_is_json_with_json(self):
        p = self._run("gen", "eleven_v3", "--json", key=None)
        self.assertEqual(p.returncode, 2)
        d = json.loads(p.stdout)
        self.assertEqual((d["ok"], d["error"]["code"]), (False, "usage"))

    def test_tts_setting_flags(self):
        p = self._run("gen", "eleven_multilingual_v2", "hi", "--stability", "0.3", "--similarity", "0.7",
                      "--style", "0.1", "--speed", "0.9", "--language", "en", "--out", self.out, "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        seen = self.fake.seen[-1]["body"]
        self.assertEqual(seen["voice_settings"], {"stability": 0.3, "similarity_boost": 0.7, "style": 0.1, "speed": 0.9})
        self.assertEqual(seen["language_code"], "en")

    def test_sfx_influence_flag(self):
        p = self._run("gen", "sound-effects", "door creak", "--influence", "0.5", "--out", self.out, "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.fake.seen[-1]["body"]["prompt_influence"], 0.5)


def _stub(status=200, headers=None, body=None, exc=None):
    def http(method, url, h, data, timeout):
        if exc is not None:
            raise exc
        return status, headers or {"content-type": "audio/mpeg"}, MP3 if body is None else body
    return http


class TestFixes(Base):
    def test_voice_settings_error_does_not_blame_voice(self):
        raw = json.dumps({"detail": {"status": "invalid_voice_settings",
                                     "message": "voice_settings.stability must be <=1"}}).encode()
        e = el._error(422, raw, KEY, voice=el.DEFAULT_VOICE)
        self.assertEqual(e.code, "bad_input")
        self.assertNotIn("no voice", e.message)
        self.assertNotIn(el.DEFAULT_VOICE, e.message)

    def test_voice_not_found_blames_voice(self):
        raw = json.dumps({"detail": {"status": "voice_not_found", "message": "gone"}}).encode()
        self.assertIn("no voice", el._error(404, raw, KEY, voice="abcdefgh1").message)
        raw = json.dumps({"detail": "Invalid voice id"}).encode()
        self.assertIn("no voice", el._error(400, raw, KEY, voice="abcdefgh1").message)

    def test_incomplete_read_is_network(self):
        import http.client
        for exc in (http.client.IncompleteRead(b"partial" + KEY.encode(), 100), http.client.LineTooLong("header"),
                    http.client.RemoteDisconnected("closed")):
            with self.assertRaises(el.ProviderError) as c:
                el.generate("eleven_v3", "hi", {"out_dir": self.out}, KEY, http=_stub(exc=exc))
            self.assertEqual(c.exception.code, "network")
            self.assertNoKey(c.exception.message)
            with self.assertRaises(contract.MediaError) as c:
                el.run("eleven_v3", "hi", key=KEY, out_dir=self.out, http=_stub(exc=exc))
            self.assertEqual((c.exception.code, c.exception.exit_code), ("network", 12))

    def test_run_bad_opts_is_media_error(self):
        with self.assertRaises(contract.MediaError) as c:
            el.run("eleven_v3", "hi", opts="x", key=KEY)
        self.assertEqual((c.exception.code, c.exception.exit_code), ("bad_input", 2))

    def test_request_id_colon_not_in_file_name(self):
        r = el.generate("eleven_v3", "hi", {"out_dir": self.out}, KEY,
                        http=_stub(headers={"content-type": "audio/mpeg", "request-id": "ab:cd"}))
        name = os.path.basename(r["files"][0]["path"])
        self.assertEqual(name, "elevenlabs-tts-abcd.mp3")
        self.assertEqual(r["job"], "ab:cd")

    def test_existing_file_never_overwritten(self):
        h = {"content-type": "audio/mpeg", "request-id": "same"}
        first = os.path.join(self.out, "elevenlabs-tts-same.mp3")
        with open(first, "wb") as f:
            f.write(b"keep")
        r = el.generate("eleven_v3", "hi", {"out_dir": self.out}, KEY, http=_stub(headers=h))
        self.assertEqual(os.path.basename(r["files"][0]["path"]), "elevenlabs-tts-same-2.mp3")
        with open(first, "rb") as f:
            self.assertEqual(f.read(), b"keep")

    def test_per_model_text_limit(self):
        with self.assertRaises(el.ProviderError) as c:
            el.generate("eleven_v3", "a" * 3001, {"out_dir": self.out}, KEY, http=_stub())
        self.assertEqual(c.exception.code, "bad_input")
        self.assertIn("3000", c.exception.message)
        r = el.generate("eleven_multilingual_v2", "a" * 6000, {"out_dir": self.out}, KEY, http=_stub())
        self.assertEqual(r["status"], "done")
        with self.assertRaises(el.ProviderError):
            el.generate("sound-effects", "a" * 5001, {"out_dir": self.out}, KEY, http=_stub())


if __name__ == "__main__":
    unittest.main()
