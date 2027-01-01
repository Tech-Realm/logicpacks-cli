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


def setUpModule():
    # a launch on our credits says "not signed in" before anything else (r5-gpu-launch-signed-out-message): these tests are signed in
    p = mock.patch.object(gpu, "_signed_in", return_value="t")
    p.start()
    unittest.addModuleCleanup(p.stop)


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
        self.assertEqual((a.gcmd0, a.gpu, a.hours, a.image, a.grant), ("launch", "4090", 1.0, None, None))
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

    def test_a_running_machine_says_its_files_go_and_how_to_copy_them(self):
        import contextlib
        import io

        def say(d, *argv):
            o = io.StringIO()
            with mock.patch.object(gpu, "api", return_value=dict({"id": "gl_1", "gpu": "RTX 3090", "dph": 0.2, "billed": 1}, **d)), contextlib.redirect_stdout(o):
                gpu.run(parse("gpu", *argv))
            return o.getvalue()
        up = {"state": "running", "ssh": "ssh -p 41000 root@198.51.100.7"}
        copy, gone = "scp -r -P 41000 root@198.51.100.7:/root/YOUR_FILES .", "its files are deleted when it ends"
        low = {"level": 0, "note": None, "copy": "scp theirs", "saved": False}       # below 50% the server sends a command but no text
        for d in (up, dict(up, file_store=False), dict(up, traffic=low)):
            self.assertIn(gone, say(d, "status", "gl_1"))
            self.assertIn(copy, say(d, "status", "gl_1"))
        kept = say(dict(up, file_store=True, traffic=low), "status", "gl_1")        # a store, but nobody knows whether a job saves there
        self.assertIn("except results that a job saved to your file store", kept)
        saving = say(dict(up, file_store=True, traffic=dict(low, saved=True)), "status", "gl_1")
        self.assertIn("are being saved to your file store; other files on it are deleted", saving)
        for x in (kept, saving):
            self.assertNotIn(gone, x)
            self.assertIn(copy, x)
        with mock.patch.object(gpu, "_tok", return_value="t"):                       # the list of all GPUs says it too
            o = io.StringIO()
            with mock.patch.object(gpu, "api", return_value={"launches": [dict(up, id="gl_1", gpu="RTX 3090", dph=0.2)]}), contextlib.redirect_stdout(o):
                gpu.run(parse("gpu", "status"))
            self.assertIn(copy, o.getvalue())
        self.assertNotIn("scp", say({"state": "creating"}, "status", "gl_1"))
        self.assertEqual(say(dict(up, traffic={"note": "80% used", "copy": "scp theirs"}), "status", "gl_1").count("scp"), 1)
        self.assertIn("Files that were only on it are deleted", say({"state": "destroyed", "started": 1.0}, "stop", "gl_1"))
        self.assertIn("are deleted when it ends", say({"state": "running", "started": 1.0}, "stop", "gl_1"))     # the provider has not confirmed yet
        self.assertNotIn("deleted", say({"state": "destroyed", "started": None}, "stop", "gl_1"))                # it never ran

    def test_the_image_is_sent_only_when_it_was_chosen(self):
        sent = []
        d = {"id": "gl_1", "state": "running", "gpu": "RTX 3090", "dph": 0.2, "minutes": 60}
        with mock.patch.object(gpu, "_launch_sponsored", side_effect=lambda a, b: sent.append(b) or dict(d)), \
                mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA x"), mock.patch.object(gpu, "_notice_once"), mock.patch.object(gpu, "_out"), \
                mock.patch.object(gpu, "api", return_value={"id": "gg_1", "status": "approved"}):      # the grant is looked up first
            for argv in (("--credits",), ("--credits", "--image", "pytorch"), ("--grant", "gg_1", "--image", "ollama")):
                gpu.cmd_launch(parse("gpu", "launch", *argv))
        self.assertEqual([b.get("image") for b in sent], [None, "pytorch", "ollama"])
        self.assertNotIn("image", sent[0])                        # the server decides then
        with self.assertRaises(LpError):
            gpu.cmd_launch(parse("gpu", "launch", "--credits", "--image", "evil/miner"))

    def test_credits_are_gpu_time_not_money(self):
        import contextlib, io
        for js in (False, True):
            for env in ({}, {"LP_MONEY": "usd"}):
                out = io.StringIO()
                with mock.patch.object(gpu, "api", lambda *a, **k: {"handle": "a", "balance": 60, "usd_equivalent": 0.6, "unit": "1 credit = $0.01"}), \
                     mock.patch.dict(gpu.D.OUT, {"json": js}), mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                    gpu.cmd_credits(None)
                self.assertIn("60", out.getvalue())
                self.assertNotIn("usd", out.getvalue())
                self.assertNotIn("$", out.getvalue())
                if not js:
                    self.assertIn("GPU credits are GPU time: a bigger card uses them faster", out.getvalue())

    def test_first_sponsored_launch_prints_notice_once(self):
        import io
        a = parse("gpu", "launch", "--credits", "--gpu", "3060", "--yes")
        with mock.patch.object(gpu, "api", return_value={"id": "gl_x", "state": "running", "gpu": "RTX 3060", "dph": 0.06,
                                                         "minutes": 60, "previews": True}), \
                mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA"), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            gpu.cmd_launch(a)
            gpu.cmd_launch(a)
        self.assertEqual(err.getvalue().count("independent GPU cloud hosts"), 1)
        self.assertNotIn("Free compute", err.getvalue())      # a --credits launch uses no grant (r3-gpu-credits-launch-grant-notice)

    PRE = {"preview": True, "limit_gb": 25, "max_credits": 12, "message": "Up to 12 credits. Downloads and uploads together: 25 GB."}
    RUN = {"id": "gl_x", "state": "running", "gpu": "RTX 3060", "dph": 0.06, "minutes": 60}

    CONFIG = {"previews": True}

    def sponsored(self, answers, typed=None, argv=(), on_call=None):
        import io
        if "--json" in argv and "--yes" in argv and "--max-credits" not in argv:
            argv += ("--max-credits", "12")
        a, out, err = parse("gpu", "launch", "--credits", *argv), io.StringIO(), io.StringIO()
        inp = io.StringIO(typed or "")
        inp.isatty = err.isatty = lambda: typed is not None
        calls = []
        self.rc = None

        def api(method, path, body=None, auth=True):
            if path == "/config":
                return self.CONFIG
            calls.append(body)
            if on_call:
                on_call(body, err.getvalue())
            x = answers.pop(0)
            if isinstance(x, Exception):
                raise x
            return x
        with mock.patch.object(gpu, "api", side_effect=api), mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA"), \
                mock.patch.object(gpu, "_notice_once"), mock.patch("sys.stdin", inp), mock.patch("sys.stderr", err), \
                mock.patch.dict(gpu.D.OUT, json="--json" in argv), \
                mock.patch("sys.stdout", out):
            try:
                self.rc = gpu.cmd_launch(a)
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

    def test_without_a_yes_nothing_is_sent(self):
        for typed, argv in ((None, ()), (None, ("--json",)), ("y\n", ("--json",)), (None, ("--max-credits", "99")), (None, ("--json", "--max-credits", "99"))):
            calls, out, err, e = self.sponsored([], typed, argv)
            self.assertEqual((calls, e.code, out), ([], 2, ""))
            for x in ("Nothing was started", "gpu price", "--yes"):
                self.assertIn(x, str(e))

    def test_never_more_than_the_person_agreed_to(self):
        with mock.patch.dict(gpu.D.OUT, json=True), mock.patch.object(gpu, "api") as api, mock.patch.object(gpu, "_ssh_key", return_value="k"), mock.patch.object(gpu, "_notice_once"):
            with self.assertRaises(LpError) as e:
                gpu.cmd_launch(parse("gpu", "launch", "--credits", "--yes", "--json"))
            self.assertEqual((e.exception.code, api.call_count), (2, 0))
            self.assertIn("--max-credits", str(e.exception))
        for typed, argv in ((None, ("--yes",)), (None, ("--yes", "--json")), ("y\n", ())):
            calls, out, err, e = self.sponsored([self.PRE], typed, argv + ("--max-credits", "11"))
            self.assertEqual((len(calls), e.code), (1, 2))                             # the preview only
            self.assertIn("could now cost 12 credits, more than the 11", str(e))
            calls, out, err, e = self.sponsored([dict(self.PRE, max_credits=None)], typed, argv + ("--max-credits", "11"))
            self.assertEqual((len(calls), e.code), (1, 2))
            calls, out, err, e = self.sponsored([self.PRE, self.RUN], typed, argv + ("--max-credits", "12"))
            self.assertEqual((e, calls[1]["max_credits"], calls[1]["shown_limit_gb"]), (None, 12, 25))
        for bad in ("0", "-1", "1.5", "x", ""):
            calls, out, err, e = self.sponsored([], None, ("--yes", "--max-credits=" + bad))
            self.assertEqual((calls, e.code), ([], 2))

    def test_price_never_launches(self):
        import contextlib
        import io
        import json
        pre = dict(self.PRE, balance=50)
        for js in ((), ("--json",)):
            for config, answer, code in ((self.CONFIG, pre, None), ({}, pre, 2), (self.CONFIG, self.RUN, 2)):
                out, calls = io.StringIO(), []

                def api(method, path, body=None, auth=True):
                    calls.append((method, path, body))
                    return config if path == "/config" else answer
                with mock.patch.object(gpu, "api", side_effect=api), mock.patch.object(gpu, "_ssh_key", return_value="k"), mock.patch.dict(gpu.D.OUT), contextlib.redirect_stdout(out):
                    a = parse("gpu", "price", "--gpu", "RTX 3060", "--minutes", "50", *js)
                    if code:
                        with self.assertRaises(LpError) as e:
                            gpu.run(a)
                        self.assertEqual(e.exception.code, code)
                    else:
                        gpu.run(a)
                posts = [b for m, p, b in calls if m == "POST"]
                self.assertTrue(all(b["preview"] is True for b in posts))
                self.assertEqual(len(posts), 0 if not config else 1)
                if not code and js:
                    self.assertEqual(json.loads(out.getvalue())["max_credits"], 12)
                elif not code:
                    self.assertIn("Nothing was started", out.getvalue())
                    cmd = out.getvalue().split("logicpacks ")[-1]
                    import shlex
                    b = parse(*shlex.split(cmd))                                       # the command it shows is the same GPU, time and price
                    mins = b.minutes if b.minutes is not None else round(b.hours * 60)       # the command says --minutes (r4-gpu-minutes-limits-mismatch)
                    self.assertEqual((b.gpu, mins, b.yes, b.max_credits), ("RTX 3060", 50, True, "12"))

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
            for argv, want in ((("--yes",), ["preview", "launch"]), ((), [])):
                got.clear()
                with self.assertRaises(LpError):
                    gpu.cmd_launch(parse("gpu", "launch", "--credits", *argv))
                self.assertEqual(got, want)

    def test_starting_is_said_before_the_launch_is_sent(self):
        seen = []
        for typed, argv in (("y\n", ()), (None, ("--yes",)), (None, ("--yes", "--json"))):
            calls, out, err, e = self.sponsored([self.PRE, LpError("the server says no")], typed, argv,
                                                on_call=lambda body, err: seen.append((bool(body.get("preview")), "Checking the price ..." in err, "Starting ..." in err)))
            self.assertEqual(seen[-2:], [(True, True, False), (False, True, True)])   # each before the server answers
            self.assertEqual((len(calls), str(e), err.count("Starting ...")), (2, "the server says no", 1))
            self.assertNotIn("Starting", out)
            self.assertNotIn("Checking", out)
        self.assertNotIn("Checking", self.sponsored([])[2])                  # no yes: nothing is asked
        self.assertNotIn("Starting", self.sponsored([self.PRE], "n\n")[2])

    def test_wait_and_status_show_what_a_starting_machine_does(self):
        import contextlib
        import io
        msg, text = "Installing ComfyUI, not charged yet", "The GPU check passed. Still loading: PyTorch. Not billed yet."
        boot = dict(self.RUN, state="creating", billed=0)
        both = dict(boot, message=msg, progress={"text": text})
        with mock.patch.object(gpu.time, "sleep"):
            calls, out, err, e = self.sponsored([self.PRE, dict(boot, message="Starting RTX 3060"), dict(boot, message=msg), both, both, self.RUN],
                                                None, ("--yes", "--wait", "9"))
            self.assertIsNone(e)
            self.assertEqual((err.count(msg), err.count(text)), (1, 1))       # each once, not at every poll
            self.assertIn("\nStarting RTX 3060\n", err)                       # the launch answer's message, without waiting for a poll
            self.assertIn("gl_x: running", out)
            self.assertNotIn(msg, self.sponsored([self.PRE, boot, both, self.RUN], None, ("--yes", "--wait", "9", "--json"))[2])
            gone = dict(self.RUN, state="destroyed", end_reason="the credits are used up")
            for argv in (("--yes", "--wait", "9"), ("--yes", "--wait", "9", "--json")):      # refused after the launch was answered
                calls, out, err, e = self.sponsored([self.PRE, boot, gone], None, argv)
                self.assertIn("the credits are used up", err)
                self.assertEqual(len([c for c in calls if c and not c.get("preview")]), 1)
            out = self.sponsored([self.PRE, boot, both], None, ("--yes", "--wait", "1"))[1]   # still starting when the wait ends
            self.assertIn(msg, out)
            self.assertIn(text, out)
        for argv, wrap in ((["gl_x"], lambda d: d), ([], lambda d: {"launches": [d]})):
            for d, want in ((both, (msg, text)), (dict(boot, message=msg), (msg,)), (boot, ()), (dict(both, state="running"), ())):
                out = io.StringIO()
                with mock.patch.object(gpu, "api", return_value=wrap(d)), mock.patch.object(gpu, "_tok", return_value="t"), \
                        contextlib.redirect_stdout(out):
                    gpu.cmd_status(parse("gpu", "status", *argv))
                self.assertEqual([t for t in (msg, text) if t in out.getvalue()], list(want))
                self.assertNotIn("None", out.getvalue())

    def test_a_limit_switched_on_after_the_price_is_said_in_plain_words(self):
        def refuse(text):
            def call(method, path, body=None):
                e = LpError("LogicPacks Deploy: " + text, code=2)
                e.http = 426
                raise e
            return call
        need = "this launch needs shown_limit_gb, the download and upload limit you were shown."
        for body, text, plain in (({}, need, True), ({"shown_limit_gb": 25}, need, False), ({}, "update lp", False)):
            with self.assertRaises(LpError) as e:
                gpu.send_launch(dict(body, gpu="RTX 3060"), lambda t: None, call=refuse(text))
            self.assertEqual("switched on just now" in str(e.exception) and "shown_limit_gb" not in str(e.exception), plain, str(e.exception))
            self.assertEqual((e.exception.code, getattr(e.exception, "gpu_code", None)), (2, "price_changed" if plain else None))

    def test_tools_still_loading_is_said_while_it_runs(self):
        p = {"text": "Ready: the GPU and PyTorch work. The first 30 seconds are free.", "loading": ["base"]}
        self.assertEqual(gpu._progress({"state": "running", "progress": p}), [p["text"]])
        for d in ({"state": "running", "progress": {"text": "Ready.", "loading": []}}, {"state": "running"}, {"state": "destroyed", "progress": p}):
            self.assertEqual(gpu._progress(d), [])

    def test_wait_has_an_exit_code(self):
        import json
        boot = dict(self.RUN, state="creating", billed=0)
        gone = dict(boot, state="destroyed", end_reason="the credits are used up")
        down = LpError("cannot reach the server")
        yes = ("--yes", "--wait", "2")
        for polls, code, why in (([self.RUN], 0, None),
                                 ([down, self.RUN], 0, None),                                      # one failed check decides nothing
                                 ([dict(gone, started=1.0)], 0, None),                             # was ready; a short job is over
                                 ([gone], 1, "gl_x ended before it was ready: the credits are used up"),
                                 ([dict(boot, state="failed")], 1, "gl_x ended before it was ready: failed"),
                                 ([boot, boot], 3, "gl_x is still starting after 20 s. It may still come up"),
                                 ([boot, down], 3, "last check failed: cannot reach the server")):
            for js in ((), ("--json",)):
                with self.subTest(code=code, why=why, json=js), mock.patch.object(gpu.time, "sleep"):
                    calls, out, err, e = self.sponsored([self.PRE, boot] + list(polls), None, yes + js)
                    self.assertEqual((self.rc, e, len(calls)), (code, None, 2 + len(polls)))
                    self.assertEqual("lp: " in err, code != 0)
                    self.assertEqual("logicpacks gpu stop gl_x" in err, code == 3)
                    if why:
                        self.assertIn(why, err)
                        if not js:
                            self.assertNotIn("ended:", out)      # said once, on stderr
                    if js:
                        self.assertEqual(json.loads(out).get("error"), err.split("lp: ")[1].strip() if why else None)
        self.sponsored([self.PRE, gone], None, yes)      # the launch answer itself says that it is over
        self.assertEqual(self.rc, 1)
        said = "Starting RTX 3060 for up to 12 min"      # the launch message stays on the launch; once it ended it is no longer true
        with mock.patch.object(gpu.time, "sleep"):
            for end, want in ((dict(gone, message=said), False), (dict(gone, message=said, end_reason=None), False), (dict(self.RUN, message=said), True)):
                calls, out, err, e = self.sponsored([self.PRE, boot, end], None, yes)
                self.assertEqual(said in out + err, want)
                self.assertIn("gl_x: " + end["state"], out)
        for d in (boot, gone):                           # without --wait nothing changes
            calls, out, err, e = self.sponsored([self.PRE, d], None, ("--yes", "--json"))
            got = json.loads(out)
            self.assertEqual((self.rc, got["state"], got.get("end_reason"), "error" in got, "lp: " in err),
                             (0, d["state"], d.get("end_reason"), False, False))
        stopped = dict(gone, message="Stopped before it started. The GPU was given back at once, and nothing was charged.")
        for args in (("--yes",), yes):                  # the launch answer itself is over: the server's own words are shown
            calls, out, err, e = self.sponsored([self.PRE, stopped], None, args)
            self.assertIn("Stopped before it started", out)

    def test_nothing_is_sent_to_a_server_that_would_rent_on_a_preview(self):
        """An older server takes a preview for a launch, before the person said yes."""
        for config in ({}, {"previews": False}, {"previews": "true"}, {"error": "x"}):
            with mock.patch.object(type(self), "CONFIG", config):
                for typed, argv in (("y\n", ()), ("n\n", ()), (None, ("--yes",)), (None, ("--yes", "--json"))):
                    calls, out, err, e = self.sponsored([], typed, argv)
                    self.assertEqual((calls, e.code, out), ([], 2, ""))
                    self.assertEqual(str(e), "Starting GPUs is briefly unavailable. Nothing was started or charged. Please try again later.")
                    self.assertNotIn("Launch it?", err)
        with mock.patch.object(gpu, "api", side_effect=LpError("cannot reach the server")) as api:      # the question itself fails: no launch either
            for argv in ((), ("--yes",)):
                with mock.patch.object(gpu, "_ssh_key", return_value="k"), mock.patch.object(gpu, "_notice_once"), mock.patch("sys.stderr"):
                    self.assertRaises(LpError, gpu.cmd_launch, parse("gpu", "launch", "--credits", *argv))
        self.assertEqual([c.args[:2] for c in api.call_args_list], [("GET", "/config")])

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


