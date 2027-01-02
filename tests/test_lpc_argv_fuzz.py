"""Seeded argv fuzz over every lpc command (workflow cli-argv-fuzz).

For each command the router knows (lp.lpc.main.COMMANDS, plus the bare `lpc` / `lpc DIR` route) the generator reads its
agent-help spec (lp/lpc/spec.py + the module's SPEC: subcommands, options, metavars) and makes seeded random argv lists:
unknown flags, options missing their value, unicode and paths with spaces, long values, key-shaped strings, repeated global
flags in any position, `--` tails, odd words ("", "-", "=", newlines, $(...)), the LPC_JSON env instead of --json.
Each case runs the REAL lpc (python -m lp.lpc.main, or LPC_UNDER_TEST) in a fresh temp HOME/LP_HOME with the socket guard
(tests/netguard: no Python child may leave this computer), LPC_NO_BROWSER / LP_NO_BROWSER, the LogicPacks API at a closed
127.0.0.1 port, a file vault (never the keychain), gh signed out, stdin from /dev/null and a PATH that holds only python and
git (no gh, wrangler, ssh, curl, cloudflared: nothing that is not Python can reach the network either).

Invariants per case:
  traceback   no Python traceback on stdout or stderr
  exit        the exit code is one of lp/lpc/out.py EXIT (never a signal, never an undocumented number)
  json        with --json (or LPC_JSON=1): stdout is exactly one JSON object, and its "ok" matches exit 0
  echo        a key-shaped word from argv never comes back (whole or any 12-character run) on stdout or stderr
  slow        it ends within LPC_FUZZ_BUDGET seconds (default 5, times LPC_SLACK)

A violation is shrunk to a minimal repro (tokens dropped one at a time while the same violation stays) and written, with the
owner (the milestone that owns the command, LPC-BRIEF.md file ownership), to LPC_FUZZ_OUT (default: a temp folder, printed):
findings.jsonl + FINDINGS-<owner>.md. Key-shaped values are written as <KEY:kind>, never the value.

Known findings are listed in KNOWN below: the random run tolerates them (and still reports them), and each one also has a fixed
repro in KnownFindings marked expectedFailure with its owner, so a fix shows up as an unexpected success (then drop the entry).

Env:
  LPC_FUZZ_SEED    seed (default 20270102)
  LPC_FUZZ_N       cases (default 60 for ArgvFuzz; 2000 for ArgvFuzzWide)
  LPC_FUZZ_WIDE=1  run ArgvFuzzWide (also runs when named on the command line: python -m unittest tests.test_lpc_argv_fuzz.ArgvFuzzWide)
  LPC_FUZZ_WORKERS parallel runs (default min(8, cpus))
  LPC_FUZZ_BUDGET  seconds per case (default 5); LPC_SLACK multiplies it
  LPC_FUZZ_OUT     where repros and findings go
Run: python -m unittest tests.test_lpc_argv_fuzz      (x86: x86run.sh <branch> tests.test_lpc_argv_fuzz)
"""
import json
import os
import random
import re
import shutil
import signal
import string
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

from lp.lpc import out, spec  # noqa: E402
from lp.lpc.main import COMMANDS  # noqa: E402
from lpc_e2e import run as e2e  # noqa: E402

IS_WIN = sys.platform.startswith("win")
SEED = int(os.environ.get("LPC_FUZZ_SEED") or 20270102)
SLACK = float(os.environ.get("LPC_SLACK") or 1)
BUDGET = float(os.environ.get("LPC_FUZZ_BUDGET") or 5) * SLACK
HARD_KILL = max(BUDGET * 3, 15.0)
WORKERS = int(os.environ.get("LPC_FUZZ_WORKERS") or min(8, os.cpu_count() or 2))
GUARD_DIR = os.path.join(HERE, "netguard")
TRACEBACK = "Traceback (most recent call last)"
MAX_SHRINK_RUNS = 30

# command -> owner (LPC-BRIEF.md "File ownership"; lp/lpc/cmd_gpu.py is M17's now)
OWNERS = {
    "": "M0", "hub": "M3", "code": "M0", "doctor": "M0", "update": "M0", "stop": "M0", "version": "M0",
    "creative": "M4", "gen": "M4", "gpu": "M17", "deploy": "M6", "push": "M6", "connect": "M6", "tool": "M6",
    "share": "M7", "mail": "M16", "login": "M14a", "logout": "M14a", "whoami": "M14a", "credits": "M14a", "init": "M14a",
    "keys": "M14a", "agent-help": "M14b", "spaces": "M15", "note": "M15",
}
KIND_OWNER = {"json": "M14b", "exit": "M14b"}      # conventions (out.py) are M14b's; the command's owner is named too

