"""docs/lpc/troubleshooting.md: groups in order, every entry is symptom -> cause -> fix -> doctor, no em/en dashes, and every
doctor line it names is one `lpc doctor` really prints (checked against lp.lpc.cmd_doctor and a real `lpc doctor --json`
run when lp.lpc is in this tree)."""
import json
import os
import re
import subprocess
import shutil
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOC = os.path.join(ROOT, "docs", "lpc", "troubleshooting.md")

GROUPS = ["Install", "Binary download", "Ports and lockfiles", "Browser not opening", "AI keys",
          "LogicPacks API not answering", "GPU leftovers", "Share links", "Windows specifics"]
FIELDS = ["Symptom", "Cause", "Fix", "Doctor"]

# topics the spec asks for, per group (case-insensitive substrings that must appear in that group's text)
TOPICS = {
    "Install": ["PATH", "pipx", "Python 3.9", "ExecutionPolicy", "quarantine", "sha256"],
    "Binary download": ["offline", "proxy", "rate limit", "~/.logicpacks/bin"],
    "Ports and lockfiles": ["reused", "stale", "lpc stop --all"],
    "Browser not opening": ["--no-open", "WSL", "SSH"],
    "AI keys": ["own keys", "Ollama", "LM Studio"],
    "LogicPacks API not answering": ["still working", "not answering: own keys and local models only"],
    "GPU leftovers": ["machine ls", "gpu stop"],
    "Share links": ["quick tunnel", "trycloudflare", "firewall"],
    "Windows specifics": ["Defender", "long paths", "ConPTY"],
}

# what lp/lpc/cmd_doctor.py prints (group -> fixed names; None = names that depend on the computer, like servers)
DOCTOR = {
    "system": {"platform"},
    "binaries": {"lpws", "m70", "cloudflared", "version"},
    "keys": {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
             "VAST_API_KEY", "CLOUDFLARE_API_TOKEN", "GITHUB_TOKEN", "LOGICPACKS_API_KEY"},
    "tools": {"wrangler", "gh", "cloudflared", "git", "uv", "node"},
    "local ai": {"ollama", "lm studio"},
    "ports": {"127.0.0.1"},
    "servers": None,
    "network": None,          # `dns` and `<host>:443` (the host lpc asks is set per build)
    "logicpacks": {"api", "signed in"},
}
REF_RE = re.compile(r"`([a-z ]+) / ([^`]+)`")
PLACEHOLDER = re.compile(r"<[^>]+>")


def text():
    with open(DOC, encoding="utf-8") as f:
        return f.read()


def sections(t):
    """[(group, body)] for every '## ' section."""
    parts = re.split(r"^## (.+)$", t, flags=re.M)
    return [(parts[i].strip(), parts[i + 1]) for i in range(1, len(parts), 2)]


def entries(body):
    """[(title, body)] for every '### ' entry in a section."""
    parts = re.split(r"^### (.+)$", body, flags=re.M)
    return [(parts[i].strip(), parts[i + 1]) for i in range(1, len(parts), 2)]


def all_entries():
    return [(g, title, b) for g, body in sections(text()) for title, b in entries(body)]


def doctor_refs():
    out = []
    for g, title, b in all_entries():
        m = re.search(r"^- \*\*Doctor:\*\*(.*?)(?=^\S|\Z)", b, flags=re.M | re.S)
        for grp, name in REF_RE.findall(m.group(1) if m else ""):
            out.append((title, grp, name))
    return out


