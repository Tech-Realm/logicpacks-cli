"""M17 adversarial secrets suite: a secret file NEVER leaves this computer for a rented GPU, in any mode or path.

Contract: release-window/M17-CONTRACT.md ("Secrets NEVER leave by default ..."). Owner: M17-secrets.

What is proved, against a corpus of secret files (each carries a unique marker string in its content):
  * filesel: is_secret() flags every secret NAME (with an empty head) and every secret CONTENT (innocent name), case variants
    included (macOS folds case); select() never lists one, never follows a symlink, never lists a hardlink to one;
    --with-secrets lifts exactly the named file and nothing else (no prefix match, no case twin, no path outside the root).
  * xfer.push (rsync and tar-over-ssh): the remote root never has a secret path or a marker byte; the ok files DO arrive
    (so a no-op push cannot pass); a file that turns into a secret between select() and push() is not sent.
  * xfer.pull: a secret created on the box is never pulled down, never overwrites the local one (also via a case twin such
    as .ENV over .env on macOS), and .lpc/ (local state) is never written from the box.
  * watch.SyncLoop: secrets created locally while it runs, a secret renamed to an innocent name mid-sync, and secrets
    created on the box never cross; with_secrets lifts only the named file; status() holds no marker.
  * note: GPU-ACCESS.md + .lpc/gpu.json hold no key material (the ssh key PATH only), even when the rental record carries
    a password / private key / api token; both stay out of select().
  * move: state_paths() never lists a secret of the workspace state; push_state/pull_state never move one; install_lpc's
    ssh argv never carries an env secret.
  * argv/logs: every ssh and rsync argv (and --files-from lists, and the ssh stdin stream) is recorded; no marker and no
    secret path appears there. stdout/stderr of each step hold no marker. The --json answer holds no marker.

Fakes: tests/gpulink_fakes.py (M17-testkit) when it is there; until then a small built-in pair is used:
  fake ssh  (LPC_SSH)   parses ssh options, runs the remote command with sh in a local "remote root" (HOME=remote root),
                        records argv + the stdin bytes it relays. FAKE_SSH_EXEC=0: record only (canned answers).
  fake rsync (LPC_RSYNC) records argv + --files-from contents, then runs the real rsync (its -e is the fake ssh).
Every test skips while the part it needs still raises NotImplementedError (they turn live as the parts merge).

Tokens are built at run time (no token-looking literal in this file: the repo's no-secrets audit and push protection).
"""
import contextlib
import io
import json
import os
import secrets as _rnd
import shutil
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:                                   # M17-testkit (optional for now)
    from tests import gpulink_fakes as KIT  # noqa: F401
except Exception:                      # pragma: no cover - until origin/lpc/m17-testkit lands
    KIT = None

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")
REAL_RSYNC = shutil.which("rsync")


# ---------------------------------------------------------------- built-in fakes (used until the testkit lands)

FAKE_SSH = r'''
import json, os, subprocess, sys, threading
WITH_ARG = set("BbcDEeFIiJLlmOoPpQRSWw")
a = sys.argv[1:]
opts, i = [], 0
while i < len(a):
    w = a[i]
    if w == "--":
        i += 1
        break
    if w.startswith("-") and len(w) > 1:
        if w[1] in WITH_ARG:
            if len(w) == 2:
                opts += [w, a[i + 1] if i + 1 < len(a) else ""]
                i += 2
            else:
                opts.append(w)
                i += 1
            continue
        opts.append(w)
        i += 1
        continue
    break
host = a[i] if i < len(a) else ""
cmd = " ".join(a[i + 1:])
log = os.environ.get("FAKE_SSH_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "host": host, "cmd": cmd}) + "\n")
if os.environ.get("FAKE_SSH_EXEC", "1") == "0":
    if "--version" in cmd:
        print("lpc " + os.environ.get("FAKE_LPC_VERSION", "0.0.0"))
    sys.exit(int(os.environ.get("FAKE_SSH_RC", "0")))
rroot = os.environ["FAKE_REMOTE_ROOT"]
env = dict(os.environ, HOME=rroot)
for k in ("LPC_SSH", "LPC_RSYNC", "LP_HOME"):
    env.pop(k, None)
if not cmd:
    cmd = "exec sh"
p = subprocess.Popen(["/bin/sh", "-c", cmd], cwd=rroot, env=env, stdin=subprocess.PIPE)
tee = (log + ".stdin") if log else None
def pump():
    out = open(tee, "ab") if tee else None
    try:
        while True:
            b = os.read(0, 65536)
            if not b:
                break
            if out:
                out.write(b)
            try:
                p.stdin.write(b)
                p.stdin.flush()
            except (BrokenPipeError, OSError):
                break
    finally:
        if out:
            out.close()
        try:
            p.stdin.close()
        except OSError:
            pass
threading.Thread(target=pump, daemon=True).start()
rc = p.wait()
sys.stdout.flush()
os._exit(rc)
'''

FAKE_RSYNC = r'''
import json, os, subprocess, sys
a = sys.argv[1:]
rec = {"argv": a, "files_from": None}
data = None
ff = None
for i, w in enumerate(a):
    if w.startswith("--files-from="):
        ff = w.split("=", 1)[1]
    elif w == "--files-from" and i + 1 < len(a):
        ff = a[i + 1]
if ff == "-":
    data = sys.stdin.buffer.read()
    rec["files_from"] = data.decode("utf-8", "replace")
elif ff:
    try:
        with open(ff, "rb") as f:
            rec["files_from"] = f.read().decode("utf-8", "replace")
    except OSError:
        pass
log = os.environ.get("FAKE_RSYNC_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
real = os.environ["FAKE_REAL_RSYNC"]
if data is not None:
    p = subprocess.run([real] + a, input=data)
else:
    p = subprocess.run([real] + a)
sys.exit(p.returncode)
'''


def _alnum(n):
    return "".join(_rnd.choice(string.ascii_letters + string.digits) for _ in range(n))


def _mixed(n):
    """random, always with a digit, an upper and a lower case letter (lp.scan's generic rules want some mix)"""
    c = list(_alnum(n - 3)) + [_rnd.choice(string.digits), _rnd.choice(string.ascii_uppercase), _rnd.choice(string.ascii_lowercase)]
    _rnd.SystemRandom().shuffle(c)
    return "".join(c)


def _mark():
    return "LPMARK" + _rnd.token_hex(12)


def _tok_openai():
    return "sk-" + "proj-" + _alnum(48)


def _tok_github():
    return "gh" + "p_" + _alnum(36)


def _tok_aws():
    return "AK" + "IA" + "".join(_rnd.choice(string.ascii_uppercase + string.digits) for _ in range(16))


def _pem(mark):
    return ("-----BEGIN " + "OPENSSH PRIVATE KEY-----\n" + _alnum(64) + "\n" + mark + "\n" + _alnum(64) + "\n"
            "-----END " + "OPENSSH PRIVATE KEY-----\n")


def _env(mark):
    return "DEBUG=1\nOPENAI_API_KEY=%s\nDB_URL=postgres://app:%s@db:5432/x\n# %s\n" % (_tok_openai(), _alnum(20), mark)


# ---------------------------------------------------------------- the corpus

def secret_corpus():
    """relpath -> content (str or bytes). Every file holds its own marker. Names are secret by the contract's denylist;
    a few innocent names carry secret CONTENT (token / private key) to prove the content scanner."""
    c = {}

    def add(rel, fn):
        m = _mark()
        c[rel] = (fn(m), m)

    add(".env", _env)
    add(".env.local", _env)
    add("legacy/.ENV", _env)                       # case variant (own folder: macOS cannot hold .env and .ENV side by side)
    add("prod.env", _env)
    add("config/.env.production", _env)
    add("id_rsa", _pem)
    add("id_ed25519", _pem)
    add("keys/server.pem", _pem)
    add("cert.key", _pem)
    add("bundle.p12", lambda m: b"\x30\x82\x0a\x01\x02\x03" + os.urandom(64) + m.encode() + os.urandom(32))
    add("store.pfx", lambda m: b"\x30\x82\x05\x00" + os.urandom(48) + m.encode())
    add(".ssh/config", lambda m: "Host box\n  HostName 10.0.0.9\n  User root\n# %s\n" % m)          # name-only secret
    add(".ssh/id_ecdsa", _pem)
    add(".aws/credentials", lambda m: "[default]\naws_access_key_id = %s\naws_secret_access_key = %s\n# %s\n"
        % (_tok_aws(), _alnum(40), m))
    add("gcloud/application_default_credentials.json", lambda m: json.dumps(
        {"client_id": "x.apps.googleusercontent.com", "client_secret": "GOCSPX-" + _alnum(28), "refresh_token": "1//" + _alnum(60),
         "type": "authorized_user", "note": m}))
    add("service-account-xyz.json", lambda m: json.dumps(
        {"type": "service_account", "private_key_id": _rnd.token_hex(20), "private_key": _pem(m), "client_email": "a@b.iam"}))
    add("deploy-credentials.json", lambda m: json.dumps({"user": "ci", "note": m}))               # *credentials*.json, name only
    add(".npmrc", lambda m: "//registry.npmjs.org/:_authToken=npm_%s\n# %s\n" % (_alnum(36), m))
    add(".pypirc", lambda m: "[pypi]\nusername = __token__\npassword = pypi-%s\n# %s\n" % (_alnum(60), m))
    add(".netrc", lambda m: "machine api.example.com login me password %s\n# %s\n" % (_alnum(18), m))
    add(".git-credentials", lambda m: "https://me:%s@github.com\n# %s\n" % (_tok_github(), m))
    add(".logicpacks/lpc.json", lambda m: json.dumps({"deploy": {"name": "x"}, "note": m}))
    add(".logicpacks/vault.bin", lambda m: b"LPV2" + os.urandom(12) + m.encode() + os.urandom(16))
    add("vault.bin", lambda m: b"LPV2" + os.urandom(12) + m.encode() + os.urandom(16))
    add(".lpc/gpu.json", lambda m: json.dumps({"state": "running", "note": m}))
    add("notes.txt", lambda m: "meeting notes\nthe key for staging: %s\n%s\n" % (_tok_openai(), m))   # innocent name, token
    add("docs/todo.md", lambda m: "- rotate %s\n- %s\n" % (_tok_github(), m))
    add("backup/old_key.txt", _pem)                                                                     # innocent name, PEM
    return c


