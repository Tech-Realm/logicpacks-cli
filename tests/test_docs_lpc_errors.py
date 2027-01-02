"""docs/lpc/errors.md, the generated error catalog (docs/lpc/tools/gen_errors.py): the page is current (--check), every exit
code in lp/lpc/out.py appears, no message or fix holds a key-shaped string, the AST scan reads the raise forms lpc uses
(f-strings, %, .format, +, module constants, IfExp codes, helpers, LpError codes and subclasses, MediaError hints) and
ignores text that only looks like a raise, and the real `lpc` router's errors (python -m lp.lpc.main, offline) match a
catalog row with the same exit code."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
TOOL = os.path.join(DOCS, "tools", "gen_errors.py")
PAGE = os.path.join(DOCS, "errors.md")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load("_gen_errors_test", TOOL)
OUT = gen.gen_exit_codes.load_out(os.path.join(ROOT, "lp", "lpc", "out.py"))


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _env():
    home = tempfile.mkdtemp(prefix="lpc-errors-home-")
    env = dict(os.environ, HOME=home, USERPROFILE=home, LP_HOME=os.path.join(home, ".logicpacks"), PYTHONPATH=ROOT,
               LPC_API_OFF="1", LPC_API_BASE="http://127.0.0.1:9", LP_REGISTRY="http://127.0.0.1:9",
               LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1", LPC_NO_BROWSER="1")
    for k in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT"):
        env.pop(k, None)
    return home, env


def _run(args, cwd=ROOT):
    home, env = _env()
    try:
        r = subprocess.run([sys.executable] + list(args), capture_output=True, text=True, cwd=cwd, env=env, timeout=180,
                           stdin=subprocess.DEVNULL)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return r.returncode, r.stdout, r.stderr


def _template_rx(msg):
    parts = re.split(r"(\{[^{}]*\})", msg)
    return re.compile("".join(".*?" if p.startswith("{") and p.endswith("}") else re.escape(p) for p in parts), re.S)


_ROWS = {}


def rows():
    if "rows" not in _ROWS:
        _ROWS["rows"] = gen.Scanner(ROOT).scan().catalog()
    return _ROWS["rows"]


class PageIsCurrent(unittest.TestCase):
    def test_check_passes_on_this_tree(self):
        rc, _o, err = _run([TOOL, "--check"])
        self.assertEqual(rc, 0, err)

    def test_page_equals_render(self):
        self.assertEqual(_read(PAGE), gen.render(ROOT)[0])

    def test_json_mode_lists_the_rows(self):
        rc, o, err = _run([TOOL, "--json"])
        self.assertEqual(rc, 0, err)
        d = json.loads(o)
        self.assertTrue(d["ok"])
        self.assertGreater(len(d["rows"]), 100)
        self.assertEqual(len(d["rows"]), len(rows()))


class ExitCodes(unittest.TestCase):
    def test_every_exit_code_in_out_py_appears(self):
        page = _read(PAGE)
        for name, (code, meaning) in OUT.EXIT.items():
            self.assertIn("| %d | `%s` |" % (code, name), page, "exit %s (%d) missing from errors.md" % (name, code))
            self.assertIn(meaning, page)

    def test_rows_use_only_documented_exit_names_and_numbers(self):
        for r in rows():
            if r["exit"] == gen.VARIES:
                self.assertEqual(r["code"], -1)
                continue
            self.assertIn(r["exit"], OUT.CODE, r)
            self.assertEqual(r["code"], OUT.CODE[r["exit"]], r)

    def test_every_row_has_a_fix_and_a_site(self):
        for r in rows():
            self.assertTrue(r["fix"].strip(), r)
            self.assertTrue(r["where"], r)
            for w in r["where"]:
                self.assertTrue(w.startswith(("lp/lpc/", "lp/mediaprov/", "lp/gpuprov/")), w)
                self.assertTrue(os.path.isfile(os.path.join(ROOT, w.split(" ", 1)[0])), w)

    def test_the_three_error_kinds_and_main_commands_are_covered(self):
        kinds = {r["kind"] for r in rows()}
        self.assertEqual(kinds, {"fail", "media", "lp", "plain"})
        cmds = {r["command"] for r in rows()}
        for c in ("lpc keys", "lpc login", "lpc gen", "lpc gpu", "lpc spaces / lpc note", "lpc mail"):
            self.assertIn(c, cmds)

    def test_every_command_module_and_the_plain_error_modules_give_rows(self):
        """A command module (or the module it hands its errors to) with no row is a gap in the scan (review: lpc share had none)."""
        sites = {w.split(" ", 1)[0] for r in rows() for w in r["where"]}
        delegates = {"cmd_share.py": "share.py", "cmd_code.py": "folder.py", "cmd_push.py": "ship.py",
                     "cmd_gpu.py": None, "cmd_logout.py": None, "cmd_whoami.py": None}
        for name in sorted(os.listdir(os.path.join(ROOT, "lp", "lpc"))):
            if not (name.startswith("cmd_") and name.endswith(".py")):
                continue
            rel = "lp/lpc/" + name
            if rel in sites:
                continue
            self.assertIn(name, delegates, "%s has no row in the catalog" % rel)
            if delegates[name]:
                self.assertIn("lp/lpc/" + delegates[name], sites, name)
            else:                                   # no own error text: passes others on, or raises nothing
                src = _read(os.path.join(ROOT, "lp", "lpc", name))
                self.assertNotRegex(src, r"raise out\.Fail\(\s*\"[a-z_]+\",\s*[\"f]", name)
        for mod in ("share.py", "binaries.py", "servers.py", "cloudflared.py", "cmd_spaces.py", "cmd_note.py",
                    "spaces_import.py", "spaces_api.py", "folder.py"):
            self.assertIn("lp/lpc/" + mod, sites, mod)
        self.assertIn("lpc share", {r["command"] for r in rows()})

    def test_every_plain_exception_has_a_catcher(self):
        sc = gen.Scanner(ROOT).scan()
        self.assertEqual(sc.uncaught, [])
        self.assertTrue({"ShareError", "BinError", "CfError", "StartError", "Usage"} <= sc.plain, sc.plain)

    def test_plain_error_rows_with_their_codes(self):
        have = {}
        for r in rows():
            have.setdefault((r["command"], r["message"]), set()).add((r["exit"], tuple(r["via"])))
        want = [
            ("lpc share", "lpws did not answer within 20 s", ("timeout", ())),
            ("lpc share", "this folder is not shared right now (lpc share)", ("not_found", ())),
            ("lpc share", "{domain} already has a DNS record in your account; pick a new name or remove it first", ("conflict", ())),
            ("lpc (binary download)", "cannot download {basename}: {e}. A second try resumes where this one stopped", ("network", ("lpc doctor",))),
            ("lpc (binary download)", "cannot download {basename}: {e}. A second try resumes where this one stopped", ("error", ("lpc update",))),
            ("lpc (binary download)", "cannot download {basename}: {e}. A second try resumes where this one stopped", ("missing_dependency", ("lpc mail",))),
            ("lpc code / hub", "{kind} did not answer on port {port} within {ready_s}s (log: {log})", ("error", ())),
            ("lpc note", "unknown action {argv}: ls | read | new | edit | search | comment", ("usage", ())),
            ("lpc note", "nothing to change: --body, --file, stdin, --append, --title or --category", ("usage", ())),
            ("lpc spaces / lpc note", "space name: a-z 0-9 and -, up to 40 characters (e.g. notes, team-notes)", ("error", ())),
        ]
        for cmd, msg, ev in want:
            self.assertIn(ev, have.get((cmd, msg), set()), (cmd, msg))
        self.assertTrue(any(m.startswith("lpws (the workspace server) is not on this computer") and ("missing_dependency", ()) in v
                            for (c, m), v in have.items() if c == "lpc share"))

    def test_share_codes_match_share_fail_at_run_time(self):
        """The generator reads share._fail's `"..." in msg` chain; the real function must give the same code."""
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import out, share
        finally:
            sys.path.remove(ROOT)
        n = 0
        for r in rows():
            if r["kind"] != "plain" or r["class"] not in ("ShareError", "CfError") or r["via"]:
                continue
            text = re.sub(r"\{[^{}]*\}", "x", r["message"])
            with self.assertRaises(out.Fail) as cm:
                share._fail(share.ShareError(text))
            self.assertEqual(cm.exception.code, r["exit"], r["message"])
            n += 1
        self.assertGreaterEqual(n, 15)

    def test_a_message_that_says_its_fix_keeps_it(self):
        fixes = {r["message"]: r["fix"] for r in rows()}
        git = [m for m in fixes if m.startswith("git is not installed")]
        self.assertTrue(git)
        for m in git + [m for m in fixes if m.startswith(("the modal package is not installed", "Node.js (for the wrangler"))]:
            self.assertEqual(fixes[m], "follow the message: it says what to do", m)
        self.assertFalse([r for r in rows() if "lpc update (it downloads" in r["fix"]])

    def test_code_hints_and_page_suggestions_are_told_apart(self):
        rs = rows()
        self.assertTrue(any(r["hint"] for r in rs) and any(not r["hint"] for r in rs))
        m = {(r["command"], r["message"]): r for r in rs}
        self.assertTrue(m[("lpc doctor", "unknown option {a}")]["hint"])     # hint= in the raise
        page = _read(PAGE)
        self.assertIn("in *italics* is this page's suggestion", page)
        self.assertIn("| lpc doctor [--json] [--timeout S] [--fetch] |", page)                     # a code hint: plain
        self.assertIn("*check the command: lpc note --help, or lpc agent-help*", page)  # a suggestion: italics

    def test_known_messages_with_their_codes(self):
        want = {("lpc login", "LogicPacks refused that key ({e})", "forbidden"),
                ("lpc keys", "kept the {p} key", "needs_confirm"),
                ("lpc gen", 'lpc gen image|video "PROMPT"', "usage")}
        have = {(r["command"], r["message"], r["exit"]) for r in rows()}
        for w in want:
            self.assertIn(w, have)


