"""lpc's shell completions (bash, zsh, fish, PowerShell) and man page come from ONE table in
install/distros/completions/gen.py. These tests check: the committed files equal what gen.py makes (no drift), the table
covers the router's commands, every file parses in its shell, and completing in the REAL shell offers the commands,
subcommands, option values, and folders (not files) for folder arguments. A shell that is not installed is skipped;
the man page renders with mandoc or man -l when one is there.

    python3 -m unittest tests.test_lpc_completions -v
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMP = os.path.join(ROOT, "install", "distros", "completions")
GEN = os.path.join(COMP, "gen.py")
BASH_FILE = os.path.join(COMP, "lpc.bash")
ZSH_FILE = os.path.join(COMP, "_lpc")
FISH_FILE = os.path.join(COMP, "lpc.fish")
PS_FILE = os.path.join(COMP, "lpc.ps1")
MAN_FILE = os.path.join(ROOT, "docs", "lpc", "man", "lpc.1")

# what the brief (release-window/LPC-BRIEF.md) and lp/lpc/main.py COMMANDS promise
REQUIRED = ("hub", "code", "creative", "gpu", "deploy", "push", "share", "connect", "gen", "doctor", "update", "stop",
            "version", "login", "logout", "whoami", "init", "spaces", "note", "agent-help", "mail")
REQUIRED_SUBS = {"gen": {"image", "video"}, "connect": {"cloudflare", "github"},
                 "spaces": {"ls", "open", "search", "new"}, "note": {"ls", "read", "new", "search"}}


def load_gen():
    spec = importlib.util.spec_from_file_location("lpc_completions_gen", GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = load_gen()


def run(cmd, cwd=None, timeout=60, **kw):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, **kw)


class Folder(unittest.TestCase):
    """A scratch folder with two sub-folders and a file, the place completions run in."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-comp-")
        os.mkdir(os.path.join(self.tmp, "srcdir"))
        os.mkdir(os.path.join(self.tmp, "docsdir"))
        with open(os.path.join(self.tmp, "notes.txt"), "w") as f:
            f.write("x\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ the table + drift
class Table(unittest.TestCase):
    def test_committed_files_equal_generated(self):
        for rel, text in gen.render().items():
            with open(os.path.join(ROOT, rel), "rb") as f:
                self.assertEqual(f.read().decode("utf-8"), text, "%s drifted: run python3 %s" % (rel, os.path.relpath(GEN, ROOT)))

    def test_check_mode(self):
        r = run([sys.executable, GEN, "--check"], cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        # --check finds drift in a copy where one file is changed
        tmp = tempfile.mkdtemp(prefix="lpc-comp-root-")
        try:
            r = run([sys.executable, GEN, "--root", tmp], cwd=ROOT)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(run([sys.executable, GEN, "--root", tmp, "--check"]).returncode, 0)
            with open(os.path.join(tmp, gen.OUTPUTS["bash"]), "a") as f:
                f.write("# hand edit\n")
            r = run([sys.executable, GEN, "--root", tmp, "--check"])
            self.assertEqual(r.returncode, 1)
            self.assertIn("lpc.bash", r.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_generation_is_deterministic(self):
        self.assertEqual(gen.render(), gen.render())

    def test_required_commands_and_subcommands(self):
        names = gen.names()
        for n in REQUIRED:
            self.assertIn(n, names)
        for c, subs in REQUIRED_SUBS.items():
            got = {s["name"] for s in gen.command(c)["subs"]}
            self.assertTrue(subs <= got, "%s: missing %s" % (c, subs - got))

    def test_router_commands_are_in_the_table(self):
        """When lp/lpc/main.py is in this tree (M0), every command it routes must be in the table."""
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import main as lpc_main
        except Exception:
            self.skipTest("lp/lpc/main.py is not in this tree yet (M0 brings it)")
        finally:
            sys.path.remove(ROOT)
        missing = [c for c in getattr(lpc_main, "COMMANDS", ()) if c not in gen.names()]
        self.assertEqual(missing, [], "add these to install/distros/completions/gen.py and rerun it")

    def test_agent_help_flags_are_in_the_table(self):
        """Every flag and subcommand `lpc agent-help` (lp/lpc/spec.py, M14b) documents is completed too."""
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import spec
        except Exception:
            self.skipTest("lp/lpc/spec.py is not in this tree yet (M14b brings it)")
        finally:
            sys.path.remove(ROOT)
        glob = set(gen.all_flags(gen.GLOBAL_OPTS + gen.TOP_ONLY_OPTS))
        problems = []
        for name in spec.registered():
            sp = spec.get(name) or {}
            if name not in gen.names():
                problems.append("command %s" % name)
                continue
            c = gen.command(name)
            ours = glob | set(gen.all_flags(c["opts"])) | {f for s in c["subs"] for f in gen.all_flags(s["opts"])}
            for o in sp.get("options") or []:
                for tok in o["flag"].replace(",", " ").replace("|", " ").split():
                    # a bare -- (lpc gpu ... -- COMMAND) ends the options; it is not a flag to complete
                    if tok.startswith("-") and tok != "--" and tok not in ours:
                        problems.append("%s %s" % (name, tok))
            for sub in (sp.get("subcommands") or {}):
                first_words = set(c["args"][0]["kind"]) if c["args"] and isinstance(c["args"][0]["kind"], tuple) else set()
                sub = sub.split()[0]      # "own ls" (lpc keys own ls): the first word is the subcommand
                if sub not in {s["name"] for s in c["subs"]} and sub not in first_words:   # gpu: ls/stop/... share GPU's slot
                    problems.append("%s %s" % (name, sub))
        self.assertEqual(problems, [], "add these to install/distros/completions/gen.py and rerun it")

    def _real_help(self, words):
        """The real `lpc WORDS --help` (argparse-based commands only; None for hand-rolled ones)."""
        env = dict(os.environ, LP_HOME=tempfile.mkdtemp(prefix="lpc-comp-home-"), LPC_OFFLINE="1", LPC_NO_BROWSER="1")
        try:
            r = run([sys.executable, "-m", "lp.lpc.main"] + words + ["--help"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL)
        finally:
            shutil.rmtree(env["LP_HOME"], ignore_errors=True)
        if not r.stdout.startswith("usage: lpc"):
            return None
        import re
        text = r.stdout
        for head in ("\noptions:", "\noptional arguments:"):   # Python 3.10+ / 3.9 argparse
            if head in text:
                text = text.split(head, 1)[-1]
                break
        return set(re.findall(r"(?<![\w-])(--?[A-Za-z][\w-]*)", text))

    def test_table_matches_argparse_where_the_flags_go(self):
        """For every argparse-based command and subcommand, the flags the real `--help` lists are completed at that
        level, and the flags the table offers there are accepted there (no `lpc gen --model` before `image`)."""
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import main as _m  # noqa: F401
        except Exception:
            self.skipTest("lp/lpc/main.py is not in this tree yet")
        finally:
            sys.path.remove(ROOT)
        glob = set(gen.all_flags(gen.GLOBAL_OPTS))
        # flags a command takes anywhere and strips before argparse sees them (cmd_spaces.strip_flags, cmd_note)
        stripped = {"spaces": {"--offline"}, "note": {"--offline"}}
        problems, checked = [], 0
        for c, s, node in gen.contexts():
            words = [c["name"]] + ([s["name"]] if s else [])
            real = self._real_help(words)
            if real is None:
                continue
            checked += 1
            ours = set(gen.all_flags(gen.offered_opts(c, s)))
            problems += ["%s: real %s not completed" % (" ".join(words), f) for f in sorted(real - ours - glob)]
            problems += ["%s: offers %s, which the CLI rejects there" % (" ".join(words), f) for f in sorted(ours - real - stripped.get(c["name"], set()))]
        self.assertGreater(checked, 10)
        self.maxDiff = None
        self.assertEqual(problems, [], "fix install/distros/completions/gen.py and rerun it")

    def test_gen_options_only_after_image_or_video(self):
        self.assertEqual(gen.command("gen")["opts"], [])
        for s in gen.command("gen")["subs"]:
            self.assertIn("--model", gen.all_flags(s["opts"]))

    def test_exit_codes_match_lpc_out(self):
        """The man page's EXIT STATUS is lp/lpc/out.py EXIT (code numbers and names; the wording is the man page's)."""
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import out
        except Exception:
            self.skipTest("lp/lpc/out.py is not in this tree yet")
        finally:
            sys.path.remove(ROOT)
        real = sorted({code for code, _m in out.EXIT.values()})
        self.assertEqual(sorted(code for code, _m in gen.EXIT_CODES), real)

    def test_environment_variables_exist_in_lpc(self):
        """Every variable in the man page's ENVIRONMENT is read somewhere in lp/ (the code is the source of truth)."""
        src = os.path.join(ROOT, "lp")
        if not os.path.isdir(os.path.join(src, "lpc")):
            self.skipTest("lp/lpc is not in this tree yet")
        text = []
        for d, _dirs, files in os.walk(src):
            for f in files:
                if f.endswith(".py"):
                    with open(os.path.join(d, f), encoding="utf-8", errors="replace") as fh:
                        text.append(fh.read())
        text = "\n".join(text)
        missing = [name for name, _m in gen.ENVIRONMENT if ('"%s"' % name) not in text and ("'%s'" % name) not in text]
        self.assertEqual(missing, [])

    def test_folder_arguments_complete_folders(self):
        for c in ("hub", "code", "creative", "deploy", "push", "share", "init", "stop"):
            self.assertEqual(gen.command(c)["args"][0]["kind"], "dir", c)

    def test_powershell_dictionaries_use_psbase(self):
        """In PowerShell $dict.Keys reads the KEY named keys when there is one (lpc keys), so `lpc <Tab>` offered one
        hashtable instead of the commands. The completer's dictionaries reach .Keys/.Count through .PSBase (checked here
        too, where pwsh may be missing)."""
        text = gen.render()[gen.OUTPUTS["powershell"]]
        self.assertIn("'keys' = @{", text)
        self.assertEqual(re.findall(r"(?:\$commands|\.Subs)\.(?:Keys|Count|Values)\b", text), [])

    def test_files_are_ascii(self):
        """Windows PowerShell 5.1 reads a BOM-less script as the ANSI code page: keep every file ASCII."""
        for rel, text in gen.render().items():
            text.encode("ascii")
            self.assertNotIn("\r", text, rel)

    def test_every_command_is_in_every_file(self):
        files = gen.render()
        for c in gen.COMMANDS:
            for rel, text in files.items():
                word = c["name"].replace("-", "\\-") if rel.endswith(".1") else c["name"]
                self.assertIn(word, text, "%s missing from %s" % (c["name"], rel))
                for s in c["subs"]:
                    self.assertIn(s["name"].replace("-", "\\-") if rel.endswith(".1") else s["name"], text)

    def test_no_secrets_or_private_hosts(self):
        import re
        for rel, text in gen.render().items():
            self.assertNotIn("lpk_", text, "%s mentions lpk_" % rel)
            self.assertEqual(banned_words.found(text), [], rel)
            # an sk-... key, not a word ending in "sk" such as --ask-stop
            self.assertIsNone(re.search(r"(?<![\w-])sk-[A-Za-z0-9_-]{8,}", text), "%s has an sk- key" % rel)

    def test_gpu_rent_options_only_without_a_subcommand(self):
        """lpc gpu's own options are for renting; lpc gpu ls/stop/ssh/sync/prices/connect reject them (argparse per sub)."""
        g = gen.command("gpu")
        self.assertTrue(g["own_opts"])
        self.assertIn("--max-price", gen.all_flags(gen.offered_opts(g)))
        for s in g["subs"]:
            self.assertNotIn("--max-price", gen.all_flags(gen.offered_opts(g, s)), s["name"])
        self.assertEqual(gen.usage(g), "lpc gpu [GPU | ls|stop|ssh|sync|prices|connect]")
        # the default (lpc note --space S ls) still passes the command's options down
        n = gen.command("note")
        self.assertIn("--space", gen.all_flags(gen.offered_opts(n, n["subs"][0])))


# ------------------------------------------------------------------------------------------------ bash
BASH_DRIVER = r'''
source "$1"; shift
COMP_WORDS=("$@"); COMP_CWORD=$((${#COMP_WORDS[@]} - 1))
_lpc
for w in "${COMPREPLY[@]}"; do printf '%s\n' "$w"; done
'''


def find_bash():
    """bash to run the completion in. On Windows not System32/bash.exe (the WSL launcher: it fails when no Linux distro is
    installed) but Git for Windows' bash (Git Bash), where lpc.bash is sourced by people who use lpc from Git Bash."""
    if sys.platform != "win32":
        return shutil.which("bash")
    found = []
    git = shutil.which("git")
    if git:                                     # <Git>/cmd/git.exe -> <Git>/bin/bash.exe
        top = os.path.dirname(os.path.dirname(git))
        found += [os.path.join(top, "bin", "bash.exe"), os.path.join(top, "usr", "bin", "bash.exe")]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        low = d.lower()
        if d and "system32" not in low and "windowsapps" not in low:
            found.append(os.path.join(d, "bash.exe"))
    return next((b for b in found if os.path.isfile(b)), None)


BASH = find_bash()


@unittest.skipUnless(BASH, "bash is not installed")
class Bash(Folder):
    def complete(self, *words):
        r = run([BASH, "--norc", "--noprofile", "-c", BASH_DRIVER, "x", BASH_FILE, "lpc"] + list(words), cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        return set(x.rstrip("/") for x in r.stdout.splitlines())

    def test_syntax(self):
        r = run([BASH, "-n", BASH_FILE])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_registers_for_lpc(self):
        r = run([BASH, "--norc", "--noprofile", "-c", 'source "$1"; complete -p lpc', "x", BASH_FILE])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-F _lpc", r.stdout)

    def test_commands_and_folders_first(self):
        got = self.complete("")
        self.assertTrue(set(REQUIRED) <= got, set(REQUIRED) - got)
        self.assertIn("srcdir", got)
        self.assertNotIn("notes.txt", got)
        self.assertEqual(self.complete("co"), {"code", "connect"})

    def test_folder_argument_offers_folders_only(self):
        for cmd in ("code", "creative", "deploy", "push", "share", "init", "stop"):
            self.assertEqual(self.complete(cmd, ""), {"srcdir", "docsdir"}, cmd)
        self.assertEqual(self.complete("code", "sr"), {"srcdir"})
        self.assertEqual(self.complete("spaces", "new", "x", "--path", ""), {"srcdir", "docsdir"})

    def test_file_option_offers_files(self):
        self.assertIn("notes.txt", self.complete("gen", "image", "-o", ""))
        self.assertIn("notes.txt", self.complete("note", "new", "t", "--file", ""))

    def test_subcommands(self):
        self.assertEqual(self.complete("gen", ""), {"image", "video"})
        self.assertEqual(self.complete("connect", ""), {"cloudflare", "github", "ls", "rm", "vast", "runpod", "lambda", "tensordock"})
        self.assertTrue({"ls", "open", "search", "new"} <= self.complete("spaces", ""))
        self.assertTrue({"ls", "read", "new", "edit", "search", "comment"} <= self.complete("note", ""))
        self.assertEqual(self.complete("note", "--space", "main", "se"), {"search"})   # option values are skipped
        self.assertEqual(self.complete("connect", "github", ""), set())

    def test_options_and_values(self):
        self.assertTrue({"--json", "--yes", "--no-input", "--no-open", "--version"} <= self.complete("--"))
        got = self.complete("gen", "video", "--")
        self.assertTrue({"--seconds", "--start", "--model", "--output", "--json"} <= got)
        self.assertNotIn("--seconds", self.complete("gen", "image", "--"))
        self.assertEqual(self.complete("stop", "--kind", ""), set(gen.STOP_KINDS))
        self.assertEqual(self.complete("note", "comment", "n", "t", "--kind", "i"), {"issue"})
        self.assertEqual(self.complete("gpu", "RTX40"), {"RTX4090"})
        self.assertEqual(self.complete("srcdir", "--j"), {"--json"})   # lpc DIR: the hub

    def test_options_where_the_cli_takes_them(self):
        """Review fixes: gen's options only after image/video, creative's own flags, login/init's --no-browser alias,
        connect rm's names, mail's subcommands and per-subcommand flags."""
        self.assertNotIn("--model", self.complete("gen", "--"))
        self.assertIn("--model", self.complete("gen", "image", "--"))
        self.assertTrue({"--port", "--status", "--stop"} <= self.complete("creative", "--"))
        self.assertEqual(self.complete("login", "--no-b"), {"--no-browser"})
        self.assertEqual(self.complete("init", "--no-b"), {"--no-browser"})
        self.assertEqual(self.complete("connect", "rm", ""), {"cloudflare", "github"})
        self.assertTrue({"open", "add", "ls", "read", "search", "send", "draft"} <= self.complete("mail", ""))
        self.assertTrue({"--dry-run", "--to", "--attach", "--account"} <= self.complete("mail", "send", "--"))
        self.assertEqual(self.complete("mail", "add", "--oauth", ""), {"google", "microsoft"})
        self.assertIn("notes.txt", self.complete("mail", "send", "--attach", ""))
        self.assertTrue({"--private", "--public", "--message"} <= self.complete("push", "--"))
        self.assertIn("--list", self.complete("tool", "--"))

    def test_gpu_share_connect_follow_the_cli(self):
        """Regen on the combined tree (release/lpc-1.1.0 + hub): M5 gpu subcommands and rent flags, M7 share's
        people/role flags, connect --allow-delete."""
        got = self.complete("gpu", "")
        self.assertTrue({"ls", "stop", "ssh", "prices", "connect", "RTX4090", "any"} <= got, got)
        self.assertTrue({"--provider", "--max-price", "--hours", "--idle", "--no-idle-stop", "--image", "--disk",
                         "--open", "--keep"} <= self.complete("gpu", "RTX4090", "--"))
        self.assertEqual(self.complete("gpu", "--provider", ""), {"vast", "pool"})
        self.assertEqual(self.complete("gpu", "--image", "c"), {"cuda"})
        self.assertEqual(self.complete("gpu", "RTX4090", ""), set())      # after the card only options follow
        ls = self.complete("gpu", "ls", "--")
        self.assertIn("--all", ls)
        self.assertNotIn("--max-price", ls)
        self.assertIn("--ask-stop", self.complete("gpu", "ssh", "g", "--"))
        self.assertEqual(self.complete("gpu", "prices", "--provider", ""), {"vast", "pool"})
        self.assertEqual(self.complete("gpu", "prices", "H1"), {"H100"})
        self.assertEqual(self.complete("gpu", "connect", ""), {"vast", "runpod", "lambda", "tensordock"})
        self.assertEqual(self.complete("gpu", "--hours", "2", "L"), {"L40S", "L4"})   # option values are skipped
        self.assertEqual(self.complete("gpu", "--hours", "2", "l"), {"ls"})
        self.assertIn("--no-check", self.complete("gpu", "connect", "vast", "--"))
        self.assertTrue({"--role", "--name", "--stop", "--people", "--approve", "--kick", "--invite"}
                        <= self.complete("share", "--"))
        self.assertEqual(self.complete("share", "--role", ""), {"viewer", "developer", "full"})
        self.assertEqual(self.complete("share", "--invite", "d"), {"developer"})
        self.assertIn("--allow-delete", self.complete("connect", "github", "--"))

    def test_free_text_offers_nothing(self):
        self.assertEqual(self.complete("gen", "image", ""), set())
        self.assertEqual(self.complete("share", "--domain", ""), set())
        self.assertEqual(self.complete("gpu", "--", ""), set())


# ------------------------------------------------------------------------------------------------ zsh
# Drives a real interactive zsh in a pty (zsh/zpty), presses TAB and prints every match compadd was given
# (the zsh-capture-completion technique). The matches of _path_files include the files it filters later, so the
# folder checks below look for the folders being there, not for files being absent.
ZSH_CAPTURE = r'''
zmodload zsh/zpty || exit 3
zpty z env TERM=xterm zsh -f -i
local line
zpty -w z "fpath=($1 \$fpath); autoload -Uz compinit; compinit -u -D"
zpty -w z "bindkey '^I' complete-word"
zpty -w z 'null-line () { echo -E - $'"'"'\0'"'"' }'
zpty -w z "compprefuncs=( null-line )"
zpty -w z "comppostfuncs=( null-line exit )"
zpty -w z "zstyle ':completion:*' list-grouped false"
zpty -w z "zstyle ':completion:*' insert-tab false"
zpty -w z 'compadd () {
  if [[ ${@[1,(i)(-|--)]} == *-(O|A|D)\ * ]]; then builtin compadd "$@"; return $?; fi
  typeset -a __hits; builtin compadd -A __hits "$@"; local r=$?
  local h; for h in $__hits; do echo -E - "<HIT>$h"; done
  return r
}'
zpty -w z "$2"$'\t'
integer tog=0
while zpty -r z; do :; done | while IFS= read -r line; do
  if [[ $line == *$'\0\r' ]]; then (( tog++ )) && return 0 || continue; fi
  (( tog )) && [[ $line == *'<HIT>'* ]] && echo -E - "${${line##*<HIT>}%$'\r'}"
done
'''


@unittest.skipUnless(shutil.which("zsh"), "zsh is not installed")
class Zsh(Folder):
    def complete(self, line):
        script = os.path.join(self.tmp, "capture.zsh")
        with open(script, "w") as f:
            f.write(ZSH_CAPTURE)
        try:
            r = run(["zsh", "-f", script, COMP, line], cwd=self.tmp, timeout=40)
        except subprocess.TimeoutExpired:
            self.skipTest("zsh pty capture did not finish here")
        if r.returncode == 3:
            self.skipTest("zsh/zpty is not available")
        return set(x.rstrip("/") for x in r.stdout.splitlines() if x)

    def test_syntax(self):
        r = run(["zsh", "-n", ZSH_FILE])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_loads_in_compinit(self):
        """Sourced after compinit it registers itself (compdef); autoloaded from $fpath it is _lpc."""
        home = self.tmp
        r = run(["zsh", "-f", "-c",
                 'autoload -Uz compinit; compinit -u -D -d "$2/zcd"; source "$1"; print -r -- "$_comps[lpc]"; '
                 'whence -w _lpc_cmd_gen _lpc_commands', "x", ZSH_FILE, home])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("_lpc", r.stdout.splitlines()[0])
        self.assertIn("_lpc_cmd_gen: function", r.stdout)
        r = run(["zsh", "-f", "-c", 'fpath=("$1" $fpath); autoload -Uz compinit; compinit -u -D -d "$2/zcd2"; '
                 'print -r -- "$_comps[lpc]"', "x", COMP, home])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "_lpc")

    def test_completion_in_a_real_zsh(self):
        got = self.complete("lpc co")
        if not got:
            self.skipTest("zsh pty capture returned nothing here")
        self.assertEqual(got, {"code", "connect"})
        self.assertTrue({"srcdir", "docsdir", "gen", "spaces"} <= self.complete("lpc "))
        self.assertEqual(self.complete("lpc gen "), {"image", "video"})
        self.assertEqual(self.complete("lpc connect "), {"cloudflare", "github", "ls", "rm", "vast", "runpod", "lambda", "tensordock"})
        self.assertTrue({"srcdir", "docsdir"} <= self.complete("lpc code "))
        self.assertTrue({"srcdir", "docsdir"} <= self.complete("lpc spaces new x --path "))
        self.assertEqual(self.complete("lpc stop --kind "), set(gen.STOP_KINDS))
        self.assertEqual(self.complete("lpc note comment n t --kind "), {"comment", "issue", "fix", "run"})
        self.assertTrue({"--seconds", "--start"} <= self.complete("lpc gen video --s"))
        self.assertNotIn("--seconds", self.complete("lpc gen image --s"))
        self.assertNotIn("--model", self.complete("lpc gen --"))
        self.assertIn("--model", self.complete("lpc gen image --"))
        self.assertTrue({"--port", "--status", "--stop"} <= self.complete("lpc creative --"))
        self.assertEqual(self.complete("lpc mail add --oauth "), {"google", "microsoft"})
        self.assertEqual(self.complete("lpc login --no-b"), {"--no-browser"})

    def test_gpu_and_share(self):
        got = self.complete("lpc gpu ")
        if not got:
            self.skipTest("zsh pty capture returned nothing here")
        self.assertTrue({"ls", "stop", "ssh", "prices", "connect", "RTX4090", "any"} <= got, got)
        self.assertIn("--max-price", self.complete("lpc gpu RTX4090 --"))
        self.assertIn("--max-price", self.complete("lpc gpu --"))
        ls = self.complete("lpc gpu ls --")
        self.assertIn("--all", ls)
        self.assertNotIn("--max-price", ls)
        self.assertEqual(self.complete("lpc gpu --provider "), {"vast", "pool"})
        self.assertEqual(self.complete("lpc gpu connect "), {"vast", "runpod", "lambda", "tensordock"})
        self.assertEqual(self.complete("lpc share --role "), {"viewer", "developer", "full"})


# ------------------------------------------------------------------------------------------------ fish
@unittest.skipUnless(shutil.which("fish"), "fish is not installed")
class Fish(Folder):
    def complete(self, line):
        r = run(["fish", "--no-config", "-c", 'source $argv[1]; complete -C"$argv[2]"', FISH_FILE, line], cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        return set(x.split("\t")[0].rstrip("/") for x in r.stdout.splitlines() if x)

    def test_syntax(self):
        r = run(["fish", "--no-execute", FISH_FILE])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_completion(self):
        got = self.complete("lpc ")
        self.assertTrue(set(REQUIRED) <= got, set(REQUIRED) - got)
        self.assertIn("srcdir", got)
        self.assertNotIn("notes.txt", got)
        # fish 3.3 (Ubuntu 22.04) also returns fuzzy subsequence matches (doctor for "co"); newer fish does not
        self.assertEqual({x for x in self.complete("lpc co") if x.startswith("co")}, {"code", "connect"})
        self.assertEqual(self.complete("lpc gen "), {"image", "video"})
        self.assertEqual(self.complete("lpc connect "), {"cloudflare", "github", "ls", "rm", "vast", "runpod", "lambda", "tensordock"})
        self.assertEqual(self.complete("lpc code "), {"srcdir", "docsdir"})
        self.assertEqual(self.complete("lpc spaces new x --path "), {"srcdir", "docsdir"})
        self.assertIn("notes.txt", self.complete("lpc gen image -o "))
        self.assertEqual(self.complete("lpc stop --kind "), set(gen.STOP_KINDS))
        self.assertEqual(self.complete("lpc note --space main se"), {"search"})
        self.assertTrue({"--seconds", "--start"} <= self.complete("lpc gen video --s"))
        self.assertNotIn("--seconds", self.complete("lpc gen image --s"))
        self.assertNotIn("--model", self.complete("lpc gen --"))
        self.assertIn("--model", self.complete("lpc gen image --"))
        self.assertTrue({"--port", "--status", "--stop"} <= self.complete("lpc creative --"))
        self.assertEqual(self.complete("lpc mail add --oauth "), {"google", "microsoft"})
        self.assertEqual(self.complete("lpc login --no-b"), {"--no-browser"})
        self.assertEqual(self.complete("lpc gen image "), set())

    def test_gpu_and_share(self):
        got = self.complete("lpc gpu ")
        self.assertTrue({"ls", "stop", "ssh", "prices", "connect", "RTX4090", "any"} <= got, got)
        self.assertIn("--max-price", self.complete("lpc gpu RTX4090 --"))
        self.assertIn("--max-price", self.complete("lpc gpu --"))
        ls = self.complete("lpc gpu ls --")
        self.assertIn("--all", ls)
        self.assertNotIn("--max-price", ls)
        self.assertEqual(self.complete("lpc gpu --provider "), {"vast", "pool"})
        self.assertEqual(self.complete("lpc gpu connect "), {"vast", "runpod", "lambda", "tensordock"})
        self.assertEqual(self.complete("lpc share --role "), {"viewer", "developer", "full"})


# ------------------------------------------------------------------------------------------------ PowerShell
PWSH = shutil.which("pwsh") or shutil.which("powershell")


@unittest.skipUnless(PWSH, "PowerShell is not installed")
class PowerShell(Folder):
    def complete(self, line):
        # the file and the line go in the environment: -Command joins extra arguments into its text (trailing spaces lost)
        script = ('. $env:LPC_PS_FILE; $line = $env:LPC_PS_LINE; '
                  '$r = TabExpansion2 -inputScript $line -cursorColumn $line.Length; '
                  'foreach ($m in $r.CompletionMatches) { $m.CompletionText }')
        r = run([PWSH, "-NoProfile", "-NonInteractive", "-Command", script], cwd=self.tmp,
                env=dict(os.environ, LPC_PS_FILE=PS_FILE, LPC_PS_LINE=line))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = set()
        for x in r.stdout.splitlines():
            x = x.strip().strip("'")
            x = x[2:] if x.startswith(("./", ".\\")) else x
            if x:
                out.add(x.rstrip("/\\"))
        return out

    def test_parses(self):
        script = ('$e = $null; $t = $null; [void][System.Management.Automation.Language.Parser]::ParseFile($env:LPC_PS_FILE, [ref]$t, [ref]$e); '
                  'if ($e.Count) { $e | ForEach-Object { $_.ToString() }; exit 1 }; "parsed"')
        r = run([PWSH, "-NoProfile", "-NonInteractive", "-Command", script], env=dict(os.environ, LPC_PS_FILE=PS_FILE))
        self.assertIn("parsed", r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_completion(self):
        got = self.complete("lpc ")
        self.assertTrue(set(REQUIRED) <= got, set(REQUIRED) - got)
        self.assertIn("srcdir", got)
        self.assertNotIn("notes.txt", got)
        self.assertEqual(self.complete("lpc co"), {"code", "connect"})
        self.assertEqual(self.complete("lpc gen "), {"image", "video"})
        self.assertEqual(self.complete("lpc connect "), {"cloudflare", "github", "ls", "rm", "vast", "runpod", "lambda", "tensordock"})
        self.assertEqual(self.complete("lpc code "), {"srcdir", "docsdir"})
        self.assertEqual(self.complete("lpc spaces new x --path "), {"srcdir", "docsdir"})
        self.assertIn("notes.txt", self.complete("lpc gen image -o "))
        self.assertEqual(self.complete("lpc stop --kind "), set(gen.STOP_KINDS))
        self.assertEqual(self.complete("lpc note --space main se"), {"search"})
        self.assertTrue({"--seconds", "--start"} <= self.complete("lpc gen video --s"))
        self.assertNotIn("--seconds", self.complete("lpc gen image --s"))
        self.assertNotIn("--model", self.complete("lpc gen --"))
        self.assertIn("--model", self.complete("lpc gen image --"))
        self.assertTrue({"--port", "--status", "--stop"} <= self.complete("lpc creative --"))
        self.assertEqual(self.complete("lpc mail add --oauth "), {"google", "microsoft"})
        self.assertEqual(self.complete("lpc login --no-b"), {"--no-browser"})

    def test_gpu_and_share(self):
        got = self.complete("lpc gpu ")
        self.assertTrue({"ls", "stop", "ssh", "prices", "connect", "RTX4090", "any"} <= got, got)
        self.assertIn("--max-price", self.complete("lpc gpu RTX4090 --"))
        self.assertIn("--max-price", self.complete("lpc gpu --"))
        ls = self.complete("lpc gpu ls --")
        self.assertIn("--all", ls)
        self.assertNotIn("--max-price", ls)
        self.assertEqual(self.complete("lpc gpu --provider "), {"vast", "pool"})
        self.assertEqual(self.complete("lpc gpu connect "), {"vast", "runpod", "lambda", "tensordock"})
        self.assertEqual(self.complete("lpc share --role "), {"viewer", "developer", "full"})


# ------------------------------------------------------------------------------------------------ man page
class ManPage(unittest.TestCase):
    def rendered(self):
        if shutil.which("mandoc"):
            r = run(["mandoc", "-T", "utf8", MAN_FILE])
        elif shutil.which("man") and sys.platform.startswith("linux"):
            r = run(["man", "-l", MAN_FILE], env=dict(os.environ, MANPAGER="cat", PAGER="cat", MANWIDTH="100"))
        else:
            self.skipTest("no mandoc or man -l here")
        self.assertEqual(r.returncode, 0, r.stderr)
        # strip overstrike bold/underline (x\bx, _\bx)
        out = r.stdout
        while "\b" in out:
            i = out.index("\b")
            out = out[:i - 1] + out[i + 1:]
        return out

    def test_lint_clean(self):
        if not shutil.which("mandoc"):
            self.skipTest("mandoc is not installed")
        r = run(["mandoc", "-T", "lint", "-W", "warning", MAN_FILE])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((r.stdout + r.stderr).strip(), "")

    def test_renders_every_section_and_command(self):
        out = self.rendered()
        for section in ("NAME", "SYNOPSIS", "DESCRIPTION", "COMMANDS", "OPTIONS", "EXIT STATUS", "ENVIRONMENT", "FILES",
                        "EXAMPLES", "SEE ALSO"):
            self.assertIn(section, out)
        for c in gen.COMMANDS:
            self.assertIn("lpc " + c["name"], out)
        for code, _m in gen.EXIT_CODES:
            self.assertRegex(out, r"(?m)^\s+%d\b" % code)
        self.assertIn("--json", out)
        self.assertIn("lpc gen image|video", out)

    def test_header(self):
        with open(MAN_FILE) as f:
            head = f.read().splitlines()[:2]
        self.assertTrue(head[0].startswith('.\\"'))
        self.assertTrue(head[1].startswith(".TH LPC 1 "))


if __name__ == "__main__":
    unittest.main()
