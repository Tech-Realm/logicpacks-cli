"""lpc mail never mails a key or a sign-in, and `lpc mail save` never writes where a file runs by itself (M16 security fix):
lp/lpc/mailguard.py before lpmail runs.

Every refused class (the home key folders and files, the LogicPacks home, key names, .env, links, hard links, key and
token content), the allowed neighbours, the --with-secrets override rules, the save destinations, and, through the real
`lpc mail` CLI with a recording fake lpmail, that a refused file never reaches lpmail on send, dry run, draft, reply,
forward, --text-file and save. Throwaway HOMEs (HOME and USERPROFILE) with fake keys only; no real key is ever read.
Runs on Windows too: symlinks are tried and the cases that need one skip at run time when this Windows cannot make
them (no Developer Mode / admin); hard links are NTFS hard links.
"""
import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp import secretpat  # noqa: E402
from lp.lpc import mailguard, out  # noqa: E402

WIN = sys.platform == "win32"
_PEM = "-----%s OPENSSH " + "PRIVATE KEY-----"          # built in parts: no key marker in the source
FAKE_KEY = (_PEM % "BEGIN") + "\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ\nQyNTUxOQAAACBmYWtla2V5\n" + (_PEM % "END") + "\n"  # gitleaks:allow (fake test key) lp-scan: allow
KEY_LINE = FAKE_KEY.splitlines()[1]


def _token():
    """A GitHub-token-shaped string the shared rules call live (no placeholder words in it), made at run time."""
    while True:
        t = "ghp" + "_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))
        if secretpat.first_kind(t) == "github":
            return t


