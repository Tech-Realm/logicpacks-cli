"""The real lpc against a LogicPacks API that fails in the ways a real one does: the failure matrix.

Modes (tests/fakes/fake_lp_api.py FAILURE_MODES): rate_limited (429 + Retry-After), expired (401 token_expired), no_credits
(every balance 0, spending 402), partial (health 200 but /v1/lpc/account 503) and slow (every answer takes 8 s), plus ok as
the baseline row. no_credits runs twice: an account already empty at sign-in (lpc's cached credits say 0, so lpc refuses before
calling) and no_credits_stale (the credits ran out after the last refresh: lpc calls and the API answers 402).
Commands (separate `python -m lp.lpc.main` processes, --json): whoami, gen image, gpu prices (the LogicPacks pool), share
(with a stand-in lpws and the fake cloudflared), spaces sync (spaces new --sync) and spaces ls --refresh.

Per mode: one fake API, `lpc login` through the device flow and a signing identity for spaces (both while the API is fine),
then the mode is switched on and every command runs in its own copy of that signed-in LP_HOME. Every cell must:
  * exit with the documented code (lp/lpc/out.py EXIT), the JSON exit_code saying the same,
  * say what happened in plain words (the regex in EXPECT),
  * print no traceback and no secret (the issued key, vault values and tunnel tokens, checked with FakeLpApi.secrets_seen_in),
  * print exactly one JSON object on stdout,
  * finish within budget (BUDGET; share: its first JSON line, then it must end cleanly on SIGTERM).
Where the product does something else today, the cell is an expected failure (strict: it turns red the day the owner fixes
it, so the entry gets removed) and KNOWN names the owner and what is wrong. Product code is not changed here.

The matrix (every cell: exit, seconds, words, verdict) goes to stderr at the end, and to LPC_FAILURE_MATRIX=<dir> as
api-failure-matrix.json + .md when that is set. LPC_MATRIX_JOBS=N runs N modes at once (default 3).
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.fakes.fake_lp_api import FAILURE_MODES, start_fake_api  # noqa: E402

IS_WIN = os.name == "nt"
SLOW_S = 8.0
# matrix rows -> the fake's mode. no_credits: the account was already empty at sign-in (lpc knows: its cached credits are 0);
# no_credits_stale: the credits ran out after the last refresh (lpc's cache still shows some; the API answers 402).
ROW_MODE = {"ok": "ok", "rate_limited": "rate_limited", "expired": "expired", "no_credits": "no_credits",
            "no_credits_stale": "no_credits", "partial": "partial", "slow": "slow"}
MODES = tuple(ROW_MODE)
BEFORE_LOGIN = {"no_credits"}          # rows whose mode is on before `lpc login` (the rest switch on after it)
DEPS_DIR = os.environ.get("LP_DEPS_DIR") or os.path.join(os.path.expanduser("~"), ".logicpacks", "lib")
COMMANDS = ("whoami", "gen_image", "gpu_prices", "share", "spaces_sync", "spaces_ls")
ARGV = {
    "whoami": ["whoami", "--json"],
    "gen_image": ["gen", "image", "a red square", "--json", "-o", "{home}/out.png"],
    "gpu_prices": ["gpu", "prices", "--provider", "pool", "--json"],
    "share": ["share", "{home}/proj", "--json"],
    "spaces_sync": ["spaces", "new", "demo", "--sync", "--json"],
    "spaces_ls": ["spaces", "ls", "--refresh", "--json"],
}
# seconds a command may take (share: until its first JSON line). slow: the API takes 8 s per answer.
BUDGET = {"default": 12.0, "slow": 25.0}
SAY_LIMIT = r"too many|rate.?limit|wait \d+|retry|429"
SAY_EXPIRED = r"expired|sign in again|lpc login"
SAY_DOWN = r"not answering|did not answer|timed? ?out|knew last|unavailable|503"

# (mode, command) -> (exit codes allowed, regex the output must match or None, extra check name or None)
EXPECT = {}
for _c in COMMANDS:
    EXPECT[("ok", _c)] = ((0,), None, "ok")
EXPECT.update({
    ("rate_limited", "whoami"): ((0,), SAY_LIMIT, None),              # a status command: the cached account + a note
    ("rate_limited", "gen_image"): ((7,), SAY_LIMIT, None),           # 7 limit: out of credits, over a limit or rate-limited
    ("rate_limited", "gpu_prices"): ((7,), SAY_LIMIT, None),
    ("rate_limited", "share"): ((0,), SAY_LIMIT, "quick_why"),        # falls back to a temporary link and says why
    ("rate_limited", "spaces_sync"): ((7,), SAY_LIMIT, None),
    ("rate_limited", "spaces_ls"): ((0,), None, "offline"),           # local first: the local spaces, api offline
    ("expired", "whoami"): ((3,), SAY_EXPIRED, None),                 # 3 not_signed_in: needs lpc login
    ("expired", "gen_image"): ((3,), SAY_EXPIRED, None),
    ("expired", "gpu_prices"): ((0,), None, "offers"),                # prices are public: no sign-in needed
    ("expired", "share"): ((0,), SAY_EXPIRED, "quick_why"),
    ("expired", "spaces_sync"): ((3,), SAY_EXPIRED, None),
    ("expired", "spaces_ls"): ((0,), None, "offline"),
    ("no_credits", "whoami"): ((0,), None, "zero_credits"),
    ("no_credits", "gen_image"): ((7,), r"credit", None),
    ("no_credits", "gpu_prices"): ((0,), None, "offers"),             # looking at prices spends nothing
    ("no_credits", "share"): ((0,), None, "named"),                   # share links need no credits
    ("no_credits", "spaces_sync"): ((0,), None, None),
    ("no_credits", "spaces_ls"): ((0,), None, "online"),
    ("no_credits_stale", "whoami"): ((0,), None, "zero_credits"),     # whoami refreshes: now it knows
    ("no_credits_stale", "gen_image"): ((7,), r"studio credit|credits? (left|ran out)|out of credits|not enough", None),
    ("no_credits_stale", "gpu_prices"): ((0,), None, "offers"),
    ("no_credits_stale", "share"): ((0,), None, "named"),
    ("no_credits_stale", "spaces_sync"): ((0,), None, None),
    ("no_credits_stale", "spaces_ls"): ((0,), None, "online"),
    ("partial", "whoami"): ((0,), SAY_DOWN, None),                    # the account route is out, the rest answers
    ("partial", "gen_image"): ((0,), None, "png"),
    ("partial", "gpu_prices"): ((0,), None, "offers"),
    ("partial", "share"): ((0,), None, "named"),
    ("partial", "spaces_sync"): ((0,), None, None),
    ("partial", "spaces_ls"): ((0,), None, "online"),
    ("slow", "whoami"): ((0,), SAY_DOWN, None),
    ("slow", "gen_image"): ((4,), SAY_DOWN, None),                    # 4 api_unavailable: own keys keep working
    ("slow", "gpu_prices"): ((0, 4), None, "offers_or_down"),         # waiting out one 8 s answer is fine within budget
    ("slow", "share"): ((0,), SAY_DOWN, "quick_why"),
    ("slow", "spaces_sync"): ((0, 4), None, None),                    # waiting out two 8 s answers is fine within budget
    ("slow", "spaces_ls"): ((0,), None, None),
})

# Cells where the product is wrong today: (owner, what). Strict expected failures: remove the entry once the owner fixes it.
KNOWN = {
    ("rate_limited", "gen_image"): ("M4 lp/lpc/cmd_gen.py", "a 429 on /ai/v1/models waits GATEWAY_WAIT (6 s), then says 'no image model "
                                    "you can use here ... sign in (lp login)' with exit 1; should be exit 7 with the Retry-After wait"),
    ("rate_limited", "spaces_sync"): ("M15 lp/lpc/cmd_spaces.py", "words are right (429 Too many requests. Wait 30 s) but exit 1; should "
                                      "be 7 (limit)"),
    ("expired", "whoami"): ("M14a lp/lpc/cmd_login.py whoami", "an expired key gives exit 0 with signed_in true and a note; the "
                            "documented code for 'needs lpc login' is 3"),
    ("expired", "gen_image"): ("M4 lp/lpc/cmd_gen.py", "401 token_expired becomes 'no image model you can use here ... (lp login)' "
                               "with exit 1; should say the sign-in expired (lpc login) with exit 3"),
    ("expired", "spaces_sync"): ("M15 lp/lpc/cmd_spaces.py", "words are right (401 signature expired: sign in again) but exit 1; should "
                                 "be 3 (not_signed_in)"),
    ("no_credits", "gpu_prices"): ("M5 lp/gpurent/providers.py PoolRental.ready", "0 GPU credits makes `gpu prices` fail with exit 9 "
                                   "missing_dependency; prices are public and spend nothing (expected: the offers, exit 0)"),
    ("no_credits", "gen_image"): ("M4 lp/lpc/cmd_gen.py", "'No studio credits left' (the account route) exits 3 not_signed_in; out of "
                                  "credits is 7 (limit)"),
    ("no_credits_stale", "gen_image"): ("M4 lp/lpc/cmd_gen.py + lp/studio.py", "the gateway's 402 out_of_credits on an image becomes "
                                        "exit 1 'Allowance: No AI tokens left. Apply for an AI grant': wrong credit kind (Studio) and wrong "
                                        "code (7 limit)"),
}

SEED_IDENTITY = r"""
import sys
from lp import client, util
h, sk, pk = client.identity(create=True, device=True)
c = util.config()
c["handle"] = sys.argv[1]
util.save_config(c)
print(client.b64e(pk))
"""

SHIM = "#!%(py)s\nimport runpy, sys\nsys.argv[0] = %(f)r\nrunpy.run_path(%(f)r, run_name='__main__')\n"


_ENV_KEEP = {}


def setUpModule():
    """lp's vault and signatures need `cryptography`. lp.deps would pip-install it under $HOME/.logicpacks/lib when it is missing,
    and every run here has a temp HOME: point all of them at this machine's copy (LP_DEPS_DIR, read only) and never install."""
    for k, v in (("LP_DEPS_DIR", DEPS_DIR), ("LP_NO_AUTO_DEPS", "1")):
        _ENV_KEEP[k] = os.environ.get(k)
        os.environ[k] = v
    from lp import deps
    deps.activate()
    if not deps.version():
        deps._forget()           # an empty namespace `cryptography` imported before lp's folder was on sys.path
    if not (deps.version() and deps.version() >= deps.MIN):
        raise RuntimeError("tests/lpc_e2e/test_api_failure_modes.py needs the `cryptography` package (a logicpacks dependency): "
                           "pip install cryptography, or python3 -m lp.deps")