class Rate(unittest.TestCase):
    """29 Dec (r1-gpu-rate-mismatch): lp printed the host's price (dph x 100, "6.2 credits/h") while the server quotes and bills its
    credits_per_hour (7). The server's figure wherever a launch on our credits shows a rate; the host's only from a server without it."""

    def say(self, d, *argv):
        import contextlib
        import io
        o = io.StringIO()
        with mock.patch.object(gpu, "api", lambda m, p, *a, **k: {"launches": [d]} if p == "/launch" else d), mock.patch.object(gpu, "_tok", return_value="t"), \
                mock.patch.object(gpu, "_launch_sponsored", lambda a, b: d), mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA x"), \
                mock.patch.object(gpu, "pick_key", return_value=(None, "ssh-ed25519 AAAA x")), mock.patch.object(gpu, "_notice_once"), \
                mock.patch.dict(os.environ, {"LP_MONEY": ""}), mock.patch.dict(gpu.D.OUT), contextlib.redirect_stdout(o), contextlib.redirect_stderr(io.StringIO()):
            gpu.run(parse("gpu", *argv))
        return o.getvalue()

    def test_the_billed_rate_is_shown(self):
        d = {"id": "gl_170ef7065496", "state": "running", "gpu": "RTX 3060", "dph": 0.0617, "credits_per_hour": 7, "minutes": 60, "billed": 1}
        for argv in (("launch", "--credits", "--gpu", "3060", "--yes"), ("status", "gl_170ef7065496"), ("status",)):
            with self.subTest(argv=argv):
                out = self.say(d, *argv)
                self.assertIn("7 credits/h", out)
                self.assertNotIn("6.2", out)
        old = {k: v for k, v in d.items() if k != "credits_per_hour"}       # a server that does not send it yet
        self.assertIn("6.2 credits/h", self.say(old, "status", "gl_170ef7065496"))

    def test_prices_say_they_are_what_hosts_ask(self):
        d = {"updated_iso": "2026-12-29T00:00:00Z", "filter": "one GPU", "models": [
            {"gpu": "RTX 3060", "vram_gb": 12, "available": 30, "grant_ok": True, "lowest_credits_h": 5.9, "median_credits_h": 8.8}]}
        out = self.say(d, "prices")
        self.assertIn("5.9", out)
        self.assertIn("what hosts ask", out)
        self.assertIn("gpu price", out, "the billed figure is one command away")
        self.assertIn("rounded up to a whole credit at the end (at least 1 credit a run)", out)       # r5-gpu-min-one-credit-billing
        self.assertNotIn("whole credits an hour", out)

    def test_one_credit_is_one_credit(self):
        """r5-gpu-min-one-credit-billing: 'billed 1 credit', never '1 credits'; the help says a run costs at least 1 credit."""
        d = {"id": "gl_170ef7065496", "state": "destroyed", "gpu": "RTX 3060", "dph": 0.0617, "credits_per_hour": 9, "minutes": 5, "billed": 1}
        for argv in (("status", "gl_170ef7065496"), ("stop", "gl_170ef7065496")):
            out = self.say(d, *argv)
            self.assertIn("billed 1 credit", out)
            self.assertNotIn("1 credits", out)
        self.assertIn("billed 3 credits", self.say(dict(d, billed=3), "status", "gl_170ef7065496"))
        self.assertIn("at least 1 credit a run", gpu.__doc__)


