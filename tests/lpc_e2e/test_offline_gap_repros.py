"""One small repro per owner-tagged offline gap (tests/lpc_e2e/offline_gaps.py BUGS), so each owner can see their bug in
seconds without the ~90 s offline matrix (test_e2e_offline.py).

Every repro runs the real command (python -m lp.lpc.main, a subprocess) against one kind of "down" (a closed port, a
server that never answers, a 503 server), with a fresh HOME / LP_HOME, no provider keys and every proxy at the dead server,
exactly as the matrix does (its helpers are reused). Nothing goes to the internet; nothing is rented, published or spent.

Layout of each repro class:
  setUpClass  runs the command(s) and checks the harness reached the code path in question (an error there is a plain
              error, never an expected failure: a broken repro cannot pass as "still a bug");
  test_<bug>  asserts what the command SHOULD do, marked @gap("OFF-nn"): an expected failure today.
When the owner fixes the bug, the test passes, which is reported as an unexpected success (red under unittest and pytest):
drop the @gap marker, then the KNOWN_GAPS entries the offline suite now calls stale, then the BUGS entry.

Run: python -m pytest -q tests/lpc_e2e/test_offline_gap_repros.py        (about 55 s; -k Off07 for one bug)
  or python -m unittest tests.lpc_e2e.test_offline_gap_repros
  LPC_GAP_SHOW=1 runs the @gap tests as plain tests, so each one shows why it fails today.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

try:
    from . import test_e2e_offline as S
    from .offline_gaps import BUGS, OWNERS
except ImportError:          # run as a plain script / from a path without the package
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_e2e_offline as S
    from offline_gaps import BUGS, OWNERS


def gap(bug_id):
    """Marks a test as the repro of BUGS[bug_id]: an expected failure until the owner fixes it (then: unexpected success)."""
    if bug_id not in BUGS:
        raise KeyError(bug_id)

    def wrap(fn):
        if not os.environ.get("LPC_GAP_SHOW"):       # LPC_GAP_SHOW=1: run as plain tests to see each failure in full
            fn = unittest.expectedFailure(fn)
        fn.gap_bug = bug_id
        return fn
    return wrap


# ------------------------------------------------------------------ one shared set of dead servers + homes for the module
_STATE = {}


def setUpModule():
    tmp = tempfile.mkdtemp(prefix="lpc-gaprepro-")
    _STATE.update(tmp=tmp, homes=[], bindir=S._fake_lpws_dir(tmp), blackhole=S._Blackhole(), down503=S._Down503(),
                  closed=S._closed_port())


def tearDownModule():
    tmp = _STATE.get("tmp")
    try:
        if tmp:      # servers `lpc share` started (it starts `lpc code` first): stop them in every home this module made
            for h in _STATE["homes"]:
                S._run(["stop", "--all"], S._base_env(tmp, "http://127.0.0.1:1", _STATE["bindir"], h), tmp)
    finally:
        for k in ("blackhole", "down503"):
            if _STATE.get(k):
                _STATE[k].close()
        if tmp and os.path.basename(tmp).startswith("lpc-gaprepro-"):     # only the folder this module made
            shutil.rmtree(tmp, ignore_errors=True)


def _base(mode):
    port = {"closed": _STATE["closed"], "blackhole": _STATE["blackhole"].port, "503": _STATE["down503"].port}[mode]
    return "http://127.0.0.1:%d" % port


def lpc(name, argv, mode, key=False, pre=(), env=None, limit=None):
    """Run `lpc ARGV --no-open --no-input` in the fresh home `name` against `mode`; `pre` runs first in the same home.
    limit: kill it after this many seconds (reported as hung). Returns the matrix's run dict + "text" (out + err)."""
    tmp = _STATE["tmp"]
    if name not in _STATE["homes"]:
        _STATE["homes"].append(name)
    e = S._base_env(tmp, _base(mode), _STATE["bindir"], name)
    if key:
        e["LOGICPACKS_API_KEY"] = S.FAKE_KEY
    for k, v in (env or {}).items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    d = os.path.join(tmp, "proj", name)
    if not os.path.isdir(d):
        os.makedirs(d)
        with open(os.path.join(d, "index.html"), "w") as f:
            f.write("<!doctype html><title>repro</title><p>hello</p>\n")
    fmt = lambda a: [x.format(dir=d) for x in a] + ["--no-open", "--no-input"]
    for p in pre:
        S._run(fmt(p), e, d)
    r = _run_limited(fmt(argv), e, d, limit or S.HARD_KILL)
    r["text"] = r["out"] + "\n" + r["err"]
    return r


