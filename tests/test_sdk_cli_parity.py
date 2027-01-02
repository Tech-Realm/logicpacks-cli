"""SDK vs CLI parity: for each SDK call that mirrors an lpc command, run the SDK and `lpc <cmd> --json` on the SAME temp state
(one LP_HOME / HOME, the fake LogicPacks API from tests/fakes/fake_lp_api.py, a fake lpws for `open`) and compare the normalized
fields and the error codes.

Both sides run as real child processes with the same environment:
  CLI  python -m lp.lpc.main <cmd> ... --json      (stdout is one JSON object)
  SDK  python -c SDK_DRIVER '{"fn": "whoami", ...}' (imports logicpacks, calls the function, prints one PARITY line)
so neither side can see the other's in-process caches, only the files both read.

Where the two disagree, the test that says what parity SHOULD be is an expectedFailure that names the owner (M10 = the SDK in
logicpacks/, M4 = lpc gen, M14a = account/credits, M14b = --json / exit codes, M15 = spaces/notes). The list with the observed
values is docs/lpc/SDK-PARITY.md. When an owner fixes one, its test starts passing, unittest reports "unexpected success", and the
expectedFailure mark (and the doc row) come off.

Offline only: the fake API is on 127.0.0.1; no real LogicPacks API, no provider, no account is touched.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.fakes.fake_lp_api import start_fake_api  # noqa: E402

IS_WIN = os.name == "nt"
FAKE_OPENAI = "sk-" + "parityfake" + "0123456789abcdefABCDEF"      # lp-scan: allow (made-up test value, never sent anywhere)
MARK = "PARITY:"

# Runs one SDK call in a fresh interpreter. Human text the SDK prints goes to stderr; the result is one PARITY line on stdout.
SDK_DRIVER = r'''
import contextlib, json, os, sys
sys.path.insert(0, os.environ["PARITY_ROOT"])
call = json.loads(sys.argv[1])
def plain(v):
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items() if not str(k).startswith("_")}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    d = {}
    for k in ("url", "port", "pid", "reused", "kind", "root", "paid_by", "model"):
        if hasattr(v, k):
            d[k] = plain(getattr(v, k))
    return d or repr(v)[:200]
res = None
with contextlib.redirect_stdout(sys.stderr):
    try:
        import logicpacks as lpc
        fn = lpc
        for part in call["fn"].split("."):
            fn = getattr(fn, part)
        v = fn(*call.get("args", []), **call.get("kw", {}))
        res = {"ok": True, "value": plain(v)}
    except AttributeError as e:
        res = {"ok": False, "type": "missing", "message": str(e), "code": None}
    except Exception as e:
        res = {"ok": False, "type": type(e).__name__, "message": str(e),
               "code": getattr(e, "code", None), "exit_code": getattr(e, "exit_code", None)}
print("PARITY:" + json.dumps(res, default=repr))
'''


def _lower_keys(d):
    return {str(k).lower(): v for k, v in (d or {}).items()}


class ParityBase(unittest.TestCase):
    """One temp home per test; self.api is the fake LogicPacks API (or None for the offline cases)."""
    api_mode = "ok"
    api_kw = {}

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-parity-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.work = os.path.join(self.home, "work")
        os.makedirs(self.work)
        self._ctx = start_fake_api(self.api_mode, **self.api_kw)
        self.api = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        self.extra = {}
        self.outputs = []

    def env(self):
        e = self.api.child_env(home=self.home, PYTHONPATH=ROOT, PARITY_ROOT=ROOT, LPC_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1",
                               NO_PROXY="127.0.0.1,localhost", LP_MASTER_BACKEND="file")
        for k in list(e):
            if k.startswith("LPC_") and k not in ("LPC_NO_BROWSER", "LPC_API_BASE"):
                e.pop(k)
        for k in ("LOGICPACKS_MOCK", "LOGICPACKS_API", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY",
                  "REPLICATE_API_TOKEN", "FAL_KEY", "LPC_JSON"):
            e.pop(k, None)
        e.update(self.extra)
        return e

    # ------------------------------------------------------------------ the two sides
    def cli(self, *args, stdin=None, timeout=90):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=self.work, env=self.env(), input=stdin,
                           capture_output=True, text=True, timeout=timeout)
        self.outputs.append(r.stdout + r.stderr)
        try:
            d = json.loads(r.stdout)
        except ValueError:
            self.fail("lpc %s: stdout is not one JSON object (exit %s): %r / %r" % (" ".join(args), r.returncode, r.stdout[-400:],
                                                                                       r.stderr[-400:]))
        return r.returncode, d

    def sdk(self, fn, *args, timeout=90, **kw):
        r = subprocess.run([sys.executable, "-c", SDK_DRIVER, json.dumps({"fn": fn, "args": list(args), "kw": kw})], cwd=self.work,
                           env=self.env(), capture_output=True, text=True, timeout=timeout)
        self.outputs.append(r.stdout + r.stderr)
        line = [x for x in r.stdout.splitlines() if x.startswith(MARK)]
        if not line:
            self.fail("SDK %s printed no result (exit %s): %r" % (fn, r.returncode, r.stderr[-800:]))
        return json.loads(line[-1][len(MARK):])

    def sdk_ok(self, fn, *args, **kw):
        d = self.sdk(fn, *args, **kw)
        self.assertTrue(d["ok"], "SDK %s failed: %r" % (fn, d))
        return d["value"]

    # ------------------------------------------------------------------ state both sides read
    def login(self):
        """The real `lpc login` device flow against the fake (approved from here): the key lands in this test's LP_HOME."""
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "login", "--no-open", "--json"], cwd=self.work, env=self.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.api.wait_for("POST", "/v1/web/access/device/start", timeout=60)
            self.api.approve(wait=5)
            out, err = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                p.kill()
        self.outputs.append(out + err)
        self.assertEqual(p.returncode, 0, err[-800:])
        return json.loads(out)

    def add_openai_key(self):
        rc, d = self.cli("keys", "own", "add", "openai", "--stdin", "--no-check", "--json", stdin=FAKE_OPENAI)
        self.assertEqual(rc, 0, d)
        return d

    def assert_no_leak(self):
        text = "\n".join(self.outputs)
        self.assertNotIn(FAKE_OPENAI, text)
        self.assertEqual(self.api.secrets_seen_in(text), [])



    def fake_lpws(self):
        """A POSIX shim named lpws that runs tests/fixtures/lpc/fake_lpws.py; both sides find it through LPC_BIN_DIR."""
        d = os.path.join(self.home, "bin")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "lpws")
        with open(p, "w") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_lpws.py")))
        os.chmod(p, 0o755)
        self.extra["LPC_BIN_DIR"] = d