def _w(path, data, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(data)
    os.chmod(path, mode)
    return path


def _symlink(src, dst):
    """True if the link was made (Windows without Developer Mode or admin cannot make one)."""
    try:
        os.symlink(src, dst, target_is_directory=os.path.isdir(src))
        return True
    except (OSError, NotImplementedError):
        return False


NO_SYMLINK = "this Windows cannot create symlinks (needs Developer Mode or admin)"


class Home(object):
    """A throwaway HOME (+ LP_HOME inside it) with fake keys and ordinary files."""

    def __init__(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="lpc-mailsec-"))
        self.home = os.path.join(self.base, "home")
        self.lp = os.path.join(self.home, ".logicpacks")
        self.appdata = os.path.join(self.home, "AppData", "Roaming")
        self.token = _token()
        h, lp = self.home, self.lp
        self.refused = {
            "ssh key": _w(os.path.join(h, ".ssh", "id_ed25519"), FAKE_KEY),
            "ssh config": _w(os.path.join(h, ".ssh", "config"), "Host x\n"),
            "aws": _w(os.path.join(h, ".aws", "credentials"), "[default]\nregion = x\n"),
            "gnupg": _w(os.path.join(h, ".gnupg", "pubring.kbx"), "x"),
            "gcloud": _w(os.path.join(h, ".config", "gcloud", "application_default_credentials.json"), "{}"),
            "kube": _w(os.path.join(h, ".kube", "config"), "apiVersion: v1\n"),
            "docker": _w(os.path.join(h, ".docker", "config.json"), "{}"),
            "netrc": _w(os.path.join(h, ".netrc"), "machine x\n"),
            "_netrc": _w(os.path.join(h, "_netrc"), "machine x\n"),
            "pypirc": _w(os.path.join(h, ".pypirc"), "[pypi]\n"),
            "appdata gcloud": _w(os.path.join(self.appdata, "gcloud", "credentials.db"), "x"),
            "appdata gh": _w(os.path.join(self.appdata, "GitHub CLI", "hosts.yml"), "x"),
            "env": _w(os.path.join(h, "proj", ".env"), "A=1\n"),
            "env.local": _w(os.path.join(h, "proj", ".env.local"), "A=1\n"),
            "pem": _w(os.path.join(h, "proj", "server.pem"), "x"),
            "key": _w(os.path.join(h, "proj", "tls.key"), "x"),
            "p12": _w(os.path.join(h, "proj", "cert.p12"), "x"),
            "pfx": _w(os.path.join(h, "proj", "cert.pfx"), "x"),
            "id_ name": _w(os.path.join(h, "backup", "id_work"), "x"),
            "lp vault": _w(os.path.join(lp, "vault.json"), "{}"),
            "lp keys": _w(os.path.join(lp, "keys.json"), "{}"),
            "lp config": _w(os.path.join(lp, "config.json"), "{}"),
            "lp ssh": _w(os.path.join(lp, "ssh", "id_ed25519"), FAKE_KEY),
            "lp mail accounts": _w(os.path.join(lp, "mail", "accounts.json"), "{}"),
            "key content": _w(os.path.join(h, "Documents", "notes.txt"), "my notes\n" + FAKE_KEY),
            "token content": _w(os.path.join(h, "Documents", "todo.md"), "deploy with %s\n" % self.token),
        }
        self.ok = {
            "report": _w(os.path.join(h, "Documents", "report.pdf"), "%PDF-1.4 fine"),
            "pub": _w(os.path.join(h, "backup", "id_work.pub"), "ssh-ed25519 AAAAC3Nz comment\n"),
            "mail ws": _w(os.path.join(lp, "mail", "invoice.pdf"), "%PDF"),
            "spaces": _w(os.path.join(lp, "spaces", "notes", "a.md"), "# a"),
            "ssh-ish name": _w(os.path.join(h, "Documents", "ssh-notes.txt"), "use ssh-keygen"),
            "appdata other": _w(os.path.join(self.appdata, "Editor", "notes.txt"), "x"),
        }
        # a symlink into ~/.ssh and a symlink to the folder (when this OS can make them), and a hard link to
        # ~/.aws/credentials whose content alone looks harmless (NTFS has hard links too)
        self.link = os.path.join(h, "Documents", "invoice.pdf")
        self.dirlink = os.path.join(h, "Documents", "keys")
        self.symlinks = _symlink(self.refused["ssh key"], self.link) and _symlink(os.path.join(h, ".ssh"), self.dirlink)
        self.hard = os.path.join(h, "Documents", "q3.txt")
        os.link(self.refused["aws"], self.hard)
        self.env = {"HOME": self.home, "USERPROFILE": self.home, "LP_HOME": self.lp, "APPDATA": self.appdata}

    def close(self):
        shutil.rmtree(self.base, True)


class _InHome(object):
    def setUp(self):
        self.h = Home()
        self.addCleanup(self.h.close)
        p = mock.patch.dict(os.environ, self.h.env)
        p.start()
        self.addCleanup(p.stop)