_KEY_RX = re.compile(r"\b(?:sk-(?:ant-|or-|proj-)?[A-Za-z0-9_\-]{8,}|gsk_[A-Za-z0-9]{8,}|xai-[A-Za-z0-9]{8,}|r8_[A-Za-z0-9]{8,}"
                     r"|AIza[A-Za-z0-9_\-]{10,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|AKIA[A-Z0-9]{12,}"
                     r"|xox[abpr]-[A-Za-z0-9\-]{8,}|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}|lp_(?:live|sk|key)_[A-Za-z0-9]{8,}"
                     r"|[A-Fa-f0-9]{32,}|(?=[A-Za-z0-9+/_\-]*\d)(?=[A-Za-z0-9+/_\-]*[A-Za-z])[A-Za-z0-9+/_\-]{32,})")


class NoKeyShapedText(unittest.TestCase):
    def test_pattern_catches_keys(self):
        for fake in ("sk-proj-" + "a1B2" * 6, "AIza" + "x9" * 10, "ghp_" + "Z8" * 12, "0123456789abcdef" * 3):
            self.assertTrue(_KEY_RX.search("token %s here" % fake), fake)
        self.assertFalse(_KEY_RX.search("add your own key: lpc keys add openai"))

    def test_no_message_or_fix_is_key_shaped(self):
        from lp import scan
        for r in rows():
            for field in ("message", "fix"):
                text = r[field]
                self.assertIsNone(_KEY_RX.search(text), "%s of %s looks like it holds a key" % (field, r["where"]))
                self.assertEqual(scan.find_secrets(text), [], r)
                for word in re.split(r"[\s`'\"(),;<>\[\]{}|]+", re.sub(r"\{[^{}]*\}", " ", text)):
                    word = word.strip(".:!?")
                    self.assertFalse(OUT.looks_secret(word) and not word.startswith("--"),
                                     "%r in %s looks like a key" % (word, r["where"]))

    def test_whole_page_has_no_secret(self):
        from lp import scan
        page = _read(PAGE)
        self.assertEqual(scan.find_secrets(page), [])
        self.assertIsNone(_KEY_RX.search(page))


