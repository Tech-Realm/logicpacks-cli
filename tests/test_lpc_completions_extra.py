"""lpc's Nushell (lpc.nu) and Elvish (lpc.elv) completions come from install/distros/completions/gen_extra.py, which
reads gen.py's ONE command table. These tests check: the committed files equal what gen_extra.py makes (no drift), gen.py's
own outputs are not touched, every command, subcommand and flag of the table (and of the real argparse CLI) is in both
files, the Nushell file loads in a real `nu` and `nu --ide-complete` offers the right words, and the Elvish file compiles
and completes in a real `elvish` (also through the real edit:completion:arg-completer in an interactive shell).
A shell that is not installed is skipped (LPC_NU / LPC_ELVISH may point at a binary).

    python3 -m unittest tests.test_lpc_completions_extra -v
"""
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMP = os.path.join(ROOT, "install", "distros", "completions")
GEN_EXTRA = os.path.join(COMP, "gen_extra.py")
GEN = os.path.join(COMP, "gen.py")
NU_FILE = os.path.join(COMP, "lpc.nu")
ELV_FILE = os.path.join(COMP, "lpc.elv")
ELV_REGISTER = "set edit:completion:arg-completer[lpc] = $lpc-complete~"

REQUIRED = ("hub", "code", "creative", "gpu", "deploy", "push", "share", "connect", "gen", "doctor", "update", "stop",
            "version", "login", "logout", "whoami", "init", "spaces", "note", "agent-help", "mail")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


extra = load(GEN_EXTRA, "lpc_completions_gen_extra")
gen = extra.gen


def run(cmd, cwd=None, timeout=60, **kw):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, **kw)


def which(env, name):
    p = os.environ.get(env)
    if p and os.path.isfile(p) and os.access(p, os.X_OK):
        return p
    return shutil.which(name)


NU = which("LPC_NU", "nu")
ELVISH = which("LPC_ELVISH", "elvish")


def expected_nodes():
    """{command words: set of flags} for lpc and every command and subcommand, straight from gen.py's table."""
    out = {"lpc": set(gen.all_flags(gen.GLOBAL_OPTS + gen.TOP_ONLY_OPTS))}
    for c, s, _node in gen.contexts():
        words = "lpc " + c["name"] + (" " + s["name"] if s else "")
        out[words] = set(gen.all_flags(gen.GLOBAL_OPTS + gen.offered_opts(c, s)))
    return out


def nu_blocks(text):
    """{extern name: (flags, positional names)} parsed from lpc.nu's text."""
    blocks = {}
    for m in re.finditer(r'^export extern "([^"]+)" \[\n(.*?)^\]', text, re.M | re.S):
        flags, pos = set(), []
        for line in m.group(2).splitlines():
            sig = line.split("#", 1)[0].strip()
            fm = re.match(r"(--[\w-]+)(?:\((-\w)\))?", sig)
            if fm:
                flags.add(fm.group(1))
                if fm.group(2):
                    flags.add(fm.group(2))
            elif sig:
                pos.append(re.match(r"(?:\.\.\.)?(\w+)", sig).group(1))
        blocks[m.group(1)] = (flags, pos)
    return blocks


