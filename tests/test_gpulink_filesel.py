"""lp.gpurent.link.filesel: which files may leave for a rented GPU (.gitignore/.lpcignore, defaults, secret denylist, links, odd names).

No network. Every tree is a throwaway temp folder. Key-shaped strings are built at run time so this file itself holds no key.
"""
import os
import random
import socket
import string
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import secretpat  # noqa: E402
from lp.gpurent.link import filesel  # noqa: E402
from lp.gpurent.link.filesel import Matcher, Selection, ignored, is_secret, parse_line, pull_reason, select  # noqa: E402

_rng = random.Random(1707)


def _rand(n, alphabet=string.ascii_letters + string.digits):
    while True:
        s = "".join(_rng.choice(alphabet) for _ in range(n))
        if not secretpat.PLACEHOLDER.search(s):
            return s


def gh_token():
    return "gh" + "p_" + _rand(36)


def aws_key():
    return "AK" + "IA" + _rand(16, string.ascii_uppercase + string.digits)


def pem_block():
    return "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAA\n-----END OPENSSH PRIVATE KEY-----\n"



def nt_bad(rel):
    """a name NTFS cannot hold as written (control chars, <>:"|?*\\, a part ending in a space or dot): such cases are
    left out on Windows, where nobody can create them (the pure-name checks still cover them)."""
    return os.name == "nt" and (any(ord(c) < 32 or c in '<>:"|?*\\' for c in rel)
                                or any(x != x.rstrip(" .") for x in rel.split("/")))


