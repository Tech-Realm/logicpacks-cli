"""lpc gen on the lp/mediaprov registry (lp/lpc/gen_own.py, switched on in lp/lpc/cmd_gen.py by LPC_GEN_REGISTRY=1).

  - gen_own alone: which --model words it takes, the model list with has_key, the provider pick from own keys, files
    written where lpc gen writes them, the normalized result, plain errors with lpc exit codes, no key ever printed
  - the real command end to end: `python -m lp.lpc.main gen image|video --model <provider> --json` against fake servers
    for all 9 providers (tests/fakes/fake_mediaprov.py), with the flag on; with it off lpc gen is what it was
No real provider, no LogicPacks API, nothing paid. Stdlib unittest (pytest runs it too).
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.lpc import gen_own  # noqa: E402
from lp.mediaprov import contract, registry  # noqa: E402
from tests.fakes.fake_mediaprov import KEYS, MP4, PNG, FakeMediaprov  # noqa: E402

# the provider's --model word, the kind lpc gen asks for, the model gen_own runs for it
PROVIDERS = {
    "bfl": ("image", "own:bfl/flux-dev"),
    "ideogram": ("image", "own:ideogram/v3-turbo"),
    "kling": ("video", "own:kling/kling-v1"),
    "localgen": ("image", "local:comfyui"),
    "luma": ("image", "own:luma/photon-1"),
    "minimax": ("video", "own:minimax/MiniMax-Hailuo-2.3"),
    "recraft": ("image", "own:recraft/recraftv3"),
    "runway": ("image", "own:runway/gen4_image"),
    "stability": ("image", "own:stability/sd3.5-flash"),
}
SECRETS = [v for v in KEYS.values()]
SECRET_ENV_SUFFIX = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET", "_API_SECRET")


def clean_env(home, extra=None):
    env = {k: v for k, v in os.environ.items()
           if not (k.endswith(SECRET_ENV_SUFFIX) or k.startswith(("LP_MEDIAPROV_", "LPC_", "LP_OWN_", "LP_COMFYUI", "LP_A1111"))
                   or k in ("LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL"))}
    env.update({"LP_HOME": home, "HOME": home, "USERPROFILE": home, "LP_MEDIAPROV_NO_VAULT": "1", "LPC_API_OFF": "1",
                "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1"})
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


def dead_url():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:%d" % port


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeMediaprov().start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def setUp(self):
        self.tmpd = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpd.cleanup)
        self.tmp = os.path.realpath(self.tmpd.name)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.work = os.path.join(self.tmp, "proj")
        os.makedirs(self.work)
        del self.fake.seen[:]

    def no_secret(self, text):
        for s in SECRETS:
            self.assertNotIn(s, text, "a key was printed")


class InProcess(Base):
    """gen_own itself, in this process, with the environment patched."""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, clean_env(self.home, self.fake.env()), clear=True)
        p.start()
        self.addCleanup(p.stop)
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)

    def test_flag(self):
        self.assertFalse(gen_own.enabled())
        for v, on in (("1", True), ("true", True), ("on", True), ("0", False), ("", False), ("no", False)):
            with mock.patch.dict(os.environ, {"LPC_GEN_REGISTRY": v}):
                self.assertEqual(gen_own.enabled(), on, v)

    def test_which_model_words_it_takes(self):
        for w in ("bfl", "kling", "localgen", "own:bfl/flux-dev", "local:a1111", "local:comfyui/x.safetensors",
                  "own:runway/gen4_turbo"):
            self.assertTrue(gen_own.handles(w), w)
        # lp/ownmedia's own providers, credits ids and bare model names are not the registry's: their old paths keep them.
        # Unprefixed "<provider>/<model>" is how credits ids look: a gateway "kling/..." must never go to an own key.
        for w in ("own:openai/gpt-image-1-mini", "own:replicate/black-forest-labs/flux-schnell", "gpt-image-2-MF", "flux-dev",
                  "ray-2", "", None, "nobody/x", "bfl/flux-dev", "kling/kling-v2", "minimax/hailuo", "luma/ray-2", "own:nobody/x"):
            self.assertFalse(gen_own.handles(w), w)

    def test_models_list_every_registry_model_with_has_key(self):
        ms = gen_own.models("image")
        ids = {m["id"] for m in ms}
        self.assertEqual(ids, {m["id"] for m in registry.models("image")})
        self.assertFalse([m for m in ms if m["provider"] in ("kling", "minimax")], "video-only providers are not image models")
        self.assertTrue(all(m["has_key"] and m["key_source"] in ("env", "local") for m in ms))
        for m in ms:
            self.assertTrue(m["own"] and m["registry"])
            self.assertEqual(m["kind"], "image")
        self.no_secret(json.dumps(ms))
        vids = {m["provider"] for m in gen_own.models("video")}
        self.assertTrue({"kling", "minimax", "luma", "runway"} <= vids)
        with mock.patch.dict(os.environ, {"BFL_API_KEY": "", "KLING_SECRET_KEY": ""}):
            by = {m["provider"]: m for m in gen_own.models()}
            self.assertEqual((by["bfl"]["has_key"], by["bfl"]["key_source"]), (False, None))
            self.assertFalse(by["kling"]["has_key"], "kling needs both halves")
            self.assertTrue(by["kling"]["keys_all"])
            self.assertTrue(by["stability"]["has_key"])

    def test_vault_keys_count(self):
        os.environ.pop("BFL_API_KEY")
        os.environ.pop("LP_MEDIAPROV_NO_VAULT")
        vault = {"BFL_API_KEY": KEYS["BFL_API_KEY"]}
        with mock.patch("lp.ownmedia._vault_get", side_effect=lambda n: vault.get(n)):
            by = {m["provider"]: m for m in gen_own.models("image")}
            self.assertEqual((by["bfl"]["has_key"], by["bfl"]["key_source"]), (True, "vault"))
            r = gen_own.generate("image", "a fox", "bfl", out="v.png")
        self.assertEqual(r["provider"], "bfl")
        self.no_secret(json.dumps(r))

    def test_resolve(self):
        self.assertEqual(gen_own.resolve("image", "bfl")["id"], "own:bfl/flux-dev")
        self.assertEqual(gen_own.resolve("video", "runway", with_image=True)["id"], "own:runway/gen4_turbo")
        self.assertEqual(gen_own.resolve("image", "luma")["id"], "own:luma/photon-1")
        self.assertEqual(gen_own.resolve("video", "luma")["id"], "own:luma/ray-2")
        with self.assertRaises(contract.MediaError) as c:
            gen_own.resolve("image", "kling")
        self.assertEqual((c.exception.code, c.exception.exit_code), ("bad_input", 2))
        self.assertIn("lpc gen video --model kling", c.exception.hint)
        with self.assertRaises(contract.MediaError) as c:
            gen_own.resolve("video", "runway")                          # gen4_turbo needs a start picture
        self.assertIn("--start", c.exception.hint)
        with self.assertRaises(contract.MediaError) as c:
            gen_own.resolve("video", "own:bfl/flux-dev")
        self.assertEqual(c.exception.code, "bad_input")
        with self.assertRaises(contract.MediaError) as c:
            gen_own.resolve("image", "own:bfl/nope")
        self.assertEqual((c.exception.code, c.exception.exit_code), ("not_found", 6))

    def test_auto_pick_from_own_keys(self):
        self.assertEqual(gen_own.auto("image"), "own:bfl/flux-dev")          # registry order: the first keyed provider
        self.assertEqual(gen_own.auto("video"), "own:kling/kling-v1")
        keep = {"RECRAFT_API_TOKEN", "MINIMAX_API_KEY"}
        with mock.patch.dict(os.environ, {k: "" for k in KEYS if k not in keep}):
            self.assertEqual(gen_own.auto("image"), "own:recraft/recraftv3")
            self.assertEqual(gen_own.auto("video"), "own:minimax/MiniMax-Hailuo-2.3")
        with mock.patch.dict(os.environ, {k: "" for k in KEYS}):
            self.assertEqual(gen_own.auto("image"), "local:comfyui", "a local server answers: no key needed")
            self.assertIsNone(gen_own.auto("video"), "localgen video needs a workflow: not picked on its own")
            with mock.patch.dict(os.environ, {"LP_COMFYUI_URL": dead_url(), "LP_A1111_URL": dead_url()}):
                self.assertIsNone(gen_own.auto("image"))
                with self.assertRaises(contract.MediaError) as c:
                    gen_own.generate("image", "x")
                e = c.exception
                self.assertEqual((e.code, e.exit_code, e.lpc_code), ("no_key", 9, "missing_dependency"))
                self.assertIn("BFL_API_KEY", e.message)
                self.assertIn("BFL_API_KEY", e.hint)
                self.assertNotIn("lp keys add", e.hint)          # lpc never names lp's commands

    def test_every_provider_saves_where_lpc_gen_saves(self):
        for pid, (kind, mid) in PROVIDERS.items():
            with self.subTest(pid=pid):
                r = gen_own.generate(kind, "A red fox, in snow!", pid, ratio="1:1", seconds={"kling": 5, "minimax": 6}.get(pid))
                self.assertTrue(r["ok"])
                self.assertEqual((r["provider"], r["model"], r["kind"], r["route"], r["credits"], r["own_key"]),
                                 (pid, mid, kind, "own", 0, True))
                want = os.path.join(self.work, "creative", kind + "s")
                self.assertEqual(os.path.dirname(r["file"]), want)
                self.assertRegex(os.path.basename(r["file"]), r"^\d{8}-\d{6}-a-red-fox-in-snow(-\d+)?\.%s$"
                                 % ("png" if kind == "image" else "mp4"))
                with open(r["file"], "rb") as f:
                    self.assertEqual(f.read(), PNG if kind == "image" else MP4)
                self.assertEqual(r["bytes"], os.path.getsize(r["file"]))
                self.assertEqual(r["files"][0]["path"], r["file"])
                self.assertEqual(r["label"], registry.find(mid)["label"])
                self.no_secret(json.dumps(r))
        left = [n for n in os.listdir(os.path.join(self.work, "creative", "images")) if n.startswith(".lpc-gen-")]
        self.assertEqual(left, [], "the work folder is gone")

    def test_output_file_and_folder(self):
        r = gen_own.generate("image", "logo", "own:stability/stable-image-core", out=os.path.join("sub", "logo.png"))
        self.assertEqual(r["file"], os.path.join(self.work, "sub", "logo.png"))
        self.assertEqual(r["job"], "req-st1")
        other = os.path.join(self.tmp, "elsewhere")
        r = gen_own.generate("image", "x", "ideogram", folder=other)
        self.assertTrue(r["file"].startswith(os.path.join(other, "creative", "images")))
        self.assertEqual(sorted(os.listdir(os.path.join(self.work, "sub"))), ["logo.png"])

    def test_start_frame_goes_to_the_model(self):
        start = os.path.join(self.work, "frame.png")
        with open(start, "wb") as f:
            f.write(PNG)
        r = gen_own.generate("video", "she waves", "runway", start=start, out="w.mp4")
        self.assertEqual(r["model"], "own:runway/gen4_turbo")
        self.assertTrue(any(s["path"] == "/runway/v1/image_to_video" for s in self.fake.seen))
        with self.assertRaises(contract.MediaError) as c:
            gen_own.generate("video", "x", "runway", start=os.path.join(self.work, "missing.png"))
        self.assertEqual(c.exception.code, "bad_input")

    def test_bad_inputs(self):
        for prompt in ("", "  ", None):
            with self.assertRaises(contract.MediaError) as c:
                gen_own.generate("image", prompt, "bfl")
            self.assertEqual(c.exception.code, "bad_input")
        with self.assertRaises(contract.MediaError):
            gen_own.generate("audio", "x", "bfl")
        self.assertEqual(self.fake.seen, [], "nothing was sent")

    def test_wrong_key_is_forbidden_and_never_shown(self):
        bad = KEYS["STABILITY_API_KEY"][::-1]
        with mock.patch.dict(os.environ, {"STABILITY_API_KEY": bad}):
            with self.assertRaises(contract.MediaError) as c:
                gen_own.generate("image", "x", "stability")
        e = c.exception
        self.assertEqual((e.code, e.exit_code), ("auth", 13))
        self.assertNotIn(bad, e.message + json.dumps(e.to_dict()))

    def test_downloads_carry_no_key(self):
        for pid in ("bfl", "ideogram", "luma", "recraft", "runway"):
            gen_own.generate("image", "x", pid)
        dl = [s for s in self.fake.seen if s["path"].startswith("/files/")]
        self.assertGreaterEqual(len(dl), 5)
        self.assertFalse([s for s in dl if s["auth"]], "a file download carried a key")


    def test_progress_is_reported(self):
        seen = []
        gen_own.generate("video", "waves", "kling", seconds=5, on_progress=lambda st, p: seen.append((st, p)))
        self.assertEqual(seen[0], ("starting on %s" % registry.catalog()["providers"]["kling"]["label"], None))
        with mock.patch("lp.lpc.gen_own.time.sleep") as sl:
            tick = gen_own._ticker(lambda st, p: seen.append((st, p)), "Kling")
            tick(5)
        sl.assert_called_once_with(5)
        self.assertRegex(seen[-1][0], r"^waiting on Kling, \d+s$")

    def test_no_wait_is_a_usage_error_before_any_call(self):
        with self.assertRaises(contract.MediaError) as c:
            gen_own.generate("video", "waves", "minimax", wait=False)
        self.assertEqual((c.exception.code, c.exception.exit_code), ("bad_input", 2))
        self.assertIn("--credits --no-wait", c.exception.hint)
        self.assertEqual(self.fake.seen, [], "nothing was started")

    def test_pictures(self):
        a, b = os.path.join(self.work, "a.png"), os.path.join(self.work, "b.png")
        for p in (a, b):
            with open(p, "wb") as f:
                f.write(PNG)
        with self.assertRaises(contract.MediaError) as c:                 # one-picture models say so, not drop one
            gen_own.generate("video", "x", "runway", refs=[a, b])
        self.assertEqual(c.exception.code, "bad_input")
        self.assertIn("got 2", c.exception.message)
        self.assertEqual(self.fake.seen, [])
        gen_own.generate("image", "x", "ideogram", refs=[a, b])            # Ideogram takes several style references
        body = b"".join(s["body"] for s in self.fake.seen if s["path"].startswith("/ideogram"))
        self.assertEqual(body.count(b'name="style_reference_images"'), 2)
        with self.assertRaises(contract.MediaError) as c:
            gen_own.generate("image", "x", "bfl", refs=[os.path.join(self.work, "missing.png")])
        self.assertNotIn("<provider>", c.exception.hint)
        self.assertIn("picture file", c.exception.hint)

    def test_output_type_follows_the_bytes(self):
        r = gen_own.generate("image", "x", "bfl", out="b.jpg")
        sub = [s for s in self.fake.seen if s["method"] == "POST" and s["path"].startswith("/bfl/")]
        self.assertIn('"output_format": "jpeg"', sub[0]["body"].decode())  # asked BFL for a JPEG
        # the fake sends PNG anyway: the file says what it is
        self.assertEqual(r["file"], os.path.join(self.work, "b.png"))
        self.assertEqual(r["files"][0]["mime"], "image/png")
        self.assertIn("saved as b.png, not b.jpg", r["note"])
        self.assertFalse(os.path.exists(os.path.join(self.work, "b.jpg")))
        r = gen_own.generate("image", "x", "recraft", out="r.png")
        self.assertEqual(r["file"], os.path.join(self.work, "r.png"))
        self.assertNotIn("note", r)

    @unittest.skipIf(os.name == "nt", "chmod 0500 does not make a folder read-only on Windows")
    def test_unwritable_output_folder(self):
        ro = os.path.join(self.work, "ro")
        os.makedirs(ro)
        os.chmod(ro, 0o500)
        self.addCleanup(os.chmod, ro, 0o700)
        with self.assertRaises(contract.MediaError) as c:
            gen_own.generate("image", "x", "bfl", out=os.path.join(ro, "sub", "x.png"))
        self.assertEqual(c.exception.code, "bad_input")
        self.assertIn("folder you can write to", c.exception.hint)
        self.assertEqual(self.fake.seen, [])


class NetworkErrors(unittest.TestCase):
    """contract.error_from: an adapter's own "provider" error for a connection failure is network (exit 12)."""

    class PErr(Exception):
        def __init__(self, code, message, status=None):
            super().__init__(message)
            self.code, self.message, self.status = code, message, status

    def test_mapping(self):
        P = self.PErr
        for msg in ("cannot reach BFL starting the job: [Errno 61] Connection refused", "could not reach 127.0.0.1: refused",
                    "could not reach Luma at api.lumalabs.ai: x", "cannot reach Ideogram: [Errno 8] nodename"):
            self.assertEqual(contract.error_from(P("provider", msg), "bfl").code, "network", msg)
        self.assertEqual(contract.error_from(P("provider", "could not reach x", status=502), "bfl").code, "provider")
        self.assertEqual(contract.error_from(P("provider", "could not save the image in /x: denied"), "recraft").code,
                         "provider")
        import urllib.error
        try:
            try:
                raise urllib.error.URLError("refused")
            except urllib.error.URLError:
                raise P("provider", "Runway broke off")
        except P as e:
            self.assertEqual(contract.error_from(e, "runway").code, "network")
        e = contract.error_from(P("provider", "could not reach x"), "bfl")
        self.assertEqual((e.lpc_code, e.exit_code), ("network", 12))


