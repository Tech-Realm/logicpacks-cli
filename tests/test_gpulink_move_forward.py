"""M17 move-forward: start_remote_hub, Forward (ssh -N -L, restart on drop, close), hand_off / hand_back against fake hubs.

Fakes (self-contained until tests/gpulink_fakes.py from M17-testkit lands): a fake ssh (LPC_SSH) that runs a command with
HOME = a local "remote home" and, for -N -L, forwards 127.0.0.1 ports itself; a fake `lpc` on the "box" that starts a fake
hub the way `lpc . --no-open --json` does; a fake local hub (Host check, one-time pair tokens, lphub cookie, X-LP-Hub) and
a fake `lpws pair` (LPC_BIN_DIR). No real ssh, no network beyond 127.0.0.1.
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.gpurent.link import move  # noqa: E402
from lp.gpurent.link.remote import Remote  # noqa: E402

PY = sys.executable

FAKE_SSH = r'''
import os, socket, subprocess, sys, threading, signal, json
a = sys.argv[1:]
log = os.environ.get("FAKE_SSH_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps(a) + "\n")
WITH_ARG = {"-F", "-i", "-o", "-p", "-L", "-l", "-E"}
fwd, noexec, i, rest = [], False, 0, []
while i < len(a):
    x = a[i]
    if x in WITH_ARG:
        if x == "-L":
            fwd.append(a[i + 1])
        i += 2
        continue
    if x in ("-N",):
        noexec = True
    if x.startswith("-"):
        i += 1
        continue
    rest = a[i + 1:]          # a[i] is user@host
    break
if noexec:
    def pipe(s, d):
        try:
            while True:
                b = s.recv(65536)
                if not b:
                    break
                d.sendall(b)
        except OSError:
            pass
        finally:
            for c in (s, d):
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
    def serve(l, rport):
        while True:
            c, _ = l.accept()
            try:
                u = socket.create_connection(("127.0.0.1", rport))
            except OSError:
                c.close()
                continue
            threading.Thread(target=pipe, args=(c, u), daemon=True).start()
            threading.Thread(target=pipe, args=(u, c), daemon=True).start()
    for spec in fwd:
        p = spec.split(":")
        lport, rport = int(p[1]), int(p[3])
        l = socket.socket()
        l.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            l.bind(("127.0.0.1", lport))
        except OSError as e:
            sys.stderr.write("bind: %s\n" % e)
            sys.exit(255)      # ExitOnForwardFailure
        l.listen(16)
        threading.Thread(target=serve, args=(l, rport), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *x: os._exit(0))
    threading.Event().wait()
env = dict(os.environ, HOME=os.environ["FAKE_REMOTE_HOME"], PATH=os.environ["FAKE_REMOTE_BIN"] + os.pathsep + "/usr/bin:/bin")
for k in ("LP_HOME", "LPC_SSH", "LPC_BIN_DIR"):     # this computer's settings are not the box's
    env.pop(k, None)
sys.exit(subprocess.run(["sh", "-c", " ".join(rest)], env=env, stdin=sys.stdin).returncode)
'''

# a tiny hub: /healthz, one-time pair tokens (from a file or argv), Host check on its own port, lphub cookie,
# /api/ws/remote records bodies (JSON lines) to REC
FAKE_HUB = r'''
import json, os, sys, secrets, http.server, socketserver, threading
port_file, tok_file, rec = sys.argv[1], sys.argv[2], sys.argv[3]
cookies = set()
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _send(self, st, body, extra=()):
        b = json.dumps(body).encode()
        self.send_response(st)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)
    def _ok_host(self):
        return self.headers.get("Host") == "127.0.0.1:%d" % self.server.server_address[1]
    def do_GET(self):
        if self.path == "/healthz" and self.headers.get("X-LP-Ws"):     # M17-hub: relayed to the folder's code child
            ck = (self.headers.get("Cookie") or "").replace("lphub=", "")
            if not self._ok_host() or ck not in cookies or self.headers.get("X-LP-Hub") != "1":
                return self._send(401, {"error": "sign in"})
            with open(rec, "a") as f:
                f.write(json.dumps({"m": "GET", "path": self.path, "ws": self.headers.get("X-LP-Ws")}) + "\n")
            return self._send(200, {"ok": True})
        if self.path == "/healthz":      # FAKE_HUB_OLD=1: a hub from binaries 0.1.0 (no remote_ws, 404 on /api/ws/remote)
            return self._send(200, {"ok": True, "hub": True} if os.environ.get("FAKE_HUB_OLD") else
                              {"ok": True, "hub": True, "remote_ws": 1})
        self._send(404, {"error": "no"})
    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")
    def _change(self, m):
        if not self._ok_host():
            return self._send(403, {"error": "host"})
        if self.headers.get("X-LP-Hub") != "1":
            return self._send(403, {"error": "refused"})
        b = self._body()
        if self.path == "/api/pair" and m == "POST":
            try:
                toks = set(open(tok_file).read().split())
            except OSError:
                toks = set()
            if b.get("token") in toks:
                toks.discard(b["token"])
                open(tok_file, "w").write("\n".join(toks))
                c = "id%s.%s" % (secrets.token_hex(2), secrets.token_hex(8))
                cookies.add(c)
                return self._send(200, {"ok": True}, [("Set-Cookie", "lphub=%s; Path=/; HttpOnly; SameSite=Strict" % c)])
            return self._send(401, {"error": "used"})
        ck = (self.headers.get("Cookie") or "").replace("lphub=", "")
        if ck not in cookies:
            return self._send(401, {"error": "sign in"})
        if self.path == "/api/ws/remote" and not os.environ.get("FAKE_HUB_OLD"):
            with open(rec, "a") as f:
                f.write(json.dumps({"m": m, "body": b}) + "\n")
            return self._send(200, {"ok": True, "ws": b.get("ws")})
        self._send(404, {"error": "no"})
    def do_POST(self):
        self._change("POST")
    def do_DELETE(self):
        self._change("DELETE")
class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    def server_bind(self):       # no socket.getfqdn(): a reverse lookup that stalls for many seconds on macOS CI
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
want = int(os.environ.get("FAKE_HUB_PORT") or 0)
s = S(("127.0.0.1", want), H)
tmp = port_file + ".tmp"
open(tmp, "w").write(json.dumps({"pid": os.getpid(), "port": s.server_address[1]}))
os.replace(tmp, port_file)
s.serve_forever()
'''

# `lpc . --no-open --json` on the box: start the hub detached, wait for hub.json, print lpc's JSON line
FAKE_LPC = r'''#!/bin/sh
exec "{py}" - "$@" <<'PYEOF'
import json, os, subprocess, sys, time, secrets
home = os.environ["HOME"]
hd = os.path.join(home, ".logicpacks", "hub")
os.makedirs(hd, exist_ok=True)
tok = secrets.token_hex(16)
open(os.path.join(hd, "tokens"), "w").write(tok)
open(os.path.join(home, "lpc-argv"), "w").write(json.dumps(sys.argv[1:]))
import hashlib
open(os.path.join(home, "lpc-env"), "w").write(json.dumps({k: hashlib.sha256(v.encode()).hexdigest()
                                                          for k, v in os.environ.items() if k.endswith("_API_KEY")}))
hj = os.path.join(hd, "hub.json")
if os.path.exists(hj):
    os.remove(hj)
subprocess.Popen(["{py}", "{hub}", hj, os.path.join(hd, "tokens"), os.path.join(home, "remote-rec")],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
for _ in range(400):
    if os.path.exists(hj):
        break
    time.sleep(0.01)
port = json.load(open(hj))["port"]
print(json.dumps({"kind": "hub", "folder": os.getcwd(), "ok": True,
                  "url": "http://127.0.0.1:%d/pair#token=%s&open=%s" % (port, tok, os.getcwd())}))
PYEOF
'''

FAKE_LPWS = r'''#!/bin/sh
# lpws pair --state DIR --label L --ttl N: mint a token the fake local hub accepts
exec "{py}" - "$@" <<'PYEOF'
import os, sys, secrets
a = sys.argv[1:]
assert a[0] == "pair", a
st = a[a.index("--state") + 1]
t = secrets.token_hex(16)
with open(os.path.join(st, "tokens"), "a") as f:
    f.write("\n" + t)
print(t)
PYEOF
'''


def _fwd(p):
    """a path for the fake scripts' sources (sh and Python string literals): C:\\Dev\\x -> C:/Dev/x (Windows takes /)"""
    return p.replace("\\", "/")