# Known findings from the x86 runs (seed 20270102, 60 and 2000 cases; no traceback, json or exit finding in either).
# command "*" = any command; argv: <KEY:kind> = a fresh key of that kind, {long:N} = N times "y"; match(case) narrows the
# random run's tolerance to the same trigger.
KNOWN = [
    {"command": "*", "kind": "slow", "argv": ["logout", "{long:60000}"], "owner": "M14b",
     "match": lambda c: any(len(a) >= 8000 for a in c.argv),
     "note": "one long argv word (30000 chars: 5-9 s on x86, any command, even a usage error) is slow: out.looks_secret/hide "
             "run lp.scan.find_secrets over the whole word and the url-credentials rule is quadratic (Mac: 8000 chars 0.06 s, "
             "30000 chars 0.84 s per call, hide 1.7 s). Fix: skip the scan (or cap the word) past a few KB in out.py; "
             "lp/scan.py url-credentials regex bounded"},
    {"command": "creative", "kind": "echo", "argv": ["--json", "creative", "--status", "<KEY:ghp>"], "owner": "M4",
     "match": lambda c: "--status" in c.argv,
     "note": "lpc creative --status WORD takes a key-shaped WORD as the folder and prints it back (exit 0, folder path in the "
             "result); should refuse a secret-looking folder word or print it as [hidden]"},
    {"command": "note", "kind": "echo", "argv": ["note", "search", "<KEY:ghp>"], "owner": "M15",
     "match": lambda c: "search" in c.argv,
     "note": "lpc note search KEY prints the key-shaped search text back (exit 0); should show it as [hidden] (out.shown_arg)"},
    {"command": "spaces", "kind": "json", "argv": ["spaces", "serve", "--json"], "owner": "M15",
     "match": lambda c: c.serves,
     "note": "lpc spaces serve --json (the documented hub backend form) never shows its {pid, port, url, token} object while it "
             "runs: spaces_api.serve writes it to sys.stdout, which out.run's --json mode has swapped for a buffer, so it comes "
             "out only when the server stops (stdout empty after 5 s). Fix: out.emit_now(info) in --json mode. (After the fix a "
             "--token=VALUE is printed back on purpose: the echo check will then want an exception for serve's own token.)"},
]


# ------------------------------------------------------------------ key-shaped canaries
ALNUM = string.ascii_letters + string.digits


def _rand(rng, n, alphabet=ALNUM):
    while True:
        v = "".join(rng.choice(alphabet) for _ in range(n))
        if alphabet is not ALNUM or (any(c.isdigit() for c in v) and any(c.isalpha() for c in v)):
            return v


KEY_KINDS = {
    "sk": lambda r: "sk-proj-" + _rand(r, 40),
    "ghp": lambda r: "ghp_" + _rand(r, 36),
    "lpk": lambda r: "lpk_" + _rand(r, 32),
    "ant": lambda r: "sk-ant-api03-" + _rand(r, 40),
    "raw": lambda r: _rand(r, 40),
    "aws": lambda r: "AKIA" + _rand(r, 16, string.ascii_uppercase + string.digits),
}


def make_key(rng, kind=None):
    kind = kind or rng.choice(sorted(KEY_KINDS))
    return kind, KEY_KINDS[kind](rng)


def key_runs(key, text):
    """Is the key, or any 12-character run of it, in text?"""
    if len(key) <= 12:
        return key in text
    return any(key[i:i + 12] in text for i in range(0, len(key) - 11))


# ------------------------------------------------------------------ spec -> generator
def parse_options(s):
    """[(flags tuple, metavar or None, choices or None)] from a spec's options ("-m, --model ID", "--own / --credits",
    "--provider vast|runpod")."""
    res = []
    for o in (s or {}).get("options") or []:
        f = str(o.get("flag") or "")
        if f.startswith("-- ") or not f.startswith("-"):
            continue
        for alt in f.split(" / "):
            words = alt.replace(",", " ").split()
            flags = tuple(w for w in words if w.startswith("-") and len(w) > 1)
            rest = [w for w in words if not w.startswith("-")]
            meta = rest[0] if rest else None
            choices = meta.split("|") if meta and "|" in meta else None
            if flags:
                res.append((flags, meta, choices))
    return res


