"""lpc mail (M16): the vault bridge, the CLI send rules, and an end-to-end run against a real test mail server.

The e2e class needs a local test IMAP/SMTP server with two mailboxes and the lpmail binary:
  LPMAIL_BIN=/path/to/lpmail
  LPMAIL_E2E_IMAP=127.0.0.1:3143  LPMAIL_E2E_SMTP=127.0.0.1:3025   (plain, loopback: e.g. GreenMail standalone with
  -Dgreenmail.users=alice:alicepw@test.lp,bob:bobpw@test.lp -Dgreenmail.users.login=email)
It never talks to a real mail provider and never mails a real person.
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.lpc import cmd_mail, mailvault, out, spec  # noqa: E402


class FakeVault:
    def __init__(self):
        self.d, self.m = {}, {}

    def get(self, n):
        return self.d.get(n)

    def put(self, n, v, meta):
        self.d[n], self.m[n] = v, meta

    def meta(self):
        return self.m

    def delete(self, n):
        return self.d.pop(n, None) is not None


class TestVaultBridge(unittest.TestCase):
    def test_only_mail_names(self):
        v = FakeVault()
        v.d["OPENAI_API_KEY"] = "sk-secret"
        r = mailvault.handle({"op": "get", "name": "OPENAI_API_KEY"}, v)
        self.assertFalse(r["ok"])
        self.assertNotIn("sk-secret", json.dumps(r))

    def test_put_get_delete_and_meta_has_no_value(self):
        v = FakeVault()
        self.assertTrue(mailvault.handle({"op": "put", "name": "mail:a@b.c", "value": "pw1", "hosts": ["imap.b.c"]}, v)["ok"])
        self.assertEqual(mailvault.handle({"op": "get", "name": "mail:a@b.c"}, v)["value"], "pw1")
        self.assertNotIn("pw1", json.dumps(v.m))
        self.assertEqual(v.m["mail:a@b.c"]["provider"], "mail")
        self.assertTrue(mailvault.handle({"op": "delete", "name": "mail:a@b.c"}, v)["existed"])
        self.assertIsNone(mailvault.handle({"op": "get", "name": "mail:a@b.c"}, v)["value"])
        self.assertFalse(mailvault.handle({"op": "put", "name": "mail:a@b.c", "value": ""}, v)["ok"])

    def test_real_vault_through_the_pipe(self):
        tmp = tempfile.mkdtemp(prefix="lpmail-vault-")
        self.addCleanup(shutil.rmtree, tmp, True)
        env = dict(os.environ, LP_HOME=tmp, LP_MASTER_BACKEND="file", PYTHONPATH=ROOT)

        def call(req):
            r = subprocess.run([sys.executable, "-m", "lp.lpc.mailvault"], input=json.dumps(req).encode(), env=env,
                               capture_output=True, timeout=60)
            return json.loads(r.stdout)
        self.assertTrue(call({"op": "put", "name": "mail:x@y.lp", "value": "app-pass-XYZ"})["ok"])
        self.assertEqual(call({"op": "get", "name": "mail:x@y.lp"})["value"], "app-pass-XYZ")
        for root, _, files in os.walk(tmp):
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    self.assertNotIn(b"app-pass-XYZ", fh.read(), "the secret is only stored encrypted (%s)" % f)


class TestCli(unittest.TestCase):
    def _lpc(self, args, env=None, stdin=b""):
        e = dict(os.environ, PYTHONPATH=ROOT, LP_HOME=tempfile.mkdtemp(prefix="lpmail-cli-"), LPC_API_OFF="1")
        e.pop("LPC_YES", None)
        e.update(env or {})
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + args, input=stdin, env=e, capture_output=True, timeout=60, cwd=ROOT)
        shutil.rmtree(e["LP_HOME"], True)
        return r.returncode, r.stdout.decode(), r.stderr.decode()

    def test_registered_with_spec(self):
        from lp.lpc import main
        self.assertIn("mail", main.COMMANDS)
        self.assertEqual(spec.get("mail")["summary"], cmd_mail.SPEC["summary"])

    def test_send_without_terminal_needs_confirm(self):
        rc, o, e = self._lpc(["mail", "send", "--to", "a@b.c", "--subject", "x", "--text", "y", "--json"])
        self.assertEqual(rc, out.CODE["needs_confirm"], e)
        d = json.loads(o)
        self.assertEqual(d["error"]["code"], "needs_confirm")
        self.assertIn("--dry-run", d["error"]["hint"])

    def test_usage_errors(self):
        rc, o, _ = self._lpc(["mail", "read", "abc", "--json"])
        self.assertEqual(rc, 2)
        rc, o, _ = self._lpc(["mail", "bogus", "--json"])
        self.assertEqual(rc, 2)
        rc, o, _ = self._lpc(["mail", "send", "--reply-to", "x", "--json"])
        self.assertEqual(rc, 2)

    def test_missing_binary_is_missing_dependency(self):
        rc, o, _ = self._lpc(["mail", "ls", "--json"], env={"LPMAIL_BIN": "/nonexistent/lpmail"})
        self.assertEqual(rc, out.CODE["missing_dependency"])

    def test_fields(self):
        argv = ["--to", "a@b.c", "--attach", "f.txt", "--reply-to", "7", "--reply-all", "--subject", "s"]
        args = cmd_mail._fields(argv)
        self.assertEqual(argv, [])
        self.assertIn("--reply-to-uid", args)
        self.assertIn(os.path.abspath("f.txt"), args)
        self.assertIn("--reply-all", args)


E2E = os.environ.get("LPMAIL_E2E_IMAP") and os.environ.get("LPMAIL_E2E_SMTP") and os.environ.get("LPMAIL_BIN")


@unittest.skipUnless(E2E, "needs LPMAIL_BIN, LPMAIL_E2E_IMAP, LPMAIL_E2E_SMTP (a local test mail server)")
class TestMailE2E(unittest.TestCase):
    """alice and bob on the test server: connect, list, read, search, send with an attachment, reply, and the agent's
    draft that sends only after the page's confirm."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpmail-e2e-")
        cls.env = dict(os.environ, PYTHONPATH=ROOT, LP_HOME=os.path.join(cls.tmp, "home"), LP_MASTER_BACKEND="file",
                       LPC_API_OFF="1", LPC_NO_BROWSER="1", LPC_BIN_DIR=os.path.dirname(os.environ["LPMAIL_BIN"]))
        for k in ("LPC_YES", "LPC_JSON", "LPMAIL_HOME", "LPMAIL_VAULT", "LPMAIL_VAULT_CMD"):
            cls.env.pop(k, None)
        cls.tag = uuid.uuid4().hex[:10]
        cls.imap, cls.smtp = os.environ["LPMAIL_E2E_IMAP"], os.environ["LPMAIL_E2E_SMTP"]
        # M19: scripts attach files with a standing approvals token (otherwise a person must `lpc approve` each one)
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from approvals_help import mail_token
        cls.env["LPC_APPROVAL_TOKEN"] = mail_token(cls.env["LP_HOME"], cls.tmp)

    @classmethod
    def tearDownClass(cls):
        cls.lpc(["stop", "--all"])
        shutil.rmtree(cls.tmp, True)

    @classmethod
    def lpc(cls, args, stdin=b"", ok=True):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + args + ["--json"], input=stdin, env=cls.env,
                           capture_output=True, timeout=120, cwd=ROOT)
        d = json.loads(r.stdout.decode().strip().splitlines()[-1])
        d["_rc"] = r.returncode
        if ok and r.returncode != 0:
            raise AssertionError("lpc %s -> %d %s %s" % (" ".join(args), r.returncode, d, r.stderr.decode()[-400:]))
        return d

    def add(self, who):
        return self.lpc(["mail", "add", "--email", "%s@test.lp" % who, "--password-stdin", "--name", who.capitalize(),
                         "--imap", self.imap + ":none", "--smtp", self.smtp + ":none"], stdin=("%spw\n" % who).encode())

    def wait_for(self, acct, needle, folder="INBOX", limit=30):
        t0 = time.time()
        while time.time() - t0 < limit:
            d = self.lpc(["mail", "search", needle, "--account", acct, "--folder", folder])
            if d["items"]:
                return d["items"][0]
            time.sleep(0.5)
        self.fail("no message with %r reached %s" % (needle, acct))

    def test_flow(self):
        # connect: a wrong password is refused and nothing is saved
        bad = self.lpc(["mail", "add", "--email", "alice@test.lp", "--password-stdin", "--imap", self.imap + ":none",
                        "--smtp", self.smtp + ":none"], stdin=b"wrong\n", ok=False)
        self.assertNotEqual(bad["_rc"], 0)
        self.assertNotIn("wrong", json.dumps(bad["error"]))
        self.assertEqual(self.lpc(["mail", "accounts"])["accounts"], [])
        self.add("alice")
        self.add("bob")
        accts = self.lpc(["mail", "accounts"])["accounts"]
        self.assertEqual(sorted(a["email"] for a in accts), ["alice@test.lp", "bob@test.lp"])
        self.assertNotIn("alicepw", json.dumps(accts))
        with open(os.path.join(self.env["LP_HOME"], "mail", "accounts.json")) as f:
            self.assertNotIn("alicepw", f.read())
        folders = self.lpc(["mail", "folders", "--account", "alice@test.lp"])["folders"]
        self.assertEqual(folders[0]["name"], "INBOX")

        # send with an attachment: --yes alone is refused; dry run, then --yes
        att = os.path.join(self.tmp, "report-%s.bin" % self.tag)
        payload = os.urandom(70000) + b"end"
        with open(att, "wb") as f:
            f.write(payload)
        msg = ["mail", "send", "--account", "alice@test.lp", "--to", "Bob <bob@test.lp>", "--subject", "Plan %s" % self.tag,
               "--text", "Hi Bob, the plan %s is attached." % self.tag, "--attach", att]
        no = self.lpc(msg + ["--yes"], ok=False)
        self.assertEqual(no["_rc"], out.CODE["needs_confirm"], no)
        dry = self.lpc(msg + ["--dry-run"])
        self.assertFalse(dry["sent"])
        self.assertEqual(dry["preview"]["recipients"], ["bob@test.lp"])
        sent = self.lpc(msg + ["--yes"])
        self.assertTrue(sent["sent"])
        again = self.lpc(msg + ["--yes"], ok=False)
        self.assertEqual(again["_rc"], out.CODE["needs_confirm"], "a dry run is good for one send")

        # list (paging), search, read, attachment round trip
        row = self.wait_for("bob@test.lp", self.tag)
        t0 = time.perf_counter()
        page = self.lpc(["mail", "ls", "--account", "bob@test.lp", "--size", "5"])
        self.ls_ms = (time.perf_counter() - t0) * 1000
        self.assertTrue(any(m["uid"] == row["uid"] for m in page["items"]))
        self.assertLessEqual(len(page["items"]), 5)
        self.assertTrue(row["att"])
        m = self.lpc(["mail", "read", str(row["uid"]), "--account", "bob@test.lp"])
        self.assertEqual(m["from"]["email"], "alice@test.lp")
        self.assertIn("the plan %s" % self.tag, m["text"])
        self.assertEqual(m["attachments"][0]["name"], os.path.basename(att))
        outp = os.path.join(self.tmp, "got.bin")
        self.lpc(["mail", "save", str(row["uid"]), "0", "--account", "bob@test.lp", "--out", outp])
        with open(outp, "rb") as f:
            self.assertEqual(f.read(), payload, "attachment round-trips byte for byte")
        local = self.lpc(["mail", "search", "Plan " + self.tag, "--local", "--account", "bob@test.lp"])
        self.assertTrue(local["items"], "the local cache finds it too")

        # bob replies; alice gets it as a reply (In-Reply-To = the original Message-ID)
        rep = ["mail", "send", "--account", "bob@test.lp", "--reply-to", str(row["uid"]), "--text", "Looks good %s" % self.tag]
        self.lpc(rep + ["--dry-run"])
        self.lpc(rep + ["--yes"])
        r = self.wait_for("alice@test.lp", "Looks good %s" % self.tag)
        rm = self.lpc(["mail", "read", str(r["uid"]), "--account", "alice@test.lp"])
        self.assertEqual(rm["subject"], "Re: Plan %s" % self.tag)
        self.assertEqual(rm["in_reply_to"].strip("<>"), m["message_id"].strip("<>"))
        self.assertIn("> Hi Bob", rm["text"])

        # the page: started by lpc mail, signed in with the one-time link
        page = self.lpc(["mail", "--no-open"])
        base = "http://127.0.0.1:%d" % page["port"]
        token = page["url"].split("#token=")[1]
        st, h, _ = self.http(base + "/api/state")
        self.assertEqual(st, 401, "the API needs the pair cookie")
        st, h, _ = self.http(base + "/api/pair", {"token": token}, xlp=False)
        self.assertEqual(st, 200)
        cookie = h["Set-Cookie"].split(";")[0]
        st, _, _ = self.http(base + "/api/pair", {"token": token}, xlp=False)
        self.assertEqual(st, 401, "a pair link works once")
        st, _, body = self.http(base + "/api/state", cookie=cookie)
        self.assertEqual(st, 200)
        self.assertEqual(len(body["accounts"]), 2)
        st, _, _ = self.http(base + "/api/state", cookie=cookie, host="evil.example:%d" % page["port"])
        self.assertEqual(st, 403, "DNS rebinding: wrong Host refused")
        bob = [a for a in body["accounts"] if a["email"] == "bob@test.lp"][0]["id"]
        st, h, html = self.http(base + "/api/body?acct=%s&folder=INBOX&uid=%d" % (bob, row["uid"]), cookie=cookie, raw=True)
        self.assertEqual(st, 200)
        self.assertIn("sandbox", h["Content-Security-Policy"])
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        st, h, _ = self.http(base + "/api/att?acct=%s&folder=INBOX&uid=%d&n=0" % (bob, row["uid"]), cookie=cookie, raw=True)
        self.assertEqual(h["Content-Type"], "application/octet-stream")
        self.assertTrue(h["Content-Disposition"].startswith("attachment"))
        st, _, lst = self.http(base + "/api/list?acct=%s&folder=INBOX&page=0&size=3" % bob, cookie=cookie)
        self.assertEqual(st, 200)
        self.assertLessEqual(len(lst["items"]), 3)

        # the agent: drafts, cannot send; the page's confirm sends
        state = self.mail_state_dir()
        with open(os.path.join(state, "agent.token")) as f:
            agent = f.read().strip()
        st, _, tools = self.http(base + "/api/agent/tools", bearer=agent)
        self.assertNotIn("mail_send", [t["name"] for t in tools["tools"]])
        st, _, d = self.http(base + "/api/agent/call", {"tool": "mail_draft", "args": {"account": "alice@test.lp", "to": "bob@test.lp",
                             "subject": "Agent note %s" % self.tag, "text": "drafted by the agent %s" % self.tag}}, bearer=agent)
        self.assertEqual(st, 200, d)
        did = d["result"]["draft_id"]
        self.assertFalse(d["result"]["sent"])
        st, _, e = self.http(base + "/api/agent/call", {"tool": "mail_send", "args": {"draft_id": did}}, bearer=agent)
        self.assertEqual(st, 400)
        for path, body2 in (("/api/send/confirm", {"id": did, "nonce": "x"}), ("/api/drafts/prepare", {"id": did})):
            st, _, _ = self.http(base + path, body2, bearer=agent)
            self.assertEqual(st, 401, "the agent token cannot reach %s" % path)
        self.http(base + "/api/agent/call", {"tool": "mail_request_send", "args": {"draft_id": did}}, bearer=agent)
        time.sleep(1.5)
        self.assertEqual(self.lpc(["mail", "search", "Agent note " + self.tag, "--account", "bob@test.lp"])["items"], [],
                         "nothing sent before the person confirms")
        st, _, drafts = self.http(base + "/api/drafts", cookie=cookie)
        card = [x for x in drafts["drafts"] if x["id"] == did][0]
        self.assertEqual((card["source"], card["send_requested"]), ("agent", True))
        st, _, c = self.http(base + "/api/drafts/prepare", {"id": did}, cookie=cookie)
        st, _, bad = self.http(base + "/api/send/confirm", {"id": did, "nonce": "wrong"}, cookie=cookie)
        self.assertEqual(st, 400)
        st, _, c = self.http(base + "/api/drafts/prepare", {"id": did}, cookie=cookie)
        self.assertEqual(c["preview"]["to"], "bob@test.lp")
        st, _, done = self.http(base + "/api/send/confirm", {"id": did, "nonce": c["nonce"]}, cookie=cookie)
        self.assertEqual(st, 200, done)
        self.wait_for("bob@test.lp", "Agent note " + self.tag)
        sys.stderr.write("\n[lpmail e2e] ls of 5 rows via lpc: %d ms\n" % self.ls_ms)

    def mail_state_dir(self):
        run = os.path.join(self.env["LP_HOME"], "run")
        for n in os.listdir(run):
            if n.endswith(".json"):
                with open(os.path.join(run, n)) as f:
                    e = json.load(f)
                if e.get("kind") == "mail":
                    return e["state"]
        self.fail("no mail server in the registry")

    def http(self, url, body=None, cookie=None, bearer=None, xlp=True, host=None, raw=False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
        if data is not None:
            req.add_header("Content-Type", "application/json")
            if xlp:
                req.add_header("X-LP", "1")
        if cookie:
            req.add_header("Cookie", cookie)
        if bearer:
            req.add_header("Authorization", "Bearer " + bearer)
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                b = r.read()
                return r.status, r.headers, (b if raw else json.loads(b or b"{}"))
        except urllib.error.HTTPError as e:
            b = e.read()
            try:
                return e.code, e.headers, (b if raw else json.loads(b or b"{}"))
            except ValueError:
                return e.code, e.headers, b


if __name__ == "__main__":
    unittest.main()