def _run_limited(argv, env, cwd, limit):
    t0 = time.perf_counter()
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if S.IS_WIN else {"start_new_session": True}
    p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    hung = False
    try:
        so, se = p.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        hung = True
        S._kill_tree(p)
        try:
            so, se = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            so, se = b"", b""
    return {"rc": None if hung else p.returncode, "s": time.perf_counter() - t0, "hung": hung,
            "out": so.decode(errors="replace"), "err": se.decode(errors="replace")}


def js(r):
    """The one JSON object on stdout (--json)."""
    lines = [x for x in r["out"].strip().splitlines() if x.strip()]
    return json.loads(lines[-1]) if lines else {}


def exit_code(name):
    return S._target_py("import json; from lp.lpc import out; print(json.dumps(out.EXIT[%r][0]))" % name,
                        S._base_env(_STATE["tmp"], "http://127.0.0.1:1", _STATE["bindir"], "probe"))


class Repro(unittest.TestCase):
    bug = None

    @classmethod
    def owner(cls):
        return BUGS[cls.bug]["owner"]

    def need(self, ok, what, r=None):
        """A harness precondition (setUpClass): raise a plain error, never an expected failure."""
        if not ok:
            raise RuntimeError("repro of %s did not reach its code path: %s%s" % (
                self.bug, what, "\n--- output\n" + r["text"][-1500:] if r else ""))

    @classmethod
    def pre(cls, ok, what, r=None):
        cls.need(cls, ok, what, r)


def plain(text):
    """No library text (urllib / socket reprs, HTTP status lines) and no raw 503 body."""
    return not S.RAW_ERR_RE.search(text) and S.RAW_MARKER not in text


# ------------------------------------------------------------------ M0: binaries manifest, lpc update
class Off01ManifestRawError(Repro):
    bug = "OFF-01"

    @classmethod
    def setUpClass(cls):
        cls.runs = [lpc("o1-update-" + mo, ["update"], mo) for mo in ("closed", "503")]
        cls.runs += [lpc("o1-mail-" + mo, ["mail", "accounts"], mo, env={"LPC_BIN_DIR": None}) for mo in ("closed", "503")]
        for r in cls.runs:
            cls.pre(r["rc"] not in (0, None) and "manifest" in r["text"], "a manifest error", r)

    @gap("OFF-01")
    def test_plain_sentence(self):
        for r in self.runs:
            self.assertTrue(plain(r["text"]), r["text"])
            self.assertTrue(S._says_offline(r["text"]), r["text"])


class Off02ManifestSlow(Repro):
    bug = "OFF-02"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o2-update", ["update"], "blackhole", limit=S.BUDGET["blackhole"] + 3)
        cls.pre(cls.r["s"] >= 1.0, "the blackhole held the command at all", cls.r)

    @gap("OFF-02")
    def test_gives_up_in_budget(self):
        if S.SLACK > 1:      # a widened budget (LPC_SLACK) may be all that hides this slow gap: it would pass as "fixed"
            self.skipTest("LPC_SLACK widens the budget this repro measures")
        self.assertFalse(self.r["hung"], "still waiting after %.1fs" % self.r["s"])
        self.assertLessEqual(self.r["s"], S.BUDGET["blackhole"])


class Off03UpdateExitCode(Repro):
    bug = "OFF-03"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o3-update", ["update", "--json"], "closed")
        cls.pre(cls.r["rc"] not in (0, None) and js(cls.r).get("ok") is False, "a JSON failure", cls.r)

    @gap("OFF-03")
    def test_exit_network(self):
        self.assertEqual(self.r["rc"], exit_code("network"), self.r["text"])
        self.assertEqual(js(self.r)["error"]["code"], "network")


# ------------------------------------------------------------------ M7: cloudflared for lpc share
class Off04CloudflaredRawError(Repro):
    bug = "OFF-04"

    @classmethod
    def setUpClass(cls):
        cls.runs = [lpc("o4-share-" + mo, ["share", "{dir}"], mo) for mo in ("closed", "503")]
        for r in cls.runs:
            cls.pre(r["rc"] == exit_code("network") and "cloudflared" in r["text"], "the cloudflared download error", r)

    @gap("OFF-04")
    def test_plain_sentence(self):
        for r in self.runs:
            self.assertTrue(plain(r["text"]), r["text"])


