import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import lint, scaffold, workflow  # noqa: E402


def write(p, s):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(s)


class TestWorkflow(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.environ["LP_HOME"] = os.path.join(self.d, "home")
        os.environ["LP_SPACES_PATH"] = self.d
        os.environ["LP_REGISTRY"] = "http://127.0.0.1:9"
        self.space = os.path.join(self.d, "space-demo")
        scaffold.init_space(self.space, "demo", "Demo", "testing", "ada")
        a = scaffold.new_pack(self.space, "make-title", "testing")
        write(os.path.join(a, "code", "make.py"),
              "import os\nopen(os.environ['LP_OUTPUTS'],'a').write('TITLE=' + os.environ['LP_IN_TOPIC'].upper() + '\\n')\n")
        write(os.path.join(a, "outcome", "checks.yaml"),
              "checks:\n  - name: has-input\n    run: python3 -c \"import os;print(os.environ['LP_IN_TOPIC'])\"\n    expect_stdout: rocket\n")
        b = scaffold.new_pack(self.space, "make-page", "testing")
        write(os.path.join(b, "outcome", "checks.yaml"),
              "checks:\n  - name: title-passed\n    run: python3 -c \"import os;print(os.environ['LP_IN_HEADING'])\"\n    expect_stdout: ROCKET\n")
        w = scaffold.new_pack(self.space, "launch-page", "testing")
        write(os.path.join(w, "workflow.yaml"),
              "steps:\n  - id: title\n    use: demo/make-title@0.1.0\n    with: {topic: \"${{ inputs.topic }}\"}\n"
              "    run: python3 code/make.py\n    outputs: [TITLE]\n"
              "  - id: page\n    use: demo/make-page@0.1.0\n    with:\n      heading: \"${{ steps.title.outputs.TITLE }}\"\n")
        write(os.path.join(w, "outcome", "checks.yaml"),
              "checks:\n  - name: final\n    run: python3 -c \"import os;print(os.environ['LP_OUT_TITLE_TITLE'])\"\n    expect_stdout: ROCKET\n")
        self.w = w

    def tearDown(self):
        shutil.rmtree(self.d)
        for k in ("LP_HOME", "LP_SPACES_PATH", "LP_REGISTRY"):
            os.environ.pop(k, None)

    def test_lint_ok(self):
        rep, _ = lint.lint(self.space)
        self.assertTrue(rep.ok, rep.text())
        self.assertTrue([p for p in rep.packs if p["name"] == "launch-page"][0]["workflow"])

    def test_lint_errors(self):
        write(os.path.join(self.w, "workflow.yaml"),
              "steps:\n  - id: page\n    use: demo/make-page\n    with: {heading: \"${{ steps.title.outputs.TITLE }}\"}\n"
              "  - id: title\n    use: demo/make-title@9.9.9\n")
        rep, _ = lint.lint(self.space)
        m = " | ".join(e["msg"] for e in rep.errors)
        self.assertIn("pin a version", m)
        self.assertIn("does not run before it", m)
        self.assertIn("pinned to 9.9.9", m)

    def test_run_ok(self):
        rec = workflow.run_workflow("demo/launch-page", {"topic": "rocket"}, out=open(os.devnull, "w"))
        self.assertTrue(rec["ok"], rec)
        self.assertEqual([s["ok"] for s in rec["steps"]], [True, True])
        # the result the person asked for is shown, not only kept in runs/<id>.json
        self.assertEqual(rec["outputs"]["title.TITLE"], "ROCKET")
        import io
        from lp import mcp
        buf = io.StringIO()
        workflow.print_outputs(rec, buf)
        self.assertIn("title.TITLE = ROCKET", buf.getvalue())
        self.assertEqual(mcp._outputs_from("DONE\n" + buf.getvalue()), {"title.TITLE": "ROCKET"})

    def test_inputs_and_export_skill(self):
        from lp import packs, skillexport
        self.assertEqual(packs.pack_inputs(self.w, {}), ["topic"])
        name, md, run = skillexport.build("demo/launch-page")
        self.assertEqual(name, "launch-page")
        self.assertTrue(md.startswith("---\nname: launch-page\ndescription: \"Use when"))
        self.assertIn("--with topic=<topic>", md)
        self.assertIn("run --pack demo/launch-page", run)
        # workflow inputs also arrive as LP_IN_* (lp run --pack <workflow> --with topic=rocket)
        os.environ["LP_IN_TOPIC"] = "rocket"
        try:
            rec = workflow.run_workflow("demo/launch-page", {}, out=open(os.devnull, "w"))
        finally:
            os.environ.pop("LP_IN_TOPIC")
        self.assertTrue(rec["ok"], rec)

    def test_run_stops_on_failure(self):
        rec = workflow.run_workflow("demo/launch-page", {"topic": "boat"}, out=open(os.devnull, "w"))
        self.assertFalse(rec["ok"])
        self.assertEqual(len(rec["steps"]), 1)
        self.assertIn("title: checks failed: has-input", rec["failed"])


if __name__ == "__main__":
    unittest.main()
