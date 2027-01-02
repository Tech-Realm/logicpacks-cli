"""End to end: `lpc .`, `lpc code .`, reuse and `lpc stop`, by running the real lpc command in a child process.

Every case gets its own HOME and LP_HOME in a temp folder (run.lpc_env: no keys, the LogicPacks API pointed at a closed
127.0.0.1 port, like a computer where the API does not answer) and --no-open (no browser). The lpws behind it is
tests/fakes/fake_lpws.py (serve + M3's per-user hub + one-time pairing, like the real binary), or a real lpws binary when
LPC_E2E_LPWS=/path/to/lpws is set (then both run). No binary is built or downloaded here.

    python3.12 -m unittest tests.lpc_e2e.test_e2e_hub_code -v          # from the repo root
    python3.12 -m pytest tests/lpc_e2e/test_e2e_hub_code.py -q -s       # same cases under pytest (timings with -s)
    LPC_UNDER_TEST="lpc" ...                 test an installed lpc instead of `python -m lp.lpc.main` (see run.py)
    LPC_E2E_LPWS=/path/lpws ...              also run the shared cases against that real lpws
    LPC_E2E_LPWS_HUB=0|1                     say whether that lpws has `hub` (default: read from its --help)
    LPC_SLACK=3                              widen the time limits (slow CI)

Speed budget (LPC-BRIEF): `lpc code .` cold to ready < 300 ms, reuse < 100 ms, both wall clock around the whole command,
times LPC_SLACK. On Windows the fake lpws is an lpws.exe made with pip's script launcher (distlib), so the same cases run.
"""
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    from . import run as R
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    sys.path.insert(0, HERE)
    import run as R

IS_WIN = sys.platform.startswith("win")
FAKE = os.path.join(os.path.dirname(HERE), "fakes", "fake_lpws.py")
SLACK = float(os.environ.get("LPC_SLACK") or os.environ.get("LP_TUI_SLACK") or 1)   # CI: the runner slack it sets
REAL = os.environ.get("LPC_E2E_LPWS") or ""
COLD_BUDGET_S = 0.300
REUSE_BUDGET_S = 0.100

_ENTRY = re.compile(r"^[0-9a-f]{16}\.json$")   # a server entry in LP_HOME/run (lp.lpc.registry.state_file)

EXIT = {"ok": 0, "error": 1, "usage": 2, "not_found": 6, "conflict": 8, "missing_dependency": 9}


def _say(msg):
    sys.stderr.write("\n[lpc e2e] %s\n" % msg)


# ---------- processes and ports ----------

def _alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if IS_WIN:                                   # os.kill(pid, 0) would terminate it on Windows
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)    # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _kill(pid):
    """Kill one pid we started (SIGKILL; TerminateProcess on Windows)."""
    if pid and _alive(pid):
        try:
            os.kill(int(pid), signal.SIGTERM if IS_WIN else signal.SIGKILL)
        except OSError:
            pass


def _wait_dead(pid, limit=5.0):
    t0 = time.time()
    while _alive(pid) and time.time() - t0 < limit:
        time.sleep(0.02)
    return not _alive(pid)


def _port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def _wait_closed(port, limit=5.0):
    t0 = time.time()
    while _port_open(port) and time.time() - t0 < limit:
        time.sleep(0.02)
    return not _port_open(port)


