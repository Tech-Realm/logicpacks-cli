"""`logicpacks uninstall` removes what lp installed (program, PATH line, MCP entries, managed skills) and keeps the vault,
identity and notes unless --purge."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import ROOT, free_port  # noqa: E402


class Uninstall(unittest.TestCase):
    def setUp(self):
        self.h = tempfile.mkdtemp(prefix="lp-un-")
        self.lp = os.path.join(self.h, ".logicpacks")
        for d in ("bin", "shim-bin", "ledgers/me/main", "spaces"):
            os.makedirs(os.path.join(self.lp, d))
        for f in ("vault.bin", "identity.bin", "config.json", "bin/lp", "keyd.log"):
            open(os.path.join(self.lp, f), "w").write("{}" if f.endswith(".json") else "x")
        open(os.path.join(self.lp, "ledgers/me/main/note.md"), "w").write("# n\n")
        open(os.path.join(self.h, ".zshrc"), "w").write("alias x=y\n\nexport PATH=\"$HOME/.logicpacks/bin:$PATH\"  # LogicPacks lp\n")
        os.makedirs(os.path.join(self.h, ".cursor"))
        json.dump({"mcpServers": {"logicpacks": {"command": "lp"}, "other": {"command": "o"}}}, open(os.path.join(self.h, ".cursor/mcp.json"), "w"))
        os.makedirs(os.path.join(self.h, ".codex"))
        open(os.path.join(self.h, ".codex/config.toml"), "w").write('model = "x"\n\n[mcp_servers.logicpacks]\ncommand = "lp"\nargs = ["mcp"]\n\n[other]\na = 1\n')
        for n, managed in (("mine", False), ("write-as-me", True)):
            d = os.path.join(self.h, ".claude/skills", n)
            os.makedirs(d)
            open(os.path.join(d, "SKILL.md"), "w").write("x")
            if managed:
                open(os.path.join(d, ".lp-managed"), "w").write("x")
        self.env = dict(os.environ, HOME=self.h, USERPROFILE=self.h, LP_HOME=self.lp, PYTHONPATH=ROOT, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1",
                        LP_MASTER_BACKEND="file", LP_KEYD_PORT=str(free_port()), LP_RELAY_PORT=str(free_port()), PATH="/usr/bin:/bin")

    def tearDown(self):
        shutil.rmtree(self.h, ignore_errors=True)

    def run_lp(self, *a):
        return subprocess.run([sys.executable, "-m", "lp"] + list(a), env=self.env, capture_output=True, text=True, cwd=ROOT,
                              stdin=subprocess.DEVNULL, timeout=120)

    def test_keeps_data_removes_program(self):
        p = self.run_lp("uninstall")
        self.assertNotEqual(p.returncode, 0, "asks first; without a terminal it needs --yes")
        self.assertTrue(os.path.exists(os.path.join(self.lp, "bin/lp")))
        p = self.run_lp("uninstall", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        for gone in ("bin", "shim-bin", "keyd.log"):
            self.assertFalse(os.path.exists(os.path.join(self.lp, gone)), gone)
        for kept in ("vault.bin", "identity.bin", "config.json", "ledgers/me/main/note.md"):
            self.assertTrue(os.path.exists(os.path.join(self.lp, kept)), kept)
        rc = open(os.path.join(self.h, ".zshrc")).read()
        self.assertNotIn(".logicpacks/bin", rc)
        self.assertIn("alias x=y", rc)
        cur = json.load(open(os.path.join(self.h, ".cursor/mcp.json")))
        self.assertEqual(list(cur["mcpServers"]), ["other"])
        toml = open(os.path.join(self.h, ".codex/config.toml")).read()
        self.assertNotIn("logicpacks", toml)
        self.assertIn("[other]", toml)
        self.assertTrue(os.path.exists(os.path.join(self.h, ".claude/skills/mine/SKILL.md")), "unmanaged skill untouched")
        self.assertFalse(os.path.exists(os.path.join(self.h, ".claude/skills/write-as-me")))

    def test_purge(self):
        self.assertEqual(self.run_lp("uninstall", "--yes", "--purge").returncode, 0)
        self.assertEqual(os.listdir(self.lp) if os.path.isdir(self.lp) else [], [])


if __name__ == "__main__":
    unittest.main()