class Tree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-filesel-")
        self.root = os.path.join(self.tmp, "proj")
        os.mkdir(self.root)

    def tearDown(self):
        import shutil
        for d, dirs, files in os.walk(self.tmp):
            for x in dirs + files:
                try:
                    os.chmod(os.path.join(d, x), 0o700, follow_symlinks=False)
                except (OSError, NotImplementedError):
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def w(self, rel, data="x\n", base=None):
        p = os.path.join(base or self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
        return p

    def sel(self, **kw):
        return select(self.root, **kw)

    def files(self, **kw):
        return self.sel(**kw).files


class GitignoreSemantics(Tree):
    def test_basic_patterns(self):
        self.w(".gitignore", "# comment\n\n*.log\nbuild/\n/top.txt\ndocs/gen\n")
        for rel in ("a.log", "sub/b.log", "build/out.bin", "sub/build/x", "top.txt", "sub/top.txt", "docs/gen/x.md",
                    "sub/docs/gen/y.md", "keep.py", "build", "docs/readme.md"):
            if rel == "build":
                continue
            self.w(rel)
        self.w("sub/build.txt")
        got = set(self.files())
        self.assertEqual(got, {".gitignore", "sub/top.txt", "sub/docs/gen/y.md", "keep.py", "docs/readme.md", "sub/build.txt"})

    def test_dir_only_pattern_does_not_match_a_file(self):
        self.w(".gitignore", "cache/\n")
        self.w("cache")                          # a file called cache
        self.w("x/cache/y")                      # a folder called cache
        self.assertEqual(set(self.files()), {".gitignore", "cache"})

    def test_negation(self):
        self.w(".gitignore", "*.log\n!keep.log\n")
        self.w("a.log")
        self.w("keep.log")
        self.w("sub/keep.log")
        self.assertEqual(set(self.files()), {".gitignore", "keep.log", "sub/keep.log"})

    def test_negation_cannot_reinclude_inside_an_ignored_folder(self):
        self.w(".gitignore", "out/\n!out/keep.txt\n")
        self.w("out/keep.txt")
        self.assertEqual(self.files(), [".gitignore"])

    def test_star_star_forms_and_reinclude_inside(self):
        self.w(".gitignore", "**/tmp\nlogs/**\n!logs/keep\na/**/z.txt\n")
        for rel in ("tmp/x", "q/r/tmp/y", "logs/1", "logs/keep", "a/z.txt", "a/b/c/z.txt", "b/a/z.txt"):
            self.w(rel)
        self.assertEqual(set(self.files()), {".gitignore", "logs/keep", "b/a/z.txt"})

    def test_classes_escapes_and_spaces(self):
        self.w(".gitignore", "f[abc].txt\ng[!a].txt\n\\#hash\n\\!bang\ntrail\\ \nplain   \nh?.md\n")
        for rel in ("fa.txt", "fd.txt", "ga.txt", "gb.txt", "#hash", "!bang", "trail ", "plain", "h1.md", "h12.md"):
            if not nt_bad(rel):
                self.w(rel)
        self.assertEqual(set(self.files()), {".gitignore", "fd.txt", "ga.txt", "h12.md"})

    def test_star_does_not_cross_folders(self):
        self.w(".gitignore", "a/*.txt\n")
        self.w("a/x.txt")
        self.w("a/b/y.txt")
        self.assertEqual(set(self.files()), {".gitignore", "a/b/y.txt"})

    def test_nested_gitignore_is_relative_and_wins(self):
        self.w(".gitignore", "*.dat\n")
        self.w("sub/.gitignore", "!*.dat\n/only-here.txt\n")
        self.w("x.dat")
        self.w("sub/y.dat")
        self.w("sub/only-here.txt")
        self.w("sub/deeper/only-here.txt")
        self.w("only-here.txt")
        self.assertEqual(set(self.files()), {".gitignore", "sub/.gitignore", "sub/y.dat", "sub/deeper/only-here.txt", "only-here.txt"})

    def test_lpcignore_same_syntax_and_beats_gitignore(self):
        self.w(".gitignore", "*.csv\n")
        self.w(".lpcignore", "!wanted.csv\ndata/\n")
        self.w("a.csv")
        self.w("wanted.csv")
        self.w("data/big.bin")
        self.w("sub/.lpcignore", "*.png\n")
        self.w("sub/p.png")
        self.w("p.png")
        self.assertEqual(set(self.files()), {".gitignore", ".lpcignore", "wanted.csv", "sub/.lpcignore", "p.png"})

    def test_git_info_exclude(self):
        self.w(".git/info/exclude", "local-only.txt\n")
        self.w("local-only.txt")
        self.w("ok.txt")
        self.assertEqual(self.files(), ["ok.txt"])

    def test_extra_ignores(self):
        self.w("a.bin")
        self.w("d/b.bin")
        self.w("c.txt")
        self.assertEqual(self.files(extra_ignores=["*.bin"]), ["c.txt"])
        self.assertEqual(self.files(extra_ignores="*.bin"), ["c.txt"])

    def test_parse_line(self):
        self.assertIsNone(parse_line("# c"))
        self.assertIsNone(parse_line("   "))
        self.assertIsNone(parse_line("!"))
        self.assertIsNone(parse_line("/"))
        neg, d, _ = parse_line("!foo/")
        self.assertTrue(neg and d)

    def test_pattern_with_spaces_in_names(self):
        self.w(".gitignore", "my notes/\n*copy 2.txt\n")
        self.w("my notes/a.txt")
        self.w("file copy 2.txt")
        self.w("file copy.txt")
        self.assertEqual(set(self.files()), {".gitignore", "file copy.txt"})


class MatcherAgreesWithSelect(Tree):
    """Matcher/ignored() (watch, paths made on the box) must decide exactly like select()'s walk."""

    def build(self):
        self.w(".gitignore", "*.log\nbuild/\n/top.txt\n!keep.log\nout/\n!out/keep.txt\nlogs/**\n!logs/ok\n")
        self.w(".lpcignore", "!node_modules/\ndata/\n")
        self.w("sub/.gitignore", "!*.log\n/only.txt\n")
        self.w(".git/info/exclude", "local.txt\n")
        rels = ["a.log", "keep.log", "sub/a.log", "build/x", "sub/build/y", "top.txt", "sub/top.txt", "out/keep.txt",
                "logs/1", "logs/ok", "node_modules/m.js", "venv/v", "x/__pycache__/c.pyc", "data/d.bin", "sub/only.txt",
                "sub/deeper/only.txt", "local.txt", "GPU-ACCESS.md", "sub/gpu-access.md", ".lpc/gpu.json", "a/.LPC/x",
                ".git/HEAD", "src/main.py", "with space/n\nl.txt", "-dash"]
        rels = [r for r in rels if not nt_bad(r)]
        for r in rels:
            self.w(r)
        return rels

    def test_same_decisions_as_the_walk(self):
        rels = self.build()
        picked = set(self.files(extra_ignores=["*.bin"]))
        m = Matcher(self.root, extra_ignores=["*.bin"])
        for r in rels:
            self.assertEqual(not m.ignored(r), r in picked, r)
        self.assertTrue(m.ignored("build", is_dir=True))
        self.assertTrue(m.ignored("build/"))
        self.assertFalse(m.ignored("build", is_dir=False))

    def test_new_paths_from_the_box(self):
        self.build()
        m = Matcher(self.root)
        for r in ("new.log", "build/new/deep.o", "fresh/__pycache__/z.pyc", ".lpc/conflicts/1/x", "GPU-ACCESS.md",
                  "newdir/.git/config", "../escape", "/abs", "", "a/../b", "out/keep.txt"):
            self.assertTrue(m.ignored(r), r)
        for r in ("new.py", "sub/new.log", "fresh/dir/f.txt", "logs/ok", "./src/x.py", "node_modules/new.js"):
            self.assertFalse(m.ignored(r), r)

    def test_cached_ignored_sees_nested_changes(self):
        self.w("sub/deep/a.gen")
        self.assertFalse(ignored("sub/deep/a.gen", root=self.root))
        self.w("sub/.gitignore", "*.gen\n")
        self.assertTrue(ignored("sub/deep/a.gen", root=self.root))
        self.w("sub/.gitignore", "*.gen\n!a.gen\n")
        self.assertFalse(ignored("sub/deep/a.gen", root=self.root))
        os.remove(os.path.join(self.root, "sub", ".gitignore"))
        self.assertFalse(ignored("sub/deep/b.gen", root=self.root))
        t0 = time.perf_counter()
        for i in range(5000):
            ignored("sub/deep/f%d.py" % i, root=self.root)
        self.assertLess(time.perf_counter() - t0, 2.0)

    def test_one_off_and_reset(self):
        self.w("a.tmp")
        self.assertFalse(ignored("a.tmp", root=self.root))
        m = Matcher(self.root)
        self.assertFalse(m.ignored("a.tmp"))
        self.w(".gitignore", "*.tmp\n")
        self.assertFalse(m.ignored("a.tmp"))          # cached until reset
        m.reset()
        self.assertTrue(m.ignored("a.tmp"))
        self.assertTrue(ignored("a.tmp", root=self.root))
        old = os.getcwd()
        os.chdir(self.root)
        try:
            self.assertTrue(ignored("b.tmp"))
        finally:
            os.chdir(old)


class Defaults(Tree):
    def test_default_ignores(self):
        for rel in (".git/config", "node_modules/x/index.js", ".venv/bin/python", "venv/lib/y", "src/__pycache__/m.pyc",
                    ".lpc/gpu.json", "GPU-ACCESS.md", "sub/node_modules/z", "src/m.py"):
            self.w(rel)
        s = self.sel()
        self.assertEqual(s.files, ["src/m.py"])
        self.assertGreaterEqual(s.skipped_ignored, 7)
        self.assertEqual(s.skipped_secret, [])

    def test_git_file_gitlink(self):
        self.w(".git", "gitdir: /elsewhere\n")
        self.w("a.py")
        self.assertEqual(self.files(), ["a.py"])

    def test_soft_defaults_can_be_reincluded_hard_ones_cannot(self):
        self.w(".lpcignore", "!node_modules/\n!.git/\n!.lpc/\n!GPU-ACCESS.md\n")
        self.w("node_modules/a.js")
        self.w(".git/HEAD")
        self.w(".lpc/gpu.json")
        self.w("GPU-ACCESS.md")
        self.assertEqual(set(self.files()), {".lpcignore", "node_modules/a.js"})

    def test_hard_defaults_case_insensitive(self):
        self.w(".LPC/x")
        self.w("gpu-access.MD")
        self.w("ok")
        self.assertEqual(self.files(), ["ok"])

    def test_large_files(self):
        p = os.path.join(self.root, "model.ckpt")
        with open(p, "wb") as f:
            f.truncate(filesel.MAX_FILE_BYTES + 1)          # sparse: no real disk use
        q = os.path.join(self.root, "edge.bin")
        with open(q, "wb") as f:
            f.truncate(filesel.MAX_FILE_BYTES)
        self.w("small.txt", "abc")
        s = self.sel()
        self.assertEqual(s.files, ["edge.bin", "small.txt"])
        self.assertEqual(s.skipped_large, [("model.ckpt", filesel.MAX_FILE_BYTES + 1)])
        self.assertEqual(s.total_bytes, filesel.MAX_FILE_BYTES + 3)

    def test_selection_shape(self):
        self.w("b/z.txt", "12")
        self.w("a.txt", "1")
        s = self.sel()
        self.assertIsInstance(s, Selection)
        self.assertEqual(s.root, os.path.realpath(self.root))
        self.assertEqual(s.files, ["a.txt", "b/z.txt"])
        self.assertEqual(s.total_bytes, 3)
        self.assertEqual((s.skipped_ignored, s.skipped_secret, s.skipped_large, s.skipped_other, s.with_secrets), (0, [], [], [], []))

    def test_not_a_folder(self):
        with self.assertRaises(ValueError):
            select(os.path.join(self.tmp, "nope"))
        with self.assertRaises(ValueError):
            select(self.w("f.txt"))


SECRET_NAMES = {
    ".env": "env-file", ".ENV": "env-file", ".env.local": "env-file", ".env.production": "env-file", ".envrc": "env-file",
    "prod.env": "env-file", "cfg/.Env.Local": "env-file", ".env.example.local": "env-file",
    "server.pem": "private-key", "tls/SERVER.PEM": "private-key", "api.key": "private-key", "putty.ppk": "private-key",
    "id_rsa": "private-key", "ID_RSA": "private-key", "keys/id_ed25519": "private-key",
    "id_ecdsa": "private-key", "Id_Ed25519.bak": "private-key", "id_rsa~": "private-key", "id_rsa ": "private-key",  # gitleaks:allow (file-name fixtures, no key)
    "server.pem~": "private-key", "cert.key.bak": "private-key", "cert.key.orig": "private-key", ".netrc.bak": "token-file",
    ".git-credentials.old": "token-file", ".npmrc~": "token-file", ".pgpass.bak.old": "token-file", ".id_rsa.swp": "private-key",
    "#.env#": "env-file", ".env.": "env-file", "a\n.env": "env-file", ".ssh.bak/config": "ssh-dir",
    ".my.cnf": "token-file", ".s3cfg": "cloud-creds", ".vault-token": "vault", ".config/rclone/rclone.conf": "cloud-creds",
    "login.keychain-db": "keychain", ".config/gh/hosts.yml": "token-file",
    "a/b/c/.env": "env-file", "deep/er/.ssh/authorized_keys": "ssh-dir",
    ".ssh/config": "ssh-dir", "home/.SSH/known_hosts": "ssh-dir",
    ".logicpacks/config.json": "logicpacks-dir", "x/.LogicPacks/y": "logicpacks-dir",
    ".gnupg/pubring.kbx": "gpg-dir",
    "cert.p12": "cert-bundle", "CERT.PFX": "cert-bundle", "app.jks": "cert-bundle",
    ".npmrc": "token-file", ".PYPIRC": "token-file", ".netrc": "token-file", ".git-credentials": "token-file", ".pgpass": "token-file",
    ".docker/config.json": "token-file",
    ".aws/credentials": "cloud-creds", ".aws/config": "cloud-creds", "gcloud/adc.json": "cloud-creds", ".kube/config": "cloud-creds",
    "credentials": "cloud-creds", "my-credentials.json": "cloud-creds", "GCP_Credentials.JSON": "cloud-creds",
    "service-account.json": "cloud-creds", "service_account_prod.json": "cloud-creds", "client_secret_123.json": "cloud-creds",
    "secrets.yaml": "secrets-file", "config/secrets.toml": "secrets-file",
    "vault.bin": "vault", "logicpacks-vault.json": "vault", "team.vault": "vault", "pw.kdbx": "vault",
    "terraform.tfstate": "tfstate", "terraform.tfstate.backup": "tfstate",
}
NOT_SECRET = ("id_rsa.pub", "Id_Ed25519.PUB", "keys/id_ecdsa.pub.bak", "vault.py", "id_utils.py", "credentials.py", "environment.yml", "keys.md", "tokenizer.json", "env.py",
              "my.envelope", "keyboard.txt", "README.md", "src/secret_sauce.py", "service.py", "pems.txt", "identity.md", "notes.bak", "x~")


class Denylist(Tree):
    def test_is_secret_names(self):
        for rel, why in SECRET_NAMES.items():
            self.assertEqual(is_secret(rel), why, rel)
        for rel in NOT_SECRET:
            self.assertIsNone(is_secret(rel), rel)

    def test_is_secret_content(self):
        self.assertEqual(is_secret("notes.txt", ("token = %s\n" % gh_token()).encode()), "token-content")
        self.assertEqual(is_secret("notes.txt", "k=%s" % aws_key()), "token-content")
        self.assertEqual(is_secret("k.txt", pem_block().encode()), "private-key")
        self.assertIsNone(is_secret("notes.txt", b"OPENAI_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxx\n"))  # lp-scan: allow (made-up test value)
        self.assertIsNone(is_secret("notes.txt", b"OPENAI_API_KEY=<your key>\n"))
        self.assertIsNone(is_secret("bin.dat", bytes(range(256)) * 10))
        self.assertIsNone(is_secret("a.txt"))

    def test_pub_half_blocked_when_it_holds_a_private_key(self):
        self.assertEqual(is_secret("id_rsa.pub", pem_block()), "private-key")
        self.assertIsNone(is_secret("id_rsa.pub", b"ssh-rsa AAAAB3NzaC1yc2E user@host\n"))

    def test_lp_scan_rules_are_covered(self):
        from lp import scan
        cases = ["sk_" + "live_" + _rand(24), "glpat-" + _rand(20), "npm_" + _rand(36), "gsk_" + _rand(52),
                 "SG." + _rand(22) + "." + _rand(43), "GOCSPX-" + _rand(28),
                 "eyJ" + _rand(20) + ".eyJ" + _rand(30) + "." + _rand(30),
                 "DATABASE_URL=postgres://admin:" + _rand(16) + "@db:5432/app", "AWS_SECRET_ACCESS_KEY=" + _rand(40),
                 "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----", "-----BEGIN " + "ENCRYPTED PRIVATE KEY-----",
                 "lpk_" + _rand(30)]
        for c in cases:
            self.assertIsNotNone(is_secret("n.txt", ("x\n%s\n" % c).encode()), c[:5])
        # every lp.scan key shape is in secretpat (one source of truth)
        self.assertTrue({rx for _, rx in secretpat.PATTERNS} >= {rx for rid, rx in scan.RULES if rid not in secretpat.CONTEXT_RULES})
        # context rules skip binary data, shapes do not
        self.assertIsNone(is_secret("b.bin", b"\0" + ("password = %s" % _rand(20)).encode()))
        self.assertEqual(is_secret("b.bin", b"\0" + gh_token().encode()), "token-content")
        self.assertIsNone(is_secret("a.py", b"password = os.environ['DB_PASSWORD']\nurl = 'https://example.com/x'\n"))

    def test_reason_never_carries_content(self):
        tok = gh_token()
        why = is_secret("n.txt", tok.encode())
        self.assertNotIn(tok[:8], why)
        self.assertLess(len(why), 20)

    def test_select_skips_every_secret_name(self):
        written = {}                              # one per case-folded name: .ENV and .env are one file on macOS
        for rel in SECRET_NAMES:
            if nt_bad(rel):
                continue
            if rel.lower() not in written:
                written[rel.lower()] = rel
                self.w(rel, "secretish\n")
        for rel in NOT_SECRET:
            self.w(rel)
        s = self.sel()
        self.assertEqual(set(s.files), set(NOT_SECRET))
        got = dict(s.skipped_secret)
        for rel in written.values():
            self.assertEqual(got.get(rel), SECRET_NAMES[rel], rel)
        self.assertEqual(len(got), len(written))

    def test_select_content_scan(self):
        self.w("src/config.py", "TOKEN = '%s'\n" % gh_token())
        self.w("deploy/key.txt", pem_block())
        self.w("late.txt", "a\n" * 400000 + gh_token())                     # < 1 MB: scanned whole
        big = b"b\n" * (filesel.SCAN_WHOLE // 2)
        self.w("big-tail.txt", big + gh_token().encode())                      # > 1 MB: the last 256 KB are scanned
        self.w("big-head.txt", gh_token().encode() + b"\n" + big)              # ...and the first 256 KB
        self.w("big-middle.txt", big + gh_token().encode() + b"\n" + big)      # the middle of a big file is not (documented)
        self.w("ok.py", "print(1)\n")
        s = self.sel()
        self.assertEqual(s.files, ["big-middle.txt", "ok.py"])
        self.assertEqual(s.skipped_secret, [("big-head.txt", "token-content"), ("big-tail.txt", "token-content"),
                                            ("deploy/key.txt", "private-key"), ("late.txt", "token-content"),
                                            ("src/config.py", "token-content")])

    def test_scan_bytes(self):
        small = self.w("s.txt", "hello")
        self.assertEqual(filesel.scan_bytes(small), b"hello")
        data = bytes(range(256)) * (filesel.SCAN_WHOLE // 256 + 100)
        p = self.w("b.bin", data)
        got = filesel.scan_bytes(p)
        self.assertEqual(got, data[:filesel.SCAN_EDGE] + b"\n" + data[-filesel.SCAN_EDGE:])
        if hasattr(os, "mkfifo"):
            os.mkfifo(os.path.join(self.root, "fifo"))
            with self.assertRaises(OSError):
                filesel.scan_bytes(os.path.join(self.root, "fifo"))
        os.symlink("s.txt", os.path.join(self.root, "l"))
        with self.assertRaises(OSError):
            filesel.scan_bytes(os.path.join(self.root, "l"))

    def test_env_templates_go_when_clean(self):
        self.w(".env.example", "OPENAI_API_KEY=\nPORT=8000\n")
        self.w("svc/.ENV.Sample", "A=<your key>\n")
        self.w("x/.env.template", "TOKEN=%s\n" % gh_token())
        self.w(".env", "A=1\n")
        s = self.sel()
        self.assertEqual(s.files, [".env.example", "svc/.ENV.Sample"])
        self.assertEqual(s.skipped_secret, [(".env", "env-file"), ("x/.env.template", "token-content")])
        self.assertIsNone(pull_reason(".env.example", b"PORT=1\n"))
        self.assertEqual(pull_reason(".env.example", gh_token()), "token-content")

    def test_secret_in_ignored_folder_is_just_ignored(self):
        self.w(".gitignore", "secret-stuff/\n")
        self.w("secret-stuff/.env")
        s = self.sel()
        self.assertEqual(s.skipped_secret, [])
        self.assertEqual(s.files, [".gitignore"])

    def test_lpcignore_cannot_unblock_a_secret(self):
        self.w(".lpcignore", "!.env\n!*.pem\n")
        self.w(".env", "A=1\n")
        self.w("k.pem")
        s = self.sel()
        self.assertEqual(s.files, [".lpcignore"])
        self.assertEqual({r for r, _ in s.skipped_secret}, {".env", "k.pem"})

    def test_scanner_shares_the_patterns(self):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import lpc_secret_scan
        self.assertIs(lpc_secret_scan.PATTERNS, secretpat.PATTERNS)
        tok = gh_token()
        self.assertEqual([f["name"] for f in lpc_secret_scan.scan_text("x " + tok, patterns=True)], ["github"])
        self.assertEqual(secretpat.find("x " + tok), [("github", 2)])


    def test_hard_link_to_a_key_outside_root_is_caught_by_content(self):
        outside = self.w("id_rsa", pem_block(), base=os.path.join(self.tmp, "home", ".ssh"))
        os.link(outside, os.path.join(self.root, "harmless.txt"))
        tok = self.w("tok", gh_token(), base=os.path.join(self.tmp, "home"))
        os.link(tok, os.path.join(self.root, "readme.md"))
        s = self.sel()
        self.assertEqual(s.files, [])
        self.assertEqual(dict(s.skipped_secret), {"harmless.txt": "private-key", "readme.md": "token-content"})

    def test_hard_link_to_a_name_only_secret_in_the_folder(self):
        self.w(".ssh/config", "Host a\n  User b\n")
        self.w(".gitignore", ".env\n")
        self.w(".env", "A=1\n")
        os.makedirs(os.path.join(self.root, "z"))
        os.link(os.path.join(self.root, ".ssh", "config"), os.path.join(self.root, "a_conf.txt"))
        os.link(os.path.join(self.root, ".ssh", "config"), os.path.join(self.root, "z", "conf.txt"))
        os.link(os.path.join(self.root, ".env"), os.path.join(self.root, "env-copy.txt"))
        self.w("plain.txt", "p")
        os.link(os.path.join(self.root, "plain.txt"), os.path.join(self.root, "plain2.txt"))
        s = self.sel()
        self.assertEqual(s.files, [".gitignore", "plain.txt", "plain2.txt"])
        got = dict(s.skipped_secret)
        for r in ("a_conf.txt", "z/conf.txt", "env-copy.txt"):
            self.assertEqual(got[r], "hardlink-to-secret", r)
        self.assertEqual(s.total_bytes, len(".env\n") + 2)
        # a named one still goes
        self.assertIn("env-copy.txt", self.files(with_secrets=["env-copy.txt"]))

    def test_hard_link_to_a_home_secret(self):
        home = os.path.join(self.tmp, "home")
        cfg = self.w(".aws/config", "[default]\nregion=x\n", base=home)
        netrc = self.w(".netrc", "machine a login b\n", base=home)
        os.link(cfg, os.path.join(self.root, "region.ini"))
        os.link(netrc, os.path.join(self.root, "hosts.txt"))
        self.w("ok.txt")
        old = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE")}
        os.environ["HOME"] = os.environ["USERPROFILE"] = home          # Windows expanduser reads USERPROFILE
        try:
            s = self.sel()
            self.assertEqual(s.files, ["ok.txt"])
            self.assertEqual(dict(s.skipped_secret), {"region.ini": "hardlink-to-secret", "hosts.txt": "hardlink-to-secret"})
            self.assertIn((os.stat(cfg).st_dev, os.stat(cfg).st_ino), filesel.home_secret_inodes())
            self.assertEqual(len(filesel.home_secret_inodes(cap=0)), 1)            # cap: only the single files
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_bare_secret_folder_names(self):
        for rel in (".ssh", "x/.SSH", ".aws", "a/gcloud", ".logicpacks", ".gnupg/", ".ssh.bak"):
            self.assertIsNotNone(pull_reason(rel), rel)
            self.assertIsNotNone(is_secret(rel), rel)

    def test_pull_reason(self):
        for rel in (".env", "sub/.ENV.local", "x/.ssh/id_rsa", "ID_RSA", "GPU-ACCESS.md", "a/gpu-access.md", ".lpc/gpu.json",
                    "sub/.lpc/x", ".git/config", "a/.git/hooks/post-checkout", "../escape.txt", "a/../../b", ".npmrc"):
            self.assertIsNotNone(pull_reason(rel), rel)
        self.assertEqual(pull_reason("out.txt", gh_token()), "token-content")
        for rel in ("src/main.py", "results/metrics.json", "ckpt/model.safetensors", "dir with space/a b.txt"):
            self.assertIsNone(pull_reason(rel), rel)

    def test_note_sync_ignores_are_default_ignores(self):
        for x in filesel.SYNC_IGNORES:
            name = x.rstrip("/").lower()
            self.assertTrue(name in filesel.HARD_IGNORE_DIRS if x.endswith("/") else name in filesel.HARD_IGNORE_FILES, x)
        self.w("GPU-ACCESS.md")
        self.w(".lpc/gpu.json", "{}")
        self.w("ok.py")
        self.assertEqual(self.files(), ["ok.py"])

class WithSecrets(Tree):
    def setUp(self):
        super().setUp()
        self.w(".gitignore", ".env\n")
        self.w(".env", "A=1\n")
        self.w("keys/deploy.pem", "k")
        self.w("main.py")

    def test_named_secret_goes_even_if_gitignored(self):
        s = self.sel(with_secrets=[".env"])
        self.assertEqual(s.files, [".env", ".gitignore", "main.py"])
        self.assertEqual(s.with_secrets, [".env"])
        self.assertEqual(s.skipped_secret, [("keys/deploy.pem", "private-key")])
        self.assertEqual(s.total_bytes, len(".env\n") + len("A=1\n") + 2)

    def test_dot_slash_and_string_form(self):
        self.assertIn("keys/deploy.pem", self.files(with_secrets="./keys/deploy.pem"))

    def test_bad_names(self):
        os.symlink(self.w("outside.env", "A=2", base=self.tmp), os.path.join(self.root, "out.env"))
        for bad in ("nope.env", "keys", "keys/", "../proj/.env", "/etc/passwd", os.path.join(self.root, ".env"), "*.pem",
                    "keys/*.pem", "", "out.env", "keys/../.env", "a\0b"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.sel(with_secrets=[bad])

    def test_named_but_not_secret_is_fine(self):
        self.assertEqual(self.files(with_secrets=["main.py"]), [".gitignore", "main.py"])


class Links(Tree):
    def test_links(self):
        outside = os.path.join(self.tmp, "outside")
        self.w("secret.txt", "s", base=outside)
        self.w("dir/also.txt", "s", base=outside)
        self.w("real.txt", "hello")
        self.w("sub/inner.txt", "x")
        self.w(".env", "A=1")
        os.symlink("real.txt", os.path.join(self.root, "link.txt"))
        os.symlink(os.path.join(outside, "secret.txt"), os.path.join(self.root, "out.txt"))
        os.symlink(outside, os.path.join(self.root, "outdir"))
        os.symlink("sub", os.path.join(self.root, "subdir-link"))
        os.symlink(".env", os.path.join(self.root, "config.txt"))
        os.symlink("nowhere", os.path.join(self.root, "broken"))
        os.symlink("../real.txt", os.path.join(self.root, "sub", "back.txt"))
        s = self.sel()
        self.assertEqual(s.files, ["link.txt", "real.txt", "sub/back.txt", "sub/inner.txt"])
        self.assertEqual(dict(s.skipped_other), {"out.txt": "symlink-out", "outdir": "symlink-out",
                                                 "subdir-link": "symlink-dir", "broken": "broken-link"})
        self.assertEqual(dict(s.skipped_secret), {".env": "env-file", "config.txt": "env-file"})
        self.assertEqual(s.total_bytes, 5 + 5 + 5 + 1)

    def test_link_to_token_content_and_to_lpc(self):
        self.w("data/t.txt", gh_token())
        self.w(".lpc/gpu.json", "{}")
        os.symlink("data/t.txt", os.path.join(self.root, "innocent.md"))
        os.symlink(".lpc/gpu.json", os.path.join(self.root, "state.json"))
        s = self.sel()
        self.assertEqual(s.files, [])
        self.assertEqual(dict(s.skipped_secret), {"data/t.txt": "token-content", "innocent.md": "token-content",
                                                  "state.json": "lpc-dir"})

    def test_root_given_through_a_link(self):
        self.w("a.txt")
        alias = os.path.join(self.tmp, "alias")
        os.symlink(self.root, alias)
        s = select(alias)
        self.assertEqual(s.files, ["a.txt"])
        self.assertEqual(s.root, os.path.realpath(self.root))

    def test_link_loop(self):
        os.symlink("loop", os.path.join(self.root, "loop"))
        os.symlink(".", os.path.join(self.root, "self"))
        self.w("a.txt")
        s = self.sel()
        self.assertEqual(s.files, ["a.txt"])


class Special(Tree):
    @unittest.skipUnless(hasattr(os, "mkfifo"), "no fifos here")
    def test_fifo_and_socket_never_block(self):
        os.mkfifo(os.path.join(self.root, "pipe"))
        sock = None
        spath = os.path.join(self.root, "s.sock")
        if len(spath) < 100:
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(spath)
        try:
            self.w("a.txt")
            s = self.sel()
            self.assertEqual(s.files, ["a.txt"])
            self.assertIn(("pipe", "special"), s.skipped_other)
            if sock:
                self.assertIn(("s.sock", "special"), s.skipped_other)
        finally:
            if sock:
                sock.close()

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads everything")
    @unittest.skipIf(os.name == "nt", "chmod 0 does not make a file unreadable on Windows")
    def test_unreadable(self):
        p = self.w("locked.txt")
        os.chmod(p, 0)
        d = os.path.join(self.root, "lockeddir")
        self.w("lockeddir/x.txt")
        os.chmod(d, 0)
        self.w("ok.txt")
        s = self.sel()
        self.assertEqual(s.files, ["ok.txt"])
        self.assertEqual(dict(s.skipped_other), {"locked.txt": "unreadable", "lockeddir": "unreadable"})


class NastyNames(Tree):
    NAMES = ["with space.txt", "  lead and trail  ", "-rf", "--help", "-", "café/naïve.txt", "日本語/ファイル.md", "emoji 🚀.py",
             "new\nline.txt", "tab\there", "back\\slash", "#hash", "!bang", "quote'\"s", "semi;colon&amp", "[brackets]", "*star*",
             "a/b/c/d/e/f/deep.txt", "..dots", ".hidden", "$(whoami)"]

    def test_names_survive(self):
        names = [n for n in self.NAMES if not nt_bad(n)]
        for n in names:
            self.w(n, "n")
        s = self.sel()
        self.assertEqual(s.files, sorted(names))
        self.assertEqual(s.total_bytes, len(names))

    def test_secret_names_with_odd_chars(self):
        self.w("dir with space/.env", "A=1")
        self.w("-x/id_rsa", "k")
        odd = "new\nline/.npmrc" if os.name != "nt" else "new line/.npmrc"
        self.w(odd, "k")
        s = self.sel()
        self.assertEqual(s.files, [])
        self.assertEqual({r for r, _ in s.skipped_secret}, {"dir with space/.env", "-x/id_rsa", odd})

    @unittest.skipIf(os.name == "nt", "no newline in a Windows file name")
    def test_ignore_pattern_and_newline_name(self):
        self.w(".gitignore", "*.txt\n")
        self.w("new\nline.txt")
        self.w("new\nline.md")
        self.assertEqual(self.files(), [".gitignore", "new\nline.md"])

    def test_with_secrets_odd_name(self):
        self.w("-dash dir/.env", "A")
        self.assertEqual(self.files(with_secrets=["-dash dir/.env"]), ["-dash dir/.env"])

    def test_unicode_normalization_forms(self):
        import unicodedata
        nfd = unicodedata.normalize("NFD", "café") + "/re\u0301sume\u0301.txt"
        self.w(nfd, "n")
        self.w(unicodedata.normalize("NFD", "naïve") + "/.env", "A=1")
        s = self.sel()
        self.assertEqual(len(s.files), 1)
        self.assertEqual(unicodedata.normalize("NFC", s.files[0]), unicodedata.normalize("NFC", nfd))
        self.assertEqual([why for _, why in s.skipped_secret], ["env-file"])
        p = os.path.join(self.root, *s.files[0].split("/"))
        self.assertTrue(os.path.isfile(p))                     # the listed name opens as is

    def test_deep_tree(self):
        rel = "/".join(["d"] * 150) + "/leaf.txt"
        self.w(rel)
        self.assertEqual(self.files(), [rel])


class Speed(Tree):
    @unittest.skipIf(os.name == "nt", "budget measured on Linux/macOS; opening 20k files on Windows (Defender) is ~4x slower")
    def test_20k_files_under_2s(self):
        gi = "\n".join(["*.log", "build/", "/dist", "**/tmp", "*.o", "!keep.o", "cache*/", "*.swp", "docs/_build", "coverage/",
                        "*.egg-info/", ".DS_Store", "*.pyc", "out/**", "[Tt]humbs.db", "*.bak", "*~", ".idea/", ".vscode/",
                        "*.tmp", "npm-debug.log*", "yarn-error.log", "*.class", "target/", "bin/", "obj/", "*.so", "*.dll",
                        "*.exe", "*.iso"])
        self.w(".gitignore", gi + "\n")
        n = 0
        for i in range(200):
            d = os.path.join(self.root, "pkg%03d" % i, "src")
            os.makedirs(d)
            if i % 20 == 0:
                with open(os.path.join(self.root, "pkg%03d" % i, ".gitignore"), "w") as f:
                    f.write("*.gen\n!important.gen\n")
            for j in range(100):
                ext = (".py", ".txt", ".log", ".json", ".o")[j % 5]
                with open(os.path.join(d, "f%03d%s" % (j, ext)), "w") as f:
                    f.write("print(%d)\n" % j)
                n += 1
        self.assertEqual(n, 20000)
        t0, c0 = time.perf_counter(), time.process_time()
        s = self.sel()
        wall, dt = time.perf_counter() - t0, time.process_time() - c0
        self.assertEqual(len(s.files), 12000 + 1 + 10)      # .log and .o (no keep.o) are ignored
        self.assertEqual(s.skipped_ignored, 8000)
        sys.stderr.write("[select 20k files: %.2fs cpu, %.2fs wall] " % (dt, wall))
        # CPU seconds (user + system, so the scandir/stat calls count): other work on a loaded test box only adds wall time
        # 2 s, or 10x a fixed pure-Python loop when this machine is slower (select costs ~5.4 of those loops on a Mac: 0.59 s;
        # a shared x86 test box measured 2.20 CPU s), so a slow box gets room and a 2x regression still fails
        def loop():
            c, n = time.process_time(), 0
            for i in range(3000000):
                n += i * i % 7
            return time.process_time() - c
        budget = max(2.0, 10 * min(loop() for _ in range(3)))
        self.assertLess(dt, budget, "select() took %.2fs of CPU for 20k files (budget %.2fs)" % (dt, budget))
        self.assertLess(wall, 10.0, "select() took %.2fs wall for 20k files" % wall)


if __name__ == "__main__":
    unittest.main()
