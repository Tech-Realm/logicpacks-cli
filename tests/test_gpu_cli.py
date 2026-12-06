"""logicpacks gpu: parser, MCP tools, own-account (BYO) launch guard rails. No network."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-gpu-cli-"))
from lp import cli, gpu, mcp  # noqa: E402
from lp.util import LpError  # noqa: E402


def parse(*argv):
    p = cli.build_parser() if hasattr(cli, "build_parser") else None
    if p is None:
        import argparse
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="cmd")
        gpu.add_parsers(sub)
    return p.parse_args(list(argv))


class T(unittest.TestCase):
    def test_parser(self):
        a = parse("gpu", "launch", "--gpu", "4090", "--hours", "1")
        self.assertEqual((a.gcmd0, a.gpu, a.hours, a.image, a.grant), ("launch", "4090", 1.0, "pytorch", None))
        a = parse("gpu", "grant", "apply", "--idea", "x" * 40, "--github", "https://github.com/a", "--json")
        self.assertEqual((a.gcmd0, a.gcmd, a.json), ("grant", "apply", True))
        a = parse("gpu", "admin", "approve", "gg_x", "--credits", "90")
        self.assertEqual((a.acmd, a.id, a.credits), ("approve", "gg_x", "90"))

    def test_mcp_tools(self):
        names = {t["name"] for t in mcp.TOOLS}
        for n in ("gpu_prices", "gpu_grant_apply", "gpu_grant_status", "gpu_credits"):
            self.assertIn(n, names)
            self.assertIn(n, mcp.HANDLERS)

    def test_image_allowlist_matches_server(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        srv = os.path.join(here, "deployd", "gpu.py")
        if not os.path.exists(srv):
            self.skipTest("deployd not in this tree")
        txt = open(srv).read()
        for v in gpu.IMAGES.values():
            self.assertIn(v["image"], txt)

    def test_byo_needs_owner_opt_in(self):
        a = parse("gpu", "launch", "--gpu", "4090", "--hours", "1")
        from lp.machine import store
        with mock.patch.object(store, "config", return_value=dict(store.DEFAULTS, allow_rent=False)), \
                mock.patch("lp.machine.core.up") as up:
            with self.assertRaises(LpError) as e:
                gpu.cmd_launch(a)
            self.assertIn("opt-in", str(e.exception))
            up.assert_not_called()

    def test_byo_launch_caps(self):
        a = parse("gpu", "launch", "--gpu", "4090", "--hours", "2", "--max-spend", "1")
        from lp.machine import store
        rec = {"id": "gpu-abc", "gpu": "RTX 4090", "dph": 0.41, "deadline": 1}
        with mock.patch.object(store, "config", return_value=dict(store.DEFAULTS, allow_rent=True)), \
                mock.patch("lp.machine.core.up", return_value=rec) as up:
            gpu.cmd_launch(a)
        kw = up.call_args.kwargs
        self.assertEqual(up.call_args.args[0], "gpu")
        self.assertEqual((kw["provider"], kw["max_hours"], kw["max_price"]), ("vast", 2.0, 0.5))
        self.assertEqual(kw["vast_image"], gpu.IMAGES["pytorch"]["image"])
        a = parse("gpu", "launch", "--hours", "50")
        with mock.patch.object(store, "config", return_value=dict(store.DEFAULTS, allow_rent=True)):
            with self.assertRaises(LpError):
                gpu.cmd_launch(a)       # above hard_max_hours

    def test_first_sponsored_launch_prints_notice_once(self):
        import io
        a = parse("gpu", "launch", "--credits", "--gpu", "3060")
        with mock.patch.object(gpu, "api", return_value={"id": "gl_x", "state": "running", "gpu": "RTX 3060", "dph": 0.06,
                                                         "minutes": 60}), \
                mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA"), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            gpu.cmd_launch(a)
            gpu.cmd_launch(a)
        self.assertEqual(err.getvalue().count("Free compute comes with free risks"), 1)

    def test_core_refuses_unlisted_image(self):
        from lp.machine import core
        with self.assertRaises(LpError):
            core.up("gpu", vast_image="evil/miner:latest")


if __name__ == "__main__":
    unittest.main()
