"""Exit code table audit (task exit-code-table-fix).

lpc documents one exit table (EXIT in lp/lpc/out.py) and, per command, the exits it can return (the SPEC: the module's
SPEC dict or lp/lpc/spec.py TABLE). Agents branch on those numbers, so:

  * the table: every code is unique, 11 is `timeout` and nothing else, 14 is `name_clash` (the CUPS /usr/sbin/lpc check;
    it used 11 in its first cut), and the clash check's --strict exit (lp/lpc/clash.py and its POSIX twin) is 14;
  * every exit a command's SPEC names is in the table, and `lpc agent-help --json` shows the same table and lists;
  * the generated files follow: lp/lpc/llms.txt and AGENTS-snippet.md (cmd_agent_help) and docs/lpc/exit-codes.md
    (docs/lpc/tools/gen_exit_codes.py);
  * every Fail("<name>") / CODE["<name>"] written in a command's own module is in that command's SPEC;
  * observed: a command matrix runs every command and every documented sub-command for real (python -m lp.lpc.main,
    fresh HOME, no keys, the LogicPacks API and every other remote at a closed 127.0.0.1 port, a fake lpws), human and
    --json, plus --help and a bogus option, plus the forms the docs audit named: hub/code/creative/... on a missing folder,
    lpc share's exit_code (--people, --stop, a missing folder), lpc doctor --fetch. Each observed exit must be in the
    table AND in that command's SPEC, and in --json the object's exit_code / error.code must match the process exit.

Nothing leaves 127.0.0.1, nothing is paid, no share tunnel is started (LPC_CLOUDFLARED points at a missing file).
Run: python -m unittest tests.test_exit_table_audit   (LPC_AUDIT_WORKERS=6, LPC_SLACK=1)
"""
import importlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from lp.lpc import out, spec  # noqa: E402

IS_WIN = sys.platform.startswith("win")
SLACK = float(os.environ.get("LPC_SLACK") or 1)
HARD_KILL = 45.0 * SLACK
WORKERS = int(os.environ.get("LPC_AUDIT_WORKERS") or 6)
BOGUS = "--zz-audit-bogus"
TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\)")
FAKE_KEY = "lpk_" + "exitaudit" + "0123456789abcdef"