class Off05CloudflaredHang(Repro):
    bug = "OFF-05"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o5-share", ["share", "{dir}"], "blackhole", limit=S.BUDGET["blackhole"] + 3)
        cls.pre(cls.r["s"] >= 1.0, "the blackhole held the command at all", cls.r)

    @gap("OFF-05")
    def test_gives_up_in_budget(self):
        self.assertFalse(self.r["hung"], "still waiting after %.1fs" % self.r["s"])
        self.assertLessEqual(self.r["s"], S.BUDGET["blackhole"])


# ------------------------------------------------------------------ M14a: whoami, login, init signed in with the API down
class Off06WhoamiPlaceholders(Repro):
    bug = "OFF-06"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o6-whoami", ["whoami"], "closed", key=True)
        cls.pre(cls.r["rc"] == 0 and "not answering" in cls.r["text"], "signed in, API down", cls.r)

    @gap("OFF-06")
    def test_no_bare_question_mark(self):
        self.assertIsNone(S.PLACEHOLDER_RE.search(self.r["out"] + self.r["err"]), self.r["text"])


class Off07LoginAlreadyOffline(Repro):
    bug = "OFF-07"

    @classmethod
    def setUpClass(cls):
        cls.human = lpc("o7-login", ["login"], "closed", key=True)
        cls.json = lpc("o7-login-json", ["login", "--json"], "closed", key=True)
        cls.pre(cls.human["rc"] == 0 and "Already signed in" in cls.human["text"], "the already-signed-in path", cls.human)
        cls.pre(js(cls.json).get("already") is True, "the already-signed-in path (--json)", cls.json)

    @gap("OFF-07")
    def test_says_api_down(self):
        self.assertTrue(S._says_offline(self.human["text"]), self.human["text"])
        self.assertIsNone(S.PLACEHOLDER_RE.search(self.human["text"]), self.human["text"])
        self.assertTrue(S._says_offline(self.json["out"]), self.json["out"])


class Off08InitSignedInOffline(Repro):
    bug = "OFF-08"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o8-init", ["init", "{dir}", "--json"], "closed", key=True)
        cls.pre(cls.r["rc"] == 0 and js(cls.r).get("account") == "signed_in", "the signed-in path", cls.r)

    @gap("OFF-08")
    def test_says_api_down(self):
        self.assertTrue(S._says_offline(self.r["text"]), self.r["text"])


# ------------------------------------------------------------------ M4: lpc gen signed in with the API down
class Off09GenFreshOffline(Repro):
    bug = "OFF-09"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o9-gen", ["gen", "image", "a red cube", "--json"], "closed", key=True)
        cls.pre(cls.r["rc"] not in (0, None) and "model" in cls.r["text"], "gen's no-model failure", cls.r)

    @gap("OFF-09")
    def test_api_unavailable(self):
        self.assertTrue(S._says_offline(self.r["text"]), self.r["text"])
        self.assertEqual(self.r["rc"], exit_code("api_unavailable"), self.r["text"])


class Off10Gen503Slow(Repro):
    bug = "OFF-10"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o10-models", ["gen", "image", "--models", "--json"], "503", key=True)
        cls.pre(cls.r["rc"] == 0 and js(cls.r).get("ok") is True, "the model list", cls.r)

    @gap("OFF-10")
    def test_503_answers_fast(self):
        if S.SLACK > 1:      # see Off02: under a widened budget a slow gap passes as "fixed"
            self.skipTest("LPC_SLACK widens the budget this repro measures")
        self.assertLessEqual(self.r["s"], S.BUDGET["503"], "took %.1fs" % self.r["s"])


class Off11GenWarmExitCode(Repro):
    bug = "OFF-11"

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o11-gen", ["gen", "image", "a red cube", "--json"], "closed", key=True, pre=[["whoami"]])
        cls.pre(cls.r["rc"] not in (0, None) and S._says_offline(cls.r["text"]), "the cached 'down' route", cls.r)
        cls.exits = S._target_py("import json; from lp.lpc import cmd_gen; print(json.dumps(cmd_gen.SPEC['exits']))",
                                 S._base_env(_STATE["tmp"], "http://127.0.0.1:1", _STATE["bindir"], "probe"))

    @gap("OFF-11")
    def test_exit_api_unavailable(self):
        self.assertEqual(self.r["rc"], exit_code("api_unavailable"), self.r["text"])
        self.assertIn("api_unavailable", self.exits)


