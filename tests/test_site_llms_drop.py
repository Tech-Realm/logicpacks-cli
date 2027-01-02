"""site-drop/llms/: the llms.txt and llms-full.txt for the logicpacks.io root (the lead deploys them; nothing is uploaded here).

- no drift: the committed files equal a fresh `python site-drop/llms/build.py` run, and, checked apart from the builder,
  every command, usage line, argument, subcommand, option, JSON field and exit code that the real `lpc agent-help --json`
  prints is in them (and nothing the schema does not have)
- size budget, llmstxt.org shape, absolute logicpacks.io links
- public-text rules: no secrets, internal machines or names, funders, costs or prices, our limits, our hardware or
  internal counts; ASCII only; the public export's DENY / WORDING word gates
"""
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DROP = os.path.join(ROOT, "site-drop", "llms")
BUILD = os.path.join(DROP, "build.py")
LLMS = os.path.join(DROP, "llms.txt")
FULL = os.path.join(DROP, "llms-full.txt")
ROUND2 = os.path.join(ROOT, "docs", "lpc", "llms-full.md")
PKG_LLMS = os.path.join(ROOT, "lp", "lpc", "llms.txt")
BUDGET = {"llms.txt": 14000, "llms-full.txt": 64000}
SITE = "https://logicpacks.io"

# (the wording patterns are split into pieces so this file passes the export word gate itself; hosts, suppliers, private
# domains and names come from tests/banned_words.py, whose list is not exported)
INTERNAL = [r"\bVPS\b", r"\b(?!127\.0\.0\.1\b)\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
            r"/[U]sers/", r"(?i)\blpd\b", r"(?i)home" r"lab|home" r" lab|so" r"lar|la" r"hore"] + \
    ["(?i)" + p.pattern for p in banned_words.patterns()]
SECRETS = [r"lpk_[A-Za-z0-9_\-]{8,}", r"\bsk-[A-Za-z0-9_\-]{16,}", r"\bgh[pousr]_[A-Za-z0-9]{20,}", r"\bAKIA[0-9A-Z]{16}\b",
           r"\bAIza[0-9A-Za-z_\-]{20,}", r"\br8_[A-Za-z0-9]{20,}", r"-----BEGIN [A-Z ]*PRIVATE" r" KEY-----",
           r"(?i)\b(password|secret|token|api_key)\s*[=:]\s*['\"]?[A-Za-z0-9_\-/+]{12,}"]
# Public wording (HELPER-RULES): no funders, own costs or prices, limits, hardware models of ours, suppliers, internal counts.
PUBLIC = [r"(?i)\bfund(ers?|ing|ed)\b", r"(?i)\binvestors?\b", r"(?i)\bgrants?\b", r"(?i)\bsponsor",
          r"\$\s?\d", r"(?i)\b\d+(\.\d+)?\s?(usd|dollars?|cents?)\b", r"(?i)\b(plan|subscription|membership)\b[^.\n]{0,30}\d+ ?(a|per|/) ?(month|year|mo)\b",
          r"(?i)\b\d+\s+(active\s+)?hours? (a|per) (month|day|week)\b", r"(?i)\bfree tier\b", r"(?i)(?<!exit )\b\d+ (gpu )?credits\b",
          r"(?i)\b\$?1 plan\b", r"(?i)\bour (cost|costs|servers?|hardware|gpus?|machines?|boxes)\b", r"(?i)\bteam of\b",
          r"(?i)\b\d+\+? (developers|engineers|users|customers|accounts|helpers|agents|visits)\b", r"(?i)\bvisits\b",
          r"(?i)\b(H200|RTX ?3060)\b.*\b(to|from)\b", r"(?i)\bemerging countries\b", r"(?i)\bvast\.ai servers\b"] + \
    ["(?i)" + p.pattern for p in banned_words.patterns()]


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def clean_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_", "PYTHON"))}
    env["PYTHONPATH"] = ROOT
    return env


def lpc(*args):
    """the real lpc router (python -m lp.lpc.main), a separate process, no TTY, clean environment."""
    p = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=ROOT, env=clean_env(),
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8", "replace")