class KeyRefused(unittest.TestCase):
    """29 Dec (r1-gpu-credits-grants-refuse-gpu-key): /credits and /grants refuse LogicPacks keys (403 not_for_keys; the server's
    allowlist, deployd/mkeys.py). Until it takes them, lp keeps the server's words and exit code and adds where a key can see them."""

    def run_(self, *argv):
        e = LpError("LogicPacks Deploy: A LogicPacks key can't do this. It can use GPUs (launch, status, stop)", code=2)
        e.http, e.kind = 403, "not_for_keys"

        def api(m, p, *a, **k):
            raise e
        with mock.patch.object(gpu, "api", api), self.assertRaises(LpError) as c:
            gpu.run(parse("gpu", *argv))
        return c.exception

    def test_credits_and_grants_say_where_a_key_sees_them(self):
        for argv, want in ((("credits",), "logicpacks gpu price"), (("grant", "status"), "logicpacks.io/gpu"),
                           (("grant", "claim", "gg_x"), "logicpacks.io/gpu/status?id=gg_x")):
            with self.subTest(argv=argv):
                e = self.run_(*argv)
                self.assertIn("A LogicPacks key can't do this", str(e), "the server's words stay")
                self.assertIn(want, str(e))
                self.assertEqual((e.code, e.http, e.kind), (2, 403, "not_for_keys"))

    def test_other_errors_are_unchanged(self):
        e = LpError("LogicPacks Deploy: not signed in", code=2)
        with mock.patch.object(gpu, "api", side_effect=e), self.assertRaises(LpError) as c:
            gpu.run(parse("gpu", "credits"))
        self.assertIs(c.exception, e)