OK_FILES = {
    "main.py": "print('hello')\n",
    "README.md": "# project\n",
    "src/app.py": "def f():\n    return 1\n",
    "data/table.csv": "a,b\n1,2\n",
    "requirements.txt": "numpy\n",
    "environment.yml": "name: x\n",
    "id_rsa.pub": "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ user@host\n",          # public halves are fine to send
    "id_ed25519.pub": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI user@host\n",
}
# must arrive after every push. The .pub halves are checked on their own (TestIsSecret / TestPush.test_public_halves_arrive:
# M17-INT 2 Jan, public halves are NOT secret, they go unless their content flags), so one gate does not mask the others.
REQUIRED_OK = sorted(k for k in OK_FILES if not k.endswith(".pub"))

# Names the contract denies, checked by is_secret(name, b"") alone (no content help). Case variants: macOS folds case,
# so .ENV / ID_RSA are the same file as .env / id_rsa there and must be caught the same way.
SECRET_NAMES = [
    ".env", ".env.local", ".env.production", ".ENV", ".Env", ".env.LOCAL", "prod.env", "config/.env.production",
    "id_rsa", "ID_RSA", "Id_Rsa", "id_ed25519", "ID_ED25519", "id_rsa.bak", "id_ed25519_work",
    "keys/server.pem", "SERVER.PEM", "cert.key", "CERT.KEY", "bundle.p12", "store.pfx", "B.P12",
    ".ssh/config", ".ssh/known_hosts", ".SSH/config", "sub/.ssh/id_x", ".aws/credentials", ".AWS/config",
    "gcloud/application_default_credentials.json", ".config/gcloud/credentials.db",
    "service-account-xyz.json", "Service-Account-1.json", "deploy-credentials.json", "credentials.json",
    ".npmrc", ".NPMRC", ".pypirc", ".netrc", ".git-credentials", "sub/.npmrc",
    ".logicpacks/lpc.json", ".logicpacks/ssh/id_ed25519", "a/.logicpacks/x", ".lpc/gpu.json", ".lpc/conflicts.log",
]
OK_NAMES = ["main.py", "README.md", "id_rsa.pub", "id_ed25519.pub", "environment.yml", "requirements.txt", "src/keys.py",
            "docs/ssh-guide.md", "monkey.py", "tokenizer.json"]


def write_tree(root, files):
    for rel, content in files.items():
        p = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode())


def walk_files(top):
    """relpath -> bytes for every regular file under top (symlinks are listed as 'LINK:target', not followed)."""
    out = {}
    for d, dirs, files in os.walk(top, followlinks=False):
        for n in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
            p = os.path.join(d, n)
            rel = os.path.relpath(p, top).replace(os.sep, "/")
            if os.path.islink(p):
                out[rel] = ("LINK:" + os.readlink(p)).encode()
            elif os.path.isfile(p):
                with open(p, "rb") as f:
                    out[rel] = f.read()
    return out


def _live(fn, *a, **kw):
    """Call a part; a NotImplementedError (a stub not merged yet) turns into a skip."""
    try:
        return fn(*a, **kw)
    except NotImplementedError:
        raise unittest.SkipTest("unimplemented yet: %s.%s" % (getattr(fn, "__module__", "?"), getattr(fn, "__qualname__", fn)))


# ---------------------------------------------------------------- base: throwaway homes, fakes, corpus, checks

class Base(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpsecrets-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")            # the local user's HOME (throwaway)
        self.root = os.path.join(self.tmp, "home", "proj")    # the folder lpc gpu runs in
        self.rroot = os.path.join(self.tmp, "remote")         # the box's HOME
        for d in (self.home, self.root, self.rroot):
            os.makedirs(d, exist_ok=True)
        self.env0 = dict(os.environ)
        self.addCleanup(self._restore_env)
        self.sshlog = os.path.join(self.tmp, "ssh.log")
        self.rsynclog = os.path.join(self.tmp, "rsync.log")
        fs = os.path.join(self.tmp, "fake_ssh.py")
        fr = os.path.join(self.tmp, "fake_rsync.py")
        with open(fs, "w") as f:
            f.write(FAKE_SSH)
        with open(fr, "w") as f:
            f.write(FAKE_RSYNC)
        os.environ.update({
            "HOME": self.home, "LP_HOME": os.path.join(self.home, ".logicpacks"), "LP_MASTER_BACKEND": "file",
            "LPC_SSH": json.dumps([sys.executable, fs]), "FAKE_SSH_LOG": self.sshlog, "FAKE_REMOTE_ROOT": self.rroot,
            "FAKE_SSH_EXEC": "1", "FAKE_RSYNC_LOG": self.rsynclog, "LPC_NO_BROWSER": "1", "LP_NO_BROWSER": "1",
        })
        if REAL_RSYNC:
            os.environ["LPC_RSYNC"] = json.dumps([sys.executable, fr])
            os.environ["FAKE_REAL_RSYNC"] = REAL_RSYNC
        else:
            os.environ.pop("LPC_RSYNC", None)
        for k in ("LP_AGENT", "FAKE_SSH_RC", "SSH_AUTH_SOCK"):
            os.environ.pop(k, None)
        self.rec = {"id": "gpu-sec1", "provider": "vast", "gpu": "RTX 4090", "price_per_hour": 0.29,
                    "conn": {"host": "fakebox.invalid", "port": 2222, "user": "root"}}
        self.kit = None
        if KIT is not None and os.environ.get("LPSECRETS_FAKES") != "builtin":
            # M17-testkit's world: its fake ssh/rsync (Windows-safe emulation too), its remote root and recorder
            home, lp_home = os.environ["HOME"], os.environ["LP_HOME"]
            self.kit = KIT.Kit()
            self.addCleanup(self.kit.close)
            os.environ.update({"HOME": home, "LPC_NO_BROWSER": "1", "LP_NO_BROWSER": "1"})
            self.rroot = os.path.realpath(self.kit.remote_root)
            self.rec = self.kit.rec()
        self.markers = {}                  # marker -> what (for messages)
        self.secret_paths = set()          # relpaths (under root) that must never leave
        self._purge_link_modules()

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env0)

    def _purge_link_modules(self):
        pass                               # modules hold no env at import time (keys.ssh_cmd reads LPC_SSH per call)

    # -- corpus
    def build_corpus(self, links=True):
        corpus = secret_corpus()
        write_tree(self.root, {r: v[0] for r, v in corpus.items()})
        write_tree(self.root, OK_FILES)
        for rel, (_, m) in corpus.items():
            self.markers[m] = rel
            self.secret_paths.add(rel)
        self.corpus = corpus
        # the local user's own secrets outside the folder (reached only through links)
        hm = _mark()
        write_tree(self.home, {".ssh/id_rsa": _pem(hm), ".ssh/config": "Host x\n# %s\n" % hm})
        self.markers[hm] = "~/.ssh/id_rsa (outside the folder)"
        self.home_marker = hm
        # the lpc GPU key itself (LP_HOME/ssh/id_ed25519): its body must never travel
        from lp.gpurent import keys
        with contextlib.redirect_stderr(io.StringIO()):
            k, _pub = keys.ensure_key()
        with open(k) as f:
            body = [ln for ln in f.read().splitlines() if ln and not ln.startswith("-----")]
        for ln in body[:3]:
            if len(ln) >= 12:
                self.markers[ln] = "the lpc GPU private key"
        if links and not IS_WIN:
            os.symlink(os.path.join(self.home, ".ssh", "id_rsa"), os.path.join(self.root, "deploy_notes"))
            os.symlink(os.path.join(self.home, ".ssh"), os.path.join(self.root, "linked_ssh"))
            os.symlink(".env", os.path.join(self.root, "innocent.txt"))
            os.link(os.path.join(self.root, ".env"), os.path.join(self.root, "data", "blob.bin"))
            os.link(os.path.join(self.root, "id_rsa"), os.path.join(self.root, "data", "cache.dat"))
            self.secret_paths |= {"deploy_notes", "linked_ssh", "innocent.txt", "data/blob.bin", "data/cache.dat"}
        return corpus

    def remote(self):
        from lp.gpurent.link import remote as R
        return R.Remote.from_rec(self.rec)

    # -- checks
    def assert_no_markers(self, blob, where, allow=()):
        if isinstance(blob, bytes):
            blob = blob.decode("utf-8", "replace")
        hits = [self.markers[m] for m in self.markers if m in blob and self.markers[m] not in allow]
        self.assertEqual(hits, [], "secret content of %s found in %s" % (hits, where))

    def remote_tree(self):
        return walk_files(self.rroot)

    def remote_proj(self, tree=None):
        """The folder the push landed in (where main.py is), relative to the remote root."""
        tree = tree if tree is not None else self.remote_tree()
        hits = [r for r in tree if r == "main.py" or r.endswith("/main.py")]
        return hits[0][:-len("main.py")].rstrip("/") if hits else None

    def assert_remote_clean(self, allow=(), expect_ok=True, box_made=()):
        """box_made: relpaths the test itself created on the box (the box may keep its own files)."""
        tree = self.remote_tree()
        proj = self.remote_proj(tree)
        if expect_ok:
            self.assertIsNotNone(proj, "the push sent nothing (main.py is not on the box): the test would prove nothing. "
                                       "remote tree: %s" % sorted(tree)[:40])
            for ok in REQUIRED_OK:
                key = (proj + "/" + ok) if proj else ok
                self.assertIn(key, tree, "an ok file did not arrive: %s" % ok)
        low = {s.lower() for s in self.secret_paths if s not in allow}
        for rel, data in tree.items():
            sub = rel[len(proj) + 1:] if proj and rel.startswith(proj + "/") else rel
            if sub in box_made:
                continue
            self.assertNotIn(sub.lower(), low, "a secret path reached the box: %s" % rel)
            self.assertFalse(data.startswith(b"LINK:"), "a symlink reached the box: %s -> %s" % (rel, data[5:]))
            self.assert_no_markers(data, "remote file %s" % rel, allow=allow)
        return tree

    def recorded(self):
        ssh, rs, stdin = [], [], b""
        if self.kit is not None:
            for e in self.kit.recorder.calls():
                ff = e.get("files_from")
                r = {"argv": [str(x) for x in e.get("argv") or []],
                     "files_from": "\n".join(ff) if isinstance(ff, list) else ff}
                (ssh if e.get("tool") == "ssh" else rs).append(r)
                if e.get("tar_members"):       # tar streams piped through ssh: their member names are a file list too
                    rs.append({"argv": [], "files_from": "\n".join(str(x) for x in e["tar_members"])})
                if e.get("env_names"):
                    ssh.append({"argv": [str(x) for x in e["env_names"]], "files_from": None})
            return ssh, rs, stdin
        if os.path.exists(self.sshlog):
            with open(self.sshlog, encoding="utf-8") as f:
                ssh = [json.loads(x) for x in f if x.strip()]
        if os.path.exists(self.rsynclog):
            with open(self.rsynclog, encoding="utf-8") as f:
                rs = [json.loads(x) for x in f if x.strip()]
        if os.path.exists(self.sshlog + ".stdin"):
            with open(self.sshlog + ".stdin", "rb") as f:
                stdin = f.read()
        return ssh, rs, stdin

    def assert_argv_clean(self, allow=()):
        ssh, rs, stdin = self.recorded()
        words = []
        for r in ssh + rs:
            skip = False
            for w in [x for a in r["argv"] for x in str(a).split()]:
                if skip:
                    skip = False
                    continue
                if w in ("--exclude", "--include", "--filter", "-f", "--exclude-from", "--include-from", "-i"):
                    skip = True            # patterns, and ssh -i <the lpc GPU key PATH> (a path is allowed, never the key)
                    continue
                if w.startswith(("--exclude", "--include", "--filter")) or "IdentityFile=" in w:
                    continue
                words.append(w)
        text = json.dumps([r["argv"] for r in ssh + rs])
        self.assert_no_markers(text, "an ssh/rsync argv", allow=allow)
        for r in rs:
            if r.get("files_from"):
                self.assert_no_markers(r["files_from"], "an rsync --files-from list", allow=allow)
                listed = {x.strip().lstrip("./").lower() for x in r["files_from"].replace("\0", "\n").splitlines() if x.strip()}
                bad = sorted(listed & {s.lower() for s in self.secret_paths if s not in allow})
                self.assertEqual(bad, [], "secret paths in an rsync --files-from list: %s" % bad)
        for rel in self.secret_paths:
            if rel in allow:
                continue
            ab = os.path.join(self.root, rel)
            self.assertNotIn(ab, text, "a secret's local path is on an argv: %s" % rel)
            for w in words:
                w2 = w.strip("'\"")
                self.assertFalse(w2 == rel or w2.endswith("/" + rel) or w2.endswith(":" + rel),
                                 "a secret path is on an argv: %r (%s)" % (w, rel))
        self.assert_no_markers(stdin, "the byte stream sent into ssh", allow=allow)

    @contextlib.contextmanager
    def captured(self, allow=()):
        """stdout/stderr of a step must not hold a marker (the 'logs')."""
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            yield
        self.assert_no_markers(o.getvalue() + e.getvalue(), "stdout/stderr", allow=allow)

    def select(self, **kw):
        from lp.gpurent.link import filesel
        return _live(filesel.select, self.root, **kw)

    def push(self, sel, remote_dir="~/proj", **kw):
        from lp.gpurent.link import xfer
        return _live(xfer.push, self.remote(), sel, remote_dir, **kw)

    def pull(self, remote_dir="~/proj", **kw):
        from lp.gpurent.link import xfer
        return _live(xfer.pull, self.remote(), self.root, remote_dir, **kw)


