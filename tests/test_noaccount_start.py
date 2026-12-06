"""The start flow (logicpacks.io/install with a repo) runs with no @handle: preferences and the built-in skill must not error."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def lp(home, *args):
    env = dict(os.environ, HOME=home, USERPROFILE=home, LP_HOME=os.path.join(home, ".logicpacks"), LP_MASTER_BACKEND="file", PYTHONPATH=ROOT)
    return subprocess.run([sys.executable, "-m", "lp"] + list(args), env=env, capture_output=True, text=True, timeout=120)


class NoAccount(unittest.TestCase):
    def test_me_without_handle(self):
        with tempfile.TemporaryDirectory() as h:
            r = lp(h, "me", "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIsNone(json.loads(r.stdout)["handle"])
            r = lp(h, "me")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("No preferences saved yet", r.stdout)

    def test_mcp_install_opencode_writes_builtin_skill_without_handle(self):
        with tempfile.TemporaryDirectory() as h:
            os.makedirs(os.path.join(h, ".config", "opencode"))
            r = lp(h, "mcp", "install", "opencode", "--apply")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("not installed", r.stdout)
            cfg = json.load(open(os.path.join(h, ".config", "opencode", "opencode.json")))
            self.assertIn("logicpacks", cfg["mcp"])
            self.assertTrue(os.path.isfile(os.path.join(h, ".config", "opencode", "skill", "logicpacks", "SKILL.md")))


if __name__ == "__main__":
    unittest.main()


class ResolveRegistrySpace(unittest.TestCase):
    """`share/unshare <space-id> @h` work for a space the owner has no local copy of (an agent made it with space init elsewhere)."""

    def test_falls_back_to_registry(self):
        from unittest import mock
        from lp import client, simple, util
        with tempfile.TemporaryDirectory() as h, mock.patch.dict(os.environ, {"HOME": h, "LP_HOME": os.path.join(h, ".logicpacks"),
                                                                              "LP_MASTER_BACKEND": "file", "LP_SPACES_PATH": os.path.join(h, "none")}):
            seen = []

            class R:
                def __init__(self, *a, **k):
                    pass

                def get(self, path, auth=False):
                    seen.append(path)
                    if path == "/v1/spaces/agency-x":
                        return {"id": "agency-x"}
                    raise util.LpError("404")
            with mock.patch.object(client, "have_identity", return_value=True), mock.patch.object(client, "Registry", R):
                self.assertEqual(simple.resolve_thing("agency-x"), ("space", "agency-x"))
                with self.assertRaises(util.LpError):
                    simple.resolve_thing("nope-y")
            self.assertIn("/v1/spaces/agency-x", seen)
