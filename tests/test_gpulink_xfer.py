"""lp.gpurent.link.remote + xfer: push / pull over a fake ssh that runs commands in a local "remote root" folder.

The fake ssh (LPC_SSH) is a tiny python script: it drops the ssh options, takes the rest as the remote command and runs it with
/bin/sh in the remote root (HOME = remote root), so rsync's own "rsync --server" and the tar commands run for real and the pushes
are real copies to inspect. Remote PATH variants hide rsync (and sha256sum) to force the tar fallback.
TODO(M17-INT): switch to tests/gpulink_fakes.py once M17-testkit lands.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.gpurent.link import remote as remote_mod  # noqa: E402
from lp.gpurent.link import xfer  # noqa: E402
from lp.gpurent.link.remote import Remote  # noqa: E402

FAKE_SSH = r'''
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
VAL = {"-F", "-i", "-o", "-p", "-l", "-L", "-R", "-D", "-E", "-J", "-b", "-c", "-m", "-O", "-Q", "-S", "-W", "-w", "-B"}
i = 0
while i < len(args) and args[i].startswith("-"):
    i += 2 if args[i] in VAL else 1
host = args[i] if i < len(args) else ""
if "-l" in args[:i]:                     # rsync passes -l user host
    host = args[args.index("-l") + 1] + "@" + host
if "@" not in host:
    sys.stderr.write("fake ssh: no user@host in %r\n" % (args,)); sys.exit(255)
cmd = " ".join(args[i + 1:])
if os.environ.get("FAKE_SSH_PROXY"):     # like RunPod's ssh proxy: no commands, just a complaint
    sys.stdout.write("Error: Your SSH client doesn't support PTY\n"); sys.exit(0)
root = os.environ["FAKE_REMOTE_ROOT"]
env = dict(os.environ, HOME=root)
if os.environ.get("FAKE_REMOTE_PATH"):
    env["PATH"] = os.environ["FAKE_REMOTE_PATH"]
sh = os.environ.get("FAKE_BOX_SH") or "/bin/sh"
sys.exit(subprocess.call([sh, "-c", cmd] if cmd else [sh], cwd=root, env=env))
'''

HAVE_RSYNC = remote_mod._rsync_usable([shutil.which("rsync")]) if shutil.which("rsync") else False
if not HAVE_RSYNC and os.path.exists("/opt/homebrew/bin/rsync"):
    HAVE_RSYNC = remote_mod._rsync_usable(["/opt/homebrew/bin/rsync"])


def _box_sh():
    """the fake box's shell: /bin/sh; on Windows Git Bash's sh.exe (the box is Linux: this stands in for it), else None"""
    if os.path.exists("/bin/sh"):
        return "/bin/sh"
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), r"C:\Program Files"):
            if base and os.path.isfile(os.path.join(base, "Git", "bin", "sh.exe")):
                return os.path.join(base, "Git", "bin", "sh.exe")
    return None


BOX_SH = _box_sh()
# Windows cannot hold " in a name: the Windows run keeps the rest of the oddities
WEIRD_DIR = "my proj 'q' \"dq\" -dash café" if os.name != "nt" else "my proj 'q' -dash café"
FILES = {
    "a.txt": b"hello\n",
    "sub dir/b c.txt": b"spaces\n",
    "-lead/-x.py": b"print('dash')\n",
    "ünïcödé/ファイル.txt": "ユニコード\n".encode(),
    "deep/a/b/c/d.bin": bytes(range(256)) * 40,
}
if os.name != "nt":
    FILES["quo'te\"s/f'1\".md"] = b"quotes\n"
# present locally but NOT in sel.files: must never leave
LOCAL_ONLY = {".env": b"API_KEY=sk-test-abcdefghijklmnopqrstuvwxyz0123\n", "not-selected.txt": b"nope\n"}  # lp-scan: allow (made-up test value)


def nfc(s):
    # the fake box is this Mac: its bsdtar writes names decomposed (NFD); a Linux box keeps them as sent
    return unicodedata.normalize("NFC", s)


def nfcs(xs):
    return sorted(nfc(x) for x in xs)


class Sel:
    def __init__(self, root, files):
        self.root, self.files = root, sorted(files)
        self.skipped_secret, self.skipped_ignored, self.total_bytes = [], 0, 0


def _shim_path(d, drop):
    os.makedirs(d, exist_ok=True)
    for src in ("/bin", "/usr/bin", "/sbin", "/usr/sbin"):
        if not os.path.isdir(src):
            continue
        for n in os.listdir(src):
            if n in drop or os.path.exists(os.path.join(d, n)):
                continue
            try:
                os.symlink(os.path.join(src, n), os.path.join(d, n))
            except OSError:
                pass
    return d


class Base:
    """mixin: set RSYNC (None = local rsync missing) and REMOTE_DROP (tools missing on the box)."""
    RSYNC = None
    REMOTE_DROP = ()
    LOCAL_PATH_EMPTY = False

    NT_OK = True                              # False: this class needs POSIX shims on the box (tools taken away)

    def setUp(self):
        if not BOX_SH:
            self.skipTest("the fake box needs a POSIX sh (/bin/sh, or Git Bash on Windows); none here")
        if os.name == "nt" and (not self.NT_OK or set(self.REMOTE_DROP) - {"rsync"}):
            self.skipTest("needs a fake box with tools taken away (POSIX shims); Windows runs the plain tar box")
        self.env0 = dict(os.environ)
        self.tmp = tempfile.mkdtemp(prefix="lpc-xfer-test-")
        self.local = os.path.join(self.tmp, "local", WEIRD_DIR)
        self.rroot = os.path.join(self.tmp, "remote root")
        os.makedirs(self.local)
        os.makedirs(self.rroot)
        lph = os.path.join(self.tmp, "lphome")
        os.makedirs(os.path.join(lph, "ssh"))
        for n, c in (("id_ed25519", "fake-key-not-real\n"), ("id_ed25519.pub", "ssh-ed25519 AAAAfake logicpacks-gpu\n")):
            with open(os.path.join(lph, "ssh", n), "w") as f:
                f.write(c)
        fs = os.path.join(self.tmp, "fake_ssh.py")
        with open(fs, "w") as f:
            f.write(FAKE_SSH)
        self.sshlog = os.path.join(self.tmp, "ssh.log")
        os.environ.update(LP_HOME=lph, FAKE_SSH_LOG=self.sshlog, FAKE_REMOTE_ROOT=self.rroot,
                          LPC_SSH=json.dumps([sys.executable, fs]))
        os.environ["LPC_RSYNC"] = self.RSYNC if self.RSYNC else "none"
        os.environ["FAKE_BOX_SH"] = BOX_SH
        if os.name == "nt":                       # Git Bash has no rsync: the box is the plain tar one; its PATH as is
            os.environ["FAKE_REMOTE_PATH"] = os.environ.get("PATH", "")
        elif self.REMOTE_DROP:
            rbin = os.path.join(self.tmp, "rbin")
            if "tar" in self.REMOTE_DROP:     # busybox-like: a tar that knows no --null / -T
                os.makedirs(rbin)
                with open(os.path.join(rbin, "tar"), "w") as f:
                    f.write("#!/bin/sh\necho 'tar: unrecognized option --null' >&2\nexit 1\n")
                os.chmod(os.path.join(rbin, "tar"), 0o755)
            os.environ["FAKE_REMOTE_PATH"] = _shim_path(rbin, set(self.REMOTE_DROP))
        else:
            os.environ["FAKE_REMOTE_PATH"] = "/opt/homebrew/bin:" + os.environ.get("PATH", "/usr/bin:/bin")
        if self.LOCAL_PATH_EMPTY:                 # Windows-like: no local tar/rsync on PATH at all
            os.environ["PATH"] = os.path.join(self.tmp, "empty-bin")
        for rel, data in list(FILES.items()) + list(LOCAL_ONLY.items()):
            self.put(self.local, rel, data)
        self.r = Remote(rid="gpu-test1", conn={"host": "box.example", "port": 2222, "user": "root"})

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env0)
        assert self.tmp.startswith(tempfile.gettempdir()) or "lpc-xfer-test-" in self.tmp
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def put(self, root, rel, data):
        p = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def get(self, root, rel):
        with open(os.path.join(root, *rel.split("/")), "rb") as f:
            return f.read()

    def rdir(self):
        return os.path.join(self.rroot, WEIRD_DIR)

    def tree(self, root):
        out = set()
        for d, _, fs in os.walk(root):
            for f in fs:
                out.add(nfc(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")))
        return out

    def calls(self):
        if not os.path.exists(self.sshlog):
            return []
        with open(self.sshlog) as f:
            return [json.loads(x) for x in f if x.strip()]

    def expect_method(self):
        return "rsync" if (self.RSYNC and "rsync" not in self.REMOTE_DROP) else "tar"

    def no_sums(self):
        return False          # without sha256sum the tar path compares size + mtime (TarNoBoxSha runs that)

    def push_all(self):
        return xfer.push(self.r, Sel(self.local, FILES), "~/" + WEIRD_DIR)

    # tests
    def test_push_exact_files_weird_names(self):
        res = self.push_all()
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.method, self.expect_method())
        self.assertEqual(self.tree(self.rdir()), set(FILES))
        for rel, data in FILES.items():
            self.assertEqual(self.get(self.rdir(), rel), data, rel)
        self.assertEqual(res.sent, len(FILES))
        self.assertEqual(res.bytes, sum(len(v) for v in FILES.values()))
        self.assertEqual(nfcs(res.changed), nfcs(FILES))
        self.assertFalse(os.path.exists(os.path.join(self.rdir(), ".env")))
        # nothing landed outside the target folder
        self.assertEqual(os.listdir(self.rroot), [WEIRD_DIR])

    def test_push_again_sends_nothing_and_changes_one(self):
        self.assertTrue(self.push_all().ok)
        res = self.push_all()
        self.assertTrue(res.ok, res.error)
        if not self.no_sums():
            self.assertEqual((res.sent, res.changed), (0, []))
        self.put(self.local, "sub dir/b c.txt", b"changed!\n")
        res = self.push_all()
        self.assertTrue(res.ok, res.error)
        self.assertIn("sub dir/b c.txt", res.changed)
        self.assertEqual(self.get(self.rdir(), "sub dir/b c.txt"), b"changed!\n")

    def test_push_no_delete_by_default_and_delete_keeps_box_secrets(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.rdir(), "made-on-box.log", b"x")
        self.put(self.rdir(), ".env.box", b"TOKEN=abc\n")
        self.assertTrue(self.push_all().ok)
        self.assertTrue(os.path.exists(os.path.join(self.rdir(), "made-on-box.log")))
        res = xfer.push(self.r, Sel(self.local, FILES), "~/" + WEIRD_DIR, delete=True)
        self.assertTrue(res.ok, res.error)
        self.assertFalse(os.path.exists(os.path.join(self.rdir(), "made-on-box.log")))
        self.assertTrue(os.path.exists(os.path.join(self.rdir(), ".env.box")))

    def test_push_ignores_paths_outside_root(self):
        outside = self.put(self.tmp, "outside.txt", b"secret-ish")
        os.symlink(outside, os.path.join(self.local, "link.txt"))
        res = xfer.push(self.r, Sel(self.local, ["a.txt", "../outside.txt", "/etc/hosts", "link.txt"]), "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.tree(self.rdir()), {"a.txt"})

    def test_pull_brings_changes_never_secrets(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.local, ".env", b"LOCAL=1\n")
        # box-side edits
        self.put(self.rdir(), "a.txt", b"edited on gpu, longer\n")
        self.put(self.rdir(), "ünïcödé/新しい -x 'q'.txt", b"new\n")
        self.put(self.rdir(), "out/model.bin", b"\x00\x01" * 1000)
        # secrets on the box: never come down, never overwrite the local one
        self.put(self.rdir(), ".env", b"REMOTE=overwrite\n")
        self.put(self.rdir(), ".ssh/id_rsa", b"k")
        self.put(self.rdir(), "keys/id_ed25519", b"k")
        self.put(self.rdir(), "notes.txt", b"-----BEGIN " b"OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n")
        self.put(self.rdir(), "node_modules/x/index.js", b"skip")
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.method, self.expect_method())
        self.assertEqual(self.get(self.local, "a.txt"), b"edited on gpu, longer\n")
        self.assertEqual(self.get(self.local, "ünïcödé/新しい -x 'q'.txt"), b"new\n")
        self.assertEqual(self.get(self.local, "out/model.bin"), b"\x00\x01" * 1000)
        self.assertEqual(self.get(self.local, ".env"), b"LOCAL=1\n")
        for p in (".ssh/id_rsa", "keys/id_ed25519", "notes.txt", "node_modules/x/index.js"):
            self.assertFalse(os.path.exists(os.path.join(self.local, *p.split("/"))), p)
        if self.no_sums():                    # no sha256sum on the box: tar brings everything (same bytes) again
            self.assertTrue({"a.txt", "out/model.bin"} <= set(res.changed))
        else:
            self.assertEqual(nfcs(res.changed), nfcs(["a.txt", "ünïcödé/新しい -x 'q'.txt", "out/model.bin"]))
            self.assertEqual(res.sent, 3)
            self.assertEqual(res.bytes, len(b"edited on gpu, longer\n") + 4 + 2000)
        blocked = dict(res.skipped_secret)
        self.assertIn(".env", blocked)
        self.assertIn("notes.txt", blocked)
        self.assertNotIn("BEGIN", repr(res))          # reasons only, never content
        # the staging folder is gone
        self.assertFalse(os.path.exists(os.path.join(self.local, ".lpc")))   # made for staging, empty: removed

    def test_pull_again_is_quiet_and_only_subset(self):
        self.assertTrue(self.push_all().ok)
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        if not self.no_sums():
            self.assertEqual(res.changed, [])
        self.put(self.rdir(), "a.txt", b"A2\n")
        self.put(self.rdir(), "sub dir/b c.txt", b"B2\n")
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=["sub dir/b c.txt"])
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.changed, ["sub dir/b c.txt"])
        self.assertEqual(self.get(self.local, "a.txt"), b"hello\n")

    def test_pull_never_writes_through_a_link(self):
        self.assertTrue(self.push_all().ok)
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(self.local, "linked"))
        self.put(self.rdir(), "linked/evil.txt", b"x")
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(os.listdir(outside), [])

    def test_mtimes_kept_both_ways(self):
        p = os.path.join(self.local, "a.txt")
        os.utime(p, (1600000000, 1600000000))
        self.assertTrue(self.push_all().ok)
        self.assertEqual(int(os.path.getmtime(os.path.join(self.rdir(), "a.txt"))), 1600000000)
        rp = self.put(self.rdir(), "new.txt", b"n")
        os.utime(rp, (1500000000, 1500000000))
        self.assertTrue(xfer.pull(self.r, self.local, "~/" + WEIRD_DIR).ok)
        self.assertEqual(int(os.path.getmtime(os.path.join(self.local, "new.txt"))), 1500000000)

    def test_pull_into_conflicts_root(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.rdir(), "sub dir/b c.txt", b"box copy\n")
        croot = os.path.join(self.local, ".lpc", "conflicts", "20270102-0300")
        res = xfer.pull(self.r, croot, "~/" + WEIRD_DIR, only=["sub dir/b c.txt"])
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.get(croot, "sub dir/b c.txt"), b"box copy\n")
        self.assertEqual(self.get(self.local, "sub dir/b c.txt"), b"spaces\n")
        self.assertEqual(self.tree(croot), {"sub dir/b c.txt"})

    def test_newline_and_dollar_names_on_box(self):
        self.assertTrue(self.push_all().ok)
        if os.name != "nt":                       # no newline in a Windows name (the fake box's disk is Windows there)
            self.put(self.rdir(), "bad\nname.txt", b"nl")
        self.put(self.rdir(), "$(touch PWNED).txt", b"d")
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.get(self.local, "$(touch PWNED).txt"), b"d")
        self.assertFalse(os.path.exists(os.path.join(self.local, "bad\nname.txt")))   # skipped (TODO: support)
        for d in (self.rroot, self.rdir(), self.local):
            self.assertFalse(os.path.exists(os.path.join(d, "PWNED")))

    def test_push_rechecks_secrets_right_before_sending(self):
        key = b"-----BEGIN " b"OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----\n"
        self.put(self.local, "config.py", b"# pasted by mistake\n" + key)
        self.put(self.local, "named.pem", key)
        sel = Sel(self.local, list(FILES) + ["config.py", "named.pem"])
        sel.with_secrets = ["named.pem"]          # the user named it with --with-secrets: it goes
        res = xfer.push(self.r, sel, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(set(dict(res.skipped_secret)), {"config.py"})
        self.assertNotIn("BEGIN", repr(res))
        self.assertFalse(os.path.exists(os.path.join(self.rdir(), "config.py")))
        self.assertTrue(os.path.exists(os.path.join(self.rdir(), "named.pem")))

    def test_links_push_inside_as_links_outside_skipped(self):
        # Windows resolves a relative link only with \\ in its target (how a Windows user makes one)
        os.symlink(os.path.join("..", "a.txt"), os.path.join(self.local, "sub dir", "rel-link.txt"))
        os.symlink(os.path.join(self.local, "a.txt"), os.path.join(self.local, "abs-link.txt"))
        outside = self.put(self.tmp, "outside.txt", b"o")
        os.symlink(os.path.relpath(outside, self.local), os.path.join(self.local, "out-link.txt"))
        res = xfer.push(self.r, Sel(self.local, list(FILES) + ["sub dir/rel-link.txt", "abs-link.txt", "out-link.txt"]),
                        "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        rl = os.path.join(self.rdir(), "sub dir", "rel-link.txt")
        if os.name != "nt":                       # Git Bash tar (the Windows fake box) cannot make the link; the push side is checked below
            self.assertTrue(os.path.islink(rl))
            self.assertEqual(os.readlink(rl), "../a.txt")
        self.assertEqual(dict(res.skipped_other), {"abs-link.txt": "link-outside", "out-link.txt": "link-outside"})
        self.assertFalse(os.path.lexists(os.path.join(self.rdir(), "abs-link.txt")))
        self.assertFalse(os.path.lexists(os.path.join(self.rdir(), "out-link.txt")))

    def test_links_pull_inside_only_never_over_files(self):
        if self.expect_method() == "tar":
            return                             # the tar pull writes regular files only (TestHostileTar)
        self.assertTrue(self.push_all().ok)
        os.symlink("a.txt", os.path.join(self.rdir(), "ok-link"))
        os.symlink("../../../etc/passwd", os.path.join(self.rdir(), "bad-link"))
        os.symlink("/etc/passwd", os.path.join(self.rdir(), "abs-link"))
        os.remove(os.path.join(self.rdir(), "sub dir", "b c.txt"))
        os.symlink("../a.txt", os.path.join(self.rdir(), "sub dir", "b c.txt"))   # a link where a local file is
        os.symlink("sub dir", os.path.join(self.rdir(), "dir-link"))
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(os.readlink(os.path.join(self.local, "ok-link")), "a.txt")
        for p in ("bad-link", "abs-link", "dir-link"):
            self.assertFalse(os.path.lexists(os.path.join(self.local, p)), p)
        self.assertFalse(os.path.islink(os.path.join(self.local, "sub dir", "b c.txt")))
        self.assertEqual(self.get(self.local, "sub dir/b c.txt"), b"spaces\n")
        self.assertIn("ok-link", res.changed)
        again = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertNotIn("ok-link", again.changed)

    def test_pulled_links_to_folders_or_nothing_are_skipped(self):
        if self.expect_method() == "tar":
            return                             # the tar pull writes regular files only (TestHostileTar)
        self.assertTrue(self.push_all().ok)
        os.makedirs(os.path.join(self.local, ".ssh"))
        os.symlink(".ssh", os.path.join(self.rdir(), "k"))
        os.symlink("sub dir", os.path.join(self.rdir(), "d"))
        os.symlink("nothing-here", os.path.join(self.rdir(), "dangling"))
        self.put(self.rdir(), "later.txt", b"L")
        os.symlink("later.txt", os.path.join(self.rdir(), "a-link-to-later"))   # its target comes in the same pull
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        for p in ("k", "d", "dangling"):
            self.assertFalse(os.path.lexists(os.path.join(self.local, p)), p)
        other, sec = dict(res.skipped_other), dict(res.skipped_secret)
        self.assertTrue(other.get("k") == "link-dir" or "k" in sec, (other, sec))
        self.assertEqual(other.get("d"), "link-dir")
        self.assertEqual(other.get("dangling"), "link-dangling")
        self.assertEqual(os.readlink(os.path.join(self.local, "a-link-to-later")), "later.txt")

    def test_tar_push_never_follows_a_link_swapped_in(self):
        if self.expect_method() != "tar":
            return
        real = self.put(self.tmp, "outside-key", b"-----BEGIN " b"OPENSSH PRIVATE KEY-----\nzz\n-----END OPENSSH PRIVATE KEY-----\n")
        orig = xfer._push_list

        def swapped(root, sel):                # the check sees a plain file; then it becomes a link before the send
            out = orig(root, sel)
            p = os.path.join(self.local, "a.txt")
            os.remove(p)
            os.symlink(real, p)
            return out
        xfer._push_list = swapped
        try:
            res = self.push_all()
        finally:
            xfer._push_list = orig
        self.assertTrue(res.ok, res.error)
        self.assertEqual(dict(res.skipped_other).get("a.txt"), "not-a-file")
        self.assertFalse(os.path.lexists(os.path.join(self.rdir(), "a.txt")))

    def test_tar_push_rescans_the_bytes_it_sends(self):
        if self.expect_method() != "tar":
            return
        orig = xfer._push_list

        def pasted(root, sel):                 # a key is pasted in after the push-time check
            out = orig(root, sel)
            self.put(self.local, "a.txt", b"-----BEGIN " b"OPENSSH PRIVATE KEY-----\nzz\n-----END OPENSSH PRIVATE KEY-----\n")
            return out
        xfer._push_list = pasted
        try:
            res = self.push_all()
        finally:
            xfer._push_list = orig
        self.assertTrue(res.ok, res.error)
        self.assertIn("a.txt", dict(res.skipped_secret))
        self.assertFalse(os.path.exists(os.path.join(self.rdir(), "a.txt")))

    def test_pull_into_missing_root_leaves_no_lpc(self):
        self.assertTrue(self.push_all().ok)
        croot = os.path.join(self.local, ".lpc", "conflicts", "ts1")
        self.assertTrue(xfer.pull(self.r, croot, "~/" + WEIRD_DIR, only=["a.txt"]).ok)
        self.assertEqual(os.listdir(croot), ["a.txt"])

    def test_pull_missing_remote_dir_is_empty_ok(self):
        res = xfer.pull(self.r, self.local, "~/never-made")
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.changed, [])


@unittest.skipUnless(HAVE_RSYNC, "needs rsync >= 3 on this machine")
class RsyncBoth(Base, unittest.TestCase):
    RSYNC = shutil.which("rsync") if (shutil.which("rsync") and remote_mod._rsync_usable([shutil.which("rsync")])) \
        else "/opt/homebrew/bin/rsync"

    def test_rsync_argv_flags(self):
        rec = os.path.join(self.tmp, "rsync.argv")
        shim = os.path.join(self.tmp, "rsync_rec.py")
        with open(shim, "w") as f:
            f.write("import json,os,sys,subprocess\nif '--version' not in sys.argv:\n"
                    "    open(%r,'a').write(json.dumps(sys.argv[1:])+'\\n')\n"
                    "sys.exit(subprocess.call([%r]+sys.argv[1:]))\n" % (rec, self.RSYNC))
        os.environ["LPC_RSYNC"] = json.dumps([sys.executable, shim])
        self.assertTrue(self.push_all().ok)
        with open(rec) as f:
            argv = json.loads(f.readline())
        for flag in ("-a", "--no-owner", "--no-group", "-s", "--from0", "-e"):
            self.assertIn(flag, argv)
        self.assertTrue(any(a.startswith("--files-from=") for a in argv))
        self.assertFalse(any(a.startswith("--delete") for a in argv))
        e = shlex.split(argv[argv.index("-e") + 1])
        self.assertIn("BatchMode=yes", e)
        self.assertIn("2222", e)
        self.assertTrue(argv[-1].startswith("root@box.example:./"))


    def _sessions(self, fn):
        if os.path.exists(self.sshlog):
            os.remove(self.sshlog)
        out = fn()
        return out, len(self.calls())

    def test_second_push_and_pull_only_are_one_session_each(self):
        self.assertTrue(self.push_all().ok)
        res, n = self._sessions(self.push_all)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(n, 1, self.calls())           # rsync's own ssh only: the probe is cached
        self.put(self.rdir(), "sub dir/b c.txt", b"box edit\n")
        res, n = self._sessions(lambda: xfer.pull(self.r, self.local, "~/" + WEIRD_DIR,
                                                  only=["sub dir/b c.txt", "gone-from-box.txt"]))
        self.assertTrue(res.ok, res.error)
        self.assertEqual(n, 1, self.calls())           # no find round trip
        self.assertEqual(res.changed, ["sub dir/b c.txt"])

    def test_pull_only_keeps_every_gate(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.local, ".env", b"LOCAL=1\n")
        self.put(self.rdir(), ".env", b"REMOTE=1\n")
        self.put(self.rdir(), ".git/config", b"[x]\n")
        self.put(self.rdir(), "node_modules/m/i.js", b"x")
        self.put(self.rdir(), "hidden.txt", b"-----BEGIN " b"OPENSSH PRIVATE KEY-----\nq\n-----END OPENSSH PRIVATE KEY-----\n")
        os.makedirs(os.path.join(self.local, ".ssh"))
        os.symlink(".ssh", os.path.join(self.rdir(), "k"))
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR,
                        only=[".env", ".git/config", "node_modules/m/i.js", "hidden.txt", "k", "../escape", "/etc/passwd"])
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.get(self.local, ".env"), b"LOCAL=1\n")
        for p in (".git/config", "node_modules/m/i.js", "hidden.txt", "k"):
            self.assertFalse(os.path.lexists(os.path.join(self.local, *p.split("/"))), p)
        self.assertEqual(res.changed, [])

    def test_pull_only_with_an_old_rsync_on_the_box(self):
        shim = os.path.join(self.tmp, "old_box_rsync.py")
        with open(shim, "w") as f:       # the box's rsync 3.0 does not know --ignore-missing-args
            f.write("import sys,subprocess\nif '--ignore-missing-args' in sys.argv:\n"
                    "    sys.stderr.write('rsync: on remote machine: --ignore-missing-args: unknown option\\n'); sys.exit(1)\n"
                    "sys.exit(subprocess.call([%r]+sys.argv[1:]))\n" % self.RSYNC)
        os.environ["LPC_RSYNC"] = json.dumps([sys.executable, shim])
        self.assertTrue(self.push_all().ok)
        self.put(self.rdir(), "a.txt", b"A3\n")
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=["a.txt", "gone-from-box.txt"])
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.changed, ["a.txt"])
        self.assertIs(self.r._caps.get("ima"), False)

    def test_failed_push_forgets_the_probe(self):
        self.assertTrue(self.push_all().ok)
        self.assertIn("~/" + WEIRD_DIR, self.r._caps["dirs"])
        os.environ["FAKE_SSH_PROXY"] = "1"
        self.assertFalse(self.push_all().ok)
        self.assertNotIn("~/" + WEIRD_DIR, self.r._caps.get("dirs", set()))
        del os.environ["FAKE_SSH_PROXY"]
        self.assertTrue(self.push_all().ok)


class TarNoLocalRsync(Base, unittest.TestCase):
    RSYNC = None
    LOCAL_PATH_EMPTY = True               # like Windows: no rsync, no tar binary locally; python tarfile does it


@unittest.skipUnless(HAVE_RSYNC, "needs rsync >= 3 on this machine")
class TarNoBoxRsync(Base, unittest.TestCase):
    RSYNC = RsyncBoth.RSYNC
    REMOTE_DROP = ("rsync",)

    def test_box_rsync_checked_once(self):
        self.assertTrue(self.push_all().ok)
        self.assertTrue(xfer.pull(self.r, self.local, "~/" + WEIRD_DIR).ok)
        cmds = [c[-1] for c in self.calls()]
        self.assertEqual(sum("command -v rsync" in c for c in cmds), 1)
        self.assertFalse(any("rsync --server" in c for c in cmds))


class TarNoBoxSha(Base, unittest.TestCase):
    RSYNC = None
    REMOTE_DROP = ("rsync", "sha256sum")


sys.path.insert(0, os.path.join(ROOT, "tests"))
import gpulink_fakes as gf  # noqa: E402  (M17-testkit)


class WithTestkit(unittest.TestCase):
    def roundtrip(self, emulate):
        kit = gf.Kit()
        self.addCleanup(kit.close)
        if emulate:
            os.environ["LPC_FAKE_RSYNC"] = "emulate"      # the Windows path: no usable rsync, tar over ssh
        src = gf.make_tree(kit.tmp("my proj"), {"a.py": "print(1)", "-d": {"b c.txt": "x"}, ".env": "K=1"})
        r = Remote.from_rec(kit.rec())
        self.addCleanup(r.close)
        res = xfer.push(r, Sel(src, ["a.py", "-d/b c.txt"]), "~/my proj")
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.method, "tar" if emulate else "rsync")
        self.assertEqual((res.sent, res.bytes), (2, 9))
        self.assertEqual(gf.read_remote("my proj/a.py"), "print(1)")
        box = os.path.join(os.environ[gf.ENV_ROOT], "my proj")
        with open(os.path.join(box, "new.txt"), "w") as f:
            f.write("n")
        with open(os.path.join(box, ".env"), "w") as f:
            f.write("K=box")
        res = xfer.pull(r, src, "~/my proj")
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.changed, ["new.txt"])
        with open(os.path.join(src, ".env")) as f:
            self.assertEqual(f.read(), "K=1")
        kit.recorder.assert_never(self, ".env")

    @unittest.skipUnless(HAVE_RSYNC, "needs rsync >= 3 on this machine")
    def test_rsync(self):
        self.roundtrip(False)

    def test_tar(self):
        self.roundtrip(True)


class TarBusybox(Base, unittest.TestCase):
    """no rsync and a tar without --null/-T on the box: a clear error."""
    RSYNC = None
    REMOTE_DROP = ("rsync", "tar")

    def test_clear_error(self):
        for res in (self.push_all(), xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)):
            self.assertFalse(res.ok)
            self.assertEqual(res.error, xfer.NO_TOOLS_MSG)

    # the shared tests all need a working transfer
    test_pull_missing_remote_dir_is_empty_ok = None
    test_push_exact_files_weird_names = test_push_again_sends_nothing_and_changes_one = None
    test_push_no_delete_by_default_and_delete_keeps_box_secrets = test_push_ignores_paths_outside_root = None
    test_pull_brings_changes_never_secrets = test_pull_again_is_quiet_and_only_subset = None
    test_pull_never_writes_through_a_link = test_mtimes_kept_both_ways = test_pull_into_conflicts_root = None
    test_newline_and_dollar_names_on_box = test_push_rechecks_secrets_right_before_sending = None
    test_links_push_inside_as_links_outside_skipped = test_links_pull_inside_only_never_over_files = None
    test_pull_into_missing_root_leaves_no_lpc = test_pulled_links_to_folders_or_nothing_are_skipped = None
    test_tar_push_never_follows_a_link_swapped_in = test_tar_push_rescans_the_bytes_it_sends = None


class ProxySsh(Base, unittest.TestCase):
    """the provider's ssh proxy runs no commands (RunPod's proxy): a clear error."""
    RSYNC = None

    def setUp(self):
        super().setUp()
        os.environ["FAKE_SSH_PROXY"] = "1"

    def test_proxy_message(self):
        for res in (self.push_all(), xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)):
            self.assertFalse(res.ok)
            self.assertEqual(res.error, xfer.PROXY_MSG)

    test_push_exact_files_weird_names = test_push_again_sends_nothing_and_changes_one = None
    test_push_no_delete_by_default_and_delete_keeps_box_secrets = test_push_ignores_paths_outside_root = None
    test_pull_brings_changes_never_secrets = test_pull_again_is_quiet_and_only_subset = None
    test_pull_never_writes_through_a_link = test_mtimes_kept_both_ways = test_pull_into_conflicts_root = None
    test_newline_and_dollar_names_on_box = test_push_rechecks_secrets_right_before_sending = None
    test_links_push_inside_as_links_outside_skipped = test_links_pull_inside_only_never_over_files = None
    test_pull_into_missing_root_leaves_no_lpc = test_pulled_links_to_folders_or_nothing_are_skipped = None
    test_tar_push_never_follows_a_link_swapped_in = test_tar_push_rescans_the_bytes_it_sends = None
    test_pull_missing_remote_dir_is_empty_ok = None


# ---------------------------------------------------------------- hostile tar streams (the box makes the tar a pull reads)

def _hdr(name, size=0, typ=b"0", linkname=b"", mode=0o644, fix_checksum=True, raw_size=None):
    """one ustar header block (name <= 100 bytes)."""
    h = bytearray(512)
    nb = name.encode() if isinstance(name, str) else name
    h[0:len(nb)] = nb
    h[100:108] = b"%07o\0" % mode
    h[108:116] = b"0000000\0"
    h[116:124] = b"0000000\0"
    h[124:136] = raw_size if raw_size is not None else b"%011o\0" % size
    h[136:148] = b"%011o\0" % 1600000000
    h[156:157] = typ
    h[157:157 + len(linkname)] = linkname
    h[257:263] = b"ustar\0"
    h[263:265] = b"00"
    h[148:156] = b" " * 8
    if fix_checksum:
        h[148:156] = b"%06o\0 " % sum(h)
    return bytes(h)


def _member(name, data=b"", typ=b"0", **kw):
    pad = (-len(data)) % 512
    return _hdr(name, size=len(data), typ=typ, **kw) + data + b"\0" * pad


def _pax(records, name="PaxHeader"):
    body = b""
    for k, v in records.items():
        rec = b" %s=%s\n" % (k.encode(), v)
        n = len(rec) + 1
        while len(str(n).encode()) + len(rec) != n:
            n = len(str(n).encode()) + len(rec)
        body += str(n).encode() + rec
    return _member(name, body, typ=b"x")


END = b"\0" * 1024


class TestHostileTar(unittest.TestCase):
    """xfer.extract_tar on attacker-made streams: nothing outside staging is touched, nothing unrequested lands."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-xfer-test-")
        self.stage = os.path.join(self.tmp, "proj", ".lpc", "pull-x")
        os.makedirs(self.stage)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".ssh"))
        with open(os.path.join(self.home, ".ssh", "authorized_keys"), "w") as f:
            f.write("mine\n")
        self.local = os.path.join(self.tmp, "proj", "keep.txt")
        with open(self.local, "w") as f:
            f.write("local\n")
        self.before = self.snapshot()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def snapshot(self):
        out = {}
        for d, dirs, fs in os.walk(self.tmp):
            for n in dirs + fs:
                p = os.path.join(d, n)
                if p == self.stage or p.startswith(self.stage + os.sep):
                    continue                  # staging is ours to fill
                st = os.lstat(p)
                out[p] = (st.st_mode, st.st_size, st.st_mtime_ns, os.readlink(p) if os.path.islink(p) else None)
        return out

    def run_tar(self, stream, wanted, **kw):
        import io
        return xfer.extract_tar(io.BytesIO(stream), self.stage, set(wanted), **kw)

    def staged(self):
        out = set()
        for d, dirs, fs in os.walk(self.stage):
            for n in dirs + fs:
                p = os.path.join(d, n)
                if os.path.islink(p) or not os.path.isdir(p):
                    out.add(os.path.relpath(p, self.stage).replace(os.sep, "/"))
        return out

    def assert_outside_untouched(self):
        self.assertEqual(self.snapshot(), self.before)

    def assert_rejected(self, stream, wanted):
        with self.assertRaises(xfer.XferError):
            self.run_tar(stream, wanted)
        self.assert_outside_untouched()

    def test_good_stream_with_pax_and_longname(self):
        long = "d/" + "x" * 150 + ".txt"
        stream = (_member("./a.txt", b"hello") + _pax({"path": "ünï/ファイル.txt".encode()}) + _member("ignored", b"u")
                  + _member("././@LongLink", long.encode() + b"\0", typ=b"L") + _member("trunc", b"L") + END)
        got = self.run_tar(stream, ["a.txt", "ünï/ファイル.txt", long])
        self.assertEqual(sorted(got), sorted(["a.txt", "ünï/ファイル.txt", long]))
        with open(os.path.join(self.stage, "a.txt"), "rb") as f:
            self.assertEqual(f.read(), b"hello")
        self.assert_outside_untouched()

    def test_symlink_to_home_ssh_is_never_made(self):
        stream = (_member("k", typ=b"2", linkname=os.path.join(self.home, ".ssh").encode())
                  + _member("k2", typ=b"2", linkname=b"../../../home/.ssh") + END)
        self.assertEqual(self.run_tar(stream, ["k", "k2"]), [])
        self.assertEqual(self.staged(), set())
        self.assert_outside_untouched()

    def test_symlink_then_write_through_it(self):
        stream = (_member("k", typ=b"2", linkname=os.path.join(self.home, ".ssh").encode())
                  + _member("k/authorized_keys", b"box key\n") + END)
        got = self.run_tar(stream, ["k", "k/authorized_keys"])
        self.assertEqual(got, ["k/authorized_keys"])               # a plain file inside staging, not through a link
        self.assertFalse(os.path.islink(os.path.join(self.stage, "k")))
        self.assert_outside_untouched()

    def test_hardlink_to_a_local_file(self):
        stream = _member("h", typ=b"1", linkname=self.local.encode()) + _member("h2", typ=b"1", linkname=b"../keep.txt") + END
        self.assertEqual(self.run_tar(stream, ["h", "h2"]), [])
        self.assertEqual(self.staged(), set())
        self.assert_outside_untouched()

    def test_dotdot_escape(self):
        self.assert_rejected(_member("../escape.txt", b"x") + END, ["../escape.txt", "escape.txt"])
        self.assert_rejected(_member("a/../../escape.txt", b"x") + END, ["a/../../escape.txt"])
        self.assert_rejected(_pax({"path": b"../../keep.txt"}) + _member("ok.txt", b"x") + END, ["ok.txt"])

    def test_absolute_name(self):
        self.assert_rejected(_member("/etc/x", b"x") + END, ["etc/x", "/etc/x"])
        self.assert_rejected(_member(self.local, b"x") + END, [self.local.lstrip("/")])

    def test_unrequested_env_member(self):
        self.assert_rejected(_member("a.txt", b"a") + _member(".env", b"TOKEN=1\n") + END, ["a.txt"])
        self.assertFalse(os.path.exists(os.path.join(self.stage, ".env")))

    def test_oversized_member_by_header(self):
        with self.assertRaises(xfer.XferError):
            self.run_tar(_member("big.bin", b"x" * 2000) + END, ["big.bin"], max_file=1000)
        self.assert_outside_untouched()

    def test_oversized_total(self):
        stream = b"".join(_member("f%d" % i, b"y" * 600) for i in range(5)) + END
        with self.assertRaises(xfer.XferError):
            self.run_tar(stream, ["f%d" % i for i in range(5)], max_total=2000)
        self.assert_outside_untouched()

    def test_header_lies_about_size(self):
        # says 10 bytes, sends 5000: the extra is read as the next header and fails its checksum
        lie_small = _hdr("a.txt", size=10) + b"z" * 5000 + END
        self.assert_rejected(lie_small, ["a.txt"])
        # says 1 GB, the stream ends after 100 bytes
        lie_big = _hdr("b.txt", size=1 << 30) + b"z" * 100
        self.assert_rejected(lie_big, ["b.txt"])
        # a pax size that lies past the cap; a base-256 size of 2**85
        self.assert_rejected(_pax({"size": b"99999999999999"}) + _member("c.txt", b"c") + END, ["c.txt"])
        self.assert_rejected(_hdr("d.txt", raw_size=b"\x80" + (1 << 85).to_bytes(11, "big")) + END, ["d.txt"])

    def test_oversized_meta_headers(self):
        self.assert_rejected(_hdr("h", size=10 << 20, typ=b"x") + END, ["a"])
        self.assert_rejected(_hdr("h", size=10 << 20, typ=b"L") + END, ["a"])

    def test_duplicate_name(self):
        self.assert_rejected(_member("a.txt", b"one") + _member("./a.txt", b"two") + END, ["a.txt"])

    def test_fifo_device_dir_members(self):
        stream = (_member("fifo", typ=b"6") + _member("chr", typ=b"3") + _member("blk", typ=b"4") + _member("dir/", typ=b"5")
                  + _member("dir/f.txt", b"f") + END)
        got = self.run_tar(stream, ["fifo", "chr", "blk", "dir", "dir/f.txt"])
        self.assertEqual(got, ["dir/f.txt"])
        self.assertEqual(self.staged(), {"dir/f.txt"})
        self.assert_outside_untouched()

    def test_huge_number_of_members(self):
        stream = b"".join(_hdr("junk%06d" % i, typ=b"5") for i in range(5000)) + END
        self.assert_rejected(stream, ["a.txt"])

    def test_bad_checksum_and_garbage(self):
        self.assert_rejected(_hdr("a.txt", size=1, fix_checksum=False) + b"a" + b"\0" * 511 + END, ["a.txt"])
        self.assert_rejected(os.urandom(4096), ["a.txt"])

    def test_setuid_mode_is_dropped(self):
        got = self.run_tar(_member("s.sh", b"#!/bin/sh\n", mode=0o6777) + END, ["s.sh"])
        self.assertEqual(got, ["s.sh"])
        if not sys.platform.startswith("win"):
            self.assertEqual(os.stat(os.path.join(self.stage, "s.sh")).st_mode & 0o7777, 0o755)


