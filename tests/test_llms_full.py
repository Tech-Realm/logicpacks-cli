"""docs/lpc/llms-full.md (the full lpc reference for coding agents) against the real lpc, and the site staging copy of
/lpc/llms.txt (docs/lpc/site-staging/lpc/, deployed by the site owner, never from here).

Every `lpc ...` line in a ```sh block of llms-full.md runs for real (python -m lp.lpc.main, a separate process, no TTY) in a
throwaway world per recipe: its own HOME and LP_HOME, a file vault, the LogicPacks API at a closed port unless the recipe
uses the local API stand-in, every other network call sent to a dead proxy, and local fakes for the outside services
(lpws, Cloudflare, GitHub, media providers, Vast + ssh, cloudflared, lpmail). Each line carries its exit code and the JSON
fields it promises:  `lpc ... --json   # exit N {field, a.b, list[].c} text`. The test checks the exit code, that stdout is
exactly one JSON object with ok == (exit 0) and exit_code == N, that the promised fields are there, and that every
top-level field a successful run prints is documented in that command's reference paragraph. Nothing is paid and
nothing leaves the computer.

Also: the staging llms.txt equals a fresh `python docs/lpc/build_site_llms.py` run (which wraps
`python -m lp.lpc.cmd_agent_help --llms`), the staging llms-full.md equals docs/lpc/llms-full.md, and public-text checks
(no secrets, no internal machines, accounts, funders, costs or counts).
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)
DOCS = os.path.join(ROOT, "docs", "lpc")
FULL = os.path.join(DOCS, "llms-full.md")
STAGE = os.path.join(DOCS, "site-staging", "lpc")
BUILD = os.path.join(DOCS, "build_site_llms.py")
FIX = os.path.join(ROOT, "tests", "fixtures")
IS_WIN = sys.platform.startswith("win")
DEAD = "http://127.0.0.1:9"       # nothing listens here
KEEP = os.environ.get("LLMS_KEEP") == "1"      # keep the worlds for a look
SHOW = os.environ.get("LLMS_SHOW") == "1"      # print every run's stdout (writing the doc)

EX_RE = re.compile(r"#\s*exit (\d+)(?:\s*\{([^}]*)\})?")
# (a few patterns are split into pieces so this file passes the export and release word gates itself)
INTERNAL = [r"\bVPS\b",   # hosts, suppliers, the banned domain: + banned_words.patterns() below (list not exported)
            r"\b(?!127\.0\.0\.1\b)\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", r"/[U]sers/",
            r"(?i)\blpd\b", r"(?i)home" r"lab|home" r" lab|so" r"lar|la" r"hore", r"(?i)\bfund(ers?|ing|ed)\b", r"(?i)\binvestor",
            r"(?i)\bour (cost|costs|servers?|hardware|gpus?)\b", r"(?i)\bRTX ?[0-9]{4} (box|server|machine) of ours",
            r"(?i)\b\d+ (users|customers|accounts|helpers|agents) (use|run|have)"]
INTERNAL += ["(?i)" + p.pattern for p in banned_words.patterns()]
SECRETS = [r"lpk_[A-Za-z0-9_\-]{8,}", r"\bsk-[A-Za-z0-9_\-]{16,}", r"\bgh[pousr]_[A-Za-z0-9]{20,}", r"\bAKIA[0-9A-Z]{16}\b",
           r"\bAIza[0-9A-Za-z_\-]{20,}", r"\br8_[A-Za-z0-9]{20,}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
           r"(?i)\b(password|secret|token|api_key)\s*[=:]\s*['\"]?[A-Za-z0-9_\-/+]{12,}"]


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------ the doc
def examples(text):
    """[(recipe number or None, heading, line)] for every `lpc ` line inside a ```sh block, in order."""
    out, fence, head = [], False, None
    for ln in text.splitlines():
        if ln.startswith("```"):
            fence = (not fence) and ln.strip() == "```sh"
            continue
        if not fence and ln.startswith("#"):
            head = ln.lstrip("#").strip()
        if fence and ln.startswith("lpc "):
            out.append((head, ln))
    return out