class CmdGenWiring(Base):
    """lp/lpc/cmd_gen with LPC_GEN_REGISTRY on and off (in process)."""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, clean_env(self.home, self.fake.env()), clear=True)
        p.start()
        self.addCleanup(p.stop)
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)

    def run_main(self, *argv):
        from lp.lpc import cmd_gen
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cmd_gen.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_off_by_default_the_registry_is_never_asked(self):
        from lp.lpc import cmd_gen
        boom = mock.MagicMock(side_effect=AssertionError("the registry path ran with the flag off"))
        with mock.patch.object(gen_own, "generate", boom), mock.patch.object(gen_own, "models", boom), \
                mock.patch.object(gen_own, "auto", boom), mock.patch.object(cmd_gen, "gateway_models", return_value=[]):
            ms = cmd_gen.models("image")
            self.assertFalse([m for m in ms if m.get("registry")])
            rc, out, err = self.run_main("image", "x", "-m", "own:bfl/flux-dev", "--json")
        self.assertEqual(rc, 1, out + err)                               # as before: lp/ownmedia has no such model
        self.assertIn("no own image model", out)

    def test_on_pick_and_auto(self):
        from lp.lpc import cmd_gen
        os.environ["LPC_GEN_REGISTRY"] = "1"
        with mock.patch.object(cmd_gen, "_credentials", return_value=None), \
                mock.patch.object(cmd_gen, "gateway_models", return_value=[]):
            self.assertEqual(cmd_gen.pick("image", "bfl"), ("own", "bfl"))
            self.assertEqual(cmd_gen.pick("image"), ("own", "own:bfl/flux-dev"))
            self.assertEqual(cmd_gen.pick("image", "gpt-image-2-MF"), ("credits", "gpt-image-2-MF"), "credits ids stay credits")
        gw = [{"id": "gpt-image-2-MF", "kind": "image", "available": True, "own": False}]
        with mock.patch.object(cmd_gen, "_credentials", return_value=None), \
                mock.patch.object(cmd_gen, "gateway_models", return_value=gw):
            self.assertEqual(cmd_gen.pick("image"), ("credits", "gpt-image-2-MF"), "the credits route is unchanged")
            self.assertEqual(cmd_gen.pick("image", prefer="own"), ("own", "own:bfl/flux-dev"))

    def test_on_credits_never_runs_an_own_key_model(self):
        from lp.lpc import cmd_gen
        os.environ["LPC_GEN_REGISTRY"] = "1"
        for m in ("bfl", "own:kling/kling-v1", "local:comfyui"):
            with self.assertRaises(contract.MediaError) as c:
                cmd_gen.pick("image", m, prefer="credits")
            self.assertEqual(c.exception.exit_code, 2, m)
        with mock.patch.object(cmd_gen, "gateway_models", return_value=[]):
            rc, out, err = self.run_main("image", "x", "-m", "bfl", "--credits", "--json")
        self.assertEqual((rc, json.loads(out)["code"]), (2, "usage"))
        self.assertEqual(self.fake.seen, [], "the own key was not used")
        self.assertEqual(cmd_gen.pick("image", "kling/kling-v2"), ("credits", "kling/kling-v2"), "unprefixed ids stay credits")

    def test_on_own_first_is_asked_once(self):
        import types
        from lp.lpc import cmd_gen
        os.environ["LPC_GEN_REGISTRY"] = "1"
        none = types.SimpleNamespace(route="none", why="Sign in first")
        with mock.patch.object(cmd_gen, "_credentials", return_value=none), \
                mock.patch.object(cmd_gen, "gateway_models", return_value=[]), \
                mock.patch.object(cmd_gen, "_own_first", return_value="own:bfl/flux-dev") as of:
            self.assertEqual(cmd_gen.pick("image"), ("own", "own:bfl/flux-dev"))
        self.assertEqual(of.call_count, 1)

    def test_on_no_route_sees_registry_keys(self):
        import types
        from lp.lpc import cmd_gen
        os.environ["LPC_GEN_REGISTRY"] = "1"
        none = types.SimpleNamespace(route="none", why="Sign in first")
        with mock.patch.object(cmd_gen, "_credentials", return_value=none), \
                mock.patch.object(cmd_gen, "gateway_models", return_value=[]):
            self.assertEqual(cmd_gen.pick("image"), ("own", "own:bfl/flux-dev"))
            with mock.patch.dict(os.environ, {k: "" for k in KEYS}), \
                    mock.patch.dict(os.environ, {"LP_COMFYUI_URL": dead_url(), "LP_A1111_URL": dead_url()}):
                with self.assertRaises(cmd_gen.NoRoute):
                    cmd_gen.pick("image")

    def test_on_models_text_and_json(self):
        os.environ["LPC_GEN_REGISTRY"] = "1"
        os.environ["BFL_API_KEY"] = ""
        from lp.lpc import cmd_gen
        with mock.patch.object(cmd_gen, "gateway_models", return_value=[]):
            rc, out, err = self.run_main("image", "--models")
            self.assertEqual(rc, 0, err)
            self.assertIn("own:stability/stable-image-core", out)
            self.assertRegex(out, r"own:bfl/flux-dev .* no key here: BFL_API_KEY or BFL_KEY")
            self.assertIn("your own Stability AI key", out)
            rc, out, err = self.run_main("image", "--models", "--json")
        by = {m["id"]: m for m in json.loads(out)["models"]}
        self.assertFalse(by["own:bfl/flux-dev"]["has_key"])
        self.assertTrue(by["own:recraft/recraftv3"]["has_key"])

    def test_on_errors_exit_with_lpc_codes(self):
        os.environ["LPC_GEN_REGISTRY"] = "1"
        rc, out, err = self.run_main("image", "x", "-m", "kling", "--json")
        self.assertEqual(rc, 2)
        d = json.loads(out)
        self.assertEqual((d["code"], d["provider_code"]), ("usage", "bad_input"))
        self.assertIn("lpc gen video --model kling", d["hint"])
        os.environ["LUMAAI_API_KEY"] = ""
        rc, out, err = self.run_main("image", "x", "-m", "luma")
        self.assertEqual(rc, 9)
        self.assertIn("LUMAAI_API_KEY", err)


