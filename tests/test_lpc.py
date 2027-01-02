"""lpc (lp/lpc): binaries manifest + sha256 verify, folder registry and reuse, the command router, the API-down path,
startup cost, and an end-to-end `lpc code .` against a fake lpws (tests/fixtures/lpc/fake_lpws.py)."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE = os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_lpws.py")
SLACK = float(os.environ.get("LP_TUI_SLACK") or os.environ.get("LPC_SLACK") or 1)
IS_WIN = sys.platform.startswith("win")

from lp.lpc import api, binaries, fast, main as lpcmain, registry, servers  # noqa: E402


class Home(unittest.TestCase):
    """Each test gets its own LP_HOME and no lpc env from the outside."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-t-")
        self.home = os.path.join(self.tmp, "home")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k != "LOGICPACKS_API_KEY"}
        env.update(LP_HOME=self.home, LPC_NO_BROWSER="1")
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)


def _release(d, files, version="0.1.0", tamper=None, size_off=0):
    """A release folder like the GitHub one: the files plus manifest.json (relative urls)."""
    os.makedirs(d, exist_ok=True)
    m = {"schema": 1, "version": version, "files": {}}
    for k, data in files.items():
        with open(os.path.join(d, k), "wb") as f:
            f.write(data)
        sha = hashlib.sha256(tamper if tamper is not None else data).hexdigest()
        m["files"][k] = {"url": k, "sha256": sha, "size": len(data) + size_off}
    p = os.path.join(d, "manifest.json")
    with open(p, "w") as f:
        json.dump(m, f)
    return p