def parse_subcommands(s):
    """[[word, ...]] from a spec's subcommands ("own add" -> ["own", "add"])."""
    res = []
    for k in ((s or {}).get("subcommands") or {}):
        words = [w for w in str(k).split() if re.fullmatch(r"[a-z][a-z0-9-]*", w)]
        if words:
            res.append(words)
    return res


def command_table():
    """{command: (subcommands, options)}; "" is the bare `lpc` / `lpc DIR` route (the hub)."""
    t = {"": ([], parse_options(spec.get("hub")))}
    for name in spec.registered():
        s = spec.get(name) or {}
        t[name] = (parse_subcommands(s), parse_options(s))
    return t


GLOBALS = ["--json", "--yes", "-y", "--no-input", "--no-open"]
UNICODE = ["ünïcødé", "名前 テスト", "emoji 🚀🔥", "zero\u200bwidth", "rtl \u202etxt", "e\u0301\u0301\u0301", "Ω≈ç√∫", "ß" * 50]
ODD = ["", "-", "--=", "=", "=x", ".", "@file", "%s%n%x", "$(echo hi)", "`id`", "a\nb", "a\tb", "\\", "'", '"', "{}", "[]",
       "-1", "0", "1e309", "NaN", "99999999999999999999", "--", "---", "-Z", "-abc", "~", "*", "?"]


SERVE_COMMANDS = ("spaces", "mail", "share", "hub", "code", "creative")


class Case:
    __slots__ = ("cid", "command", "argv", "env", "keys", "json")

    def __init__(self, cid, command, argv, env, keys):
        self.cid, self.command, self.argv, self.env, self.keys = cid, command, list(argv), dict(env), list(keys)
        self.json = json_expected(self.argv, self.env)

    @property
    def serves(self):
        """A server form (`lpc spaces serve`): it runs until stopped by design, so it is stopped at the budget and not slow."""
        return self.command in SERVE_COMMANDS and "serve" in self.argv[self.argv.index(self.command) + 1:]

    def cmd_index(self):
        return self.argv.index(self.command) if self.command in self.argv else -1

    def shown(self):
        """argv / env with every key written as <KEY:kind>."""
        def mask(t):
            for kind, k in self.keys:
                t = t.replace(k, "<KEY:%s>" % kind)
            return t
        return [mask(a) for a in self.argv], {k: mask(v) for k, v in self.env.items()}


def json_expected(argv, env):
    i = argv.index("--") if "--" in argv else len(argv)
    return "--json" in argv[:i] or env.get("LPC_JSON") == "1"


