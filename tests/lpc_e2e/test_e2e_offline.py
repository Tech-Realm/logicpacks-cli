"""Offline / API-down suite: every lpc command degrades plainly and fast when the LogicPacks API is not there.

Every command in lp.lpc.main.COMMANDS runs for real (python -m lp.lpc.main, a subprocess), in each of its forms (FORMS:
every subcommand the command documents in `lpc agent-help --json`, unless SKIP_SUBCOMMANDS says why not), with the
LogicPacks API base pointed at three kinds of "down":

  closed     a localhost port nothing listens on (connection refused at once)
  blackhole  a server that accepts the connection and never answers a byte
  503        a server that answers 503 to everything, with a JSON body carrying a marker (it must never be shown raw)

Each run gets a fresh LP_HOME and HOME, no provider keys, the file vault, a fake lpws (tests/fakes/fake_lpws.py) so
`lpc code` / `lpc hub` can start locally, and http(s)_proxy pointed at the same dead server so nothing leaks to the internet
(GitHub, Cloudflare, a provider). Nothing is rented, published or spent.

Variants: human / --json, each signed out ("human", "json") and signed in with a made-up LogicPacks key in the env ("key",
"key-json"). Commands that talk to the API also run the realistic second run ("key-warm", "key-warm-json"): `lpc whoami`
first in the same LP_HOME (so the cached "API down" state in run/api.json is there), then the command under test.

Checked per form, per "down" kind and per variant:
  * it finishes inside the budget (BUDGET below; the actual time goes into the table);
  * no Python traceback, and the 503 body never shows up raw;
  * the exit code is one the command documents (`lpc agent-help --json`, from lp/lpc/spec.py and SPEC dicts);
  * commands that need the API (login, init, doctor; whoami and gen when signed in) say plainly that it is not answering;
  * local-only commands (code, hub, stop, doctor, version, and agent-help/logout/spaces/note) still succeed (exit 0);
  * no unknown value shown as a bare "?" ("@?", "Credits: AI ?");
  * --json: stdout is one JSON object; an error is {"ok": false, "error": {code, message}, "exit_code": N} matching the exit;
  * the LogicPacks key is never printed.

A markdown table (form x down-kind x variant: exit code, seconds, verdict) is written to the pytest tmp dir
(offline-degrade.md) and printed at the end.

Point it at another checkout read-only with LPC_E2E_ROOT=/path/to/checkout (its lp/ is imported from there). Results that
are gaps today are listed in KNOWN_GAPS, each entry naming one owner-tagged bug (tests/lpc_e2e/offline_gaps.py BUGS: owner
milestone, files, repro test) and the problem kinds it expects. A cell may match several entries (several bugs); together
they cover only their kinds: anything else in the same cell (and always a traceback, a raw 503 body, a printed key or a
broken --json shape, unless an entry names that HARD kind in "hard") still fails. Strict per entry: when the owner fixes a
bug, its entries turn red ("stale") until they go. Budgets scale with LPC_SLACK. Triage write-up: OFFLINE-GAPS.md here.

Run: python -m pytest -rx tests/lpc_e2e/test_e2e_offline.py   (one test per cell, table printed)
  or python -m unittest tests.lpc_e2e.test_e2e_offline       (CI's unittest discover: one test over the table, no pytest needed)
"""
import fnmatch
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tempfile
import unittest

try:
    from . import run as R
    from .offline_gaps import BUGS, label as bug_label
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import run as R
    from offline_gaps import BUGS, label as bug_label

try:
    import pytest
except ImportError:          # CI runs `python -m unittest discover -s tests`: TestOfflineDegrade below covers it there
    pytest = None


class _QuickServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without HTTPServer.server_bind's socket.getfqdn() reverse lookup, which took 15-35 s on the
    macOS CI runners (a fake that never got to print its ready line)."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TARGET = os.path.abspath(os.environ.get("LPC_E2E_ROOT") or REPO)
SLACK = float(os.environ.get("LPC_SLACK") or os.environ.get("LP_TUI_SLACK") or 1)
IS_WIN = sys.platform.startswith("win")

MODES = ("closed", "blackhole", "503")
BUDGET = {"closed": 5.0 * SLACK, "blackhole": 8.0 * SLACK, "503": 5.0 * SLACK}
HARD_KILL = 30.0                    # a run past this is killed and reported as a hang
TIMING_TRIES = 3                    # a cell that is only "slow" beyond its known gaps runs again alone: the fastest run counts
RAW_MARKER = "LPC_E2E_RAW_503_BODY"   # in the 503 server's JSON body: must never reach the user's screen
FAKE_KEY = "lpk_" + "offlinetest" + "0123456789abcdef"   # made up: no account has it; must never be echoed back