def tearDownModule():
    for k, v in _ENV_KEEP.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def _budget(mode):
    return BUDGET["slow" if mode == "slow" else "default"]


class _Cell(dict):
    """One run: mode, command, exit, secs, stdout, stderr, json (or None), problems (list of strings), known (owner, what)."""


class Matrix:
    """Runs every (mode, command) once and keeps the results; the test methods only read them."""

    def __init__(self, tmp, lpws, cloudflared):
        self.tmp, self.lpws, self.cf = tmp, lpws, cloudflared
        self.cells = {}
        self.seen = {}               # mode -> [(method, path, status)] the fake answered after the mode went on
        self.lock = threading.Lock()

    def env(self, api, home):
        e = api.child_env(home=home, PYTHONPATH=ROOT, LPC_NO_BROWSER="1", NO_PROXY="127.0.0.1,localhost", PYTHONDONTWRITEBYTECODE="1")
        e.pop("LPC_JSON", None)
        if self.lpws:
            e["LPC_LPWS"] = self.lpws
        if self.cf:
            e["LPC_CLOUDFLARED"] = self.cf
        return e

    def golden(self, api, mode):
        """A signed-in LP_HOME for this fake: lpc login (device flow) + a signing identity for spaces, made while the API is fine."""
        home = tempfile.mkdtemp(prefix="gold-%s-" % mode, dir=self.tmp)
        env = self.env(api, home)
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "login", "--no-open", "--json"], cwd=home, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            api.wait_for("POST", "/v1/web/access/device/start", timeout=60)
            api.approve(wait=5)
            out, err = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        if p.returncode != 0:
            raise AssertionError("lpc login failed while the fake API was fine: %s" % (err or out)[-400:])
        r = subprocess.run([sys.executable, "-c", SEED_IDENTITY, api.handle], cwd=home, env=env, capture_output=True, text=True,
                           timeout=120)
        if r.returncode != 0:
            raise AssertionError("seeding the signing identity failed: %s" % r.stderr[-400:])
        api.add_identity(api.handle, r.stdout.strip())
        return home

    def run_mode(self, mode):
        kw = {"video_polls": 0}
        fmode = ROW_MODE[mode]
        with start_fake_api("ok", **kw) as api:
            if mode in BEFORE_LOGIN:
                api.set_mode(fmode)
            gold = self.golden(api, mode)
            api.set_mode(fmode, slow_s=SLOW_S if fmode == "slow" else None)
            n0 = len(api.requests)
            for cmd in COMMANDS:
                home = os.path.join(self.tmp, "cell-%s-%s" % (mode, cmd))
                shutil.copytree(gold, home, symlinks=True)
                os.makedirs(os.path.join(home, "proj"), exist_ok=True)
                cell = _Cell(mode=mode, command=cmd, known=KNOWN.get((mode, cmd)))
                if cmd == "share" and not (self.lpws and self.cf):
                    cell.update(skipped="share needs the POSIX stand-in lpws and the fake cloudflared")
                else:
                    (self.run_share if cmd == "share" else self.run_cmd)(api, mode, cmd, home, cell)
                    self.judge(api, cell, home)
                with self.lock:
                    self.cells[(mode, cmd)] = cell
            with self.lock:
                self.seen[mode] = [(r["method"], r["path"], r["status"]) for r in api.requests[n0:]]
            api.set_mode("ok")

    def argv(self, cmd, home):
        return [a.replace("{home}", home) for a in ARGV[cmd]]

    def run_cmd(self, api, mode, cmd, home, cell):
        t0 = time.time()
        try:
            r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + self.argv(cmd, home), cwd=home, env=self.env(api, home),
                               capture_output=True, text=True, timeout=_budget(mode) * 4)
            cell.update(exit=r.returncode, stdout=r.stdout, stderr=r.stderr)
        except subprocess.TimeoutExpired as e:
            cell.update(exit=None, stdout=e.stdout or "", stderr=e.stderr or "", hung=True)
        cell["secs"] = round(time.time() - t0, 2)

    def run_share(self, api, mode, cmd, home, cell):
        """share keeps running: the first stdout line is its JSON answer; then SIGTERM, and it must end by itself with exit 0."""
        t0 = time.time()
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + self.argv(cmd, home), cwd=home, env=self.env(api, home),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        box = {}
        th = threading.Thread(target=lambda: box.setdefault("line", p.stdout.readline()), daemon=True)
        th.start()
        th.join(_budget(mode) * 3)
        cell["secs"] = round(time.time() - t0, 2)
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
        try:
            rest, err = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()
            rest, err = p.communicate()
            cell["hung"] = True
        th.join(5)
        cell.update(exit=p.returncode, stdout=(box.get("line") or "") + (rest or ""), stderr=err or "")

    def judge(self, api, cell, home):
        mode, cmd = cell["mode"], cell["command"]
        codes, words, extra = EXPECT[(mode, cmd)]
        probs = []
        text = (cell.get("stdout") or "") + (cell.get("stderr") or "")
        if cell.get("hung"):
            probs.append("hung (killed)")
        if cell["secs"] > _budget(mode):
            probs.append("took %.1f s (budget %.0f s)" % (cell["secs"], _budget(mode)))
        if "Traceback (most recent call last)" in text:
            probs.append("printed a traceback")
        leaked = api.secrets_seen_in(text)
        if leaked:
            probs.append("printed %d secret(s)" % len(leaked))
        lines = [ln for ln in (cell.get("stdout") or "").splitlines() if ln.strip()]
        obj = None
        try:
            obj = json.loads(lines[0]) if len(lines) == 1 else None
        except ValueError:
            obj = None
        if obj is None or not isinstance(obj, dict):
            probs.append("stdout is not exactly one JSON object (%d lines)" % len(lines))
            obj = {}
        cell["json"] = obj
        if cell.get("exit") not in codes:
            probs.append("exit %s, documented %s" % (cell.get("exit"), "/".join(map(str, codes))))
        if obj.get("exit_code") is not None and cmd != "share" and obj["exit_code"] != cell.get("exit"):
            probs.append("JSON exit_code %s but the process exited %s" % (obj["exit_code"], cell.get("exit")))
        said = self.words(cmd, obj, text)
        cell["said"] = said[:240]
        if words and not re.search(words, said, re.I):
            probs.append("does not say it plainly (wanted /%s/)" % words)
        probs += self.extra(api, extra, obj, home)
        cell["problems"] = probs

    @staticmethod
    def words(cmd, obj, text):
        """What the person is told: the error message + hint, whoami's note, share's note + why; else all of the output."""
        parts = []
        err = obj.get("error")
        if isinstance(err, dict):
            parts += [str(err.get("message") or ""), str(err.get("hint") or "")]
        for k in ("note", "why"):
            if obj.get(k):
                parts.append(str(obj[k]))
        if cmd == "gpu_prices" and obj.get("errors"):
            parts += [str(e) for e in obj["errors"]]
        if cmd == "share" or (obj.get("ok") is True and not parts):
            return " | ".join(p for p in parts if p)      # share: only the JSON it hands an agent counts; a plain success says nothing
        return " | ".join(p for p in parts if p) or text.strip()

    @staticmethod
    def extra(api, name, obj, home):
        if name is None:
            return []
        if name == "ok":
            return [] if obj.get("ok") is True else ["the baseline did not succeed"]
        if name == "offers":
            return [] if obj.get("offers") else ["no GPU offers listed"]
        if name == "offers_or_down":
            if obj.get("ok") is True:
                return [] if obj.get("offers") else ["no GPU offers listed"]
            said = " ".join(str((obj.get("error") or {}).get(k) or "") for k in ("message", "hint"))
            return [] if re.search(SAY_DOWN, said, re.I) else ["does not say the API is not answering"]
        if name == "zero_credits":
            cr = obj.get("credits") or {}
            return [] if cr and all(v == 0 for v in cr.values()) else ["credits are not shown as 0: %r" % cr]
        if name == "png":
            return [] if os.path.isfile(os.path.join(home, "out.png")) else ["no picture written"]
        if name in ("offline", "online"):
            return [] if obj.get("api") == name else ["api is %r, expected %r" % (obj.get("api"), name)]
        if name == "named":
            return [] if obj.get("mode") == "named" else ["share mode %r, expected a link on our domain" % obj.get("mode")]
        if name == "quick_why":
            probs = [] if obj.get("mode") == "quick" and obj.get("note") else ["expected the quick-tunnel fallback with its note"]
            if not obj.get("why"):
                probs.append("why is null (the person is not told why there is no link of ours)")
            return probs
        raise ValueError(name)

    # ------------------------------------------------------------------ the report
    def rows(self):
        out = []
        for mode in MODES:
            for cmd in COMMANDS:
                c = self.cells.get((mode, cmd))
                if c is None:
                    continue
                verdict = ("skipped" if c.get("skipped") else "pass" if not c["problems"] and not c["known"] else
                           "known (%s)" % c["known"][0] if c["known"] and c["problems"] else
                           "FIXED? remove KNOWN" if c["known"] else "FAIL")
                out.append({"mode": mode, "command": cmd, "exit": c.get("exit"), "secs": c.get("secs"),
                            "expected_exit": list(EXPECT[(mode, cmd)][0]), "said": c.get("said") or c.get("skipped"),
                            "problems": c.get("problems") or [], "verdict": verdict,
                            "owner": c["known"][0] if c["known"] else None, "known": c["known"][1] if c["known"] else None})
        return out

    def markdown(self, rows):
        lines = ["# lpc vs LogicPacks API failure modes (tests/lpc_e2e/test_api_failure_modes.py)", "",
                 "Modes: " + "; ".join("%s = %s" % (m, FAILURE_MODES.get(m, "baseline")) for m in MODES if m != "ok"), "",
                 "| mode | command | exit (documented) | s | verdict | what lpc said / problems |",
                 "|---|---|---|---|---|---|"]
        for r in rows:
            said = (r["said"] or "").replace("|", "/").replace("\n", " ")
            probs = "; ".join(r["problems"]).replace("|", "/")
            want = "/".join(map(str, r["expected_exit"]))
            lines.append("| %s | %s | %s (%s) | %s | %s | %s |" % (r["mode"], r["command"], r["exit"], want, r["secs"], r["verdict"],
                                                                 said[:140] + (" -- " + probs if probs else "")))
        lines += ["", "Known product gaps (strict expected failures; owner: what):", ""]
        lines += ["- %s / %s: %s: %s" % (m, c, o, w) for (m, c), (o, w) in sorted(KNOWN.items())]
        return "\n".join(lines) + "\n"