class HostileTarOverSsh(Base, unittest.TestCase):
    """the whole pull with a box whose tar is hostile: it fails cleanly, nothing lands, the stage is gone."""
    RSYNC = None
    REMOTE_DROP = ("rsync",)
    NT_OK = False                             # a shim tar on the box; the parser itself runs on Windows in TestHostileTar

    def test_hostile_box_tar(self):
        self.assertTrue(self.push_all().ok)
        import base64
        evil = base64.b64encode(_member("a.txt", b"new") + _member(".env", b"T=1\n") + END).decode()
        rbin = os.path.join(self.tmp, "rbin")
        real_tar = shutil.which("tar", path="/usr/bin:/bin")
        os.remove(os.path.join(rbin, "tar"))
        with open(os.path.join(rbin, "tar"), "w") as f:
            f.write("#!/bin/sh\ncase \"$*\" in *' -c '*|-c*) cat >/dev/null; echo %s | base64 -d; exit 0;; esac\n"
                    "exec %s \"$@\"\n" % (evil, real_tar))
        os.chmod(os.path.join(rbin, "tar"), 0o755)
        self.put(self.rdir(), "a.txt", b"box edit\n")
        before = self.get(self.local, "a.txt")
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=["a.txt"])
        self.assertFalse(res.ok)
        self.assertIn("bad tar stream", res.error)
        self.assertEqual(self.get(self.local, "a.txt"), before)
        self.assertFalse(os.path.exists(os.path.join(self.local, ".env.box")))
        with open(os.path.join(self.local, ".env"), "rb") as f:
            self.assertEqual(f.read(), LOCAL_ONLY[".env"])
        self.assertFalse(os.path.exists(os.path.join(self.local, ".lpc")))

    # the shared tests do not apply with a hostile tar on the box
    test_push_exact_files_weird_names = None
    test_push_again_sends_nothing_and_changes_one = None
    test_push_no_delete_by_default_and_delete_keeps_box_secrets = None
    test_push_ignores_paths_outside_root = None
    test_pull_brings_changes_never_secrets = None
    test_pull_again_is_quiet_and_only_subset = None
    test_pull_never_writes_through_a_link = None
    test_mtimes_kept_both_ways = None
    test_pull_into_conflicts_root = None
    test_newline_and_dollar_names_on_box = None
    test_push_rechecks_secrets_right_before_sending = None
    test_links_push_inside_as_links_outside_skipped = None
    test_links_pull_inside_only_never_over_files = None
    test_pull_into_missing_root_leaves_no_lpc = None
    test_pulled_links_to_folders_or_nothing_are_skipped = None
    test_tar_push_never_follows_a_link_swapped_in = None
    test_tar_push_rescans_the_bytes_it_sends = None
    test_pull_missing_remote_dir_is_empty_ok = None