class TestBinaries(Home):
    def test_os_arch_names(self):
        with mock.patch.object(binaries.sys, "platform", "linux"), \
                mock.patch.object(binaries.os, "uname", return_value=mock.Mock(machine="aarch64"), create=True):
            self.assertEqual(binaries.os_arch(), ("linux", "arm64"))
        with mock.patch.object(binaries.sys, "platform", "darwin"), \
                mock.patch.object(binaries.os, "uname", return_value=mock.Mock(machine="x86_64"), create=True):
            self.assertEqual(binaries.key("lpws"), "lpws-darwin-x64")
        with mock.patch.object(binaries.sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"PROCESSOR_ARCHITECTURE": "AMD64"}):
            self.assertEqual(binaries.os_arch(), ("windows", "x64"))

    def test_default_manifest_url(self):
        self.assertEqual(binaries.manifest_url("0.2.0"),
                         "https://github.com/Tech-Realm/logicpacks-cli/releases/download/bin-v0.2.0/manifest.json")
        self.assertTrue(binaries.manifest_url("latest").endswith("/download/bin-latest/manifest.json"))

    def test_install_verify_and_cache(self):
        data = b"#!/bin/sh\necho lpws\n" * 50
        os.environ["LPC_MANIFEST_URL"] = _release(os.path.join(self.tmp, "rel"), {binaries.key("lpws"): data})
        p = binaries.resolve("lpws", quiet=True)
        self.assertEqual(p, os.path.join(self.home, "bin", "0.1.0", binaries.exe("lpws")))
        with open(p, "rb") as f:
            self.assertEqual(f.read(), data)
        if not IS_WIN:
            self.assertTrue(os.access(p, os.X_OK))
        self.assertEqual(binaries.version(), "0.1.0")
        # cached: no manifest read the second time
        os.environ["LPC_MANIFEST_URL"] = os.path.join(self.tmp, "gone.json")
        self.assertEqual(binaries.resolve("lpws"), p)
        self.assertEqual(binaries.verify_cached("lpws"), (True, p))
        with open(p, "ab") as f:          # changed on disk, same size check fails -> not cached any more
            f.write(b"x")
        self.assertIsNone(binaries.cached("lpws"))

    def test_tampered_sha_refused(self):
        os.environ["LPC_MANIFEST_URL"] = _release(os.path.join(self.tmp, "rel"), {binaries.key("lpws"): b"real binary"},
                                                  tamper=b"something else")
        with self.assertRaises(binaries.BinError) as c:
            binaries.resolve("lpws", quiet=True)
        self.assertIn("sha256 does not match", str(c.exception))
        d = os.path.join(self.home, "bin", "0.1.0")
        self.assertEqual([n for n in os.listdir(d)] if os.path.isdir(d) else [], [])     # nothing installed, no .part left
        self.assertIsNone(binaries.cached("lpws"))

    def test_size_mismatch_refused(self):
        os.environ["LPC_MANIFEST_URL"] = _release(os.path.join(self.tmp, "rel"), {binaries.key("lpws"): b"abc"}, size_off=1)
        with self.assertRaises(binaries.BinError) as c:
            binaries.resolve("lpws", quiet=True)
        self.assertIn("manifest says", str(c.exception))

    def test_bad_manifest_refused(self):
        for m in ({"files": {}}, {"version": "1", "files": {"lpws-linux-x64": {"url": "x", "size": 1, "sha256": "zz"}}},
                  {"version": "../x", "files": {}}, {"version": "1", "files": {"a": {"url": "x", "sha256": "a" * 64}}}):
            with self.assertRaises(binaries.BinError):
                binaries.check_manifest(m)
        binaries.check_manifest({"version": "0.1.0", "files": {"lpws-linux-x64": {"url": "x", "size": 1, "sha256": "a" * 64}}})

    def test_no_build_for_this_computer(self):
        os.environ["LPC_MANIFEST_URL"] = _release(os.path.join(self.tmp, "rel"), {"lpws-plan9-mips": b"x"})
        with self.assertRaises(binaries.BinError) as c:
            binaries.resolve("lpws", quiet=True)
        self.assertIn("no lpws build for", str(c.exception))

    def test_bin_dir_for_dev_builds(self):
        d = os.path.join(self.tmp, "target")
        os.makedirs(d)
        os.environ["LPC_BIN_DIR"] = d
        with self.assertRaises(binaries.BinError) as c:
            binaries.resolve("lpws")
        self.assertIn("LPC_BIN_DIR", str(c.exception))
        p = os.path.join(d, binaries.exe("lpws"))
        open(p, "w").close()
        self.assertEqual(binaries.resolve("lpws"), p)

    def test_binaries_older_than_the_pin_count_as_not_installed(self):
        # an lpc upgraded over older binaries fetches the ones it pins (they carry fixes it relies on)
        old = os.path.join(self.home, "bin", "0.0.9")
        os.makedirs(old)
        p = os.path.join(old, binaries.exe("lpws"))
        with open(p, "wb") as f:
            f.write(b"old")
        os.makedirs(os.path.dirname(binaries._current_file()), exist_ok=True)
        with open(binaries._current_file(), "w") as f:
            json.dump({"version": "0.0.9", "files": {binaries.key("lpws"): {"path": p, "sha256": "a" * 64, "size": 3}}}, f)
        os.environ.pop("LPC_MANIFEST_URL", None)
        os.environ.pop("LPC_BIN_VERSION", None)
        self.assertIsNone(binaries.cached("lpws"))
        self.assertEqual(binaries.version(), binaries.BIN_VERSION)
        self.assertTrue(binaries.manifest_url().endswith("/bin-v%s/manifest.json" % binaries.BIN_VERSION))
        os.environ["LPC_BIN_VERSION"] = "0.0.9"           # asked for by name: kept
        self.assertEqual(binaries.cached("lpws"), p)
        del os.environ["LPC_BIN_VERSION"]
        with open(binaries._current_file(), "w") as f:   # the pinned version or newer: kept
            json.dump({"version": "9.0.0", "files": {binaries.key("lpws"): {"path": p, "sha256": "a" * 64, "size": 3}}}, f)
        self.assertEqual(binaries.cached("lpws"), p)
        self.assertEqual(binaries.version(), "9.0.0")

    def _old_install(self, ver="0.0.9", data=b"old"):
        d = os.path.join(self.home, "bin", ver)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, binaries.exe("lpws"))
        with open(p, "wb") as f:
            f.write(data)
        os.makedirs(os.path.dirname(binaries._current_file()), exist_ok=True)
        with open(binaries._current_file(), "w") as f:
            json.dump({"version": ver, "files": {binaries.key("lpws"): {"path": p, "sha256": "a" * 64, "size": len(data)}}}, f)
        os.environ.pop("LPC_MANIFEST_URL", None)
        os.environ.pop("LPC_BIN_VERSION", None)
        return p

    def test_upgrade_fetches_the_pinned_binaries_when_online(self):
        old = self._old_install()
        rel = os.path.join(self.tmp, "rel")
        _release(rel, {binaries.key("lpws"): b"pinned"}, version=binaries.BIN_VERSION)
        real = binaries.manifest_url
        with mock.patch.object(binaries, "manifest_url", side_effect=lambda ver=None: os.path.join(rel, "manifest.json")):
            p = binaries.resolve("lpws", quiet=True)
        self.assertNotEqual(p, old)
        self.assertEqual(p, os.path.join(self.home, "bin", binaries.BIN_VERSION, binaries.exe("lpws")))
        self.assertEqual(binaries.version(), binaries.BIN_VERSION)
        self.assertEqual(binaries.cached("lpws"), p)
        self.assertTrue(real().endswith("/bin-v%s/manifest.json" % binaries.BIN_VERSION))

    def test_upgrade_offline_falls_back_to_the_older_binaries_and_retries_hourly(self):
        old = self._old_install()
        calls = []
        def offline(url, timeout=None):
            from lp.lpc import netfetch           # _read_url goes through netfetch on 1.1.2: its offline error
            calls.append(url)
            raise netfetch.NetError("offline", "Network is unreachable")
        err = io.StringIO()
        with mock.patch.object(binaries, "_read_url", side_effect=offline), mock.patch.object(binaries.sys, "stderr", err):
            self.assertEqual(binaries.resolve("lpws", quiet=True), old)
            self.assertEqual(len(calls), 1)
            self.assertEqual(binaries.resolve("lpws", quiet=True), old)      # within the hour: no second try
            self.assertEqual(len(calls), 1)
            with open(binaries._retry_file()) as f:
                st = json.load(f)
            st["at"] -= binaries.RETRY_S + 1
            with open(binaries._retry_file(), "w") as f:
                json.dump(st, f)
            self.assertEqual(binaries.resolve("lpws", quiet=True), old)      # an hour on: it tries again
            self.assertEqual(len(calls), 2)
        text = err.getvalue()
        self.assertIn("lpc: using binaries 0.0.9; could not fetch %s: " % binaries.BIN_VERSION, text)
        self.assertIn("Network is unreachable", text)
        self.assertIn("Run `lpc update` when online.", text)

    def test_upgrade_never_falls_back_past_a_refused_download(self):
        self._old_install()
        rel = os.path.join(self.tmp, "rel")
        _release(rel, {binaries.key("lpws"): b"pinned"}, version=binaries.BIN_VERSION, tamper=b"other")
        with mock.patch.object(binaries, "manifest_url", side_effect=lambda ver=None: os.path.join(rel, "manifest.json")):
            with self.assertRaises(binaries.BinError) as c:
                binaries.resolve("lpws", quiet=True)
        self.assertIn("sha256 does not match", str(c.exception))

    def test_no_older_binaries_offline_is_still_an_error(self):
        os.environ.pop("LPC_MANIFEST_URL", None)
        from lp.lpc import netfetch
        with mock.patch.object(binaries, "_read_url", side_effect=netfetch.NetError("offline", "Network is unreachable")):
            with self.assertRaises(binaries.BinError) as c:
                binaries.resolve("lpws", quiet=True)
        self.assertTrue(c.exception.network)

    def test_update_takes_latest(self):
        k = binaries.key("lpws")
        os.environ["LPC_MANIFEST_URL"] = _release(os.path.join(self.tmp, "r1"), {k: b"one"}, version="0.1.0")
        binaries.resolve("lpws", quiet=True)
        os.environ["LPC_MANIFEST_URL"] = _release(os.path.join(self.tmp, "r2"), {k: b"two!"}, version="0.2.0")
        v, done = binaries.update(quiet=True)
        self.assertEqual(v, "0.2.0")
        self.assertEqual(binaries.version(), "0.2.0")
        with open(binaries.cached("lpws"), "rb") as f:
            self.assertEqual(f.read(), b"two!")