class Off12GenModelsSilent(Repro):
    bug = "OFF-12"

    @classmethod
    def setUpClass(cls):
        cls.human = lpc("o12-models", ["gen", "image", "--models"], "closed", key=True)
        cls.json = lpc("o12-models-json", ["gen", "image", "--models", "--json"], "closed", key=True)
        cls.pre(cls.human["rc"] == 0 and js(cls.json).get("models") == [], "an empty model list", cls.json)

    @gap("OFF-12")
    def test_says_api_down(self):
        self.assertTrue(S._says_offline(self.human["text"]), self.human["text"])
        self.assertTrue(S._says_offline(self.json["out"]), self.json["out"])


# ------------------------------------------------------------------ M5: lpc gpu prices signed in with the API down
class Fixed(Repro):
    """A repro whose bug is fixed: it stays as a plain regression test (no @gap, not in BUGS)."""
    bug = None


class Off13GpuPricesRaw(Fixed):
    bug = "OFF-13"          # fixed in 1.1.1: a regression test now

    @classmethod
    def setUpClass(cls):
        cls.runs = [lpc("o13-prices-" + mo, ["gpu", "prices", "RTX4090"], mo, key=True) for mo in ("closed", "503")]
        for r in cls.runs:
            cls.pre(r["rc"] not in (0, None) and "GPU" in r["text"], "the offers error", r)

    def test_plain_and_api_unavailable(self):
        for r in self.runs:
            self.assertTrue(plain(r["text"]), r["text"])
            self.assertEqual(r["rc"], exit_code("api_unavailable"), r["text"])


class Off14GpuPricesHang(Fixed):
    bug = "OFF-14"          # fixed in 1.1.1: a regression test now

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o14-prices", ["gpu", "prices", "RTX4090"], "blackhole", key=True, limit=S.BUDGET["blackhole"] + 3)
        cls.pre(cls.r["s"] >= 1.0, "the blackhole held the command at all", cls.r)

    def test_gives_up_in_budget(self):
        self.assertFalse(self.r["hung"], "still waiting after %.1fs" % self.r["s"])
        self.assertLessEqual(self.r["s"], S.BUDGET["blackhole"])


class Off15GpuPricesWarmExit(Fixed):
    bug = "OFF-15"          # fixed in 1.1.1: a regression test now

    @classmethod
    def setUpClass(cls):
        cls.r = lpc("o15-prices", ["gpu", "prices", "RTX4090"], "closed", key=True, pre=[["whoami"]])
        cls.pre(cls.r["rc"] not in (0, None) and S._says_offline(cls.r["text"]), "the cached 'down' route", cls.r)

    def test_exit_api_unavailable(self):
        self.assertEqual(self.r["rc"], exit_code("api_unavailable"), self.r["text"])


# ------------------------------------------------------------------ the register, the repros and the suite agree
class TestRegister(unittest.TestCase):
    def test_register_is_consistent(self):
        mod = sys.modules[__name__]
        repros = {n: c for n, c in vars(mod).items() if isinstance(c, type) and issubclass(c, Repro)
                  and not issubclass(c, Fixed) and c is not Repro}
        self.assertEqual(sorted(b["repro"] for b in BUGS.values()), sorted(repros), "BUGS[*].repro and the repro classes")
        for bid, b in BUGS.items():
            c = repros[b["repro"]]
            self.assertEqual(c.bug, bid, c)
            self.assertIn(b["owner"], OWNERS, bid)
            marked = [getattr(f, "gap_bug", None) for n, f in vars(c).items() if n.startswith("test_")]
            self.assertEqual(marked, [bid], "%s: exactly one @gap(%r) test" % (c.__name__, bid))
            for k in ("files", "now", "want"):
                self.assertTrue(b[k], (bid, k))

    def test_owners_own_the_files(self):
        """The owner matches LPC-BRIEF.md's file ownership table (checked on the file names the register gives)."""
        own = {"lp/lpc/binaries.py": "M0", "lp/lpc/cmd_update.py": "M0", "lp/lpc/cloudflared.py": "M7",
               "lp/lpc/cmd_login.py": "M14a", "lp/lpc/cmd_init.py": "M14a", "lp/lpc/cmd_gen.py": "M4", "lp/gpurent/": "M5"}
        for bid, b in BUGS.items():
            first = b["files"][0]
            hits = [o for pre, o in own.items() if first.startswith(pre)]
            self.assertEqual(hits, [b["owner"]], (bid, first))


if __name__ == "__main__":
    unittest.main()