class TarPullBudgets(Base, unittest.TestCase):
    """prefer="tar" event pulls are capped tight (8 MB / 4 MB per file by default); the plain tar fallback is not."""
    RSYNC = None
    REMOTE_DROP = ("rsync",)

    def test_event_pull_over_budget_aborts_nothing_settled(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.rdir(), "a.txt", b"small box edit\n")
        self.put(self.rdir(), "big.bin", os.urandom(9 << 20))
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=["a.txt", "big.bin"], prefer="tar")
        self.assertFalse(res.ok)
        self.assertIn("bad tar stream", res.error)
        self.assertEqual(res.changed, [])
        self.assertEqual(self.get(self.local, "a.txt"), b"hello\n")
        self.assertFalse(os.path.exists(os.path.join(self.local, "big.bin")))
        self.assertFalse(os.path.exists(os.path.join(self.local, ".lpc")))

    def test_event_pull_total_over_budget(self):
        self.assertTrue(self.push_all().ok)
        names = ["p%d.bin" % i for i in range(3)]
        for n in names:                        # 3 x 3 MB: each under 4 MB, together over 8 MB
            self.put(self.rdir(), n, os.urandom(3 << 20))
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=names, prefer="tar")
        self.assertFalse(res.ok)
        self.assertIn("bad tar stream", res.error)
        self.assertEqual(res.changed, [])

    def test_event_pull_caller_budget(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.rdir(), "a.txt", b"x" * 5000)
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=["a.txt"], prefer="tar", max_bytes=1000)
        self.assertFalse(res.ok)
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=["a.txt"], prefer="tar", max_bytes=10000)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.changed, ["a.txt"])

    def test_small_event_pull_ok(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.rdir(), "a.txt", b"box edit\n")
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR, only=["a.txt"], prefer="tar")
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.changed, ["a.txt"])

    def test_fallback_full_pull_takes_a_10mb_file(self):
        self.assertTrue(self.push_all().ok)
        data = os.urandom(10 << 20)
        self.put(self.rdir(), "model.bin", data)
        res = xfer.pull(self.r, self.local, "~/" + WEIRD_DIR)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.method, "tar")
        self.assertIn("model.bin", res.changed)
        self.assertEqual(self.get(self.local, "model.bin"), data)