class Gen:
    """Seeded case generator. Paths it makes are inside `tmp` only (never /, never the checkout)."""

    def __init__(self, seed, tmp):
        self.rng = random.Random(seed)
        self.tmp = tmp
        self.table = command_table()
        self.commands = sorted(self.table)

    def value(self, keys, choices=None):
        r = self.rng
        pick = r.random()
        if choices and pick < 0.3:
            return r.choice(choices)
        if pick < 0.42:
            kind, k = make_key(r)
            keys.append((kind, k))
            return k
        if pick < 0.56:
            return r.choice(UNICODE)
        if pick < 0.68:
            return r.choice([os.path.join(self.tmp, "dir with space", "ü file.txt"), os.path.join(self.tmp, "dir with space"),
                             "sub dir/x y", os.path.join(self.tmp, "missing dir", "nope"), ".", ".."])
        if pick < 0.76:
            return r.choice(["x" * r.choice([300, 5000, 20000]), "ab " * 2000])
        if pick < 0.9:
            return r.choice(ODD)
        return r.choice(["RTX4090", "openai", "github", "cloudflare", "hello world", "note-1", "1", "viewer", "vast", "main"])

    def mutate(self, opts, keys):
        """A few argv words and whether they must go last (an option with its value missing)."""
        r = self.rng
        m = r.choice(("known", "known", "unknown", "missing", "unicode", "path", "long", "key", "key", "odd", "eq"))
        if m == "known" and opts:
            flags, meta, choices = r.choice(opts)
            f = r.choice(flags)
            return ([f, self.value(keys, choices)] if meta else [f]), False
        if m == "missing" and opts:
            with_meta = [o for o in opts if o[1]] or opts
            return [r.choice(r.choice(with_meta)[0])], True
        if m == "eq" and opts:
            flags, meta, choices = r.choice(opts)
            return ["%s=%s" % (r.choice([f for f in flags if f.startswith("--")] or ["--zz"]), self.value(keys, choices))], False
        if m == "unknown":
            w = "--zz-" + _rand(r, 5, string.ascii_lowercase)
            return r.choice([[w], [w + "=" + self.value(keys)], [w, self.value(keys)], ["-Q"], ["--no-such"]]), False
        if m == "key":
            kind, k = make_key(r)
            keys.append((kind, k))
            flag = r.choice([None, None, "--token", "--key", "--api-key"] + [o[0][-1] for o in opts if o[1]][:4])
            if flag is None:
                return [k], False
            return (["%s=%s" % (flag, k)] if r.random() < 0.5 else [flag, k]), False
        if m == "unicode":
            return [r.choice(UNICODE)], False
        if m == "path":
            return [r.choice([os.path.join(self.tmp, "dir with space"), "sub dir", os.path.join(self.tmp, "ü dir")])], False
        if m == "long":
            return ["y" * r.choice([1000, 8000, 30000])], False
        return [r.choice(ODD)], False

    def case(self, cid, command):
        r = self.rng
        subs, opts = self.table[command]
        keys, words, tail = [], [], []
        if command:
            words.append(command)
        if subs and r.random() < 0.8:
            words += r.choice(subs)
        for _ in range(r.randint(0, 4)):
            w, last = self.mutate(opts, keys)
            (tail if last else words).extend(w)
        words += tail
        if r.random() < 0.15:                           # a `--` tail (what follows belongs to the command)
            words += ["--"] + [self.value(keys) for _ in range(r.randint(0, 2))]
        env = {}
        if r.random() < 0.15:
            env["LPC_JSON"] = "1"
        elif r.random() < 0.75:
            words.insert(r.randint(0, len(words)), "--json")
        if r.random() < 0.4:                            # repeated / mixed globals anywhere (even after the command words)
            for _ in range(r.randint(1, 4)):
                words.insert(r.randint(0, len(words)), r.choice(GLOBALS))
        if r.random() < 0.1:
            env["LPC_YES"] = "1"
        return Case(cid, command, words, env, keys)

    def cases(self, n):
        """n cases, commands round-robin in a seeded order so a small n still touches every command."""
        order = list(self.commands)
        self.rng.shuffle(order)
        return [self.case(i, order[i % len(order)]) for i in range(n)]


# ------------------------------------------------------------------ running
def _bin_dir(root):
    """A PATH with only python and git (symlinks / copies): gh, wrangler, ssh, curl, cloudflared are absent."""
    d = os.path.join(root, "bin")
    os.makedirs(d, exist_ok=True)
    wanted = {"python3": e2e.python(), "python": e2e.python()}
    git = shutil.which("git")
    if git:
        wanted["git"] = git
    for name, src in wanted.items():
        dst = os.path.join(d, name + (".exe" if IS_WIN else ""))
        if not os.path.exists(dst):
            try:
                os.symlink(src, dst)
            except (OSError, NotImplementedError):
                shutil.copy2(src, dst)
    return d