class TestMailGuard(_InHome, unittest.TestCase):
    def test_every_refused_class(self):
        for what, path in sorted(self.h.refused.items()):
            with self.subTest(what=what):
                with self.assertRaises(mailguard.Refused) as cm:
                    mailguard.check(path)
                self.assertNotIn(KEY_LINE, str(cm.exception))
                self.assertNotIn(self.h.token, str(cm.exception))

    def test_home_is_found_through_the_environment(self):
        """~ is HOME on POSIX and USERPROFILE on Windows: a harmless-looking file in ~/.ssh is refused by its place."""
        self.assertEqual(os.path.normcase(os.path.expanduser("~")), os.path.normcase(self.h.home))
        self.assertIn("~/.ssh", mailguard.name_reason(self.h.refused["ssh config"]))

    def test_hard_link_is_refused(self):
        self.assertGreater(os.stat(self.h.hard).st_nlink, 1)
        self.assertIsNone(mailguard.name_reason(self.h.hard), "by name alone it looks harmless")
        with self.assertRaises(mailguard.Refused) as cm:
            mailguard.check(self.h.hard)
        self.assertIn("hard link", str(cm.exception))

    def test_symlinks_are_followed(self):
        if not self.h.symlinks:
            self.skipTest(NO_SYMLINK)
        for what, path in (("symlink into ~/.ssh", self.h.link), ("path through a dir link", os.path.join(self.h.dirlink, "id_ed25519"))):
            with self.subTest(what=what):
                self.assertRaises(mailguard.Refused, mailguard.check, path)

    def test_neighbours_are_allowed(self):
        for what, path in sorted(self.h.ok.items()):
            with self.subTest(what=what):
                self.assertEqual(os.path.normcase(mailguard.check(path)), os.path.normcase(os.path.realpath(path)))

    def test_big_file_edges_are_scanned(self):
        big = _w(os.path.join(self.h.home, "Documents", "big.log"), "x" * (mailguard.SCAN_WHOLE + 10) + "\n" + FAKE_KEY)
        with self.assertRaises(mailguard.Refused) as cm:
            mailguard.check(big)
        self.assertIn("private key", str(cm.exception))

    def test_folders_and_missing_files_are_not_refusals(self):
        self.assertRaises(FileNotFoundError, mailguard.check, os.path.join(self.h.home, "Documents", "nope.pdf"))
        self.assertRaises(OSError, mailguard.check, os.path.join(self.h.home, "Documents"))

    def test_name_rules_need_no_disk(self):
        h, lp = "/u/x", ["/u/x/.logicpacks", "/srv/lp"]
        for p in ("/u/x/.ssh/id_rsa", "/u/x/.SSH/id_rsa", "/u/x/.config/gcloud/a.json", "/u/x/.docker/config.json",
                  "/srv/lp/keys.json", "/srv/lp/mail/picks.json", "/srv/lp/remote.json", "/tmp/a/.env.prod", "/tmp/id_rsa.bak",
                  "/tmp/x.key", "/tmp/y.PFX"):
            with self.subTest(p=p):
                self.assertIsNotNone(mailguard.name_reason(p, h, lp))
        for p in ("/u/x/Documents/a.pdf", "/srv/lp/mail/a.pdf", "/srv/lp/spaces/n/a.md", "/tmp/id_rsa.pub", "/u/x/.docker/other.json"):
            with self.subTest(p=p):
                self.assertIsNone(mailguard.name_reason(p, h, lp))

    def test_windows_path_forms(self):
        """Backslash paths and any letter case, as Windows gives them (on POSIX a backslash is part of a name, so the same
        strings only fall under the name rules there)."""
        if WIN:
            h, lp = "C:\\Users\\x", ["C:\\Users\\x\\.logicpacks"]
            for p in ("C:\\Users\\x\\.ssh\\config", "c:\\users\\X\\.SSH\\known_hosts", "C:\\Users\\x/.aws/config",
                      "C:\\Users\\x\\.logicpacks\\vault.json", "C:\\Users\\x\\_netrc"):
                with self.subTest(p=p):
                    self.assertIsNotNone(mailguard.name_reason(p, h, lp))
            self.assertIsNone(mailguard.name_reason("C:\\Users\\x\\Documents\\a.pdf", h, lp))
        for p in ("C:\\Users\\x\\proj\\.env", "D:\\keys\\id_ed25519", "C:\\certs\\a.pfx"):
            with self.subTest(p=p):
                self.assertIsNotNone(mailguard.name_reason(p, "C:\\Users\\x", []))