class Troubleshooting(unittest.TestCase):

    def test_title_and_group_order(self):
        t = text()
        assert t.startswith("# lpc troubleshooting\n")
        got = [g for g, _ in sections(t)]
        assert got[:len(GROUPS)] == GROUPS
        assert set(got) - set(GROUPS) <= {"Still stuck"}


    def test_every_group_has_entries_and_topics(self):
        sec = dict(sections(text()))
        for g in GROUPS:
            assert entries(sec[g]), "group %s has no entries" % g
            low = sec[g].lower()
            for topic in TOPICS[g]:
                assert topic.lower() in low, "group %s misses %r" % (g, topic)


    def test_every_entry_is_symptom_cause_fix_doctor_in_order(self):
        es = all_entries()
        assert len(es) >= 25
        for g, title, b in es:
            if g not in GROUPS:
                continue
            found = re.findall(r"^- \*\*(\w+):\*\*", b, flags=re.M)
            assert found == FIELDS, "%s / %s has fields %s" % (g, title, found)
            for f in FIELDS:
                m = re.search(r"^- \*\*%s:\*\*\s*(\S.*)" % f, b, flags=re.M)
                assert m and len(m.group(1)) > 10, "%s / %s: empty %s" % (g, title, f)


    def test_entry_titles_unique(self):
        titles = [t for _, t, _ in all_entries()]
        assert len(titles) == len(set(titles))


    def test_doctor_field_names_a_line_or_says_none(self):
        for g, title, b in all_entries():
            if g not in GROUPS:
                continue
            d = re.search(r"^- \*\*Doctor:\*\*(.*?)(?=^\S|\Z)", b, flags=re.M | re.S).group(1)
            assert REF_RE.search(d) or "no doctor line" in d, "%s: doctor field names no line and does not say none" % title


    def test_doctor_refs_are_real_doctor_rows(self):
        refs = doctor_refs()
        assert len(refs) >= 20
        for title, grp, name in refs:
            assert grp in DOCTOR, "%s: unknown doctor group %r" % (title, grp)
            names = DOCTOR[grp]
            if names is None:
                continue
            if PLACEHOLDER.fullmatch(name.strip()):
                continue            # `keys / <NAME>`: any row of the group
            assert name in names, "%s: doctor has no row %s / %s" % (title, grp, name)


    def test_no_em_or_en_dash(self):
        t = text()
        for ch, label in (("\u2014", "em dash"), ("\u2013", "en dash")):
            lines = [i + 1 for i, line in enumerate(t.splitlines()) if ch in line]
            assert not lines, "%s on lines %s" % (label, lines)


    def test_no_secrets_or_private_details(self):
        t = text()
        assert not re.search(r"\b(sk-[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{12,})", t)
        assert banned_words.found(t) == [], banned_words.found(t)


    def test_markdown_fences_balanced(self):
        assert text().count("```") % 2 == 0


    # ---- against the real lpc, when lp.lpc is in this tree (lpc/main after M0 merges) ----

    @staticmethod
    def _doctor_module():
        try:
            from lp.lpc import cmd_doctor
        except Exception:
            return None
        return cmd_doctor


    def test_doctor_tables_match_cmd_doctor_source(self):
        cd = self._doctor_module()
        if cd is None:
            self.skipTest("lp.lpc not in this tree yet")
        assert set(cd.PROVIDER_KEYS) == DOCTOR["keys"]
        assert set(cd.TOOLS) == DOCTOR["tools"]
        assert {n for n, _ in cd.LOCAL_AI} == DOCTOR["local ai"]


    def test_doctor_refs_against_real_lpc_doctor_json(self):
        if self._doctor_module() is None:
            self.skipTest("lp.lpc not in this tree yet")
        import lp
        tmp_path = tempfile.mkdtemp(prefix="lpcdocs-ts-")
        self.addCleanup(shutil.rmtree, tmp_path, True)
        tree = os.path.dirname(os.path.dirname(os.path.abspath(lp.__file__)))
        env = dict(os.environ, LP_HOME=str(tmp_path), LPC_API_OFF="1", LPC_NO_BROWSER="1",
                   PYTHONPATH=os.pathsep.join([tree] + [p for p in [os.environ.get("PYTHONPATH")] if p]))
        for k in list(DOCTOR["keys"]) + ["LPC_BIN_DIR", "LPC_MANIFEST_URL", "LPC_BIN_VERSION", "LPC_API_BASE"]:
            env.pop(k, None)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "doctor", "--json"], capture_output=True, env=env,
                           cwd=str(tmp_path), timeout=60)
        assert r.returncode == 0, r.stderr.decode(errors="replace")
        rows = json.loads(r.stdout)
        if isinstance(rows, dict):      # lpc's JSON envelope: {"ok", "checks": [...], "command", "exit_code"}
            rows = rows["checks"]
        real = {(x["group"], x["name"]) for x in rows}
        groups = {g for g, _ in real}
        for title, grp, name in doctor_refs():
            if DOCTOR[grp] is None or PLACEHOLDER.fullmatch(name.strip()):
                continue
            assert (grp, name) in real, "%s: real lpc doctor prints no %s / %s" % (title, grp, name)
        assert groups <= set(DOCTOR)
        # the text the doc quotes for the API-down case is what doctor really prints
        api = [x for x in rows if (x["group"], x["name"]) == ("logicpacks", "api")][0]
        assert api["ok"] is False and "not answering: own keys and local models only" in api["detail"]
        assert "not answering: own keys and local models only" in text()
        lpws = [x for x in rows if (x["group"], x["name"]) == ("binaries", "lpws")][0]
        assert "not installed (lpc fetches it on first use)" in lpws["detail"]
        assert "not installed (lpc fetches it on first use)" in text()


if __name__ == "__main__":
    unittest.main()