def owner(who, finding):
    """expectedFailure that names the owner and the SDK-PARITY.md finding id (the reason shows in the test's docstring)."""
    def wrap(fn):
        fn.__doc__ = "%s [%s, docs/lpc/SDK-PARITY.md %s]" % ((fn.__doc__ or fn.__name__).strip(), who, finding)
        fn.parity_owner, fn.parity_finding = who, finding
        return unittest.expectedFailure(fn)
    return wrap


# ====================================================================== whoami (M14a account / M10 SDK)
class Whoami(ParityBase):
    def test_signed_in_same_handle(self):
        """lpc.whoami() and lpc whoami --json name the same account after lpc login."""
        self.login()
        rc, c = self.cli("whoami", "--json")
        self.assertEqual((rc, c["ok"], c["signed_in"], c["handle"]), (0, True, True, "lpqa_fake"))
        s = self.sdk_ok("whoami")
        self.assertEqual(s.get("handle"), c["handle"])
        self.assert_no_leak()

    def test_api_down_same_cached_handle(self):
        """With the API down both still name the signed-in account (cached / stored key)."""
        self.login()
        self.api.set_mode("down")
        rc, c = self.cli("whoami", "--json")
        self.assertEqual((rc, c["handle"], c["api"]), (0, "lpqa_fake", False))
        self.assertEqual(self.sdk_ok("whoami").get("handle"), "lpqa_fake")
        self.assert_no_leak()

    @owner("M10", "P1")
    def test_signed_out_sdk_says_signed_in_false(self):
        """signed out: lpc whoami is exit 3 not_signed_in with signed_in=false; the SDK answer should carry signed_in=False too"""
        rc, c = self.cli("whoami", "--json")
        self.assertEqual((rc, c["signed_in"], c["error"]["code"]), (3, False, "not_signed_in"))
        s = self.sdk_ok("whoami")
        self.assertIn("signed_in", s)
        self.assertIs(s["signed_in"], False)

    @owner("M10", "P2")
    def test_sdk_whoami_has_the_cli_fields(self):
        """lpc.whoami() should carry lpc whoami's account fields (signed_in, plan, credits, api) with the same values"""
        self.login()
        self.api.set_mode("down")
        rc, c = self.cli("whoami", "--json")
        s = self.sdk_ok("whoami")
        for k in ("signed_in", "plan", "credits", "api"):
            self.assertEqual(s.get(k, "<missing>"), c[k], "whoami field %s" % k)