# Each command's forms: the most API-touching, non-interactive, nothing-paid way to run each subcommand.
# A form is an argv list, or {"argv": [...], "env": {NAME: value or None (= unset)}, "pre": [argv, ...]} where "pre"
# runs first in the same LP_HOME (untimed, unchecked) to set up what the form needs.
_NOTE = ["note", "new", "offline-test", "--body", "written with the API down"]
FORMS = {
    "code": {"": ["code", "{dir}"]},
    "hub": {"": ["hub", "{dir}"]},
    "creative": {"": ["creative", "{dir}"]},
    # no --yes anywhere: nothing is rented (and there is no key or credit to rent with anyway); Vast and the pool are at the
    # dead server through the proxy. connect reads the key from stdin (empty here): it must refuse, never store anything
    "gpu": {"": ["gpu", "RTX4090"], "ls": ["gpu", "ls"], "stop": ["gpu", "stop", "--all"],
            "ssh": ["gpu", "ssh", "gpu-nosuchid"], "sync": ["gpu", "sync", "gpu-nosuchid"], "prices": ["gpu", "prices", "RTX4090"],
            "connect": ["gpu", "connect", "vast"]},
    "deploy": {"": ["deploy", "{dir}"]},        # the project has an index.html: a static site to deploy
    "push": {"": ["push", "{dir}"]},
    "share": {"": ["share", "{dir}"]},
    # cloudflare runs with nothing on PATH (no Node.js): where Node.js is installed, the wrangler sign-in waits up to 600 s
    # for npx to download wrangler through the dead proxy and leaves the npm process running after lpc is killed
    # (lp/cflogin.py starts it in its own session), so that path cannot run here without leaking processes
    "connect": {"github": ["connect", "github"], "ls": ["connect", "ls"],
                "cloudflare": {"argv": ["connect", "cloudflare"], "env": {"PATH": os.devnull}},
                "rm": ["connect", "rm", "github"],
                "vast": ["connect", "vast"]},          # the key from stdin (empty here): it must refuse, never store anything
    # own provider keys live in the local vault: ls/providers need no API; add reads an empty stdin and must refuse
    "keys": {"ls": ["keys", "ls"], "providers": ["keys", "providers"],
             "add": ["keys", "add", "openai"], "rm": ["keys", "rm", "openai"]},
    # M19 approvals are local files only: no API, no network (approve/token refuse without a terminal)
    "approve": {"": ["approve", "AAAA-BBBB"]},
    "approvals": {"": ["approvals", "ls"], "pending": ["approvals", "pending"], "ls": ["approvals", "ls"],
                  "token": ["approvals", "token", "--scope", "mail.attach", "--folder", "{dir}"],
                  "revoke": ["approvals", "revoke", "nosuch"], "end": ["approvals", "end", "nosuch"], "log": ["approvals", "log"]},
    "gen": {"image": ["gen", "image", "a red cube on a table"],
            "video": ["gen", "video", "a red cube turning", "--no-wait"],
            "models": ["gen", "image", "--models"]},
    "doctor": {"": ["doctor"]},
    "update": {"": ["update"]},
    "stop": {"": ["stop", "--all"]},
    "version": {"": ["version"]},
    "login": {"": ["login"]},
    "logout": {"": ["logout"]},
    "whoami": {"": ["whoami"]},
    "credits": {"": ["credits"]},
    "init": {"": ["init", "{dir}"]},
    "spaces": {"ls": ["spaces", "ls"], "search": ["spaces", "search", "hello"], "open": ["spaces", "open"],
               "new": ["spaces", "new", "offline-space"], "stop": {"argv": ["spaces", "stop"], "pre": [["spaces", "open"]]},
               "claim": ["spaces", "claim"], "import-check": ["spaces", "import-check", "{dir}"],
               "import": ["spaces", "import", "--from", "cherry", "--source", "{dir}", "--dry-run"]},
    "note": {"ls": ["note", "ls"], "search": ["note", "search", "hello"], "new": _NOTE,
             "read": {"argv": ["note", "read", "offline-test"], "pre": [_NOTE]},
             "edit": {"argv": ["note", "edit", "offline-test", "--append", "more"], "pre": [_NOTE]},
             "comment": {"argv": ["note", "comment", "offline-test", "looks fine"], "pre": [_NOTE]}},
    "agent-help": {"": ["agent-help"]},
    "tool": {"list": ["tool", "--list"],
             "request": {"argv": ["tool"], "env": {"LPC_TOOL_REQ": json.dumps({"name": "cf_zones_list", "args": {}})}}},
    # mail needs the lpmail binary: no LPC_BIN_DIR, so it goes for the real binaries manifest (at the dead server)
    "mail": {sub: {"argv": ["mail", sub] + extra, "env": {"LPC_BIN_DIR": None}}
             for sub, extra in (("accounts", []), ("ls", []), ("presets", []))},
}
SKIP_SUBCOMMANDS = {
    ("spaces", "serve"): "a foreground server (spaces open starts the same one in the background, and is tested)",
}
for _sub in ("add", "remove", "read", "save", "summarise", "send", "draft", "folders", "search", "drafts", "tools",
             "pick", "picks"):
    SKIP_SUBCOMMANDS[("mail", _sub)] = ("every mail subcommand first needs the lpmail binary (and an IMAP account, not the "
                                        "LogicPacks API): accounts and ls cover that path; more forms add only run time")

LOCAL_ONLY = ("code", "hub", "stop", "doctor", "version")         # the spec's list: must succeed with the API down
LOCAL_TOO = ("agent-help", "logout", "spaces", "note")             # also need no API: must succeed as well
NEEDS_API = ("login", "init", "doctor")                            # must say plainly the API is not answering
NEEDS_API_SIGNED = ("whoami", "gen", "credits")                               # ... and these too once a LogicPacks key is here
API_FORMS = ("spaces:claim",)      # a form of a local command that is an API call: not local; signed in, it says the API is down
WARM = ("login", "whoami", "init", "doctor", "gen", "gpu", "share", "spaces", "note")   # also run the cached second run
NEEDS_NATIVE = ("code", "hub", "creative", "stop")                 # need lpws (the fake one, tests/fakes/fake_lpws.py)
LAST = ("stop",)                                                   # runs after the rest (stops what code/hub started)

OFFLINE_RE = re.compile(r"not answering|offline|unreachable|not reachable|could not reach|cannot reach|can't reach|"
                        r"did not answer|no answer|is down|not available right now|api[_ ]unavailable", re.I)
RAW_JSON_RE = re.compile(r'^\s*\{\s*"(error|detail|message)"', re.M)
# library error text that is not a sentence for a person: urllib/socket reprs, HTTP status lines
RAW_ERR_RE = re.compile(r"<urlopen error|\[Errno -?\d+\]|HTTP Error \d{3}|ConnectionRefusedError|socket\.timeout|"
                        r"URLError\(|RemoteDisconnected|http\.client\.")
# an unknown value shown as a bare "?": "@?", "Credits: AI ?", "plan: ?"
PLACEHOLDER_RE = re.compile(r"@\?(?![\w?])|(?:^|[\s:=(])\?(?=[\s,;)]|$)", re.M)

# Problem kinds. A KNOWN_GAPS entry names the kinds it expects; HARD kinds always fail, gap or not.
HARD = frozenset(("traceback", "raw-503", "raw-json", "key-printed", "json-shape"))

# KNOWN_GAPS: [(form pattern, mode pattern, variant pattern, bug id, kinds[, options])]. fnmatch patterns: a form is "cmd" or
# "cmd:sub" ("gen:*", "gen:[iv]*" ...); variants: human, json, key, key-json, key-warm, key-warm-json. The bug id is a key of
# offline_gaps.BUGS (owner, files, repro test). options: {"strict": False} where the gap depends on the machine (a tool
# installed or not); {"hard": (kinds,)} to let this entry cover named HARD kinds (only for a bug whose repro pins it down).
# Every entry is strict by default: a cell it matches must still show at least one of its kinds.
_KEY1 = ("key", "key-json")                          # signed in, first run (no API probe cached)
_WARM = ("key-warm", "key-warm-json")                # signed in, second run (the 'down' state cached by `lpc whoami`)
KNOWN_GAPS = (
    [("whoami", "*", v, "OFF-06", ("placeholder",)) for v in ("key", "key-warm")]
    + [("login", "*", "key*", "OFF-07", ("no-offline-sentence", "placeholder"))]
    + [("init", "*", "key*", "OFF-08", ("no-offline-sentence",))]
)

def _forms(cmd):
    """[(form id, spec dict)] of a command: "cmd" for a single form, "cmd:sub" for each subcommand form."""
    out = []
    for sub, f in FORMS.get(cmd, {"": [cmd]}).items():
        f = f if isinstance(f, dict) else {"argv": f}
        out.append((cmd + (":" + sub if sub else ""), f))
    return out


def _base(form):
    return form.split(":", 1)[0]


