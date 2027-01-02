import json
import urllib.request
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


_GIVEN = set()


def free_port():
    """A free local port, never the same one twice in a run, below the kernel's ephemeral range (32768+): a port the kernel hands out
    with bind(0) can be taken by an outgoing connection before the test's server binds it (x86: keyd 'port ... is taken')."""
    import random
    for _ in range(200):
        p = random.randrange(20000, 32000)
        if p in _GIVEN:
            continue
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
        except OSError:
            continue
        finally:
            s.close()
        _GIVEN.add(p)
        return p
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Echo:
    """Local echo upstream (like httpbin /anything): records every request and echoes it back as JSON."""

    def __init__(self):
        self.seen = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode("utf-8", "replace") if n else ""
                rec = {"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body}
                outer.seen.append(rec)
                b = json.dumps(rec).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            do_GET = do_POST = do_PUT = _do

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def raw(self):
        return json.dumps(self.seen)

    def close(self):
        self.srv.shutdown()


def registry_server():
    """The in-process registry server, or skip: it is the hosted registry and is not in the open source tree."""
    try:
        from registry import server
    except ImportError:
        import unittest
        raise unittest.SkipTest("needs the registry server (hosted, not in this repository)")
    return server


class Registry:
    def __init__(self, admins=("admin",)):
        server = registry_server()
        self.dir = tempfile.mkdtemp(prefix="lp-reg-")
        self.srv, self.reg = server.serve("127.0.0.1", 0, os.path.join(self.dir, "r.db"), os.path.join(self.dir, "r.key"),
                                          admins, log=False)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        shutil.rmtree(self.dir, ignore_errors=True)


class User:
    """An lp user with its own LP_HOME (vault dir), file master-key backend and own keyd ports."""

    def __init__(self, name, registry_url, base):
        self.name = name
        self.home = os.path.join(base, name)
        os.makedirs(self.home)
        self.cwd = ROOT         # where lp runs; a test that must not depend on the checkout (its git, a pack there) sets its own
        self.env = dict(os.environ, LP_NO_UPDATE_CHECK="1", LP_HOME=self.home, LP_REGISTRY=registry_url, LP_MASTER_BACKEND="file",
                        LP_KEYD_PORT=str(free_port()), LP_RELAY_PORT=str(free_port()), PYTHONPATH=ROOT)
        for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
            self.env.pop(k, None)

    def lp(self, *args, input=None, check=True, timeout=120):
        p = subprocess.run([sys.executable, "-m", "lp"] + list(args), env=self.env, input=input, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=self.cwd)   # lp writes UTF-8 to pipes
        if check and p.returncode != 0:
            raise AssertionError("lp %s failed (%d):\n%s\n%s" % (" ".join(args), p.returncode, p.stdout, p.stderr))
        return p

    def lp_tty(self, *args, answer="", timeout=120, human="confirm", passkey=None):
        """Run lp at a (pseudo) terminal, as a person does; `answer` is typed in. When lp asks for a passkey confirmation,
        human="confirm" acts as the person's browser with their passkey (self.passkey, a software authenticator; see
        lp/webauthn.py), human=None does nothing (an agent faking a terminal cannot touch the sensor)."""
        import pty
        import re
        import threading
        m, s = pty.openpty()
        env = dict(self.env, LP_NO_BROWSER="1", LP_PRESENCE_TIMEOUT=self.env.get("LP_PRESENCE_TIMEOUT") or ("60" if human else "4"))
        p = subprocess.Popen([sys.executable, "-m", "lp"] + list(args), env=env, stdin=s, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, cwd=self.cwd, start_new_session=True)
        os.close(s)
        if answer:
            os.write(m, (answer + "\n").encode())
        out, err = [], []
        self.confirmed = []

        def read_err():
            for line in iter(p.stderr.readline, b""):
                t = line.decode()
                err.append(t)
                mm = re.search(r"(https?://\S+)/presence/([A-Za-z0-9_\-]+)", t)
                if mm and human == "confirm":
                    try:
                        self.confirmed.append(self.browser_confirm(mm.group(1), mm.group(2), passkey))
                    except Exception as e:  # noqa
                        err.append("browser_confirm failed: %r\n" % e)
        te = threading.Thread(target=read_err, daemon=True)
        te.start()
        out.append(p.stdout.read().decode())
        p.wait(timeout=timeout)
        te.join(10)
        os.close(m)
        return subprocess.CompletedProcess(p.args, p.returncode, "".join(out), "".join(err))

    def browser_confirm(self, base, pid, passkey=None):
        """What the person's browser does on the confirmation page, with a passkey."""
        from urllib.parse import urlsplit
        from lp import webauthn
        u = urlsplit(base)
        api = ("http://127.0.0.1:%d" % u.port if u.hostname == "localhost" else base) + "/v1/presence/" + pid

        def call(path, body=None):
            req = urllib.request.Request(api + path, data=json.dumps(body).encode() if body is not None else None, method="POST" if body is not None else "GET",
                                         headers={"Content-Type": "application/json", "User-Agent": "lp-tests/1.0"})
            return json.loads(urllib.request.urlopen(req, timeout=30).read())
        rp = call("/options")["rp_id"]
        if passkey is None:
            if getattr(self, "passkey", None) is None:
                self.passkey = webauthn.SoftAuthenticator(rp, base)
            passkey = self.passkey
        o = call("/options")
        steps = []
        if o["mode"] == "register":
            r = call("/register", dict(passkey.create(o["challenge"]), name="test passkey"))
            steps.append("register")
            if r.get("next") == "done":
                return steps
            o = call("/options")
        if o["mode"] == "assert":
            r = call("/assert", passkey.get(o["challenge"]))
            steps.append("assert")
            if r.get("next") == "register":
                o = call("/options")
                call("/register", dict(webauthn.SoftAuthenticator(rp, base).create(o["challenge"]), name="second"))
                steps.append("register")
        return steps

    def accept_invites(self):
        inv = json.loads(self.lp("invites", "--json").stdout)["incoming"]
        for i in inv:
            self.lp("invite", "accept", i["id"])
        return inv

    def stop(self):
        self.lp("host", "down", check=False)
        self.lp("keyd", "stop", check=False)

    def files_text(self):
        """Concatenated bytes of every file in this user's LP_HOME (to prove a value is absent)."""
        out = b""
        for d, _, fs in os.walk(self.home):
            for f in fs:
                try:
                    with open(os.path.join(d, f), "rb") as fh:
                        out += fh.read()
                except OSError:
                    pass
        return out


def wait(cond, secs=20):
    t0 = time.time()
    while time.time() - t0 < secs:
        if cond():
            return True
        time.sleep(0.2)
    return False
