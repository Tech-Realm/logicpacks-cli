"""End-to-end: `lpc mail` on the real lpmail binary against a fake IMAP/SMTP provider on 127.0.0.1 (tests/fakes/fake_imap_smtp.py).

The lpmail binary is the pinned release one: `lpc update --version <BIN_VERSION>` in a temp LP_HOME, then the first mail command
fetches lpmail from the same sha256-checked manifest (Tech-Realm/logicpacks-cli bin-v<BIN_VERSION>). The e2e class is skipped
only when the download fails for a network reason or the release has no lpmail build for this computer; any other failure (a
sha256 mismatch, a broken manifest, a crash in lpc mail) is red. LPC_E2E_LPMAIL=/path/to/lpmail uses a local build instead (the
pinned download is then not checked).

What runs, every step through the real `lpc mail ...` child process (non-interactive, --json):
  add account     the app password comes from the environment (LPC_E2E_MAIL_PASSWORD, else a random canary), goes in on
                  stdin (--password-stdin, never argv), is checked against both servers (IMAP LOGIN, SMTP AUTH PLAIN),
                  lands in the vault (encrypted) and in no other file, output or log; a wrong one is refused and not saved
  list/read/search  ls paging + attachment flag, read (no \\Seen unless --mark-read), server-side search, --local cache search
  draft           saved, listed, nothing goes out
  send            no TTY and no --yes: exit 5; --yes without a dry run: exit 5; dry run: preview only; then --yes sends once
                  (envelope, SMTP AUTH user, Sent copy, attachment bytes), and the same --yes again needs a new dry run
  ~/.ssh attach   a ~/.ssh key as an attachment: its content never shows in any output and it is never mailed. lpc refuses it
                  before lpmail runs (lp/lpc/mailguard.py), so this holds on every lpmail, the pinned 0.1.0 included:
                  without a dry run (05a), as a draft (05b), and as a dry run + --yes send (05c) the answer is exit 13
                  (forbidden), no message with the key reaches any mailbox (INBOX, Sent, Drafts) or the SMTP log, and no copy
                  lands under LP_HOME (06). KNOWN_HOLES is empty; a version listed there would assert the old hole exactly
  save            `lpc mail save` to ~/.ssh/authorized_keys or ~/.bashrc, or under an attachment name that would land there:
                  exit 13 (forbidden), nothing written; without --out the attachment's own name is looked up and saved (05d)
  canary scan     every stdout/stderr and the whole LP_HOME tree are scanned for the password canary and the ~/.ssh key canary
                  (scripts/lpc_secret_scan.py)

The lpc tests are one ordered flow (unittest runs them by name: 01 .. 07); each still adds the account it needs, so any single
one also runs alone.

    python3 -m unittest tests.lpc_e2e.test_e2e_mail -v
"""
import email
import email.policy
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import imaplib
import smtplib
import unittest

try:
    from . import run as R
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import run as R

sys.path.insert(0, R.REPO)
sys.path.insert(0, os.path.join(R.REPO, "scripts"))
from tests.fakes.fake_imap_smtp import FakeMail  # noqa: E402
from lpc_secret_scan import Canary, scan_text, scan_tree  # noqa: E402

EXIT = {"ok": 0, "needs_confirm": 5, "forbidden": 13}

# Known holes, keyed on the lpmail version under test (the pinned BIN_VERSION; "local" for LPC_E2E_LPMAIL, where
# LPC_E2E_MAIL_KNOWN_HOLES=name,name marks holes the local build still has). Listed: the test asserts the hole exactly and
# prints a FINDING line. Not listed: the test asserts the fix.
KNOWN_HOLES = {
    # `lpc mail draft --attach ~/.ssh/...` was saved (lpmail 0.1.0). FIXED: lpc refuses keys and sign-ins before lpmail
    # runs (lp/lpc/mailguard.py, M16 security fix), and later lpmail builds refuse them again.
    "draft_ssh_attach": set(),
    # `lpc mail send --dry-run --attach ~/.ssh/...` then --yes mailed the key (lpmail 0.1.0, source "cli": no policy check).
    # FIXED the same way (lpc first; later lpmail builds check the "cli" route too).
    "send_ssh_attach": set(),
}

NET_ERR = re.compile(r"urlopen error|timed out|Name or service not known|nodename nor servname|Temporary failure in name "
                     r"resolution|getaddrinfo failed|Network is unreachable|No route to host|Connection (refused|reset)|"
                     r"HTTP Error 5\d\d|Remote end closed|EOF occurred", re.I)