# The safest real run of every form ({dir}: a fresh project folder, {missing}: a folder that does not exist).
# dict form: {"argv": [...], "env": {...}, "pre": [argv, ...] run first in the same HOME}.
_NOTE = ["note", "new", "audit-note", "--body", "written by the exit audit"]
RUN = {
    "hub": ["hub", "{dir}"],
    "code": ["code", "{dir}"],
    "creative": ["creative", "{dir}", "--status"],
    "gpu": ["gpu", "RTX4090"],                                   # no --yes: never rents (no key, no credits here)
    "gpu ls": ["gpu", "ls"],
    "gpu stop": ["gpu", "stop", "no-such-box"],
    "gpu ssh": ["gpu", "ssh", "no-such-box"],
    "gpu sync": ["gpu", "sync", "no-such-box"],
    "gpu prices": ["gpu", "prices", "RTX4090"],
    "gpu connect": {"argv": ["gpu", "connect", "vast"], "env": {"LPC_NO_INPUT": "1"}},
    "deploy": ["deploy", "{dir}"],
    "push": ["push", "{dir}"],
    "share": ["share", "{dir}", "--people"],
    "connect": ["connect", "ls"],
    "connect ls": ["connect", "ls"],
    "connect github": ["connect", "github", "--no-gh"],
    "connect cloudflare": {"argv": ["connect", "cloudflare"], "env": {"PATH": os.devnull}},   # no Node: no npx wait
    "connect rm": ["connect", "rm", "github"],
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
    "init": ["init", "{dir}", "--no-login"],
    "spaces": ["spaces"],
    "spaces ls": ["spaces", "ls"],
    "spaces new": ["spaces", "new", "audit-space"],
    "spaces open": {"argv": ["spaces", "open"], "after": [["spaces", "stop"]]},
    "spaces search": ["spaces", "search", "hello"],
    "spaces stop": ["spaces", "stop"],
    "note": ["note", "ls"],
    "note ls": ["note", "ls"],
    "note new": _NOTE,
    "note read": {"argv": ["note", "read", "audit-note"], "pre": [_NOTE]},
    "note edit": {"argv": ["note", "edit", "audit-note", "--body", "edited"], "pre": [_NOTE]},
    "note search": {"argv": ["note", "search", "audit"], "pre": [_NOTE]},
    "note comment": {"argv": ["note", "comment", "audit-note", "looks fine"], "pre": [_NOTE]},
    "agent-help": ["agent-help"],
    "tool": ["tool", "--list"],
    "mail": ["mail", "accounts"],
    "connect vast": {"argv": ["connect", "vast"], "env": {"LPC_NO_INPUT": "1"}},   # no key, no terminal: asks for nothing
    "credits": ["credits"],
    "spaces claim": ["spaces", "claim"],                         # signed out, API on a closed port
    "spaces import-check": ["spaces", "import-check", "{missing}"],
    "spaces import": ["spaces", "import", "--from", "cherry", "--source", "{missing}"],
    "mail pick": ["mail", "pick", "{missing}"],                  # no terminal: needs_confirm, nothing picked
    "mail picks": ["mail", "picks"],
    # M19 approvals: no terminal here, so approve/token refuse (13); an unknown code/token is not_found; nothing is approved
    "approve": ["approve", "AAAA-BBBB"],
    "approvals": ["approvals", "ls"],
    "approvals pending": ["approvals", "pending"],
    "approvals ls": ["approvals", "ls"],
    "approvals token": ["approvals", "token", "--scope", "mail.attach", "--folder", "{dir}"],
    "approvals revoke": ["approvals", "revoke", "nosuch"],
    "approvals end": ["approvals", "end", "nosuch"],
    "approvals log": ["approvals", "log"],
    "keys": ["keys"],
    "keys ls": ["keys", "ls"],
    "keys add": ["keys", "add", "openai"],                       # no terminal, no --stdin: nothing stored
    "keys rm": ["keys", "rm", "openai"],
    "keys providers": ["keys", "providers"],
}
for _s, _a in (("accounts", []), ("folders", []), ("drafts", []), ("presets", []), ("tools", []), ("ls", []),
               ("read", ["1"]), ("search", ["hello"]), ("save", ["1", "1"]), ("summarise", []), ("remove", ["a@example.com"]),
               ("add", ["--preset", "gmail", "--email", "a@example.com"]),
               ("send", ["--to", "a@example.com", "--subject", "s", "--text", "t", "--dry-run"]),
               ("draft", ["--to", "a@example.com", "--subject", "s", "--text", "t"])):
    RUN["mail " + _s] = ["mail", _s] + _a

# Extra forms the docs audit named (hub/code exits, share exit_code, doctor --fetch) and the missing-folder path of every
# folder command: {label: (command, argv)}. Run human and --json like the rest.
EXTRA = {
    "doctor --fetch": ("doctor", ["doctor", "--fetch"]),
    "share --stop": ("share", ["share", "{dir}", "--stop"]),
    "share --approve": ("share", ["share", "{dir}", "--approve", "no-such-id"]),
    "update --version": ("update", ["update", "--version", "0.0.0-audit"]),
    "stop --kind": ("stop", ["stop", "{dir}", "--kind", "code"]),
}
for _c in ("hub", "code", "creative", "share", "mail", "deploy", "push", "stop"):
    EXTRA["%s {missing}" % _c] = (_c, [_c, "{missing}"])
EXTRA["init {missing}"] = ("init", ["init", "{missing}", "--no-login"])

# Forms with a RUN entry that only some trees document (checked when their SPEC lists them, not called stale otherwise).
OPTIONAL_FORMS = {"mail presets"}
SKIP_RUN = {
    "spaces serve": "a foreground server that runs until stopped (spaces open starts the same one and is run)",
}
FREE_TEXT = {
    "mail search": "every word after `search` is the query, so a word starting with -- is searched for, not an option",
}
NEEDS_NATIVE = {"hub", "code"}              # the fake lpws is a POSIX shim
SIGNED_IN = ("whoami", "gen", "gen image", "gen video", "login")   # also run with a made-up LogicPacks key


# ------------------------------------------------------------------ running lpc
def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


_SECRETISH = re.compile(r"(_API_KEY|_API_TOKEN|_TOKEN|_SECRET|_KEY|PASSWORD)$")