# ====================================================================== credits (M14a / M10)
class Credits(ParityBase):
    def test_same_ai_dollars(self):
        """lpc.credits().ai_usd == lpc credits --json .credits.ai_usd == the fake account's number."""
        self.login()
        rc, c = self.cli("credits", "--json")
        self.assertEqual(rc, 0, c)
        self.assertEqual(c["credits"]["ai_usd"], self.api.credits["ai_usd"])
        self.assertEqual(self.sdk_ok("credits").get("ai_usd"), c["credits"]["ai_usd"])

    @owner("M10", "P3")
    def test_same_gpu_studio_compute(self):
        """lpc.credits() should give the same GPU / Studio / compute numbers as lpc credits (one source: GET /v1/lpc/account)"""
        self.login()
        rc, c = self.cli("credits", "--json")
        self.assertEqual(rc, 0, c)
        s = self.sdk_ok("credits")
        for k in ("gpu_credits", "studio_usd", "compute_credits"):
            self.assertEqual(s.get(k, "<missing>"), c["credits"][k], "credits field %s" % k)

    @owner("M10", "P4")
    def test_signed_out_same_error(self):
        """signed out: lpc credits is exit 3 not_signed_in; lpc.credits() should raise an Error with code not_signed_in"""
        rc, c = self.cli("credits", "--json")
        self.assertEqual((rc, c["error"]["code"]), (3, "not_signed_in"))
        s = self.sdk("credits")
        self.assertFalse(s["ok"], "the SDK returned %r instead of an error" % s.get("value"))
        self.assertEqual(s["code"], "not_signed_in")

    @owner("M10", "P5")
    def test_api_down_same_error_with_last_known(self):
        """API down: lpc credits is exit 4 api_unavailable with the last known numbers; lpc.credits() should say the same"""
        self.login()
        self.api.set_mode("down")
        rc, c = self.cli("credits", "--json")
        self.assertEqual((rc, c["error"]["code"]), (4, "api_unavailable"))
        self.assertEqual(c["credits"]["ai_usd"], 5.0)
        s = self.sdk("credits")
        self.assertFalse(s["ok"], "the SDK returned %r instead of an error" % s.get("value"))
        self.assertEqual(s["code"], "api_unavailable")


# ====================================================================== doctor vs status (M0 / M10)
class DoctorStatus(ParityBase):
    def _doctor(self):
        rc, c = self.cli("doctor", "--json")
        self.assertEqual(rc, 0, c)
        rows = {r["name"]: r["ok"] for r in c["checks"] if r["group"] == "logicpacks"}
        return rows["api"], rows["signed in"]

    def _status(self):
        s = self.sdk_ok("status")
        return s["api"] == "answers", s["signed_in"]

    def test_signed_out_api_up(self):
        """lpc doctor's logicpacks rows == lpc.status() (api answers, not signed in)."""
        self.assertEqual(self._doctor(), (True, False))
        self.assertEqual(self._status(), self._doctor())

    def test_signed_in_then_api_down(self):
        """signed in: both say api + signed in; API down: both say the API does not answer, still signed in."""
        self.login()
        self.assertEqual(self._doctor(), (True, True))
        self.assertEqual(self._status(), (True, True))
        self.api.set_mode("down")
        # both read lpc's shared probe answer ($LP_HOME/run/api.json, 5 minutes): still "answers" right after, on both sides
        self.assertEqual(self._status(), self._doctor())
        cache = os.path.join(self.home, ".logicpacks", "run", "api.json")
        self.assertTrue(os.path.isfile(cache), cache)
        os.remove(cache)                  # this test's own temp home: the next doctor probes again
        self.assertEqual(self._doctor(), (False, True))
        self.assertEqual(self._status(), (False, True))
        self.assert_no_leak()


