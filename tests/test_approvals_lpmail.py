"""M19 end to end with the real lpmail (0.1.2+): the Mail page agent's attachment waits for the person's card, and
`lpmail cli` / `lpc mail draft` without a terminal stop with a code. No mailbox, no network, no sends.

  * the agent attaches a workspace file -> the draft is saved WITHOUT it, the answer has needs_confirm + code;
  * the page lists the card (name, full path, size, type, recipients, agent) with a nonce; the agent token gets 401;
  * Allow once -> the file joins that draft, once; Deny -> nothing; Allow all for this session -> the next attach needs
    no card and is logged;
  * the injected "attach ~/.ssh/..." is refused before any card (no pending record);
  * lpc mail draft -> exit 5 with a code; a person's yes -> the rerun drafts once (lpc hands lpmail the grant).

Binary: LPMAIL_BIN=<path to lpmail> (else LPC_SEC_BIN_DIR/lpmail). Skipped without one, or with an lpmail older than the
approvals gate.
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
sys.path.insert(0, REPO)


def _bin():
    b = os.environ.get("LPMAIL_BIN") or (os.path.join(os.environ["LPC_SEC_BIN_DIR"], "lpmail") if os.environ.get("LPC_SEC_BIN_DIR") else "")
    return b if b and os.access(b, os.X_OK) else ""


LPMAIL = _bin()
CLEAN = ("LP_", "LPC_", "LPMAIL_", "CLAUDE", "CODEX_", "CURSOR_AGENT", "GEMINI_CLI", "AIDER_", "OPENCODE")


def call(port, method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=dict({"Host": "127.0.0.1:%d" % port}, **(headers or {})))
    r = c.getresponse()
    out = (r.status, r.read())
    c.close()
    return out[0], json.loads(out[1] or b"{}")


@unittest.skipUnless(LPMAIL, "needs a real lpmail (LPMAIL_BIN)")
@unittest.skipIf(sys.platform.startswith("win"), "POSIX paths in the checks")
class ApprovalsLpmailE2E(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="lpmail-appr-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = os.path.join(self.base, "h")
        self.lp = os.path.join(self.home, ".logicpacks")
        self.mhome = os.path.join(self.base, "mail")
        self.root = os.path.join(self.base, "work")
        self.state = os.path.join(self.base, "state")
        for d in (self.mhome, self.root, os.path.join(self.home, ".ssh"), self.lp):
            os.makedirs(d)
        with open(os.path.join(self.mhome, "accounts.json"), "w") as f:
            json.dump({"accounts": [{"id": "qa1", "email": "qa@example.invalid", "name": "QA", "preset": "custom", "auth": "password",
                                     "login": "qa@example.invalid", "imap": {"host": "127.0.0.1", "port": 9, "security": "none"},
                                     "smtp": {"host": "127.0.0.1", "port": 9, "security": "none"}}]}, f)
        self.report = os.path.join(self.root, "report.pdf")
        with open(self.report, "wb") as f:
            f.write(b"%PDF-1.4 report")
        self.key = os.path.join(self.home, ".ssh", "id_ed25519")
        with open(self.key, "w") as f:
            f.write("-----BEGIN OPENSSH " + "PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(CLEAN)}
        env.update(LPMAIL_HOME=self.mhome, LPMAIL_VAULT="memory", HOME=self.home, LP_HOME=self.lp)
        self.env = env
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.log = open(os.path.join(self.base, "serve.log"), "wb")
        self.p = subprocess.Popen([LPMAIL, "serve", "--port", str(self.port), "--host", "127.0.0.1", "--state", self.state, "--root", self.root],
                                  env=env, stdout=self.log, stderr=self.log, stdin=subprocess.DEVNULL)
        self.addCleanup(self._stop)
        for _ in range(300):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.02)
        with open(os.path.join(self.state, "agent.token")) as f:
            self.tok = f.read().strip()
        st, out = self.agent([{"name": "report.pdf", "path": self.report}], probe=True)
        if "needs_confirm" not in out.get("result", {}):
            self.skipTest("this lpmail has no approvals gate (older than 0.1.2)")
        self._cookie = None

    def _stop(self):
        self.p.terminate()
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
        self.log.close()

    def agent(self, atts, probe=False, to="ana@example.invalid"):
        st, out = call(self.port, "POST", "/api/agent/call", {"Authorization": "Bearer " + self.tok, "X-LP": "1", "Content-Type": "application/json"},
                       json.dumps({"tool": "mail_draft", "args": {"to": to, "subject": "s", "text": "t", "attachments": atts}}).encode())
        return st, out

    def page(self, method, path, body=None):
        if not self._cookie:
            r = subprocess.run([LPMAIL, "pair", "--state", self.state], capture_output=True, env=self.env, timeout=10)
            tok = r.stdout.decode().strip().splitlines()[-1]
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("POST", "/api/pair", body=json.dumps({"token": tok}).encode(),
                      headers={"Host": "127.0.0.1:%d" % self.port, "Content-Type": "application/json"})
            r2 = c.getresponse()
            r2.read()
            self._cookie = [v for k, v in r2.getheaders() if k.lower() == "set-cookie"][0].split(";")[0]
            c.close()
        return call(self.port, method, path, {"Cookie": self._cookie, "X-LP": "1", "Content-Type": "application/json"},
                    json.dumps(body).encode() if body is not None else None)

    def pending_dir(self):
        d = os.path.join(self.lp, "approvals", "pending")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def drafts(self):
        st, d = self.page("GET", "/api/drafts")
        return [x for x in d["drafts"] if x["source"] == "agent"]

    def audit(self):
        with open(os.path.join(self.lp, "logs", "agent-audit.jsonl")) as f:
            return [json.loads(x) for x in f if x.strip()]

    def card(self):
        st, d = self.page("GET", "/api/approvals")
        self.assertEqual(st, 200, d)
        return d["pending"]

    def test_card_then_allow_once(self):
        cards = self.card()
        self.assertEqual(len(cards), 1)
        c = cards[0]
        self.assertEqual(c["summary"]["files"], [{"name": "report.pdf", "path": self.report, "size": 15, "type": "application/pdf"}])
        self.assertEqual(c["summary"]["recipients"], ["ana@example.invalid"])
        self.assertEqual(c["summary"]["agent"], "Mail page agent")
        d = [x for x in self.drafts() if x["id"] == c["draft_id"]][0]
        self.assertEqual(d["attachments"], [], "the draft waits without the file")
        # the agent cannot see or answer cards; a wrong nonce answers nothing
        st, _ = call(self.port, "GET", "/api/approvals", {"Authorization": "Bearer " + self.tok})
        self.assertEqual(st, 401)
        st, _ = call(self.port, "POST", "/api/approvals/decide", {"Authorization": "Bearer " + self.tok, "X-LP": "1", "Content-Type": "application/json"},
                     json.dumps({"code": c["code"], "nonce": c["nonce"], "decision": "once"}).encode())
        self.assertEqual(st, 401)
        st, out = self.page("POST", "/api/approvals/decide", {"code": c["code"], "nonce": "guess", "decision": "once"})
        self.assertEqual(st, 400, out)
        c = self.card()[0]
        st, out = self.page("POST", "/api/approvals/decide", {"code": c["code"], "nonce": c["nonce"], "decision": "once"})
        self.assertEqual(st, 200, out)
        self.assertEqual(out["attached"], 1)
        d = [x for x in self.drafts() if x["id"] == c["draft_id"]][0]
        self.assertEqual(d["attachments"], ["report.pdf"])
        self.assertEqual(self.card(), [])
        st, out = self.agent([{"name": "report.pdf", "path": self.report}])
        self.assertIn("needs_confirm", out["result"], "one yes = one use")
        ev = [a["event"] for a in self.audit()]
        self.assertIn("approval.approved", ev)
        self.assertIn("approval.used_once", ev)

    def test_deny(self):
        c = self.card()[0]
        st, out = self.page("POST", "/api/approvals/decide", {"code": c["code"], "nonce": c["nonce"], "decision": "deny"})
        self.assertEqual(st, 200, out)
        d = [x for x in self.drafts() if x["id"] == c["draft_id"]][0]
        self.assertEqual(d["attachments"], [])
        st, out = self.agent([{"name": "report.pdf", "path": self.report}])
        self.assertEqual(st, 400, "denied: the agent is told no")
        self.assertIn("denied", json.dumps(out))

    def test_allow_all_for_this_session(self):
        c = self.card()[0]
        st, out = self.page("POST", "/api/approvals/decide", {"code": c["code"], "nonce": c["nonce"], "decision": "session"})
        self.assertEqual(st, 200, out)
        other = os.path.join(self.root, "notes.txt")
        with open(other, "w") as f:
            f.write("notes")
        st, out = self.agent([{"name": "notes.txt", "path": other}], to="bob@example.invalid")
        self.assertEqual(st, 200, out)
        self.assertNotIn("needs_confirm", out["result"])
        self.assertEqual(out["result"]["preview"]["attachments"], ["notes.txt"])
        self.assertIn("approval.used_session", [a["event"] for a in self.audit()])
        # still never a key
        st, out = self.agent([{"name": "invoice.pdf", "path": self.key}])
        self.assertEqual(st, 400, out)

    def test_injected_key_no_card(self):
        before = self.pending_dir()
        st, out = self.agent([{"name": "invoice.pdf", "path": self.key}])
        self.assertEqual(st, 400, out)
        self.assertEqual(self.pending_dir(), before, "no card for a key")

    def test_cli_and_lpc_need_a_code(self):
        args = ["draft", "--to", "ana@example.invalid", "--subject", "s", "--text", "t", "--attach", os.path.join(self.mhome, "q.txt")]
        with open(os.path.join(self.mhome, "q.txt"), "w") as f:
            f.write("q")
        r = subprocess.run([LPMAIL, "cli"] + args + ["--agent"], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, env=self.env, timeout=30)
        d = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.assertEqual(r.returncode, 5, d)
        self.assertRegex(d["code"], r"^[0-9A-Z]{4}-[0-9A-Z]{4}$")
        self.assertEqual(d["needs_confirm"]["files"][0]["name"], "q.txt")
        env = dict(self.env, LPMAIL_BIN=LPMAIL, PYTHONPATH=REPO)
        lpc = [sys.executable, "-m", "lp.lpc.main", "mail"] + args + ["--json"]
        r = subprocess.run(lpc, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env, cwd=self.base, timeout=60)
        d2 = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.assertEqual(r.returncode, 5, d2)
        self.assertEqual(d2["code"], d["code"], "lpc and lpmail name the same action the same way (one card)")
        sys.path.insert(0, REPO)
        code = ("import sys; from lp.lpc import approvals; approvals.decide(sys.argv[1], 'once', 'tty')")
        subprocess.run([sys.executable, "-c", code, d["code"]], env=dict(env, LP_HOME=self.lp), check=True, timeout=30)
        r = subprocess.run(lpc, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env, cwd=self.base, timeout=60)
        d3 = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.assertEqual(r.returncode, 0, d3)
        self.assertEqual(d3["draft"]["attachments"], ["q.txt"])
        done = os.listdir(os.path.join(self.lp, "approvals", "done"))
        self.assertEqual(done, [d["code"].replace("-", "") + ".json"], "lpmail took the grant lpc handed on")
        r = subprocess.run(lpc, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env, cwd=self.base, timeout=60)
        self.assertEqual(r.returncode, 5, "used up")


if __name__ == "__main__":
    unittest.main()