class _Health(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200 if self.path == "/healthz" else 404)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class TestRegistry(Home):
    def _server(self):
        s = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s.server_address[1]

    def test_key_per_folder_and_kind(self):
        a, b = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "b")
        os.makedirs(a)
        os.makedirs(b)
        self.assertNotEqual(registry.key(a, "code"), registry.key(b, "code"))
        self.assertNotEqual(registry.key(a, "code"), registry.key(a, "creative"))
        self.assertEqual(registry.key(a, "code"), registry.key(a + os.sep + ".", "code"))
        self.assertEqual(len(registry.key(a, "code")), 16)

    def test_live_needs_pid_and_health(self):
        port = self._server()
        registry.write(self.tmp, "code", {"pid": os.getpid(), "port": port})
        e = registry.live(self.tmp, "code")
        self.assertEqual(e["port"], port)
        self.assertEqual(e["folder"], registry.folder_of(self.tmp))
        registry.write(self.tmp, "code", {"pid": 2 ** 22 + 12345, "port": port})       # dead pid
        self.assertIsNone(registry.live(self.tmp, "code"))
        registry.write(self.tmp, "code", {"pid": os.getpid(), "port": registry.free_port()})   # nothing listening
        self.assertIsNone(registry.live(self.tmp, "code"))

    def test_lock_is_exclusive_and_breaks_stale(self):
        with registry.Lock(self.tmp, "code"):
            with self.assertRaises(TimeoutError):
                with registry.Lock(self.tmp, "code", wait=0.1):
                    pass
        lk = registry.Lock(self.tmp, "code")
        with open(lk.path, "w") as f:
            f.write(str(2 ** 22 + 12345))      # a dead owner
        with registry.Lock(self.tmp, "code", wait=0.5):
            pass
        self.assertFalse(os.path.exists(lk.path))

    def test_ensure_reuses_live_without_spawning(self):
        port = self._server()
        registry.write(self.tmp, "code", {"pid": os.getpid(), "port": port, "bin": "x", "state": self.tmp})
        with mock.patch.object(servers, "_spawn", side_effect=AssertionError("must not start")):
            e, reused = servers.ensure(self.tmp, "code")
        self.assertTrue(reused)
        self.assertEqual(e["port"], port)

    def test_code_state_is_lpws_local_state(self):
        # local.rs state_for: ~/.logicpacks/ws/<first 16 hex of sha256(canonical path)>: the hub's code child lives there
        want = hashlib.sha256(registry.folder_of(self.tmp).encode()).hexdigest()[:16]
        if not sys.platform.startswith("win"):
            self.assertEqual(servers.local_state(self.tmp), os.path.join(self.home, "ws", want))
        self.assertEqual(servers.local_state(self.tmp + os.sep + "."), servers.local_state(self.tmp))

    def test_ensure_adopts_the_hubs_lpws(self):
        # the hub started lpws for this folder (server.json in the shared state folder): lpc code / lpc share use it, no second lpws
        port = self._server()
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "lpws.exe" if sys.platform.startswith("win") else "lpws"), "w") as f:
            f.write("x")
        os.environ["LPC_BIN_DIR"] = bindir
        st = servers.local_state(self.tmp)
        with open(os.path.join(st, "server.json"), "w") as f:
            json.dump({"pid": os.getpid(), "port": port, "root": registry.folder_of(self.tmp), "local": True}, f)
        with mock.patch.object(servers, "_spawn", side_effect=AssertionError("must not start a second lpws")):
            e, reused = servers.ensure(self.tmp, "code")
        self.assertTrue(reused)
        self.assertEqual((e["port"], e["state"], e["adopted"]), (port, st, True))
        self.assertEqual(registry.live(self.tmp, "code")["port"], port)     # lpc stop / the fast path see it now
        registry.remove(self.tmp, "code")
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        with open(os.path.join(st, "server.json"), "w") as f:
            json.dump({"pid": os.getpid(), "port": port, "root": other}, f)   # a server.json for another folder: not ours
        self.assertIsNone(servers._adopt(registry.folder_of(self.tmp), "code", servers.KINDS["code"]))
        with open(os.path.join(st, "server.json"), "w") as f:
            json.dump({"pid": os.getpid(), "port": registry.free_port(), "root": registry.folder_of(self.tmp)}, f)   # not answering
        self.assertIsNone(servers._adopt(registry.folder_of(self.tmp), "code", servers.KINDS["code"]))

    def test_stop_cleans_dead_entries(self):
        registry.write(self.tmp, "code", {"pid": 2 ** 22 + 12345, "port": 1})
        self.assertEqual(servers.stop(self.tmp), [])
        self.assertIsNone(registry.read(self.tmp, "code"))