def _env(tmp, name, base, bindir):
    env = {k: v for k, v in os.environ.items()
           if not _SECRETISH.search(k) and not k.startswith(("LPC_", "LP_", "LOGICPACKS_", "M70_", "LPMAIL_"))
           and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    home = os.path.join(tmp, "home-" + name)
    os.makedirs(home, exist_ok=True)
    env.update({
        "HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
        "APPDATA": os.path.join(home, "AppData", "Roaming"), "LOCALAPPDATA": os.path.join(home, "AppData", "Local"),
        "LP_HOME": os.path.join(home, ".logicpacks"), "LP_MASTER_BACKEND": "file",
        "PYTHONPATH": REPO, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
        "LPC_API_BASE": base, "LP_REGISTRY": base, "LP_ACCESS_API": base, "LP_AI_URL": base + "/ai/v1",
        "LPC_MANIFEST_URL": base + "/lpc/manifest.json", "LP_GATEWAY": base,
        "http_proxy": base, "https_proxy": base, "HTTP_PROXY": base, "HTTPS_PROXY": base, "ALL_PROXY": base,
        "all_proxy": base, "no_proxy": "127.0.0.1,localhost,::1", "NO_PROXY": "127.0.0.1,localhost,::1",
        "LPC_BIN_DIR": bindir, "LPC_NO_BROWSER": "1", "LP_NO_BROWSER": "1", "BROWSER": "true",
        "LPC_CLOUDFLARED": os.path.join(tmp, "no-cloudflared-here"),
        "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "WRANGLER_SEND_METRICS": "false",
        "NO_COLOR": "1", "CI": "1",
    })
    return env


def _fake_lpws_dir(tmp):
    fake = os.path.join(REPO, "tests", "fixtures", "lpc", "fake_lpws.py")
    d = os.path.join(tmp, "bin")
    os.makedirs(d, exist_ok=True)
    if not IS_WIN:
        p = os.path.join(d, "lpws")
        with open(p, "w") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, fake))
        os.chmod(p, 0o755)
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
    return {"rc": None if hung else p.returncode, "hung": hung,
            "out": so.decode(errors="replace"), "err": se.decode(errors="replace")}


def _one_json(text):
    lines = [x for x in text.splitlines() if x.strip()]
    if len(lines) != 1:
        return None
    try:
        d = json.loads(lines[0])
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def spec_exits(cmd):
    return set((spec.get(cmd) or {}).get("exits") or [])