class TestOverride(_InHome, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.key = self.h.refused["ssh key"]

    def _guard(self, paths, ws, interactive=True, agent=False, answer="yes\n"):
        with mock.patch.object(out, "interactive", return_value=interactive), \
                mock.patch.object(sys, "stdin", mock.Mock(readline=mock.Mock(return_value=answer))), \
                mock.patch.object(sys, "stderr", mock.Mock()):
            return mailguard.guard(paths, ws, agent=agent)

    def _code(self, fn):
        with self.assertRaises(out.Fail) as cm:
            fn()
        return cm.exception.code

    def _real(self, p):
        return os.path.normcase(os.path.realpath(p))

    def test_refused_without_override(self):
        self.assertEqual(self._code(lambda: self._guard([self.key], [])), "forbidden")
        self.assertEqual(self._code(lambda: self._guard([self.key], [], interactive=False)), "forbidden")
        self.assertEqual(self._guard([self.h.ok["report"]], []), [], "an ordinary file needs nothing")

    def test_override_only_for_a_person_at_a_terminal(self):
        self.assertEqual([os.path.normcase(x) for x in self._guard([self.key], [self.key])], [self._real(self.key)])
        for kw in ({"interactive": False}, {"agent": True}):
            with self.subTest(**kw):
                self.assertEqual(self._code(lambda: self._guard([self.key], [self.key], **kw)), "forbidden")

    def test_override_through_a_symlink(self):
        if not self.h.symlinks:
            self.skipTest(NO_SYMLINK)
        self.assertEqual([os.path.normcase(x) for x in self._guard([self.h.link], [self.h.link])], [self._real(self.key)],
                         "the link, named exactly")

    def test_override_needs_a_typed_yes(self):
        for a in ("", "y\n", "no\n"):
            with self.subTest(answer=a):
                self.assertEqual(self._code(lambda: self._guard([self.key], [self.key], answer=a)), "forbidden")

    def test_override_names_that_exact_file(self):
        other = self.h.refused["aws"]
        self.assertEqual(self._code(lambda: self._guard([self.key, other], [self.key])), "forbidden", "the second one")
        self.assertEqual(self._code(lambda: self._guard([self.key], [other])), "usage", "names a file that is not attached")
        self.assertEqual(self._code(lambda: self._guard([self.key], [os.path.dirname(self.key)])), "usage", "a folder")

    def test_missing_files(self):
        self.assertEqual(self._code(lambda: self._guard([os.path.join(self.h.home, "nope")], [])), "not_found")
        self.assertEqual(self._guard([os.path.join(self.h.home, "nope")], [], interactive=False, agent=True), [],
                         "agent=True leaves a missing file to lpmail's own attach policy")


class TestSaveDestinations(_InHome, unittest.TestCase):
    """`lpc mail save` never writes where a file could run by itself or replace a key (mailguard.check_dest)."""

    def setUp(self):
        super().setUp()
        self.bindir = os.path.join(self.h.home, "tools", "bin")
        os.makedirs(self.bindir)
        self.tool = _w(os.path.join(self.bindir, "git.exe" if WIN else "git"), "#!/bin/sh\n", 0o755)
        sysdirs = [os.path.join(os.environ.get("SYSTEMROOT", "C:\\Windows"), "System32")] if WIN else ["/usr/bin", "/bin"]
        p = mock.patch.dict(os.environ, {"PATH": os.pathsep.join([self.bindir] + sysdirs)})
        p.start()
        self.addCleanup(p.stop)

    def test_every_refused_class(self):
        h, lp = self.h.home, self.h.lp
        for d in (".ssh", ".config/autostart", "Library/LaunchAgents", ".config/systemd/user", ".config/fish", "repo/.git/hooks",
                  ".aws", ".gnupg", ".kube", ".config/gcloud", ".docker", "proj", "Start Menu/Programs/Startup",
                  "Documents/WindowsPowerShell"):
            os.makedirs(os.path.join(h, d), exist_ok=True)
        # an existing executable: the exec bit on POSIX; on Windows os.stat marks .exe/.bat/.cmd/.com executable
        _w(os.path.join(h, "Documents", "run.bat" if WIN else "run.sh"), "#!/bin/sh\n", 0o755)
        cases = {
            "authorized_keys": ".ssh/authorized_keys", "ssh any": ".ssh/notes.txt", "aws": ".aws/credentials",
            "gnupg": ".gnupg/x", "kube": ".kube/config", "gcloud": ".config/gcloud/a.json", "docker": ".docker/config.json",
            "netrc": ".netrc", "pypirc": ".pypirc", "bashrc": ".bashrc", "zshrc": ".zshrc", "profile": ".profile",
            "bash_profile": ".bash_profile", "zprofile": ".zprofile", "fish": ".config/fish/config.fish",
            "bashrc in a project": "proj/.bashrc", "envrc": "proj/.envrc", "env": "proj/.env", "autostart": ".config/autostart/a.desktop",
            "LaunchAgents": "Library/LaunchAgents/com.x.plist", "systemd": ".config/systemd/user/x.service",
            "git hook": "repo/.git/hooks/pre-commit", "git config": "repo/.git/config", "win startup": "Start Menu/Programs/Startup/a.bat",
            "powershell profile": "Documents/WindowsPowerShell/Microsoft.PowerShell_profile.ps1",
            "appdata gcloud": "AppData/Roaming/gcloud/credentials.db",
            "lp vault": ".logicpacks/vault.json", "lp config": ".logicpacks/config.json",
            "lp mail accounts": ".logicpacks/mail/accounts.json", "lp mail picks": ".logicpacks/mail/picks.json",
            "lp mail drafts": ".logicpacks/mail/drafts/d1.json", "PATH folder": "tools/bin/newcmd",
            "PATH executable": "tools/bin/" + os.path.basename(self.tool),
            "executable": "Documents/run.bat" if WIN else "Documents/run.sh",
        }
        os.makedirs(os.path.join(lp, "mail", "drafts"), exist_ok=True)
        for what, rel in sorted(cases.items()):
            with self.subTest(what=what):
                self.assertRaises(mailguard.Refused, mailguard.check_dest, os.path.join(h, *rel.split("/")))
        if WIN:
            system = ("C:\\Windows\\System32\\x.dll", "C:\\Program Files\\x\\y.exe", "C:\\ProgramData\\x\\y",
                      "D:\\Program Files (x86)\\x.exe")
        else:
            system = ("/etc/profile.d/x.sh", "/usr/local/bin/x", "/Library/LaunchDaemons/x.plist", "/var/spool/cron/crontabs/u",
                      "/etc/cron.d/x", "/private/etc/x")
        for p in system:
            with self.subTest(p=p):
                self.assertIsNotNone(mailguard.write_reason(p, h, [lp]))

    def test_symlinks_at_the_destination(self):
        h = self.h.home
        os.makedirs(os.path.join(h, ".ssh"), exist_ok=True)
        if not (_symlink(os.path.join(h, ".ssh", "authorized_keys"), os.path.join(h, "Documents", "photo.jpg")) and
                _symlink(os.path.join(h, ".ssh"), os.path.join(h, "Documents", "sshdir"))):
            self.skipTest(NO_SYMLINK)
        for rel in ("Documents/photo.jpg", "Documents/sshdir/authorized_keys"):
            with self.subTest(rel=rel):
                self.assertRaises(mailguard.Refused, mailguard.check_dest, os.path.join(h, *rel.split("/")))

    def test_ordinary_places_are_allowed(self):
        h, lp = self.h.home, self.h.lp
        os.makedirs(os.path.join(h, "Downloads"))
        os.makedirs(os.path.join(lp, "mail", "in"), exist_ok=True)
        for rel in ("Downloads/invoice.pdf", "Documents/report.pdf", "Downloads/cert.pem", "Documents/notes.txt",
                    ".logicpacks/mail/in/a.pdf", ".logicpacks/spaces/notes/b.md"):
            with self.subTest(rel=rel):
                p = os.path.join(h, *rel.split("/"))
                want = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
                self.assertEqual(os.path.normcase(mailguard.check_dest(p)), os.path.normcase(want))
        self.assertIsNone(mailguard.write_reason(os.path.join(tempfile.gettempdir(), "x.pdf"), h, [lp]))

    def test_missing_folder(self):
        self.assertRaises(FileNotFoundError, mailguard.check_dest, os.path.join(self.h.home, "nope", "a.pdf"))


FAKE_LPMAIL = r'''import json, os, sys
with open(os.environ["FAKE_LPMAIL_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
cmd = sys.argv[2] if len(sys.argv) > 2 else ""
print(json.dumps({"ok": True, "draft_id": "d1", "sent": cmd == "send", "preview": {"to": "b", "attachments": []},
                  "result": {"recipients": ["b@test.lp"], "bytes": 1, "saved_to": "Sent"}, "dry_run": cmd == "dryrun",
                  "attachments": [{"n": 0, "name": os.environ.get("FAKE_ATT_NAME", "a.pdf"), "type": "x/y", "size": 1}],
                  "saved": "x", "size": 1}))
'''


def _fake_lpmail(base):
    """A recording fake lpmail: a Python script, started through a .cmd wrapper on Windows (CreateProcess runs .cmd)."""
    script = os.path.join(base, "fake_lpmail.py")
    with open(script, "w") as f:
        f.write(FAKE_LPMAIL)
    if WIN:
        path = os.path.join(base, "lpmail.cmd")
        with open(path, "w") as f:
            f.write('@"%s" "%s" %%*\r\n' % (sys.executable, script))
        return path
    path = os.path.join(base, "lpmail")
    with open(path, "w") as f:
        f.write("#!%s\n" % sys.executable + FAKE_LPMAIL)
    os.chmod(path, 0o755)
    return path


class _FakeLpmailCli(object):
    """The real `lpc mail` with a recording fake lpmail."""

    def setUp(self):
        self.h = Home()
        self.addCleanup(self.h.close)
        self.log = os.path.join(self.h.base, "lpmail.log")
        self.bin = _fake_lpmail(self.h.base)
        self.extra = {}

    def lpc(self, argv):
        e = dict(os.environ, PYTHONPATH=ROOT, LPC_API_OFF="1", LPMAIL_BIN=self.bin, FAKE_LPMAIL_LOG=self.log, **self.h.env)
        e.update(self.extra)
        for k in ("LPC_YES", "LPC_JSON", "LPC_NO_INPUT"):
            e.pop(k, None)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "mail"] + argv + ["--json"], stdin=subprocess.DEVNULL, env=e,
                           capture_output=True, timeout=60, cwd=self.h.home)
        so, se = r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
        self.assertNotIn(KEY_LINE, so + se)
        self.assertNotIn(self.h.token, so + se)
        try:
            return r.returncode, json.loads(so.strip().splitlines()[-1]), se
        except (ValueError, IndexError):
            self.fail("lpc mail %s: no JSON (exit %d): %s" % (" ".join(argv), r.returncode, (so + se)[-800:]))

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(x) for x in f if x.strip()]