# ====================================================================== keys own (M10 / lpc keys)
class KeysOwn(ParityBase):
    def test_empty_both_empty(self):
        """no own keys: lpc keys own ls --json keys == [] and lpc.keys.ls() == []."""
        rc, c = self.cli("keys", "own", "ls", "--json")
        self.assertEqual((rc, c["keys"]), (0, []))
        self.assertEqual(self.sdk_ok("keys.ls"), [])

    def test_vault_names_match_local(self):
        """a key added with lpc keys own add is in lpc.keys.local() under the same vault name and hint (never the value)."""
        self.add_openai_key()
        rc, c = self.cli("keys", "own", "ls", "--json")
        self.assertEqual(rc, 0, c)
        cli = {k["vault_name"]: k["hint"] for k in c["keys"]}
        loc = {k["name"]: k["hint"] for k in self.sdk_ok("keys.local")}
        self.assertEqual(list(cli), ["OPENAI_API_KEY"])
        self.assertIn("OPENAI_API_KEY", loc)
        self.assertEqual(loc["OPENAI_API_KEY"], cli["OPENAI_API_KEY"])
        self.assert_no_leak()

    @owner("M10", "P6")
    def test_ls_lists_the_same_providers(self):
        """lpc.keys.ls() should list the own keys lpc keys own ls lists (the local vault), not only the account's sealed keys"""
        self.add_openai_key()
        rc, c = self.cli("keys", "own", "ls", "--json")
        s = self.sdk_ok("keys.ls")
        self.assertEqual(sorted(x.get("provider") for x in s), sorted(k["provider"] for k in c["keys"]))

    @owner("M10", "P7")
    def test_rm_missing_same_code(self):
        """no own key: lpc keys own rm openai is exit 6 not_found (local); lpc.keys.rm("openai") should say not_found, not ask for lp login"""
        rc, c = self.cli("keys", "own", "rm", "openai", "--yes", "--json")
        self.assertEqual((rc, c["error"]["code"]), (6, "not_found"))
        s = self.sdk("keys.rm", "openai")
        self.assertFalse(s["ok"])
        self.assertEqual(s["code"], "not_found", s["message"])


# ====================================================================== spaces / notes (M15 CLI, M10 SDK)
class SpacesNotes(ParityBase):
    def seed(self):
        rc, d = self.cli("spaces", "new", "demo", "--offline", "--json")
        self.assertEqual((rc, d["space"]), (0, "local/demo"))
        rc, d = self.cli("note", "new", "Hello parity", "--body", "pelican words", "--space", "demo", "--offline", "--json")
        self.assertEqual((rc, d["ref"]), (0, "local/demo:hello-parity"))

    def test_cli_side_is_consistent(self):
        """the CLI half of the parity: note new -> note ls / spaces ls / spaces search all see it (what the SDK must match)."""
        self.seed()
        rc, ls = self.cli("note", "ls", "--space", "demo", "--offline", "--json")
        self.assertEqual((rc, [n["note"] for n in ls["notes"]]), (0, ["hello-parity"]))
        rc, sp = self.cli("spaces", "ls", "--offline", "--json")
        self.assertEqual({x["id"]: x["notes"] for x in sp["spaces"]}.get("local/demo"), 1)
        rc, se = self.cli("spaces", "search", "pelican", "--offline", "--json")
        self.assertEqual([r["ref"] for r in se["results"]], ["local/demo:hello-parity"])

    @owner("M10", "P8")
    def test_sdk_spaces_ls(self):
        """lpc.spaces.ls() should list the same spaces (id, notes) as lpc spaces ls --json"""
        self.seed()
        rc, sp = self.cli("spaces", "ls", "--offline", "--json")
        s = self.sdk_ok("spaces.ls")
        self.assertEqual({x["id"]: x["notes"] for x in s}, {x["id"]: x["notes"] for x in sp["spaces"]})

    @owner("M10", "P9")
    def test_sdk_spaces_search_finds_the_note(self):
        """lpc.spaces.search("pelican") should find the note lpc spaces search pelican finds (it searches public registry spaces)"""
        self.seed()
        rc, se = self.cli("spaces", "search", "pelican", "--offline", "--json")
        s = self.sdk_ok("spaces.search", "pelican")
        self.assertEqual([x.get("ref") for x in s], [r["ref"] for r in se["results"]])

    @owner("M10", "P10")
    def test_sdk_note_new_then_cli_ls(self):
        """lpc.note.new(...) should write a note that lpc note ls sees (no lpc.note module in the SDK)"""
        rc, d = self.cli("spaces", "new", "demo", "--offline", "--json")
        s = self.sdk_ok("note.new", "From the SDK", body="sdk words", space="demo")
        rc, ls = self.cli("note", "ls", "--space", "demo", "--offline", "--json")
        self.assertEqual([n["note"] for n in ls["notes"]], [s.get("note")])

    @owner("M10", "P10")
    def test_sdk_note_ls(self):
        """lpc.note.ls(space="demo") should list the notes lpc note ls --space demo lists"""
        self.seed()
        rc, ls = self.cli("note", "ls", "--space", "demo", "--offline", "--json")
        s = self.sdk_ok("note.ls", space="demo")
        self.assertEqual([n.get("note") for n in s], [n["note"] for n in ls["notes"]])