class Matrix:
    """Every form, run for real; rows of (label, command, variant, rc, problems)."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-exit-audit-")
        self.base = "http://127.0.0.1:%d" % _closed_port()
        self.bindir = _fake_lpws_dir(self.tmp)
        self.n = 0
        self.rows = []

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
            f.write("<!doctype html><title>audit</title>\n")
        return d

    @staticmethod
    def forms():
        """[(form, words)]: each registered command, then "command sub" for each sub-command its SPEC documents."""
        res = []
        for c in spec.registered():
            if IS_WIN and c in NEEDS_NATIVE:
                continue
            res.append((c, [c]))
            for sub in (spec.get(c) or {}).get("subcommands") or {}:
                res.append(("%s %s" % (c, sub), [c, sub]))
        return res

    def check(self, label, cmd, argv, env_extra=None, pre=(), after=(), variant="run"):
        self.n += 1
        name = "c%d" % self.n
        proj = self.folder(name)
        missing = os.path.join(self.tmp, "no-such-folder-%d" % self.n)
        extra = dict(env_extra or {})
        if variant.startswith("key"):
            extra["LOGICPACKS_API_KEY"] = FAKE_KEY
        env = self.env(name, **extra)

        def fill(a):
            return [x.replace("{dir}", proj).replace("{missing}", missing) for x in a]

        for a in pre:
            _run(fill(a), env, proj)
        full = fill(argv) + (["--json"] if variant.endswith("json") else [])
        r = _run(full, env, proj)
        for a in after:
            _run(fill(a), env, proj)
        if cmd in NEEDS_NATIVE or cmd in ("init", "creative"):
            _run(["stop", "--all"], env, proj)                     # no fake lpws left behind
        p = []
        rc = r["rc"]
        if r["hung"]:
            p.append("hung (killed after %ds)" % HARD_KILL)
        if TRACEBACK_RE.search(r["out"] + r["err"]):
            p.append("traceback")
        if FAKE_KEY in r["out"] + r["err"]:
            p.append("key printed")
        if rc is not None:
            nm = out.NAME.get(rc)
            if nm is None:
                p.append("exit %s is not in lp/lpc/out.py EXIT" % rc)
            elif nm not in spec_exits(cmd):
                p.append("exit %s (%s) is not in the SPEC of `lpc %s` %s" % (rc, nm, cmd, sorted(spec_exits(cmd))))
            if variant.endswith("json"):
                d = _one_json(r["out"])
                if d is None:
                    p.append("--json stdout is not one JSON object: %r" % r["out"][:200])
                else:
                    if bool(d.get("ok")) != (rc == 0):
                        p.append("json ok=%r but exit %s" % (d.get("ok"), rc))
                    if rc != 0:
                        if d.get("exit_code") != rc:
                            p.append("json exit_code %r != exit %s" % (d.get("exit_code"), rc))
                        e = d.get("error")
                        if not isinstance(e, dict) or e.get("code") != nm:
                            p.append("json error.code %r != %s" % (e.get("code") if isinstance(e, dict) else e, nm))
                    elif "exit_code" in d and d["exit_code"] != 0:
                        p.append("json success with exit_code %r" % d["exit_code"])
        return (label + (" [%s]" % variant), cmd, rc, p)

    def cells(self):
        cells = []
        for form, words in self.forms():
            cmd = words[0]
            for flag in ("--help", "-h"):
                cells.append(lambda f=form, c=cmd, w=words, fl=flag: self.check(f + " " + fl, c, w + [fl]))
            cells.append(lambda f=form, c=cmd, w=words: self.check(f + " --help", c, w + ["--help"], variant="json"))
            if form not in FREE_TEXT:
                for v in ("run", "json"):
                    cells.append(lambda f=form, c=cmd, w=words, v=v: self.check(f + " " + BOGUS, c, w + [BOGUS], variant=v))
            if form in RUN:
                s = RUN[form] if isinstance(RUN[form], dict) else {"argv": RUN[form]}
                vs = ("run", "json") + (("key-run", "key-json") if form in SIGNED_IN else ())
                for v in vs:
                    cells.append(lambda f=form, c=cmd, s=s, v=v: self.check(
                        f, c, s["argv"], s.get("env"), s.get("pre") or (), s.get("after") or (), variant=v))
        for label, (cmd, argv) in EXTRA.items():
            if IS_WIN and cmd in NEEDS_NATIVE:
                continue
            for v in ("run", "json"):
                cells.append(lambda lb=label, c=cmd, a=argv, v=v: self.check(lb, c, a, variant=v))
        return cells

    def run_all(self):
        cells = self.cells()
        with ThreadPoolExecutor(WORKERS) as ex:
            self.rows = list(ex.map(lambda fn: fn(), cells))
        return self.rows


# ------------------------------------------------------------------ static checks
class TestExitTable(unittest.TestCase):
    def test_codes_unique_and_fixed(self):
        codes = [c for c, _m in out.EXIT.values()]
        self.assertEqual(len(codes), len(set(codes)), "two exit names share a code")
        self.assertEqual(out.NAME[11], "timeout", "11 must mean only timeout")
        self.assertEqual([n for n, (c, _m) in out.EXIT.items() if c == 11], ["timeout"])
        self.assertEqual(out.CODE["name_clash"], 14)
        self.assertEqual(out.CODE["timeout"], 11)
        # the documented numbers never move (only additions)
        fixed = {"ok": 0, "error": 1, "usage": 2, "not_signed_in": 3, "api_unavailable": 4, "needs_confirm": 5,
                 "not_found": 6, "limit": 7, "conflict": 8, "missing_dependency": 9, "unsupported": 10, "timeout": 11,
                 "network": 12, "forbidden": 13, "name_clash": 14, "interrupted": 130}
        for n, c in fixed.items():
            self.assertEqual(out.CODE.get(n), c, n)

    def test_clash_check_uses_name_clash(self):
        from lp.lpc import clash
        self.assertEqual(clash.STRICT_EXIT, out.CODE["name_clash"])
        sh = os.path.join(REPO, "install", "distros", "common", "lpc_clash_check.sh")
        with open(sh) as f:
            t = f.read()
        codes = re.findall(r"code=(\d+)", t)
        self.assertIn(str(out.CODE["name_clash"]), codes)
        self.assertNotIn("11", codes, "the POSIX clash check still exits 11 (timeout)")
        for p in (os.path.join(REPO, "lp", "lpc", "clash.py"), sh,
                  os.path.join(REPO, "install", "distros", "common", "lpc_clash.py")):
            with open(p) as f:
                self.assertNotRegex(f.read(), r"\b11 with --strict|exit 11\b", p)

    def test_every_spec_exit_is_in_the_table(self):
        for c in spec.registered():
            s = spec.get(c)
            self.assertIsNotNone(s, "lpc %s has no SPEC" % c)
            ex = s.get("exits") or []
            self.assertTrue(ex, "lpc %s documents no exits" % c)
            self.assertIn("ok", ex, c)
            self.assertEqual([e for e in ex if e not in out.CODE], [], "lpc %s names exits out.py does not have" % c)
            self.assertEqual(len(ex), len(set(ex)), "lpc %s lists an exit twice" % c)

    def test_agent_help_shows_the_table_and_specs(self):
        s = spec.schema()
        self.assertEqual({e["name"]: e["code"] for e in s["exit_codes"]}, out.CODE)
        for c, d in s["commands"].items():
            self.assertEqual(d["exits"], spec.get(c)["exits"], c)

    def test_source_fails_are_in_the_spec(self):
        """A Fail("x") / CODE["x"] written in lp/lpc/cmd_<name>.py is an exit `lpc <name>` can return."""
        pat = re.compile(r"""Fail\(\s*["'](\w+)["']|CODE\[\s*["'](\w+)["']\s*\]""")
        for c in spec.registered():
            p = os.path.join(REPO, "lp", "lpc", "cmd_%s.py" % c.replace("-", "_"))
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as f:
                used = {a or b for a, b in pat.findall(f.read())}
            self.assertEqual(sorted(used - spec_exits(c)), [], "lpc %s raises exits its SPEC does not list" % c)

    def test_generated_files_are_current(self):
        from lp.lpc import cmd_agent_help
        with open(cmd_agent_help.LLMS_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), cmd_agent_help.llms(), "llms.txt is stale: python -m lp.lpc.cmd_agent_help --write")
        with open(cmd_agent_help.AGENTS_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), cmd_agent_help.agents_md(), "AGENTS-snippet.md is stale")
        with open(cmd_agent_help.LLMS_FILE, encoding="utf-8") as f:
            llms = f.read()
        for n, (c, m) in out.EXIT.items():
            self.assertIn("- %d `%s`: %s" % (c, n, m), llms)

    def test_docs_exit_page_is_current(self):
        tools = os.path.join(REPO, "docs", "lpc", "tools")
        sys.path.insert(0, tools)
        try:
            gen = importlib.import_module("gen_exit_codes")
        finally:
            sys.path.remove(tools)
        with open(os.path.join(REPO, "docs", "lpc", "exit-codes.md"), encoding="utf-8") as f:
            page = f.read()
        self.assertEqual(page, gen.render(), "docs/lpc/exit-codes.md is stale: python docs/lpc/tools/gen_exit_codes.py --write")
        self.assertIn("| 11 | `timeout` |", page)
        self.assertIn("| 14 | `name_clash` |", page)