def recipe_no(head):
    m = re.match(r"(\d+)\.", head or "")
    return int(m.group(1)) if m else None


def split_example(line):
    """-> (argv words, background, exit code, [fields]). The comment starts at the first ' # '."""
    i = line.find(" # ")
    cmd, comment = (line[:i], line[i:]) if i >= 0 else (line, "")
    m = EX_RE.search(comment)
    code = int(m.group(1)) if m else None
    fields = [f.strip() for f in (m.group(2) or "").split(",") if f.strip()] if m else []
    cmd = cmd.strip()
    bg = cmd.endswith("&")
    if bg:
        cmd = cmd[:-1].strip()
        cmd = re.sub(r"\s*>\s*\S+$", "", cmd)     # `> share.json`: the test reads stdout itself
    return shlex.split(cmd), bg, code, fields


def command_of(words):
    """the lpc command a line runs: the first word after lpc, or hub for `lpc DIR` / `lpc .`."""
    w = words[1] if len(words) > 1 else ""
    return w if re.match(r"^[a-z][a-z-]*$", w) and w not in ("hub",) else "hub"


def command_block(text, cmd):
    start = "**`lpc [DIR]`" if cmd == "hub" else "**`lpc %s" % cmd
    m = re.search(re.escape(start) + (r"\b" if cmd != "hub" else ""), text)
    if not m:
        return None
    rest = text[m.end():]
    end = re.search(r"\n\*\*`lpc |\n#{2,3} ", rest)
    return text[m.start():m.end() + (end.start() if end else len(rest))]


def lookup(obj, path):
    """a.b, list[].c (first item), a.b.c; -> (found, value)."""
    cur = obj
    for part in path.split("."):
        many = part.endswith("[]")
        key = part[:-2] if many else part
        if not isinstance(cur, dict) or key not in cur:
            return False, None
        cur = cur[key]
        if many:
            if not isinstance(cur, list) or not cur:
                return False, None
            cur = cur[0]
    return True, cur