def _lan_ip():
    """This computer's address on the network (not 127.x), or None. A UDP connect sends nothing."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if ip.startswith("127.") or ip == "0.0.0.0" else ip


def _http(url, data=None, timeout=5):
    """(status, headers, body) without raising on 4xx/5xx."""
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _token(url):
    assert "#token=" in url, url
    return url.split("#token=", 1)[1].split("&", 1)[0]       # the hub's link goes on: &open=DIR[&kind=K&go=1]


def _port(d):
    """The port of an open result: `lpc code .` says it; `lpc .` (the hub) gives only its link."""
    if d.get("port"):
        return d["port"]
    m = re.match(r"^http://127\.0\.0\.1:(\d+)/", d["url"])
    assert m, d["url"]
    return int(m.group(1))


def _pair(port, token):
    """POST /api/pair. X-LP-Hub: 1 is what the hub page sends (the hub refuses a POST without it); lpws ignores it."""
    req = urllib.request.Request("http://127.0.0.1:%d/api/pair" % port, data=json.dumps({"token": token}).encode(),
                                 headers={"Content-Type": "application/json", "X-LP-Hub": "1"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _real_has_hub():
    v = os.environ.get("LPC_E2E_LPWS_HUB")
    if v in ("0", "1"):
        return v == "1"
    try:
        r = subprocess.run([REAL, "--help"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return re.search(r"\bhub\b", (r.stdout + r.stderr).decode("utf-8", "replace")) is not None


# ---------- the lpws binary in LPC_BIN_DIR ----------

def _make_fake_lpws(bindir):
    return R.make_fake_lpws(bindir, FAKE)


def _place_real_lpws(bindir):
    p = os.path.join(bindir, "lpws.exe" if IS_WIN else "lpws")
    if IS_WIN:
        shutil.copy2(os.path.abspath(REAL), p)
    else:
        os.symlink(os.path.abspath(REAL), p)
    return p


class World:
    """One isolated lpc world: HOME + LP_HOME, a bin dir with lpws, a project folder (all under one temp folder)."""

    def __init__(self, tmp, backend):
        self.tmp = tmp
        self.backend = backend
        self.bindir = os.path.join(tmp, "bin")
        self.proj = os.path.join(tmp, "my project")
        home = os.path.join(tmp, "userhome")
        for d in (self.bindir, self.proj, home):
            os.makedirs(d, exist_ok=True)
        if backend == "real":
            _place_real_lpws(self.bindir)
        else:
            _make_fake_lpws(self.bindir)
        env = R.lpc_env(home, LPC_BIN_DIR=self.bindir, LPC_NO_BROWSER="1")
        for k in [k for k in env if k.startswith("LPWS_")]:
            env.pop(k)
        self.env = env
        self.home = env["LP_HOME"]

    @property
    def run_dir(self):
        return os.path.join(self.home, "run")

    def run(self, *args, cwd=None, env=None, timeout=60):
        """(CompletedProcess, wall seconds) of `lpc args...`."""
        e = dict(self.env, **(env or {}))
        t0 = time.perf_counter()
        r = subprocess.run(R.lpc_cmd() + list(args), cwd=cwd or self.tmp, env=e, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout)
        return r, time.perf_counter() - t0

    def json(self, *args, rc=0, **kw):
        """The one JSON object `lpc args... --json` prints, checking the exit code."""
        r, wall = self.run(*(list(args) + ["--json"]), **kw)
        return self.parse(r, args, rc), wall

    @staticmethod
    def parse(r, args, rc=0):
        text = r.stdout.decode("utf-8", "replace").strip()
        assert r.returncode == rc, "lpc %s: exit %d (want %d)\nstdout: %s\nstderr: %s" % (
            " ".join(args), r.returncode, rc, text, r.stderr.decode("utf-8", "replace"))
        lines = text.splitlines()
        assert len(lines) == 1, "--json must print exactly one line, got: %r" % text
        return json.loads(lines[0])

    def entries(self):
        if not os.path.isdir(self.run_dir):
            return []
        out = []
        for n in sorted(os.listdir(self.run_dir)):
            if _ENTRY.match(n):
                with open(os.path.join(self.run_dir, n)) as f:
                    out.append(json.load(f))
        return out

    def files(self, suffix):
        if not os.path.isdir(self.run_dir):
            return []
        # server entries and start locks only: <sha256[:16]>.json|.lock (api.json etc. are lpc's other state)
        return sorted(n for n in os.listdir(self.run_dir) if n.endswith(suffix) and re.match(r"^[0-9a-f]{16}\.", n))

    def lpws_start_s(self):
        """Best-of-3 wall seconds of `lpws pair` alone (the lpws in LPC_BIN_DIR, in a scratch state folder)."""
        exe = os.path.join(self.bindir, "lpws.exe" if IS_WIN else "lpws")
        state = os.path.join(self.tmp, "timing-state")
        best = None
        for _ in range(3):
            t0 = time.perf_counter()
            subprocess.run([exe, "pair", "--state", state], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=30, check=True)
            t = time.perf_counter() - t0
            best = t if best is None else min(best, t)
        return best

    def hub(self):
        """{"pid", "port"} from the per-user hub's hub.json (LP_HOME/hub, where lpws hub keeps it), or None."""
        try:
            with open(os.path.join(self.home, "hub", "hub.json")) as f:
                v = json.load(f)
            return {"pid": v["pid"], "port": v["port"]}
        except (OSError, ValueError, KeyError):
            return None

    def lock_path(self, folder, kind):
        # the name lp.lpc.registry uses: sha256(realpath NUL kind)[:16] + ".lock"
        k = hashlib.sha256((os.path.realpath(folder) + "\0" + kind).encode()).hexdigest()[:16]
        os.makedirs(self.run_dir, exist_ok=True)
        return os.path.join(self.run_dir, k + ".lock")

    def cleanup(self):
        try:
            self.run("stop", "--all", timeout=30)
        except Exception:
            pass
        for e in self.entries() + [self.hub() or {}]:     # only servers of this isolated LP_HOME: ours
            _kill(e.get("pid"))