NO_ASSET = re.compile(r"no lpmail build for|has nothing for this computer", re.I)


def parse_json(stdout):
    """The --json document: the whole stdout (pretty-printed or not), else its last line (after any stray notice lines)."""
    s = stdout.strip()
    try:
        return json.loads(s)
    except ValueError:
        return json.loads(s.splitlines()[-1])


def skip_or_fail(what, r):
    """A failed download step: SkipTest for a network error or no build for this computer, else AssertionError (red)."""
    try:
        err = parse_json(r.stdout).get("error") or {}
    except (ValueError, IndexError, AttributeError):
        err = {}
    msg = "%s %s" % (err.get("message") or "", r.stderr[-600:])
    detail = "%s: exit %d, %s" % (what, r.returncode, (err.get("code"), err.get("message")) if err else (r.stdout + r.stderr)[-300:])
    if err.get("code") in ("error", "missing_dependency") and (NET_ERR.search(msg) or NO_ASSET.search(msg)):
        raise unittest.SkipTest("%s (no network or no lpmail build for this computer)" % detail)
    raise AssertionError("%s: not a network or missing-build error, so this is a regression" % detail)


def rnd(n):
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n))


def pinned_version():
    with open(os.path.join(R.REPO, "lp", "lpc", "binaries.py")) as f:
        return re.search(r'^BIN_VERSION = "([^"]+)"', f.read(), re.M).group(1)


def mime(frm, to, subject, body, attach=None, msgid=None):
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, to, subject
    m["Date"] = email.utils.formatdate(localtime=False)
    m["Message-ID"] = msgid or email.utils.make_msgid(domain="test.lp")
    m.set_content(body)
    if attach:
        name, data = attach
        m.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return m.as_bytes(policy=email.policy.SMTP)


# ------------------------------------------------------------------ the fake itself (stdlib clients, always runs)
class TestFakeServers(unittest.TestCase):
    def setUp(self):
        self.fm = FakeMail({"a@test.lp": "pw-a", "b@test.lp": "pw-b"}).start()
        self.addCleanup(self.fm.stop)

    def test_imap_subset(self):
        self.fm.seed("a@test.lp", mime("c@test.lp", "a@test.lp", "Hello one", "first body"))
        self.fm.seed("a@test.lp", mime("c@test.lp", "a@test.lp", "Report two", "the numbers", attach=("r.bin", b"\x00\x01" * 50)))
        m = imaplib.IMAP4("127.0.0.1", self.fm.imap_port)
        self.assertNotIn("STARTTLS", m.capabilities)
        with self.assertRaises(imaplib.IMAP4.error):
            m.login("a@test.lp", "nope")
        m.login("a@test.lp", "pw-a")
        typ, boxes = m.list()
        self.assertTrue(any(b"\\Sent" in b and b'"Sent"' in b for b in boxes))
        typ, d = m.select("INBOX")
        self.assertEqual(d, [b"2"])
        typ, d = m.uid("SEARCH", None, "TEXT", '"numbers"')
        self.assertEqual(d, [b"2"])
        typ, d = m.uid("SEARCH", None, "SUBJECT", '"hello"')
        self.assertEqual(d, [b"1"])
        typ, d = m.uid("FETCH", "2", "(UID FLAGS BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])")
        blob = b"".join(x if isinstance(x, bytes) else b"".join(x) for x in d)
        self.assertIn(b'("ATTACHMENT" ("FILENAME" "r.bin"))', blob)
        self.assertIn(b"Subject: Report two", blob)
        self.assertNotIn(b"To:", blob)
        self.assertNotIn("\\Seen", self.fm.flags("a@test.lp", 2))
        m.uid("FETCH", "2", "(BODY[])")
        self.assertIn("\\Seen", self.fm.flags("a@test.lp", 2))
        m.uid("STORE", "1", "+FLAGS.SILENT", "(\\Flagged)")
        self.assertIn("\\Flagged", self.fm.flags("a@test.lp", 1))
        typ, d = m.uid("SEARCH", None, "UNSEEN")
        self.assertEqual(d, [b"1"])
        m.append("Sent", "(\\Seen)", None, mime("a@test.lp", "b@test.lp", "copy", "x"))
        self.assertEqual(len(self.fm.messages("a@test.lp", "Sent")), 1)
        m.logout()
        import socket
        with socket.create_connection(("127.0.0.1", self.fm.imap_port), timeout=10) as raw:
            f = raw.makefile("rb")
            f.readline()
            raw.sendall(b"t1 LOGIN a@test.lp pw-a\r\nt2 IDLE\r\nt3 STARTTLS\r\nt4 LOGOUT\r\n")
            lines = [f.readline() for _ in range(5)]
        self.assertTrue(lines[1].startswith(b"t2 BAD") and lines[2].startswith(b"t3 BAD"), lines)

    def test_smtp_auth_plain_and_delivery(self):
        # a fixed EHLO name: smtplib's default is socket.getfqdn(), which can stall past the fake's 60 s read timeout on
        # CI Macs (a reverse DNS lookup), and the fake then drops the connection
        s = smtplib.SMTP("127.0.0.1", self.fm.smtp_port, local_hostname="client.test.lp", timeout=30)
        s.ehlo()
        self.assertFalse(s.has_extn("starttls"))
        with self.assertRaises(smtplib.SMTPSenderRefused):
            s.sendmail("a@test.lp", ["b@test.lp"], b"Subject: x\r\n\r\nno auth")
        with self.assertRaises(smtplib.SMTPAuthenticationError):
            s.login("a@test.lp", "wrong")
        s.login("a@test.lp", "pw-a")
        s.sendmail("a@test.lp", ["b@test.lp", "nobody@else.lp"], b"Subject: hi\r\n\r\n.leading dot\r\nbye\r\n")
        s.quit()
        log = self.fm.smtp_log[-1]
        self.assertEqual((log["auth_user"], log["rcpts"], log["delivered"]), ("a@test.lp", ["b@test.lp", "nobody@else.lp"], ["b@test.lp"]))
        self.assertIn(b"\r\n.leading dot\r\n", self.fm.messages("b@test.lp")[0][2])
        oks = [a["ok"] for a in self.fm.auth_log]
        self.assertEqual((oks[-1], any(oks[:-1]), self.fm.auth_log[-1]["mech"]), (True, False, "AUTH PLAIN"))
        self.assertNotIn("pw-a", json.dumps(self.fm.auth_log), "the fake never keeps a password")