class Folder(unittest.TestCase):
    """A scratch folder with two sub-folders and a file, the place completions run in."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-compx-"))
        os.mkdir(os.path.join(self.tmp, "srcdir"))
        os.mkdir(os.path.join(self.tmp, "docsdir"))
        with open(os.path.join(self.tmp, "notes.txt"), "w") as f:
            f.write("x\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ drift + table
class Table(unittest.TestCase):
    def test_committed_files_equal_generated(self):
        for rel, text in extra.render().items():
            with open(os.path.join(ROOT, rel), "rb") as f:
                self.assertEqual(f.read().decode("utf-8"), text, "%s drifted: run python3 %s" % (rel, os.path.relpath(GEN_EXTRA, ROOT)))

    def test_check_mode(self):
        r = run([sys.executable, GEN_EXTRA, "--check"], cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        tmp = tempfile.mkdtemp(prefix="lpc-compx-root-")
        try:
            r = run([sys.executable, GEN_EXTRA, "--root", tmp])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(sorted(os.listdir(os.path.join(tmp, "install", "distros", "completions"))), ["lpc.elv", "lpc.nu"],
                             "gen_extra.py writes only its own two files")
            self.assertFalse(os.path.exists(os.path.join(tmp, "docs")))
            self.assertEqual(run([sys.executable, GEN_EXTRA, "--root", tmp, "--check"]).returncode, 0)
            for key in ("nushell", "elvish"):
                p = os.path.join(tmp, extra.OUTPUTS[key])
                with open(p, "a") as f:
                    f.write("# hand edit\n")
                r = run([sys.executable, GEN_EXTRA, "--root", tmp, "--check"])
                self.assertEqual(r.returncode, 1)
                self.assertIn(extra.OUTPUTS[key], r.stderr)
                run([sys.executable, GEN_EXTRA, "--root", tmp])
            os.remove(os.path.join(tmp, extra.OUTPUTS["nushell"]))
            self.assertEqual(run([sys.executable, GEN_EXTRA, "--root", tmp, "--check"]).returncode, 1)
            self.assertEqual(run([sys.executable, GEN_EXTRA, "--root"]).returncode, 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_generation_is_deterministic(self):
        self.assertEqual(extra.render(), extra.render())

    def test_gen_py_outputs_untouched(self):
        """gen.py's five outputs stay exactly what gen.py makes, and the two generators never write the same file."""
        self.assertEqual(set(extra.OUTPUTS.values()) & set(gen.OUTPUTS.values()), set())
        r = run([sys.executable, GEN, "--check"], cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("nushell", gen.GENERATORS)
        self.assertNotIn("elvish", gen.GENERATORS)

    def test_files_are_ascii_and_clean(self):
        for p in (NU_FILE, ELV_FILE):
            with open(p, "rb") as f:
                data = f.read()
            data.decode("ascii")
            self.assertNotIn(b"\r", data)
            self.assertTrue(data.endswith(b"\n"))
            self.assertEqual(banned_words.found(data.decode("utf-8", "replace")), [], p)
            self.assertIsNone(re.search(rb"\b(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16})", data), p)
            self.assertIn(b"gen_extra.py", data.split(b"\n", 3)[1], "header names the generator")


class NushellText(unittest.TestCase):
    """lpc.nu, read as text: every command, subcommand and flag of the table is in the right `export extern`."""

    def setUp(self):
        with open(NU_FILE) as f:
            self.text = f.read()
        self.blocks = nu_blocks(self.text)

    def test_every_command_subcommand_and_flag(self):
        want = expected_nodes()
        self.assertEqual(set(self.blocks), set(want))
        for name in REQUIRED:
            self.assertIn("lpc " + name, self.blocks)
        for words, flags in want.items():
            self.assertEqual(self.blocks[words][0], flags, words)

    def test_positionals_follow_the_table(self):
        self.assertEqual(self.blocks["lpc"][1], ["dir"])
        for c, s, node in gen.contexts():
            words = "lpc " + c["name"] + (" " + s["name"] if s else "")
            self.assertEqual(self.blocks[words][1], [extra.nu_ident(a["name"]) for a in node["args"]], words)
        self.assertIn("dir?: directory", self.text)
        self.assertRegex(self.text, r'\.\.\.prompt: string')
        self.assertRegex(self.text, r'--output\(-o\): path')

    def test_word_lists_have_completers(self):
        defs = dict(re.findall(r'^def "(nu-complete lpc [^"]+)" \[\] \{ \[(.*)\] \}$', self.text, re.M))
        used = set(re.findall(r'@"(nu-complete lpc [^"]+)"', self.text))
        self.assertEqual(used, set(defs))
        lists = {tuple(re.findall(r'"([^"]*)"', v)) for v in defs.values()}
        self.assertIn(tuple(gen.STOP_KINDS), lists)
        self.assertIn(gen.GPUS + ("any",), lists)
        self.assertIn(tuple(gen.SHARE_ROLES), lists)

    def test_gpu_rent_options_only_without_a_subcommand(self):
        self.assertIn("--max-price", self.blocks["lpc gpu"][0])
        for s in gen.command("gpu")["subs"]:
            self.assertNotIn("--max-price", self.blocks["lpc gpu " + s["name"]][0])
        self.assertNotIn("--model", self.blocks["lpc gen"][0])
        self.assertIn("--model", self.blocks["lpc gen image"][0])
        self.assertIn("--space", self.blocks["lpc note ls"][0])      # note's options also work after its subcommands


class ElvishText(unittest.TestCase):
    def setUp(self):
        with open(ELV_FILE) as f:
            self.text = f.read()

    def test_registers_once(self):
        self.assertEqual(self.text.count(ELV_REGISTER), 1)
        self.assertTrue(self.text.rstrip().endswith(ELV_REGISTER))

    def test_every_command_subcommand_and_flag(self):
        for c in gen.COMMANDS:
            self.assertIn("&'%s'=[" % c["name"], self.text)
            for s in c["subs"]:
                self.assertIn("&'%s'=[" % s["name"], self.text)
        flags = set(re.findall(r"^\s+\['(-[^']*)' ", self.text, re.M))
        want = set().union(*expected_nodes().values())
        self.assertEqual(flags, want)


class RealCli(unittest.TestCase):
    """The flags the real argparse `lpc C [S] --help` lists are in the Nushell extern for that level."""

    def _real_help(self, words, home):
        env = dict(os.environ, LP_HOME=home, LPC_OFFLINE="1", LPC_NO_BROWSER="1")
        r = run([sys.executable, "-m", "lp.lpc.main"] + words + ["--help"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL)
        if not r.stdout.startswith("usage: lpc"):
            return None
        text = r.stdout
        for head in ("\noptions:", "\noptional arguments:"):      # Python 3.10+ / 3.9: only the flag list, not the prose
            if head in text:
                text = text.split(head, 1)[-1]
                break
        return set(re.findall(r"(?<![\w-])(--?[A-Za-z][\w-]*)", text))

    def test_real_help_flags_are_in_the_nu_externs(self):
        if not os.path.isfile(os.path.join(ROOT, "lp", "lpc", "main.py")):
            self.skipTest("lp/lpc/main.py is not in this tree")
        with open(NU_FILE) as f:
            blocks = nu_blocks(f.read())
        home = tempfile.mkdtemp(prefix="lpc-compx-home-")
        problems, checked = [], 0
        try:
            for c, s, _node in gen.contexts():
                words = [c["name"]] + ([s["name"]] if s else [])
                real = self._real_help(words, home)
                if real is None:
                    continue
                checked += 1
                ours = blocks["lpc " + " ".join(words)][0]
                problems += ["%s: %s" % (" ".join(words), f) for f in sorted(real - ours)]
        finally:
            shutil.rmtree(home, ignore_errors=True)
        self.assertGreater(checked, 10)
        self.assertEqual(problems, [], "real flags missing from lpc.nu: fix gen.py's table and rerun both generators")


# ------------------------------------------------------------------------------------------------ a real nu
@unittest.skipUnless(NU, "nu is not installed")
class Nushell(Folder):
    def nu(self, code, cwd=None):
        return run([NU, "-n", "--no-std-lib", "--commands", code], cwd=cwd or self.tmp)

    def test_parses_and_defines_every_extern(self):
        r = self.nu("source %s; scope commands | where name =~ '^lpc( |$)' | get name | to json -r" % json.dumps(NU_FILE))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(json.loads(r.stdout)), set(expected_nodes()))

    def test_signatures_in_nu(self):
        code = ("source %s; scope commands | where name =~ '^lpc( |$)' | each {|c| {name: $c.name, flags: ("
                "$c.signatures | values | first | where parameter_type in [switch named] | each {|p| "
                "[$'--($p.parameter_name)'] ++ (if $p.short_flag == null { [] } else { [$'-($p.short_flag)'] }) } | flatten)}}"
                " | to json -r") % json.dumps(NU_FILE)
        r = self.nu(code)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = {d["name"]: set(d["flags"]) for d in json.loads(r.stdout)}
        # nu gives every command --help(-h) itself and leaves it out of the listed signature
        self.assertEqual(got, {k: v - {"--help", "-h"} for k, v in expected_nodes().items()})

    def complete(self, line):
        """What `nu --ide-complete` offers at the end of LINE, with lpc.nu loaded (run in the scratch folder)."""
        with open(NU_FILE) as f:
            src = f.read()
        p = os.path.join(self.tmp, "probe.nu")
        with open(p, "w") as f:
            f.write(src + "\n" + line)
        try:
            r = run([NU, "-n", "--no-std-lib", "--ide-complete", str(len((src + "\n" + line).encode("utf-8"))), p], cwd=self.tmp)
        finally:
            os.remove(p)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1]).get("completions", [])
        return {g.rstrip("/\\") for g in got}

    def test_completion(self):
        got = self.complete("lpc ")
        self.assertTrue({"lpc " + n for n in REQUIRED} <= got, {"lpc " + n for n in REQUIRED} - got)
        self.assertIn("srcdir", got)
        self.assertNotIn("notes.txt", got)
        self.assertTrue({"lpc gen image", "lpc gen video"} <= self.complete("lpc gen "))
        self.assertEqual(self.complete("lpc code "), {"srcdir", "docsdir"})
        self.assertEqual(self.complete("lpc stop --kind "), set(gen.STOP_KINDS))
        self.assertEqual(self.complete("lpc mail add --oauth "), {"google", "microsoft"})
        self.assertEqual(self.complete("lpc login --no-b"), {"--no-browser"})
        self.assertIn("notes.txt", self.complete("lpc gen image -o "))
        self.assertTrue({"--seconds", "--start"} <= self.complete("lpc gen video --s"))
        self.assertNotIn("--seconds", self.complete("lpc gen image --s"))
        self.assertNotIn("--model", self.complete("lpc gen --"))

    def test_gpu_and_share(self):
        got = self.complete("lpc gpu ")
        self.assertTrue({"lpc gpu ls", "lpc gpu stop", "RTX4090", "any"} <= got, got)
        self.assertIn("--max-price", self.complete("lpc gpu --"))
        self.assertNotIn("--max-price", self.complete("lpc gpu ls --"))
        self.assertEqual(self.complete("lpc gpu --provider "), set(gen.GPU_PROVIDERS))
        self.assertEqual(self.complete("lpc share --role "), set(gen.SHARE_ROLES))

    def test_calls_pass_through_to_the_binary(self):
        """With the externs loaded, a real call (unknown words after --, numbers as text) still reaches the lpc binary."""
        bindir = os.path.join(self.tmp, "bin")
        os.mkdir(bindir)
        fake = os.path.join(bindir, "lpc")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nprintf '%s|' \"$@\"\n")
        os.chmod(fake, 0o755)
        code = ("$env.PATH = [%s] ++ $env.PATH; source %s; lpc gpu RTX4090 --hours 2 -- nvidia-smi -q"
                % (json.dumps(bindir), json.dumps(NU_FILE)))
        r = self.nu(code)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "gpu|RTX4090|--hours|2|--|nvidia-smi|-q|")