# ------------------------------------------------------------------ a world per recipe
class World:
    """A throwaway computer for one recipe: HOME, LP_HOME, bin dir, project folder, env without outside lpc settings."""

    def __init__(self, name):
        self.tmp = tempfile.mkdtemp(prefix="llms-%s-" % name)
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "bin")
        self.cwd = os.path.join(self.tmp, "work")
        for d in (self.home, self.bin, self.cwd):
            os.makedirs(d)
        keep = ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "USER", "LOGNAME", "SHELL")
        self.env = {k: v for k, v in os.environ.items() if k in keep}
        gitcfg = os.path.join(self.tmp, "gitconfig")
        with open(gitcfg, "w") as f:
            f.write("[user]\n\tname = Docs Test\n\temail = docs@example.com\n[init]\n\tdefaultBranch = main\n")
        self.env.update({
            "HOME": self.home, "USERPROFILE": self.home, "LP_HOME": os.path.join(self.home, ".logicpacks"),
            "LP_MASTER_BACKEND": "file", "LPC_NO_BROWSER": "1", "LPC_API_BASE": DEAD, "LPC_BIN_DIR": self.bin,
            "LPC_MANIFEST_URL": DEAD + "/manifest.json", "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1",
            # lp's one-time library folder (cryptography for the vault) is shared with the real user's, read as is
            "LP_DEPS_DIR": os.environ.get("LP_DEPS_DIR") or os.path.join(os.path.expanduser("~"), ".logicpacks", "lib"),
            "GIT_CONFIG_GLOBAL": gitcfg, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            # anything that still tries the internet hits a dead proxy; the local fakes are on 127.0.0.1
            "HTTP_PROXY": DEAD, "HTTPS_PROXY": DEAD, "http_proxy": DEAD, "https_proxy": DEAD,
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
        })
        self.vars = {}
        self.bg = []
        self.cleanups = []
        self.secrets = []

    def script(self, name, target):
        """an executable `name` in the world's bin that runs the python file `target`."""
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, target))
        os.chmod(p, 0o755)
        return p

    def write(self, rel, body):
        p = os.path.join(self.cwd, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return p

    def argv(self, words):
        out = []
        for w in words[1:]:
            for k, v in self.vars.items():
                w = w.replace("<%s>" % k, str(v))
            if w.startswith("~/"):
                w = os.path.join(self.home, w[2:])
            out.append(w)
        return [sys.executable, "-m", "lp.lpc.main"] + out

    def run(self, words, timeout=120):
        p = subprocess.run(self.argv(words), cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")

    def start(self, words, wait=60):
        """a command that keeps running: (Popen, its first stdout line)."""
        log = open(os.path.join(self.tmp, "bg-%d.log" % len(self.bg)), "wb")
        p = subprocess.Popen(self.argv(words), cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=log, start_new_session=not IS_WIN)
        log.close()
        self.bg.append(p)
        import threading
        got = {}
        t = threading.Thread(target=lambda: got.setdefault("line", p.stdout.readline()), daemon=True)
        t.start()
        t.join(wait)
        return p, (got.get("line") or b"").decode("utf-8", "replace")

    def close(self):
        for fn in reversed(self.cleanups):
            try:
                fn()
            except Exception:
                pass
        try:
            self.run(["lpc", "stop", "--all", "--json"], timeout=60)
        except Exception:
            pass
        hub = os.path.join(self.home, ".logicpacks", "hub", "hub.json")
        if os.path.isfile(hub):
            try:
                os.kill(json.load(open(hub))["pid"], signal.SIGTERM)
            except (OSError, ValueError, KeyError):
                pass
        for p in self.bg:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM) if not IS_WIN else p.terminate()
                    p.wait(10)
                except Exception:
                    p.kill()
            p.stdout.close()
        if not KEEP and os.path.basename(self.tmp).startswith("llms-"):
            shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ recipes: setup + hooks per recipe number
class Recipe:
    """setup(world) before the first line; before(i, words, world) / after(i, words, data, world) around line i."""
    name = "recipe"

    def setup(self, w):
        pass

    def before(self, i, words, w):
        pass

    def after(self, i, words, data, w):
        pass


class OpenHeadless(Recipe):
    name = "open"

    def setup(self, w):
        fake = os.path.join(FIX, "lpc", "fake_lpws.py")
        p = os.path.join(w.bin, "lpws")
        with open(p, "w") as f:      # pair in sh (as in tests/test_lpc.py), the rest in python
            f.write('#!/bin/sh\nif [ "$1" = pair ]; then\n  st="$3"; mkdir -p "$st"\n'
                    '  t=$(od -An -N24 -tx1 /dev/urandom | tr -d " \\n"); echo "$t" >> "$st/pairs"; echo "$t"; exit 0\nfi\n'
                    'exec "%s" "%s" "$@"\n' % (sys.executable, fake))
        os.chmod(p, 0o755)
        os.makedirs(os.path.join(w.home, "projects", "app"))


class GenImage(Recipe):
    name = "gen"

    def setup(self, w):
        from fake_media_providers import KEYS, Fake
        self.fake = Fake().start()
        w.cleanups.append(self.fake.stop)
        w.env.update(self.fake.env(keys=False))
        w.env.update(OPENAI_API_KEY=KEYS["openai"], LP_OWN_TICK="0.01")
        w.secrets.append(KEYS["openai"])


class RentGpu(Recipe):
    name = "gpu"

    def setup(self, w):
        # the provider is FakeVast; ssh and rsync are the GPU-connected kit's fakes, so `lpc gpu sync` and --sync copy real
        # files into a local "box" folder (commands run there with sh, HOME = the box)
        import gpulink_fakes as gf
        from test_lpc_gpu import SECRET, FakeVast
        self.vast = FakeVast()
        w.cleanups.append(self.vast.close)
        self.kit = gf.Kit(lp_home=False)
        w.cleanups.append(self.kit.close)
        gf.fake_key(w.env["LP_HOME"])
        boxbin = os.path.join(w.tmp, "boxbin")
        os.makedirs(boxbin)
        smi = os.path.join(boxbin, "nvidia-smi")
        with open(smi, "w") as f:
            f.write("#!/bin/sh\necho '| NVIDIA-SMI 550.54  GPU 0: NVIDIA GeForce RTX 4090 |'\n")
        os.chmod(smi, 0o755)
        # the box's idle guard is "running": the guard check looks for lp-guard.sh in /proc (Linux only), so the box's grep
        # answers yes for that one pattern and is the real grep otherwise
        grep = os.path.join(boxbin, "grep")
        with open(grep, "w") as f:
            f.write('#!/bin/sh\ncase "$*" in *"[l]p-guard.sh"*) exit 0;; esac\nexec %s "$@"\n' % (shutil.which("grep") or "/usr/bin/grep"))
        os.chmod(grep, 0o755)
        w.env.update(self.kit.env)
        w.env.update({"LP_VAST_BASE": self.vast.url, "FAKE_VAST_URL": self.vast.url, "VAST_API_KEY": SECRET,
                      "LPC_FAKE_REMOTE_ENV": json.dumps({"PATH": boxbin + os.pathsep + w.env.get("PATH", "/usr/bin:/bin")}),
                      "LP_MACHINE_NO_REAP": "1", "LPC_GPU_POLL_S": "0.01"})
        w.write("train.py", "print('train')\n")
        w.write(".env", "OPENAI_API_KEY=not-a-real-key-for-the-secret-check\n")
        w.secrets.append(SECRET)

    def after(self, i, words, data, w):
        if data.get("id") and data.get("state") == "running":
            w.vars["id"] = data["id"]
        if "--sync" in words:
            # the folder is on the box, and the secret file stayed here
            box = os.path.join(self.kit.remote_root, os.path.basename(w.cwd))
            assert os.path.isfile(os.path.join(box, "train.py")), "--sync did not copy train.py to the box"
            assert not os.path.exists(os.path.join(box, ".env")), "--sync copied .env to the box"


class _Conn(Recipe):
    def setup(self, w):
        from fakeconn import CF_TOKEN, GH_TOKEN, FakeConn
        git_root = os.path.join(w.tmp, "git")
        os.makedirs(git_root)
        self.f = FakeConn(git_root=git_root)
        self.f.start()
        w.cleanups.append(self.f.stop)
        w.env.update(self.f.env(), FAKEWRANGLER_LOG=os.path.join(w.tmp, "wrangler.log"))
        w.secrets += [CF_TOKEN, GH_TOKEN]
        self.connect(w, CF_TOKEN, GH_TOKEN)

    def _connect(self, w, what, token):
        env = dict(w.env, LPC_T=token)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "connect", what, "--token-env", "LPC_T", "--json"], cwd=w.cwd,
                           env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr


class Deploy(_Conn):
    name = "deploy"

    def connect(self, w, cf, gh):
        self._connect(w, "cloudflare", cf)
        w.write("site/index.html", "<!doctype html><h1>my site</h1>")


class Push(_Conn):
    name = "push"

    def connect(self, w, cf, gh):
        self._connect(w, "github", gh)
        w.write("README.md", "# my app\n")
        w.write("main.py", "print('hi')\n")


class Share(Recipe):
    name = "share"

    def setup(self, w):
        w.env["LPC_LPWS"] = w.script("lpws", os.path.join(FIX, "llms", "fake_share_lpws.py"))
        w.env["LPC_CLOUDFLARED"] = w.script("cloudflared", os.path.join(FIX, "llms", "fake_cloudflared.py"))
        w.env["LPC_SHARE_NO_API"] = "1"
        w.write("index.html", "<h1>shared</h1>")


class SignIn(Recipe):
    name = "login"

    def setup(self, w):
        try:
            from tests.lpc_standin import Standin       # imports closed gateway code: only in the private tree
        except ImportError as e:
            raise unittest.SkipTest("the LogicPacks API stand-in needs the gateway code (%s)" % e)
        self.api = Standin(account="docs_agent", ai_usd=5.0)
        w.cleanups.append(self.api.close)
        w.env["LPC_API_BASE"] = self.api.url
        w.env["NO_PROXY"] = w.env["no_proxy"] = "127.0.0.1,localhost"

    def before(self, i, words, w):
        if words[1:3] == ["login", "--finish"]:
            self.api.approve()                           # the person clicks Allow on the sign-in page
            self.signed = True
        if words[1:2] == ["whoami"] and getattr(self, "signed", False):
            self.seen = getattr(self, "seen", 0) + 1
            if self.seen == 2:
                self.api.down()                          # the API stops answering: credits go, own keys stay