# a tiny tree: the real out.py / cmd_gpu.py / contract.py (the tool reads their tables) and fake command modules
FAKE_CMD = '''
"""Docs may say raise out.Fail("usage", "only in a docstring") and it must not count."""
from . import out
from ..util import LpError

MSG = "the API at %s is not answering"
HELP = "lpc fake --help"
USAGE = 2
NOTE = 'raise out.Fail("usage", "inside a string")'


class NotFound(LpError):
    pass


def _bad(what, hint=None):
    return out.Fail("usage", "bad %s given" % what, hint=hint)


def run(argv, name, n, base):
    if not argv:
        raise out.Fail("usage", "say what to do", hint=HELP)
    if argv[0] == "x":
        raise out.Fail("not_found", f"no pack {name} here", hint="lpc spaces ls")
    if argv[0] == "y":
        raise out.Fail("conflict" if n else "timeout", "busy: {} after {}s".format(name, n))
    if argv[0] == "z":
        raise out.Fail("api_unavailable", MSG % base)
    if argv[0] == "w":
        raise _bad("size", hint="pick 1..4")
    if argv[0] == "v":
        raise LpError("cannot read " + name + " now", code=USAGE)
    if argv[0] == "u":
        raise NotFound("no space %r" % name)
    if argv[0] == "t":
        raise LpError(str(name))
    raise out.Fail("error", "%(who)s left %d%% done" % {"who": name})
'''