def _wait(fn, t=10.0):
    t0 = time.time()
    while time.time() - t0 < t:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    return None


def _read(p):
    with open(p) as f:
        return f.read()


def _connects(p):
    try:
        with socket.create_connection(("127.0.0.1", p), timeout=0.3):
            return True
    except OSError:
        return False


class MoveForwardTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lpc-mf-")
        self.pids = []
        self.procs = []
        j = lambda *p: os.path.join(self.d, *p)
        for sub in ("home", "lphome", "rhome", "rbin", "bin", "tools"):
            os.makedirs(j(sub))
        os.makedirs(j("rhome", "proj"))
        for name, src in (("fake_ssh.py", FAKE_SSH), ("fake_lpws_hub.py", FAKE_HUB)):
            with open(j("tools", name), "w") as f:
                f.write(src)
        for path, src in ((j("rbin", "lpc"), FAKE_LPC), (j("bin", "lpws"), FAKE_LPWS)):
            with open(path, "w") as f:
                f.write(src.replace("{py}", _fwd(PY)).replace("{hub}", _fwd(j("tools", "fake_lpws_hub.py"))))
            os.chmod(path, 0o755)
        self.env = {"HOME": j("home"), "LP_HOME": j("lphome"), "LPC_SSH": json.dumps([PY, j("tools", "fake_ssh.py")]),
                    "FAKE_REMOTE_HOME": j("rhome"), "FAKE_REMOTE_BIN": j("rbin"), "FAKE_SSH_LOG": j("ssh.log"),
                    "LPC_BIN_DIR": j("bin"), "LPC_NO_BROWSER": "1"}
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.rec = {"id": "gpu-test1", "gpu": "RTX 4090", "dph": 0.31, "conn": {"host": "box.invalid", "port": 2222, "user": "root"}}
        self.remote = Remote.from_rec(self.rec)
        move._local.clear()

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for hj in (os.path.join(self.d, "rhome", ".logicpacks", "hub", "hub.json"),):
            try:
                with open(hj) as f:
                    self.pids.append(json.load(f)["pid"])
            except (OSError, ValueError, KeyError):
                pass
        for p in self.procs:
            p.terminate()
            p.wait(timeout=5)
        for p in self.pids:                  # only PIDs these tests started
            try:
                os.kill(int(p), signal.SIGTERM)
            except OSError:
                pass
        if self.d.startswith(tempfile.gettempdir()) and os.path.basename(self.d).startswith("lpc-mf-"):
            shutil.rmtree(self.d, ignore_errors=True)

    # -------------------------------------------------------------- helpers
    def _local_hub(self, old=False):
        hd = os.path.join(self.d, "lphome", "hub")       # LP_HOME/hub: M17-hub's rule
        os.makedirs(hd, exist_ok=True)
        open(os.path.join(hd, "tokens"), "w").close()
        env = dict(os.environ, FAKE_HUB_OLD="1") if old else None
        p = subprocess.Popen([PY, os.path.join(self.d, "tools", "fake_lpws_hub.py"), os.path.join(hd, "hub.json"),
                              os.path.join(hd, "tokens"), os.path.join(self.d, "local-rec")],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        self.procs.append(p)
        self.assertTrue(_wait(lambda: os.path.exists(os.path.join(hd, "hub.json"))))
        return json.loads(_read(os.path.join(hd, "hub.json")))["port"]

    def _recs(self, name):
        try:
            with open(os.path.join(self.d, name)) as f:
                return [json.loads(l) for l in f if l.strip()]
        except OSError:
            return []

    # -------------------------------------------------------------- start_remote_hub
    def test_start_remote_hub_port_key_and_no_secret_in_argv_or_repr(self):
        hub = move.start_remote_hub(self.remote, "~/proj")
        port, key = hub
        self.assertTrue(_connects(port))
        self.assertEqual(key, _read(os.path.join(self.d, "rhome", ".logicpacks", "hub", "tokens")))
        self.assertEqual(os.path.realpath(hub.folder), os.path.realpath(os.path.join(self.d, "rhome", "proj")))
        self.assertEqual(json.loads(_read(os.path.join(self.d, "rhome", "lpc-argv"))), [".", "--no-open", "--json"])
        self.assertNotIn(key, repr(hub))
        self.assertNotIn(key, _read(self.env["FAKE_SSH_LOG"]))
        self.assertFalse(os.path.exists(os.path.join(self.d, "rhome", ".lpc-move", "hub.out")))

    def test_ai_keys_go_over_stdin_only(self):
        secret = "sk-test-" + "9" * 24
        os.environ["OPENAI_API_KEY"] = secret
        try:
            hub = move.start_remote_hub(self.remote, "~/proj", env=move.ai_env(None, only=["openai"]))
        finally:
            os.environ.pop("OPENAI_API_KEY", None)
        import hashlib
        got = json.loads(_read(os.path.join(self.d, "rhome", "lpc-env")))
        self.assertEqual(got.get("OPENAI_API_KEY"), hashlib.sha256(secret.encode()).hexdigest())   # the remote lpc has it
        log = _read(self.env["FAKE_SSH_LOG"])
        self.assertNotIn(secret, log)                                       # never in an ssh argv
        self.assertEqual(json.loads(log.splitlines()[-1])[-1], "sh -s")
        for dp, _, fs in os.walk(os.path.join(self.d, "rhome")):            # never written on the box
            for fn in fs:
                with open(os.path.join(dp, fn), "rb") as fh:
                    self.assertNotIn(secret.encode(), fh.read(), os.path.join(dp, fn))
        self.assertNotIn(secret, repr(hub))

    def test_ai_env_sources(self):
        os.makedirs(os.path.join(self.d, "lphome", "ws"), exist_ok=True)
        with open(os.path.join(self.d, "lphome", "ws", "ai.json"), "w") as f:
            json.dump({"providers": [{"id": "anthropic", "key": "ak-1"}, {"id": "ollama", "base": "http://127.0.0.1:11434/v1"},
                                     {"id": "together", "base": "https://api.together.xyz/v1", "key": "tk-1", "models": ["m1"]}]}, f)
        os.environ["GEMINI_API_KEY"] = "gk-1"
        try:
            self.assertEqual(move.ai_env(None), {})                 # never every provider by default
            e = move.ai_env(None, only={"anthropic", "gemini", "custom", "ollama"})
            self.assertEqual(e["ANTHROPIC_API_KEY"], "ak-1")
            self.assertEqual(e["GEMINI_API_KEY"], "gk-1")
            self.assertEqual((e["LPWS_AI_BASE_URL"], e["LPWS_AI_KEY"], e["LPWS_AI_MODELS"]), ("https://api.together.xyz/v1", "tk-1", "m1"))
            self.assertFalse(any("11434" in v for v in e.values()))
            self.assertEqual(set(move.ai_env(None, only={"anthropic"})), {"ANTHROPIC_API_KEY"})
        finally:
            os.environ.pop("GEMINI_API_KEY", None)

    def test_start_remote_hub_without_lpc_or_folder(self):
        os.remove(os.path.join(self.d, "rbin", "lpc"))
        env_path = os.environ["PATH"]
        with self.assertRaises(move.MoveError) as c:
            move.start_remote_hub(self.remote, "~/proj")
        self.assertIn("no lpc", str(c.exception))
        self.assertEqual(os.environ["PATH"], env_path)

    def test_start_remote_hub_missing_folder(self):
        with self.assertRaises(move.MoveError) as c:
            move.start_remote_hub(self.remote, "~/nope")
        self.assertIn("no folder", str(c.exception))

    def test_remote_path_quoting(self):
        self.assertEqual(move._remote_path("~/a b"), "\"$HOME\"/'a b'")
        self.assertEqual(move._remote_path("x;touch y"), "\"$HOME\"/'x;touch y'")
        self.assertEqual(move._remote_path("/abs/p"), "/abs/p")
        self.assertEqual(move._remote_path("~"), '"$HOME"')

    def test_parse_start_errors_never_carry_the_token(self):
        out = "LPCMOVE-OUT\n{\"url\": \"http://127.0.0.1:/pair#token=SECRETTOK\"}\nLPCMOVE-HUB\n\nLPCMOVE-RC 1\nboom"
        with self.assertRaises(move.MoveError) as c:
            move._parse_start(out)
        self.assertNotIn("SECRETTOK", str(c.exception))

    # -------------------------------------------------------------- Forward
    @unittest.skipIf(os.name == "nt", "POSIX process probes (os.kill 0 / SIGKILL) and a fake box whose kill cannot reach Windows pids")
    def test_forward_same_port_when_free_url_and_close_kills_own_pid(self):
        hub = move.start_remote_hub(self.remote, "proj")
        f = move.Forward(self.remote, hub.port)
        self.assertNotEqual(f.local_port, hub.port)       # the fake "remote" hub listens on this machine: the number is taken
        self.assertEqual(f.url, "http://127.0.0.1:%d/" % f.local_port)
        argv = json.loads(_read(self.env["FAKE_SSH_LOG"]).splitlines()[-1])
        self.assertIn("-N", argv)
        self.assertIn("127.0.0.1:%d:127.0.0.1:%d" % (f.local_port, hub.port), argv)
        self.assertIn("ExitOnForwardFailure=yes", argv)
        self.assertLess(argv.index("ServerAliveInterval=15"), argv.index("ServerAliveInterval=30"))
        st, _, b = move._http(f.local_port, "GET", "/healthz", host_port=hub.port)
        self.assertEqual(st, 200)
        pid = f.pid
        f.close()
        self.assertFalse(f.alive())
        self.assertIsNone(f.proc)
        with self.assertRaises(ProcessLookupError):      # terminated and reaped
            os.kill(pid, 0)
        self.assertTrue(_wait(lambda: not _connects(f.local_port), 3))

    def test_forward_prefers_same_number(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        rport = s.getsockname()[1]
        free = move._pick_port(rport)          # taken here: another one
        self.assertNotEqual(free, rport)
        s.close()
        self.assertEqual(move._pick_port(rport), rport)

    @unittest.skipIf(os.name == "nt", "POSIX process probes (os.kill 0 / SIGKILL) and a fake box whose kill cannot reach Windows pids")
    def test_forward_restarts_when_ssh_drops(self):
        hub = move.start_remote_hub(self.remote, "proj")
        f = move.Forward(self.remote, hub.port)
        try:
            first = f.pid
            os.kill(first, signal.SIGKILL)
            self.assertTrue(_wait(lambda: f.restarts >= 1 and f.pid != first and f.alive(), 15))
            self.assertTrue(_wait(lambda: move._http(f.local_port, "GET", "/healthz", host_port=hub.port)[0] == 200, 5))
        finally:
            f.close()

    def test_keepalive_signed_in_get_through_the_forward(self):
        hub = move.start_remote_hub(self.remote, "proj")
        old = move.Forward.KEEPALIVE_S
        move.Forward.KEEPALIVE_S = 0.2
        try:
            f = move.Forward(self.remote, hub.port)
            try:
                time.sleep(0.5)
                self.assertEqual(f.kept, 0)                           # not signed in yet: nothing sent
                move.sign_in_remote(f, hub)
                self.assertTrue(_wait(lambda: f.kept >= 2, 5))
                gets = [r for r in self._recs("rhome/remote-rec") if r.get("m") == "GET"]
                from urllib.parse import unquote
                self.assertTrue(gets and gets[0]["path"] == "/healthz")
                self.assertEqual(unquote(gets[0]["ws"]), hub.folder)
            finally:
                f.close()
            n = f.kept
            time.sleep(0.5)
            self.assertEqual(f.kept, n)                               # stops with close()
        finally:
            move.Forward.KEEPALIVE_S = old

    def test_forward_fails_cleanly(self):
        os.environ["LPC_SSH"] = json.dumps([PY, "-c", "import sys; sys.stderr.write('kex failed\\n'); sys.exit(255)"])
        move.Forward.READY_S = 2.0
        try:
            with self.assertRaises(move.MoveError) as c:
                move.Forward(self.remote, 45678)
            self.assertIn("kex failed", str(c.exception))
        finally:
            move.Forward.READY_S = 20.0

    # -------------------------------------------------------------- hand_off / hand_back / teardown
    @unittest.skipIf(os.name == "nt", "the fake local lpws here is a sh script; Windows runs lpws.exe (covered by the wine smoke)")
    def test_hand_off_then_hand_back_json_and_key_only_in_body(self):
        self._local_hub()
        hub = move.start_remote_hub(self.remote, "~/proj")
        token = hub.key
        f = move.Forward(self.remote, hub.port)
        try:
            v = move.hand_off("/Volumes/x/proj", f, self.rec, hub=hub)
            self.assertTrue(v.get("ok"))
            self.assertNotEqual(hub.key, token)             # traded for the remote cookie value
            body = self._recs("local-rec")[-1]
            self.assertEqual(body["m"], "POST")
            b = body["body"]
            self.assertEqual(set(b), {"ws", "url", "remote_port", "key", "remote_dir", "gpu", "price_per_hour", "stop", "rental"})
            self.assertEqual((b["ws"], b["url"], b["remote_port"], b["gpu"], b["price_per_hour"], b["rental"]),
                             ("/Volumes/x/proj", f.url, hub.port, "RTX 4090", 0.31, "gpu-test1"))
            self.assertEqual(b["stop"], "lpc gpu stop gpu-test1")
            self.assertEqual(os.path.realpath(b["remote_dir"]), os.path.realpath(os.path.join(self.d, "rhome", "proj")))
            self.assertEqual(b["key"], hub.key)
            # the key works against the remote hub through the forward (what the local hub's proxy will do)
            st, _, _ = move._http(f.local_port, "POST", "/api/ws/remote", {"ws": "probe"}, host_port=hub.port,
                                  cookie="lphub=" + b["key"])
            self.assertEqual(st, 200)
            self.assertNotIn(hub.key, _read(self.env["FAKE_SSH_LOG"]))
            self.assertTrue(move.update_sync("/Volumes/x/proj", {"state": "idle"}))
            self.assertEqual(self._recs("local-rec")[-1]["body"], {"ws": "/Volumes/x/proj", "sync": {"state": "idle"}})
            self.assertTrue(move.hand_back("/Volumes/x/proj"))
            self.assertEqual(self._recs("local-rec")[-1], {"m": "DELETE", "body": {"ws": "/Volumes/x/proj"}})
        finally:
            f.close()

    # -------------------------------------------------------------- the early capability check (binaries 0.1.1)
    def test_hub_refusal_before_anything_is_rented(self):
        self.assertIn("not running", move.hub_refusal())                 # no local hub
        self._local_hub(old=True)
        self.assertEqual(move.hub_refusal(), move.NO_REMOTE_WS)          # a hub without remote_ws: refuse
        self.assertIn("lpc update", move.NO_REMOTE_WS)
        self.assertIn("0.1.1", move.NO_REMOTE_WS)

    def test_hub_refusal_none_for_a_new_hub(self):
        self._local_hub()
        self.assertIsNone(move.hub_refusal())

    def test_check_mode_asks_the_hub_only_for_move(self):
        from lp.gpurent.link import modes
        proj = os.path.join(self.d, "rhome", "proj")
        self._local_hub(old=True)
        self.assertEqual(modes.check_mode("move", proj), move.NO_REMOTE_WS)
        self.assertIsNone(modes.check_mode("sync", proj))
        self.assertIsNone(modes.check_mode("note", proj))
        self.assertIsNone(modes.check_mode("terminal", proj))

    def test_lpc_gpu_move_refuses_before_renting(self):
        from unittest import mock
        from lp.gpurent import cli, session
        self._local_hub(old=True)
        proj = os.path.join(self.d, "rhome", "proj")
        cwd = os.getcwd()
        os.chdir(proj)
        try:
            with mock.patch.object(session, "start", side_effect=AssertionError("rented although the hub cannot take it")), \
                    mock.patch("sys.stderr") as err:
                rc = cli.main(["RTX4090", "--move", "--yes"])
        finally:
            os.chdir(cwd)
        self.assertEqual(rc, 2)
        self.assertIn("lpc update", "".join(c.args[0] for c in err.write.call_args_list))

    @unittest.skipIf(os.name == "nt", "the fake local lpws here is a sh script; Windows runs lpws.exe (covered by the wine smoke)")
    def test_old_hub_late_404_stops_the_remote_hub(self):
        """The fallback when the hub changed between the check and the switch: MoveError names lpc update, the forward is
        closed and the remote hub stopped (connect's rule)."""
        from unittest import mock
        self._local_hub(old=True)
        stopped = []
        real_stop = move.stop_remote_hub
        with mock.patch.object(move, "stop_remote_hub", side_effect=lambda r, h=None: stopped.append(h) or real_stop(r, h)):
            with self.assertRaises(move.MoveError) as c:
                move.connect(self.remote, "proj", "/w", self.rec)
        self.assertIn("lpc update", str(c.exception))
        self.assertEqual(len(stopped), 1)

    def test_hand_off_without_local_hub(self):
        hub = move.start_remote_hub(self.remote, "proj")
        f = move.Forward(self.remote, hub.port)
        try:
            with self.assertRaises(move.MoveError) as c:
                move.hand_off("/w", f, self.rec, hub=hub)
            self.assertIn("not running", str(c.exception))
            self.assertNotIn(hub.key, str(c.exception))
            self.assertFalse(move.hand_back("/w"))
        finally:
            f.close()

    @unittest.skipIf(os.name == "nt", "the fake local lpws here is a sh script; Windows runs lpws.exe (covered by the wine smoke)")
    def test_teardown_order_and_forward_closed(self):
        self._local_hub()
        hub = move.start_remote_hub(self.remote, "proj")
        f = move.Forward(self.remote, hub.port)
        move.hand_off("/w", f, self.rec, hub=hub)
        seen = []

        def pull():
            seen.append(("pull", self._recs("local-rec")[-1]["m"], _connects(hub.port), f.alive()))
            return True
        res = move.teardown("/w", self.remote, f, hub, pull_back=pull)
        # handed back first, then the remote lpws stopped (move-state: before pull_state), forward closed, then the pull
        self.assertEqual(seen, [("pull", "DELETE", False, False)])
        self.assertTrue(res["handed_back"])
        self.assertTrue(res["hub_stopped"])
        self.assertTrue(res["pulled"])
        self.assertEqual(res["errors"], [])

    def test_teardown_runs_every_step_when_pull_fails(self):
        hub = move.start_remote_hub(self.remote, "proj")
        f = move.Forward(self.remote, hub.port)

        def pull():
            raise RuntimeError("rsync broke")
        res = move.teardown("/w", self.remote, f, hub, pull_back=pull)
        self.assertIn("bring back: rsync broke", res["errors"])
        self.assertFalse(f.alive())


try:
    from tests import gpulink_fakes as gf          # M17-testkit's kit, once merged into lpc/m17-gpulink
except ImportError:
    gf = None


@unittest.skipUnless(gf, "tests/gpulink_fakes.py (M17-testkit) not on this branch yet")
class MoveForwardKitTest(unittest.TestCase):
    """The same flow on M17-testkit's fake ssh: its recorder must never see the AI key or the hub key."""

    def setUp(self):
        self.kit = gf.Kit()
        self.addCleanup(self.kit.close)
        self.rec = self.kit.rec()
        self.remote = Remote.from_rec(self.rec)
        self.tools = tempfile.mkdtemp(prefix="lpc-mfk-")
        self.addCleanup(shutil.rmtree, self.tools, True)
        with open(os.path.join(self.tools, "fake_lpws_hub.py"), "w") as f:
            f.write(FAKE_HUB)
        rb = os.path.join(self.kit.remote_root, ".local", "bin")
        os.makedirs(rb)
        os.makedirs(os.path.join(self.kit.remote_root, "proj"))
        with open(os.path.join(rb, "lpc"), "w") as f:
            f.write(FAKE_LPC.replace("{py}", _fwd(PY)).replace("{hub}", _fwd(os.path.join(self.tools, "fake_lpws_hub.py"))))
        os.chmod(os.path.join(rb, "lpc"), 0o755)

    @unittest.skipIf(os.name == "nt", "POSIX process probes (os.kill 0 / SIGKILL) and a fake box whose kill cannot reach Windows pids")
    def test_start_forward_stop_never_leaks(self):
        secret = "sk-kit-" + "7" * 24
        hub = move.start_remote_hub(self.remote, "~/proj", env={"OPENAI_API_KEY": secret})
        try:
            f = move.Forward(self.remote, hub.port)
            try:
                self.assertEqual(move._http(f.local_port, "GET", "/healthz", host_port=hub.port)[0], 200)
                move.sign_in_remote(f, hub)
            finally:
                f.close()
            self.kit.recorder.assert_never(self, secret, hub.key)
        finally:
            self.assertTrue(hub.stop())


if __name__ == "__main__":
    unittest.main()
