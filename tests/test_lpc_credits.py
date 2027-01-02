"""lpc credits: the credits part of whoami. 3 signed out, 4 with the LogicPacks API down (last known numbers in the error),
0 with --cached. Offline only: the API is a closed port, the key is made up."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE_KEY = "lpk_" + "creditstest" + "0123456789abcdef"


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Credits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-credits-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k != "LOGICPACKS_API_KEY"}
        self.env.update(LP_HOME=os.path.join(self.tmp, "lp"), HOME=os.path.join(self.tmp, "home"), PYTHONPATH=ROOT,
                        LP_NO_UPDATE_CHECK="1", LPC_API_BASE="http://127.0.0.1:%d" % _closed_port(), LPC_NO_BROWSER="1")

    def lpc(self, *args, **env):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "credits"] + list(args), capture_output=True, text=True,
                           env=dict(self.env, **env), timeout=60, cwd=self.tmp)
        return r

    def test_signed_out_is_3(self):
        r = self.lpc("--json")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["error"]["code"], "not_signed_in")
        self.assertIn("lpc login", d["error"]["hint"])
        self.assertIn("lpc keys add", d["error"]["hint"])

    def test_api_down_is_4_and_never_prints_the_key(self):
        r = self.lpc("--json", LOGICPACKS_API_KEY=FAKE_KEY)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["error"]["code"], "api_unavailable")
        self.assertIn("not answering", d["error"]["message"])
        self.assertNotIn(FAKE_KEY[8:], r.stdout + r.stderr)
        h = self.lpc(LOGICPACKS_API_KEY=FAKE_KEY)
        self.assertEqual(h.returncode, 4)
        self.assertIn("not answering", h.stderr)

    def test_cached_is_0_with_the_whoami_fields(self):
        r = self.lpc("--cached", "--json", LOGICPACKS_API_KEY=FAKE_KEY)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = json.loads(r.stdout)
        for k in ("handle", "plan", "credits", "checked", "api"):
            self.assertIn(k, d)

    def test_registered_everywhere(self):
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import main, cmd_credits
        finally:
            sys.path.remove(ROOT)
        self.assertIn("credits", main.COMMANDS)
        self.assertEqual(set(cmd_credits.SPEC["exits"]) >= {"not_signed_in", "api_unavailable"}, True)
        with open(os.path.join(ROOT, "lp", "lpc", "llms.txt"), encoding="utf-8") as f:
            self.assertIn("lpc credits", f.read())


if __name__ == "__main__":
    unittest.main()