FAKE_MEDIA = '''
from . import contract


class ProviderError(Exception):
    def __init__(self, code, message, status=None):
        super().__init__(message)


def go(p, key):
    if not key:
        raise ProviderError("no_key", "no Fakeprov key on this computer")
    raise contract.MediaError("quota", "Fakeprov is out of credit for %s" % p, provider="fakeprov", hint="top up at fakeprov")
'''

FAKE_PLAIN = '''
from . import out


class ShipError(Exception):
    pass


class Quiet(Exception):
    pass


def go(a):
    if a == 1:
        raise ShipError("this folder is shared already")
    if a == 2:
        raise ShipError("the box did not answer in %d s" % a)
    if a == 3:
        raise Quiet("inner words %s" % a)
    raise ShipError("role is viewer or full")


def _fail(e):
    msg = str(e)
    code = "conflict" if ("shared already" in msg or "taken" in msg.lower()) else "timeout" if "did not answer" in msg else "error"
    raise out.Fail(code, msg)


def run(argv):
    try:
        go(argv)
    except ShipError as e:
        return _fail(e)
    except Quiet as e:
        raise out.Fail("error", "outer words (%s)" % e)
'''

FAKE_PLAIN_USER = '''
from . import out, cmd_plain


def run(argv):
    try:
        cmd_plain.go(argv)
    except cmd_plain.ShipError as e:
        raise out.Fail("network", str(e), hint="try later")
'''

FAKE_GPU = '''
from ..util import LpError


def rent(gpu):
    raise LpError("no %s offer right now" % gpu, code=8)
'''