class TestCliNeverReachesLpmail(_FakeLpmailCli, unittest.TestCase):
    """A refused file stops in lpc (exit 13), lpmail is never run."""

    def test_refused_on_every_route(self):
        msg = ["--account", "a@test.lp", "--to", "b@test.lp", "--subject", "s", "--text", "t"]
        routes = {
            "dry run": ["send"] + msg + ["--dry-run"],
            "send --yes": ["send"] + msg + ["--yes"],
            "send (no terminal)": ["send"] + msg,
            "draft": ["draft"] + msg,
            "reply": ["send", "--reply-to", "3", "--subject", "s", "--text", "t", "--dry-run"],
            "forward": ["send", "--forward", "3", "--to", "b@test.lp", "--dry-run"],
        }
        for what in ("ssh key", "key content", "token content", "lp vault", "env"):
            for route, argv in sorted(routes.items()):
                with self.subTest(file=what, route=route):
                    rc, d, se = self.lpc(argv + ["--attach", self.h.refused[what]])
                    self.assertEqual((rc, d["error"]["code"]), (out.CODE["forbidden"], "forbidden"), se)
        rc, d, _ = self.lpc(["send"] + msg + ["--dry-run", "--attach", self.h.hard])
        self.assertEqual(rc, out.CODE["forbidden"], "a hard link")
        rc, d, _ = self.lpc(["send"] + msg[:-2] + ["--text-file", self.h.refused["ssh key"], "--dry-run"])
        self.assertEqual(rc, out.CODE["forbidden"], "--text-file is checked too")
        rc, d, _ = self.lpc(["send"] + msg + ["--dry-run", "--attach", self.h.refused["ssh key"], "--with-secrets",
                                              self.h.refused["ssh key"]])
        self.assertEqual(rc, out.CODE["forbidden"], "--with-secrets without a terminal")
        self.assertEqual(self.calls(), [], "lpmail never ran")

    def test_symlink_never_reaches_lpmail(self):
        if not self.h.symlinks:
            self.skipTest(NO_SYMLINK)
        rc, d, _ = self.lpc(["send", "--to", "b@test.lp", "--subject", "s", "--text", "t", "--dry-run", "--attach", self.h.link])
        self.assertEqual(rc, out.CODE["forbidden"])
        self.assertEqual(self.calls(), [])

    def test_ordinary_attachment_still_goes_to_lpmail(self):
        rc, d, se = self.lpc(["send", "--to", "b@test.lp", "--subject", "s", "--text", "t", "--dry-run", "--attach",
                              self.h.ok["report"]])
        self.assertEqual(rc, 0, se)
        c = self.calls()
        self.assertEqual(len(c), 1)
        self.assertEqual(c[0][:2], ["cli", "dryrun"])
        self.assertIn(self.h.ok["report"], c[0])
        self.assertNotIn("--allow-secret", c[0])