class WayIn(unittest.TestCase):
    """A GPU started in a workspace only lets that workspace in: people get the server's one command, never the bare address."""
    NOTE = "From your own computer: ssh -t -p 2200 warm-yak@m.logicpacks.io lpm-gpu   (or GPU tab > Connect)."

    def said(self, which, **more):
        import contextlib
        import io
        d = dict({"id": "gl_1", "state": "running", "gpu": "RTX 3060", "dph": 0.08, "minutes": 30, "billed": 1, "ssh": "ssh -p 41000 root@198.51.100.7"}, **more)
        out = io.StringIO()
        with mock.patch.object(gpu, "api", lambda m, p, *a, **k: d if p.endswith("gl_1") else {"launches": [d]}), mock.patch.object(gpu, "_tok", return_value="t"), contextlib.redirect_stdout(out):
            gpu.run(parse("gpu", "status", *which))
        return out.getvalue()

    def test_status(self):
        for which in (("gl_1",), ()):
            got = self.said(which, connect_note=self.NOTE, message=self.NOTE)
            self.assertIn(self.NOTE, got)
            self.assertNotIn("198.51.100.7", got)
            self.assertIn("lpm-gpu get YOUR_FILES", got)
            from lp import gpu_session
            with mock.patch.object(gpu_session, "remembered", return_value=None):
                got = self.said(which)                   # from their own computer, or an older server: as before
            self.assertIn("ssh -p 41000 root@198.51.100.7", got)
            self.assertIn("scp -r -P 41000 root@198.51.100.7:/root/YOUR_FILES .", got)
            with mock.patch.object(gpu_session, "remembered", return_value="/k/my key"):
                got = self.said(which)                   # started here: the line names the key it was started with
            self.assertIn("ssh -i '/k/my key' -p 41000 root@198.51.100.7", got)


    def test_a_workspace_that_is_gone(self):
        """The server's note then names no lpm-gpu: there is no workspace to run it in."""
        note = "The GPU's own address only lets in the key it was started with."
        got = self.said(("gl_1",), connect="ssh -p 41000 root@198.51.100.7", connect_note=note)
        self.assertIn(note, got)
        self.assertNotIn("lpm-gpu", got)

    def test_json_keeps_the_address_and_says_what_it_is_worth(self):
        import json
        new = {"connect": "ssh -t -p 2200 warm-yak@m.logicpacks.io lpm-gpu", "connect_note": self.NOTE}
        own = {"connect": "ssh -p 41000 root@198.51.100.7"}
        for machine, more, says in (("m1", new, "in connect_note"), (None, new, "in connect_note"), ("m1", {}, "GPU tab > Connect"), (None, {}, None), ("m1", own, None), (None, own, None)):
            for which in (("gl_1",), ()):
                with mock.patch.dict(os.environ, {"LP_MACHINE": machine or ""}), mock.patch.dict(gpu.D.OUT, {"json": True}):
                    got = json.loads(self.said(which + ("--json",), **more))
                d = got if which else got["grant_launches"][0]
                self.assertEqual((d["ssh"], d.get("connect"), d.get("connect_note")), ("ssh -p 41000 root@198.51.100.7", more.get("connect"), more.get("connect_note")))
                self.assertTrue(says in d["ssh_note"] if says else "ssh_note" not in d, (machine, more, d))