class _Base(unittest.TestCase):
    backend = "fake"

    def setUp(self):
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-e2e-hub-"))
        self.addCleanup(shutil.rmtree, tmp, True)          # runs last: the temp folder this case made
        self.w = World(tmp, self.backend)
        self.addCleanup(self.w.cleanup)

    def check_open_result(self, d, kind, folder):
        self.assertIs(d["ok"], True, d)
        self.assertEqual(d["exit_code"], 0, d)
        self.assertEqual(d["kind"], kind, d)
        self.assertEqual(d["folder"], os.path.realpath(folder))
        self.assertIs(d["opened"], False, "--no-open must not open a browser")
        self.assertTrue(d["url"].startswith("http://127.0.0.1:%d/pair#token=" % _port(d)), d["url"])
        if kind == "hub":                               # the page selects the folder lpc was started for
            self.assertIn("&open=", d["url"])
        self.assertTrue(_alive(d["pid"]))


class SharedCases:
    """Cases that run against the fake lpws and, with LPC_E2E_LPWS, against a real one."""

    def expected_hub_kind(self):
        if self.backend == "fake":
            return "hub"
        return "hub" if _real_has_hub() else "code"

    # ----- lpc . -----

    def test_dot_in_temp_folder_gives_url_200_and_pair_token_once(self):
        w = self.w
        want = self.expected_hub_kind()
        r, wall = w.run(".", "--no-open", "--json", cwd=w.proj)
        d = w.parse(r, [".", "--no-open"])
        self.check_open_result(d, want, w.proj)
        fell_back = b"coming in this build" in r.stderr
        self.assertEqual(fell_back, want == "code", "the fallback message must show exactly when the hub is missing: %s"
                         % r.stderr.decode("utf-8", "replace"))
        _say("lpc . (%s lpws, %s): %d ms in-process, %.0f ms wall" % (w.backend, d["kind"], d["ms"], wall * 1000))

        st, _, body = _http(d["url"])                  # the page the browser opens (the fragment stays in the browser)
        self.assertEqual(st, 200, body)
        port = _port(d)
        self.assertEqual(_http("http://127.0.0.1:%d/healthz" % port)[0], 200)

        tok = _token(d["url"])
        st, hdr, body = _pair(port, tok)
        self.assertEqual(st, 200, body)
        self.assertIn("Set-Cookie", hdr, "pairing must sign the browser in")
        st2, _, body2 = _pair(port, tok)
        self.assertEqual(st2, 401, "a pair token must work once: %s %s" % (st2, body2))
        if want == "code":
            self.assertEqual(_http("http://127.0.0.1:%d/api/pair?token=%s" % (port, tok))[0], 401)
        self.assertEqual(_pair(port, "not-a-real-token-at-all")[0], 401)

        if want == "hub":                               # one hub per user: its hub.json, not a per-folder entry
            self.assertEqual(w.hub(), {"pid": d["pid"], "port": port})
            self.assertEqual(w.entries(), [])
            again, _ = w.json(".", "--no-open", cwd=w.proj)          # a second `lpc .` reuses it with a new token
            self.assertIs(again["reused"], True)
            self.assertEqual((again["pid"], _port(again)), (d["pid"], port))
            self.assertNotEqual(_token(again["url"]), tok)
            self.assertEqual(_pair(port, _token(again["url"]))[0], 200)
        else:
            e = [x for x in w.entries() if x["kind"] == d["kind"]]
            self.assertEqual([(x["pid"], x["port"]) for x in e], [(d["pid"], d["port"])])
        self.assertEqual(w.files(".lock"), [], "the start lock must be gone after start")
        if want == "code":
            self.skipTest("this lpws (%s) has no `hub`: lpc . fell back to the coding workspace as it should, the hub "
                          "page itself is not covered by this run" % REAL)

    # ----- lpc code . -----

    def test_code_speed_budget_and_reuse_same_server(self):
        w = self.w
        colds = []
        for i in range(3):                              # cold: best of 3 fresh folders (one slow fork is noise)
            folder = os.path.join(w.tmp, "cold %d" % i)
            os.makedirs(folder)
            c, wall = w.json("code", ".", "--no-open", cwd=folder)
            self.check_open_result(c, "code", folder)
            self.assertIs(c["reused"], False)
            colds.append((wall, c))
        a, wall_a = w.json("code", ".", "--no-open", cwd=w.proj)
        self.check_open_result(a, "code", w.proj)
        self.assertIs(a["reused"], False)
        colds.append((wall_a, a))
        runs = [w.json("code", ".", "--no-open", cwd=w.proj) for _ in range(5)]
        for b, _ in runs:
            self.check_open_result(b, "code", w.proj)
            self.assertIs(b["reused"], True)
            self.assertEqual((b["pid"], b["port"]), (a["pid"], a["port"]), "a second open must reuse the server")
        urls = [a["url"]] + [b["url"] for b, _ in runs]
        self.assertEqual(len(set(urls)), len(urls), "every open mints a fresh pair token")
        for u in urls:                                  # every one of those tokens works, once
            self.assertEqual(_pair(a["port"], _token(u))[0], 200)
            self.assertEqual(_pair(a["port"], _token(u))[0], 401)
        c, _ = w.json("code", w.proj, "--no-open")      # a DIR argument names the same folder: same server
        self.assertIs(c["reused"], True)
        self.assertEqual(c["pid"], a["pid"])

        cold_wall = min(x for x, _ in colds)
        reuse_wall = min(x for _, x in runs)
        # The fake lpws is a Python script: each `lpws pair` (every open) and `lpws serve` (cold) pays a Python start
        # that the real binary does not. Take that start, measured here, off the fake's numbers; the real one pays it all.
        extra = w.lpws_start_s() if w.backend == "fake" else 0.0
        cold_lpc, reuse_lpc = cold_wall - 2 * extra, reuse_wall - extra
        _say("lpc code . (%s lpws): cold best %.0f ms wall (%s); reuse best %.0f ms wall (%s); fake lpws start %.0f ms, "
             "so lpc's part: cold %.0f ms, reuse %.0f ms; in-process cold %d ms, reuse %d ms"
             % (w.backend, cold_wall * 1000, ", ".join("%.0f" % (x * 1000) for x, _ in colds), reuse_wall * 1000,
                ", ".join("%.0f" % (x * 1000) for _, x in runs), extra * 1000, cold_lpc * 1000, reuse_lpc * 1000,
                min(c["ms"] for _, c in colds), min(b["ms"] for b, _ in runs)))
        self.assertLess(cold_lpc, COLD_BUDGET_S * SLACK, "lpc code . cold took %.0f ms wall (budget %.0f ms; %.0f ms of "
                        "fake lpws start already taken off)" % (cold_lpc * 1000, COLD_BUDGET_S * SLACK * 1000, 2000 * extra))
        self.assertLess(reuse_lpc, REUSE_BUDGET_S * SLACK, "lpc code . reuse took %.0f ms wall (budget %.0f ms; %.0f ms "
                        "of fake lpws start already taken off)" % (reuse_lpc * 1000, REUSE_BUDGET_S * SLACK * 1000, 1000 * extra))
        best = min(b["ms"] for b, _ in runs)
        if best >= a["ms"]:
            # load from other work only ever adds time: a busy stretch on a shared runner slowed all 5 reuses once
            # (99-129 ms wall against 16-33 ms on other runs) while the colds before them were quick. Measure again.
            more = [w.json("code", ".", "--no-open", cwd=w.proj) for _ in range(5)]
            for b, _ in more:
                self.assertIs(b["reused"], True)
                self.assertEqual((b["pid"], b["port"]), (a["pid"], a["port"]))
            best = min([best] + [b["ms"] for b, _ in more])
        self.assertLess(best, a["ms"], "reuse must be faster than a cold start")

    def test_code_parallel_opens_start_one_server(self):
        w = self.w
        argv = R.lpc_cmd() + ["code", ".", "--no-open", "--json"]
        procs = [subprocess.Popen(argv, cwd=w.proj, env=w.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) for _ in range(4)]
        res = []
        for p in procs:
            out, err = p.communicate(timeout=60)
            res.append(w.parse(subprocess.CompletedProcess(argv, p.returncode, out, err), ["code", ".", "(parallel)"]))
        self.assertEqual(len({(d["pid"], d["port"]) for d in res}), 1, "4 opens at once must share one server: %s" % res)
        self.assertEqual(sorted(d["reused"] for d in res), [False, True, True, True], res)
        self.assertEqual(len({d["url"] for d in res}), 4, "each open gets its own pair token")
        self.assertEqual(len(w.entries()), 1)
        self.assertEqual(w.files(".lock"), [])
        for d in res:
            self.assertEqual(_pair(d["port"], _token(d["url"]))[0], 200)

    def test_server_listens_on_loopback_only(self):
        w = self.w
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        self.assertTrue(_port_open(a["port"], "127.0.0.1"))
        ip = _lan_ip()
        if not ip:
            self.skipTest("this computer has no network address besides 127.0.0.1")
        self.assertFalse(_port_open(a["port"], ip), "lpws must not answer on the LAN address %s:%d" % (ip, a["port"]))

    # ----- lpc stop -----

    def test_stop_dir_closes_port_and_drops_lockfile(self):
        w = self.w
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        self.assertTrue(_port_open(a["port"]))
        self.assertEqual(len(w.files(".json")), 1)
        s, stop_wall = w.json("stop", w.proj)
        self.assertEqual([(x["kind"], x["pid"], x["port"]) for x in s["stopped"]], [("code", a["pid"], a["port"])], s)
        self.assertTrue(_wait_dead(a["pid"]), "the server process must be gone")
        self.assertTrue(_wait_closed(a["port"]), "the port must be closed")
        self.assertEqual(w.files(".json"), [], "the registry lockfile must be gone")
        self.assertEqual(w.files(".lock"), [])
        _say("lpc stop DIR (%s lpws): %.0f ms wall" % (w.backend, stop_wall * 1000))
        s2, _ = w.json("stop", w.proj)                  # nothing left: stop again is fine and says so
        self.assertEqual(s2["stopped"], [])
        r, _ = w.run("stop", w.proj)
        self.assertEqual(r.returncode, 0)
        self.assertIn(b"nothing running", r.stdout)
        c, _ = w.json("code", ".", "--no-open", cwd=w.proj)     # and the next open starts a new one
        self.assertIs(c["reused"], False)
        self.assertNotEqual(c["pid"], a["pid"])

    def test_stop_all(self):
        w = self.w
        other = os.path.join(w.tmp, "second folder")
        os.makedirs(other)
        started = [w.json("code", ".", "--no-open", cwd=w.proj)[0], w.json("code", other, "--no-open")[0]]
        self.assertEqual(len(w.files(".json")), len(started))      # one registry entry per code server
        if self.expected_hub_kind() == "hub":
            started.append(w.json(".", "--no-open", cwd=w.proj)[0])   # + the per-user hub (no registry entry)
        s, _ = w.json("stop", "--all", cwd=other)
        self.assertEqual(sorted((x["pid"], x["port"]) for x in s["stopped"]),
                         sorted((x["pid"], _port(x)) for x in started), s)
        for x in started:
            self.assertTrue(_wait_dead(x["pid"]), x)
            self.assertTrue(_wait_closed(_port(x)), x)
        self.assertIsNone(w.hub(), "the hub removes its hub.json when it stops")
        self.assertEqual(w.files(".json"), [])
        s2, _ = w.json("stop", "--all")
        self.assertEqual(s2["stopped"], [])
        r, _ = w.run("stop", "--all")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), b"nothing running")

    # ----- stale state -----

    def test_killed_server_lockfile_is_recovered_on_open(self):
        w = self.w
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        _kill(a["pid"])
        self.assertTrue(_wait_dead(a["pid"]) and _wait_closed(a["port"]))
        self.assertEqual(len(w.files(".json")), 1, "the registry file of the killed server is still there (stale)")
        b, wall = w.json("code", ".", "--no-open", cwd=w.proj)
        _say("lpc code . after a killed server (%s lpws): %.0f ms wall" % (w.backend, wall * 1000))
        self.assertIs(b["reused"], False)
        self.assertNotEqual(b["pid"], a["pid"])
        self.assertEqual(_http("http://127.0.0.1:%d/healthz" % b["port"])[0], 200)
        self.assertEqual(_pair(b["port"], _token(b["url"]))[0], 200)
        e = w.entries()
        self.assertEqual([x["pid"] for x in e], [b["pid"]], "the stale entry is replaced, not duplicated")

    def test_killed_server_lockfile_is_dropped_by_stop(self):
        w = self.w
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        _kill(a["pid"])
        self.assertTrue(_wait_dead(a["pid"]))
        s, _ = w.json("stop", w.proj)
        self.assertEqual(s["stopped"], [], "nothing was running")
        self.assertEqual(w.files(".json"), [], "the stale lockfile is removed")


