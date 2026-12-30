"""The GitHub workflows lp writes never put a ${{ ... }} expression into a shell line: a branch named `x$(curl ...)` used to
run in the runner that holds LOGICPACKS_API_KEY (bug r2-deploy-ci-workflow-ref-name-injection). Every github.* value
goes through env: and the run line reads it as a quoted shell variable."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from lp import deploy as D

HERE = os.path.dirname(os.path.abspath(__file__))
ACTION = os.path.join(HERE, "..", "integrations", "github-action")


def run_blocks(text):
    """[(run text, {env name: value})] for every run: in a workflow / action file, without a YAML library: a run's text is
    its own line or its indented block, its env is the sibling env: mapping of the same step."""
    lines, out = text.split("\n"), []
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s*)(- )?run:\s?(.*)$", ln)
        if not m:
            continue
        ind = len(m.group(1)) + (2 if m.group(2) else 0)      # the indentation of the step's keys
        body = m.group(3)
        j = i + 1
        if body.strip() in ("|", ">", "|-", ">-"):
            body = []
            while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > ind):
                body.append(lines[j])
                j += 1
            body = "\n".join(body)
        start = i                                             # the step's first line (its "- ")
        while start > 0 and not re.match(r"^\s*- ", lines[start]):
            start -= 1
        if start != i:
            ind = len(lines[start]) - len(lines[start].lstrip()) + 2
        end = i + 1                                           # up to the next step / a less indented key
        while end < len(lines) and (not lines[end].strip() or (len(lines[end]) - len(lines[end].lstrip()) >= ind
                                                                and not re.match(r"^\s{%d}- " % (ind - 2), lines[end]))):
            end += 1
        env, k = {}, None
        for x in lines[start:end]:
            if re.match(r"^\s{%d}env:\s*$" % ind, x):
                k = True
                continue
            if k and re.match(r"^\s{%d}\S" % ind, x):
                k = None
            if k:
                e = re.match(r"^\s+([A-Z_][A-Z0-9_]*):\s*(.*)$", x)
                if e:
                    env[e.group(1)] = e.group(2)
        out.append((body, env))
    return out


def templates():
    for name in ("WORKFLOW", "WORKFLOW_KEY"):
        yield name, getattr(D, name) % {"app": "shop", "pip": "logicpacks>=1.0.46"}


class WorkflowEnv(unittest.TestCase):
    def test_no_expression_in_any_run_line(self):
        for name, text in templates():
            blocks = run_blocks(text)
            self.assertGreaterEqual(len(blocks), 4, name)
            for body, _ in blocks:
                self.assertNotIn("${{", body, "%s: %s" % (name, body))

    def test_the_branch_comes_from_env(self):
        for name, text in templates():
            seen = {}
            for body, env in run_blocks(text):
                if "--branch" not in body:
                    continue
                self.assertIn('--branch "$LP_BRANCH"', body, name)
                seen[env.get("LP_BRANCH")] = body
            self.assertEqual(set(seen), {"${{ github.ref_name }}", "${{ github.event.ref }}"}, name)
            self.assertIn("delete", seen["${{ github.event.ref }}"], name)

    def test_with_a_yaml_library_too(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("no PyYAML here; the line parser above covers it")
        for name, text in templates():
            for job in yaml.safe_load(text)["jobs"].values():
                for st in job["steps"]:
                    if "run" in st:
                        self.assertNotIn("${{", st["run"], name)
                        for v in re.findall(r"\$([A-Z_][A-Z0-9_]*)", st["run"]):
                            self.assertIn(v, st.get("env", {}), name)

    def test_the_action_and_its_workflows(self):
        files = [os.path.join(ACTION, "action.yml"), os.path.join(ACTION, "comment", "action.yml")]
        files += [os.path.join(ACTION, "workflows", f) for f in sorted(os.listdir(os.path.join(ACTION, "workflows")))]
        for p in files:
            with open(p) as f:
                for body, _ in run_blocks(f.read()):
                    self.assertNotIn("${{", body, p)

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs a POSIX bash (the workflows run on ubuntu-latest; bash on Windows is the WSL launcher)")
    def test_a_hostile_branch_name_is_only_data(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        flag = os.path.join(d, "pwned")
        evil = 'x$(touch %s)`touch %s`";touch %s;"' % (flag, flag, flag)
        for name, text in templates():
            for body, env in run_blocks(text):
                if "--branch" not in body:
                    continue
                r = subprocess.run(["bash", "-c", 'logicpacks() { printf "%s\\n" "$@"; }\n' + body],
                                   env={"PATH": os.environ.get("PATH", ""), "LP_BRANCH": evil}, capture_output=True, text=True, cwd=d)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn(evil, r.stdout.split("\n"), name)
                self.assertFalse(os.path.exists(flag), name)


class OldWorkflowNote(unittest.TestCase):
    OLD = ('      - run: logicpacks deploy --app shop --branch "${{ github.ref_name }}"\n        env:\n'
           '          LOGICPACKS_API_KEY: ${{ secrets.LOGICPACKS_API_KEY }}\n')

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        os.makedirs(os.path.join(self.d, ".github", "workflows"))
        self.p = os.path.join(self.d, ".github", "workflows", "logicpacks-deploy.yml")

    def test_an_old_file_gets_the_note(self):
        with open(self.p, "w") as f:
            f.write(self.OLD)
        n = D.old_ci_note(self.d)
        self.assertIn("lp deploy ci", n)
        self.assertIn("older lp", n)

    def test_a_new_file_and_no_file_get_none(self):
        self.assertIsNone(D.old_ci_note(self.d))
        for _, text in templates():
            with open(self.p, "w") as f:
                f.write(text)
            self.assertIsNone(D.old_ci_note(self.d))


if __name__ == "__main__":
    unittest.main()