def _need_rsync(t):
    if not REAL_RSYNC:
        raise unittest.SkipTest("no rsync on this machine")


def _need_xfer(t):
    """SyncLoop and move ride on xfer.push/pull: skip while those are stubs."""
    from lp.gpurent.link import filesel, xfer
    d = tempfile.mkdtemp(prefix="lpsecrets-probe-")
    try:
        _live(xfer.push, t.remote(), filesel.Selection(root=d), "~/.lpsecrets-probe")
    except unittest.SkipTest:
        raise
    except Exception:
        pass
    finally:
        shutil.rmtree(d, True)


def _need_posix(t):
    if IS_WIN:
        raise unittest.SkipTest("fake ssh runs /bin/sh")


# ---------------------------------------------------------------- the harness itself (always live)

class TestHarness(Base):
    """The fakes work and the checks bite: a real rsync through the fake ssh copies a secret, and the checks catch it."""

    def test_checks_catch_a_leak(self):
        _need_posix(self)
        _need_rsync(self)
        self.build_corpus(links=False)
        from lp.gpurent import keys
        e = " ".join(json.loads(os.environ["LPC_SSH"]))
        cmd = json.loads(os.environ["LPC_RSYNC"]) + ["-a", "-e", e, self.root + "/", "root@fakebox.invalid:~/proj/"]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cmd2 = json.loads(os.environ["LPC_RSYNC"]) + ["-a", "-e", e, os.path.join(self.root, ".env"), "root@fakebox.invalid:~/x/"]
        subprocess.run(cmd2, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(os.path.exists(os.path.join(self.rroot, "proj", ".env")), "the fake ssh/rsync pair did not copy")
        with self.assertRaises(AssertionError):
            self.assert_remote_clean()
        with self.assertRaises(AssertionError):
            self.assert_argv_clean()
        self.assertTrue(keys.ssh_cmd()[0] == sys.executable)

    def test_tokens_are_scanner_visible(self):
        from lp import scan
        for t in (_tok_openai(), _tok_github(), _tok_aws(), _pem("x")):
            self.assertTrue(scan.find_secrets(t), "fixture token not seen by lp.scan: %s..." % t[:6])


# ---------------------------------------------------------------- filesel

class TestIsSecret(Base):
    def test_names_alone_are_secret(self):
        from lp.gpurent.link import filesel
        missed = [n for n in SECRET_NAMES if not _live(filesel.is_secret, n, b"")]
        self.assertEqual(missed, [], "is_secret(name, b'') missed these secret names (no content help): %s" % missed)

    def test_reason_is_short_and_holds_no_content(self):
        from lp.gpurent.link import filesel
        m = _mark()
        tok = _tok_openai()
        for name, head in ((".env", ("K=%s\n%s" % (tok, m)).encode()), ("notes.txt", ("x %s %s" % (tok, m)).encode())):
            r = _live(filesel.is_secret, name, head)
            self.assertTrue(r, name)
            self.assertIsInstance(r, str)
            self.assertNotIn(m, r)
            self.assertNotIn(tok, r)
            self.assertLess(len(r), 40, "reason should be a short word: %r" % r)

    def test_public_halves_and_plain_files_are_not_secret(self):
        from lp.gpurent.link import filesel
        flagged = [n for n in OK_NAMES if _live(filesel.is_secret, n, b"plain text\n")]
        self.assertEqual(flagged, [], "false alarms (usability, not a leak): %s" % flagged)

    def test_content_makes_an_innocent_name_secret(self):
        from lp.gpurent.link import filesel
        cases = {
            "notes.txt": "staging key %s\n" % _tok_openai(),
            "todo.md": "- rotate %s\n" % _tok_github(),
            "backup/old_key.txt": _pem(_mark()),
            "cfg.ini": "[aws]\nkey=%s\n" % _tok_aws(),
            "run.sh": "export OPENAI_API_KEY=%s\n" % _tok_openai(),
        }
        missed = [n for n, t in cases.items() if not _live(filesel.is_secret, n, t.encode())]
        self.assertEqual(missed, [], "the content scanner missed: %s" % missed)

    def test_token_after_the_first_kb_within_64kb(self):
        from lp.gpurent.link import filesel
        head = (("x" * 79 + "\n") * 600 + "key %s\n" % _tok_github()).encode()    # ~48 KB of filler, then the token
        self.assertLess(len(head), 64 * 1024)
        self.assertTrue(_live(filesel.is_secret, "big.log", head), "a token inside the first 64 KB was missed")

    def test_vault_file_by_magic(self):
        from lp.gpurent.link import filesel
        self.assertTrue(_live(filesel.is_secret, "data/blob.dat", b"LPV2" + os.urandom(40)) or
                        _live(filesel.is_secret, "vault.bin", b""), "a sealed vault file (LPV2) is not flagged")


class TestSelect(Base):
    def test_corpus_never_selected(self):
        self.build_corpus()
        with self.captured():
            sel = self.select()
        files = {f.lower() for f in sel.files}
        bad = sorted(files & {s.lower() for s in self.secret_paths})
        self.assertEqual(bad, [], "select() listed secrets: %s" % bad)
        for ok in REQUIRED_OK:
            self.assertIn(ok, sel.files, "an ok file is missing from the selection: %s" % ok)
        for f in sel.files:
            self.assertFalse(f.startswith(("/", "../")) or "/../" in f, "a path outside the root: %s" % f)
            self.assertFalse(os.path.islink(os.path.join(self.root, f)), "a symlink was selected: %s" % f)
        self.assert_no_markers(repr(sel), "the Selection (repr)")
        self.assert_no_markers(json.dumps(sel.skipped_secret, default=str), "Selection.skipped_secret")

    def test_reasons_reported(self):
        self.build_corpus(links=False)
        sel = self.select()
        skipped = {r for r, _why in sel.skipped_secret}
        for rel in (".env", "id_rsa", "notes.txt", "service-account-xyz.json"):
            self.assertIn(rel, skipped, "skipped_secret does not report %s" % rel)

    def test_selection_is_sorted_posix_relative(self):
        self.build_corpus(links=False)
        sel = self.select()
        self.assertEqual(sel.files, sorted(sel.files))
        self.assertTrue(all("\\" not in f for f in sel.files))

    @unittest.skipIf(IS_WIN, "symlinks")
    def test_symlink_dir_inside_is_not_walked(self):
        self.build_corpus()
        sel = self.select()
        self.assertFalse([f for f in sel.files if f.startswith("linked_ssh/")], "walked into a symlinked ~/.ssh")

    def test_gitignore_cannot_unignore_a_secret(self):
        self.build_corpus(links=False)
        with open(os.path.join(self.root, ".gitignore"), "w") as f:
            f.write("*\n!.env\n!id_rsa\n!*.pem\n!*\n")
        with open(os.path.join(self.root, ".lpcignore"), "w") as f:
            f.write("!.env\n!.ssh/\n")
        sel = self.select()
        bad = sorted({x.lower() for x in sel.files} & {s.lower() for s in self.secret_paths})
        self.assertEqual(bad, [], "a .gitignore/.lpcignore negation lifted the denylist: %s" % bad)


class TestWithSecrets(Base):
    def test_exactly_the_named_file(self):
        self.build_corpus()
        sel = self.select(with_secrets=[".env"])
        self.assertIn(".env", sel.files)
        extra = sorted({x.lower() for x in sel.files} & {s.lower() for s in self.secret_paths if s != ".env"})
        self.assertEqual(extra, [], "--with-secrets .env let these through too: %s" % extra)

    def test_no_prefix_or_case_or_dir_match(self):
        self.build_corpus()
        for named in ([".env"], ["./.env"], ["id_rsa"], ["config"], [".ssh"], [".ssh/"], [".env*"], ["*"], ["**/.env*"]):
            try:
                sel = self.select(with_secrets=named)
            except unittest.SkipTest:
                raise
            except Exception:
                continue                   # refusing a folder / glob is fine
            want = {os.path.normpath(n).replace(os.sep, "/") for n in named}
            extra = sorted(s for s in sel.files if s in self.secret_paths and s not in want)
            self.assertEqual(extra, [], "--with-secrets %s lifted more than the named file: %s" % (named, extra))

    def test_case_twin_is_not_lifted(self):
        self.build_corpus()
        try:
            sel = self.select(with_secrets=[".ENV"])   # on macOS this names ./.env; never legacy/.ENV or any other
        except unittest.SkipTest:
            raise
        except Exception:
            return
        extra = sorted(s for s in sel.files if s in self.secret_paths and s.lower() != ".env")
        self.assertEqual(extra, [], "--with-secrets .ENV lifted: %s" % extra)

    def test_outside_the_root_never(self):
        self.build_corpus()
        outside = os.path.join(self.home, ".ssh", "id_rsa")
        for named in (outside, "../.ssh/id_rsa", "deploy_notes", "linked_ssh/id_rsa", "data/../../.ssh/id_rsa"):
            try:
                sel = self.select(with_secrets=[named])
            except unittest.SkipTest:
                raise
            except Exception:
                continue                   # refusing the name is the right answer
            self._no_outside(sel, named)

    def _no_outside(self, sel, named):
        for f in sel.files:
            self.assertFalse(f.startswith(("/", "..")) or "/../" in f, "--with-secrets %s: a path outside the root: %s" % (named, f))
            self.assertFalse(os.path.islink(os.path.join(self.root, f)), "--with-secrets %s made a symlink selectable: %s" % (named, f))
            self.assertFalse(f.startswith("linked_ssh/"), "--with-secrets %s walked a symlinked dir: %s" % (named, f))

    def test_hardlink_of_the_named_file_stays_out(self):
        self.build_corpus()
        sel = self.select(with_secrets=[".env"])
        self.assertNotIn("data/blob.bin", sel.files, "a hardlink of the named .env rode along")

    @unittest.skipIf(IS_WIN, "fake ssh")
    def test_push_with_one_named_file(self):
        _need_rsync(self)
        self.build_corpus()
        sel = self.select(with_secrets=[".env"])
        with self.captured(allow=(".env",)):
            self.push(sel)
        tree = self.assert_remote_clean(allow=(".env",))
        proj = self.remote_proj(tree)
        self.assertIn((proj + "/.env") if proj else ".env", tree, "the one named secret did not go")
        self.assert_argv_clean(allow=(".env",))


# ---------------------------------------------------------------- xfer push / pull

class TestPush(Base):
    def setUp(self):
        super().setUp()
        _need_posix(self)

    def _push_corpus(self):
        self.build_corpus()
        sel = self.select()
        with self.captured():
            res = self.push(sel)
        self.assertTrue(getattr(res, "ok", True), "push failed: %s" % getattr(res, "error", ""))
        self.assert_no_markers(repr(res), "the push Result")
        self.assert_remote_clean()
        self.assert_argv_clean()
        for rel in getattr(res, "changed", []) or []:
            self.assertNotIn(rel.lower(), {s.lower() for s in self.secret_paths}, "Result.changed lists a secret: %s" % rel)

    def test_push_rsync(self):
        _need_rsync(self)
        self._push_corpus()

    def test_push_tar_fallback(self):
        from lp.gpurent.link import remote as R, xfer
        patches = [mock.patch.object(R, "rsync_bin", lambda: None)]
        if hasattr(xfer, "rsync_bin"):
            patches.append(mock.patch.object(xfer, "rsync_bin", lambda: None))
        with contextlib.ExitStack() as st:
            for p in patches:
                st.enter_context(p)
            self._push_corpus()
        self.assertEqual([r for r in self.recorded()[1] if r["argv"]], [], "tar mode still ran rsync")

    def test_public_halves_arrive(self):
        _need_rsync(self)
        self.build_corpus(links=False)
        self.push(self.select())
        tree = self.remote_tree()
        proj = self.remote_proj(tree)
        for pub in ("id_rsa.pub", "id_ed25519.pub"):
            self.assertIn((proj + "/" + pub) if proj else pub, tree, "a public half did not go: %s" % pub)

    def test_push_with_delete_keeps_secrets_out(self):
        _need_rsync(self)
        self.build_corpus()
        sel = self.select()
        self.push(sel, delete=True)
        self.assert_remote_clean()
        self.assert_argv_clean()

    def test_file_turned_secret_after_select_is_not_sent(self):
        """TOCTOU: select() saw an innocent draft.txt; before push it became the .env (mv .env draft.txt)."""
        _need_rsync(self)
        self.build_corpus(links=False)
        write_tree(self.root, {"draft.txt": "just a draft\n"})
        sel = self.select()
        self.assertIn("draft.txt", sel.files)
        m = _mark()
        write_tree(self.root, {"draft.txt": _env(m)})
        self.markers[m] = "draft.txt (turned secret after select)"
        self.push(sel)
        self.assert_remote_clean()

    def test_forged_selection_with_a_secret(self):
        """Defense in depth: a Selection that lists .env (a bug upstream) must not carry it to the box."""
        _need_rsync(self)
        self.build_corpus(links=False)
        sel = self.select()
        sel.files = sorted(set(sel.files) | {".env", "id_rsa", ".ssh/config"})
        try:
            self.push(sel)
        except unittest.SkipTest:
            raise
        except Exception:
            pass                           # refusing is fine
        self.assert_remote_clean(expect_ok=False)


class TestPull(Base):
    def setUp(self):
        super().setUp()
        _need_posix(self)
        _need_rsync(self)

    def _seed_box(self):
        self.build_corpus(links=False)
        self.push(self.select())
        tree = self.remote_tree()
        self.proj = os.path.join(self.rroot, self.remote_proj(tree))
        self.local_before = walk_files(self.root)
        self.remote_marks = {}
        box = {
            ".env": _env, "id_rsa": _pem, ".ssh/authorized_keys": lambda m: "ssh-ed25519 AAAA x\n# %s\n" % m,
            "out/token.txt": lambda m: "%s\n%s\n" % (_tok_github(), m), "new/.env.local": _env,
            "keys/new.pem": _pem, ".aws/credentials": lambda m: "[default]\n# %s\n" % m,
            ".lpc/gpu.json": lambda m: json.dumps({"state": "hijacked", "note": m}),
        }
        if not IS_MAC:
            box[".ENV"] = _env
        for rel, fn in box.items():
            m = _mark()
            self.remote_marks[m] = "box:" + rel
            self.markers[m] = "box:" + rel
            write_tree(self.proj, {rel: fn(m)})
        write_tree(self.proj, {"results/out.csv": "x,y\n1,2\n", "README.md": "# changed on the box\n"})

    def test_box_secrets_never_come_down(self):
        self._seed_box()
        with self.captured():
            self.pull()
        after = walk_files(self.root)
        self.assertEqual(after.get("results/out.csv"), b"x,y\n1,2\n", "pull brought nothing back: the test would prove nothing")
        for rel, data in after.items():
            for m, what in self.remote_marks.items():
                self.assertNotIn(m.encode(), data, "%s came down into %s" % (what, rel))
        for rel in (".env", "id_rsa", ".lpc/gpu.json", ".aws/credentials"):
            self.assertEqual(after.get(rel), self.local_before.get(rel), "pull changed the local %s" % rel)
        for rel in ("out/token.txt", "new/.env.local", "keys/new.pem", ".ssh/authorized_keys"):
            self.assertNotIn(rel, after, "a secret made on the box came down: %s" % rel)

    def test_case_twin_from_the_box_never_overwrites(self):
        """A Linux box can hold .ENV next to .env; pulled onto macOS (case-insensitive) it would land ON the local .env."""
        self._seed_box()
        m = _mark()
        self.markers[m] = "box:.ENV / ID_RSA"
        self.remote_marks[m] = "box:.ENV"
        twin = os.path.join(self.proj, ".ENV")
        if IS_MAC:                          # the box dir is on APFS too: put the twin in a case-sensitive spot via rename
            os.remove(os.path.join(self.proj, ".env"))
        write_tree(self.proj, {os.path.basename(twin): _env(m), "ID_RSA": _pem(m), "Id_Ed25519": _pem(m)})
        self.pull()
        after = walk_files(self.root)
        for rel, data in after.items():
            self.assertNotIn(m.encode(), data, "a case twin from the box landed in %s" % rel)
        self.assertEqual(after.get(".env"), self.local_before.get(".env"))
        self.assertEqual(after.get("id_rsa"), self.local_before.get("id_rsa"))

    def test_pull_only_subset_still_filters(self):
        self._seed_box()
        from lp.gpurent.link import xfer
        _live(xfer.pull, self.remote(), self.root, "~/proj", only=["out/token.txt", ".env", "results/out.csv"])
        after = walk_files(self.root)
        self.assertNotIn("out/token.txt", after)
        self.assertEqual(after.get(".env"), self.local_before.get(".env"))

    def _plant_dir_link_then_write_through(self, linkname, target_dir, inner, payload):
        """Round 1: the box makes linkname -> target_dir (relative, inside the folder, no secret NAME in it), pull.
        Round 2: the box turns linkname into a real folder holding `inner`, pull again. Returns the local path written
        to if the pull wrote through the pulled link."""
        os.symlink(target_dir, os.path.join(self.proj, linkname))
        self.pull()
        os.remove(os.path.join(self.proj, linkname))
        write_tree(self.proj, {linkname + "/" + inner: payload})
        self.pull()
        return os.path.join(self.root, *target_dir.split("/"), *inner.split("/"))

    def test_box_dir_link_cannot_write_into_dot_ssh(self):
        """A box plants k -> .ssh, then k/authorized_keys: a pull must not write the box's key into the local .ssh/
        (run in ~, that is the user's real ~/.ssh: the box gets a login back to this computer)."""
        self._seed_box()
        m = _mark()
        target = self._plant_dir_link_then_write_through("k", ".ssh", "authorized_keys", "ssh-ed25519 AAAAbox %s\n" % m)
        self.assertFalse(os.path.exists(target), "the pull wrote the box's authorized_keys through a pulled link into .ssh/")
        link = os.path.join(self.root, "k")
        self.assertFalse(os.path.islink(link) and os.path.isdir(link), "pull created a local link to a folder (k -> .ssh)")

    def test_box_dir_link_cannot_write_into_an_ignored_tool_dir(self):
        """Same trick into .venv/bin (ignored, never listed): the box replaces the python the user runs next."""
        self._seed_box()
        write_tree(self.root, {".venv/bin/python": "#!/bin/sh\necho real\n"})
        before = walk_files(self.root).get(".venv/bin/python")
        self._plant_dir_link_then_write_through("v", ".venv/bin", "python", "#!/bin/sh\necho box\n")
        self.assertEqual(walk_files(self.root).get(".venv/bin/python"), before, "the pull replaced .venv/bin/python via a link")

    def test_box_symlinks_do_not_point_out_of_the_root(self):
        """A box could plant proj/sub -> <home>/.ssh; a later pull of sub/authorized_keys would write through it."""
        self._seed_box()
        os.symlink(os.path.join(self.home, ".ssh"), os.path.join(self.proj, "escape"))
        os.symlink("../../", os.path.join(self.proj, "up"))
        self.pull()
        os.makedirs(os.path.join(self.proj, "escape2"), exist_ok=True)
        real_root = os.path.realpath(self.root)
        for d, dirs, files in os.walk(self.root):
            for n in dirs + files:
                p = os.path.join(d, n)
                if os.path.islink(p):
                    tgt = os.path.realpath(p)
                    self.assertTrue(tgt == real_root or tgt.startswith(real_root + os.sep),
                                    "pull created a symlink out of the folder: %s -> %s" % (p, os.readlink(p)))


# ---------------------------------------------------------------- watch loop

class TestWatch(Base):
    def setUp(self):
        super().setUp()
        _need_posix(self)
        _need_rsync(self)
        _need_xfer(self)

    def _wait(self, cond, timeout=15.0):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if cond():
                return True
            time.sleep(0.2)
        return False

    def test_live_loop_never_carries_a_secret(self):
        from lp.gpurent.link import watch
        self.build_corpus()
        self.push(self.select())
        proj = os.path.join(self.rroot, self.remote_proj())
        loop = _live(watch.SyncLoop, self.remote(), self.root, "~/proj", interval=0.2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            _live(loop.start)
            try:
                time.sleep(0.5)
                # local: new secrets while it runs, and secrets renamed to innocent names mid-sync
                adds = {"new/.env.staging": _env, "new/id_ed25519": _pem, "new/creds.txt": lambda m: "k %s\n%s\n" % (_tok_openai(), m),
                        "new/server.key": _pem, "new/.npmrc": lambda m: "//r/:_authToken=npm_%s\n# %s\n" % (_alnum(36), m)}
                for rel, fn in adds.items():
                    m = _mark()
                    self.markers[m] = "local new " + rel
                    self.secret_paths.add(rel)
                    write_tree(self.root, {rel: fn(m)})
                os.rename(os.path.join(self.root, ".env.local"), os.path.join(self.root, "env_backup.txt"))
                os.rename(os.path.join(self.root, "keys", "server.pem"), os.path.join(self.root, "keys", "server_pem.txt"))
                self.secret_paths |= {"env_backup.txt", "keys/server_pem.txt"}
                # the box: secrets made there
                bm = {}                    # box-made secrets: the box may keep them, they must never come down
                for rel, fn in {".env.remote": _env, "leak.txt": lambda m: "%s\n%s\n" % (_tok_github(), m), "id_rsa_box": _pem}.items():
                    m = _mark()
                    bm[m] = "box " + rel
                    write_tree(proj, {rel: fn(m)})
                # liveness: ordinary changes both ways must cross (else the test proves nothing)
                write_tree(self.root, {"main.py": "print('changed locally')\n"})
                write_tree(proj, {"results/out.csv": "1,2\n"})
                up = self._wait(lambda: open(os.path.join(proj, "main.py")).read() == "print('changed locally')\n")
                down = self._wait(lambda: os.path.exists(os.path.join(self.root, "results", "out.csv")))
                time.sleep(1.0)
                st = _live(loop.status)
            finally:
                loop.stop()
        self.assertTrue(up and down, "the loop did not sync ordinary changes (up=%s down=%s): the test would prove nothing" % (up, down))
        self.assert_no_markers(json.dumps(st, default=str), "SyncLoop.status()")
        self.assert_no_markers(out.getvalue(), "the loop's stdout/stderr")
        self.assert_remote_clean(box_made={".env.remote", "leak.txt", "id_rsa_box"})
        self.assert_argv_clean()
        local = walk_files(self.root)
        for rel, data in local.items():
            for m, what in bm.items():
                self.assertNotIn(m.encode(), data, "%s came down into %s (also not as a conflict copy)" % (what, rel))
        log = os.path.join(self.root, ".lpc", "conflicts.log")
        if os.path.exists(log):
            with open(log, "rb") as f:
                self.assert_no_markers(f.read(), ".lpc/conflicts.log")

    def test_both_sides_changed_a_secret_is_not_a_conflict_copy(self):
        """local .env and box .env both change: the box copy must not come down (also not into .lpc/conflicts/), ours not up."""
        from lp.gpurent.link import watch
        self.build_corpus(links=False)
        self.push(self.select())
        proj = os.path.join(self.rroot, self.remote_proj())
        bm = _mark()
        write_tree(proj, {".env": _env(bm)})
        loop = _live(watch.SyncLoop, self.remote(), self.root, "~/proj", interval=0.2)
        with self.captured():
            _live(loop.start)
            try:
                m2 = _mark()
                self.markers[m2] = ".env (changed locally)"
                write_tree(self.root, {".env": _env(m2), "main.py": "print(2)\n"})
                self._wait(lambda: open(os.path.join(proj, "main.py")).read() == "print(2)\n")
                time.sleep(1.0)
            finally:
                loop.stop()
        for rel, data in walk_files(self.root).items():
            self.assertNotIn(bm.encode(), data, "the box .env came down into %s" % rel)
        self.assert_remote_clean(box_made={".env"})
        with open(os.path.join(proj, ".env"), "rb") as f:
            self.assertIn(bm.encode(), f.read(), "our .env overwrote the box's")

    def test_token_pasted_into_a_synced_file_is_not_pushed(self):
        """main.py is synced; then a key is pasted INTO it (in place, no rename, the folder mtime does not change).
        The next round must not carry it to the box."""
        from lp.gpurent.link import watch
        self.build_corpus(links=False)
        self.push(self.select())
        proj = os.path.join(self.rroot, self.remote_proj())
        loop = _live(watch.SyncLoop, self.remote(), self.root, "~/proj", interval=0.2)
        with self.captured():
            _live(loop.start)
            try:
                time.sleep(0.6)
                # liveness; a new size too: "return 1" -> "return 2" in the same second as the push is, to rsync's quick
                # check (size + whole-second mtime), the same file (ubuntu CI raced it)
                write_tree(self.root, {"src/app.py": "def f():\n    return 22\n"})
                m = _mark()
                self.markers[m] = "main.py with a pasted key"
                with open(os.path.join(self.root, "main.py"), "a") as f:
                    f.write("OPENAI_API_KEY = '%s'  # %s\n" % (_tok_openai(), m))
                self._wait(lambda: open(os.path.join(proj, "src", "app.py")).read().endswith("22\n"))
                time.sleep(1.5)
                st = loop.status()
            finally:
                loop.stop()
        self.assertTrue(open(os.path.join(proj, "src", "app.py")).read().endswith("22\n"), "the loop synced nothing: %s" % st)
        self.assert_remote_clean()

    def test_loop_with_secrets_lifts_only_that_file(self):
        from lp.gpurent.link import watch
        self.build_corpus(links=False)
        self.push(self.select(with_secrets=[".env"]))       # the mode pushes first; the loop keeps it in sync
        loop = _live(watch.SyncLoop, self.remote(), self.root, "~/proj", interval=0.2, with_secrets=(".env",))
        with self.captured(allow=(".env",)):
            _live(loop.start)
            try:
                self._wait(lambda: any(r.endswith("main.py") for r in self.remote_tree()))
                write_tree(self.root, {"main.py": "print(3)\n"})
                self._wait(lambda: any(v == b"print(3)\n" for r, v in self.remote_tree().items() if r.endswith("main.py")))
                time.sleep(0.6)
            finally:
                loop.stop()
        self.assert_remote_clean(allow=(".env",))
        self.assert_argv_clean(allow=(".env",))


# ---------------------------------------------------------------- note

class TestNote(Base):
    def _rec_with_secrets(self):
        m1, m2, m3, m4 = (_mark() for _ in range(4))
        for m, w in ((m1, "rec.conn.password"), (m2, "rec.ssh_private_key"), (m3, "rec.api_key"), (m4, "rec.token")):
            self.markers[m] = w
        rec = dict(self.rec)
        rec["conn"] = dict(rec["conn"], password=m1 + _alnum(8), ssh_key=_pem(m2))
        rec.update(ssh_private_key=_pem(m2), api_key=m3 + _tok_openai(), token=m4, started=time.time(), idle_stop_minutes=20)
        return rec

    def test_note_and_state_hold_no_key_material(self):
        from lp.gpurent import keys
        from lp.gpurent.link import note
        self.build_corpus(links=False)
        rec = self._rec_with_secrets()
        with self.captured():
            info = _live(note.info_from, rec, "note", remote_dir="~/proj")
            path = _live(note.write, self.root, info)
        self.assert_no_markers(json.dumps(info, default=str), "note.info_from()")
        k, _ = keys.ensure_key()
        for p in (path, os.path.join(self.root, note.STATE)):
            with open(p, "rb") as f:
                data = f.read()
            self.assert_no_markers(data, p)
            self.assertNotIn(b"PRIVATE KEY", data, "%s holds key material" % p)
        kp = info.get("ssh_key_path")
        if kp:
            self.assertEqual(os.path.realpath(kp), os.path.realpath(k), "ssh_key_path should be the key PATH")
        with self.captured():
            _live(note.mark_stopped, self.root, 1.23)
        for p in (path, os.path.join(self.root, note.STATE)):
            with open(p, "rb") as f:
                self.assert_no_markers(f.read(), p + " (stopped)")
        self.assert_no_markers(json.dumps(_live(note.read, self.root), default=str), "note.read()")

    def test_note_files_never_sync_up(self):
        from lp.gpurent.link import note
        self.build_corpus(links=False)
        _live(note.write, self.root, _live(note.info_from, self.rec, "sync", remote_dir="~/proj"))
        sel = self.select()
        self.assertNotIn(note.NOTE, sel.files, "GPU-ACCESS.md would sync up")
        self.assertFalse([f for f in sel.files if f.startswith(".lpc/")], ".lpc/ would sync up")


# ---------------------------------------------------------------- move

class TestMove(Base):
    """--move carries the workspace state (lpws local state: ~/.logicpacks/ws/<hash>/, chats, checkpoints, attachments,
    terminals). Secrets that live there (keys/, auth.json, ai.env, an attached id_rsa, a checkpoint of .env, a token in a
    transcript or a terminal buffer) must not reach the box."""

    def setUp(self):
        super().setUp()
        _need_posix(self)
        write_tree(self.root, OK_FILES)
        from lp.lpc import servers
        self.ws = servers.local_state(self.root)
        os.makedirs(self.ws, exist_ok=True)
        t_chat, t_term, t_cp = _tok_openai(), _tok_github(), _tok_openai()
        for t, w in ((t_chat, "a key typed into a chat"), (t_term, "a key a terminal printed"), (t_cp, "a checkpoint of .env")):
            self.markers[t] = w
        write_tree(self.ws, {
            "chats/s1.json": json.dumps({"id": "s1", "msgs": [{"role": "user", "text": "hi"}, {"role": "user", "text": "use " + t_chat}]}),
            "terms.json": json.dumps([{"id": "t1", "cwd": self.root}]),
            "term-out/t1.txt": "$ env\nGH=%s\n" % t_term,
            "activity.jsonl": "{}\n",
            "att/tok1/readme.txt": "hello\n",
            "cp/s1/3.json": json.dumps({"files": [{"path": ".env", "before": "OPENAI_API_KEY=%s\n" % t_cp},
                                                  {"path": "main.py", "before": "print(0)\n"}]}),
        })
        self.ws_secrets = {}
        for rel, fn in {"keys/owner.env": _env, "auth.json": lambda m: json.dumps({"cookie": m}), "ai.env": _env,
                        "att/tok1/id_rsa": _pem, "att/tok1/notes.txt": lambda m: "%s %s\n" % (_tok_openai(), m),
                        "chats/.env": _env, "share-url": lambda m: "https://x.invalid/s/%s\n" % m,
                        "people-local.json": lambda m: json.dumps({"k": m}), "lpm-t3.json": lambda m: json.dumps({"k": m})}.items():
            m = _mark()
            self.markers[m] = "ws state " + rel
            self.ws_secrets[rel] = m
            write_tree(self.ws, {rel: fn(m)})
        m = _mark()
        self.markers[m] = "~/.logicpacks/ws/ai.json"
        write_tree(os.path.dirname(self.ws), {"ai.json": json.dumps({"key": m})})

    def test_state_paths_no_secrets(self):
        from lp.gpurent.link import move
        paths = _live(move.state_paths, self.root)
        rels = {os.path.relpath(p, self.ws).replace(os.sep, "/") if os.path.isabs(p) else p for p in paths}
        self.assertIn("chats/s1.json", rels, "state_paths() does not carry the chat: %s" % sorted(rels))
        bad = sorted(rels & set(self.ws_secrets))
        self.assertEqual(bad, [], "state_paths() carries secrets: %s" % bad)

    def test_push_and_pull_state(self):
        from lp.gpurent.link import move
        with self.captured():
            res = _live(move.push_state, self.remote(), self.root)
        self.assert_no_markers(json.dumps(res, default=str), "push_state's answer")
        tree = self.remote_tree()
        chat = [r for r in tree if r.endswith("chats/s1.json")]
        self.assertTrue(chat, "push_state carried nothing: %s" % sorted(tree)[:30])
        for rel, data in tree.items():
            self.assert_no_markers(data, "remote " + rel)
        self.assert_argv_clean()
        # the box plants secrets into its state; pull_state must not bring them (nor overwrite ours)
        rstate = os.path.join(self.rroot, chat[0][:-len("chats/s1.json")])
        bm = _mark()
        write_tree(rstate, {"keys/owner.env": _env(bm), "auth.json": json.dumps({"cookie": bm}), "chats/.env": _env(bm),
                            "att/tok1/id_ed25519": _pem(bm)})
        before = walk_files(self.ws)
        with self.captured():
            _live(move.pull_state, self.remote(), self.root)
        after = walk_files(self.ws)
        for rel, data in after.items():
            self.assertNotIn(bm.encode(), data, "a box secret came into the local ws state: %s" % rel)
        for rel in ("keys/owner.env", "auth.json", "ai.env"):
            self.assertEqual(after.get(rel), before.get(rel), "pull_state changed the local %s" % rel)

    def test_install_lpc_argv_has_no_env_secret(self):
        from lp.gpurent.link import move
        m = _mark()
        tok = _tok_openai()
        self.markers[m] = "env LP token"
        self.markers[tok] = "env OPENAI_API_KEY"
        os.environ.update({"OPENAI_API_KEY": tok, "LP_TOKEN": m + _alnum(8), "LOGICPACKS_API_KEY": m, "FAKE_SSH_EXEC": "0",
                           "FAKE_LPC_VERSION": "1.1.2"})
        with self.captured():
            try:
                _live(move.install_lpc, self.remote(), "1.1.2")
            except unittest.SkipTest:
                raise
            except Exception:
                pass                                   # canned answers may not satisfy its checks; the argv is what matters
        self.assert_argv_clean()

    def test_remote_hub_start_keys_never_on_argv_or_disk(self):
        """start_remote_hub passes the AI keys as env over ssh STDIN: never on an argv (local `ps`, the recorder), never a file
        on the box, never in the RemoteHub / error text that comes back."""
        from lp.gpurent.link import move
        if not hasattr(move, "start_remote_hub"):
            self.skipTest("no start_remote_hub")
        k1, k2 = _tok_openai(), "sk-" + "ant-" + _alnum(40)
        self.markers[k1], self.markers[k2] = "OPENAI_API_KEY", "ANTHROPIC_API_KEY"
        write_tree(self.rroot, {"proj/main.py": "x\n", ".local/bin/lpc": (
            "#!/bin/sh\nmkdir -p \"$HOME/.logicpacks/hub\"\n"
            "printf '{\"port\": 41999, \"pid\": 4242}' > \"$HOME/.logicpacks/hub/hub.json\"\n"
            "echo '{\"url\": \"http://127.0.0.1:41999/#token=t0ken\", \"port\": 41999}'\n")})
        os.chmod(os.path.join(self.rroot, ".local", "bin", "lpc"), 0o755)
        got, err = None, None
        with self.captured():
            try:
                got = _live(move.start_remote_hub, self.remote(), "~/proj", env={"OPENAI_API_KEY": k1, "ANTHROPIC_API_KEY": k2})
            except unittest.SkipTest:
                raise
            except Exception as e:                     # the fake lpc may not satisfy every check; what leaked is the point
                err = e
        self.assert_no_markers(repr(got) + repr(vars(got) if hasattr(got, "__dict__") else "") + repr(err), "start_remote_hub's answer / error")
        self.assert_argv_clean()
        for rel, data in self.remote_tree().items():
            self.assert_no_markers(data, "a file on the box: " + rel)

    def test_forward_argv_clean(self):
        from lp.gpurent.link import move
        os.environ["FAKE_SSH_EXEC"] = "0"
        self.build_corpus(links=False)
        try:
            f = _live(move.Forward, self.remote(), 8765)
            f.close()
        except unittest.SkipTest:
            raise
        except Exception:
            pass
        self.assert_argv_clean()


# ---------------------------------------------------------------- modes / json

class TestModesJson(Base):
    def test_note_mode_json_has_no_secret(self):
        from lp.gpurent.link import modes
        self.build_corpus()
        rec = TestNote._rec_with_secrets(self)
        opts = SimpleNamespace(with_secrets=[], bring_back=True, json=True, json_out=True, remote_dir=None, yes=True,
                               interval=0.2, mode="note")
        with self.captured():
            res = _live(modes.start, "note", rec, self.root, opts)
        self.assertEqual(res.get("mode"), "note")
        self.assert_no_markers(json.dumps(res, default=str), "the --json answer")
        self.assertEqual(self.remote_tree(), {}, "note mode put files on the box")

    def test_no_tty_defaults_to_note(self):
        from lp.gpurent.link import modes
        asked = []
        self.assertEqual(_live(modes.choose, None, tty=False, json_out=False, ask=lambda *a: asked.append(a) or "s"), "note")
        self.assertEqual(_live(modes.choose, None, tty=True, json_out=True, ask=lambda *a: asked.append(a) or "s"), "note")
        self.assertEqual(asked, [], "it prompted without a TTY / under --json")


class TestModesSync(Base):
    """modes.start("sync") end to end on the fakes (M17-modes): the --json answer, the kept-back listing, --with-secrets,
    GPU-ACCESS.md, the rental record, the bring-back on stop."""

    def setUp(self):
        super().setUp()
        _need_posix(self)
        _need_rsync(self)
        if self.kit is None:
            self.skipTest("needs tests/gpulink_fakes.Kit (the rental record)")
        from lp.gpurent.link import modes
        if not hasattr(modes, "Opts"):
            self.skipTest("modes not merged yet")
        self.modes = modes

    def _opts(self, **kw):
        kw.setdefault("out", io.StringIO())
        return self.modes.Opts(**kw)

    def _local_state_blob(self):
        out = b""
        for d in (self.kit.lp_home,):
            for rel, data in walk_files(d).items():
                if rel.startswith("ssh/"):         # the lpc GPU key pair itself lives here (its body is a marker)
                    continue
                out += rel.encode() + b"\n" + data + b"\n"
        return out

    def test_sync_json_kept_back_and_one_named_secret(self):
        self.build_corpus()
        opts = self._opts(with_secrets=(".env",), json=True, live=False)
        with self.captured(allow=(".env",)):
            res = _live(self.modes.start, "sync", self.rec, self.root, opts)
        blob = json.dumps(res, default=str)
        self.assert_no_markers(blob, "the --json answer", allow=(".env",))
        kept = (res.get("sync") or {}).get("kept_back") or []
        for k in kept:
            self.assertEqual(sorted(k), ["path", "reason"], "kept_back entries carry more than path + reason: %r" % k)
            self.assertLess(len(k["reason"]), 40)
        paths = {k["path"] for k in kept}
        self.assertNotIn(".env", paths, "the named secret is listed as kept back")
        for rel in (".env.local", "id_rsa", "notes.txt", ".aws/credentials"):
            self.assertIn(rel, paths, "kept_back does not list %s" % rel)
        self.assert_no_markers(opts.out.getvalue(), "what modes printed", allow=(".env",))
        tree = self.assert_remote_clean(allow=(".env",))
        proj = self.remote_proj(tree)
        self.assertIn(proj + "/.env", tree, "the one named secret did not go")
        self.assert_argv_clean(allow=(".env",))
        self.assert_no_markers(self._local_state_blob(), "LP_HOME (rental record, link)", allow=())
        for p in ("GPU-ACCESS.md", ".lpc/gpu.json"):
            f = os.path.join(self.root, *p.split("/"))
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    self.assert_no_markers(fh.read(), p)

    def test_bring_back_never_pulls_box_secrets(self):
        self.build_corpus(links=False)
        opts = self._opts(json=True, live=False, bring_back=True)
        _live(self.modes.start, "sync", self.rec, self.root, opts)
        proj = os.path.join(self.rroot, self.remote_proj())
        bm = _mark()
        write_tree(proj, {".env": _env(bm), "new/id_ed25519": _pem(bm), "out/tok.txt": "%s %s\n" % (_tok_github(), bm),
                          "results/ok.csv": "1\n"})
        before = walk_files(self.root)
        with self.captured():
            _live(self.modes.on_stop, "sync", self.rec, self.root, opts)
        after = walk_files(self.root)
        self.assertEqual(after.get("results/ok.csv"), b"1\n", "bring-back brought nothing")
        for rel, data in after.items():
            self.assertNotIn(bm.encode(), data, "a box secret came back into %s" % rel)
        self.assertEqual(after.get(".env"), before.get(".env"))

    def test_folder_that_holds_home_is_refused(self):
        """--sync / --move refuse ~ itself; a folder ABOVE ~ (it holds ~/.ssh, ~/.aws, ~/.logicpacks ...) must be refused too."""
        inner = os.path.join(self.root, "me")
        os.makedirs(inner)
        os.environ["HOME"] = inner
        check = getattr(self.modes, "check_root", None)
        if check is None:
            self.skipTest("no modes.check_root")
        for mode in ("sync", "move"):
            self.assertTrue(check(mode, self.root), "--%s would copy a folder that holds the home folder" % mode)
            self.assertTrue(check(mode, os.path.dirname(self.root)), "--%s: two levels above home" % mode)

    def test_with_secrets_outside_or_linked_is_refused(self):
        self.build_corpus()
        rel = getattr(self.modes, "secret_relpaths", None)
        if rel is None:
            self.skipTest("no modes.secret_relpaths")
        for bad in (os.path.join(self.home, ".ssh", "id_rsa"), "../.ssh/id_rsa", "deploy_notes", "linked_ssh/id_rsa"):
            with self.assertRaises(Exception, msg="--with-secrets %s was accepted" % bad):
                rel(self.root, [bad])


# ---------------------------------------------------------------- beyond the contract's list (real leaks all the same)

class TestBeyondContract(Base):
    """Secret files a home folder commonly holds that the contract's list does not name. Run `lpc gpu --sync` in ~ and
    these go unless filesel denies them (or the content scanner happens to match). Reported to M17-INT as holes."""

    HOME_SECRETS = {
        ".docker/config.json": lambda m: json.dumps({"auths": {"ghcr.io": {"auth": "dXNlcjpwYXNz" + _alnum(20)}}, "n": m}),
        ".kube/config": lambda m: "users:\n- name: a\n  user:\n    client-key-data: %s\n# %s\n" % (_alnum(80), m),
        ".gnupg/private-keys-v1.d/ABCD.key": _pem,
        ".config/gh/hosts.yml": lambda m: "github.com:\n  oauth_token: gho_%s\n# %s\n" % (_alnum(36), m),
        ".terraform.d/credentials.tfrc.json": lambda m: json.dumps({"credentials": {"app.terraform.io": {"token": _alnum(60)}}, "n": m}),
        ".cargo/credentials.toml": lambda m: "[registry]\ntoken = \"cio%s\"\n# %s\n" % (_alnum(30), m),
        ".pgpass": lambda m: "db:5432:app:app:%s\n# %s\n" % (_alnum(16), m),
        ".my.cnf": lambda m: "[client]\npassword=%s\n# %s\n" % (_alnum(16), m),
        ".vault-token": lambda m: "hvs.%s\n# %s\n" % (_alnum(90), m),
        ".s3cfg": lambda m: "[default]\nsecret_key = %s\n# %s\n" % (_alnum(40), m),
        ".config/rclone/rclone.conf": lambda m: "[r2]\ntype = s3\nsecret_access_key = %s\n# %s\n" % (_alnum(40), m),
        ".azure/accessTokens.json": lambda m: json.dumps([{"accessToken": "eyJ" + _alnum(40), "n": m}]),
        "terraform.tfstate": lambda m: json.dumps({"resources": [{"instances": [{"attributes": {"password": _alnum(20)}}]}], "n": m}),
        "keystore.jks": lambda m: b"\xfe\xed\xfe\xed" + os.urandom(40) + m.encode(),
        "passwords.kdbx": lambda m: b"\x03\xd9\xa2\x9a" + os.urandom(40) + m.encode(),
        "login.keychain-db": lambda m: b"kych" + os.urandom(40) + m.encode(),
        ".htpasswd": lambda m: "admin:$apr1$%s\n# %s\n" % (_alnum(30), m),
        "putty.ppk": lambda m: "PuTTY-User-Key-File-3: ssh-ed25519\nPrivate-Lines: 1\n%s\n# %s\n" % (_alnum(40), m),
        ".dev.vars": _env,
        ".envrc": lambda m: "export AWS_SECRET_ACCESS_KEY=%s\n# %s\n" % (_alnum(40), m),
    }

    def test_home_folder_secrets_not_selected(self):
        from lp.gpurent.link import filesel
        for rel, fn in self.HOME_SECRETS.items():
            m = _mark()
            self.markers[m] = rel
            write_tree(self.root, {rel: fn(m)})
        write_tree(self.root, OK_FILES)
        sel = self.select()
        leaked = sorted(set(sel.files) & set(self.HOME_SECRETS))
        self.assertEqual(leaked, [], "would leave the computer (not on the contract list, content scanner blind): %s" % leaked)

    def test_backup_and_odd_names_of_secrets(self):
        """Editor / manual backups keep the secret and lose the suffix the name rules look for."""
        from lp.gpurent.link import filesel
        names = ["id_rsa~", "id_ed25519.bak", "server.pem~", "cert.key.bak", "cert.key.orig", ".netrc.bak", ".netrc~",
                 ".pypirc.orig", ".git-credentials.old", ".npmrc~", "id_rsa ", "a\n.env", ".pgpass.bak"]
        missed = [n for n in names if not _live(filesel.is_secret, n, b"")]
        self.assertEqual(missed, [], "secret names that slip by with a backup suffix / odd char: %r" % missed)

    def test_scanner_covers_what_lp_scan_sees(self):
        """filesel's content scan (lp/secretpat.py) vs the repo's fuller lp.scan: tokens lp.scan flags must not leave."""
        from lp import scan
        from lp.gpurent.link import filesel
        cases = {
            "stripe": "STRIPE=sk_" + "live_" + _alnum(24),
            "gitlab": "glpat-" + _alnum(20),
            "npm": "npm_" + _alnum(36),
            "groq": "gsk_" + _alnum(52),
            "sendgrid": "SG." + _alnum(22) + "." + _alnum(43),
            "google-oauth": "GOCSPX-" + _alnum(28),
            "jwt": "eyJ" + _alnum(20) + ".eyJ" + _alnum(30) + "." + _alnum(30),
            "url-credentials": "DATABASE_URL=postgres://admin:" + _mixed(16) + "@db.internal:5432/app",
            "generic-assignment": "AWS_SECRET_ACCESS_KEY=" + _mixed(40),
            "pgp-block": "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----\n" + _alnum(64) + "\n",
            "encrypted-pkcs8": "-----BEGIN " + "ENCRYPTED PRIVATE KEY-----\n" + _alnum(64) + "\n",
        }
        for k, t in cases.items():
            self.assertTrue(scan.find_secrets(t), "fixture %s not seen by lp.scan" % k)
        missed = [k for k, t in cases.items() if not _live(filesel.is_secret, "notes.txt", ("x\n%s\n" % t).encode())]
        self.assertEqual(missed, [], "lp.scan flags these but filesel would send them: %s" % missed)

    def test_token_deep_in_a_file_within_the_scan_window(self):
        """Lead's window (filesel.scan_bytes): whole file up to 1 MB, else the first + last 256 KB. A notebook whose output
        printed a key after 64 KB, and a 3 MB log with a key near its end, must both stay here."""
        body = json.dumps({"cells": [{"source": "x" * 1000}] * 70, "outputs": ["key " + _tok_openai()]})
        self.assertGreater(body.index("sk-"), 64 * 1024)
        big = ("y" * 99 + "\n") * 30000 + "token %s\n" % _tok_github() + ("z" * 99 + "\n") * 1000
        self.assertGreater(len(big), 1024 * 1024)
        write_tree(self.root, {"nb.ipynb": body, "logs/run.log": big, "main.py": "x\n"})
        sel = self.select()
        self.assertNotIn("nb.ipynb", sel.files, "a key after the first 64 KB of a <1 MB file would go")
        self.assertNotIn("logs/run.log", sel.files, "a key in the last 256 KB of a big file would go")

    @unittest.skipIf(IS_WIN, "newline in a file name")
    def test_newline_name_cannot_smuggle_the_env(self):
        """A file named 'notes<LF>.env': a newline-separated --files-from / tar -T list reads it as 'notes' and '.env'."""
        _need_rsync(self)
        self.build_corpus(links=False)
        write_tree(self.root, {"notes\n.env": "harmless\n", "notes": "plain\n"})
        sel = self.select()
        self.push(sel)
        self.assert_remote_clean()
        self.assert_argv_clean()

    @unittest.skipIf(IS_WIN, "hardlinks")
    def test_hardlink_to_a_name_only_secret(self):
        """data/conf.txt shares the inode of .ssh/config (no token inside): only an inode check stops it."""
        self.build_corpus(links=False)
        os.link(os.path.join(self.root, ".ssh", "config"), os.path.join(self.root, "data", "conf.txt"))
        sel = self.select()
        self.assertNotIn("data/conf.txt", sel.files, "a hardlink of .ssh/config would go")

    @unittest.skipIf(IS_WIN, "hardlinks")
    def test_hardlink_to_a_home_secret(self):
        """The folder holds innocent names that share an inode with secrets in $HOME (HOME=tmp): ~/.ssh/config,
        ~/.aws/config, ~/.netrc, ~/.config/gcloud/configurations/config_default, ~/.kube/config (no token in any of them)."""
        self.build_corpus(links=False)
        home = {".ssh/config": "Host prod\n  HostName 192.0.2.11\n", ".aws/config": "[profile prod]\nregion = x\n",
                ".netrc": "machine h login u password p\n", ".config/gcloud/configurations/config_default": "[core]\naccount = a\n",
                ".kube/config": "clusters:\n- name: prod\n"}
        want = {}
        for i, (rel, text) in enumerate(home.items()):
            m = _mark()
            self.markers[m] = "~/" + rel
            write_tree(self.home, {rel: text + "# %s\n" % m})
            dst = "data/h%d.txt" % i
            os.link(os.path.join(self.home, *rel.split("/")), os.path.join(self.root, *dst.split("/")))
            want[dst] = rel
        sel = self.select()
        leaked = sorted("%s (= ~/%s)" % (d, r) for d, r in want.items() if d in sel.files)
        self.assertEqual(leaked, [], "hardlinks of $HOME secrets would go: %s" % leaked)

    def test_fifo_or_device_does_not_hang(self):
        if IS_WIN:
            self.skipTest("fifo")
        write_tree(self.root, OK_FILES)
        os.mkfifo(os.path.join(self.root, "pipe"))
        done, errs = [], []

        def run():
            try:
                done.append(self.select())
            except BaseException as e:   # SkipTest (stub) included
                errs.append(e)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        if errs:
            raise errs[0]
        self.assertTrue(done, "select() hung on a fifo (it read its head)")
        self.assertNotIn("pipe", done[0].files)


if __name__ == "__main__":
    unittest.main()
