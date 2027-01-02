"""lpc gen signed in with the LogicPacks API down (the fixed offline gaps OFF-09..OFF-12, owner M4, lp/lpc/cmd_gen.py).

Each test runs the real command (python -m lp.lpc.main, a subprocess) with the repro harness of test_offline_gap_repros.py:
a fresh HOME / LP_HOME, no provider keys, a made-up LogicPacks key, every API and proxy address at a dead server (a closed
port, a server that never answers, a 503 server). Nothing goes to the internet; nothing is paid.

  OFF-09  fresh run (no probe cached): exit 4 api_unavailable, a plain "not answering" sentence, an own-key hint
  OFF-10  a 503 API is not waited on (no gateway call, no retries once the probe says offline)
  OFF-11  second run (the 'down' state cached by `lpc whoami`): exit 4, not 3; api_unavailable is in gen's documented exits
  -m      an explicit credits model gets the same exit 4 (it used to reach the gateway: exit 1, or 30 s+ on a 503)
  OFF-12  gen --models says credits' models are not listed because the API is not answering; --json carries api: false
Images and videos both.

Run: python -m unittest tests.lpc_e2e.test_offline_gen      (about 10 s)
"""
import os
import sys
import unittest

try:
    from . import test_e2e_offline as S
    from . import test_offline_gap_repros as R
except ImportError:          # run as a plain script / from a path without the package
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_e2e_offline as S
    import test_offline_gap_repros as R

KINDS = ("image", "video")
HINT = "lpc keys add"


def setUpModule():
    R.setUpModule()


def tearDownModule():
    R.tearDownModule()


def gen(name, kind, mode, *extra, pre=()):
    argv = ["gen", kind] + (["a red cube"] if "--models" not in extra else []) + list(extra)
    if kind == "video" and "--models" not in extra:
        argv.append("--no-wait")
    return R.lpc(name, argv, mode, key=True, pre=pre)


class Off09GenFreshOffline(unittest.TestCase):
    """Signed in, nothing cached: every kind of 'down' gives exit 4 with a sentence and an own-key hint."""

    @classmethod
    def setUpClass(cls):
        cls.api_unavailable = R.exit_code("api_unavailable")
        cls.runs = {(k, mo, j): gen("f9-%s-%s-%s" % (k, mo, j), k, mo, *(["--json"] if j else []))
                    for k in KINDS for mo in ("closed", "503", "blackhole") for j in (False, True)}

    def test_api_unavailable(self):
        self.assertEqual(self.api_unavailable, 4)
        for key, r in self.runs.items():
            with self.subTest(key=key):
                self.assertEqual(r["rc"], self.api_unavailable, r["text"])
                self.assertTrue(S._says_offline(r["text"]), r["text"])
                self.assertIn(HINT, r["text"])
                self.assertIn("model", r["text"])
                self.assertTrue(R.plain(r["text"]), r["text"])
                self.assertNotIn("Traceback", r["text"])
                self.assertNotIn(S.FAKE_KEY, r["text"])

    def test_json_error_shape(self):
        for (k, mo, j), r in self.runs.items():
            if not j:
                continue
            with self.subTest(kind=k, mode=mo):
                d = R.js(r)
                self.assertIs(d.get("ok"), False, r["out"])
                self.assertEqual(d["error"]["code"], "api_unavailable")
                self.assertIn(HINT, d["error"].get("hint") or "")
                self.assertIn(k, d["error"]["message"])

    def test_human_hint_names_providers(self):
        r = self.runs[("image", "closed", False)]
        self.assertIn("lpc keys add <provider>", r["text"])
        self.assertIn("openai", r["text"])


class Off10Gen503Slow(unittest.TestCase):
    """A 503 API: the short probe answers for it, so gen and --models return at once (no 6 s gateway wait, no retries)."""

    @classmethod
    def setUpClass(cls):
        cls.runs = [gen("f10-models-%s" % k, k, "503", "--models", "--json") for k in KINDS]
        cls.runs += [gen("f10-gen-%s" % k, k, "503", "--json") for k in KINDS]
        cls.runs += [gen("f10-warm-models-%s" % k, k, "503", "--models", pre=[["whoami"]]) for k in KINDS]

    def test_503_answers_fast(self):
        for r in self.runs:
            with self.subTest(text=r["text"][:120]):
                self.assertFalse(r["hung"])
                self.assertLess(r["s"], 2.5, "took %.1fs" % r["s"])      # was ~6 s (GATEWAY_WAIT + 503 retries)
                self.assertLessEqual(r["s"], S.BUDGET["503"])
                self.assertNotIn(S.RAW_MARKER, r["text"])


