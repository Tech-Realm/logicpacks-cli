"""First run of someone else's pack needs the person's OK, enforced by lp: no flag or env var skips it."""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import Registry, User  # noqa: E402


class Consent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-consent-")
        cls.reg = Registry()
        cls.a = User("alice_c", cls.reg.url, cls.base)
        cls.b = User("bob_c", cls.reg.url, cls.base)
        for u in (cls.a, cls.b):
            u.env["LP_NO_NOTICES"] = "1"
            u.lp("login", "--handle", u.name)
        d = os.path.join(cls.base, "src", "hello")
        os.makedirs(d)
        open(os.path.join(d, "README.md"), "w").write("# Hello\n\nPrints hello for a name.\n")
        open(os.path.join(d, "hello.py"), "w").write("print('hello')\n")
        cls.a.lp("push", d, "--space", "alice-tools")
        cls.a.lp("share", "alice-tools", "@bob_c", "--role", "read")
        import json
        inv = json.loads(cls.b.lp("invites", "--json").stdout)
        cls.b.lp("invite", "accept", (inv.get("incoming") or inv.get("invites") or inv)[0]["id"])

    @classmethod
    def tearDownClass(cls):
        for u in (cls.a, cls.b):
            u.stop()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_rules_in_process(self):
        """Runs anywhere (no dialog pops): desktop Mac = dialog only, env vars change nothing, forged entries do not count."""
        import json
        from lp import consent, util
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = self.b.home
        os.environ["LP_MASTER_BACKEND"] = "file"
        pd = {"version": "9.9.9", "summary": "t"}
        pdir = os.path.join(self.b.home, "spaces", "x-space", "p")
        calls = []
        saved = (consent.gui, consent._dialog, consent._tty)
        try:
            consent.gui = lambda: True
            consent._dialog = lambda t: calls.append("dialog") or False
            consent._tty = lambda t: calls.append("tty") or True
            os.environ["LP_NO_DIALOG"] = "1"
            os.environ["SSH_CONNECTION"] = "1.2.3.4 1 5.6.7.8 22"
            with self.assertRaises(util.LpError):
                consent.ensure("x-space/p", pdir, pd)
            self.assertEqual(calls, ["dialog"], "a desktop Mac asks with the dialog only; env vars do not switch to the terminal")
            # a hand-written entry (no valid HMAC) does not count
            json.dump({"x-space/p": {"version": "9.9.9", "how": "dialog", "at": "now", "mac": "0" * 64}},
                      open(os.path.join(self.b.home, "consent.json"), "w"))
            self.assertFalse(consent.allowed("x-space/p", pd))
            consent.record([("x-space/p", "9.9.9")], "dialog")
            self.assertTrue(consent.allowed("x-space/p", pd))
            self.assertFalse(consent.allowed("x-space/p", {"version": "9.9.10"}), "a new version asks again")
        finally:
            consent.gui, consent._dialog, consent._tty = saved
            for k in ("LP_NO_DIALOG", "SSH_CONNECTION", "LP_MASTER_BACKEND"):
                os.environ.pop(k, None)
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old

    def test_consent(self):
        from lp import consent
        if consent.gui():
            self.skipTest("desktop Mac: lp would show the real dialog; the end-to-end run is covered on Linux CI")
        ref = "alice-tools/hello"
        # the author runs their own pack without being asked
        self.assertEqual(self.a.lp("run", "--pack", ref, "--", "echo", "own").stdout.strip(), "own")
        # an agent (no terminal, no screen) is refused, and no env var or flag gets around it
        p = self.b.lp("run", "--pack", ref, "--", "echo", "ran", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("logicpacks pack allow alice-tools/hello", p.stderr)
        self.assertIn("needs_user_confirmation", p.stderr)
        # MCP: a structured answer with the exact prompt
        import json
        import subprocess
        from helpers import ROOT
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_pack", "arguments": {"pack": ref, "command": "echo hi"}}}]
        m = subprocess.run([sys.executable, "-m", "lp", "mcp"], input="\n".join(json.dumps(x) for x in msgs) + "\n", env=self.b.env,
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        r = [json.loads(x) for x in m.stdout.strip().splitlines()][-1]["result"]["structuredContent"]
        self.assertTrue(r["needs_user_confirmation"])
        self.assertIn("alice-tools/hello", r["prompt"])
        self.assertNotIn("ran", p.stdout)
        p = self.b.lp("pack", "check", ref, check=False)
        self.assertNotEqual(p.returncode, 0)
        p = self.b.lp("pack", "allow", ref, check=False)
        self.assertIn("only your user can allow", p.stderr)
        # the person says no at the terminal: nothing runs
        p = self.b.lp_tty("run", "--pack", ref, "--", "echo", "ran", answer="no", human=None)
        self.assertIn("did not allow", p.stderr)
        # the person allows it once; later runs (and agents) go ahead
        p = self.b.lp_tty("run", "--pack", ref, "--", "echo", "ran", answer="RUN", human=None)
        self.assertIn("ran", p.stdout, p.stderr)
        self.assertEqual(self.b.lp("run", "--pack", ref, "--", "echo", "again").stdout.strip(), "again")
        self.b.lp("pack", "allow", ref, "--revoke")
        self.assertNotEqual(self.b.lp("run", "--pack", ref, "--", "echo", "x", check=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()
