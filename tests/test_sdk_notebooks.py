"""Every SDK example notebook runs end to end in mock mode (LOGICPACKS_MOCK=1): no account, no network, nothing charged.
Needs nbclient + ipykernel (pip install nbclient ipykernel ipywidgets pillow pypdf); skipped without them. The notebooks are generated
by scripts/sdk_notebooks.py: this also checks that the files in logicpacks/examples are what that script writes."""
import json
import os
import re
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EX = os.path.join(ROOT, "logicpacks", "examples")
SECRETISH = re.compile(r"lpk_[A-Za-z0-9]{8,}|\bsk-[A-Za-z0-9_-]{16,}|Bearer [A-Za-z0-9._-]{12,}|LOGICPACKS_API_KEY=\S|-----BEGIN [A-Z ]*PRIVATE KEY")

try:
    import nbclient
    import nbformat
    HAVE = True
except ImportError:
    HAVE = False


class NotebooksTest(unittest.TestCase):
    def test_generated_files_are_current(self):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import sdk_notebooks as g
        with tempfile.TemporaryDirectory() as d:
            old = g.OUT
            g.OUT = d
            try:
                g.main()
            finally:
                g.OUT = old
            for f in sorted(os.listdir(d)):
                with open(os.path.join(d, f), encoding="utf-8") as a, open(os.path.join(EX, f), encoding="utf-8") as b:
                    self.assertEqual(a.read(), b.read(), "%s differs: run python3 scripts/sdk_notebooks.py" % f)
        self.assertGreaterEqual(len([f for f in os.listdir(EX) if f.endswith(".ipynb")]), 12)

    def test_no_outputs_shipped(self):
        for f in os.listdir(EX):
            if f.endswith(".ipynb"):
                nb = json.load(open(os.path.join(EX, f), encoding="utf-8"))
                self.assertFalse(any(c.get("outputs") for c in nb["cells"] if c["cell_type"] == "code"), f)

    @unittest.skipUnless(HAVE, "nbclient/nbformat not installed")
    def test_every_notebook_runs_in_mock_mode(self):
        env_keep = dict(os.environ)
        os.environ.update(LOGICPACKS_MOCK="1", LP_HOME=tempfile.mkdtemp(prefix="lp-nb-home-"), LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1",
                          PYTHONPATH=ROOT + os.pathsep + os.environ.get("PYTHONPATH", ""))
        os.environ.pop("LOGICPACKS_API_KEY", None)
        try:
            for f in sorted(os.listdir(EX)):
                if not f.endswith(".ipynb"):
                    continue
                with self.subTest(notebook=f), tempfile.TemporaryDirectory() as work:
                    nb = nbformat.read(os.path.join(EX, f), as_version=4)
                    nbclient.NotebookClient(nb, timeout=120, kernel_name="python3", resources={"metadata": {"path": work}}).execute()
                    text = json.dumps(nb)
                    self.assertIsNone(SECRETISH.search(text), "%s: an output looks like a secret" % f)
                    self.assertFalse([o for c in nb.cells for o in c.get("outputs", []) if o.get("output_type") == "error"], f)
        finally:
            os.environ.clear()
            os.environ.update(env_keep)


if __name__ == "__main__":
    unittest.main()