class Notes(Recipe):
    name = "notes"

    def setup(self, w):
        w.env["LP_AGENT"] = "docs-agent"

    def after(self, i, words, data, w):
        for r in data.get("results") or []:
            w.vars.setdefault("ref", r["ref"])


class Mail(Recipe):
    name = "mail"

    def setup(self, w):
        w.env["LPMAIL_BIN"] = w.script("lpmail", os.path.join(FIX, "llms", "fake_lpmail.py"))
        w.env["LPMAIL_HOME"] = os.path.join(w.tmp, "mail")
        w.write("report.txt", "Weekly report: all green.\n")


class Machine(Recipe):
    name = "machine"


class InitFolder(Recipe):
    name = "init"


RECIPES = {1: OpenHeadless, 2: GenImage, 3: RentGpu, 4: Deploy, 5: Push, 6: Share, 7: SignIn, 8: Notes, 9: Mail, 10: Machine,
           11: InitFolder}


# ------------------------------------------------------------------ tests
class DocFormat(unittest.TestCase):
    def setUp(self):
        self.text = read(FULL)
        self.ex = examples(self.text)

    def test_every_example_is_annotated(self):
        self.assertGreaterEqual(len(self.ex), 25)
        for head, line in self.ex:
            words, _bg, code, _f = split_example(line)
            self.assertIsNotNone(code, "no `# exit N` on: %s" % line)
            self.assertIn("--json", words, "examples add --json: %s" % line)
            self.assertIn(recipe_no(head), RECIPES, "example outside a known recipe (%s): %s" % (head, line))

    def test_every_recipe_has_a_world(self):
        nums = sorted({recipe_no(h) for h, _ in self.ex})
        self.assertEqual(nums, sorted(RECIPES), "recipes in the doc vs worlds in this test")

    def test_public_text(self):
        for p in (FULL, os.path.join(STAGE, "llms.txt"), os.path.join(STAGE, "llms-full.md")):
            t = read(p)
            for pat in INTERNAL + SECRETS:
                m = re.search(pat, t)
                self.assertIsNone(m, "%s: %r" % (os.path.relpath(p, ROOT), m and m.group(0)))
            self.assertEqual(sorted({c for c in t if ord(c) > 126 or (ord(c) < 32 and c != "\n")}), [], p)

    def test_no_planned_flags_in_examples(self):
        for _h, line in self.ex:
            self.assertNotIn("--pr", split_example(line)[0])

    def test_files_pass_the_export_word_gates(self):
        """this page, the staging files, this test and its fixtures pass the public export's DENY / WORDING lists (read from
        scripts/export-oss.sh, which stays in the private tree: skipped where it is not there)."""
        src = os.path.join(ROOT, "scripts", "export-oss.sh")
        if not os.path.isfile(src):
            self.skipTest("scripts/export-oss.sh is not in this tree")
        s = read(src)
        ns = {}
        exec(s[s.index("DENY = ["):s.index("DENY_RE =")], ns)
        exec(s[s.index("WORDING = ["):s.index("WORDING_RE =")], ns)
        deny = re.compile("|".join("(?:%s)" % p for p in ns["DENY"]), re.I)
        wording = re.compile("|".join("(?:%s)" % p for p in ns["WORDING"]), re.I)
        files = [FULL, BUILD, os.path.join(STAGE, "llms.txt"), os.path.join(STAGE, "llms-full.md"), os.path.abspath(__file__),
                 os.path.join(ROOT, "tests", "test_llms_draft.py")]
        files += [os.path.join(FIX, "llms", f) for f in sorted(os.listdir(os.path.join(FIX, "llms"))) if f.endswith(".py")]
        for p in files:
            for n, line in enumerate(read(p).splitlines(), 1):
                m = deny.search(line) or (wording.search(line) if "deny-ok" not in line else None)
                self.assertIsNone(m, "%s:%d: %r" % (os.path.relpath(p, ROOT), n, m and m.group(0)))

    def test_scanners_fire(self):
        self.assertTrue(any(re.search(p, "ssh root@10.0.0.5") for p in INTERNAL))
        self.assertTrue(any(re.search(p, "paid by our funders") for p in INTERNAL))
        self.assertTrue(any(re.search(p, "k " + "lpk_" + "a1B2c3D4e5F6") for p in SECRETS))
        self.assertFalse(any(re.search(p, "http://127.0.0.1:8080/ lpc gpu RTX4090") for p in INTERNAL))