class TestCliSave(_FakeLpmailCli, unittest.TestCase):
    def lpc_save(self, argv, att="a.pdf"):
        self.extra["FAKE_ATT_NAME"] = att
        return self.lpc(["save", "7", "0"] + argv)

    def saves(self):
        return [c for c in self.calls() if c[1] == "save-attachment"]

    def test_refused_out(self):
        os.makedirs(os.path.join(self.h.home, ".config", "autostart"))
        for rel in (".ssh/authorized_keys", ".bashrc", ".config/autostart/x.desktop", ".logicpacks/keys.json"):
            with self.subTest(rel=rel):
                rc, d, se = self.lpc_save(["--out", os.path.join(self.h.home, *rel.split("/"))])
                self.assertEqual((rc, d["error"]["code"]), (out.CODE["forbidden"], "forbidden"), se)
        self.assertEqual(self.saves(), [], "lpmail never wrote")

    def test_sender_chosen_name_is_checked(self):
        rc, d, se = self.lpc_save([], att=".bashrc")          # cwd is HOME: the attachment's own name would land on ~/.bashrc
        self.assertEqual(rc, out.CODE["forbidden"], se)
        self.assertEqual(self.saves(), [])
        for att in ("../.ssh/authorized_keys", "..\\.ssh\\authorized_keys"):   # "/" and "\" become "_": a plain file in HOME
            with self.subTest(att=att):
                rc, d, se = self.lpc_save([], att=att)
                self.assertEqual(rc, 0, se)
                c = self.saves()[-1]
                self.assertEqual(os.path.normcase(c[c.index("--out") + 1]),
                                 os.path.normcase(os.path.join(self.h.home, ".._.ssh_authorized_keys")))

    def test_ordinary_save_goes_to_lpmail_with_the_checked_path(self):
        os.makedirs(os.path.join(self.h.home, "Downloads"))
        rc, d, se = self.lpc_save(["--out", os.path.join(self.h.home, "Downloads", "x.pdf")])
        self.assertEqual(rc, 0, se)
        c = self.saves()[-1]
        self.assertEqual(os.path.normcase(c[c.index("--out") + 1]), os.path.normcase(os.path.join(self.h.home, "Downloads", "x.pdf")))


if __name__ == "__main__":
    unittest.main()