# ------------------------------------------------------------------ observed exits
class TestObservedExits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = Matrix()

    @classmethod
    def tearDownClass(cls):
        cls.m.close()

    def test_every_form_has_a_run_or_a_reason(self):
        forms = dict(self.m.forms())
        self.assertEqual([f for f in forms if f not in RUN and f not in SKIP_RUN], [],
                         "forms with no RUN entry and no SKIP_RUN reason")
        stale = [f for f in list(RUN) + list(SKIP_RUN) if f not in forms and f not in OPTIONAL_FORMS
                 and not (IS_WIN and f in NEEDS_NATIVE)]
        self.assertEqual(stale, [], "RUN / SKIP_RUN entries for forms no SPEC documents")

    def test_observed_exits_are_in_the_spec(self):
        rows = self.m.run_all()
        self.assertGreater(len(rows), 5 * len(self.m.forms()), "the matrix ran fewer cells than expected")
        seen = {}
        for _label, cmd, rc, _p in rows:
            if rc is not None:
                seen.setdefault(cmd, set()).add(out.NAME.get(rc, rc))
        sys.stderr.write("\nobserved exits per command:\n" + "".join(
            "  %-10s %s\n" % (c, ", ".join(sorted(map(str, v)))) for c, v in sorted(seen.items())))
        fails = ["%s: exit %s: %s" % (label, rc, "; ".join(p)) for label, _c, rc, p in rows if p]
        self.assertEqual(fails, [], "\n" + "\n".join(fails))
        # the forms the docs audit named were really run
        for label in ("doctor --fetch [json]", "share --stop [json]", "share {missing} [json]", "hub {missing} [json]",
                      "code {missing} [json]"):
            if IS_WIN and label.split(" ")[0] in NEEDS_NATIVE:
                continue
            self.assertIn(label, [r[0] for r in rows])


if __name__ == "__main__":
    unittest.main()
