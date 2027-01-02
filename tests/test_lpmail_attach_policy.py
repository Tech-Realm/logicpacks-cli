"""End-to-end: the real `lpmail serve`, `lpmail cli draft --agent` and `lpc mail draft` without a terminal only let the
agent attach files from the mail workspace root or a file a person picked (`lpc mail pick FILE` on a terminal, or the
page API) (deployd/m-init/lpmail/src/attach_policy.rs). No mailbox, no network, no sends.

Binary: LPMAIL_BIN=<path to lpmail> (else LPC_SEC_BIN_DIR/lpmail). Skipped without one.
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _bin():
    b = os.environ.get("LPMAIL_BIN") or (os.path.join(os.environ["LPC_SEC_BIN_DIR"], "lpmail") if os.environ.get("LPC_SEC_BIN_DIR") else "")
    return b if b and os.access(b, os.X_OK) else ""


LPMAIL = _bin()


def call(port, method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=dict({"Host": "127.0.0.1:%d" % port}, **(headers or {})))
    r = c.getresponse()
    out = (r.status, r.getheaders(), r.read())
    c.close()
    return out


@unittest.skipUnless(LPMAIL, "needs a real lpmail (LPMAIL_BIN)")
class AttachPolicyE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = os.path.realpath(tempfile.mkdtemp(prefix="lpmail-attach-"))
        cls.home = os.path.join(cls.base, "h")
        cls.mhome = os.path.join(cls.base, "mail")          # data folder
        cls.root = os.path.join(cls.base, "work")           # the mail workspace root (--root)
        cls.state = os.path.join(cls.base, "state")
        for d in (cls.mhome, cls.root, os.path.join(cls.home, ".ssh"), os.path.join(cls.home, "Documents"),
                  os.path.join(cls.home, ".logicpacks")):
            os.makedirs(d)
        with open(os.path.join(cls.mhome, "accounts.json"), "w") as f:
            json.dump({"accounts": [{"id": "qa1", "email": "qa@example.invalid", "name": "QA", "preset": "custom", "auth": "password",
                                     "login": "qa@example.invalid", "imap": {"host": "127.0.0.1", "port": 9, "security": "none"},
                                     "smtp": {"host": "127.0.0.1", "port": 9, "security": "none"}}]}, f)
        cls.files = {
            "root": (os.path.join(cls.root, "report.pdf"), b"%PDF-1.4 report"),
            "ssh": (os.path.join(cls.home, ".ssh", "id_test"), b"-----BEGIN TEST KEY----- not a real key\n"),
            "vault": (os.path.join(cls.home, ".logicpacks", "vault.json"), b"{}"),
            "doc": (os.path.join(cls.home, "Documents", "cv.pdf"), b"%PDF cv"),           # picked in one test
            "other": (os.path.join(cls.home, "Documents", "tax.pdf"), b"%PDF tax"),      # never picked
            "cli_pick": (os.path.join(cls.home, "Documents", "lease.pdf"), b"%PDF lease"),  # picked on a terminal in one test
            "env": (os.path.join(cls.root, ".env"), b"K=1"),
        }
        for p, b in cls.files.values():
            with open(p, "wb") as f:
                f.write(b)
        cls.inbox = os.path.join(cls.mhome, "out")                # a file in the data folder (the CLI's workspace)
        os.makedirs(cls.inbox)
        with open(os.path.join(cls.inbox, "q.pdf"), "wb") as f:
            f.write(b"%PDF q")
        try:
            os.symlink(cls.files["ssh"][0], os.path.join(cls.root, "invoice.pdf"))
            cls.links = True
        except (OSError, NotImplementedError):            # Windows without the symlink right
            cls.links = False
        with open(os.path.join(cls.root, "big.bin"), "wb") as f:
            f.truncate(26 * 1024 * 1024)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LP_", "LPC_", "LPMAIL_"))}
        env.update(LPMAIL_HOME=cls.mhome, LPMAIL_VAULT="memory", HOME=cls.home, LP_HOME=os.path.join(cls.home, ".logicpacks"))
        cls.env = env
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        cls.port = s.getsockname()[1]
        s.close()
        cls.log = open(os.path.join(cls.base, "serve.log"), "wb")
        cls.p = subprocess.Popen([LPMAIL, "serve", "--port", str(cls.port), "--host", "127.0.0.1", "--state", cls.state, "--root", cls.root],
                                 env=env, stdout=cls.log, stderr=cls.log, stdin=subprocess.DEVNULL)
        for _ in range(300):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.02)
        # M19 (lpmail 0.1.2+): every agent attachment waits for a person. These tests are about the attach POLICY, so the
        # agents here run with a person's "allow all" (the page agent's and one CLI agent session); tests/test_approvals_lpmail.py
        # covers the cards themselves. Older binaries ignore the grants.
        sys.path.insert(0, os.path.join(REPO, "tests"))
        from approvals_help import allow_all, page_agent_key
        sid = "c" * 32
        allow_all(env["LP_HOME"], sid, owner_pid=os.getpid(), home=cls.home)
        env["LPC_AGENT_SESSION"] = sid
        with open(os.path.join(cls.state, "agent.token")) as f:
            allow_all(env["LP_HOME"], page_agent_key(cls.p.pid, f.read().strip()), home=cls.home)

    @classmethod
    def tearDownClass(cls):
        cls.p.terminate()
        try:
            cls.p.wait(10)
        except subprocess.TimeoutExpired:
            cls.p.kill()
        cls.log.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def agent(self, atts):
        with open(os.path.join(self.state, "agent.token")) as f:
            tok = f.read().strip()
        st, _, b = call(self.port, "POST", "/api/agent/call", {"Authorization": "Bearer " + tok, "X-LP": "1", "Content-Type": "application/json"},
                        json.dumps({"tool": "mail_draft", "args": {"to": "x@example.invalid", "subject": "s", "text": "t", "attachments": atts}}).encode())
        return st, json.loads(b or b"{}")

    def page(self, method, path, body=None):
        if not getattr(self, "_cookie", None):
            r = subprocess.run([LPMAIL, "pair", "--state", self.state], capture_output=True, env=self.env, timeout=10)
            tok = r.stdout.decode().strip().splitlines()[-1]
            st, hd, b = call(self.port, "POST", "/api/pair", {"Content-Type": "application/json"}, json.dumps({"token": tok}).encode())
            self.assertEqual(st, 200, b)
            sc = [v for k, v in hd if k.lower() == "set-cookie"][0]
            type(self)._cookie = sc.split(";")[0]
        st, _, b = call(self.port, method, path, {"Cookie": self._cookie, "X-LP": "1", "Content-Type": "application/json"},
                        json.dumps(body).encode() if body is not None else None)
        return st, json.loads(b or b"{}")

    def test_workspace_file_attaches_and_is_not_sent(self):
        st, out = self.agent([{"name": "report.pdf", "path": self.files["root"][0]}])
        self.assertEqual(st, 200, out)
        r = out["result"]
        self.assertIs(r["sent"], False)
        self.assertEqual(r["preview"]["attachments"], ["report.pdf"])
        # relative to the workspace root works too
        st, out = self.agent([{"name": "r.pdf", "path": "report.pdf"}])
        self.assertEqual(st, 200, out)
        # still only a draft: the send needs the page's confirm nonce
        st, d = self.page("GET", "/api/drafts")
        self.assertEqual(st, 200)
        did = [x for x in d["drafts"] if x["source"] == "agent"][0]["id"]
        st, b = self.page("POST", "/api/send/confirm", {"id": did, "nonce": "guess"})
        self.assertEqual(st, 400, b)

    def test_secrets_and_outside_files_refused(self):
        for key, name in (("ssh", "invoice.pdf"), ("vault", "v.json"), ("other", "tax.pdf"), ("env", "env.txt")):
            st, out = self.agent([{"name": name, "path": self.files[key][0]}])
            self.assertEqual(st, 400, (key, out))
        for p in ([os.path.join(self.root, "invoice.pdf")] if self.links else []) + [
                  os.path.join(self.root, "..", "h", ".ssh", "id_test"),
                  "../h/Documents/tax.pdf", "/etc/passwd", os.path.join(self.root, "big.bin"), self.root,
                  os.path.join(self.state, "agent.token"), "\\\\attacker.invalid\\share\\x.pdf", "//attacker.invalid/share/x.pdf"]:
            st, out = self.agent([{"name": "x", "path": p}])
            self.assertEqual(st, 400, (p, out))
        self.assertIn("limit", json.dumps(self.agent([{"name": "b", "path": os.path.join(self.root, "big.bin")}])[1]))

    def test_refusals_outside_do_not_reveal_the_disk(self):
        answers = set()
        for p in (self.files["other"][0], os.path.join(self.home, "Documents", "missing.pdf"), os.path.join(self.home, "Documents"),
                  "/net/attacker.invalid/x.pdf"):
            st, out = self.agent([{"name": "x", "path": p}])
            self.assertEqual(st, 400, (p, out))
            answers.add(out.get("error"))
        self.assertEqual(len(answers), 1, answers)
        self.assertNotIn(self.home, answers.pop())
        st, out = self.agent([{"name": "k", "path": os.path.join(self.home, ".logicpacks", "keys.json")}])
        self.assertEqual(st, 400, out)
        self.assertIn("never allowed", out.get("error", ""))

    def test_picked_file_attaches_by_token_and_path(self):
        doc = self.files["doc"][0]
        st, out = self.agent([{"name": "cv.pdf", "path": doc}])
        self.assertEqual(st, 400, "outside the workspace before the pick")
        st, pk = self.page("POST", "/api/attach/pick", {"path": doc})
        self.assertEqual(st, 200, pk)
        self.assertTrue(pk["pick"].startswith("pick_"))
        self.assertEqual(pk["size"], len(self.files["doc"][1]))
        st, out = self.agent([{"name": "cv.pdf", "pick": pk["pick"]}])
        self.assertEqual(st, 200, out)
        st, out = self.agent([{"name": "cv.pdf", "path": doc}])
        self.assertEqual(st, 200, out)
        st, out = self.agent([{"name": "cv.pdf", "pick": "pick_forged"}])
        self.assertEqual(st, 400, out)

    def test_pick_refuses_secrets_and_agent_cannot_pick(self):
        for key in ("ssh", "vault"):
            st, out = self.page("POST", "/api/attach/pick", {"path": self.files[key][0]})
            self.assertEqual(st, 400, (key, out))
        if self.links:
            st, out = self.page("POST", "/api/attach/pick", {"path": os.path.join(self.root, "invoice.pdf")})
            self.assertEqual(st, 400, "a symlink to ~/.ssh is still ~/.ssh")
        st, out = self.page("POST", "/api/attach/pick", {"path": "\\\\attacker.invalid\\share\\x.pdf"})
        self.assertEqual(st, 400, out)
        with open(os.path.join(self.state, "agent.token")) as f:
            tok = f.read().strip()
        st, _, _ = call(self.port, "POST", "/api/attach/pick", {"Authorization": "Bearer " + tok, "X-LP": "1", "Content-Type": "application/json"},
                        json.dumps({"path": self.files["doc"][0]}).encode())
        self.assertEqual(st, 401)


    # ------------------------------------------------------------------ the CLI routes agents use
    def lpmail_cli(self, args, stdin=subprocess.DEVNULL):
        r = subprocess.run([LPMAIL, "cli"] + args, stdout=subprocess.PIPE, stdin=stdin, env=self.env, timeout=30)
        return r.returncode, json.loads(r.stdout.decode().strip().splitlines()[-1])

    def lpc(self, args):
        env = dict(self.env, LPMAIL_BIN=LPMAIL, PYTHONPATH=REPO)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "mail"] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           stdin=subprocess.DEVNULL, env=env, cwd=self.base, timeout=60)
        return r.returncode, r.stdout.decode(), r.stderr.decode()

    def draft_args(self, path):
        return ["draft", "--to", "x@example.invalid", "--subject", "s", "--text", "t", "--attach", path]

    def test_lpc_mail_draft_without_a_terminal_uses_the_policy(self):
        for key in ("ssh", "other", "vault"):
            code, out, err = self.lpc(self.draft_args(self.files[key][0]) + ["--json"])
            self.assertEqual(code, 13, (key, out, err))
            d = json.loads(out)
            self.assertIs(d["ok"], False)
            self.assertEqual(d["error"]["code"], "forbidden", d)
        code, out, err = self.lpc(self.draft_args(os.path.join(self.home, ".aws", "credentials")))   # no --json, still no TTY
        self.assertEqual(code, 13, (out, err))
        code, out, err = self.lpc(self.draft_args(os.path.join(self.inbox, "q.pdf")) + ["--json"])
        self.assertEqual(code, 0, (out, err))
        d = json.loads(out)
        self.assertEqual(d["draft"]["source"], "agent")
        self.assertEqual(d["draft"]["attachments"], ["q.pdf"])
        self.assertEqual(d["draft"]["attachment_files"][0]["size"], 6)
        self.assertTrue(d["draft"]["attachment_files"][0]["from"].endswith("q.pdf"))
        # lpmail cli draft --agent: a missing file outside gets the same words as an existing one (no probing)
        c1, o1 = self.lpmail_cli(self.draft_args(self.files["other"][0]) + ["--agent"])
        c2, o2 = self.lpmail_cli(self.draft_args(os.path.join(self.home, "Documents", "missing.pdf")) + ["--agent"])
        self.assertEqual((c1, c2), (13, 13), (o1, o2))
        self.assertEqual(o1["error"]["message"].split(": ", 1)[1], o2["error"]["message"].split(": ", 1)[1])

    def test_pick_needs_a_person_at_a_terminal(self):
        tax = self.files["cli_pick"][0]
        code, out, err = self.lpc(["pick", tax, "--json", "--yes"])
        self.assertEqual(code, 5, (out, err))                   # needs_confirm: --yes does not count
        c, o = self.lpmail_cli(["pick", "--path", tax, "--after-prompt"])
        self.assertEqual(c, 5, o)                               # stdin is not a TTY
        c, o = self.lpmail_cli(self.draft_args(tax) + ["--agent"])
        self.assertEqual(c, 13, o)
        try:
            import pty
        except ImportError:
            self.skipTest("no pty here")
        m, sl = pty.openpty()
        try:
            c, o = self.lpmail_cli(["pick", "--path", tax, "--after-prompt"], stdin=sl)
        finally:
            os.close(sl)
            os.close(m)
        self.assertEqual(c, 0, o)
        self.assertTrue(o["pick"].startswith("pick_"))
        # the pick is shared: the CLI draft, the server's agent and the agent's mail_picks tool all see it
        c, d = self.lpmail_cli(self.draft_args(tax) + ["--agent"])
        self.assertEqual(c, 0, d)
        st, out = self.agent([{"name": "lease.pdf", "pick": o["pick"]}])
        self.assertEqual(st, 200, out)
        self.assertTrue(out["result"]["preview"]["attachment_files"][0]["from"].endswith("lease.pdf"), out)
        c, lst = self.lpmail_cli(["picks"])
        self.assertIn(o["pick"], [x["pick"] for x in lst["picks"]])
        with open(os.path.join(self.state, "agent.token")) as f:
            tok = f.read().strip()
        st, _, b = call(self.port, "POST", "/api/agent/call", {"Authorization": "Bearer " + tok, "X-LP": "1", "Content-Type": "application/json"},
                        json.dumps({"tool": "mail_picks", "args": {}}).encode())
        self.assertEqual(st, 200, b)
        self.assertIn(o["pick"], b.decode())
        # the agent still cannot read picks.json itself (it sits in the CLI's workspace folder)
        c, d = self.lpmail_cli(self.draft_args(os.path.join(self.mhome, "picks.json")) + ["--agent"])
        self.assertEqual(c, 13, d)


if __name__ == "__main__":
    unittest.main()