# ------------------------------------------------------------------------------------------------ a real elvish
def elv_testable():
    """lpc.elv with the registration into a plain map ($reg), so it runs outside an interactive shell."""
    with open(ELV_FILE) as f:
        text = f.read()
    return "var reg = [&]\n" + text.replace("edit:completion:arg-completer", "reg")


@unittest.skipUnless(ELVISH, "elvish is not installed")
class Elvish(Folder):
    def setUp(self):
        super().setUp()
        self.scripts = tempfile.mkdtemp(prefix="lpc-compx-elv-")      # outside the folder completions list
        self.addCleanup(shutil.rmtree, self.scripts, True)
        self.script = os.path.join(self.scripts, "testable.elv")
        with open(self.script, "w") as f:
            f.write(elv_testable())

    def test_compiles(self):
        r = run([ELVISH, "-norc", "-compileonly", self.script])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def elv(self, tail):
        """Run the testable lpc.elv plus TAIL as one script (names it defines are known when TAIL compiles)."""
        p = os.path.join(self.scripts, "run.elv")
        with open(p, "w") as f:
            f.write(elv_testable() + "\n" + tail + "\n")
        try:
            return run([ELVISH, "-norc", p], cwd=self.tmp)
        finally:
            os.remove(p)

    def complete(self, *words):
        args = " ".join("'%s'" % w.replace("'", "''") for w in words)
        r = self.elv("$reg[lpc] lpc %s | to-lines" % args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return {x.rstrip("/") for x in r.stdout.splitlines() if x}

    def test_completion(self):
        got = self.complete("")
        self.assertTrue(set(REQUIRED) <= got, set(REQUIRED) - got)
        self.assertIn("srcdir", got)
        self.assertNotIn("notes.txt", got)
        self.assertEqual(self.complete("gen", ""), {"image", "video"})
        self.assertEqual(self.complete("code", ""), {"srcdir", "docsdir"})
        self.assertEqual(self.complete("spaces", "new", "x", "--path", ""), {"srcdir", "docsdir"})
        self.assertIn("notes.txt", self.complete("gen", "image", "-o", ""))
        self.assertEqual(self.complete("stop", "--kind", ""), set(gen.STOP_KINDS))
        self.assertEqual(self.complete("note", "--space", "main", ""), {s["name"] for s in gen.command("note")["subs"]})
        self.assertIn("--seconds", self.complete("gen", "video", "--s"))
        self.assertNotIn("--seconds", self.complete("gen", "image", "--s"))
        self.assertNotIn("--model", self.complete("gen", "--"))
        self.assertEqual(self.complete("mail", "add", "--oauth", ""), {"google", "microsoft"})
        self.assertEqual(self.complete("connect", ""), {"cloudflare", "github", "ls", "rm", "vast", "runpod", "lambda", "tensordock"})
        self.assertEqual(self.complete("note", "read", "x", ""), set())          # free text: nothing
        self.assertEqual(self.complete("gpu", "RTX4090", "--", "nvidia-smi", ""), set())   # after -- : the GPU's command

    def test_gpu_and_share(self):
        got = self.complete("gpu", "")
        self.assertTrue({"ls", "stop", "ssh", "prices", "connect", "RTX4090", "any"} <= got, got)
        self.assertIn("--max-price", self.complete("gpu", "RTX4090", "--"))
        self.assertNotIn("--max-price", self.complete("gpu", "ls", "--"))
        self.assertEqual(self.complete("gpu", "--provider", ""), set(gen.GPU_PROVIDERS))
        self.assertEqual(self.complete("share", "--role", ""), set(gen.SHARE_ROLES))

    def test_spec_matches_the_table(self):
        r = self.elv("put $lpc-completion-spec | to-json")
        self.assertEqual(r.returncode, 0, r.stderr)
        spec = json.loads(r.stdout)
        self.assertEqual(spec["order"], gen.names())
        for c in gen.COMMANDS:
            node = spec["cmds"][c["name"]]
            self.assertEqual([o[0] for o in node["opts"]], gen.all_flags(c["opts"]), c["name"])
            self.assertEqual(node["own"], c["own_opts"])
            self.assertEqual(set(node["subs"]), {s["name"] for s in c["subs"]})
            for s in c["subs"]:
                self.assertEqual([o[0] for o in node["subs"][s["name"]]["opts"]], gen.all_flags(s["opts"]))

    @unittest.skipUnless(hasattr(os, "fork") and sys.platform != "win32", "needs a pty")
    def test_real_interactive_registration(self):
        """In an interactive elvish (a pty), eval of the unmodified file registers lpc's completer in edit:."""
        import pty
        out = os.path.join(self.scripts, "out.txt")
        rc = os.path.join(self.scripts, "rc.elv")
        with open(rc, "w") as f:
            f.write("eval (slurp < '%s')\n$edit:completion:arg-completer[lpc] lpc gpu --provider '' | to-lines > '%s'\nexit 0\n"
                    % (ELV_FILE.replace("'", "''"), out.replace("'", "''")))
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execv(ELVISH, [ELVISH, "-rc", rc])
            finally:
                os._exit(127)
        old = signal.signal(signal.SIGALRM, lambda *a: os.kill(pid, signal.SIGKILL))
        signal.alarm(30)
        try:
            while True:
                try:
                    if not os.read(fd, 4096):
                        break
                except OSError:
                    break
            os.waitpid(pid, 0)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
            os.close(fd)
        with open(out) as f:
            self.assertEqual(set(f.read().split()), set(gen.GPU_PROVIDERS))


if __name__ == "__main__":
    unittest.main()