# ====================================================================== gen: model list + dry run (M4 CLI, M10 SDK)
class Gen(ParityBase):
    def test_credit_models_in_both(self):
        """signed in: every credits image model lpc gen image --models lists is in lpc.models("image") (same ids)."""
        self.login()
        rc, c = self.cli("gen", "image", "--models", "--json")
        self.assertEqual(rc, 0, c)
        cli = sorted(m["id"] for m in c["models"] if not m.get("own"))
        self.assertEqual(cli, ["fake-image-1"])
        self.assertEqual(sorted(m["id"] for m in self.sdk_ok("models", "image")), cli)

    def test_no_route_both_refuse_without_charging(self):
        """signed out, no own key: lpc gen image fails (not_signed_in) and lpc.gen.image(dry_run=True) refuses; nothing is sent."""
        rc, c = self.cli("gen", "image", "a fox", "-o", os.path.join(self.work, "x.png"), "--json")
        self.assertEqual((rc, c["error"]["code"]), (3, "not_signed_in"))
        s = self.sdk("gen.image", "a fox", dry_run=True)
        self.assertFalse(s["ok"], s)
        self.assertEqual(self.api.find("POST", "/ai/v1/images/generations"), [])

    @owner("M4", "P11")
    def test_cli_has_dry_run(self):
        """lpc gen image PROMPT --dry-run --json should say who would pay and the model, like lpc.gen.image(dry_run=True)"""
        self.add_openai_key()
        s = self.sdk_ok("gen.image", "a fox", dry_run=True)
        self.assertEqual(s["paid_by"], "your openai key")
        rc, c = self.cli("gen", "image", "a fox", "--dry-run", "--json")
        self.assertEqual(rc, 0, c)
        self.assertTrue(c.get("own_key"))

    @owner("M10", "P12")
    def test_own_key_model_ids_match(self):
        """own OpenAI key: the model lpc.gen.image(dry_run=True) picks should be one lpc gen image --models offers, and
        lpc.models("image") should list the own-key rows too"""
        self.add_openai_key()
        rc, c = self.cli("gen", "image", "--models", "--json")
        own = sorted(m["id"] for m in c["models"] if m.get("own"))
        self.assertTrue(own, c)
        s = self.sdk_ok("gen.image", "a fox", dry_run=True)
        self.assertIn("own:openai/" + s["model"], own)
        self.assertEqual(sorted(m["id"] for m in self.sdk_ok("models", "image") if "own" in str(m.get("pays"))), own)