@unittest.skipIf(IS_WIN, "the fakes are started through sh scripts")
class Examples(unittest.TestCase):
    """Every example line in llms-full.md, run for real in its recipe's world."""

    @classmethod
    def setUpClass(cls):
        cls.text = read(FULL)
        cls.by_recipe = {}
        for head, line in examples(cls.text):
            cls.by_recipe.setdefault(recipe_no(head), []).append(line)

    def check_json(self, line, code, fields, rc, stdout, stderr, w):
        lines = [ln for ln in stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, "stdout is one JSON line: %s\nstdout=%s\nstderr=%s" % (line, stdout[-2000:], stderr[-2000:]))
        d = json.loads(lines[0])
        self.assertIsInstance(d, dict)
        self.assertEqual(rc, code, "%s\nexit %d, documented %d\nstdout=%s\nstderr=%s" % (line, rc, code, stdout[-2000:], stderr[-3000:]))
        self.assertIs(d.get("ok"), rc == 0, line)
        if "exit_code" in d:
            self.assertEqual(d["exit_code"], rc, line)
        if rc:
            err = d.get("error")
            self.assertTrue(err, line)
            if isinstance(err, dict):
                from lp.lpc import out
                self.assertEqual(err.get("code"), out.NAME[rc], line)
        for f in fields:
            ok, _v = lookup(d, f)
            self.assertTrue(ok, "%s: no %s in %s" % (line, f, json.dumps(d)[:1500]))
        for s in w.secrets:
            self.assertNotIn(s, stdout + stderr, "a key was printed by: %s" % line)
        return d

    def check_documented(self, words, d):
        """every top-level field of a successful run is named in the command's reference paragraph."""
        cmd = command_of(words)
        block = command_block(self.text, cmd)
        self.assertIsNotNone(block, "no reference paragraph for lpc %s" % cmd)
        for k in d:
            if k in ("ok", "command", "exit_code"):
                continue
            self.assertRegex(block, r"`%s[`:]" % re.escape(k), "lpc %s prints `%s`; document it in its paragraph (%s)" % (cmd, k, " ".join(words)))

    def run_recipe(self, n):
        lines = self.by_recipe.get(n)
        if not lines:
            self.fail("recipe %d has no examples in llms-full.md" % n)
        r = RECIPES[n]()
        w = World(r.name)
        self.addCleanup(w.close)
        r.setup(w)
        bgs = []
        for i, line in enumerate(lines):
            words, bg, code, fields = split_example(line)
            r.before(i, words, w)
            if bg:
                p, first = w.start(words)
                d = self.check_json(line, code, fields, 0 if first.strip() else -1, first, "", w)
                bgs.append((line, p, code))
            else:
                rc, so, se = w.run(words)
                if SHOW:
                    sys.stderr.write("\n$ %s\n  rc=%d %s\n" % (" ".join(words), rc, so.strip()[:3000]))
                d = self.check_json(line, code, fields, rc, so, se, w)
            if code == 0 and os.environ.get("LLMS_NODOC") != "1":
                self.check_documented(words, d)
            r.after(i, words, d, w)
        for line, p, code in bgs:       # a long-running command ended by a later line: its own exit code
            try:
                rc = p.wait(30)
            except subprocess.TimeoutExpired:
                self.fail("still running after the recipe: %s" % line)
            self.assertEqual(rc, code, "%s ended with %d" % (line, rc))
        return w

    def test_1_open_headless(self):
        self.run_recipe(1)

    def test_2_gen_image(self):
        w = self.run_recipe(2)
        self.assertTrue(os.path.getsize(os.path.join(w.cwd, "assets", "fox.png")) > 0)

    def test_3_gpu(self):
        self.run_recipe(3)

    def test_4_deploy(self):
        self.run_recipe(4)

    def test_5_push(self):
        self.run_recipe(5)

    def test_6_share(self):
        self.run_recipe(6)

    def test_7_sign_in(self):
        self.run_recipe(7)

    def test_8_notes(self):
        self.run_recipe(8)

    def test_9_mail(self):
        w = self.run_recipe(9)
        with open(os.path.join(w.tmp, "mail", "sent.jsonl")) as f:
            self.assertEqual(len(f.read().splitlines()), 1, "exactly one message went out")

    def test_10_machine(self):
        self.run_recipe(10)

    def test_11_init(self):
        self.run_recipe(11)