class SmallThings(unittest.TestCase):
    def test_launch_and_price_take_hours_and_minutes(self):
        sent = []

        def asked():
            raise LpError("stop here")
        for argv, minutes in ((["--minutes", "6"], 6), (["--hours", "0.1"], 6), (["--hours", "2"], 120), ([], 60)):
            a = parse("gpu", "price", *argv)
            with mock.patch.object(gpu, "_server_asks_first", side_effect=asked), self.assertRaises(LpError):
                gpu.cmd_price(a)
            self.assertEqual(a.minutes, minutes, argv)
            a = parse("gpu", "launch", "--credits", "--yes", "--max-credits", "5", *argv)
            with mock.patch.object(gpu, "_ssh_key", return_value="ssh-ed25519 AAAA"), mock.patch.object(gpu, "_notice_once"), \
                    mock.patch.object(gpu, "_launch_sponsored", side_effect=lambda a, body: sent.append(body) or asked()), self.assertRaises(LpError):
                gpu.cmd_launch(a)
            self.assertEqual(sent[-1]["minutes"], minutes, argv)
        for cmd in ("price", "launch"):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                parse("gpu", cmd, "--minutes", "6", "--hours", "1")
        with self.assertRaises(LpError):
            gpu.cmd_launch(parse("gpu", "launch", "--minutes", "0"))

    def test_fetch_can_be_repeated(self):
        import argparse
        p = argparse.ArgumentParser()
        gpu.add_parsers(p.add_subparsers())
        for argv, want in (([], None), (["--fetch"], []), (["--fetch", "a", "b"], ["a", "b"]), (["--fetch", "a", "--fetch", "b"], ["a", "b"])):
            self.assertEqual(p.parse_args(["gpu", "job", "gr_1"] + argv).fetch, want)

    def test_prices_with_a_key_that_may_not_read_the_credits(self):
        from lp import gpu_session as S
        e = LpError("LogicPacks Deploy: this key can't do that", code=2)
        e.http = 403

        def api(method, path, body=None, auth=True):
            if path == "/credits":
                raise e
            return {"models": [{"gpu": "RTX 3060", "available": 3, "grant_ok": True, "vram_gb": 12, "median_usd_h": 0.1}]}
        with mock.patch.object(gpu, "api", api):
            p = S.prices()
        self.assertEqual([r["gpu"] for r in p], ["RTX 3060"])
        self.assertNotIn("not signed in", str(getattr(p, "note", "")))