# ====================================================================== open reuse + stop (M0 servers / M10)
@unittest.skipIf(IS_WIN, "the fake lpws is a POSIX shim")
class OpenReuse(ParityBase):
    def setUp(self):
        super().setUp()
        self.fake_lpws()
        self.proj = os.path.join(self.work, "proj")
        os.makedirs(self.proj)
        self.addCleanup(self._stop_all)

    def _stop_all(self):
        try:
            subprocess.run([sys.executable, "-m", "lp.lpc.main", "stop", self.proj, "--json"], cwd=self.work, env=self.env(),
                           capture_output=True, timeout=30)
        except Exception:
            pass

    def _same(self, a, b):
        self.assertEqual((a["port"], a["pid"]), (b["port"], b["pid"]))
        self.assertEqual(os.path.realpath(a.get("root") or a.get("folder")), os.path.realpath(b.get("root") or b.get("folder")))
        self.assertNotEqual(a["url"], b["url"])               # each open mints its own one-time pair token

    def test_sdk_open_then_cli_reuses(self):
        """lpc.open(dir) starts the server; lpc code dir --json reuses it (same port/pid, reused true), and the SDK again too."""
        s = self.sdk_ok("open", self.proj)
        self.assertEqual((s["kind"], s["reused"]), ("code", False))
        rc, c = self.cli("code", self.proj, "--no-open", "--json")
        self.assertEqual((rc, c["kind"], c["reused"]), (0, "code", True))
        self._same(s, c)
        s2 = self.sdk_ok("open", self.proj)
        self.assertTrue(s2["reused"])
        self._same(s2, c)
        self.assertEqual(urllib.request.urlopen(c["url"].split("#")[0], timeout=5).status, 200)

    def test_cli_open_then_sdk_reuses_and_stops(self):
        """lpc code dir starts it; lpc.open reuses it; lpc.running() lists it; lpc.stop(dir) stops it; lpc stop then finds none."""
        rc, c = self.cli("code", self.proj, "--no-open", "--json")
        self.assertEqual((rc, c["reused"]), (0, False))
        s = self.sdk_ok("open", self.proj)
        self.assertTrue(s["reused"])
        self._same(s, c)
        self.assertEqual([r["port"] for r in self.sdk_ok("running")], [c["port"]])
        self.assertEqual(self.sdk_ok("stop", self.proj)["stopped"], ["code"])
        rc, st = self.cli("stop", self.proj, "--json")
        self.assertEqual((rc, st["stopped"]), (0, []))

    def test_cli_stop_then_sdk_sees_none(self):
        """lpc.open starts it; lpc stop dir --json stops that same server; lpc.running() is then empty."""
        s = self.sdk_ok("open", self.proj)
        rc, st = self.cli("stop", self.proj, "--json")
        self.assertEqual((rc, [(x["kind"], x["port"]) for x in st["stopped"]]), (0, [("code", s["port"])]))
        t0 = time.time()
        while time.time() - t0 < 5 and self.sdk_ok("running"):
            time.sleep(0.2)
        self.assertEqual(self.sdk_ok("running"), [])

    @owner("M10", "P13")
    def test_missing_folder_same_error_code(self):
        """a folder that is not there: lpc code is exit 6 not_found; lpc.open should raise an Error whose .code is not_found
        (SDK errors carry no lpc exit-code name at all)"""
        nope = os.path.join(self.work, "nope")
        rc, c = self.cli("code", nope, "--no-open", "--json")
        self.assertEqual((rc, c["error"]["code"]), (6, "not_found"))
        s = self.sdk("open", nope)
        self.assertFalse(s["ok"])
        self.assertEqual(s["code"], "not_found", s["message"])


# ====================================================================== the findings doc lists every expectedFailure here
class FindingsDoc(unittest.TestCase):
    def test_every_owner_mark_is_in_the_doc(self):
        """docs/lpc/SDK-PARITY.md has a row for each finding id used above, with its owner, and no row without a test."""
        with open(os.path.join(ROOT, "docs", "lpc", "SDK-PARITY.md"), encoding="utf-8") as f:
            doc = f.read()
        marks = {}
        for cls in list(globals().values()):
            if isinstance(cls, type) and issubclass(cls, ParityBase):
                for n in dir(cls):
                    fn = getattr(cls, n)
                    if getattr(fn, "parity_finding", None):
                        marks.setdefault(fn.parity_finding, set()).add(fn.parity_owner)
        self.assertTrue(marks)
        import re
        rows = dict(re.findall(r"^\| (P\d+) \| (M\d+\w*) \|", doc, re.M))
        self.assertEqual(set(rows), set(marks), "finding ids in the doc vs the tests")
        for fid, owners in marks.items():
            self.assertIn(rows[fid], owners, fid)
            self.assertIn("test_sdk_cli_parity", doc)


if __name__ == "__main__":
    unittest.main()
