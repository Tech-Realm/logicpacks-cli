"""Per-command matrix: every lpc command and every sub-command, run for real (python -m lp.lpc.main, one subprocess each).

The matrix comes from the router and from `lpc agent-help --json` (lp/lpc/spec.py + each module's SPEC), so a command or a
sub-command added later is covered on its own (and the test fails when a documented sub-command has no form here and no
reason in SKIP). Per form (a command, or "command sub"):

  help        `lpc CMD [SUB] --help`          exit 0, usage text on stdout that names the command, nothing on a traceback
  help-json   `lpc CMD [SUB] --help --json`   exit 0, stdout exactly one JSON object with "ok": true
  h           `lpc CMD [SUB] -h`              exit 0 (the short form)
  bogus       `lpc CMD [SUB] --zz-matrix-bogus`          exit 2 (usage), a message on stderr, no traceback
  bogus-json  `lpc CMD [SUB] --zz-matrix-bogus --json`   exit 2, one JSON object {"ok": false, "exit_code": 2,
                                                          "error": {"code": "usage", "message": ...}}
  run         the safest real run of the form (RUN below: nothing paid, nothing published) with the LogicPacks API
  run-json    and every other remote (GitHub, Cloudflare, providers, downloads) at a closed localhost port:
              the exit code is one the command documents in agent-help (or 0), no traceback, quick, and in --json the
              object matches the exit code: ok == (exit 0), exit_code == the exit, error.code == the exit code's name.
              LOCAL_OK forms need no API and must exit 0.

Plus: the exit code table in agent-help equals lp/lpc/out.py EXIT; every exit name a command documents exists; unknown
commands/options at the top level exit 2; `lpc --help`, `lpc --version`, `lpc version --json` answer.

Each run gets a fresh HOME / LP_HOME (file vault, no provider keys from the person running the tests), LPC_NO_BROWSER, stdin
from /dev/null, and a fake lpws (tests/fakes/fake_lpws.py; lpws.exe through pip's launcher on Windows) so `lpc code` / `lpc hub` start locally; they are
stopped with `lpc stop --all` in the same HOME afterwards. Nothing leaves 127.0.0.1.

A markdown table (form x check: exit code, seconds, verdict) is written to LPC_MATRIX_REPORT (when set) and printed with -s.
Budgets scale with LPC_SLACK. Point it at another checkout read-only with LPC_E2E_ROOT=/path/to/checkout.

Run: python -m pytest tests/lpc_e2e/test_e2e_command_matrix.py    or    python -m unittest tests.lpc_e2e.test_e2e_command_matrix
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    from . import run as R
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    sys.path.insert(0, HERE)
    import run as R

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TARGET = os.path.abspath(os.environ.get("LPC_E2E_ROOT") or REPO)
SLACK = float(os.environ.get("LPC_SLACK") or os.environ.get("LP_TUI_SLACK") or 1)   # CI: the runner slack it sets
IS_WIN = sys.platform.startswith("win")
BUDGET_HELP = 6.0 * SLACK          # --help / bogus option: argv parsing only
BUDGET_RUN = 12.0 * SLACK          # a real run against a closed port (refused at once)
HARD_KILL = 45.0
WORKERS = int(os.environ.get("LPC_MATRIX_WORKERS") or 6)
BOGUS = "--zz-matrix-bogus"

TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\)|^\w+Error: ", re.M)
FAKE_KEY = "lpk_" + "matrixtest" + "0123456789abcdef"

# The safest real run of each form: {form: argv or {"argv": [...], "env": {...}, "pre": [argv, ...]}}. "{dir}" is a fresh
# project folder (index.html inside). "pre" runs first in the same HOME (untimed) to set up what the form needs.
_NOTE = ["note", "new", "matrix-note", "--body", "written by the command matrix"]
RUN = {
    "hub": ["hub", "{dir}"],
    "code": ["code", "{dir}"],
    "creative": ["creative", "{dir}", "--status"],
    "gpu": ["gpu", "RTX4090"],                       # no --yes: never rents (no key and no credits here anyway)
    "gpu ls": ["gpu", "ls"],
    "gpu stop": ["gpu", "stop", "no-such-box"],
    "gpu ssh": ["gpu", "ssh", "no-such-box"],
    "gpu sync": ["gpu", "sync", "no-such-box"],                # an unknown rental: not_found, nothing copied
    "gpu prices": ["gpu", "prices", "RTX4090"],
    "gpu connect": {"argv": ["gpu", "connect", "vast"], "env": {"LPC_NO_INPUT": "1"}},
    "deploy": ["deploy", "{dir}"],
    "push": ["push", "{dir}"],
    "share": ["share", "{dir}", "--people"],
    "connect": ["connect", "ls"],
    "connect ls": ["connect", "ls"],
    "connect github": ["connect", "github", "--no-gh"],
    "connect cloudflare": {"argv": ["connect", "cloudflare"], "env": {"PATH": os.devnull}},   # no Node: no npx wrangler wait
    "connect rm": ["connect", "rm", "github"],
    "connect vast": {"argv": ["connect", "vast"], "env": {"LPC_NO_INPUT": "1"}},   # no key on stdin: refuses, stores nothing
    "gen": ["gen", "image", "--models"],
    "gen image": ["gen", "image", "a red cube on a table"],
    "gen video": ["gen", "video", "a red cube turning", "--no-wait"],
    "doctor": ["doctor"],
    "update": ["update"],
    "stop": ["stop", "--all"],
    "version": ["version"],
    "login": ["login", "--no-open"],
    "logout": ["logout"],
    "whoami": ["whoami"],
    "credits": ["credits"],
    "init": ["init", "{dir}", "--no-login"],
    "spaces": ["spaces"],
    "spaces ls": ["spaces", "ls"],
    "spaces new": ["spaces", "new", "matrix-space"],
    "spaces open": {"argv": ["spaces", "open"], "after": [["spaces", "stop"]]},
    "spaces search": ["spaces", "search", "hello"],
    "spaces stop": ["spaces", "stop"],
    "spaces claim": ["spaces", "claim"],
    "spaces import-check": ["spaces", "import-check", "{dir}", "--no-api"],
    "spaces import": ["spaces", "import", "--from", "cherry", "--source", "{dir}", "--dry-run"],   # a dry run writes nothing
    "keys": ["keys", "ls"],
    "keys ls": ["keys", "ls"],
    "keys providers": ["keys", "providers"],
    "keys add": {"argv": ["keys", "add", "openai"], "env": {"LPC_NO_INPUT": "1"}},   # no key on stdin: refuses
    "keys rm": ["keys", "rm", "openai"],
    "note": ["note", "ls"],
    "note ls": ["note", "ls"],
    "note new": _NOTE,
    "note read": {"argv": ["note", "read", "matrix-note"], "pre": [_NOTE]},
    "note edit": {"argv": ["note", "edit", "matrix-note", "--body", "edited"], "pre": [_NOTE]},
    "note search": {"argv": ["note", "search", "matrix"], "pre": [_NOTE]},
    "note comment": {"argv": ["note", "comment", "matrix-note", "looks fine"], "pre": [_NOTE]},
    "agent-help": ["agent-help"],
    "tool": ["tool", "--list"],
    "mail": {"argv": ["mail", "presets"]},
    "mail pick": ["mail", "pick", "{dir}/index.html"],        # no terminal here: needs_confirm, nothing is picked
    "mail picks": {"argv": ["mail", "picks"]},
    # M19 approvals: no terminal here, so approve/token refuse (13); an unknown code/token is not_found; nothing is approved
    "approve": ["approve", "AAAA-BBBB"],
    "approvals": ["approvals", "ls"],
    "approvals pending": ["approvals", "pending"],
    "approvals ls": ["approvals", "ls"],
    "approvals token": ["approvals", "token", "--scope", "mail.attach", "--folder", "{dir}"],
    "approvals revoke": ["approvals", "revoke", "nosuch"],
    "approvals end": ["approvals", "end", "nosuch"],
    "approvals log": ["approvals", "log"],
}
# mail sub-commands: each needs the lpmail binary (and an IMAP account). Here there is none: lpc looks for it at the closed
# manifest port and must say so with a documented exit (missing_dependency / network ...), in one JSON object.
for _s, _a in (("accounts", []), ("folders", []), ("drafts", []), ("presets", []), ("tools", []), ("ls", []),
               ("read", ["1"]), ("search", ["hello"]), ("save", ["1", "1"]), ("summarise", []), ("remove", ["a@example.com"]),
               ("add", ["--preset", "gmail", "--email", "a@example.com"]),
               ("send", ["--to", "a@example.com", "--subject", "s", "--text", "t", "--dry-run"]),
               ("draft", ["--to", "a@example.com", "--subject", "s", "--text", "t"])):
    RUN["mail " + _s] = {"argv": ["mail", _s] + _a}

# Forms that are not run for real (their --help / bogus checks still run), with the reason.
SKIP_RUN = {
    "spaces serve": "a foreground server that runs until stopped (spaces open starts the same one in the background and is run)",
}
# Sub-commands whose argv takes free text, so a stray option is not a usage error by design (bogus checks skipped), with why.
FREE_TEXT = {
    "mail search": "every word after `search` is the query (lpc mail search QUERY); a word that starts with -- is searched for",
}
# Forms that need no LogicPacks API (and nothing remote): with the API down they must still exit 0.
LOCAL_OK = {"hub", "code", "stop", "version", "agent-help", "logout", "doctor", "tool",
            "spaces", "spaces ls", "spaces new", "spaces open", "spaces search", "spaces stop",
            "note", "note ls", "note new", "note read", "note edit", "note search", "note comment",
            "connect", "connect ls", "init", "creative"}
NEEDS_NATIVE = {"hub", "code"}          # start the fake lpws: stopped again with `lpc stop --all`
SIGNED_IN = ("whoami", "credits", "gen", "gen image", "gen video", "login")   # also run with a made-up LogicPacks key in the env

# Forms whose --json run exits differently from the human run on purpose: {form: why}. Everywhere else the same run must give
# the same exit code with and without --json.
JSON_DIFFERS = {
    "gpu ssh": "an interactive terminal: with --json it exits 2 and points agents at `lpc gpu ls --json` (the ssh command)",
}

# Known gaps found by this matrix that their owners have not fixed yet: {(form, check): why}. Strict: a gap that stops showing
# up fails too (remove the entry).
KNOWN_GAPS = {}


# ------------------------------------------------------------------ running lpc
def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


_SECRETISH = re.compile(r"(_API_KEY|_API_TOKEN|_TOKEN|_SECRET|_KEY|PASSWORD)$")


def _env(tmp, home_name, base, bindir):
    env = {k: v for k, v in os.environ.items()
           if not _SECRETISH.search(k) and not k.startswith(("LPC_", "LP_", "LOGICPACKS_", "M70_", "LPMAIL_"))
           and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    home = os.path.join(tmp, "home-" + home_name)
    os.makedirs(home, exist_ok=True)
    env.update({
        "HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
        "APPDATA": os.path.join(home, "AppData", "Roaming"), "LOCALAPPDATA": os.path.join(home, "AppData", "Local"),
        "LP_HOME": os.path.join(home, ".logicpacks"), "LP_MASTER_BACKEND": "file",
        "PYTHONPATH": TARGET, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
        "LPC_API_BASE": base, "LP_REGISTRY": base, "LP_ACCESS_API": base, "LP_AI_URL": base + "/ai/v1",
        "LPC_MANIFEST_URL": base + "/lpc/manifest.json", "LP_GATEWAY": base,
        "http_proxy": base, "https_proxy": base, "HTTP_PROXY": base, "HTTPS_PROXY": base, "ALL_PROXY": base,
        "all_proxy": base, "no_proxy": "127.0.0.1,localhost,::1", "NO_PROXY": "127.0.0.1,localhost,::1",
        "LPC_BIN_DIR": bindir, "LPC_NO_BROWSER": "1", "LP_NO_BROWSER": "1", "BROWSER": "true",
        "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "WRANGLER_SEND_METRICS": "false",
        "NO_COLOR": "1", "CI": "1",
    })
    return env


def _fake_lpws_dir(tmp):
    d = os.path.join(tmp, "bin")
    R.make_fake_lpws(d)
    return d


def _kill_tree(p):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(p.pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass


def _run(argv, env, cwd):
    t0 = time.perf_counter()
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}
    p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    hung = False
    try:
        so, se = p.communicate(timeout=HARD_KILL)
    except subprocess.TimeoutExpired:
        hung = True
        _kill_tree(p)
        try:
            so, se = p.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            so, se = b"", b""
    return {"rc": None if hung else p.returncode, "s": time.perf_counter() - t0, "hung": hung,
            "out": so.decode(errors="replace"), "err": se.decode(errors="replace")}


def _one_json(text):
    """The one JSON object stdout must be in --json mode, or None."""
    lines = [x for x in text.splitlines() if x.strip()]
    if len(lines) != 1:
        return None
    try:
        d = json.loads(lines[0])
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


class Matrix:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-matrix-")
        self.base = "http://127.0.0.1:%d" % _closed_port()
        self.bindir = _fake_lpws_dir(self.tmp)
        self.rows = []              # (form, check, rc, seconds, problems)
        self._n = 0
        env = self.env("probe")
        r = subprocess.run([sys.executable, "-c", "import json; from lp.lpc.main import COMMANDS; from lp.lpc import out; "
                            "print(json.dumps({'c': list(COMMANDS), 'x': {k: v[0] for k, v in out.EXIT.items()}}))"],
                           cwd=TARGET, env=env, capture_output=True, timeout=60)
        if r.returncode:
            raise AssertionError("cannot import lpc from %s: %s" % (TARGET, r.stderr.decode(errors="replace")[-2000:]))
        d = json.loads(r.stdout)
        self.commands, self.exit_table = d["c"], d["x"]
        self.names = {v: k for k, v in self.exit_table.items()}
        ah = _run(["agent-help", "--json"], env, TARGET)
        self.agent_help = _one_json(ah["out"]) or {}
        self.specs = self.agent_help.get("commands") or {}

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, name, **extra):
        e = _env(self.tmp, name, self.base, self.bindir)
        for k, v in extra.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def folder(self, name):
        d = os.path.join(self.tmp, "proj-" + name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "index.html"), "w") as f:
            f.write("<!doctype html><title>matrix</title><h1>matrix</h1>\n")
        return d

    # -------------------------------------------------------------- forms
    def forms(self):
        """[(form, [words])]: each command, then "command sub" for every documented sub-command."""
        out = []
        for c in self.commands:
            out.append((c, [c]))
            for sub in (self.specs.get(c) or {}).get("subcommands") or {}:
                out.append(("%s %s" % (c, sub), [c] + sub.split()))     # "own ls" (lpc keys own ls) is two words
        return out

    def documented_exits(self, form):
        cmd = form.split(" ", 1)[0]
        return set((self.specs.get(cmd) or {}).get("exits") or ["ok", "error", "usage"]) | {"ok"}

    # -------------------------------------------------------------- checks
    def _common(self, r, budget):
        p = []
        if r["hung"]:
            p.append("hung (killed after %ds): %r" % (HARD_KILL, (r["err"] or r["out"]).strip()[-300:]))
        elif r["s"] > budget:
            p.append("slow %.1fs > %.1fs" % (r["s"], budget))
        if TRACEBACK_RE.search(r["out"]) or TRACEBACK_RE.search(r["err"]):
            p.append("traceback")
        if FAKE_KEY in r["out"] or FAKE_KEY in r["err"]:
            p.append("key printed")
        return p

    def _json_shape(self, r, p):
        d = _one_json(r["out"])
        if d is None:
            p.append("--json stdout is not one JSON object: %r" % r["out"][:200])
            return None
        rc = r["rc"]
        if "ok" not in d or bool(d["ok"]) != (rc == 0):
            p.append("json ok=%r but exit %s" % (d.get("ok"), rc))
        if rc != 0:
            e = d.get("error")
            if not isinstance(e, dict) or not e.get("code") or not e.get("message"):
                p.append("json error is not {code, message}: %r" % (e,))
            elif e.get("code") != self.names.get(rc):
                p.append("json error.code %r does not match exit %s (%s)" % (e.get("code"), rc, self.names.get(rc)))
            if d.get("exit_code") != rc:
                p.append("json exit_code %r != exit %s" % (d.get("exit_code"), rc))
        return d

    def check_help(self, form, words, variant):
        flag = "-h" if variant == "h" else "--help"
        argv = words + [flag] + (["--json"] if variant == "help-json" else [])
        r = _run(argv, self.env("help"), self.tmp)
        p = self._common(r, BUDGET_HELP)
        if r["rc"] != 0:
            p.append("exit %s (want 0): %s" % (r["rc"], (r["err"] or r["out"]).strip()[-200:]))
        if variant == "help-json":
            d = self._json_shape(r, p)
            if d is not None and not any(isinstance(v, str) and len(v) > 20 for v in d.values()):
                p.append("--help --json carries no help text")
        else:
            text = r["out"]
            if not text.strip():
                p.append("no help on stdout")
            elif words[0] not in text and "usage" not in text.lower():
                p.append("help does not name the command")
        return r, p

    def check_bogus(self, form, words, variant):
        argv = words + [BOGUS] + (["--json"] if variant == "bogus-json" else [])
        r = _run(argv, self.env("bogus"), self.tmp)
        p = self._common(r, BUDGET_HELP)
        if r["rc"] != 2:
            p.append("exit %s (want 2 usage): %s" % (r["rc"], (r["err"] or r["out"]).strip()[-200:]))
        if variant == "bogus-json":
            self._json_shape(r, p)
        elif not r["err"].strip():
            p.append("no message on stderr")
        return r, p

    def check_run(self, form, variant):
        spec = RUN[form]
        spec = spec if isinstance(spec, dict) else {"argv": spec}
        self._n += 1
        name = "run%d" % self._n
        proj = self.folder(name)
        extra = dict(spec.get("env") or {})
        if variant.startswith("key"):
            extra["LOGICPACKS_API_KEY"] = FAKE_KEY
        env = self.env(name, **extra)
        fill = lambda a: [x.replace("{dir}", proj) for x in a]           # noqa: E731
        for pre in spec.get("pre") or []:
            _run(fill(pre), env, proj)
        argv = fill(spec["argv"]) + (["--json"] if variant.endswith("json") else [])
        r = _run(argv, env, proj)
        for after in spec.get("after") or []:
            _run(fill(after), env, proj)
        if form.split(" ")[0] in NEEDS_NATIVE or form == "init":
            _run(["stop", "--all"], env, proj)                           # leaves no fake lpws behind
        p = self._common(r, BUDGET_RUN)
        rc = r["rc"]
        if rc is not None:
            name_rc = self.names.get(rc)
            if name_rc is None:
                p.append("exit %s is not in lpc's exit table" % rc)
            elif name_rc not in self.documented_exits(form):
                p.append("exit %s (%s) is not documented for %s in agent-help" % (rc, name_rc, form.split(" ")[0]))
            if form in LOCAL_OK and not variant.startswith("key") and rc != 0:
                p.append("local form failed with the API down: exit %s: %s" % (rc, (r["err"] or r["out"]).strip()[-200:]))
        if variant.endswith("json"):
            self._json_shape(r, p)
        return r, p

    def cells(self):
        """[(form, check, fn)] for the whole matrix."""
        cells = []
        for form, words in self.forms():
            for v in ("help", "help-json", "h"):
                cells.append((form, v, lambda f=form, w=words, v=v: self.check_help(f, w, v)))
            if form not in FREE_TEXT:
                for v in ("bogus", "bogus-json"):
                    cells.append((form, v, lambda f=form, w=words, v=v: self.check_bogus(f, w, v)))
            if form in RUN:
                vs = ("run", "run-json") + (("key-run", "key-run-json") if form in SIGNED_IN else ())
                for v in vs:
                    cells.append((form, v, lambda f=form, v=v: self.check_run(f, v)))
        return cells

    def run_all(self):
        cells = self.cells()
        last = [c for c in cells if c[0] == "stop"]                      # `stop --all` runs after the rest
        first = [c for c in cells if c[0] != "stop"]
        with ThreadPoolExecutor(WORKERS) as ex:
            res = list(ex.map(lambda c: (c[0], c[1], c[2]()), first))
        res += [(f, v, fn()) for f, v, fn in last]
        for form, check, (r, p) in res:
            self.rows.append((form, check, r["rc"], r["s"], p))
        return self.rows

    def table(self):
        L = ["| form | check | exit | s | verdict |", "|---|---|---|---|---|"]
        for form, check, rc, s, p in self.rows:
            gap = KNOWN_GAPS.get((form, check))
            verdict = "ok" if not p else ("known gap: " if gap else "FAIL: ") + "; ".join(p)
            L.append("| %s | %s | %s | %.2f | %s |" % (form, check, rc, s, verdict.replace("|", "/")))
        return "\n".join(L) + "\n"


class TestCommandMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = Matrix()

    @classmethod
    def tearDownClass(cls):
        cls.m.close()

    def test_every_command_is_documented(self):
        m = self.m
        self.assertTrue(m.commands, "no commands from lp.lpc.main.COMMANDS")
        missing = [c for c in m.commands if c not in m.specs]
        self.assertEqual(missing, [], "commands with no agent-help entry")
        for c, s in m.specs.items():
            for k in ("summary", "usage", "exits"):
                self.assertTrue(s.get(k), "%s: agent-help has no %s" % (c, k))

    def test_exit_table_matches(self):
        m = self.m
        self.assertEqual({e["name"]: e["code"] for e in m.agent_help.get("exit_codes") or []}, m.exit_table)
        self.assertEqual(len(set(m.exit_table.values())), len(m.exit_table), "two names share an exit code")
        for c, s in m.specs.items():
            unknown = [e for e in s.get("exits") or [] if e not in m.exit_table]
            self.assertEqual(unknown, [], "%s documents exit names lpc does not have" % c)

    def test_every_form_has_a_run_or_a_reason(self):
        m = self.m
        missing = [f for f, _w in m.forms() if f not in RUN and f not in SKIP_RUN]
        self.assertEqual(missing, [], "forms with no RUN entry and no SKIP_RUN reason (add one)")
        stale = [f for f in list(RUN) + list(SKIP_RUN) if f not in dict(m.forms())]
        self.assertEqual(stale, [], "RUN / SKIP_RUN entries for forms agent-help no longer documents")

    def test_top_level(self):
        m = self.m
        env = m.env("top")
        for argv, want in ((["--help"], 0), (["-h"], 0), (["--version"], 0), (["version", "--json"], 0),
                           (["zz-no-such-command"], 2), (["--zz-bogus"], 2), (["zz-no-such-command", "--json"], 2),
                           (["agent-help", "--json"], 0)):
            r = _run(argv, env, m.tmp)
            self.assertEqual(r["rc"], want, "lpc %s: exit %s, stderr %s" % (" ".join(argv), r["rc"], r["err"][-300:]))
            self.assertFalse(TRACEBACK_RE.search(r["err"] + r["out"]), "lpc %s printed a traceback" % " ".join(argv))
            if "--json" in argv:
                p = []
                d = m._json_shape(r, p)
                self.assertEqual(p, [], "lpc %s" % " ".join(argv))
                if argv[0] == "version":
                    self.assertTrue(d.get("version"), d)

    def test_matrix(self):
        m = self.m
        rows = m.run_all()
        table = m.table()
        report = os.environ.get("LPC_MATRIX_REPORT")
        if report:
            with open(report, "w") as f:
                f.write(table)
        sys.stderr.write("\n" + table)
        fails, gone = [], []
        for form, check, rc, s, p in rows:
            gap = (form, check) in KNOWN_GAPS
            if p and not gap:
                fails.append("%s [%s] exit %s: %s" % (form, check, rc, "; ".join(p)))
            elif gap and not p:
                gone.append("%s [%s]" % (form, check))
        rcs = {(form, check): rc for form, check, rc, _s, _p in rows}
        for (form, check), rc in sorted(rcs.items()):
            if check in ("run", "key-run") and form not in JSON_DIFFERS and (form, check + "-json") in rcs:
                if rcs[(form, check + "-json")] != rc:
                    fails.append("%s [%s] exit %s but with --json exit %s" % (form, check, rc, rcs[(form, check + "-json")]))
        stale = [f for f in JSON_DIFFERS if (f, "run") in rcs and rcs[(f, "run")] == rcs.get((f, "run-json"))]
        self.assertEqual(stale, [], "JSON_DIFFERS entries whose exits match now (remove them)")
        self.assertGreater(len(rows), 4 * len(m.forms()), "the matrix ran fewer cells than expected")
        self.assertEqual(fails, [], "\n" + "\n".join(fails))
        self.assertEqual(gone, [], "known gaps that are fixed now (remove them from KNOWN_GAPS)")


if __name__ == "__main__":
    unittest.main()