class RemoteArgv(unittest.TestCase):
    def setUp(self):
        self.env0 = dict(os.environ)
        self.tmp = tempfile.mkdtemp(prefix="lpc-xfer-test-")
        os.makedirs(os.path.join(self.tmp, "ssh"))
        for n in ("id_ed25519", "id_ed25519.pub"):
            with open(os.path.join(self.tmp, "ssh", n), "w") as f:
                f.write("x\n")
        os.environ["LP_HOME"] = self.tmp
        os.environ["LPC_SSH"] = json.dumps(["/usr/bin/ssh"])

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env0)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_from_rec_and_argv(self):
        r = Remote.from_rec({"id": "gpu-1", "conn": {"host": "1.2.3.4", "port": 40022, "user": "root"}})
        a = r.ssh_argv("echo hi")
        self.assertEqual(a[0], "/usr/bin/ssh")
        self.assertEqual(a[1], "-T")
        self.assertEqual(a[-2:], ["root@1.2.3.4", "echo hi"])
        self.assertIn("BatchMode=yes", a)
        self.assertEqual(r.ssh_argv(tty=True, batch=False)[1], "-t")
        self.assertNotIn("BatchMode=yes", r.ssh_argv(batch=False))
        self.assertEqual(r.target("~/x y"), "root@1.2.3.4:./x y")
        self.assertEqual(r.target("-d"), "root@1.2.3.4:./-d")
        self.assertEqual(r.target("/abs/p"), "root@1.2.3.4:/abs/p")
        e = shlex.split(r.rsync_e())
        self.assertEqual(e[0], "/usr/bin/ssh")
        self.assertNotIn("root@1.2.3.4", e)
        self.assertEqual(e[e.index("-p") + 1], "40022")

    def test_controlmaster_and_close(self):
        r = Remote(rid="gpu-cm", conn={"host": "h.example", "user": "root"})
        a = r.ssh_argv("true")
        cp = [x for x in a if x.startswith("ControlPath=")]
        if os.name == "nt":                       # Windows OpenSSH has no ControlMaster: no sharing options at all
            self.assertFalse(cp)
            self.assertFalse([x for x in a if x.startswith("ControlMaster")])
            r.close()
            return
        self.assertIn("ControlMaster=auto", a)
        self.assertIn("ControlPersist=60", a)
        self.assertEqual(len(cp), 1)
        self.assertIn("ControlPath=", r.rsync_e())
        log = os.path.join(self.tmp, "close.log")
        fake = os.path.join(self.tmp, "s.py")
        with open(fake, "w") as f:
            f.write("import sys,json\nopen(%r,'a').write(json.dumps(sys.argv[1:]))\n" % log)
        os.environ["LPC_SSH"] = json.dumps([sys.executable, fake])
        r.close()
        with open(log) as f:
            argv = json.loads(f.read())
        self.assertEqual(argv[-3:], ["-O", "exit", "root@h.example"])
        self.assertIn(cp[0], argv)

    def test_bad_host_user_rejected(self):
        for conn in ({"host": "-oProxyCommand=x", "user": "root"}, {"host": "a b", "user": "root"},
                     {"host": "h", "user": "a@b"}, {"host": "h", "user": "-l"}):
            with self.assertRaises(ValueError):
                Remote(rid="gpu-x", conn=conn).ssh_argv("true")

    def test_ipv6_and_key_path_with_spaces(self):
        sp = os.path.join(self.tmp, "a dir 'q'")
        shutil.copytree(os.path.join(self.tmp, "ssh"), os.path.join(sp, "ssh"))
        os.environ["LP_HOME"] = sp
        r = Remote(rid="gpu-2", conn={"host": "2001:db8::1", "user": "u"})
        self.assertEqual(r.target("d"), "u@[2001:db8::1]:./d")
        e = shlex.split(r.rsync_e())
        self.assertIn(os.path.join(sp, "ssh", "id_ed25519"), e)

    @unittest.skipUnless(BOX_SH, "needs a POSIX sh")
    def test_shell_path_quotes(self):
        env = {"HOME": "/h"}
        if os.name == "nt":                       # Git Bash's sh needs SYSTEMROOT
            env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
        for p in ("~/my 'proj' \"x\" -d ü", "plain", "-x", "~"):
            w = remote_mod.shell_path(p)
            out = subprocess.run([BOX_SH, "-c", "printf '%s' " + w], env=env, capture_output=True,
                                 encoding="utf-8").stdout
            want = "/h" if p == "~" else "/h/" + (p[2:] if p.startswith("~/") else p)
            self.assertEqual(out, want)

    def test_rsync_bin_hook(self):
        os.environ["LPC_RSYNC"] = "none"
        self.assertIsNone(remote_mod.rsync_bin())
        os.environ["LPC_RSYNC"] = os.path.join(self.tmp, "no-such-rsync")
        self.assertIsNone(remote_mod.rsync_bin())
        fake = os.path.join(self.tmp, "r.py")
        with open(fake, "w") as f:
            f.write("print('rsync  version 3.2.7  protocol version 31')\n")
        os.environ["LPC_RSYNC"] = json.dumps([sys.executable, fake])
        self.assertEqual(remote_mod.rsync_bin(), [sys.executable, fake])
        old = os.path.join(self.tmp, "o.py")
        with open(old, "w") as f:
            f.write("print('openrsync: protocol version 29')\n")
        os.environ["LPC_RSYNC"] = json.dumps([sys.executable, old])
        self.assertIsNone(remote_mod.rsync_bin())


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(os.name == "nt", "no ControlMaster on Windows")
class ControlPathTest(unittest.TestCase):
    """e2e (macOS, LP_HOME under a deep $TMPDIR): the mux socket path went past 104 bytes and every ssh failed"""

    def setUp(self):
        from unittest import mock
        remote_mod._CM_DIR.clear()
        self.addCleanup(remote_mod._CM_DIR.clear)
        home = tempfile.mkdtemp(prefix="lp-cm-")                 # never the real ~/.logicpacks (keys.opts makes a key)
        self.addCleanup(shutil.rmtree, home, True)
        env = mock.patch.dict(os.environ, {"LP_HOME": os.path.join(home, "lp")})
        env.start()
        self.addCleanup(env.stop)

    def _remote(self):
        return Remote.from_rec(gf.make_rec())

    def test_short_home_keeps_the_socket_in_the_lpc_ssh_dir(self):
        from unittest import mock
        with mock.patch.object(remote_mod.keys, "ssh_dir", return_value="/h/.logicpacks/ssh"):
            self.assertTrue(self._remote().control_path().startswith("/h/.logicpacks/ssh/cm-"))

    def test_long_home_falls_back_to_a_private_tmp_dir(self):
        from unittest import mock
        with mock.patch.object(remote_mod.keys, "ssh_dir", return_value="/" + "d" * 120 + "/ssh"):
            r = self._remote()
            cp = r.control_path()
            self.assertEqual(os.path.dirname(cp), "/tmp/lpc-%d" % os.getuid())
            self.assertLessEqual(len(cp), Remote.CM_MAX)
            st = os.lstat(os.path.dirname(cp))
            self.assertEqual((st.st_uid, st.st_mode & 0o077), (os.getuid(), 0))
            self.assertIn("ControlPath=" + cp, r._mux())

    def _hostile(self, st_for_shared):
        """/tmp/lpc-<uid> pre-created by someone else (lstat answers st_for_shared for it): a private mkdtemp is used"""
        from unittest import mock
        shared = "/tmp/lpc-%d" % os.getuid()
        real_lstat = os.lstat

        def lstat(p, *a, **k):
            return st_for_shared if p == shared else real_lstat(p, *a, **k)
        with mock.patch.object(remote_mod.keys, "ssh_dir", return_value="/" + "d" * 120 + "/ssh"), \
                mock.patch.object(remote_mod.os, "lstat", lstat):
            r = self._remote()
            cp = r.control_path()
            mux = r._mux()
        self.assertTrue(cp and not cp.startswith(shared + "/"), cp)
        d = os.path.dirname(cp)
        self.addCleanup(os.rmdir, d)
        st = os.lstat(d)
        self.assertEqual((st.st_uid, st.st_mode & 0o077), (os.getuid(), 0))
        self.assertIn("ControlPath=" + cp, mux)

    def test_shared_dir_that_is_a_symlink_is_not_used(self):
        self._hostile(os.stat_result((0o120777, 0, 0, 0, os.getuid(), 0, 0, 0, 0, 0)))

    def test_shared_dir_of_another_user_is_not_used(self):
        self._hostile(os.stat_result((0o40700, 0, 0, 0, os.getuid() + 1, 0, 0, 0, 0, 0)))

    def test_shared_dir_open_to_others_is_not_used(self):
        self._hostile(os.stat_result((0o40777, 0, 0, 0, os.getuid(), 0, 0, 0, 0, 0)))