class TestRouter(Home):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = lpcmain.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_version(self):
        from lp import __version__
        for a in (["--version"], ["-V"], ["version"]):
            rc, out, _ = self._run(a)
            self.assertEqual(rc, 0)
            self.assertTrue(out.startswith("lpc %s (binaries " % __version__), out)

    def test_help_lists_every_command(self):
        rc, out, _ = self._run(["--help"])
        self.assertEqual(rc, 0)
        for c in lpcmain.COMMANDS:
            if c != "hub":
                self.assertIn("lpc " + c, out)

    def test_stubs_say_coming(self):
        import importlib.util
        # a placeholder until its owner lands lp/lpc/cmd_<name>.py; landed commands are tested in their own suites
        for c in ("creative", "gpu", "deploy", "push", "share", "connect", "gen", "tool"):
            if importlib.util.find_spec("lp.lpc.cmd_" + c) is not None:
                continue
            rc, _, err = self._run([c, "x"])
            self.assertEqual(rc, 10, c)                # out.EXIT unsupported
            self.assertIn("lpc %s is coming in this build" % c, err)

    def test_routes(self):
        seen = []
        fake = mock.Mock(run=lambda argv: seen.append(argv) or 0)
        with mock.patch.object(lpcmain, "_cmd", side_effect=lambda n: seen.append(n) or fake):
            self._run([])
            self._run(["."])
            self._run([self.tmp, "--no-open"])
            self._run(["code", "."])
            self._run(["stop", "--all"])
        # --no-open is a global flag (lp/lpc/out.py): stripped by the router, seen as LPC_NO_BROWSER=1
        self.assertEqual(seen, ["hub", [], "hub", ["."], "hub", [self.tmp], "code", ["."], "stop", ["--all"]])
        self.assertEqual(os.environ.get("LPC_NO_BROWSER"), "1")

    def test_lpws_starts_local_with_the_tool_command(self):
        argv = servers.KINDS["code"].serve("/b/lpws", "/p", 5000, "/s")
        self.assertEqual(argv[:3], ["/b/lpws", "serve", "--local"])   # the guest-header strip (e2e-swarm bug) is not optional
        self.assertNotIn("hub", servers.KINDS)       # the hub makes its own links (cmd_hub: lpws hub --open)
        env = servers.server_env()
        self.assertIn("lp.lpc.main tool", env["LPC_TOOL_CMD"])
        self.assertIn(sys.executable.split(os.sep)[-1], env["LPC_TOOL_CMD"])
        self.assertEqual(env["LPC_PYTHON"], sys.executable)     # lpws hub: pack init, Email, Spaces, login need it

    def test_hub_gets_lpc_python_and_can_run_packinit(self):
        import subprocess
        env = servers.server_env()
        r = subprocess.run([env["LPC_PYTHON"], "-c", "import lp.lpc.packinit, lp.lpc.hubmail"], env=env, cwd=tempfile.gettempdir(),
                           capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode(errors="replace"))

    def test_doctor_fetch_gets_the_pinned_binaries(self):
        from lp.lpc import binaries, cmd_doctor
        seen = {}
        with mock.patch.object(binaries, "update", lambda ver="latest", **k: seen.setdefault("ver", ver) and ("x", [])), \
                mock.patch.object(cmd_doctor, "checks", lambda *a, **k: []):
            self.assertEqual(cmd_doctor.run(["--fetch", "--json"]), 0)
        self.assertEqual(seen["ver"], binaries.BIN_VERSION)

    def test_hub_gets_the_python_for_its_lp_tiles(self):
        # lpws hub's Spaces/Email tiles, account line and pack init run `<LPC_PYTHON> -m lp.lpc.*` (cross e2e hub+share+zones)
        old = os.environ.pop("LPC_PYTHON", None)
        try:
            self.assertEqual(servers.server_env()["LPC_PYTHON"], sys.executable)
            os.environ["LPC_PYTHON"] = "/opt/other/python3"
            self.assertEqual(servers.server_env()["LPC_PYTHON"], "/opt/other/python3")   # a caller's own choice stays
        finally:
            os.environ.pop("LPC_PYTHON", None)
            if old is not None:
                os.environ["LPC_PYTHON"] = old

    def test_unknown(self):
        rc, _, err = self._run(["nosuchthing"])
        self.assertEqual(rc, 2)
        self.assertIn("no command or folder", err)
        rc, _, err = self._run(["--bogus"])
        self.assertEqual(rc, 2)

    def test_every_command_has_a_module_with_run(self):
        import importlib
        for c in lpcmain.COMMANDS:
            if c != "version":
                self.assertTrue(callable(importlib.import_module("lp.lpc.cmd_" + c.replace("-", "_")).run), c)

    def test_doctor_never_prints_keys(self):
        os.environ["OPENAI_API_KEY"] = "not-a-key-" + "SECRETVALUE" + "-value"
        os.environ["LPC_API_OFF"] = "1"
        rc, out, _ = self._run(["doctor"])
        self.assertEqual(rc, 0)
        self.assertNotIn("SECRETVALUE", out)
        self.assertIn("OPENAI_API_KEY", out)
        self.assertIn("set (env)", out)
        self.assertIn("not answering", out)
        rc, out, _ = self._run(["doctor", "--json"])
        rows = json.loads(out)["checks"]
        self.assertTrue(any(r["name"] == "lpws" for r in rows))
        self.assertNotIn("SECRETVALUE", out)