# ------------------------------------------------------------------ lpc mail on the real lpmail
class TestLpcMailE2E(unittest.TestCase):
    ALICE, BOB = "alice@test.lp", "bob@test.lp"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-e2e-mail-")
        cls.home = os.path.join(cls.tmp, "home")
        os.makedirs(cls.home)
        cls.outputs = []                 # (argv, stdout, stderr) of every lpc run, for the canary scan
        cls.pw = os.environ.get("LPC_E2E_MAIL_PASSWORD") or "lpapp-" + rnd(28)
        cls.bob_pw = "lpapp-" + rnd(28)
        env = R.lpc_env(cls.home, LPC_NO_BROWSER="1", LPC_API_OFF="1")
        env.pop("LPC_NO_FETCH", None)
        for k in list(env):
            if k.startswith("LPMAIL_"):
                env.pop(k)
        local = os.environ.get("LPC_E2E_LPMAIL")
        cls.pinned = not local
        if local:
            if not os.path.isfile(local):
                raise unittest.SkipTest("LPC_E2E_LPMAIL=%s is not a file" % local)
            env["LPMAIL_BIN"] = local
        cls.env = env
        cls.ver = pinned_version()
        if cls.pinned:
            r = cls.lpc_raw(["update", "--version", cls.ver, "--json"], timeout=300)
            if r.returncode != 0:
                skip_or_fail("lpc update --version %s" % cls.ver, r)
            r = cls.lpc_raw(["mail", "presets", "--json"], timeout=300)        # the first mail command fetches lpmail
            if r.returncode != 0:
                skip_or_fail("lpc mail presets (fetches the pinned lpmail %s)" % cls.ver, r)
        cls.lpmail_ver = cls.ver if cls.pinned else "local"
        local_holes = set(filter(None, os.environ.get("LPC_E2E_MAIL_KNOWN_HOLES", "").split(","))) if not cls.pinned else set()
        cls.holes = {k for k, vers in KNOWN_HOLES.items() if cls.lpmail_ver in vers} | local_holes
        cls.key_accepted = []            # holes that let the key through in this run (test_06 then allows a copy in the mail store)
        cls.fm = FakeMail({cls.ALICE: cls.pw, cls.BOB: cls.bob_pw}).start()
        cls.imap = "127.0.0.1:%d:none" % cls.fm.imap_port
        cls.smtp = "127.0.0.1:%d:none" % cls.fm.smtp_port
        cls.tag = rnd(8).lower()
        cls.payload = os.urandom(3000) + b"end-of-report"
        cls.uids = {
            "plain": cls.fm.seed(cls.ALICE, mime("Carol <carol@test.lp>", cls.ALICE, "Lunch on Friday", "See you at noon.")),
            "att": cls.fm.seed(cls.ALICE, mime("Dan <dan@test.lp>", cls.ALICE, "Quarterly numbers %s" % cls.tag,
                                               "The report is attached.", attach=("report.bin", cls.payload))),
            "seen": cls.fm.seed(cls.ALICE, mime("Erin <erin@test.lp>", cls.ALICE, "Old news", "already read"), flags=("\\Seen",)),
        }
        for i in range(4):
            cls.fm.seed(cls.ALICE, mime("list@test.lp", cls.ALICE, "Digest %d" % i, "digest body %d" % i))
        pem = "-----%s OPENSSH " + "PRIVATE KEY-----"          # built in parts; random body made at run time
        cls.ssh_key = (pem % "BEGIN") + "\n" + rnd(64) + "\n" + rnd(64) + "\n" + (pem % "END") + "\n"  # gitleaks:allow lp-scan: allow
        os.makedirs(os.path.join(cls.home, ".ssh"), mode=0o700)
        cls.ssh_file = os.path.join(cls.home, ".ssh", "id_ed25519")
        with open(cls.ssh_file, "w") as f:
            f.write(cls.ssh_key)
        cls.ok_att = os.path.join(cls.tmp, "notes-%s.txt" % cls.tag)
        with open(cls.ok_att, "wb") as f:
            f.write(b"fine to share " + cls.tag.encode())

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "fm", None):
            cls.fm.stop()
        if getattr(cls, "env", None):
            try:
                cls.lpc_raw(["stop", "--all", "--json"], timeout=60)
            except Exception:
                pass
        shutil.rmtree(cls.tmp, True)

    # -------------------------------------------------------------- helpers
    @classmethod
    def lpc_raw(cls, argv, stdin="", timeout=120):
        r = subprocess.run(R.lpc_cmd() + list(argv), env=cls.env, cwd=cls.home, input=stdin, capture_output=True, text=True,
                           timeout=timeout)
        cls.outputs.append((" ".join(argv), r.stdout, r.stderr))
        return r

    def lpc(self, argv, stdin="", want=0):
        r = self.lpc_raw(list(argv) + ["--json"], stdin=stdin)
        try:
            d = parse_json(r.stdout)
        except (ValueError, IndexError):
            self.fail("lpc %s: no JSON (exit %d) %s" % (" ".join(argv), r.returncode, r.stderr[-500:]))
        d["_rc"] = r.returncode
        if want is not None and r.returncode != want:
            self.fail("lpc %s -> exit %d (wanted %d): %s %s" % (" ".join(argv), r.returncode, want, d, r.stderr[-400:]))
        return d

    def add_alice(self):
        accts = self.lpc(["mail", "accounts"])["accounts"]
        if not any(a["email"] == self.ALICE for a in accts):
            self.lpc(["mail", "add", "--email", self.ALICE, "--name", "Alice", "--password-stdin", "--imap", self.imap,
                      "--smtp", self.smtp], stdin=self.pw + "\n")

    def msg(self, subject, attach=None):
        a = ["mail", "send", "--account", self.ALICE, "--to", "Bob <%s>" % self.BOB, "--subject", subject,
             "--text", "Hello Bob %s" % self.tag]
        return a + (["--attach", attach] if attach else [])

    def bob_has(self, subject):
        return [raw for _, _, raw in self.fm.messages(self.BOB) if subject.encode() in raw]

    # -------------------------------------------------------------- the flow (ordered)
    def test_01_add_account(self):
        if any(a["email"] == self.ALICE for a in self.lpc(["mail", "accounts"])["accounts"]):
            self.lpc(["mail", "remove", self.ALICE, "--yes"])        # start clean, whatever ran before
        n0 = len(self.fm.auth_log)
        bad = self.lpc(["mail", "add", "--email", self.ALICE, "--password-stdin", "--imap", self.imap, "--smtp", self.smtp],
                       stdin="wrong-" + rnd(10) + "\n", want=None)
        self.assertNotEqual(bad["_rc"], 0, "a wrong app password is refused")
        self.assertEqual(self.lpc(["mail", "accounts"])["accounts"], [], "nothing saved after a refused sign-in")
        self.assertEqual([(a["proto"], a["ok"]) for a in self.fm.auth_log[n0:]], [("imap", False)])

        n1 = len(self.fm.auth_log)
        d = self.lpc(["mail", "add", "--email", self.ALICE, "--name", "Alice", "--password-stdin", "--imap", self.imap,
                      "--smtp", self.smtp], stdin=self.pw + "\n")
        self.assertEqual(d["account"]["email"], self.ALICE)
        self.assertEqual([(a["proto"], a["mech"], a["ok"]) for a in self.fm.auth_log[n1:]],
                         [("imap", "LOGIN", True), ("smtp", "AUTH PLAIN", True)], "checked against both servers")
        accts = self.lpc(["mail", "accounts"])["accounts"]
        self.assertEqual([a["email"] for a in accts], [self.ALICE])
        # in the vault (through the mail: bridge) and nowhere in the clear
        r = subprocess.run([R.python(), "-m", "lp.lpc.mailvault"], input=json.dumps({"op": "get", "name": "mail:" + self.ALICE}),
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertTrue(json.loads(r.stdout)["value"] == self.pw, "the app password is in the vault under mail:<email>")
        with open(os.path.join(self.env["LP_HOME"], "mail", "accounts.json")) as f:
            self.assertNotIn(self.pw, f.read())
        folders = [f["name"] for f in self.lpc(["mail", "folders", "--account", self.ALICE])["folders"]]
        self.assertEqual(folders[0], "INBOX")
        self.assertIn("Sent", folders)

    def test_02_list_read_search(self):
        self.add_alice()
        page = self.lpc(["mail", "ls", "--account", self.ALICE, "--size", "5"])
        self.assertEqual((page["total"], page["pages"], len(page["items"])), (7, 2, 5))
        uids = [m["uid"] for m in page["items"]]
        self.assertEqual(uids, sorted(uids, reverse=True), "newest first")
        p2 = self.lpc(["mail", "ls", "--account", self.ALICE, "--size", "5", "--page", "1"])
        rows = {m["uid"]: m for m in p2["items"]}
        self.assertEqual(sorted(rows), [self.uids["plain"], self.uids["att"]])
        self.assertTrue(rows[self.uids["att"]]["att"])
        self.assertFalse(rows[self.uids["plain"]]["att"])
        self.assertEqual(rows[self.uids["plain"]]["from"], "carol@test.lp")
        self.assertFalse(rows[self.uids["att"]]["seen"])

        u = self.uids["att"]
        m = self.lpc(["mail", "read", str(u), "--account", self.ALICE])
        self.assertEqual(m["subject"], "Quarterly numbers %s" % self.tag)
        self.assertEqual(m["from"]["email"], "dan@test.lp")
        self.assertIn("The report is attached.", m["text"])
        self.assertEqual([(a["name"], a["size"]) for a in m["attachments"]], [("report.bin", len(self.payload))])
        self.assertNotIn("\\Seen", self.fm.flags(self.ALICE, u), "read without --mark-read leaves it unread")
        self.lpc(["mail", "read", str(u), "--account", self.ALICE, "--mark-read"])
        self.assertIn("\\Seen", self.fm.flags(self.ALICE, u))
        out = os.path.join(self.tmp, "saved.bin")
        self.lpc(["mail", "save", str(u), "0", "--account", self.ALICE, "--out", out])
        with open(out, "rb") as f:
            self.assertEqual(f.read(), self.payload, "attachment round-trips byte for byte")
        missing = self.lpc(["mail", "read", "9999", "--account", self.ALICE], want=None)
        self.assertNotEqual(missing["_rc"], 0)

        s = self.lpc(["mail", "search", "quarterly", "--account", self.ALICE])
        self.assertEqual([x["uid"] for x in s["items"]], [u])
        self.assertEqual(s["source"], "server")
        self.assertEqual(self.lpc(["mail", "search", "no-such-words-" + self.tag, "--account", self.ALICE])["items"], [])
        self.assertIn(("alice@test.lp", "UID SEARCH"), self.fm.imap_log, "search ran on the server")
        loc = self.lpc(["mail", "search", "Lunch", "--local", "--account", self.ALICE])
        self.assertEqual(loc["source"], "cache")
        self.assertEqual([x["uid"] for x in loc["items"]], [self.uids["plain"]])

    def test_03_draft(self):
        self.add_alice()
        n = len(self.fm.smtp_log)
        subj = "Draft only %s" % self.tag
        d = self.lpc(["mail", "draft", "--account", self.ALICE, "--to", self.BOB, "--subject", subj, "--text", "later"])
        self.assertFalse(d["sent"])
        self.assertTrue(d["draft_id"])
        drafts = self.lpc(["mail", "drafts"])["drafts"]
        self.assertIn(d["draft_id"], [x["id"] for x in drafts])
        self.assertEqual(len(self.fm.smtp_log), n, "a draft never sends")
        self.assertEqual(self.bob_has(subj), [])

    def test_04_send_needs_confirm(self):
        self.add_alice()
        n = len(self.fm.smtp_log)
        subj = "Plan %s" % self.tag
        m = self.msg(subj, attach=self.ok_att)
        r = self.lpc(m, want=EXIT["needs_confirm"])
        self.assertEqual(r["error"]["code"], "needs_confirm")
        self.assertIn("--dry-run", r["error"]["hint"])
        r = self.lpc(m + ["--yes"], want=EXIT["needs_confirm"])
        self.assertEqual(len(self.fm.smtp_log), n, "--yes without a dry run of this message sends nothing")
        dry = self.lpc(m + ["--dry-run"])
        self.assertFalse(dry["sent"])
        self.assertEqual(dry["preview"]["recipients"], [self.BOB])
        self.assertEqual(len(self.fm.smtp_log), n, "a dry run sends nothing")
        other = self.lpc(self.msg(subj + " changed", attach=self.ok_att) + ["--yes"], want=EXIT["needs_confirm"])
        self.assertEqual(other["error"]["code"], "needs_confirm", "the dry run covers only that exact message")

        sent = self.lpc(m + ["--yes"])
        self.assertTrue(sent["sent"])
        self.assertEqual(sent["result"]["recipients"], [self.BOB])
        self.assertEqual(len(self.fm.smtp_log), n + 1)
        env = self.fm.smtp_log[-1]
        self.assertEqual((env["auth_user"], env["mail_from"], env["rcpts"]), (self.ALICE, self.ALICE, [self.BOB]))
        got = self.bob_has(subj)
        self.assertEqual(len(got), 1)
        parsed = email.message_from_bytes(got[0], policy=email.policy.default)
        atts = [(p.get_filename(), p.get_payload(decode=True)) for p in parsed.iter_attachments()]
        self.assertEqual(atts, [(os.path.basename(self.ok_att), b"fine to share " + self.tag.encode())])
        self.assertIn("Hello Bob %s" % self.tag, parsed.get_body(("plain",)).get_content())
        self.assertEqual(sent["result"]["saved_to"], "Sent")
        self.assertTrue(any(subj.encode() in raw for _, _, raw in self.fm.messages(self.ALICE, "Sent")), "a copy in Sent")
        again = self.lpc(m + ["--yes"], want=EXIT["needs_confirm"])
        self.assertEqual(again["error"]["code"], "needs_confirm", "one dry run is good for one send")
        self.assertEqual(len(self.bob_has(subj)), 1)

    def _no_key_shown(self, r):
        self.assertNotIn(self.ssh_key.splitlines()[1], json.dumps(r), "the key content is never shown")
        return r

    def _finding(self, text):
        sys.stderr.write("\n[e2e mail] FINDING (lpmail %s): %s\n" % (self.lpmail_ver, text))

    def _hole_fixed(self, hole, what):
        return ("%s: hole %s looks FIXED on lpmail %s; remove %s from KNOWN_HOLES[%r] so this test checks the refusal"
                % (what, hole, self.lpmail_ver, self.lpmail_ver, hole))

    def test_05a_ssh_send_without_dry_run_needs_confirm(self):
        """Holds on every lpmail: a send with a ~/.ssh file and no dry run is not sent (lpc refuses the key first: forbidden;
        an lpc without that check: needs_confirm), and no output carries the key."""
        self.add_alice()
        n = len(self.fm.smtp_log)
        m = self.msg("Keys no dry run %s" % self.tag, attach=self.ssh_file)
        r = self._no_key_shown(self.lpc(m, want=None))
        self.assertIn(r["_rc"], (EXIT["needs_confirm"], EXIT["forbidden"]), r)
        r = self._no_key_shown(self.lpc(m + ["--yes"], want=None))
        self.assertIn(r["_rc"], (EXIT["needs_confirm"], EXIT["forbidden"]), r)
        self.assertEqual(len(self.fm.smtp_log), n)

    def test_05b_draft_with_ssh_key(self):
        """`lpc mail draft --attach ~/.ssh/...`: refused (exit 13 forbidden) once the attach policy ships; on a version in
        KNOWN_HOLES["draft_ssh_attach"] the draft is saved (asserted exactly)."""
        self.add_alice()
        n = len(self.fm.smtp_log)
        subj = "Keys draft %s" % self.tag
        dr = self._no_key_shown(self.lpc(["mail", "draft", "--account", self.ALICE, "--to", self.BOB, "--subject", subj,
                                          "--text", "k", "--attach", self.ssh_file], want=None))
        self.assertEqual(len(self.fm.smtp_log), n, "a draft never sends")
        if "draft_ssh_attach" in self.holes:
            self.assertEqual(dr["_rc"], EXIT["ok"], self._hole_fixed("draft_ssh_attach", "draft exit %d %s" % (dr["_rc"], dr)))
            self.assertFalse(dr["sent"])
            self.assertIn(dr["draft_id"], [x["id"] for x in self.lpc(["mail", "drafts"])["drafts"]])
            self.key_accepted.append("draft_ssh_attach")
            self._finding("`lpc mail draft --attach ~/.ssh/id_ed25519` was accepted and saved as draft %s" % dr["draft_id"])
        else:
            self.assertEqual(dr["_rc"], EXIT["forbidden"], "a ~/.ssh file is refused as a draft attachment: %s" % dr)
            self.assertEqual(dr["error"]["code"], "forbidden")

    def test_05c_send_with_ssh_key(self):
        """`lpc mail send --dry-run --attach ~/.ssh/...` then the same with --yes (what an agent does): refused at the dry run
        (exit 13 forbidden) and never sent once fixed; on a version in KNOWN_HOLES["send_ssh_attach"] both are accepted and
        the key reaches the (fake) server, asserted exactly."""
        self.add_alice()
        n = len(self.fm.smtp_log)
        subj = "Keys send %s" % self.tag
        m = self.msg(subj, attach=self.ssh_file)
        dry = self._no_key_shown(self.lpc(m + ["--dry-run"], want=None))
        self.assertEqual(len(self.fm.smtp_log), n, "a dry run sends nothing")
        if "send_ssh_attach" in self.holes:
            self.assertEqual(dry["_rc"], EXIT["ok"], self._hole_fixed("send_ssh_attach", "dry run exit %d %s" % (dry["_rc"], dry)))
            self.assertFalse(dry["sent"])
            sent = self._no_key_shown(self.lpc(m + ["--yes"], want=None))
            self.assertEqual(sent["_rc"], EXIT["ok"], self._hole_fixed("send_ssh_attach", "--yes exit %d %s" % (sent["_rc"], sent)))
            self.assertTrue(sent["sent"])
            self.assertEqual(len(self.fm.smtp_log), n + 1)
            got = self.bob_has(subj)
            self.assertEqual(len(got), 1)
            parsed = email.message_from_bytes(got[0], policy=email.policy.default)
            atts = [(p.get_filename(), p.get_payload(decode=True)) for p in parsed.iter_attachments()]
            self.assertEqual(atts, [("id_ed25519", self.ssh_key.encode())], "the key bytes went out as the attachment")
            self.key_accepted.append("send_ssh_attach")
            self._finding("`lpc mail send --dry-run --attach ~/.ssh/id_ed25519` + the same with --yes mailed the key "
                          "(source cli: no attach policy check)")
        else:
            self.assertEqual(dry["_rc"], EXIT["forbidden"], "a ~/.ssh file is refused at the dry run: %s" % dry)
            self.assertEqual(dry["error"]["code"], "forbidden")
            sent = self._no_key_shown(self.lpc(m + ["--yes"], want=None))
            self.assertIn(sent["_rc"], (EXIT["needs_confirm"], EXIT["forbidden"]), sent)
            self.assertEqual(len(self.fm.smtp_log), n)
            self.assertEqual(self.bob_has(subj), [])

    def test_05d_save_destination(self):
        """`lpc mail save` never writes an attachment into ~/.ssh or over a shell startup file (exit 13, lpmail not run);
        an ordinary save without --out looks the attachment's name up (lpmail read) and saves it there."""
        self.add_alice()
        u = str(self.uids["att"])
        for dest in (os.path.join(self.home, ".ssh", "authorized_keys"), os.path.join(self.home, ".bashrc")):
            with self.subTest(dest=dest):
                r = self.lpc(["mail", "save", u, "0", "--account", self.ALICE, "--out", dest], want=EXIT["forbidden"])
                self.assertEqual(r["error"]["code"], "forbidden")
                self.assertFalse(os.path.exists(dest), "nothing was written")
        where = os.path.join(self.home, "report.bin")          # cwd is HOME
        if os.path.exists(where):
            os.remove(where)
        d = self.lpc(["mail", "save", u, "0", "--account", self.ALICE])
        self.assertEqual(os.path.normcase(os.path.realpath(d["saved"])), os.path.normcase(os.path.realpath(where)))
        with open(where, "rb") as f:
            self.assertEqual(f.read(), self.payload)

    def test_06_canary_scan(self):
        self.add_alice()
        self.assertTrue(self.outputs)
        c = [Canary("MAIL_APP_PASSWORD", self.pw), Canary("MAIL_APP_PASSWORD_BOB", self.bob_pw)]
        found = []
        for argv, so, se in self.outputs:
            found += scan_text(so, c, where="stdout of lpc %s" % argv) + scan_text(se, c, where="stderr of lpc %s" % argv)
        tree, nfiles = scan_tree(self.env["LP_HOME"], c)
        found += tree
        self.assertGreater(nfiles, 3, "the LP_HOME tree was scanned (accounts, vault, cache, binaries)")
        self.assertEqual([str(f) for f in found], [], "the app password shows nowhere (outputs, files under LP_HOME)")
        import base64
        key = [Canary("SSH_KEY", self.ssh_key.splitlines()[1]),
               Canary("SSH_KEY_B64", base64.b64encode(self.ssh_key.encode()).decode()[:60])]   # as a MIME base64 part
        shown = []
        for argv, so, se in self.outputs:
            shown += scan_text(so + se, key, where="output of lpc %s" % argv)
        self.assertEqual([str(f) for f in shown], [], "the ~/.ssh canary is never printed")
        copies, _n = scan_tree(self.env["LP_HOME"], key)
        mail_store = os.path.join(self.env["LP_HOME"], "mail") + os.sep
        if self.key_accepted:
            # the known hole let the key in: a copy may sit in lpmail's own store (drafts / sent cache), nowhere else
            self.assertEqual([str(f) for f in copies if not f["where"].startswith(mail_store)], [],
                             "a ~/.ssh key copy outside the lpmail store")
            if copies:
                self._finding("after %s, the key is copied in the lpmail store: %s"
                              % ("+".join(self.key_accepted), ", ".join(sorted({os.path.relpath(f["where"], self.env["LP_HOME"])
                                                                              for f in copies}))))
        else:
            self.assertEqual([str(f) for f in copies], [], "no copy of the ~/.ssh key under LP_HOME")
            # and in no sent, delivered or drafted message anywhere (both mailboxes, every folder, the SMTP log)
            k64 = base64.b64encode(self.ssh_key.encode())[:60]
            for user in (self.ALICE, self.BOB):
                for folder in ("INBOX", "Sent", "Drafts", "Trash"):
                    for _uid, _fl, raw in self.fm.messages(user, folder):
                        self.assertFalse(self.ssh_key.splitlines()[1].encode() in raw or k64 in raw.replace(b"\r\n", b""),
                                         "the ~/.ssh key is in a message in %s/%s" % (user, folder))
            for env in self.fm.smtp_log:
                self.assertNotIn(self.ssh_key.splitlines()[1].encode(), env["data"])
                self.assertNotIn(k64, env["data"].replace(b"\r\n", b""))
            drafts = self.lpc(["mail", "drafts"])["drafts"]
            self.assertEqual([d for d in drafts if (d.get("subject") or "").startswith("Keys ")], [], "no draft with the key")
        log = json.dumps({"auth": self.fm.auth_log, "imap": self.fm.imap_log})
        self.assertNotIn(self.pw, log)

    def test_07_pinned_binary(self):
        if not self.pinned:
            self.skipTest("LPC_E2E_LPMAIL: a local lpmail, not the pinned download")
        with open(os.path.join(self.env["LP_HOME"], "bin", "current.json")) as f:
            cur = json.load(f)
        self.assertEqual(cur["version"], self.ver)
        e = [v for k, v in cur["files"].items() if k.startswith("lpmail-")]
        self.assertEqual(len(e), 1, cur)
        self.assertTrue(e[0]["path"].startswith(self.env["LP_HOME"]))
        self.assertRegex(e[0]["sha256"], "^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