def full_sections(full):
    """{'lpc code': text, 'lpc [DIR]': text, ...} for every `### lpc ...` command section of llms-full.txt."""
    body = full[full.index("\n## Commands\n"):]
    body = body[:body.index("\n## ", 3)]
    out = {}
    for m in re.finditer(r"^### (lpc [^\n]+)\n(.*?)(?=^### |\Z)", body, re.M | re.S):
        out[m.group(1)] = m.group(2)
    return out


def section_name(n):
    return "lpc [DIR]" if n == "hub" else "lpc %s" % n


def missing(s, llms, full):
    """What the schema has that the two files do not (and command sections the schema does not have). [] = no drift."""
    miss = []
    code = {e["name"]: e["code"] for e in s["exit_codes"]}
    for text, name in ((llms, "llms.txt"), (full, "llms-full.txt")):
        for f in s["global_flags"]:
            if "`%s`" % f["flag"] not in text:
                miss.append("%s: global flag %s" % (name, f["flag"]))
        for k in s["env"]:
            if "`%s" % k not in text:
                miss.append("%s: env %s" % (name, k))
        for r in s["rules"]:
            if r not in text:
                miss.append("%s: rule %r" % (name, r[:40]))
        for e in s["exit_codes"]:
            if not re.search(r"\b%d `%s`|\| %d \| `%s` \|" % (e["code"], e["name"], e["code"], e["name"]), text):
                miss.append("%s: exit %d %s" % (name, e["code"], e["name"]))
        for n, c in s["commands"].items():
            if "`%s`" % c["usage"] not in text:
                miss.append("%s: usage of lpc %s" % (name, n))
    secs = full_sections(full)
    want = {section_name(n) for n in s["commands"]}
    for extra in sorted(set(secs) - want):
        miss.append("llms-full.txt: section %s is not a command" % extra)
    for n, c in s["commands"].items():
        sec = secs.get(section_name(n))
        if sec is None:
            miss.append("llms-full.txt: no section for lpc %s" % n)
            continue
        if c["summary"].rstrip(".")[1:] not in sec:
            miss.append("lpc %s: summary" % n)
        for a in c.get("args") or []:
            if "- `%s`: %s" % (a["name"], a["help"]) not in sec:
                miss.append("lpc %s: argument %s" % (n, a["name"]))
        for k, v in (c.get("subcommands") or {}).items():
            if "- `lpc %s %s`: %s" % (n, k, v) not in sec:
                miss.append("lpc %s: subcommand %s" % (n, k))
        for o in c.get("options") or []:
            if "- `%s`: %s" % (o["flag"], o["help"]) not in sec:
                miss.append("lpc %s: option %s" % (n, o["flag"]))
        for k, v in (c.get("json") or {}).items():
            if "- `%s`: %s" % (k, v) not in sec:
                miss.append("lpc %s: json field %s" % (n, k))
        for k, v in (c.get("subcommand_json") or {}).items():
            if "- `%s`: %s" % (k, v) not in sec:
                miss.append("lpc %s: subcommand json %s" % (n, k))
        m = re.search(r"^Exit codes: (.*)\.$", sec, re.M)
        listed = set(re.findall(r"(\d+) ([a-z_]+)", m.group(1))) if m else set()
        if listed != {(str(code[e]), e) for e in c.get("exits") or []}:
            miss.append("lpc %s: exit codes %s" % (n, sorted(listed)))
        if c.get("prompts") and c["prompts"] not in sec:
            miss.append("lpc %s: confirm" % n)
        if c.get("example") and "```sh\n%s\n```" % c["example"] not in sec:
            miss.append("lpc %s: example" % n)
    cmd_lines = re.findall(r"^- `(lpc [^\n]*?)`: ", llms[llms.index("## lpc commands"):llms.index("## lpc reference")], re.M)
    usages = {c["usage"] for c in s["commands"].values()}
    for u in cmd_lines:
        if u not in usages:
            miss.append("llms.txt: command line %r is not in the schema" % u[:50])
    if len(cmd_lines) != len(s["commands"]):
        miss.append("llms.txt: %d command lines for %d commands" % (len(cmd_lines), len(s["commands"])))
    return miss