class ApiFailureModes(unittest.TestCase):
    matrix = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-apifail-")
        cls._bins = None
        lpws = cf = None
        if not IS_WIN:
            from tests.fakes.bins import fake_bins
            cls._bins = fake_bins(cls.tmp, "ok")
            cls._bins.__enter__()
            cf = shutil.which("cloudflared")
            lpws = os.path.join(cls.tmp, "lpws")
            with open(lpws, "w") as f:
                f.write(SHIM % {"py": sys.executable, "f": os.path.join(HERE, "share_lpws.py")})
            os.chmod(lpws, 0o755)
        cls.matrix = Matrix(cls.tmp, lpws, cf)
        jobs = max(1, int(os.environ.get("LPC_MATRIX_JOBS") or 3))
        try:
            with ThreadPoolExecutor(max_workers=jobs) as ex:
                for f in [ex.submit(cls.matrix.run_mode, m) for m in MODES]:
                    f.result()
        except BaseException:
            cls._cleanup()
            raise

    @classmethod
    def _cleanup(cls):
        if cls._bins is not None:
            cls._bins.__exit__(None, None, None)
            cls._bins = None
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        try:
            rows = cls.matrix.rows()
            md = cls.matrix.markdown(rows)
            sys.stderr.write("\n" + md)
            dest = os.environ.get("LPC_FAILURE_MATRIX")
            if dest:
                os.makedirs(dest, exist_ok=True)
                with open(os.path.join(dest, "api-failure-matrix.json"), "w") as f:
                    json.dump(rows, f, indent=1)
                with open(os.path.join(dest, "api-failure-matrix.md"), "w") as f:
                    f.write(md)
        finally:
            cls._cleanup()

    def check(self, mode, cmd):
        c = self.matrix.cells[(mode, cmd)]
        if c.get("skipped"):
            self.skipTest(c["skipped"])
        self.assertEqual(c["problems"], [], "%s / %s: exit %s in %.1f s\n  said: %s\n  stderr: %s" % (
            mode, cmd, c.get("exit"), c.get("secs") or 0, c.get("said"), (c.get("stderr") or "")[-600:]))

    def test_every_cell_has_an_expectation(self):
        self.assertEqual({k for k in EXPECT}, {(m, c) for m in MODES for c in COMMANDS})
        self.assertTrue(set(KNOWN) <= set(EXPECT))
        self.assertEqual(set(ROW_MODE.values()) - {"ok"}, set(FAILURE_MODES))

    def test_matrix_is_complete(self):
        self.assertEqual(set(self.matrix.cells), {(m, c) for m in MODES for c in COMMANDS})
        rows = self.matrix.rows()
        self.assertEqual(len(rows), len(MODES) * len(COMMANDS))
        self.assertIn("| rate_limited | gen_image |", self.matrix.markdown(rows))

    def test_no_cell_leaks_a_secret_or_a_traceback_or_hangs(self):
        """Holds for every cell, known gaps included: those may have the wrong code or words, never a leak, a crash or a hang."""
        bad = []
        for (m, c), cell in sorted(self.matrix.cells.items()):
            for p in cell.get("problems") or []:
                if p.startswith(("printed", "hung")):
                    bad.append("%s/%s: %s" % (m, c, p))
        self.assertEqual(bad, [])

    def test_the_fake_really_failed_each_way(self):
        """The commands reached the fake and it answered in each mode's way (a green cell is not green by accident)."""
        seen = self.matrix.seen
        st = lambda mode: {s for _m, _p, s in seen[mode]}
        self.assertIn(429, st("rate_limited"))
        self.assertIn(401, st("expired"))
        self.assertIn(("GET", "/v1/lpc/account", 503), seen["partial"])
        self.assertNotIn(503, {s for _m, p, s in seen["partial"] if p != "/v1/lpc/account"})
        self.assertTrue(any(p == "/v1/lpc/account" and s == 200 for _m, p, s in seen["no_credits"]))
        self.assertTrue(seen["slow"], "no call reached the slow API")
        self.assertEqual(st("ok") - {200, 201}, set())


def _make(mode, cmd):
    def t(self):
        self.check(mode, cmd)
    t.__name__ = "test_%s__%s" % (mode, cmd)
    t.__doc__ = "%s / %s%s" % (mode, cmd, "  [known: %s: %s]" % KNOWN[(mode, cmd)] if (mode, cmd) in KNOWN else "")
    return unittest.expectedFailure(t) if (mode, cmd) in KNOWN else t


for _m in MODES:
    for _c in COMMANDS:
        setattr(ApiFailureModes, "test_%s__%s" % (_m, _c), _make(_m, _c))


if __name__ == "__main__":
    unittest.main()