class Runner:
    def __init__(self, root):
        self.root = root
        self.bin = _bin_dir(root)
        self.guard_log = os.path.join(root, "netguard.jsonl")
        self.proj = os.path.join(root, "proj")
        for d in (self.proj, os.path.join(root, "dir with space"), os.path.join(root, "ü dir"),
                  os.path.join(self.proj, "sub dir")):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(root, "dir with space", "ü file.txt"), "w", encoding="utf-8") as f:
            f.write("fuzz\n")
        with open(os.path.join(self.proj, "index.html"), "w") as f:
            f.write("<h1>fuzz</h1>\n")
        self.n = 0

    def env(self, home, extra):
        env = e2e.lpc_env(home)
        gh = os.path.join(home, ".gh")
        os.makedirs(gh, exist_ok=True)
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "CLOUDFLARE_API_TOKEN",
                  "CF_API_TOKEN", "SSH_AUTH_SOCK"):
            env.pop(k, None)
        env.update({
            "PATH": self.bin, "GH_CONFIG_DIR": gh, "LPC_NO_BROWSER": "1", "LP_NO_BROWSER": "1", "BROWSER": "true",
            "PYTHONPATH": os.pathsep.join([GUARD_DIR, env.get("PYTHONPATH") or ROOT]), "LPC_NETGUARD_LOG": self.guard_log,
            "PYTHONIOENCODING": "utf-8", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0",
        })
        env.update(extra)
        return env

    def run_case(self, case):
        return self.run(case.argv, case.env, stop_at=BUDGET if case.serves else None)

    def run(self, argv, extra_env, stop_at=None):
        home = tempfile.mkdtemp(prefix="h", dir=self.root)
        try:
            env = self.env(home, extra_env)
            kw = {"start_new_session": True} if not IS_WIN else {}
            t0 = time.monotonic()
            p = subprocess.Popen(e2e.lpc_cmd() + list(argv), env=env, cwd=self.proj, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
            timed_out = False
            try:
                so, se = p.communicate(timeout=stop_at or HARD_KILL)
            except subprocess.TimeoutExpired:
                timed_out = "stopped" if stop_at else True
                _kill(p)
                so, se = p.communicate()
            _kill(p)                                   # anything the command left in its process group
            dt = time.monotonic() - t0
            return {"rc": p.returncode, "stdout": so.decode("utf-8", "replace"), "stderr": se.decode("utf-8", "replace"),
                    "seconds": round(dt, 2), "timed_out": timed_out}
        finally:
            _rmtree_own(home, self.root)


def _kill(p):
    if IS_WIN:
        if p.poll() is None:
            p.kill()
        return
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _rmtree_own(path, root):
    """Remove a folder this test made (it must be inside root, the test's own temp folder)."""
    path, root = os.path.realpath(path), os.path.realpath(root)
    if path != root and path.startswith(root + os.sep):
        shutil.rmtree(path, ignore_errors=True)


def check(case, res):
    """[(kind, detail)] invariant violations of one run."""
    v = []
    both = res["stdout"] + "\n" + res["stderr"]
    if TRACEBACK in both:
        v.append(("traceback", _tail(res["stderr"] if TRACEBACK in res["stderr"] else res["stdout"])))
    if res["timed_out"] == "stopped":
        pass                                        # a server form, stopped at the budget on purpose
    elif res["timed_out"]:
        v.append(("slow", "killed after %.0f s" % HARD_KILL))
    elif res["seconds"] > BUDGET:
        v.append(("slow", "%.2f s > %.1f s" % (res["seconds"], BUDGET)))
    if not res["timed_out"] and res["rc"] not in out.NAME:
        v.append(("exit", "exit %s is not in out.EXIT" % res["rc"]))
    if case.json and res["timed_out"] is not True:   # a stopped server must have written its one object already
        text = res["stdout"].strip()
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if not isinstance(obj, dict) or "\n" in text:
            v.append(("json", "stdout is not exactly one JSON object: %r" % text[:160]))
        elif "ok" in obj and bool(obj["ok"]) != (res["rc"] == 0):
            v.append(("json", "ok=%r but exit %s" % (obj["ok"], res["rc"])))
    for kind, k in case.keys:
        if key_runs(k, both):
            v.append(("echo", "a <KEY:%s> from argv came back" % kind))
    return v


def _tail(text, n=6):
    return "\n".join(text.strip().splitlines()[-n:])


def known_match(case, kind):
    for kn in KNOWN:
        if kn["command"] in (case.command, "*") and kn["kind"] == kind and kn.get("match", lambda c: True)(case):
            return kn
    return None


def shrink(runner, case, kind):
    """Drop argv words / env keys one at a time while `kind` still shows; returns the smallest case found."""
    cur, runs = case, 0
    changed = True
    while changed and runs < MAX_SHRINK_RUNS:
        changed = False
        for i in range(len(cur.argv) - 1, -1, -1):
            if i == cur.cmd_index():
                continue
            if runs >= MAX_SHRINK_RUNS:
                break
            cand = Case(cur.cid, cur.command, cur.argv[:i] + cur.argv[i + 1:], cur.env,
                        [(kd, k) for kd, k in cur.keys])
            runs += 1
            if any(k == kind for k, _d in check(cand, runner.run_case(cand))):
                cur, changed = cand, True
        for e in list(cur.env):
            if runs >= MAX_SHRINK_RUNS:
                break
            env = dict(cur.env)
            env.pop(e)
            cand = Case(cur.cid, cur.command, cur.argv, env, cur.keys)
            runs += 1
            if any(k == kind for k, _d in check(cand, runner.run_case(cand))):
                cur, changed = cand, True
    return cur


def _mask(case, text):
    for kind, k in case.keys:
        text = text.replace(k, "<KEY:%s>" % kind)
        for i in range(0, max(0, len(k) - 11)):     # pieces too
            text = text.replace(k[i:i + 12], "<KEY:%s piece>" % kind)
    return text


def fuzz(test, n, seed):
    """Run n cases; returns (results summary, new findings, known findings). Writes repros."""
    root = tempfile.mkdtemp(prefix="lpc-argv-fuzz-")
    outdir = os.environ.get("LPC_FUZZ_OUT") or os.path.join(tempfile.gettempdir(), "lpc-argv-fuzz-%d-%d" % (seed, n))
    os.makedirs(outdir, exist_ok=True)
    try:
        runner = Runner(root)
        gen = Gen(seed, root)
        cases = gen.cases(n)
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            results = list(ex.map(lambda c: (c, runner.run_case(c)), cases))
        findings, seen, unconfirmed = [], set(), 0
        for c, res in results:
            viol = check(c, res)
            if any(k == "slow" for k, _d in viol) and not res["timed_out"]:
                alone = check(c, runner.run_case(c))     # slow under the parallel load? it must be slow alone too
                if not any(k == "slow" for k, _d in alone):
                    unconfirmed += 1
                    viol = [x for x in viol if x[0] != "slow"]
            for kind, detail in viol:
                sig = (c.command, kind)
                kn = known_match(c, kind)
                f = {"command": c.command or "(bare)", "kind": kind, "detail": _mask(c, detail),
                     "owner": OWNERS.get(c.command, "M0") + (" (conventions: %s)" % KIND_OWNER[kind] if kind in KIND_OWNER else ""),
                     "known": bool(kn), "seed": seed, "case": c.cid, "rc": res["rc"], "seconds": res["seconds"]}
                if sig not in seen:                  # first of its kind per command: shrink it to a minimal repro
                    seen.add(sig)
                    m = shrink(runner, c, kind)
                    f["repro_argv"], f["repro_env"] = m.shown()
                    r2 = runner.run_case(m)
                    f["repro_rc"] = r2["rc"]
                    f["stderr_tail"] = _mask(m, _tail(r2["stderr"]))
                    f["stdout_head"] = _mask(m, r2["stdout"][:300])
                else:
                    f["argv"], f["env"] = c.shown()
                findings.append(f)
        stats = {"cases": len(results), "seed": seed, "workers": WORKERS, "budget_s": BUDGET,
                 "max_s": max((r["seconds"] for _c, r in results), default=0),
                 "commands": sorted({c.command or "(bare)" for c, _r in results}),
                 "exit_codes": sorted({r["rc"] for _c, r in results if r["rc"] is not None}),
                 "netguard_blocks": _count_lines(runner.guard_log), "slow_only_in_parallel": unconfirmed,
                 "served": sum(1 for c, _r in results if c.serves)}
        _write(outdir, stats, findings)
        return stats, [f for f in findings if not f["known"]], [f for f in findings if f["known"]], outdir
    finally:
        _rmtree_tmp(root)


def _rmtree_tmp(root):
    root = os.path.realpath(root)
    if os.path.basename(root).startswith("lpc-argv-fuzz-") and root.startswith(os.path.realpath(tempfile.gettempdir())):
        shutil.rmtree(root, ignore_errors=True)


def _count_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def _write(outdir, stats, findings):
    with open(os.path.join(outdir, "findings.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"stats": stats}, ensure_ascii=False) + "\n")
        for x in findings:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    by_owner = {}
    for x in findings:
        by_owner.setdefault(x["owner"].split()[0], []).append(x)
    for owner, xs in sorted(by_owner.items()):
        L = ["# lpc argv fuzz findings for %s (seed %s, %s cases)" % (owner, stats["seed"], stats["cases"]), ""]
        for x in xs:
            if "repro_argv" not in x:
                continue
            L += ["## %s: %s%s" % (x["command"], x["kind"], " (known)" if x["known"] else ""), "",
                  "- detail: %s" % x["detail"].replace("\n", " | "),
                  "- repro: `lpc %s`%s" % (" ".join(_sh(a) for a in x["repro_argv"]),
                                           " env %s" % x["repro_env"] if x["repro_env"] else ""),
                  "- exit: %s" % x["repro_rc"], "- stderr: %s" % x["stderr_tail"].replace("\n", " | "), ""]
        with open(os.path.join(outdir, "FINDINGS-%s.md" % owner), "w", encoding="utf-8") as f:
            f.write("\n".join(L))


def _sh(a):
    import shlex
    return shlex.quote(a) if len(a) <= 60 else shlex.quote(a[:20]) + "...(%d chars)" % len(a)


def report(stats, new, known, outdir):
    print("\nlpc argv fuzz: %(cases)s cases, seed %(seed)s, max %(max_s)ss, exits %(exit_codes)s, netguard blocks "
          "%(netguard_blocks)s, servers stopped %(served)s, slow only under load %(slow_only_in_parallel)s" % stats)
    print("  new findings %d, known %d; repros in %s" % (len(new), len(known), outdir))
    for f in new + known:
        if "repro_argv" in f:
            print("  FINDING %s %s %s owner=%s rc=%s repro=%s env=%s :: %s" % (
                "known" if f["known"] else "NEW", f["command"], f["kind"], f["owner"], f["repro_rc"],
                json.dumps(f["repro_argv"], ensure_ascii=False)[:400], f["repro_env"], f["detail"][:200].replace("\n", " | ")))


def _run_fuzz(test, n):
    stats, new, known, outdir = fuzz(test, n, SEED)
    report(stats, new, known, outdir)
    test.assertEqual(stats["cases"], n)
    test.assertFalse(new, "new argv fuzz findings (repros in %s): %s" % (
        outdir, json.dumps([{k: f.get(k) for k in ("command", "kind", "owner", "detail", "repro_argv", "argv")} for f in new],
                           ensure_ascii=False)[:4000]))


# ------------------------------------------------------------------ tests
class GeneratorTest(unittest.TestCase):
    """The generator and the checker themselves (no subprocess)."""

    def test_seeded_and_covers_every_command(self):
        tmp = tempfile.mkdtemp(prefix="lpc-argv-fuzz-")
        try:
            a = [(c.argv, c.env) for c in Gen(7, tmp).cases(80)]
            b = [(c.argv, c.env) for c in Gen(7, tmp).cases(80)]
            self.assertEqual(a, b)
            self.assertNotEqual(a, [(c.argv, c.env) for c in Gen(8, tmp).cases(80)])
            cmds = {c.command for c in Gen(7, tmp).cases(len(command_table()))}
            self.assertEqual(cmds, set(COMMANDS) | {"", "agent-help"})
        finally:
            _rmtree_tmp(tmp)

    def test_paths_stay_inside_temp(self):
        tmp = tempfile.mkdtemp(prefix="lpc-argv-fuzz-")
        try:
            for c in Gen(3, tmp).cases(400):
                for a in c.argv:
                    # a real path: on Windows a drive or UNC share too (Python < 3.13 calls the ODD value "\\" absolute)
                    if os.path.isabs(a) and (os.name != "nt" or os.path.splitdrive(a)[0]):
                        self.assertTrue(a.startswith(tmp), a)
        finally:
            _rmtree_tmp(tmp)

    def test_mutations_present(self):
        tmp = tempfile.mkdtemp(prefix="lpc-argv-fuzz-")
        try:
            cs = Gen(11, tmp).cases(400)
            flat = [a for c in cs for a in c.argv]
            self.assertTrue(any(a.startswith("--zz-") for a in flat))
            self.assertTrue(any(" " in a for a in flat))
            self.assertTrue(any(len(a) >= 1000 for a in flat))
            self.assertTrue(any(c.keys for c in cs))
            self.assertTrue(any(sum(a in GLOBALS for a in c.argv) >= 3 for c in cs))
            self.assertTrue(any(ord(ch) > 127 for a in flat for ch in a))
            self.assertTrue(any(c.env.get("LPC_JSON") for c in cs))
        finally:
            _rmtree_tmp(tmp)

    def test_canaries_look_secret(self):
        """The echo check is fair only when lpc can tell the word is a key (out.looks_secret)."""
        r = random.Random(1)
        for kind in KEY_KINDS:
            for _ in range(5):
                _k, v = make_key(r, kind)
                self.assertTrue(out.looks_secret(v), kind)

    def test_options_parse(self):
        self.assertEqual(parse_options({"options": [{"flag": "-m, --model ID"}, {"flag": "--own / --credits"},
                                                    {"flag": "--provider vast|pool"}, {"flag": "-- COMMAND..."}]}),
                         [(("-m", "--model"), "ID", None), (("--own",), None, None), (("--credits",), None, None),
                          (("--provider",), "vast|pool", ["vast", "pool"])])
        self.assertEqual(parse_subcommands({"subcommands": {"own add": "", "ls": "", "X|y": ""}}), [["own", "add"], ["ls"]])

    def test_checker(self):
        c = Case(0, "doctor", ["doctor", "--json", "ghp_" + "a1" * 18], {}, [("ghp", "ghp_" + "a1" * 18)])
        ok = {"rc": 0, "stdout": '{"ok": true}\n', "stderr": "", "seconds": 0.3, "timed_out": False}
        self.assertEqual(check(c, ok), [])
        kinds = lambda r: sorted(k for k, _d in check(c, dict(ok, **r)))  # noqa: E731
        self.assertEqual(kinds({"stderr": "Traceback (most recent call last):\n  x\nValueError: y"}), ["traceback"])
        self.assertEqual(kinds({"rc": 77}), ["exit", "json"])
        self.assertEqual(kinds({"stdout": '{"ok": true}\n{"ok": true}\n'}), ["json"])
        self.assertEqual(kinds({"stdout": "hello"}), ["json"])
        self.assertEqual(kinds({"seconds": BUDGET + 1}), ["slow"])
        self.assertEqual(kinds({"stderr": "bad value a1a1a1a1a1a1a1"}), ["echo"])
        self.assertEqual(kinds({"rc": 2, "stdout": '{"ok": false}'}), [])
        self.assertEqual(kinds({"rc": 2}), ["json"])         # ok true with exit 2


class ArgvFuzz(unittest.TestCase):
    """The default run: LPC_FUZZ_N cases (default 60), seeded, against the real lpc."""

    @e2e.skip_unless_lpc()
    def test_fuzz(self):
        n = int(os.environ.get("LPC_FUZZ_N") or 60)
        _run_fuzz(self, n)

    @e2e.skip_unless_lpc()
    def test_harness_controls(self):
        """The harness sees a good run as good and catches the real thing: a usage error in --json is one object, exit 2."""
        tmp = tempfile.mkdtemp(prefix="lpc-argv-fuzz-")
        try:
            runner = Runner(tmp)
            c = Case(0, "version", ["version", "--json"], {}, [])
            res = runner.run_case(c)
            self.assertEqual(check(c, res), [], res)
            self.assertEqual(res["rc"], 0)
            k = "ghp_" + _rand(random.Random(5), 36)
            c = Case(1, "doctor", ["doctor", "--zz-fuzz=" + k, "--json"], {}, [("ghp", k)])
            res = runner.run_case(c)
            self.assertEqual(check(c, res), [], res)
            self.assertEqual(res["rc"], out.CODE["usage"])
        finally:
            _rmtree_tmp(tmp)


def _wide_selected():
    return os.environ.get("LPC_FUZZ_WIDE") == "1" or any("ArgvFuzzWide" in a for a in sys.argv)


@unittest.skipUnless(_wide_selected(), "the wide run: LPC_FUZZ_WIDE=1 or name ArgvFuzzWide on the command line")
class ArgvFuzzWide(unittest.TestCase):
    """The wide run (x86): LPC_FUZZ_N cases (default 2000)."""

    @e2e.skip_unless_lpc()
    def test_fuzz_wide(self):
        n = int(os.environ.get("LPC_FUZZ_N") or 2000)
        _run_fuzz(self, n)


class KnownFindings(unittest.TestCase):
    """One fixed minimal repro per KNOWN finding, expectedFailure until its owner fixes it (then drop the KNOWN entry)."""


def _known_test(kn):
    def t(self):
        tmp = tempfile.mkdtemp(prefix="lpc-argv-fuzz-")
        try:
            runner = Runner(tmp)
            r = random.Random(99)
            keys, argv = [], []
            for a in kn["argv"]:
                for kind in KEY_KINDS:
                    ph = "<KEY:%s>" % kind
                    if ph in a:
                        k = make_key(r, kind)[1]
                        keys.append((kind, k))
                        a = a.replace(ph, k)
                a = re.sub(r"\{long:(\d+)\}", lambda m: "y" * int(m.group(1)), a)
                argv.append(a.replace("{tmp}", tmp))
            cmd = kn["command"] if kn["command"] != "*" else next(a for a in argv if not a.startswith("-"))
            c = Case(0, cmd, argv, kn.get("env") or {}, keys)
            res = runner.run_case(c)
            self.assertNotIn(kn["kind"], [k for k, _d in check(c, res)], "owner %s: %s" % (kn["owner"], kn["note"]))
        finally:
            _rmtree_tmp(tmp)
    t.__doc__ = "owner %s: %s" % (kn["owner"], kn["note"])
    return unittest.expectedFailure(e2e.skip_unless_lpc()(t))


for _i, _kn in enumerate(KNOWN):
    setattr(KnownFindings, "test_%02d_%s_%s_%s" % (_i, _kn["owner"], re.sub(r"\W", "_", _kn["command"].replace("*", "any")),
                                                  _kn["kind"]), _known_test(_kn))


if __name__ == "__main__":
    unittest.main()