def _variants():
    """human / --json, each signed out (no key at all) and signed in ("key": a made-up LogicPacks key in the env)."""
    return ("human", "json", "key", "key-json") if _has("lp/lpc/out.py") else ("human", "key")


def _form_variants(cmd):
    v = _variants()
    if cmd in WARM:
        v += tuple(x.replace("key", "key-warm") for x in v if x.startswith("key"))
    return v


def cells(commands):
    """Every (form, mode, variant) the matrix runs for these commands (the pytest parametrization uses the same list)."""
    return [(f, mo, v) for c in commands
            for f, _spec in _forms(c) for mo in MODES for v in _form_variants(c)]


API_WORD_RE = re.compile(r"LogicPacks|\bAPI\b")


def _says_api_offline(text):
    """_says_offline about the LogicPacks API itself: a download host (the binaries manifest, GitHub for cloudflared) that
    cannot be reached is exit 12 network (or 9 when a binary is missing), not 4 api_unavailable."""
    if not _says_offline(text):
        return False
    for line in text.splitlines():
        if OFFLINE_RE.search(line) and API_WORD_RE.search(line):
            return True
        line = line.strip()
        if line.startswith("{"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            e = d.get("error") if isinstance(d, dict) else None
            if isinstance(d, dict) and (d.get("api") is False or (isinstance(e, dict) and e.get("code") == "api_unavailable")):
                return True
    return False


def _says_offline(text):
    """A plain sentence saying the API is not answering; in --json, an api_unavailable error or "api": false counts too."""
    if OFFLINE_RE.search(text):
        return True
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            e = d.get("error") if isinstance(d, dict) else None
            if isinstance(d, dict) and (d.get("api") is False or (isinstance(e, dict) and e.get("code") == "api_unavailable")):
                return True
    return False


def _gap(form, mode, variant):
    """Every KNOWN_GAPS entry matching this cell, as [(bug id, kinds, options)] (empty: no known gap)."""
    out = []
    for e in KNOWN_GAPS:
        fp, mp, vp, bug, kinds = e[:5]
        if fnmatch.fnmatchcase(form, fp) and fnmatch.fnmatchcase(mode, mp) and fnmatch.fnmatchcase(variant, vp):
            out.append((bug, tuple(kinds), dict(e[5]) if len(e) > 5 else {}))
    return out


def _gap_text(gaps):
    return "; ".join(bug_label(b) for b in dict.fromkeys(g[0] for g in gaps))


# ------------------------------------------------------------------ the three kinds of "down"
def _closed_port():
    return R.closed_port()


class _Closed:
    """A 127.0.0.1 port that refuses connections for as long as this object lives: bound, never listening. A port that
    was only bound and released (R.closed_port) can be taken by a server one of the tested commands starts (hub, Spaces)
    while the matrix runs, and then the "closed" API answers (seen once on a CI runner)."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]

    def close(self):
        self.sock.close()


class _Blackhole:
    """Accepts every connection and never sends a byte (holds them open until close())."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(256)
        self.port = self.sock.getsockname()[1]
        self.held, self.stopped = [], False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stopped:
            try:
                c, _a = self.sock.accept()
            except OSError:
                return
            self.held.append(c)

    def close(self):
        self.stopped = True
        for c in self.held:
            try:
                c.close()
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


class _Down503:
    """503 + a JSON error body (with RAW_MARKER) for every method and path; proxies get it too (CONNECT included)."""

    def __init__(self):
        body = json.dumps({"error": {"code": "maintenance", "message": RAW_MARKER}, "detail": RAW_MARKER}).encode()
        self.hits = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _do(self):
                outer.hits.append((self.command, self.path))
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Retry-After", "3600")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_CONNECT = _do

        self.srv = _QuickServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


# ------------------------------------------------------------------ running lpc
def _fake_lpws_dir(tmp):
    """LPC_BIN_DIR with an lpws that is tests/fakes/fake_lpws.py (lpws.exe through pip's launcher on Windows)."""
    d = os.path.join(tmp, "bin")
    R.make_fake_lpws(d)
    return d


_SECRETISH = re.compile(r"(_API_KEY|_API_TOKEN|_TOKEN|_SECRET|_KEY)$")


def _base_env(tmp, base, bindir, name):
    env = {k: v for k, v in os.environ.items()
           if not _SECRETISH.search(k) and not k.startswith(("LPC_", "LP_", "LOGICPACKS_", "M70_", "LPMAIL_"))
           and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    home = os.path.join(tmp, "home-" + name)
    os.makedirs(home, exist_ok=True)
    env.update({
        "HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
        "APPDATA": os.path.join(home, "AppData", "Roaming"), "LOCALAPPDATA": os.path.join(home, "AppData", "Local"),
        "LP_HOME": os.path.join(home, ".logicpacks"), "LP_MASTER_BACKEND": "file",
        "PYTHONPATH": TARGET, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
        # the LogicPacks API, its access API, its AI gateway, the binary manifest: all at the dead server
        "LPC_API_BASE": base, "LP_REGISTRY": base, "LP_ACCESS_API": base, "LP_AI_URL": base + "/ai/v1",
        "LPC_MANIFEST_URL": base + "/lpc/manifest.json", "LP_GATEWAY": base,
        # anything else that goes out (GitHub, Cloudflare, providers, downloads) hits the same dead server
        "http_proxy": base, "https_proxy": base, "HTTP_PROXY": base, "HTTPS_PROXY": base, "ALL_PROXY": base,
        "all_proxy": base, "no_proxy": "127.0.0.1,localhost,::1", "NO_PROXY": "127.0.0.1,localhost,::1",
        "LPC_BIN_DIR": bindir, "LPC_NO_BROWSER": "1", "LP_NO_BROWSER": "1", "LPC_NO_INPUT": "1", "BROWSER": "true",
        "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "WRANGLER_SEND_METRICS": "false",
        "NO_COLOR": "1", "CI": "1",
    })
    if os.environ.get("LPC_NETGUARD_SITE"):         # tests/conftest.py's socket guard reaches these children too
        env["PYTHONPATH"] = os.pathsep.join([os.environ["LPC_NETGUARD_SITE"], TARGET])
    return env


def _has(rel):
    return os.path.exists(os.path.join(TARGET, *rel.split("/")))


def _target_py(code, env):
    r = subprocess.run([sys.executable, "-c", code], cwd=TARGET, env=env, capture_output=True, timeout=60)
    if r.returncode:
        raise AssertionError("cannot import lpc from %s: %s" % (TARGET, r.stderr.decode(errors="replace")[-2000:]))
    return json.loads(r.stdout)


def _kill_tree(p):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(p.pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        p.kill()
    except OSError:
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
            so, se = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:     # a grandchild still holds the pipes: give up on its output
            so, se = b"", b""
    return {"rc": None if hung else p.returncode, "s": time.perf_counter() - t0, "hung": hung,
            "out": so.decode(errors="replace"), "err": se.decode(errors="replace")}


def _last_line(text):
    lines = [x for x in text.strip().splitlines() if x.strip()]
    return lines[-1][:200] if lines else "(no output)"


class Matrix:
    def __init__(self, tmp):
        self.tmp = tmp
        self.results = {}          # (form, mode, variant) -> run dict
        self.homes = set()         # names of the HOME folders made (tmp/home-<name>)
        self.after_stop = []       # server registry files left right after the tested `lpc stop --all`
        self.bindir = _fake_lpws_dir(tmp)
        probe_env = _base_env(tmp, "http://127.0.0.1:%d" % _closed_port(), self.bindir, "probe")
        self.commands = list(_target_py("import json; from lp.lpc.main import COMMANDS; print(json.dumps(list(COMMANDS)))",
                                        probe_env))
        self.agentux = _has("lp/lpc/out.py")          # global --json/--no-input/--no-open + documented exit codes
        if self.agentux:
            self.exit_table = _target_py("import json; from lp.lpc import out; print(json.dumps({k: v[0] for k, v in out.EXIT.items()}))",
                                         probe_env)
        else:     # an older checkout: the table this branch documents
            sys.path.insert(0, REPO)
            from lp.lpc import out as _o
            self.exit_table = {k: v[0] for k, v in _o.EXIT.items()}
        self.documented, self.subcommands = {}, {}
        if "agent-help" in self.commands:
            r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "agent-help", "--json"], cwd=TARGET, env=probe_env,
                               capture_output=True, timeout=60)
            d = json.loads(r.stdout.decode().strip().splitlines()[-1])
            for name, spec in (d.get("commands") or {}).items():
                codes = {self.exit_table[e] for e in spec.get("exits") or () if e in self.exit_table}
                codes.add(self.exit_table.get("interrupted", 130))       # Ctrl-C is documented for every command
                self.documented[name] = sorted(codes)
                self.subcommands[name] = sorted(spec.get("subcommands") or {})
        self.cells = cells(self.commands)
        self.specs = {f: s for c in self.commands for f, s in _forms(c)}

    def argv(self, form, mode, variant, argv=None, attempt=0):
        d = os.path.join(self.tmp, "proj", "%s-%s-%s%s" % (form.replace(":", "-"), mode, variant, "-r%d" % attempt if attempt else ""))
        if not os.path.isdir(d):
            os.makedirs(d)
            with open(os.path.join(d, "README.md"), "w") as f:
                f.write("# offline test project\n")
            with open(os.path.join(d, "index.html"), "w") as f:
                f.write("<!doctype html><title>offline test</title><p>hello</p>\n")
        a = [x.format(dir=d) for x in (argv or self.specs[form]["argv"])]
        if self.agentux:
            a += ["--no-open", "--no-input"] + (["--json"] if variant.endswith("json") else [])
        return a, d

    def env(self, base, mode, form, variant, attempt=0):
        """Each run its own HOME + LP_HOME (lp/util.py's fixed config.json.tmp races between parallel lpc processes);
        `stop` shares `code`'s, so it stops a real server. Signed-in variants carry the made-up key. A timing retry
        (attempt > 0) gets a fresh HOME of its own, so it starts from the same state as the first run."""
        name = "%s-%s-%s%s" % (mode, "code" if form == "stop" else form.replace(":", "-"), variant, "-r%d" % attempt if attempt else "")
        self.homes.add(name)
        e = _base_env(self.tmp, base, self.bindir, name)
        if variant.startswith("key"):
            e["LOGICPACKS_API_KEY"] = FAKE_KEY
        for k, v in (self.specs[form].get("env") or {}).items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def _job(self, base, form, mode, variant, attempt=0):
        e = self.env(base, mode, form, variant, attempt)
        pre = list(self.specs[form].get("pre") or [])
        if "-warm" in variant:
            pre.insert(0, ["whoami"])          # the second run: lpc has already found the API down in this LP_HOME
        notes, setup_hung = [], False
        for p in pre:
            a, d = self.argv(form, mode, variant, p, attempt)
            pr = _run([x for x in a if x != "--json"], e, d)
            setup_hung = setup_hung or pr.get("hung")
            if pr.get("rc") not in (0,) and p != ["whoami"]:     # a failed setup step explains a later "not found"
                notes.append("[setup `lpc %s` exit %s in %.1fs: %s]" % (" ".join(p), pr.get("rc"), pr.get("s") or 0,
                                                                     (pr.get("err") or pr.get("out") or "").strip()[-300:]))
        a, d = self.argv(form, mode, variant, attempt=attempt)
        r = _run(a, e, d)
        if notes and r.get("rc") != 0:
            r = dict(r, err=(r.get("err") or "") + "\n" + "\n".join(notes))
        if setup_hung:
            r = dict(r, setup_hung=True)
        return r

    def run_mode(self, mode, base, only=None):
        mine = [k for k in self.cells if k[1] == mode and (only is None or k in only)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = {k: pool.submit(self._job, base, *k) for k in mine if _base(k[0]) not in LAST}
            for k, f in futs.items():
                self.results[k] = f.result()
        # best of 3 for a cell whose only problem beyond its known gaps is "slow": 12 lpc processes at once on a small box
        # (the 8.9 s `note edit [blackhole, key-warm]` that is 0.2 s alone) is load, not the command. The retry runs alone,
        # in a fresh HOME, while this mode's server still runs; a command that is slow by itself stays slow and still fails.
        for k in futs:
            first = self.results[k]
            for attempt in range(1, TIMING_TRIES):
                if not self._only_slow(k):
                    break
                sys.stderr.write("\nRETRIED offline cell lpc %s [%s, %s]: first run %.2fs%s (%s), try %d alone\n" % (
                    k[0].replace(":", " "), k[1], k[2], first["s"], " hung" if first.get("hung") else "",
                    ", ".join(sorted({p[0] for p in self.problems(*k)})) + (", setup hung" if first.get("setup_hung") else ""),
                    attempt + 1))
                r = self._job(base, *k, attempt=attempt)
                tries = self.results[k].get("tries", 1) + 1
                if r["s"] < self.results[k]["s"]:
                    self.results[k] = r
                self.results[k]["tries"] = tries
        for k in mine:
            if _base(k[0]) in LAST:
                self.results[k] = self._job(base, *k)
        # what the tested `lpc stop --all` left of `lpc code`'s servers (checked before the cleanup stops below)
        self.after_stop += left_running(self, ["%s-code-%s" % (mode, v) for v in _form_variants("code")])

    def _only_slow(self, k):
        covered = set()
        for _bug, kinds, opt in _gap(*k):
            covered |= (set(kinds) - HARD) | (set(kinds) & set(opt.get("hard") or ()))
        beyond = [p[0] for p in self.problems(*k) if p[0] not in covered]
        # also a hang, or a setup step that hung (the note a later form needs was never made): on the hosted Windows
        # runners 12 parallel lpc runs once took `lpc note new` past the 30 s kill (2-5 s in the same run's other cells).
        # The retry runs alone in a fresh HOME; a command that hangs by itself hangs again and still fails.
        return bool(beyond) and (set(beyond) <= {"slow", "hung"} or bool(self.results[k].get("setup_hung")))

    # -------------------------------------------------------------- verdicts
    def problems(self, form, mode, variant):
        """[(kind, text)]: every way this run fails the offline rules."""
        cmd = _base(form)
        r = self.results[(form, mode, variant)]
        text = r["out"] + "\n" + r["err"]
        for t in sorted({self.tmp, os.path.realpath(self.tmp)}, key=len, reverse=True):
            text = text.replace(t, "<tmp>")       # paths are not words: the tmp folder must not satisfy a check
        bad = []
        if r["hung"]:
            return [("hung", "hung (killed after %ds)" % HARD_KILL)]
        if r["s"] > BUDGET[mode]:
            bad.append(("slow", "slow: %.1fs > %.1fs budget" % (r["s"], BUDGET[mode])))
        if "Traceback (most recent call last)" in text:
            bad.append(("traceback", "traceback: " + text.strip().splitlines()[-1][:160]))
        if RAW_MARKER in text:
            bad.append(("raw-503", "raw 503 body shown"))
        if not variant.endswith("json") and RAW_JSON_RE.search(text) and cmd != "tool":   # tool answers JSON always
            bad.append(("raw-json", "raw JSON error in human output"))
        doc = self.documented.get(cmd)
        if doc and r["rc"] not in doc:
            bad.append(("exit-undocumented", "exit %s not documented (documented: %s)" % (r["rc"], doc)))
        elif not doc and r["rc"] not in set(self.exit_table.values()):
            bad.append(("exit-undocumented", "exit %s is not in the exit table" % r["rc"]))
        local = cmd in LOCAL_ONLY + LOCAL_TOO and form not in API_FORMS
        if local and r["rc"] != 0:
            bad.append(("local-failed", "local command failed (exit %s): %s" % (r["rc"], _last_line(text))))
        if (cmd in NEEDS_API or ((cmd in NEEDS_API_SIGNED or form in API_FORMS) and variant.startswith("key"))) and not _says_offline(text):
            bad.append(("no-offline-sentence", "no plain 'not answering' sentence: %s" % _last_line(text)))
        m = RAW_ERR_RE.search(text)
        if m:
            bad.append(("raw-error", "raw library error shown (%r), not a plain sentence" % m.group(0)))
        if cmd != "agent-help":
            m = PLACEHOLDER_RE.search(r["out"] + "\n" + r["err"])
            if m:
                lines = [x.strip()[:80] for x in text.splitlines() if PLACEHOLDER_RE.search(x)][:3]
                bad.append(("placeholder", "unknown value shown as '?': %s" % (" / ".join(map(repr, lines)) or m.group(0))))
        if (variant.startswith("key") and r["rc"] not in (0, None) and _says_api_offline(text)
                and r["rc"] != self.exit_table.get("api_unavailable", 4)):
            bad.append(("exit-not-api-unavailable", "signed in, says the API is down, but exits %s (%s), not %s api_unavailable"
                        % (r["rc"], {v: k for k, v in self.exit_table.items()}.get(r["rc"], "?"),
                           self.exit_table.get("api_unavailable", 4))))
        if r["rc"] not in (0, None) and not local:
            # a failure must be plain words, never an empty screen
            if not text.strip():
                bad.append(("silent-failure", "failed (exit %s) with no message" % r["rc"]))
        if variant.endswith("json"):
            bad += [("json-shape", x) for x in self._json_problems(cmd, r)]
        if FAKE_KEY in r["out"] + r["err"] or FAKE_KEY[8:] in r["out"] + r["err"]:
            bad.append(("key-printed", "the LogicPacks key was printed"))
        return bad

    def _json_problems(self, cmd, r):
        lines = [x for x in r["out"].strip().splitlines() if x.strip()]
        if len(lines) != 1:
            return ["--json: stdout is %d lines, not one JSON object" % len(lines)]
        try:
            d = json.loads(lines[0])
        except ValueError:
            return ["--json: stdout is not JSON: %s" % lines[0][:120]]
        if not isinstance(d, dict) or "ok" not in d:
            return ["--json: no \"ok\" field"]
        if r["rc"] == 0 and d["ok"] is not True:
            return ["--json: exit 0 but ok=%r" % d["ok"]]
        if r["rc"] != 0:
            e = d.get("error") or {}
            if d["ok"] is not False or not isinstance(e, dict) or not e.get("code") or not e.get("message"):
                return ["--json: failure without {ok:false, error:{code,message}}"]
            if self.exit_table.get(e["code"]) != r["rc"] or d.get("exit_code", r["rc"]) != r["rc"]:
                return ["--json: error.code %s / exit_code %s do not match exit %s" % (e["code"], d.get("exit_code"), r["rc"])]
            if RAW_MARKER in e["message"]:
                return ["--json: raw 503 body in error.message"]
        return []

    def table(self):
        name = {v: k for k, v in self.exit_table.items()}
        md = []
        fails = []
        for c in self.commands:
            vs = _form_variants(c)
            md += ["", "### %s (documented exits %s)" % (c, ",".join(str(x) for x in self.documented.get(c, [])) or "?"), "",
                   "| form | " + " | ".join("%s (%s)" % (m, v) for m in MODES for v in vs) + " |",
                   "|" + "---|" * (1 + len(MODES) * len(vs))]
            for f, _s in _forms(c):
                cells_ = []
                for m in MODES:
                    for v in vs:
                        r = self.results.get((f, m, v))
                        if r is None:
                            cells_.append("-")
                            continue
                        verd, _msg = verdict(self, f, m, v)
                        rc = "hang" if r["hung"] else "%s %s" % (r["rc"], name.get(r["rc"], "?"))
                        cells_.append("%s, %.2fs%s, %s" % (rc, r["s"], " (best of %d)" % r["tries"] if r.get("tries") else "",
                                                           verd.upper() if verd != "ok" else "ok"))
                        p = self.problems(f, m, v)
                        if p:
                            g = _gap(f, m, v)
                            fails.append("- `lpc %s` [%s, %s]%s: %s" % (f.replace(":", " "), m, v,
                                         " (known gap: %s)" % _gap_text(g) if g else "", "; ".join(x[1] for x in p)))
                md.append("| %s | %s |" % (f, " | ".join(cells_)))
        slowest = max(self.results.items(), key=lambda kv: kv[1]["s"])
        head = ["# lpc offline / API-down degrade", "",
                "checkout: `%s`, python %d.%d, budgets: closed %.0fs, blackhole %.0fs, 503 %.0fs; %d runs; slowest: `lpc %s` [%s, %s] %.2fs"
                % (TARGET, sys.version_info[0], sys.version_info[1], BUDGET["closed"], BUDGET["blackhole"], BUDGET["503"],
                   len(self.results), slowest[0][0], slowest[0][1], slowest[0][2], slowest[1]["s"])]
        if not self.agentux:
            head += ["", "(this checkout predates lp/lpc/out.py: exit names are from this branch's table and may mean something else there)"]
        return "\n".join(head + md + ["", "## Problems", ""] + (fails or ["none"])) + "\n"


def build_matrix(tmp, only=None):
    """Run every command against the three kinds of down; returns the Matrix (servers closed, everything stopped).
    only: a set of (form, mode, variant) cells to run instead of all of them (the 200x deflake loop's suspects)."""
    m = Matrix(tmp)
    servers = []
    try:
        for mode in MODES:
            if only is not None and not any(k[1] == mode for k in only):
                continue
            s = _Closed() if mode == "closed" else _Blackhole() if mode == "blackhole" else _Down503()
            servers.append(s)
            base = "http://127.0.0.1:%d" % s.port
            m.run_mode(mode, base, only)
    finally:
        for s in servers:
            s.close()
        cleanup = [["stop", "--all"]] + ([["spaces", "stop"]] if "spaces" in m.commands else [])
        with ThreadPoolExecutor(max_workers=12) as pool:   # whatever is left (hub's servers, the Spaces page): nothing keeps running
            list(pool.map(lambda h: [_run(a, _base_env(tmp, "http://127.0.0.1:1", m.bindir, h), tmp) for a in cleanup],
                          sorted(m.homes)))
        _sweep_spaces(m)
        for _round in range(3):    # a server that registered after the stop above (a busy runner): stop it again, alone
            left = sorted({os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(f))))[len("home-"):]
                           for f in left_running(m)})
            if not left:
                break
            time.sleep(2)
            for h in left:
                for a in cleanup:
                    _run(a, _base_env(tmp, "http://127.0.0.1:1", m.bindir, h), tmp)
    return m