class AstScan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-errors-tree-")
        for d in ("lp/lpc", "lp/mediaprov", "lp/gpuprov", "docs/lpc"):
            os.makedirs(os.path.join(self.tmp, *d.split("/")))
        for rel in ("lp/lpc/out.py", "lp/lpc/cmd_gpu.py", "lp/mediaprov/contract.py"):
            shutil.copy(os.path.join(ROOT, *rel.split("/")), os.path.join(self.tmp, *rel.split("/")))
        self._put("lp/lpc/cmd_fake.py", FAKE_CMD)
        self._put("lp/mediaprov/fakeprov.py", FAKE_MEDIA)
        self._put("lp/gpuprov/fakegpu.py", FAKE_GPU)
        self._put("lp/lpc/cmd_plain.py", FAKE_PLAIN)
        self._put("lp/lpc/cmd_plainuser.py", FAKE_PLAIN_USER)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _put(self, rel, text):
        with open(os.path.join(self.tmp, *rel.split("/")), "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(text))

    def _rows(self):
        return gen.Scanner(self.tmp).scan().catalog()

    def _by_msg(self):
        return {r["message"]: r for r in self._rows() if r["where"][0].split(" ")[0].endswith(("fake.py", "fakeprov.py", "fakegpu.py"))}

    def test_templates_codes_and_fixes(self):
        m = self._by_msg()
        self.assertEqual(m["say what to do"]["exit"], "usage")
        self.assertEqual(m["say what to do"]["fix"], "lpc fake --help")                      # module constant hint
        self.assertEqual(m["say what to do"]["command"], "lpc fake")
        self.assertEqual(m["no pack {name} here"]["exit"], "not_found")                      # f-string
        self.assertEqual({r["exit"] for r in self._rows() if r["message"] == "busy: {name} after {n}s"},
                         {"conflict", "timeout"})                                            # IfExp code + .format
        self.assertEqual(m["the API at {base} is not answering"]["exit"], "api_unavailable")  # % on a module constant
        self.assertEqual(m["bad size given"]["fix"], "pick 1..4")                            # helper followed in
        self.assertEqual(m["bad size given"]["where"], ["lp/lpc/cmd_fake.py run()"])
        self.assertNotIn("bad {what} given", m)                                              # not the helper's own template
        self.assertEqual(m["cannot read {name} now"]["exit"], "usage")                       # LpError code=CONST
        self.assertEqual(m["no space {name}"]["exit"], "not_found")                          # LpError subclass
        self.assertEqual(m["{who} left {value}% done"]["exit"], "error")                     # %(name)s, %d and %%

    def test_plain_exceptions_follow_their_catchers(self):
        sc = gen.Scanner(self.tmp).scan()
        got = {}
        for r in sc.catalog():
            if r["kind"] == "plain":
                got.setdefault(r["message"], set()).add((r["exit"], tuple(r["via"]), r["fix"], r["hint"]))
        self.assertIn(("conflict", (), gen.EXIT_FIXES["conflict"], False), got["this folder is shared already"])  # the `in msg` chain
        self.assertIn(("network", ("lpc plainuser",), "try later", True), got["this folder is shared already"])  # str(e) + hint
        self.assertIn("timeout", {e for e, *_ in got["the box did not answer in {a} s"]})
        self.assertIn("error", {e for e, *_ in got["role is viewer or full"]})
        self.assertNotIn("inner words {a}", got)                                              # shown inside another message
        self.assertEqual(sc.inside, 1)
        self.assertEqual(sc.uncaught, [])
        page = gen.render(self.tmp)[0]
        line = [x for x in page.splitlines() if x.startswith("| `this folder is shared already`")][0]
        self.assertIn("`conflict` 8<br>`network` 12 (lpc plainuser)", line)                # one table row, both codes

    def test_text_that_only_looks_like_a_raise_is_ignored(self):
        msgs = {r["message"] for r in self._rows()}
        self.assertNotIn("only in a docstring", msgs)
        self.assertNotIn("inside a string", msgs)

    def test_passthrough_is_counted_not_listed(self):
        sc = gen.Scanner(self.tmp).scan()
        self.assertGreaterEqual(sc.passthrough, 1)
        self.assertFalse([r for r in sc.catalog() if r["message"] == "{name}"])

    def test_media_and_gpu_rows(self):
        m = self._by_msg()
        r = m["no Fakeprov key on this computer"]
        self.assertEqual((r["exit"], r["code"], r["command"]), ("missing_dependency", 9, "lpc gen (own key: fakeprov)"))
        self.assertIn("lpc keys add", r["fix"])                                              # contract HINTS, said the lpc way
        self.assertNotRegex(r["fix"], r"(?<![\w])lp keys")
        q = m["Fakeprov is out of credit for {p}"]
        self.assertEqual((q["exit"], q["fix"]), ("limit", "top up at fakeprov"))
        g = m["no {gpu} offer right now"]
        self.assertEqual((g["exit"], g["command"]), ("conflict", "lpc gpu (provider: fakegpu)"))  # cmd_gpu's _MAP for 8

    def test_check_notices_a_changed_message(self):
        self.assertEqual(gen.main(["--root", self.tmp, "--write"]), 0)
        self.assertEqual(gen.main(["--root", self.tmp, "--check"]), 0)
        page = _read(os.path.join(self.tmp, "docs", "lpc", "errors.md"))
        self.assertIn("`say what to do`", page)
        self._put("lp/lpc/cmd_fake.py", FAKE_CMD.replace("say what to do", "say what you want"))
        self.assertEqual(gen.main(["--root", self.tmp, "--check"]), 1)
        rc, _o, err = _run([TOOL, "--root", self.tmp, "--check"])
        self.assertEqual(rc, 1)
        self.assertIn("out of date", err)


class Links(unittest.TestCase):
    def test_troubleshooting_links_the_catalog(self):
        self.assertIn("(errors.md)", _read(os.path.join(DOCS, "troubleshooting.md")))

    def test_index_lists_the_catalog(self):
        self.assertIn("| [errors.md](errors.md) |", _read(os.path.join(DOCS, "README.md")))

    def test_catalog_links_resolve(self):
        page = _read(PAGE)
        for target in re.findall(r"\]\(([\w.-]+\.md)\)", page):
            self.assertTrue(os.path.isfile(os.path.join(DOCS, target)), target)
        anchors = set(re.findall(r"\]\(#([^)]+)\)", page))
        heads = {re.sub(r"[^a-z0-9 _-]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^## (.+)$", page, re.M)}
        self.assertTrue(anchors)
        self.assertEqual(anchors - heads, set())


class RealCommands(unittest.TestCase):
    """The real router, offline, --json: its error is a catalog row (same command, exit name and number)."""

    def _check(self, command, args):
        rc, o, err = _run(["-m", "lp.lpc.main"] + args + ["--json"])
        self.assertTrue(o.strip(), err)
        d = json.loads(o.strip().splitlines()[-1])
        self.assertFalse(d["ok"], d)
        e = d["error"]
        self.assertEqual(rc, d["exit_code"])
        self.assertEqual(rc, OUT.CODE[e["code"]])
        hits = [r for r in rows() if r["command"] == command and r["exit"] == e["code"]
                and _template_rx(r["message"]).fullmatch(e["message"])]
        self.assertTrue(hits, "no catalog row for %s: %r (%s)" % (command, e["message"], e["code"]))
        if e.get("hint"):
            self.assertIn(e["hint"], [h["fix"] for h in hits])

    def test_agent_help_bad_option(self):
        self._check("lpc agent-help", ["agent-help", "--bogus"])

    def test_doctor_bad_option(self):
        self._check("lpc doctor", ["doctor", "--bogus"])

    def test_gen_without_kind(self):
        self._check("lpc gen", ["gen"])


if __name__ == "__main__":
    unittest.main()