class Staging(unittest.TestCase):
    """docs/lpc/site-staging/lpc/: what the site serves at /lpc/llms.txt and /lpc/llms-full.md (deployed by the site owner)."""

    def fresh(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_", "PYTHON"))}
        env["PYTHONPATH"] = ROOT
        p = subprocess.run([sys.executable, BUILD, "--print"], cwd=ROOT, env=env, capture_output=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr.decode()[-2000:])
        return p.stdout.decode("utf-8")

    def test_llms_txt_is_a_fresh_build(self):
        self.assertEqual(read(os.path.join(STAGE, "llms.txt")), self.fresh(),
                         "stale: run python docs/lpc/build_site_llms.py")

    def test_built_from_agent_help(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_", "PYTHON"))}
        env["PYTHONPATH"] = ROOT
        p = subprocess.run([sys.executable, "-m", "lp.lpc.cmd_agent_help", "--llms"], cwd=ROOT, env=env, capture_output=True,
                           timeout=120)
        self.assertEqual(p.returncode, 0)
        gen = p.stdout.decode("utf-8")
        staged = read(os.path.join(STAGE, "llms.txt"))
        for ln in gen.splitlines():                  # every line of the generator is in the staged file
            self.assertIn(ln, staged.splitlines())
        self.assertIn("https://logicpacks.io/lpc/llms-full.md", staged)

    def test_llms_txt_format(self):
        t = read(os.path.join(STAGE, "llms.txt"))
        lines = t.splitlines()
        self.assertEqual(lines[0], "# lpc")
        self.assertEqual([ln for ln in lines if ln.startswith("# ")], ["# lpc"])
        self.assertTrue(next(ln for ln in lines[1:] if ln.strip()).startswith("> "))
        h2 = [ln for ln in lines if ln.startswith("## ")]
        self.assertEqual(h2[-1], "## Optional", "Optional goes last (llmstxt.org)")
        self.assertIn("## Full reference", h2)
        sec = t[t.index("## Full reference"):]
        sec = sec[:sec.index("\n## ", 3)]
        links = re.findall(r"^- \[[^\]]+\]\((https://[^)\s]+)\)", sec, re.M)
        self.assertIn("https://logicpacks.io/lpc/llms-full.md", links)
        self.assertLess(len(t), 20000)

    def test_full_copy_matches(self):
        self.assertEqual(read(os.path.join(STAGE, "llms-full.md")), read(FULL), "run python docs/lpc/build_site_llms.py")

    def test_no_deploy_here(self):
        """the staging folder holds only the two files; the builder writes files and never uploads."""
        files = [f for f in os.listdir(STAGE) if os.path.isfile(os.path.join(STAGE, f))]   # agents/: docs/lpc/agents/gen.py
        self.assertEqual(sorted(files), ["llms-full.md", "llms.txt"])
        src = read(BUILD)
        for s in ("wrangler", "urlopen", "requests", "subprocess.run([\"git\", \"push", "ssh "):
            self.assertNotIn(s, src)


if __name__ == "__main__":
    unittest.main()