def _sweep_spaces(m):
    """A Spaces server whose `lpc spaces open` returned before it wrote run/spaces-api.json (a busy machine) is missed by
    the `lpc spaces stop` above: stop it by the pid in that file, only in this matrix's own temp homes."""
    if IS_WIN:
        return
    import signal
    for home in sorted(m.homes):
        f = os.path.join(m.tmp, "home-" + home, ".logicpacks", "run", "spaces-api.json")
        try:
            with open(f) as fh:
                pid = int(json.load(fh).get("pid") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if pid <= 0:
            continue
        try:                                   # only that server: its command line names this very state file
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if "cmd_spaces" in cmd and (f in cmd or os.path.realpath(f) in cmd):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass


def write_table(m):
    md = m.table()
    path = os.path.join(m.tmp, "offline-degrade.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(m.tmp, "offline-degrade-runs.json"), "w", encoding="utf-8") as f:   # every run's output
        json.dump([dict(r, form=k[0], mode=k[1], variant=k[2]) for k, r in sorted(m.results.items())], f, indent=1)
    return md, path


def left_running(m, homes=None):
    left = []
    for home in sorted(m.homes if homes is None else homes):
        reg = os.path.join(m.tmp, "home-" + home, ".logicpacks", "run")
        left += [os.path.join(reg, f) for f in (os.listdir(reg) if os.path.isdir(reg) else [])
                 if f.endswith(".json") and f != "api.json"]
    return left


def verdict(m, form, mode, variant):
    """("ok"|"gap"|"stale_gap"|"fail", message). The matching KNOWN_GAPS entries together cover only the problem kinds they
    list (HARD kinds only where an entry names them in "hard"); anything else fails. An entry whose kinds no longer show up
    in the cell is stale (its bug is fixed here): remove it."""
    problems = m.problems(form, mode, variant)
    gaps = _gap(form, mode, variant)
    covered = set()
    for _bug, kinds, opt in gaps:
        covered |= (set(kinds) - HARD) | (set(kinds) & set(opt.get("hard") or ()))
    beyond = [p for p in problems if p[0] not in covered]
    r = m.results[(form, mode, variant)]
    if beyond:
        return "fail", "lpc %s [%s, %s] exit %s in %.2fs: %s%s\n--- stdout\n%s\n--- stderr\n%s" % (
            form.replace(":", " "), mode, variant, r["rc"], r["s"], "; ".join(p[1] for p in beyond),
            " (beyond its known gap: %s)" % _gap_text(gaps) if gaps else "", r["out"][-1500:], r["err"][-1500:])
    seen = {p[0] for p in problems}
    stale = [g for g in gaps if g[2].get("strict", True) and not (set(g[1]) & seen)
             and not (SLACK > 1 and "slow" in g[1])]   # a widened budget (LPC_SLACK) may be all that hides a slow gap
    if stale and TARGET == REPO:
        return "stale_gap", "KNOWN_GAPS entries for %s cover (%s, %s, %s) but their problem kinds (%s) are gone: the bug is " \
            "fixed here; remove those entries (and the repro's @gap marker, and the BUGS entry once nothing uses it)" % (
                _gap_text(stale), form, mode, variant, ", ".join(sorted({k for g in stale for k in g[1]})))
    if gaps and problems:
        return "gap", "known gap %s: %s" % (_gap_text(gaps), "; ".join(p[1] for p in problems))
    if gaps:
        return "ok", "KNOWN_GAPS entry passes on %s" % TARGET
    return "ok", ""


def _cases():
    # the parametrization must exist before the matrix runs: the router's command list, read from the target's main.py
    # (test_cells_match_router checks it against the imported COMMANDS, so a parse slip cannot quietly drop cells)
    src = open(os.path.join(TARGET, "lp", "lpc", "main.py"), encoding="utf-8").read()
    mm = re.search(r"^COMMANDS\s*=\s*\((.*?)\)", src, re.S | re.M)
    return cells(re.findall(r'"([a-z][a-z-]*)"', mm.group(1)) if mm else [])


def coverage_problems(m):
    """Commands with no FORMS entry, and documented subcommands with neither a form nor a SKIP_SUBCOMMANDS reason."""
    bad = ["add FORMS entries for: %s" % c for c in m.commands if c not in FORMS]
    for c, subs in sorted(m.subcommands.items()):
        have = {f.split(":", 1)[1] for f, _s in _forms(c) if ":" in f}
        missing = [s for s in subs if s not in have and (c, s) not in SKIP_SUBCOMMANDS]
        if missing:
            bad.append("lpc %s: add FORMS (or SKIP_SUBCOMMANDS reasons) for subcommands %s" % (c, missing))
    if sorted(m.results) != sorted(m.cells) or sorted(_cases()) != sorted(m.cells):
        bad.append("cells differ: parametrized %d, planned %d, run %d" % (len(_cases()), len(m.cells), len(m.results)))
    return bad


if pytest is not None:
    @pytest.fixture(scope="module")
    def matrix(tmp_path_factory):
        return build_matrix(str(tmp_path_factory.mktemp("lpc-down")))

    @pytest.mark.parametrize("form,mode,variant", _cases())
    def test_degrades(matrix, form, mode, variant):
        assert (form, mode, variant) in matrix.results, "cell was never run (main.py parse and COMMANDS disagree?)"
        v, msg = verdict(matrix, form, mode, variant)
        if v == "gap":
            pytest.xfail(msg)
        assert v == "ok", msg

    def test_every_command_covered(matrix):
        """Every routed command and documented subcommand is exercised (or skipped with a reason), and the pytest cells
        are exactly the cells run."""
        assert not coverage_problems(matrix), coverage_problems(matrix)
        for must in ("login", "spaces", "note"):
            if must in matrix.commands:
                assert any(_base(k[0]) == must for k in matrix.results), must

    def test_nothing_left_running(matrix):
        """`lpc code` servers started with the API down are stopped by the tested `lpc stop --all`; nothing is left at the end."""
        assert any(k[0] == "code" for k in matrix.results)
        assert not matrix.after_stop, matrix.after_stop
        assert not left_running(matrix)

    def test_table(matrix, capsys):
        """The form x down-kind table, as markdown in the pytest tmp dir, printed."""
        md, path = write_table(matrix)
        with capsys.disabled():
            sys.stdout.write("\n\n" + md + "\n(table: %s)\n" % path)
        assert "| login |" in md or "login" not in matrix.commands


class TestGapScoping(unittest.TestCase):
    """verdict() without running lpc: a known gap covers only its own problem kinds; HARD kinds always fail."""

    def test_api_down_vs_download_host_down(self):
        """exit 4 is wanted only when the words are about the LogicPacks API; a download host is exit 12 / 9."""
        self.assertTrue(_says_api_offline("lpc gen: The LogicPacks API is not answering (credits are off)"))
        self.assertTrue(_says_api_offline('{"ok":false,"error":{"code":"api_unavailable","message":"x"}}'))
        self.assertTrue(_says_api_offline('{"ok":true,"api":false}'))
        for t in ("lpc update: cannot get the binaries manifest: 127.0.0.1:5 is not answering (connection refused)",
                  "lpc share: could not download cloudflared: github.com did not answer within 8 s. It comes from "
                  "Cloudflare's GitHub releases; ... set LPC_CLOUDFLARED=/path/to/it"):
            self.assertTrue(_says_offline(t), t)
            self.assertFalse(_says_api_offline(t), t)

    class _M:
        def __init__(self, problems):
            self.p = problems
            self.results = {k: {"rc": 1, "s": 0.1, "out": "", "err": ""} for k in (
                ("update", "closed", "human"), ("update", "blackhole", "human"), ("whoami", "closed", "key"),
                ("gen:image", "503", "key"), ("gpu:prices", "503", "key"), ("share", "closed", "human"))}

        def problems(self, *k):
            return self.p

    # synthetic gaps and bugs, so these checks of verdict() itself do not move each time an owner fixes a real bug
    _GAPS = [("update", "closed", "*", "OFF-T1", ("raw-error",)), ("update", "blackhole", "*", "OFF-T2", ("slow",)),
             ("whoami", "*", "key", "OFF-T3", ("placeholder",)), ("gen:image", "503", "key", "OFF-T4", ("no-offline-sentence",)),
             ("gen:image", "503", "key", "OFF-T5", ("slow",))]
    _BUGS = {b: {"owner": "M0", "files": ["lp/lpc/x.py"], "now": "n", "want": "w", "repro": "-"}
             for b in ("OFF-T1", "OFF-T2", "OFF-T3", "OFF-T4", "OFF-T5")}

    def _synthetic(self):
        from unittest import mock
        g = mock.patch.object(sys.modules[__name__], "KNOWN_GAPS", self._GAPS)
        b = mock.patch.dict(BUGS, self._BUGS)
        g.start()
        b.start()
        self.addCleanup(g.stop)
        self.addCleanup(b.stop)

    def test_scoped(self):
        self._synthetic()
        self.assertEqual(verdict(self._M([("raw-error", "x")]), "update", "closed", "human")[0], "gap")
        # OFF-T2 (slow) is a blackhole bug: slow on a closed port is beyond the gap
        self.assertEqual(verdict(self._M([("raw-error", "x"), ("slow", "y")]), "update", "closed", "human")[0], "fail")
        self.assertEqual(verdict(self._M([("slow", "y")]), "update", "blackhole", "human")[0], "gap")
        for kind in sorted(HARD) + ["local-failed", "placeholder"]:
            v, msg = verdict(self._M([("raw-error", "y"), (kind, "the " + kind)]), "update", "closed", "human")
            self.assertEqual(v, "fail", kind)
            self.assertIn("the " + kind, msg)
            self.assertNotIn("the raw-error", msg)
            self.assertIn("OFF-T1 (owner M0", msg)
        self.assertEqual(verdict(self._M([("placeholder", "@?")]), "whoami", "closed", "key")[0], "gap")
        self.assertEqual(verdict(self._M([("key-printed", "k")]), "whoami", "closed", "key")[0], "fail")
        if TARGET == REPO:
            g = globals()
            slack, g["SLACK"] = g["SLACK"], 1.0
            try:
                self.assertEqual(verdict(self._M([]), "update", "closed", "human")[0], "stale_gap")
            finally:
                g["SLACK"] = slack
            g["SLACK"] = 2.0                       # widened budgets: a passing "slow" gap is not called stale
            try:
                self.assertEqual(verdict(self._M([]), "update", "blackhole", "human")[0], "ok")      # OFF-02: slow only
                self.assertEqual(verdict(self._M([]), "update", "closed", "human")[0], "stale_gap")  # OFF-01: raw-error
                self.assertEqual(verdict(self._M([]), "whoami", "closed", "key")[0], "stale_gap")   # no "slow" in it
            finally:
                g["SLACK"] = slack

    def test_several_bugs_per_cell(self):
        """Two bugs on one cell (a no-sentence bug and a slow bug): both cover; fixing one makes only its entry stale.
        A made-up register (T-1, T-2), so it does not depend on which real bugs are still open."""
        from unittest import mock
        fake = {"T-1": {"owner": "M4", "files": ["x.py"]}, "T-2": {"owner": "M4", "files": ["y.py"]}}
        table = [("gen:image", "*", "key", "T-1", ("no-offline-sentence",)), ("gen:image", "503", "key", "T-2", ("slow",))]
        with mock.patch.dict(BUGS, fake), mock.patch.dict(globals(), {"KNOWN_GAPS": table}):
            m = self._M([("slow", "s"), ("no-offline-sentence", "n")])
            v, msg = verdict(m, "gen:image", "503", "key")
            self.assertEqual(v, "gap")
            self.assertIn("T-1", msg)
            self.assertIn("T-2", msg)
            if TARGET == REPO:
                g = globals()
                slack, g["SLACK"] = g["SLACK"], 1.0     # T-2 is a "slow" gap: under a widened budget it is never called stale
                try:
                    v, msg = verdict(self._M([("no-offline-sentence", "n")]), "gen:image", "503", "key")
                finally:
                    g["SLACK"] = slack
                self.assertEqual(v, "stale_gap")
                self.assertIn("T-2", msg)
                self.assertNotIn("T-1", msg)

    def test_hard_only_where_named(self):
        """No gap may excuse a hard finding (raw 503 body, broken JSON, a printed key): OFF-13, the one exception, is fixed in 1.1.1."""
        self.assertEqual(verdict(self._M([("raw-503", "r")]), "gpu:prices", "503", "key")[0], "fail")
        self.assertEqual(verdict(self._M([("key-printed", "k"), ("raw-503", "r")]), "gpu:prices", "503", "key")[0], "fail")
        self.assertEqual(verdict(self._M([("raw-503", "r")]), "share", "closed", "human")[0], "fail")
        for e in KNOWN_GAPS:
            hard = set((e[5] if len(e) > 5 else {}).get("hard") or ())
            self.assertLessEqual(hard, set(e[4]) & HARD, e)
            self.assertFalse(hard, "a HARD exception needs the lead's OK: %r" % (e,))

    def test_every_gap_names_a_bug(self):
        for e in KNOWN_GAPS:
            self.assertIn(e[3], BUGS, e)
            self.assertTrue(e[4], e)
        self.assertEqual(sorted({e[3] for e in KNOWN_GAPS}), sorted(BUGS), "every bug has suite entries")

    def test_placeholder_re(self):
        for t in ("@?", "Already signed in as @? (lpc login --force)", "Credits: AI ?", "plan: ?", "Credits: AI ?, GPU ?"):
            self.assertTrue(PLACEHOLDER_RE.search(t), t)
        for t in ("Is the API down?", "what? no", "lpc help [--json]", "https://x/?a=1", "#token=a&space=b"):
            self.assertFalse(PLACEHOLDER_RE.search(t), t)


@unittest.skipIf("pytest" in sys.modules, "under pytest the parametrized tests above run instead")
class TestOfflineDegrade(unittest.TestCase):
    """The same suite for `python -m unittest discover -s tests` (CI has no pytest): one test over the whole table."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-down-")
        cls.m = build_matrix(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        if os.path.basename(cls.tmp).startswith("lpc-down-"):     # only the folder this class made
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_every_command_degrades(self):
        self.assertFalse(coverage_problems(self.m))
        bad = []
        for key in sorted(self.m.results):
            v, msg = verdict(self.m, *key)
            if v in ("fail", "stale_gap"):
                bad.append(msg)
        md, _p = write_table(self.m)
        sys.stderr.write("\n" + md + "\n")
        self.assertFalse(self.m.after_stop, "lpc stop --all left servers")
        self.assertFalse(left_running(self.m), "servers left running")
        self.assertFalse(bad, "\n\n".join(bad))


# The cells that went red on timing on busy x86 boxes (tools/dev/loop_tests.py loops them 200x; docs/dev/flaky-owners.md):
# gen signed in with the API refusing (OFF-09 cells, ~4 s of retry sleeps: OFF-16), note edit on a silent API after the
# cached-down whoami (8.9 s once under 12 parallel runs, 0.2 s alone), and doctor's API / network probe on each kind of down.
SUSPECT_CELLS = (
    [("gen:image", "closed", v) for v in _KEY1] + [("gen:video", "closed", v) for v in _KEY1]
    + [("gen:models", "closed", "key")]
    + [("note:edit", "blackhole", v) for v in _WARM]
    + [("doctor", "closed", "human"), ("doctor", "blackhole", "human"), ("doctor", "blackhole", "key"), ("doctor", "503", "key")]
)


def suspect_cells(spec):
    """LPC_OFFLINE_CELLS: "suspects" (SUSPECT_CELLS) or "form/mode/variant,..." (e.g. "note:edit/blackhole/key-warm")."""
    if spec.strip() == "suspects":
        return set(SUSPECT_CELLS)
    out = set()
    for part in spec.split(","):
        bits = part.strip().split("/")
        if len(bits) != 3 or bits[1] not in MODES:
            raise ValueError("LPC_OFFLINE_CELLS: %r is not form/mode/variant" % part)
        out.add(tuple(bits))
    return out


@unittest.skipUnless(os.environ.get("LPC_OFFLINE_CELLS"), "set LPC_OFFLINE_CELLS=suspects (or form/mode/variant,...) to run")
class TestOfflineCells(unittest.TestCase):
    """A few cells of the matrix with the same runner and verdicts (retries, known gaps), for loops: seconds, not minutes."""

    def test_cells_degrade(self):
        only = suspect_cells(os.environ["LPC_OFFLINE_CELLS"])
        tmp = tempfile.mkdtemp(prefix="lpc-down-")
        self.addCleanup(shutil.rmtree, tmp, True)
        m = build_matrix(tmp, only)
        self.assertEqual(sorted(m.results), sorted(k for k in m.cells if k in only), "cells not in this lpc: %s"
                         % sorted(set(only) - set(m.cells)))
        bad = [msg for v, msg in (verdict(m, *k) for k in sorted(m.results)) if v in ("fail", "stale_gap")]
        sys.stderr.write("\n[offline cells: %s]\n" % ", ".join("%s [%s, %s] %.2fs%s" % (k + (r["s"], " x%d" % r["tries"] if r.get("tries") else ""))
                                                           for k, r in sorted(m.results.items())))
        self.assertFalse(m.after_stop, "lpc stop --all left servers")
        self.assertFalse(left_running(m), "servers left running")
        self.assertFalse(bad, "\n\n".join(bad))


class TestSuspectCellsParse(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(suspect_cells("suspects"), set(SUSPECT_CELLS))
        warm = _WARM[0]       # built, not a literal: gitleaks reads "key-warm", "..." as a generic API key
        two = "note:edit/blackhole/" + warm + ", doctor/503/key"
        self.assertEqual(suspect_cells(two),
                         {("note:edit", "blackhole", "key-warm"), ("doctor", "503", "key")})
        with self.assertRaises(ValueError):
            suspect_cells("doctor/nowhere/key")

    def test_suspects_are_cells(self):
        planned = set(cells(list(FORMS)))
        self.assertFalse(set(SUSPECT_CELLS) - planned, "SUSPECT_CELLS names cells the matrix does not have")


if __name__ == "__main__":
    unittest.main()