class FakeOnlyCases:
    """Cases that need the fake's switches (no hub, die before ready) or a known hub."""

    def test_dot_human_output(self):
        w = self.w
        r, _ = w.run(".", "--no-open", cwd=w.proj)
        self.assertEqual(r.returncode, 0, r.stderr)
        out, err = r.stdout.decode(), r.stderr.decode()
        self.assertTrue(out.startswith("lpc my project: http://127.0.0.1:"), out)
        self.assertTrue(" in " in err and " ms" in err, err)

    def test_api_off_switch_same_as_api_down(self):
        """LPC_API_OFF=1 (no probe at all) and the default closed-port API both open at once."""
        w = self.w
        # the fake lpws is a Python script: take its own start (measured here) off, as the speed-budget case does
        extra = w.lpws_start_s()
        for env in ({"LPC_API_OFF": "1"}, {}):
            # best of 3 cold starts: the hosted Intel Macs once took 1.1 s with LPC_API_OFF=1, where no probe runs at
            # all (load, not the API); a dead API that slows lpc down is slow on every try and still fails
            best = None
            for _try in range(3):
                d, wall = w.json("code", ".", "--no-open", cwd=w.proj, env=env)
                self.check_open_result(d, "code", w.proj)
                h, wall_h = w.json(".", "--no-open", cwd=w.proj, env=env)
                self.check_open_result(h, "hub", w.proj)
                lpc_part = max(wall - 2 * extra, wall_h - extra)
                _say("lpc code . + lpc . cold with the API %s: %.0f / %.0f ms wall, fake lpws start %.0f ms" % (
                    "off" if env else "down", wall * 1000, wall_h * 1000, extra * 1000))
                s, _ = w.json("stop", "--all", env=env)      # the folder's code server and the per-user hub
                self.assertEqual(sorted(x["kind"] for x in s["stopped"]), ["code", "hub"], s)
                best = lpc_part if best is None else min(best, lpc_part)
                if best < COLD_BUDGET_S * SLACK:
                    break
                sys.stderr.write("\nRETRIED hub_code cold start (API %s): %.0f ms of lpc's own time, try %d\n"
                                 % ("off" if env else "down", lpc_part * 1000, _try + 2))
            self.assertLess(best, COLD_BUDGET_S * SLACK, "a dead API must not slow lpc down (%s): %.0f ms of lpc's "
                            "own time (best of 3)" % (env, best * 1000))

    def test_dot_cold_start_says_started_not_reused(self):
        """The first `lpc .` starts the hub (reused false); the next one only gets a new link from it (reused true)."""
        d, _ = self.w.json(".", "--no-open", cwd=self.w.proj)
        self.assertEqual(d["kind"], "hub")
        self.assertIs(d["reused"], False, "first `lpc .` started the hub: reused must be false")
        e, _ = self.w.json(".", "--no-open", cwd=self.w.proj)
        self.assertIs(e["reused"], True)
        self.assertLess(e["ms"], max(d["ms"], 1) * 5 + 50)

    def test_dot_kind_reaches_the_hub_link(self):
        """`lpc . --kind terminal` hands --kind to lpws hub, whose link opens that tile at once."""
        d, _ = self.w.json(".", "--kind", "terminal", "--no-open", cwd=self.w.proj)
        self.assertTrue(d["url"].endswith("&kind=terminal&go=1"), d["url"])

    def test_dot_falls_back_to_code_and_code_reuses_it(self):
        """While the lpws in use has no `hub`, `lpc .` opens the coding workspace; `lpc code .` then reuses that server."""
        w = self.w
        w.env["LPWS_FAKE_NO_HUB"] = "1"
        r, _ = w.run(".", "--no-open", "--json", cwd=w.proj)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"coming in this build", r.stderr)
        a = json.loads(r.stdout)
        self.assertEqual(a["kind"], "code")
        self.assertIs(a["reused"], False)
        b, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        self.assertIs(b["reused"], True)
        self.assertEqual((b["pid"], b["port"]), (a["pid"], a["port"]))

    def test_code_and_hub_are_separate_servers_per_folder(self):
        w = self.w
        other = os.path.join(w.tmp, "other")
        os.makedirs(other)
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        h, _ = w.json(".", "--no-open", cwd=w.proj)
        o, _ = w.json("code", other, "--no-open")
        self.assertEqual(h["kind"], "hub")
        self.assertEqual(len({a["pid"], h["pid"], o["pid"]}), 3)
        self.assertEqual(len({a["port"], _port(h), o["port"]}), 3)
        self.assertEqual(_pair(_port(h), _token(a["url"]))[0], 401, "a code token does not sign in on the hub")
        b, _ = w.json("code", ".", "--no-open", cwd=w.proj)     # a token for one server does not sign in on another
        self.assertEqual(_pair(o["port"], _token(b["url"]))[0], 401)
        self.assertEqual(_pair(b["port"], _token(b["url"]))[0], 200)

    def test_stop_dot_from_inside_the_folder(self):
        w = self.w
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        h, _ = w.json(".", "--no-open", cwd=w.proj)
        r, _ = w.run("stop", cwd=w.proj)               # no DIR = this folder: its servers, not the per-user hub
        self.assertEqual(r.returncode, 0, r.stderr)
        txt = r.stdout.decode()
        self.assertTrue("stopped code" in txt and "stopped hub" not in txt, txt)
        self.assertTrue(_wait_dead(a["pid"]) and _wait_closed(a["port"]))
        self.assertEqual(w.files(".json"), [])
        self.assertTrue(_alive(h["pid"]) and _port_open(_port(h)), "the hub serves every folder: it keeps running")
        r, _ = w.run("stop", "--all", cwd=w.proj)
        self.assertIn("stopped hub", r.stdout.decode())
        self.assertTrue(_wait_dead(h["pid"]) and _wait_closed(_port(h)))

    def test_stop_kind_only_stops_that_kind(self):
        w = self.w
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        h, _ = w.json(".", "--no-open", cwd=w.proj)
        s, _ = w.json("stop", w.proj, "--kind", "hub", rc=2)   # the hub is per user, not per folder: usage, add --all
        self.assertEqual(s["error"]["code"], "usage")
        self.assertIn("--all", s["error"]["hint"])
        self.assertTrue(_alive(h["pid"]))
        s, _ = w.json("stop", "--all", "--kind", "hub")
        self.assertEqual([x["kind"] for x in s["stopped"]], ["hub"])
        self.assertTrue(_wait_closed(_port(h)))
        self.assertTrue(_port_open(a["port"]) and _alive(a["pid"]))
        b, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        self.assertIs(b["reused"], True)
        self.assertEqual(b["pid"], a["pid"])

    def test_killed_server_lockfile_is_dropped_by_stop_all(self):
        w = self.w
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        _kill(a["pid"])
        self.assertTrue(_wait_dead(a["pid"]))
        s, _ = w.json("stop", "--all")
        self.assertEqual(s["stopped"], [])
        self.assertEqual(w.files(".json"), [])

    def test_stale_start_lock_of_dead_lpc_is_recovered(self):
        w = self.w
        lock = w.lock_path(w.proj, "code")
        with open(lock, "w") as f:
            f.write(str(_dead_pid()))                  # an lpc killed while it was starting the server
        a, wall = w.json("code", ".", "--no-open", cwd=w.proj)
        self.assertIs(a["reused"], False)
        self.assertFalse(os.path.exists(lock))
        self.assertLess(wall, 5 * SLACK, "a dead lpc's lock must not make us wait (%.1f s)" % wall)

    def test_old_start_lock_is_recovered(self):
        w = self.w
        lock = w.lock_path(w.proj, "code")
        with open(lock, "w") as f:
            f.write(str(os.getpid()))                  # a live pid, but the lock is older than the 30 s stale limit
        old = time.time() - 120
        os.utime(lock, (old, old))
        a, _ = w.json("code", ".", "--no-open", cwd=w.proj)
        self.assertIs(a["reused"], False)
        self.assertFalse(os.path.exists(lock))

    def test_held_start_lock_is_conflict_exit_8(self):
        w = self.w
        lock = w.lock_path(w.proj, "code")
        with open(lock, "w") as f:
            f.write(str(os.getpid()))                  # another lpc (alive) is starting this server right now
        d, wall = w.json("code", ".", "--no-open", cwd=w.proj, rc=EXIT["conflict"])
        self.assertIs(d["ok"], False)
        self.assertEqual(d["error"]["code"], "conflict", d)
        self.assertIn("lock", d["error"]["message"])
        self.assertTrue(os.path.exists(lock), "lpc must not break a live, fresh lock")
        self.assertEqual(w.files(".json"), [])
        _say("held lock -> exit 8 after %.1f s" % wall)

    def test_exit_codes(self):
        w = self.w
        nope = os.path.join(w.tmp, "no such folder")
        d, _ = w.json("code", nope, "--no-open", rc=EXIT["not_found"])
        self.assertEqual(d["error"]["code"], "not_found", d)
        self.assertIn("no such folder", d["error"]["message"])
        d, _ = w.json("code", ".", "--bogus", cwd=w.proj, rc=EXIT["usage"])
        self.assertEqual(d["error"]["code"], "usage")
        self.assertIn("--bogus", d["error"]["message"])
        for args in ([nope], ["stop", "--bogus"], ["stop", "--kind"]):    # `lpc <not a folder>`, bad stop options
            d, _ = w.json(*args, rc=EXIT["usage"])
            self.assertEqual(d["error"]["code"], "usage", (args, d))
        d, _ = w.json("stop", w.proj)
        self.assertIs(d["ok"], True)
        self.assertEqual(d["stopped"], [])
        r, _ = w.run("code", nope, "--no-open")        # human mode: same codes, message on stderr, nothing on stdout
        self.assertEqual(r.returncode, EXIT["not_found"])
        self.assertEqual(r.stdout, b"")
        self.assertIn(b"no such folder", r.stderr)
        r, _ = w.run("stop", "--bogus")
        self.assertEqual(r.returncode, EXIT["usage"])
        self.assertIn(b"unknown option", r.stderr)
        self.assertEqual(w.entries(), [], "no server was started by any of these")

    def test_exit_code_missing_lpws_binary(self):
        w = self.w
        empty = os.path.join(w.tmp, "empty-bin")
        os.makedirs(empty)
        for args in (["code", "."], ["."]):
            d, _ = w.json(*(args + ["--no-open"]), cwd=w.proj, env={"LPC_BIN_DIR": empty}, rc=EXIT["missing_dependency"])
            self.assertEqual(d["error"]["code"], "missing_dependency", d)
            self.assertIn("lpws", d["error"]["message"])

    def test_exit_code_server_dies_before_ready(self):
        w = self.w
        d, _ = w.json("code", ".", "--no-open", cwd=w.proj, env={"LPWS_FAKE_EXIT": "3"}, rc=EXIT["error"])
        self.assertEqual(d["error"]["code"], "error")
        self.assertTrue("exited" in d["error"]["message"] and "log" in d["error"]["message"], d)
        self.assertEqual(w.files(".json"), [])
        self.assertEqual(w.files(".lock"), [])


@R.skip_unless_lpc("cmd_hub", "run")
class TestHubCodeFakeLpws(SharedCases, FakeOnlyCases, _Base):
    backend = "fake"


@unittest.skipUnless(REAL, "set LPC_E2E_LPWS=/path/to/lpws to run these against a real lpws binary")
@R.skip_unless_lpc("cmd_hub", "run")
class TestHubCodeRealLpws(SharedCases, _Base):
    backend = "real"


if __name__ == "__main__":
    unittest.main()