class TestFastPair(Home):
    def test_key_matches_registry(self):
        for k in ("code", "hub", "creative"):
            self.assertEqual(fast.key(self.tmp, k), registry.key(self.tmp, k))

    @unittest.skipIf(IS_WIN, "flock")
    def test_pair_into_writes_lpws_format(self):
        st = os.path.join(self.tmp, "st")
        os.makedirs(st)
        t = int(time.time())
        with open(os.path.join(st, "auth.json"), "w") as f:
            json.dump({"pairings": [{"hash": "old", "label": "x", "created": 1, "expires": 2},
                                    {"hash": "live", "label": "y", "created": t, "expires": t + 99}],
                       "clients": [{"clientId": "c1"}]}, f)
        tok = fast.pair_into(st)
        self.assertEqual(len(tok), 32)
        self.assertTrue(set(tok) <= set(fast.TOKEN_ALPHABET))
        with open(os.path.join(st, "auth.json")) as f:
            v = json.load(f)
        self.assertEqual([p["hash"] for p in v["pairings"]], ["live", hashlib.sha256(tok.encode()).hexdigest()])
        p = v["pairings"][-1]
        self.assertEqual((p["label"], p["expires"] - p["created"]), ("owner", fast.PAIR_TTL))
        self.assertEqual(v["clients"], [{"clientId": "c1"}])
        self.assertEqual(os.stat(os.path.join(st, "auth.json")).st_mode & 0o777, 0o600)
        self.assertNotEqual(fast.pair_into(st), tok)

    @unittest.skipIf(IS_WIN, "flock")
    def test_pair_into_never_overwrites_a_broken_file(self):
        st = os.path.join(self.tmp, "st")
        os.makedirs(st)
        with open(os.path.join(st, "auth.json"), "w") as f:
            f.write("{not json")
        self.assertIsNone(fast.pair_into(st))
        with open(os.path.join(st, "auth.json")) as f:
            self.assertEqual(f.read(), "{not json")

    def test_no_server_means_full_path(self):
        self.assertIsNone(fast.try_reuse("code", [self.tmp]))
        self.assertIsNone(fast.try_reuse("code", [self.tmp, "--bogus"]))