class Off11GenWarmExitCode(unittest.TestCase):
    """Second run, the 'down' state cached by `lpc whoami`: exit 4 api_unavailable (was 3 not_signed_in)."""

    @classmethod
    def setUpClass(cls):
        cls.api_unavailable = R.exit_code("api_unavailable")
        cls.runs = {(k, j): gen("f11-%s-%s" % (k, j), k, "closed", *(["--json"] if j else []), pre=[["whoami"]])
                    for k in KINDS for j in (False, True)}
        cls.exits = S._target_py("import json; from lp.lpc import cmd_gen; print(json.dumps(cmd_gen.SPEC['exits']))",
                                 S._base_env(R._STATE["tmp"], "http://127.0.0.1:1", R._STATE["bindir"], "probe"))

    def test_exit_api_unavailable(self):
        self.assertIn("api_unavailable", self.exits)
        for key, r in self.runs.items():
            with self.subTest(key=key):
                self.assertEqual(r["rc"], self.api_unavailable, r["text"])
                self.assertTrue(S._says_offline(r["text"]), r["text"])
                self.assertIn(HINT, r["text"])


class Off12GenModelsSilent(unittest.TestCase):
    """gen --models signed in with the API down says why credits' models are missing; --json has api: false."""

    @classmethod
    def setUpClass(cls):
        cls.human = {k: gen("f12-h-%s" % k, k, "closed", "--models") for k in KINDS}
        cls.json = {k: gen("f12-j-%s" % k, k, "closed", "--models", "--json") for k in KINDS}

    def test_says_api_down(self):
        for k in KINDS:
            with self.subTest(kind=k):
                h, j = self.human[k], self.json[k]
                self.assertEqual(h["rc"], 0, h["text"])
                self.assertTrue(S._says_offline(h["text"]), h["text"])
                self.assertIn(HINT, h["text"])
                d = R.js(j)
                self.assertEqual((j["rc"], d.get("ok"), d.get("models"), d.get("api")), (0, True, [], False), j["out"])
                self.assertTrue(S._says_offline(d.get("note") or ""), d)


class OffGenExplicitCreditsModel(unittest.TestCase):
    """-m <a credits model> signed in with the API down: the same exit 4 api_unavailable, fast, no gateway URL on screen."""

    @classmethod
    def setUpClass(cls):
        cls.api_unavailable = R.exit_code("api_unavailable")
        cls.runs = {(k, mo): gen("fm-%s-%s" % (k, mo), k, mo, "-m", "fal-ai/flux/schnell" if k == "image" else "fal-ai/veo3",
                                 *(["--json"] if mo == "503" else []))
                    for k in KINDS for mo in ("closed", "503", "blackhole")}

    def test_api_unavailable(self):
        for (k, mo), r in self.runs.items():
            with self.subTest(kind=k, mode=mo):
                self.assertFalse(r["hung"], r["text"])
                self.assertEqual(r["rc"], self.api_unavailable, r["text"])
                self.assertTrue(S._says_offline(r["text"]), r["text"])
                self.assertIn(HINT, r["text"])
                self.assertNotIn("/v1/v1", r["text"])
                self.assertNotIn(S.FAKE_KEY, r["text"])
                self.assertLessEqual(r["s"], S.BUDGET[mo], "took %.1fs" % r["s"])
                if mo != "blackhole":
                    self.assertLess(r["s"], 2.5, "took %.1fs" % r["s"])


class SignedOutUnchanged(unittest.TestCase):
    """Signed out with the API down is still 'sign in or add your own key' (exit 3), not api_unavailable."""

    def test_signed_out(self):
        for k in KINDS:
            r = R.lpc("f-out-%s" % k, ["gen", k, "a red cube"], "closed")
            self.assertEqual(r["rc"], R.exit_code("not_signed_in"), r["text"])


if __name__ == "__main__":
    unittest.main()
