"""The main lp flows on THIS machine, as a user (or their agent) runs them. CI runs it on Linux, macOS and Windows.

  1. add     `logicpacks add github.com/<public repo> --clone` (through uvx), the run/mock scripts it writes
  2. mocks   the generated lp-mock script serves the API; the generated lp-run script calls it with the MOCK key
  3. vault   `key add` (value on stdin) / `key ls` masked / the value read back from the vault (OS secret store:
             Windows Credential Manager on Windows)
  4. relay   owner keyd (`keyd start`) + a guest's `lp run` through the guest's own keyd, the owner's relay, then the
             upstream, all on loopback. The registry is a stub that signs tickets with a throwaway key.
  5. service (Windows, --service) `keyd install --at-login` creates the per-user logon task, `keyd uninstall` removes it

Run it with the python that has lp installed:  python tests/smoke_flows.py [--wheel dist/x.whl | --spec logicpacks@latest]
"""
import argparse
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IS_WIN = sys.platform.startswith("win")
REPO = "github.com/openai/openai-quickstart-node"
VAL = "sk-" + "lpSMOKE" + secrets.token_hex(12)   # fake, made at runtime
STEPS = []


def step(name):
    def deco(fn):
        STEPS.append((name, fn))
        return fn
    return deco


_GIVEN = set()


def free_port():
    """A free loopback port not handed out before in this run: the OS may give a just-closed port again, and keyd's port and
    relay port were once the same one (CI 29 Dec: "port 54139 or 54139 is taken")."""
    while True:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        if p not in _GIVEN:
            _GIVEN.add(p)
            return p


def wait_port(port, secs=60):
    t0 = time.time()
    while time.time() - t0 < secs:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.3)
    return False


def kill_tree(p):
    if p.poll() is not None:
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()