class CommandEndToEnd(Base):
    """The real `lpc gen` (python -m lp.lpc.main) in its own process against the fake providers."""

    def lpc(self, *args, env=None, timeout=90):
        e = clean_env(self.home, dict(self.fake.env(), LPC_GEN_REGISTRY="1"))
        for k, v in (env or {}).items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        t = time.monotonic()
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), capture_output=True, text=True, env=e,
                           cwd=self.work, timeout=timeout)
        r.elapsed = time.monotonic() - t
        self.no_secret(r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        return r

    def one_json(self, r):
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, "--json prints one JSON object: %r / %r" % (r.stdout, r.stderr))
        return json.loads(lines[0])

    def test_all_nine_providers(self):
        for pid, (kind, mid) in PROVIDERS.items():
            with self.subTest(pid=pid):
                out = os.path.join("out", "%s.%s" % (pid, "png" if kind == "image" else "mp4"))
                r = self.lpc("gen", kind, "a red fox in snow", "--model", pid, "--ratio", "16:9", "-o", out, "--json")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                d = self.one_json(r)
                self.assertEqual((d["ok"], d["provider"], d["model"], d["kind"], d["route"], d["own_key"], d["credits"]),
                                 (True, pid, mid, kind, "own", True, 0))
                self.assertEqual(d["file"], os.path.join(self.work, out))
                with open(d["file"], "rb") as f:
                    self.assertEqual(f.read(), PNG if kind == "image" else MP4)
                self.assertEqual(len(d["files"]), 1)
                self.assertEqual(d["files"][0]["mime"], "image/png" if kind == "image" else "video/mp4")
                self.assertIn("elapsed_s", d)

    def test_image_with_each_image_model_id(self):
        """lpc gen image --model <full id> for one image model of every provider that makes images."""
        for pid in registry.ADAPTERS:
            ms = [m for m in registry.models("image", provider=pid) if not m.get("needs_image")]
            if not ms:
                continue
            mid = ms[0]["id"] if pid != "stability" else ms[-1]["id"]
            with self.subTest(model=mid):
                r = self.lpc("gen", "image", "a lamp", "--model", mid, "--json")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                d = self.one_json(r)
                self.assertEqual((d["model"], d["provider"]), (mid, pid))
                self.assertTrue(d["file"].startswith(os.path.join(self.work, "creative", "images")), d["file"])

    def test_video_only_provider_on_image_says_what_to_run(self):
        for pid in ("kling", "minimax"):
            r = self.lpc("gen", "image", "x", "--model", pid, "--json")
            d = self.one_json(r)
            self.assertEqual((r.returncode, d["error"]["code"], d["provider_code"]), (2, "usage", "bad_input"))
            self.assertIn("lpc gen video --model %s" % pid, d["error"]["hint"])

    def test_models_json_has_key_flags(self):
        r = self.lpc("gen", "image", "--models", "--json", env={"IDEOGRAM_API_KEY": None})
        self.assertEqual(r.returncode, 0, r.stderr)
        ms = [m for m in self.one_json(r)["models"] if m.get("registry")]
        self.assertEqual({m["id"] for m in ms}, {m["id"] for m in registry.models("image")})
        by = {m["provider"]: m["has_key"] for m in ms}
        self.assertFalse(by["ideogram"])
        self.assertTrue(by["bfl"] and by["stability"] and by["localgen"])

    def test_auto_pick_without_model(self):
        r = self.lpc("gen", "image", "a fox", "--json", env={"BFL_API_KEY": None, "IDEOGRAM_API_KEY": None})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = self.one_json(r)
        self.assertEqual(d["provider"], "luma", "the first provider with a key, registry order")
        self.assertLess(r.elapsed, 30)

    def test_errors(self):
        bad = self.lpc("gen", "image", "x", "--model", "stability", "--json",
                       env={"STABILITY_API_KEY": KEYS["STABILITY_API_KEY"][::-1]})
        d = self.one_json(bad)
        self.assertEqual((bad.returncode, d["error"]["code"], d["provider_code"]), (13, "forbidden", "auth"))
        self.assertNotIn(KEYS["STABILITY_API_KEY"][::-1], bad.stdout + bad.stderr)
        nk = self.lpc("gen", "image", "x", "--model", "recraft", "--json", env={"RECRAFT_API_TOKEN": None})
        d = self.one_json(nk)
        self.assertEqual((nk.returncode, d["error"]["code"], d["provider_code"]), (9, "missing_dependency", "no_key"))
        self.assertIn("RECRAFT_API_TOKEN", d["error"]["message"] + d["error"]["hint"])
        nf = self.lpc("gen", "image", "x", "--model", "own:bfl/nope", "--json")
        self.assertEqual((nf.returncode, self.one_json(nf)["error"]["code"]), (6, "not_found"))
        down = self.lpc("gen", "image", "x", "--model", "stability", "--json", env={"LP_MEDIAPROV_STABILITY_BASE": dead_url()})
        self.assertEqual((down.returncode, self.one_json(down)["error"]["code"]), (12, "network"))

    def test_every_cloud_provider_down_is_network(self):
        """Key set, provider unreachable (connection refused): exit 12 / network for all 8 cloud providers."""
        bases = {"bfl": "/bfl", "ideogram": "/ideogram", "kling": "/kling", "luma": "/luma", "minimax": "/minimax",
                 "recraft": "/recraft/v1", "runway": "/runway/v1", "stability": "/stability"}
        kinds = {"kling": "video", "minimax": "video"}
        dead = dead_url()
        for pid, path in bases.items():
            with self.subTest(pid=pid):
                r = self.lpc("gen", kinds.get(pid, "image"), "x", "--model", pid, "--json",
                             env={"LP_MEDIAPROV_%s_BASE" % pid.upper(): dead + path})
                d = self.one_json(r)
                self.assertEqual((r.returncode, d["error"]["code"], d["provider_code"]), (12, "network", "network"),
                                 r.stdout)

    def test_no_wait_and_credits_with_a_registry_model(self):
        r = self.lpc("gen", "video", "waves", "--model", "minimax", "--no-wait", "--json")
        d = self.one_json(r)
        self.assertEqual((r.returncode, d["error"]["code"]), (2, "usage"))
        self.assertIn("--no-wait", d["error"]["message"])
        r = self.lpc("gen", "image", "x", "--model", "bfl", "--credits", "--json")
        self.assertEqual((r.returncode, self.one_json(r)["error"]["code"]), (2, "usage"))
        self.assertEqual(self.fake.seen, [], "nothing was started on an own key")

    def test_no_key_hints_name_registry_keys(self):
        env = {k: None for k in KEYS}
        env.update({"LP_COMFYUI_URL": dead_url(), "LP_A1111_URL": dead_url()})
        r = self.lpc("gen", "image", "x", "--own", "--json", env=env)
        d = self.one_json(r)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("BFL_API_KEY", d["error"]["message"] + (d["error"].get("hint") or ""))
        r = self.lpc("gen", "image", "x", "--json", env=env)
        d = self.one_json(r)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("BFL_API_KEY", d["error"]["message"] + (d["error"].get("hint") or ""), d)

    def test_output_jpg_name_tells_the_truth(self):
        r = self.lpc("gen", "image", "x", "--model", "recraft", "-o", "x.jpg", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = self.one_json(r)
        self.assertEqual(d["file"], os.path.join(self.work, "x.png"))
        self.assertIn("image/png", d["note"])

    def test_flag_off_is_the_old_path(self):
        """Without LPC_GEN_REGISTRY the same commands go where they went before this bridge."""
        r = self.lpc("gen", "image", "x", "--model", "own:bfl/flux-dev", "--json", env={"LPC_GEN_REGISTRY": None})
        d = self.one_json(r)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no own image model", d["error"]["message"])
        r = self.lpc("gen", "image", "--models", "--json", env={"LPC_GEN_REGISTRY": None})
        self.assertEqual(r.returncode, 0)
        self.assertFalse([m for m in self.one_json(r)["models"] if m.get("registry")])
        self.assertEqual(self.fake.seen, [], "no registry provider was called")


if __name__ == "__main__":
    unittest.main()