class Mcp(unittest.TestCase):
    """The MCP tools only build command lines: what may start a GPU and what may not."""

    def setUp(self):
        from lp import mcp
        self.M, self.ran, self.reply = mcp, [], (0, "{}", "")
        p = mock.patch.object(mcp, "_lp", side_effect=lambda args, **k: self.ran.append(args) or self.reply)
        p.start()
        self.addCleanup(p.stop)
        self.h = gpu.mcp_handlers(mcp)

    def test_a_launch_needs_the_agreed_number(self):
        for bad in ({}, {"agreed_credits": 0}, {"agreed_credits": True}, {"agreed_credits": "9"}, {"agreed_credits": None}):
            with self.assertRaises(self.M.ToolError):
                self.h["gpu_launch"](dict({"gpu": "RTX 3060", "minutes": 30}, **bad))
        self.assertEqual(self.ran, [])
        self.h["gpu_launch"]({"gpu": "RTX 3060", "minutes": 30, "agreed_credits": 9})
        self.assertEqual(self.ran[0][:9], ["gpu", "launch", "--credits", "--gpu", "RTX 3060", "--hours", "0.5000", "--max-credits", "9"])
        self.h["gpu_price"]({"gpu": "RTX 3060", "minutes": 30})
        self.assertNotIn("--yes", self.ran[1])
        self.assertNotIn("launch", self.ran[1])

    def test_an_exit_code_there_is_an_answer_not_an_error(self):
        self.reply = (3, '{"exit_code": 3, "stdout": "a", "stderr": ""}', "")
        self.assertEqual(self.h["gpu_run"]({"id": "gl_0a1b", "command": "exit 3"})["exit_code"], 3)
        self.assertEqual(self.ran[0], ["gpu", "exec", "--json", "gl_0a1b", "--", "exit 3"])
        self.reply = (2, "", "lp: The GPU is not running.")
        with self.assertRaisesRegex(self.M.ToolError, "not running"):
            self.h["gpu_run"]({"id": "gl_0a1b", "command": "true"})

    def test_ids_and_paths_are_checked(self):
        n = len(self.ran)
        for t, a in (("gpu_stop", {"id": "--help"}), ("gpu_put", {"id": "gl_1", "path": "rel"}), ("gpu_get", {"id": "gl_1", "path": "-x", "to": "/tmp"}),
                     ("gpu_get", {"id": "gl_1", "path": "out", "to": "here"})):
            with self.assertRaises(self.M.ToolError):
                self.h[t](a)
        self.assertEqual(len(self.ran), n)

    def test_the_command_line_takes_what_the_tools_send(self):
        import argparse
        p = argparse.ArgumentParser()
        gpu.add_parsers(p.add_subparsers(dest="cmd"))
        self.h["gpu_launch"]({"gpu": "RTX 3060", "minutes": 30, "agreed_credits": 9, "image": "pytorch"})
        self.h["gpu_run"]({"id": "gl_1", "command": "nvidia-smi --json"})
        self.h["gpu_put"]({"id": "gl_1", "path": os.path.abspath("x"), "to": "data"})
        self.h["gpu_get"]({"id": "gl_1", "path": "out", "to": os.path.abspath("x"), "overwrite": True})
        self.h["gpu_status"]({})
        self.h["gpu_stop"]({"id": "gl_1"})
        got = [p.parse_args(x) for x in self.ran]
        self.assertEqual((int(got[0].max_credits), got[0].yes, got[0].json, got[1].cmd[-1], got[1].json, got[3].overwrite), (9, True, True, "nvidia-smi --json", True, True))