PRIVATE_TREE = os.path.isfile(os.path.join(ROOT, "scripts", "export-oss.sh"))


class Tree(unittest.TestCase):
    def test_drop_is_here_in_the_private_tree(self):
        """site-drop/ stays in the private tree (not exported); there it must exist, so the skip below never hides it."""
        if not PRIVATE_TREE:
            self.skipTest("public export: site-drop/ is not in it")
        for f in ("build.py", "llms.txt", "llms-full.txt", "README.md"):
            self.assertTrue(os.path.isfile(os.path.join(DROP, f)), f)


@unittest.skipUnless(os.path.isdir(DROP), "site-drop/ is in the private tree only")
class Drop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rc, out, err = lpc("agent-help", "--json")
        assert rc == 0, err[-2000:]
        cls.schema = json.loads(out)
        cls.llms = read(LLMS)
        cls.full = read(FULL)

    # ---------------------------------------------------------------- no drift
    def test_agent_help_is_the_real_command(self):
        s = self.schema
        self.assertTrue(s["ok"])
        self.assertTrue(s["schema"].startswith("lpc-agent-help/"))
        self.assertGreaterEqual(len(s["commands"]), 15)
        for n in ("code", "gen", "gpu", "login", "whoami", "spaces", "note", "agent-help"):
            self.assertIn(n, s["commands"])

    def test_committed_files_are_a_fresh_build(self):
        p = subprocess.run([sys.executable, BUILD, "--check"], cwd=ROOT, env=clean_env(), capture_output=True, timeout=240)
        self.assertEqual(p.returncode, 0, "stale, run python site-drop/llms/build.py: %s %s"
                         % (p.stdout.decode()[-500:], p.stderr.decode()[-1500:]))
        for name, text in (("llms.txt", self.llms), ("llms-full.txt", self.full)):
            q = subprocess.run([sys.executable, BUILD, "--print", name], cwd=ROOT, env=clean_env(), capture_output=True,
                               timeout=240)
            self.assertEqual(q.returncode, 0, q.stderr.decode()[-1500:])
            self.assertEqual(q.stdout.decode("utf-8"), text, name)

    def test_everything_in_agent_help_is_documented(self):
        self.assertEqual(missing(self.schema, self.llms, self.full), [])

    def test_drift_checker_fires(self):
        """a schema change the files do not have is caught: new option, JSON field, exit code, command; a dropped command."""
        base = self.schema
        cases = []
        s = copy.deepcopy(base); s["commands"]["code"]["options"].append({"flag": "--turbo", "help": "go faster"}); cases.append(s)
        s = copy.deepcopy(base); s["commands"]["gen"]["json"]["seed"] = "the seed used"; cases.append(s)
        s = copy.deepcopy(base); s["commands"]["code"]["exits"].append("forbidden"); cases.append(s)
        s = copy.deepcopy(base); s["commands"]["zap"] = dict(base["commands"]["stop"], usage="lpc zap"); cases.append(s)
        s = copy.deepcopy(base); del s["commands"]["mail"]; cases.append(s)
        s = copy.deepcopy(base); s["global_flags"].append({"flag": "--quiet", "help": "say less"}); cases.append(s)
        s = copy.deepcopy(base); s["commands"]["note"]["subcommands"]["rm"] = "delete a note"; cases.append(s)
        for i, s in enumerate(cases):
            self.assertNotEqual(missing(s, self.llms, self.full), [], "case %d not caught" % i)

    def test_builder_refuses_what_it_cannot_render(self):
        spec = importlib.util.spec_from_file_location("site_llms_build", BUILD)
        b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(b)
        b.check_schema(self.schema)
        s = copy.deepcopy(self.schema)
        s["exit_codes"].append({"code": 14, "name": "quota_new", "meaning": "x"})
        with self.assertRaises(SystemExit):
            b.check_schema(s)
        s = copy.deepcopy(self.schema)
        s["commands"]["code"]["aliases"] = ["c"]
        with self.assertRaises(SystemExit):
            b.check_schema(s)
        self.assertEqual(b.BUDGET, BUDGET)

    def test_llms_txt_matches_agent_help_llms(self):
        """every command line the real `lpc agent-help --llms` (and the packaged lp/lpc/llms.txt) gives is on the site page."""
        rc, out, err = lpc("agent-help", "--llms")
        self.assertEqual(rc, 0, err[-1000:])
        for text in (out, read(PKG_LLMS)):
            cmds = text[text.index("## Commands"):text.index("## Exit codes")]
            usages = re.findall(r"^- `(lpc [^\n]*?)`: ", cmds, re.M)
            self.assertEqual(len(usages), len(self.schema["commands"]))
            for u in usages:
                self.assertIn("- `%s`: " % u, self.llms)

    def test_tested_recipes_are_copied_verbatim(self):
        """the who-pays and recipe sections come unchanged from docs/lpc/llms-full.md, whose every recipe line
        tests/test_llms_full.py runs for real."""
        r2 = read(ROUND2)
        for title in ("## Who pays: your own keys or LogicPacks credits", "## Recipes"):
            i = r2.index(title)
            j = r2.find("\n## ", i + 3)
            sec = r2[i:j if j >= 0 else len(r2)].rstrip("\n")
            self.assertIn(sec, self.full, title)
        self.assertGreaterEqual(len(re.findall(r"^### \d+\. ", self.full, re.M)), 10)

    # ---------------------------------------------------------------- size and shape
    def test_size_budget(self):
        for name, text in (("llms.txt", self.llms), ("llms-full.txt", self.full)):
            self.assertLessEqual(len(text.encode("utf-8")), BUDGET[name], name)
        self.assertGreater(len(self.llms), 3000)
        self.assertGreater(len(self.full), 15000)

    def test_llmstxt_shape(self):
        for text, h1 in ((self.llms, "# LogicPacks"), (self.full, "# LogicPacks lpc: full reference for coding agents")):
            lines = text.splitlines()
            self.assertEqual(lines[0], h1)
            self.assertEqual([ln for ln in lines if ln.startswith("# ") and not ln.startswith("# exit")
                              and not self._in_fence(text, ln)], [h1])
            self.assertTrue(next(ln for ln in lines[1:] if ln.strip()).startswith("> "))
            self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"))
            self.assertEqual(text.count("```") % 2, 0)
        h2 = [ln for ln in self.llms.splitlines() if ln.startswith("## ")]
        self.assertEqual(h2[0], "## Install lpc", "lpc comes first")
        self.assertEqual(h2[-1], "## Optional", "Optional goes last (llmstxt.org)")
        for need in ("## Driving lpc from an agent", "## lpc commands", "## lpc reference"):
            self.assertIn(need, h2)
        self.assertLess(self.llms.index("`lpc code"), self.llms.index("## LogicPacks docs"))

    @staticmethod
    def _in_fence(text, line):
        fence = False
        for ln in text.splitlines():
            if ln.startswith("```"):
                fence = not fence
            elif ln == line:
                return fence
        return False

    def test_install_lines(self):
        for text in (self.llms, self.full):
            for line in ("curl -fsSL https://logicpacks.io/install.sh | sh", "irm https://logicpacks.io/install.ps1 | iex",
                         "brew install tech-realm/tap/lpc", "uv tool install logicpacks", "pipx install logicpacks"):
                self.assertIn("`%s`" % line, text)
        for f in ("install.sh", "install.ps1"):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, "install", f)), f)
        self.assertIn('lpc = "lp.lpc.main:entry"', read(os.path.join(ROOT, "pyproject.toml")))

    def test_links(self):
        for text in (self.llms, self.full):
            links = re.findall(r"\]\(([^)\s]+)\)", text)
            self.assertTrue(links)
            for u in links:
                self.assertTrue(u.startswith(SITE + "/"), u)
        sec = self.llms[self.llms.index("## lpc reference"):]
        self.assertIn("(%s/llms-full.txt)" % SITE, sec[:sec.index("\n## ", 3)])
        self.assertIn("(%s/lpc/llms.txt)" % SITE, self.llms)
        self.assertIn("(%s/download.md)" % SITE, self.llms)

    @unittest.skipUnless(os.environ.get("LLMS_LIVE") == "1", "set LLMS_LIVE=1 to check every link answers on the live site")
    def test_links_answer_live(self):
        import urllib.request
        for u in sorted(set(re.findall(r"\]\(([^)\s]+)\)", self.llms + self.full))):
            with urllib.request.urlopen(urllib.request.Request(u, method="GET", headers={"User-Agent": "curl/8.7.1"}), timeout=20) as r:
                self.assertEqual(r.status, 200, u)

    # ---------------------------------------------------------------- public text
    def test_public_text(self):
        for p in (LLMS, FULL):
            t = read(p)
            for pat in INTERNAL + SECRETS + PUBLIC:
                m = re.search(pat, t)
                self.assertIsNone(m, "%s: %r (pattern %s)" % (os.path.relpath(p, ROOT), m and m.group(0), pat))
            self.assertEqual(sorted({c for c in t if ord(c) > 126 or (ord(c) < 32 and c != "\n")}), [], p)
            self.assertNotIn("\u2014", t)

    def test_public_scanners_fire(self):
        bad = ["a team of 15+ developers", "the $1 plan", "10 active hours a month", "60 GPU credits by default", "the Pro plan is 20 a month",
               "paid by our funders", "ssh root@10.0.0.5", "apply for a GPU grant", "runs on our servers",
               "k " + "lpk_" + "a1B2c3D4e5F6", "21.6k visits"]
        for b in bad:
            self.assertTrue(any(re.search(p, b) for p in INTERNAL + SECRETS + PUBLIC), b)
        ok = ["lpc gpu RTX4090", "http://127.0.0.1:8080/", "cost so far $x", "out of credits, over a limit",
              "running rentals: id, card, $/h, cost so far",
              "most dollars per hour (default 1.00; never above the owner's hard ceiling)",
              "# exit 4 credits are off while the API is down"]
        for g in ok:
            self.assertFalse(any(re.search(p, g) for p in INTERNAL + SECRETS + PUBLIC), g)

    def test_files_pass_the_export_word_gates(self):
        """the drop, its builder and this test pass the public export's DENY / WORDING lists (from scripts/export-oss.sh,
        private tree only: skipped where it is not there)."""
        src = os.path.join(ROOT, "scripts", "export-oss.sh")
        if not os.path.isfile(src):
            self.skipTest("scripts/export-oss.sh is not in this tree")
        s = read(src)
        ns = {}
        exec(s[s.index("DENY = ["):s.index("DENY_RE =")], ns)
        exec(s[s.index("WORDING = ["):s.index("WORDING_RE =")], ns)
        deny = re.compile("|".join("(?:%s)" % p for p in ns["DENY"]), re.I)
        wording = re.compile("|".join("(?:%s)" % p for p in ns["WORDING"]), re.I)
        for p in sorted(os.path.join(DROP, f) for f in os.listdir(DROP)) + [os.path.abspath(__file__)]:
            if os.path.isdir(p):
                continue
            for n, line in enumerate(read(p).splitlines(), 1):
                m = deny.search(line) or wording.search(line)
                self.assertIsNone(m, "%s:%d: %r" % (os.path.relpath(p, ROOT), n, m and m.group(0)))

    def test_no_deploy_here(self):
        self.assertEqual(sorted(f for f in os.listdir(DROP) if f != "__pycache__"),
                         ["README.md", "build.py", "llms-full.txt", "llms.txt"])
        src = read(BUILD)
        for s in ("wrangler", "urlopen", "requests", "\"git\", \"push", "ssh ", "scp ", "rsync"):
            self.assertNotIn(s, src)


if __name__ == "__main__":
    unittest.main()