class TestApi(Home):
    def _closed_port(self):
        return registry.free_port()

    def test_down_is_false_and_fast(self):
        os.environ["LPC_API_BASE"] = "http://127.0.0.1:%d" % self._closed_port()
        t0 = time.time()
        self.assertFalse(api.available(wait=True))
        self.assertLess(time.time() - t0, 1.5)
        self.assertFalse(api.available())          # cached answer, no new probe
        self.assertFalse(api.state()["api"])

    def test_blackhole_times_out_at_800ms(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)                                # accepts, never answers
        self.addCleanup(s.close)
        os.environ["LPC_API_BASE"] = "http://127.0.0.1:%d" % s.getsockname()[1]
        t0 = time.time()
        self.assertFalse(api.probe())
        self.assertLess(time.time() - t0, 0.8 + 0.7)

    def test_never_blocks_when_unknown(self):
        os.environ["LPC_API_BASE"] = "http://127.0.0.1:%d" % self._closed_port()
        with mock.patch.object(api, "_kick") as k, mock.patch.object(api, "probe", side_effect=AssertionError("blocked")):
            t0 = time.time()
            self.assertIsNone(api.available())
            self.assertLess(time.time() - t0, 0.05)
            k.assert_called_once()

    def test_background_probe_fills_the_cache(self):
        os.environ["LPC_API_BASE"] = "http://127.0.0.1:%d" % self._closed_port()
        api._pending[0] = False
        self.addCleanup(api._pending.__setitem__, 0, False)
        self.assertIsNone(api.available())         # starts `python -m lp.lpc.api --probe` detached
        t0 = time.time()
        while time.time() - t0 < 10 and not api._read():
            time.sleep(0.05)
        self.assertIs(api.available(), False)

    def test_up_and_stale(self):
        s = ThreadingHTTPServer(("127.0.0.1", 0), type("H", (BaseHTTPRequestHandler,), {
            "log_message": lambda *a: None,
            "do_GET": lambda self: (self.send_response(200), self.send_header("Content-Length", "11"), self.end_headers(),
                                    self.wfile.write(b'{"ok": true}'[:11]))}))
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        os.environ["LPC_API_BASE"] = "http://127.0.0.1:%d" % s.server_address[1]
        self.assertTrue(api.available(wait=True))
        with open(api._cache_file()) as f:
            d = json.load(f)
        d["checked"] -= api.TTL + 1
        with open(api._cache_file(), "w") as f:
            json.dump(d, f)
        with mock.patch.object(api, "_kick") as k:
            self.assertTrue(api.available())        # stale: the old answer now, a probe in the background
            k.assert_called_once()

    def test_signed_in(self):
        self.assertFalse(api.signed_in())
        os.makedirs(self.home, exist_ok=True)
        with open(os.path.join(self.home, "keys.json"), "w") as f:
            json.dump({"LOGICPACKS_API_KEY": {"hint": "lp_...x"}}, f)
        self.assertTrue(api.signed_in())
        os.remove(os.path.join(self.home, "keys.json"))
        os.environ["LOGICPACKS_API_KEY"] = "x"
        self.assertTrue(api.signed_in())

    def test_off_switch(self):
        os.environ["LPC_API_OFF"] = "1"
        self.assertFalse(api.available())


def _lpc(args, env, timeout=30):
    t0 = time.perf_counter()
    r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + args, cwd=ROOT, env=env, capture_output=True, timeout=timeout)
    return r, time.perf_counter() - t0