class KeyChoice(unittest.TestCase):
    """28 Dec: a launch gave the GPU one key, another path logged in with another, and the login failed. One rule now, and it is printed."""

    def setUp(self):
        import shutil
        import subprocess
        if not shutil.which("ssh-keygen"):
            self.skipTest("no ssh-keygen")
        self.home = tempfile.mkdtemp(prefix="lp-keys-")
        os.makedirs(os.path.join(self.home, ".ssh"))
        # USERPROFILE too: on Windows ~ is USERPROFILE (HOME is ignored), the same home Windows OpenSSH reads ~/.ssh from
        self.env = mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home, "LP_HOME": os.path.join(self.home, ".logicpacks")})
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("LP_GPU_KEY", None)
        self.mk = lambda p: (subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", p], check=True), p)[1]

    def test_no_key_in_home_uses_lps_own(self):
        priv, pub = gpu.pick_key()
        self.assertEqual(priv, os.path.join(self.home, ".logicpacks", "gpu", "id_ed25519"))
        self.assertEqual(pub, open(priv + ".pub").read().strip())
        self.assertEqual(gpu.pick_key(), (priv, pub), "made once")

    def test_order_and_explicit_key(self):
        mine = self.mk(os.path.join(self.home, ".ssh", "id_ed25519"))
        self.assertEqual(gpu.pick_key()[0], mine)
        other = self.mk(os.path.join(self.home, "work"))
        for given in (other, other + ".pub"):
            self.assertEqual(gpu.pick_key(given), (other, open(other + ".pub").read().strip()))
        with mock.patch.dict(os.environ, {"LP_GPU_KEY": other}):
            self.assertEqual(gpu.pick_key()[0], other)
        want = open(other + ".pub").read().split()[:2]
        os.remove(other + ".pub")                         # only the private key: its public half is read from it
        self.assertEqual(gpu.pick_key(other)[1].split()[:2], want)
        with self.assertRaises(LpError):
            gpu.pick_key(os.path.join(self.home, "nothing"))
        self.assertTrue(gpu.fingerprint(open(mine + ".pub").read()).startswith("SHA256:"))

    def test_launch_prints_and_remembers_the_key_and_exec_uses_it(self):
        import contextlib
        import io
        from lp import gpu_session
        other = self.mk(os.path.join(self.home, "work"))
        self.mk(os.path.join(self.home, ".ssh", "id_ed25519"))
        sent = {}
        d = {"id": "gl_k1", "state": "creating", "gpu": "RTX 3060", "dph": 0.08, "minutes": 30, "billed": 0}
        err = io.StringIO()
        with mock.patch.object(gpu, "_launch_sponsored", lambda a, b: sent.update(b) or d), mock.patch.object(gpu, "_notice_once"), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            gpu.run(parse("gpu", "launch", "--credits", "--gpu", "3060", "--minutes", "30", "--key", other, "--yes"))
        self.assertEqual(sent["ssh_key"], open(other + ".pub").read().strip())
        self.assertIn("key: %s (SHA256:" % other, err.getvalue())
        self.assertEqual(gpu_session.remembered("gl_k1"), other)
        self.assertEqual(gpu_session._own_keys("gl_k1")[0], other, "exec, put and get try it first")
        self.assertEqual(gpu_session._own_keys("gl_k1", key=os.path.join(self.home, ".ssh", "id_ed25519.pub"))[0],
                         os.path.join(self.home, ".ssh", "id_ed25519"), "--key comes before it")
        self.assertEqual(parse("gpu", "exec", "--key", other, "gl_k1", "--", "true").key, other)
        seen = {}
        with mock.patch.object(gpu, "_session", lambda a, fn: seen.update(key=a.key) or 0):
            gpu.run(parse("gpu", "exec", "gl_k1", "--key", other, "--", "true"))
        self.assertEqual(seen["key"], other, "also after the id")
        self.assertEqual(parse("gpu", "launch", "--ssh-key", other).ssh_key, other, "the older name still works")

    def test_doctor_starts_nothing(self):
        import contextlib
        import io
        self.mk(os.path.join(self.home, ".ssh", "id_ed25519"))
        calls = []

        def api(m, p, *a, **k):
            calls.append((m, p))
            if p == "/credits":
                return {"handle": "x", "balance": 58}
            raise LpError("no such launch")
        out = io.StringIO()
        with mock.patch.object(gpu, "api", api), mock.patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("203.0.113.5", 443))]), \
                mock.patch("socket.create_connection", return_value=mock.MagicMock()), contextlib.redirect_stdout(out):
            code = gpu.run(parse("gpu", "doctor"))
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(calls, [("GET", "/credits")], "only reads")
        self.assertIn("Nothing was started or charged.", out.getvalue())
        self.assertIn("58 GPU credits", out.getvalue())
        with mock.patch.object(gpu, "api", api), mock.patch("socket.getaddrinfo", side_effect=OSError("no DNS")), \
                mock.patch("socket.create_connection", side_effect=OSError("blocked")), contextlib.redirect_stdout(io.StringIO()) as o:
            self.assertEqual(gpu.run(parse("gpu", "doctor")), 1)
        self.assertIn("does not resolve here", o.getvalue())

    def test_doctor_signs_in_with_a_gpu_key(self):
        """29 Dec (r1-gpu-doctor-signin-no-for-key): /credits refuses a LogicPacks key (403 not_for_keys), and the doctor said
        "NO sign-in" for a key that launches GPUs. It asks a route keys may use instead; its hints name one way to sign in."""
        import contextlib
        import io
        self.mk(os.path.join(self.home, ".ssh", "id_ed25519"))

        def refused(kind, http, text):
            e = LpError(text, code=2)
            e.http, e.kind = http, kind
            return e
        key_no = refused("not_for_keys", 403, "LogicPacks Deploy: A LogicPacks key can't do this. It can use GPUs (launch, status, stop)")

        def doctor(api):
            calls, out = [], io.StringIO()

            def seen(m, p, *a, **k):
                calls.append((m, p))
                return api(m, p)
            with mock.patch.object(gpu, "api", seen), mock.patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("203.0.113.5", 443))]), \
                    mock.patch("socket.create_connection", return_value=mock.MagicMock()), mock.patch.dict(gpu.D.OUT), contextlib.redirect_stdout(out):
                code = gpu.run(parse("gpu", "doctor", "--json"))
            import json
            row = next(r for r in json.loads(out.getvalue())["checks"] if r["check"] == "sign-in")
            return code, row, calls

        def key_ok(m, p):
            if p == "/credits":
                raise key_no
            return {"launches": []}
        code, row, calls = doctor(key_ok)
        self.assertEqual((code, row["ok"]), (0, True), row)
        self.assertIn("key", row["detail"])
        self.assertEqual(calls, [("GET", "/credits"), ("GET", "/launch")], "only reads, and never a price (an older server rents on it)")

        def key_no_gpus(m, p):
            raise key_no if p == "/credits" else refused("no_service", 403, "LogicPacks Deploy: this key is not for GPUs")
        code, row, _ = doctor(key_no_gpus)
        self.assertEqual((code, row["ok"]), (1, False))
        self.assertIn("not for GPUs", row["detail"])

        def nobody(m, p):
            raise LpError("not signed in to LogicPacks on this computer: run `lp login` (opens the browser). CI: set the LOGICPACKS_API_KEY secret")
        code, row, _ = doctor(nobody)
        self.assertEqual((code, row["ok"]), (1, False))
        self.assertIn("lp login", row["detail"])
        for d in (row["detail"], doctor(key_no_gpus)[1]["detail"]):
            self.assertNotIn("gpu login", d, "the email sign-in for grants is not the way to sign in here")

    def test_help_does_not_say_we_never_email(self):
        self.assertNotIn("never email", gpu.__doc__)
        self.assertIn("--key FILE", gpu.__doc__)