class Ctx:
    def __init__(self, a):
        self.base = tempfile.mkdtemp(prefix="lp-smoke-")
        exe_dir = os.path.dirname(sys.executable)
        cli = shutil.which("logicpacks", path=exe_dir + os.pathsep + os.path.join(exe_dir, "Scripts")) or shutil.which("logicpacks")
        if not cli:
            sys.exit("logicpacks is not installed next to %s" % sys.executable)
        self.lp_cli = [cli]
        uvx = shutil.which("uvx")
        if a.spec:
            self.add_cli = [uvx, a.spec] if uvx else sys.exit("--spec needs uvx")
        elif a.wheel and uvx:
            self.add_cli = [uvx, "--from", os.path.abspath(a.wheel), "logicpacks"]
        else:
            self.add_cli = self.lp_cli
        if a.spec:
            self.lp_cli = self.add_cli    # test the released package end to end
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() not in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "LP_HOME", "LP_REGISTRY",
                                         "LP_MASTER_BACKEND", "LP_KEYD_PORT", "LP_RELAY_PORT")}
        self.env.update(LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1")
        if not IS_WIN:
            self.env["LP_MASTER_BACKEND"] = "file"   # CI keychains are not unlocked; Windows uses Credential Manager for real
        self.homes = {}
        self.procs = []
        self.state = {}

    def home(self, who, registry=None):
        if who not in self.homes:
            h = os.path.join(self.base, "home-" + who)
            os.makedirs(h)
            self.homes[who] = dict(self.env, LP_HOME=h, LP_KEYD_PORT=str(free_port()), LP_RELAY_PORT=str(free_port()),
                                   LP_REGISTRY=registry or "http://127.0.0.1:%d" % free_port())
        return self.homes[who]

    def run(self, argv, env, input=None, check=True, timeout=600, cwd=None):
        p = subprocess.run(argv, env=env, input=input, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, cwd=cwd or self.base)
        if check and p.returncode != 0:
            raise AssertionError("%s failed (%d):\n%s\n%s" % (" ".join(argv), p.returncode, p.stdout[-3000:], p.stderr[-3000:]))
        return p

    def lp(self, who, *args, **kw):
        return self.run(self.lp_cli + list(args), self.homes[who], **kw)

    def py(self, who, code):
        """Python with the installed lp, in this home (in-process checks of the vault)."""
        return self.run([sys.executable, "-c", code], self.homes[who]).stdout.strip()

    def close(self):
        for p in self.procs:
            kill_tree(p)
        for who, env in self.homes.items():
            subprocess.run(self.lp_cli + ["keyd", "stop"], env=env, capture_output=True, timeout=60)
            if IS_WIN:   # remove this run's Credential Manager entry
                subprocess.run([sys.executable, "-c", "from lp import vault\ntry:\n vault.master_store().delete()\nexcept Exception:\n pass"],
                               env=env, capture_output=True, timeout=60)
        shutil.rmtree(self.base, ignore_errors=True)


# ------------------------------------------------------------------ 1. add --clone
@step("add --clone (uvx)")
def s_add(c):
    env = c.home("dev")
    c.state["repo"] = repo = os.path.join(c.base, "repo")
    c.state["mock_port"] = mp = free_port()
    out = c.run(c.add_cli + ["add", REPO, "--clone", "--dir", repo, "--mock-port", str(mp), "--json"], env).stdout
    r = json.loads(out[out.index("{"):])
    keys = {k["name"]: k["status"] for k in r["keys"]}
    assert "MOCK" in keys.get("OPENAI_API_KEY", ""), keys
    run_s, mock_s = ("lp-run.cmd", "lp-mock.cmd") if IS_WIN else ("lp-run.sh", "lp-mock.sh")
    for f in (".env.lp", "LOGICPACKS.md", run_s, mock_s, os.path.join(".logicpacks", "pack", "README.md")):
        assert os.path.isfile(os.path.join(repo, f)), "missing %s" % f
    assert r["run"].startswith(os.path.join(repo, run_s)), r["run"]
    with open(os.path.join(repo, "lp-run.sh"), "rb") as f:
        assert b"\r\n" not in f.read(), "lp-run.sh must keep LF line endings"
    return "%d pack files, keys %s" % (r["files"], ", ".join("%s=%s" % (k, v.split(":")[0]) for k, v in keys.items()))


# ------------------------------------------------------------------ 2. mocks start + a call through lp-run
CLIENT = r"""
import json, os, urllib.request
req = urllib.request.Request(os.environ["OPENAI_BASE_URL"] + "/chat/completions",
    data=json.dumps({"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello from the smoke test"}]}).encode(),
    headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"], "Content-Type": "application/json"})
r = json.loads(urllib.request.urlopen(req, timeout=60).read().decode())
print("MOCK-REPLY", r["object"], len(r["choices"]))
"""


@step("mocks start (lp-mock) + call through lp-run")
def s_mocks(c):
    repo, mp, env = c.state["repo"], c.state["mock_port"], dict(c.homes["dev"])
    env["LP_BIN"] = subprocess.list2cmdline(c.lp_cli) if IS_WIN else " ".join(c.lp_cli)
    if IS_WIN:
        argv, kw = ["cmd", "/c", os.path.join(repo, "lp-mock.cmd")], {"creationflags": 0x00000200}
    else:
        argv, kw = ["sh", os.path.join(repo, "lp-mock.sh")], {"start_new_session": True}
    log = open(os.path.join(c.base, "mock.log"), "wb")
    p = subprocess.Popen(argv, env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL, cwd=repo, **kw)
    c.procs.append(p)
    if not wait_port(mp, 90):
        log.close()
        raise AssertionError("mock did not listen on %d: %s" % (mp, open(log.name, errors="replace").read()[-2000:]))
    cl = os.path.join(c.base, "client.py")
    with open(cl, "w") as f:
        f.write(CLIENT)
    run = ["cmd", "/c", os.path.join(repo, "lp-run.cmd")] if IS_WIN else ["sh", os.path.join(repo, "lp-run.sh")]
    out = c.run(run + [sys.executable, cl], env, cwd=repo).stdout
    assert "MOCK-REPLY chat.completion 1" in out, out
    extra = ""
    if shutil.which("npm"):   # a bare `npm` (npm.cmd on Windows) through lp run, as the pack's dev command would be
        v = c.run(run + ["npm", "--version"], env, cwd=repo).stdout.strip().splitlines()[-1]
        extra = "; npm %s ran through lp-run" % v
    return "mock on 127.0.0.1:%d answered chat.completions through lp run%s" % (mp, extra)


# ------------------------------------------------------------------ 3. vault set/get
@step("vault set/get")
def s_vault(c):
    reg = c.state["registry"] = Registry()
    c.home("alice", reg.url)
    c.lp("alice", "key", "add", "SMOKE_KEY", "--hosts", "127.0.0.1", input=VAL + "\n")
    ls = c.lp("alice", "key", "ls", "--json").stdout
    assert VAL not in ls and "SMOKE_KEY" in ls, ls
    got = c.py("alice", "from lp import vault\nv = vault.Vault()\nprint(v.store.name, v.get('SMOKE_KEY') == %r)" % VAL)
    store, same = got.split()[-2:]
    assert same == "True", got
    if IS_WIN:
        assert store == "wincred", "expected Windows Credential Manager, got %s" % store
    for f in os.listdir(c.homes["alice"]["LP_HOME"]):
        p = os.path.join(c.homes["alice"]["LP_HOME"], f)
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                assert VAL.encode() not in fh.read(), "value in plain text in %s" % f
    return "master key in %s; value round-trips, never on disk in clear" % store


# ------------------------------------------------------------------ 4. keyd serve + guest call through the relay
class Echo:
    def __init__(self):
        self.seen = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                rec = {"path": self.path, "auth": self.headers.get("Authorization", "")}
                outer.seen.append(rec)
                b = json.dumps(rec).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


class Registry:
    """Stub of the registry endpoints the relay path uses. It signs tickets with a throwaway ed25519 key; the owner's keyd
    pins that key and verifies every ticket exactly as it does against the real registry."""

    def __init__(self):
        from lp import client, ed25519
        self.sk, self.pub = ed25519.generate()
        self.received = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/v1/registry-key":
                    return self._send(200, {"pub": client.b64e(outer.pub)})
                if path == "/v1/me/keys":
                    return self._send(200, {"received": outer.received, "given": []})
                if path == "/v1/revocations":
                    return self._send(200, {"revocations": []})
                if path == "/v1/grants":
                    return self._send(200, {"given": [], "received": []})
                self._send(404, {"error": "not in the stub"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode() or "{}")
                if self.path == "/v1/tickets":
                    g = next(r for r in outer.received if r["name"] == body["key"])
                    claims = {"id": "t-" + secrets.token_hex(6), "owner": body["owner"], "grantee": self.headers.get("X-LP-User"),
                              "key": body["key"], "grant": g["grant"], "pack": body.get("pack"), "exp": int(time.time()) + 900}
                    payload = client.b64e(json.dumps(claims).encode())
                    sig = client.b64e(ed25519.sign(outer.sk, payload.encode()))
                    return self._send(200, {"ticket": payload + "." + sig, "claims": claims})
                self._send(404, {"error": "not in the stub"})

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


GUEST = r"""
import os, sys, urllib.error, urllib.request
k = os.environ["SMOKE_KEY"]
print("GUEST-ENV", k)
req = urllib.request.Request(sys.argv[1] + "/anything", headers={"Authorization": "Bearer " + k})
try:
    print("GUEST-REPLY", urllib.request.urlopen(req, timeout=90).read().decode())
except urllib.error.HTTPError as e:
    print("GUEST-HTTP", e.code, e.read().decode(errors="replace"))
    sys.exit(3)
"""


def identity(c, who):
    c.py(who, "from lp import client, util\nclient.identity(create=True)\ncfg = util.config()\ncfg['handle'] = %r\n"
              "util.save_config(cfg)\nprint('ok')" % who)


@step("keyd serve + guest call through the relay (loopback)")
def s_relay(c):
    reg, echo = c.state["registry"], Echo()
    alice = c.homes["alice"]
    bob = c.home("bob", reg.url)
    identity(c, "alice")
    identity(c, "bob")
    gid = "g-" + secrets.token_hex(6)
    with open(os.path.join(alice["LP_HOME"], "grants.json"), "w") as f:   # what `lp share` + the guest's accept leave behind
        json.dump({gid: {"id": gid, "key": "SMOKE_KEY", "grantee": "bob", "exp": int(time.time()) + 3600}}, f)
    out = c.lp("alice", "keyd", "start").stdout
    assert "keyd running" in out, out
    relay = "http://127.0.0.1:%s" % alice["LP_RELAY_PORT"]
    with open(os.path.join(alice["LP_HOME"], "keys.json"), encoding="utf-8") as f:
        ph = json.load(f)["SMOKE_KEY"]["placeholder"]   # the owner's placeholder: the registry hands the guest the same one
    reg.received.append({"status": "active", "placeholder": ph, "owner": "alice", "name": "SMOKE_KEY", "grant": gid,
                         "hosts": ["127.0.0.1"], "host_url": relay, "exp": int(time.time()) + 3600})
    g = os.path.join(c.base, "guest.py")
    with open(g, "w") as f:
        f.write(GUEST)
    out = c.lp("bob", "run", "--keys", "SMOKE_KEY", "--", sys.executable, g, echo.url).stdout
    assert "GUEST-ENV " + ph in out, out
    assert any(r["auth"] == "Bearer " + VAL for r in echo.seen), "upstream did not get the real key: %s" % echo.seen
    assert VAL not in out, "the guest saw the real value"
    assert ph in out.split("GUEST-REPLY", 1)[1], "reply was not scrubbed back to the placeholder"
    for d, _, fs in os.walk(bob["LP_HOME"]):
        for f in fs:
            with open(os.path.join(d, f), "rb") as fh:
                assert VAL.encode() not in fh.read(), "value in the guest's home: %s" % f
    log = open(os.path.join(alice["LP_HOME"], "keyd.log"), encoding="utf-8").read()
    assert "relay-in key=SMOKE_KEY grantee=bob" in log, log[-1500:]
    # a ticket for a grant the owner does not hold is refused
    reg.received[0]["grant"] = "g-unknown"
    c.lp("bob", "keyd", "stop")   # drop the guest keyd's cached ticket
    out = c.lp("bob", "run", "--keys", "SMOKE_KEY", "--", sys.executable, g, echo.url, check=False)
    assert VAL not in out.stdout and len([r for r in echo.seen if r["auth"] == "Bearer " + VAL]) == 1, "unknown grant was served"
    return "owner keyd on %s injected the key for @bob; guest saw only %s..." % (relay, ph[:14])


# ------------------------------------------------------------------ 5. Windows login service
@step("keyd install --at-login / uninstall (Windows)")
def s_service(c):
    if not IS_WIN or not c.args.service:
        return "skipped (Windows with --service only)"
    env = c.home("svc")
    out = c.lp("svc", "keyd", "install", "--at-login").stdout
    task = c.py("svc", "from lp import keyd\nprint(keyd.service_names()[1])").splitlines()[-1]
    q = subprocess.run(["schtasks", "/Query", "/TN", task, "/V", "/FO", "LIST"], capture_output=True, text=True)
    how = "task" if q.returncode == 0 else "startup"
    if how == "task":
        assert "keyd-task.pyw" in q.stdout, q.stdout
    else:
        assert "Startup folder" in out, out
    c.lp("svc", "keyd", "uninstall")
    q = subprocess.run(["schtasks", "/Query", "/TN", task], capture_output=True, text=True)
    assert q.returncode != 0, "task still there after uninstall"
    assert not os.path.exists(os.path.join(env["LP_HOME"], "keyd-task.pyw"))
    return "%s %r created and removed (%s)" % (how, task, out.strip().splitlines()[-1][:120])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wheel", help="run `add` through `uvx --from <wheel> logicpacks`")
    ap.add_argument("--spec", help="test a released package end to end through uvx, e.g. logicpacks@latest")
    ap.add_argument("--service", action="store_true", help="Windows: also install/uninstall the login task")
    a = ap.parse_args()
    c = Ctx(a)
    c.args = a
    print("lp: %s | add: %s | %s" % (" ".join(c.lp_cli), " ".join(c.add_cli), sys.platform))
    print(c.run(c.lp_cli + ["--version"], c.env).stdout.strip())
    failed = 0
    try:
        for name, fn in STEPS:
            t0 = time.time()
            try:
                msg = fn(c)
                print("PASS %-50s %5.1fs  %s" % (name, time.time() - t0, msg))
            except Exception as e:
                failed += 1
                print("FAIL %-50s %5.1fs  %s: %s" % (name, time.time() - t0, type(e).__name__, e))
                if name.startswith(("add", "mocks", "vault")):
                    break   # later steps depend on these
    finally:
        c.close()
    print("smoke flows: %s" % ("all passed" if not failed else "%d failed" % failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
