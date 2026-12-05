"""Shared setup for the no-account recipient tests and tests/acceptance/skills.py: a local 'GitHub' (bare repos under a
file:// base, used through LP_GIT_BASE), the demo shop on a free port, a stub converter, and throwaway homes."""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, "tests", "fixtures", "orders-app")
GIT = ["git", "-c", "user.name=lpqa", "-c", "user.email=lpqa@example.com"]


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def make_shop(dest, port=None, with_skill=False, env_canaries=None):
    """A working copy of the demo shop with its pack.yaml on `port`; optionally a Super Skill and a .env with canaries."""
    shutil.copytree(FIX, dest, ignore=shutil.ignore_patterns("data", "__pycache__"))
    port = port or free_port()
    p = os.path.join(dest, ".logicpacks", "pack.yaml")
    t = open(p).read().replace("8031", str(port))
    with open(p, "w") as f:
        f.write(t)
    for fn in ("README.md",):
        q = os.path.join(dest, fn)
        with open(q) as f:
            t = f.read()
        with open(q, "w") as f:
            f.write(t.replace("8031", str(port)))
    if env_canaries:
        with open(os.path.join(dest, ".env"), "w") as f:
            f.write("".join("%s=%s\n" % kv for kv in env_canaries.items()))
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=dest, check=True)
    if with_skill:
        r = subprocess.run([sys.executable, "-m", "lp", "skills", "gen", "change-order-status", "--flow", "orders"], cwd=dest,
                           env=dict(os.environ, PYTHONPATH=ROOT, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1", LP_MASTER_BACKEND="file",
                                    LP_HOME=os.path.join(os.path.dirname(dest), ".lphome-owner")), capture_output=True, text=True)
        if r.returncode:
            raise AssertionError(r.stdout + r.stderr)
    subprocess.run(["git", "add", "-A"], cwd=dest, check=True)
    subprocess.run(GIT + ["commit", "-qm", "demo shop"], cwd=dest, check=True)
    return port


def publish(src, git_base_dir, owner, repo):
    """Push a working copy as <git_base>/<owner>/<repo>.git and point its origin there."""
    bare = os.path.join(git_base_dir, owner, repo + ".git")
    os.makedirs(os.path.dirname(bare), exist_ok=True)
    if os.path.exists(bare):
        shutil.rmtree(bare)
    subprocess.run(["git", "clone", "-q", "--bare", src, bare], check=True)
    subprocess.run(["git", "-C", src, "remote", "remove", "origin"], capture_output=True)
    subprocess.run(["git", "-C", src, "remote", "add", "origin", "file://" + bare], check=True)
    return "file://" + bare


class Converter:
    """Stand-in for convert.logicpacks.io: POST /api/drafts like an anonymous visitor."""

    def __init__(self):
        self.drafts = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.drafts.append({"body": body, "auth": self.headers.get("Authorization"), "sig": self.headers.get("X-LP-Sig")})
                b = json.dumps({"id": "d%011d" % len(outer.drafts), "owner_token": "tok_" + "z" * 20, "repo": body.get("repo", "")[11:],
                                "sha": "0" * 40}).encode()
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

    def close(self):
        self.srv.shutdown()


def allow_repo(env, ref):
    """What the person does once (dialog / terminal) before someone else's repo runs: recorded in their consent file."""
    code = "from lp import consent; consent.record([(%r, 'repo')], 'test-person')" % ref
    subprocess.run([sys.executable, "-c", code], env=dict(env, PYTHONPATH=ROOT), check=True)


def no_handle(home):
    c = {}
    try:
        c = json.load(open(os.path.join(home, "config.json")))
    except (OSError, ValueError):
        pass
    return not c.get("handle") and not os.path.exists(os.path.join(home, "identity.bin"))


def app_get(port, path):
    import urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open("http://127.0.0.1:%d%s" % (port, path), timeout=10) as r:
        return r.read().decode()


def app_post(port, path, body=None, form=None):
    import urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if form is not None:
        data, ctype = "&".join("%s=%s" % kv for kv in form.items()).encode(), "application/x-www-form-urlencoded"
    else:
        data, ctype = json.dumps(body or {}).encode(), "application/json"
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method="POST", headers={"Content-Type": ctype})
    with op.open(req, timeout=20) as r:
        return r.read().decode()


def status_on_page(html):
    m = re.search(r'<b id="status">([a-z]+)<', html)
    return m.group(1) if m else None