class StatusWithAKeyOnTheWire(unittest.TestCase):
    """r2-gpu-status-apikey-no-gpus: with only LOGICPACKS_API_KEY, `gpu status`, `gpu status --json` and `gpu --json status` ask the deploy
    server's GET /v1/gpu/launch with that key (the server lists an account's launches for any sign-in, keys too) and show the GPU that is
    starting. Real parser, real HTTP to a local server; `gpu --json status` used to print text (the subcommand's --json default won)."""
    KEY = "lpk_r2_wire_test"

    def setUp(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.asked = asked = []
        key = self.KEY

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                asked.append((self.path, self.headers.get("Authorization")))
                ok = self.headers.get("Authorization") == "Bearer " + key and self.path == "/v1/gpu/launch"
                b = json.dumps({"needs_yes_ws": False, "launches": [{"id": "gl_b6d039e6092b", "state": "creating", "gpu": "RTX 3060",
                                                                      "dph": 0.09, "billed": 0, "minutes": 5}]} if ok else {"error": "unauthorized"}).encode()
                self.send_response(200 if ok else 401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.home = tempfile.mkdtemp(prefix="lp-gpustatus-")

    def tearDown(self):
        import shutil
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.home, ignore_errors=True)

    def run_lp(self, *argv):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        env = {"LPD_TOKEN": "", "LOGICPACKS_DEPLOY_TOKEN": "", "LP_MACHINE": "", "LOGICPACKS_API_KEY": self.KEY, "LP_HOME": self.home}
        with mock.patch.dict(os.environ, env), mock.patch.object(gpu.D, "_vault", side_effect=RuntimeError("no vault")), \
                mock.patch.object(gpu.D, "API", "http://127.0.0.1:%d" % self.srv.server_port), mock.patch.dict(gpu.D.OUT, {"json": False}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gpu.run(parse(*argv))
        return code, out.getvalue(), err.getvalue()

    def test_every_form_lists_the_starting_gpu_with_the_key(self):
        import json
        code, out, err = self.run_lp("gpu", "status")
        self.assertEqual(code, 0, err)
        self.assertIn("gl_b6d039e6092b creating", out)
        self.assertNotIn("no GPUs", out)
        for argv in (("gpu", "status", "--json"), ("gpu", "--json", "status")):
            code, out, err = self.run_lp(*argv)
            self.assertEqual(code, 0, err)
            d = json.loads(out)
            self.assertEqual([(r["id"], r["state"]) for r in d["grant_launches"]], [("gl_b6d039e6092b", "creating")], argv)
        self.assertEqual(self.asked, [("/v1/gpu/launch", "Bearer " + self.KEY)] * 3)

    def test_json_before_the_subcommand_counts(self):
        self.assertTrue(parse("gpu", "--json", "status").json)
        self.assertTrue(parse("gpu", "status", "--json").json)
        self.assertFalse(parse("gpu", "status").json)


if __name__ == "__main__":
    unittest.main()


class StatusWithAKey(unittest.TestCase):
    """r1: `lp gpu status` with only LOGICPACKS_API_KEY asks the server and lists the GPU started with that key."""
    RUN = {"id": "gl_170ef7065496", "state": "running", "gpu": "RTX 3060", "dph": 0.08, "billed": 1, "minutes": 2}

    def status(self, env, api, *argv):
        import contextlib
        import io
        out, err, asked = io.StringIO(), io.StringIO(), []

        def fake(m, p, *a, **k):
            asked.append((m, p))
            return api()
        clean = {k: "" for k in ("LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN", "LOGICPACKS_API_KEY", "LP_MACHINE")}
        with mock.patch.dict(os.environ, dict(clean, **env)), mock.patch.object(gpu.D, "_vault", side_effect=RuntimeError("no vault")), \
                mock.patch.object(gpu, "api", fake), mock.patch.dict(gpu.D.OUT, {"json": "--json" in argv}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gpu.cmd_status(parse("gpu", "status", *argv))
        return code, out.getvalue(), err.getvalue(), asked

    def test_an_api_key_alone_lists_the_running_gpu(self):
        import json
        code, out, err, asked = self.status({"LOGICPACKS_API_KEY": "lpk_test"}, lambda: {"launches": [self.RUN]})
        self.assertEqual(asked, [("GET", "/launch")])
        self.assertIn("gl_170ef7065496", out)
        self.assertNotIn("no GPUs", out)
        self.assertEqual(code, 0)
        code, out, err, asked = self.status({"LOGICPACKS_API_KEY": "lpk_test"}, lambda: {"launches": [self.RUN]}, "--json")
        self.assertEqual([r["id"] for r in json.loads(out)["grant_launches"]], ["gl_170ef7065496"])

    def test_a_running_gpu_is_shown_past_the_first_ten(self):
        old = [dict(self.RUN, id="gl_old%02d" % i, state="destroyed", end_reason="stopped by the user") for i in range(15)]
        code, out, err, asked = self.status({"LOGICPACKS_API_KEY": "lpk_test"}, lambda: {"launches": old + [self.RUN]})
        self.assertIn("gl_170ef7065496", out)

    def test_an_error_is_said_not_hidden_as_no_gpus(self):
        def boom():
            raise LpError("LogicPacks Deploy: key_expired")
        for argv in ((), ("--json",)):
            code, out, err, asked = self.status({"LOGICPACKS_API_KEY": "lpk_test"}, boom, *argv)
            self.assertEqual(code, 2)
            self.assertNotIn("no GPUs", out)
            self.assertIn("key_expired", out + err)

    def test_not_signed_in_says_so(self):
        # 1.0.44 (r1-gpu-status-unsigned-no-gpus): an error that says how to sign in, never "no GPUs"
        with self.assertRaises(LpError) as e:
            self.status({}, lambda: {"launches": [self.RUN]})
        self.assertIn("lp login", str(e.exception))
