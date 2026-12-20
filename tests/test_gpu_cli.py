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
                                                         "minutes": 60, "previews": True}), \
                mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA"), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            gpu.cmd_launch(a)
            gpu.cmd_launch(a)
        self.assertEqual(err.getvalue().count("Free compute comes with free risks"), 1)

    PRE = {"preview": True, "limit_gb": 25, "max_credits": 12, "message": "Up to 12 credits. Downloads and uploads together: 25 GB."}
    RUN = {"id": "gl_x", "state": "running", "gpu": "RTX 3060", "dph": 0.06, "minutes": 60}

    CONFIG = {"previews": True}

    def sponsored(self, answers, typed=None, argv=()):
        import io
        a, out, err = parse("gpu", "launch", "--credits", *argv), io.StringIO(), io.StringIO()
        inp = io.StringIO(typed or "")
        inp.isatty = err.isatty = lambda: typed is not None
        calls = []

        def api(method, path, body=None, auth=True):
            if path == "/config":
                return self.CONFIG
            calls.append(body)
            x = answers.pop(0)
            if isinstance(x, Exception):
                raise x
            return x
        with mock.patch.object(gpu, "api", side_effect=api), mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA"), \
                mock.patch.object(gpu, "_notice_once"), mock.patch("sys.stdin", inp), mock.patch("sys.stderr", err), \
                mock.patch.dict(gpu.D.OUT, json="--json" in argv), \
                mock.patch("sys.stdout", out):
            try:
                gpu.cmd_launch(a)
                e = None
            except LpError as x:
                e = x
        return calls, out.getvalue(), err.getvalue(), e

    def test_limit_is_shown_before_the_question(self):
        calls, out, err, e = self.sponsored([self.PRE, self.RUN], "y\n")
        self.assertIsNone(e)
        self.assertLess(err.index("25 GB"), err.index("Launch it?"))
        self.assertIs(calls[0]["preview"], True)
        self.assertNotIn("preview", calls[1])
        self.assertEqual(calls[1]["shown_limit_gb"], 25)
        for typed in ("n\n", "\n", ""):
            calls, out, err, e = self.sponsored([self.PRE], typed)
            self.assertEqual((len(calls), str(e)), (1, "not launched"))

    def test_yes_shows_the_limit_and_confirms_it(self):
        for typed, argv in ((None, ("--yes",)), ("", ("--yes",)), (None, ("--yes", "--json"))):
            calls, out, err, e = self.sponsored([self.PRE, self.RUN], typed, argv)
            self.assertEqual((e, len(calls), calls[1]["shown_limit_gb"]), (None, 2, 25))
            self.assertIn("25 GB", err)
            self.assertNotIn("Launch it?", err)
            self.assertNotIn("Not confirmed", err)

    def test_without_a_yes_nothing_is_confirmed(self):
        for typed, argv in ((None, ()), (None, ("--json",)), ("y\n", ("--json",))):
            calls, out, err, e = self.sponsored([self.RUN], typed, argv)
            self.assertEqual((e, len(calls)), (None, 1))
            self.assertFalse({"shown_limit_gb", "preview"} & set(calls[0]))
            self.assertIn("add --yes", err)
            self.assertIn("gl_x", out)

    def test_a_launch_is_never_sent_twice(self):
        """The server takes the launch and restarts before it answers: the command must not send it again."""
        import json
        import socket
        import threading
        from lp import deploy, net
        got = []

        def one(c):
            f = c.makefile("rb")
            for line in iter(f.readline, b""):
                n = 0
                for h in iter(f.readline, b"\r\n"):
                    if not h:
                        return
                    if h.lower().startswith(b"content-length"):
                        n = int(h.split(b":")[1])
                if line.startswith(b"GET /v1/gpu/config "):
                    c.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 18\r\n\r\n{"previews": true}')
                    continue
                pre = json.loads(f.read(n)).get("preview")
                got.append("preview" if pre else "launch")
                if not pre:
                    f.close()
                    c.close()
                    return
                r = json.dumps(self.PRE).encode()
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(r) + r)

        def serve(s):
            while True:
                try:
                    c, _ = s.accept()
                except OSError:
                    return
                threading.Thread(target=one, args=(c,), daemon=True).start()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(8)
        threading.Thread(target=serve, args=(s,), daemon=True).start()
        self.addCleanup(s.close)
        self.addCleanup(net.close_all)
        with mock.patch.object(deploy, "API", "http://127.0.0.1:%d" % s.getsockname()[1]), \
                mock.patch.object(deploy, "lpd_token", return_value="t"), mock.patch.object(gpu, "_ssh_key", return_value="k"), \
                mock.patch.object(gpu, "_notice_once"), mock.patch("sys.stderr"):
            for argv, want in ((("--yes",), ["preview", "launch"]), ((), ["launch"])):
                got.clear()
                with self.assertRaises(LpError):
                    gpu.cmd_launch(parse("gpu", "launch", "--credits", *argv))
                self.assertEqual(got, want)

    def test_nothing_is_sent_to_a_server_that_would_rent_on_a_preview(self):
        """An older server takes a preview for a launch, before the person said yes."""
        for config in ({}, {"previews": False}, {"previews": "true"}, {"error": "x"}):
            with mock.patch.object(type(self), "CONFIG", config):
                for typed, argv in (("y\n", ()), ("n\n", ()), (None, ("--yes",)), (None, ("--yes", "--json")), (None, ()), (None, ("--json",))):
                    calls, out, err, e = self.sponsored([], typed, argv)
                    self.assertEqual((calls, e.code, out), ([], 2, ""))
                    self.assertEqual(str(e), "Starting GPUs is briefly unavailable. Nothing was started or charged. Please try again later.")
                    self.assertNotIn("Launch it?", err)
        with mock.patch.object(gpu, "api", side_effect=LpError("cannot reach the server")) as api:      # the question itself fails: no launch either
            for argv in ((), ("--yes",)):
                with mock.patch.object(gpu, "_ssh_key", return_value="k"), mock.patch.object(gpu, "_notice_once"), mock.patch("sys.stderr"):
                    self.assertRaises(LpError, gpu.cmd_launch, parse("gpu", "launch", "--credits", *argv))
        self.assertEqual({c.args[:2] for c in api.call_args_list}, {("GET", "/config")})

    def test_status_stop_and_own_account_do_not_need_previews(self):
        from lp.machine import store
        paths = []

        def api(method, path, body=None, auth=True):
            paths.append(path)
            return dict(self.RUN, billed=1)
        with mock.patch.object(gpu, "api", side_effect=api), mock.patch.object(gpu, "_out"), mock.patch.object(store, "config", return_value=dict(store.DEFAULTS, allow_rent=True)), \
                mock.patch("lp.machine.core.up", return_value={"id": "gpu-abc", "dph": 0.4}) as up:
            gpu.cmd_status(parse("gpu", "status", "gl_x"))
            gpu.cmd_stop(parse("gpu", "stop", "gl_x"))
            gpu.cmd_launch(parse("gpu", "launch", "--hours", "1"))
        self.assertEqual(paths, ["/launch/gl_x", "/launch/gl_x/stop"])
        up.assert_called_once()

    def test_an_accidental_launch_is_not_repeated(self):
        calls, out, err, e = self.sponsored([self.RUN], "y\n")
        self.assertEqual((e, len(calls)), (None, 1))
        self.assertIn("gl_x: running", out)

    def test_lower_limit_is_shown_again(self):
        def less():
            x = LpError("only machines with 25 GB are left")
            x.http = 409
            return x
        calls, out, err, e = self.sponsored([dict(self.PRE, limit_gb=100), less(), self.PRE, self.RUN], "y\ny\n")
        self.assertEqual((e, [c.get("shown_limit_gb") for c in calls]), (None, [None, 100, None, 25]))
        self.assertEqual(err.count("Launch it?"), 2)
        calls, out, err, e = self.sponsored([dict(self.PRE, limit_gb=100), less()], None, ("--yes",))
        self.assertEqual((len(calls), e.http), (2, 409))   # nobody to ask: nothing is rented

    def test_status_shows_the_traffic_warning(self):
        t = {"gb": 13, "limit_gb": 25, "level": 50, "saved": False, "note": "Half of the 25 GB is used.", "copy": "scp -P 1 root@h:/workspace ."}
        self.assertEqual(gpu._traffic({"traffic": dict(t, level=0, note=None)}) + gpu._traffic({}), "")
        self.assertIn("copy your files: scp", gpu._traffic({"traffic": t}))
        self.assertNotIn("scp", gpu._traffic({"traffic": dict(t, saved=True)}))
        import contextlib
        import io
        for argv, d in ((["gl_x"], dict(self.RUN, traffic=t)), ([], {"launches": [dict(self.RUN, traffic=t)]})):
            out = io.StringIO()
            with mock.patch.object(gpu, "api", return_value=d), mock.patch.object(gpu, "_tok", return_value="t"), \
                    contextlib.redirect_stdout(out):
                gpu.cmd_status(parse("gpu", "status", *argv))
            self.assertIn("Half of the 25 GB is used.", out.getvalue())

    def test_core_refuses_unlisted_image(self):
        from lp.machine import core
        with self.assertRaises(LpError):
            core.up("gpu", vast_image="evil/miner:latest")


if __name__ == "__main__":
    unittest.main()