class TestStartup(Home):
    HEAVY = ("lp.cli", "urllib.request", "http.client", "ssl", "argparse", "subprocess", "email", "lp.util", "hashlib")

    def test_version_imports_nothing_heavy(self):
        r = subprocess.run([sys.executable, "-X", "importtime", "-m", "lp.lpc.main", "--version"], cwd=ROOT,
                           env=dict(os.environ), capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        mods = {ln.split("|")[-1].strip(): ln for ln in r.stderr.decode().splitlines() if ln.startswith("import time:")}
        for h in self.HEAVY:
            self.assertNotIn(h, mods, "lpc --version imports %s" % h)
        lp_us = sum(int(ln.split("|")[1]) for m, ln in mods.items() if m.startswith("lp"))   # self time of lp modules
        self.assertLess(lp_us, 30000 * SLACK, "lp.* imports took %d us" % lp_us)

    def test_version_wall_time(self):
        best = min(_lpc(["--version"], dict(os.environ))[1] for _ in range(5))
        sys.stderr.write("\n[lpc --version best of 5: %.0f ms] " % (best * 1000))
        self.assertLess(best, 0.150 * SLACK)


@unittest.skipIf(IS_WIN, "the fake lpws is a shell script")
class TestE2E(Home):
    """`lpc code DIR` for real (a subprocess), against a fake lpws in LPC_BIN_DIR: start, reuse (fast), pair links, stop."""

    def setUp(self):
        super().setUp()
        self.bindir = os.path.join(self.tmp, "bin")
        os.makedirs(self.bindir)
        p = os.path.join(self.bindir, "lpws")
        with open(p, "w") as f:      # `pair` in sh (an exec is what a native lpws costs); `serve` in python
            f.write('#!/bin/sh\nif [ "$1" = pair ]; then\n  st="$3"; mkdir -p "$st"\n'
                    '  t=$(od -An -N24 -tx1 /dev/urandom | tr -d " \\n"); echo "$t" >> "$st/pairs"; echo "$t"; exit 0\nfi\n'
                    'exec "%s" "%s" "$@"\n' % (sys.executable, FAKE))
        os.chmod(p, 0o755)
        self.proj = os.path.join(self.tmp, "my project")
        os.makedirs(self.proj)
        self.uhome = os.path.join(self.tmp, "user")        # lpws hub lives in $LP_HOME/hub (LP_HOME is set by Home)
        os.makedirs(self.uhome)
        self.env = dict(os.environ, LPC_BIN_DIR=self.bindir, PYTHONPATH=ROOT, HOME=self.uhome,
                        LPC_API_BASE="http://127.0.0.1:%d" % registry.free_port())    # the LogicPacks API is down
        self.addCleanup(lambda: _lpc(["stop", "--all"], self.env))

    def _code(self, *extra):
        r, wall = _lpc(["code", self.proj, "--json"] + list(extra), self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.decode().strip().splitlines()[-1]), wall

    def test_code_start_reuse_stop(self):
        a, wall_a = self._code()
        self.assertTrue(a["ok"])
        self.assertFalse(a["reused"])
        self.assertTrue(a["url"].startswith("http://127.0.0.1:%d/pair#token=" % a["port"]), a["url"])
        st, body = registry.http_get(a["port"], "/healthz", timeout=2)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["root"], os.path.realpath(self.proj))
        self.assertEqual(registry.http_get(a["port"], "/pair", timeout=2)[0], 200)
        runs = [self._code() for _ in range(5)]
        for b, _ in runs:
            self.assertTrue(b["reused"])
            self.assertEqual((b["pid"], b["port"]), (a["pid"], a["port"]))
        tokens = {x["url"] for x, _ in runs} | {a["url"]}
        self.assertEqual(len(tokens), 6, "a fresh pair token every open")
        for u in tokens:                           # every token is one the server accepts (auth.json, lpws's format)
            self.assertEqual(registry.http_get(a["port"], "/pair?check=" + u.split("#token=")[1], timeout=2)[0], 200, u)
        self.assertEqual(registry.http_get(a["port"], "/pair?check=forged-token", timeout=2)[0], 403)
        hz = json.loads(registry.http_get(a["port"], "/healthz", timeout=2)[1])
        self.assertIn("--local", hz["args"])
        self.assertIn("lp.lpc.main tool", hz["tool_cmd"])
        inner = min(b["ms"] for b, _ in runs)
        wall = min(w for _, w in runs)
        sys.stderr.write("\n[lpc code: cold %d ms in-process (%.0f ms wall, fake python lpws); reuse %d ms in-process, "
                         "%.0f ms wall incl. python start] " % (a["ms"], wall_a * 1000, inner, wall * 1000))
        self.assertLess(inner, 100 * SLACK, "reuse path took %d ms" % inner)
        self.assertLess(wall, 0.250 * SLACK)
        # the registry file says what runs
        e = registry.read(self.proj, "code")
        self.assertEqual((e["pid"], e["port"], e["kind"]), (a["pid"], a["port"], "code"))
        # stop
        r, _ = _lpc(["stop", self.proj], self.env)
        self.assertIn(b"stopped code", r.stdout)
        self.assertFalse(registry.pid_alive(a["pid"]))
        self.assertIsNone(registry.read(self.proj, "code"))
        c, _ = self._code()
        self.assertFalse(c["reused"])
        self.assertNotEqual(c["pid"], a["pid"])

    def test_reuse_path_imports_nothing_heavy(self):
        self._code()
        runs = []
        for _ in range(5):           # the fastest of 5: load from other work only ever adds time, so the minimum is the path's own cost
            r = subprocess.run([sys.executable, "-X", "importtime", "-m", "lp.lpc.main", "code", self.proj, "--json"], cwd=ROOT,
                               env=self.env, capture_output=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            self.assertTrue(json.loads(r.stdout.decode().splitlines()[-1])["reused"])
            mods = {ln.split("|")[-1].strip(): ln for ln in r.stderr.decode().splitlines() if ln.startswith("import time:")}
            for h in ("subprocess", "hashlib", "socket", "urllib.request", "lp.lpc.folder", "lp.lpc.servers", "lp.lpc.binaries",
                      "lp.cli", "lp.util", "shlex", "secrets"):
                self.assertNotIn(h, mods, "the reuse path imports %s" % h)
            runs.append(sum(int(ln.split("|")[1]) for m, ln in mods.items() if m.startswith("lp")))
        lp_us = min(runs)
        # the budget is for a machine where importing json+argparse+pathlib+tempfile takes 15 ms; a slower (or busier) box
        # gets proportionally more, measured the same way right here
        ref = []
        for _ in range(5):
            r = subprocess.run([sys.executable, "-X", "importtime", "-c", "import json, argparse, pathlib, tempfile"],
                               env=self.env, capture_output=True, timeout=30)
            ref.append(sum(int(ln.split("|")[1]) for ln in r.stderr.decode().splitlines() if ln.startswith("import time:")
                           and ln.split("|")[-1].strip() in ("json", "argparse", "pathlib", "tempfile")))
        scale = max(1.0, min(ref) / 15000.0)
        sys.stderr.write("\n[lpc code reuse: lp.* imports %d us (fastest of %s); machine scale %.2f] " % (lp_us, runs, scale))
        self.assertLess(lp_us, 15000 * SLACK * scale)

    def test_two_at_once_give_one_server(self):
        procs = [subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "code", self.proj, "--json"], cwd=ROOT,
                                  env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(3)]
        outs = [json.loads(p.communicate(timeout=30)[0].decode().strip().splitlines()[-1]) for p in procs]
        self.assertEqual(len({o["pid"] for o in outs}), 1, outs)
        self.assertEqual(sorted(o["reused"] for o in outs), [False, True, True])

    def test_dead_server_is_replaced(self):
        a, _ = self._code()
        os.kill(a["pid"], 9)
        t0 = time.time()
        while registry.pid_alive(a["pid"]) and time.time() - t0 < 3:
            time.sleep(0.02)
        b, _ = self._code()
        self.assertFalse(b["reused"])
        self.assertNotEqual(b["pid"], a["pid"])

    def test_hub_is_lpws_hub_open(self):
        """`lpc DIR` runs M3's `lpws hub --open DIR` (it makes the signed-in link itself); a second open reuses the hub."""
        r, _ = _lpc([self.proj, "--json", "--no-open"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        a = json.loads(r.stdout.decode().splitlines()[-1])
        self.assertEqual((a["kind"], a["reused"]), ("hub", False))
        real = os.path.realpath(self.proj)
        self.assertIn("&open=" + real, a["url"])
        r, wall = _lpc([self.proj, "--json", "--no-open"], self.env)
        b = json.loads(r.stdout.decode().splitlines()[-1])
        self.assertEqual((b["kind"], b["reused"], b["pid"]), ("hub", True, a["pid"]))
        self.assertNotEqual(a["url"], b["url"])
        sys.stderr.write("\n[lpc DIR: hub start %d ms, hub reuse %d ms in-process] " % (a["ms"], b["ms"]))
        with open(os.path.join(self.home, "hub", "opens.log")) as f:
            calls = [json.loads(x) for x in f]
        self.assertEqual(calls, [["hub", "--open", real, "--no-browser"]] * 2)
        # no python-minted token for the hub, no per-folder registry entry for it
        self.assertIsNone(registry.read(self.proj, "hub"))
        r, _ = _lpc(["stop", "--all"], self.env)
        self.assertIn(b"stopped hub", r.stdout)
        self.assertFalse(registry.pid_alive(a["pid"]))

    def test_hub_falls_back_to_code_until_lpws_has_hub(self):
        self.env["FAKE_LPWS_NO_HUB"] = "1"
        r, _ = _lpc([self.proj, "--json"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"coming in this build", r.stderr)
        self.assertEqual(json.loads(r.stdout.decode().splitlines()[-1])["kind"], "code")

    def test_missing_folder(self):
        r, _ = _lpc(["code", os.path.join(self.tmp, "nope"), "--json"], self.env)
        self.assertEqual(r.returncode, 6)          # out.EXIT not_found
        self.assertIn("no such folder", json.loads(r.stdout)["error"]["message"])


class TestCleanStop(Home):
    """Windows has no SIGTERM (os.kill is TerminateProcess): stop_entry first asks lpws to stop itself as the owner (POST
    /api/pair, then POST /api/stop), so it ends its terminals and removes its server.json; only then the hard kill."""
    STOPF = os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_stop.py")

    def _fake(self, refuse=False):
        mark = os.path.join(self.tmp, "mark-%d" % len(os.listdir(self.tmp)))
        p = subprocess.Popen([sys.executable, self.STOPF, "x", "tok-1", mark] + (["refuse"] if refuse else []), stdout=subprocess.PIPE)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stdout.close()))
        port = int(p.stdout.readline())
        return p, port, mark

    def test_clean_stop_pairs_then_stops(self):
        p, port, mark = self._fake()
        with mock.patch.object(registry, "_owner_token", return_value="tok-1"):
            self.assertTrue(registry.clean_stop({"pid": p.pid, "port": port}, wait=5))
        p.wait(5)
        with open(mark) as fh:
            self.assertEqual(fh.read(), "stopped cleanly")

    def test_windows_stop_entry_asks_first_then_kills(self):
        killed = []
        real_kill = os.kill
        f = os.path.join(self.tmp, "entry.json")
        # the hard path on Windows is the whole process tree (registry.kill_tree: taskkill /T), not a bare TerminateProcess
        with mock.patch.object(registry.paths, "IS_WIN", True), mock.patch.object(registry, "_owner_token", return_value="tok-1"), \
                mock.patch.object(registry, "kill_tree", side_effect=lambda pid, *a, **k: (killed.append(pid), real_kill(pid, 9))[1]):
            # an lpws that stops itself: no TerminateProcess
            p, port, mark = self._fake()
            with open(f, "w") as fh:
                fh.write("{}")
            self.assertTrue(registry.stop_entry({"pid": p.pid, "port": port, "_file": f}, wait=5))
            p.wait(5)
            self.assertEqual((killed, os.path.exists(mark), os.path.exists(f)), ([], True, False))
            # one that refuses (an older lpws): killed as before
            p2, port2, mark2 = self._fake(refuse=True)
            self.assertTrue(registry.stop_entry({"pid": p2.pid, "port": port2}, wait=1, drop_file=False))
            p2.wait(5)
            self.assertEqual((killed, os.path.exists(mark2)), ([p2.pid], False))
        # no token (not an lpws, or no state): straight to the kill path, no request made
        self.assertIsNone(registry._owner_token({"bin": sys.executable, "state": self.tmp}))
        self.assertIsNone(registry._owner_token({"bin": "/x/lpws", "state": os.path.join(self.tmp, "none")}))
        self.assertFalse(registry.clean_stop({"pid": 1, "port": 0}))

    @unittest.skipIf(IS_WIN, "a shebang script stands in for the binary")
    def test_owner_token_comes_from_lpws_pair(self):
        st = os.path.join(self.tmp, "state")
        os.makedirs(st)
        b = os.path.join(self.tmp, "lpws")
        with open(b, "w") as fh:
            fh.write("#!/bin/sh\nexec %s %s \"$@\"\n" % (sys.executable, FAKE))
        os.chmod(b, 0o755)
        tok = registry._owner_token({"bin": b, "state": st})
        self.assertTrue(tok and len(tok) > 16)
        with open(os.path.join(st, "auth.json")) as fh:
            v = json.load(fh)
        self.assertEqual(v["pairings"][-1]["hash"], hashlib.sha256(tok.encode()).hexdigest())


if __name__ == "__main__":
    unittest.main()
