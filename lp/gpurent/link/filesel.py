"""Which files may leave this computer for a rented GPU. Owner: M17-filesel.

select(root) walks the folder and returns a Selection: the relative paths that may be copied, plus what was left out and why.

What is left out:
- ignored: .gitignore files (nested, with git's rules: `!` negation, `dir/` patterns, anchored `/x` and `a/b` patterns, `**`,
  `[...]` classes, `\\` escapes; deeper files win, last match wins, nothing under an ignored folder comes back), `.git/info/exclude`,
  `.lpcignore` files (same syntax, placed like .gitignore, beat the .gitignore in the same folder), extra_ignores (patterns relative to
  root, beat everything) and the defaults. Hard defaults, never re-included: .git, .lpc/, GPU-ACCESS.md. Soft defaults, which a
  `!node_modules` in .lpcignore can undo: node_modules, .venv, venv, __pycache__.
- skipped_large: regular files over 100 MB, as [(relpath, bytes)].
- skipped_secret: the hard denylist (names, case-insensitive: .ENV, ID_RSA; .env.example/.sample/.template go if clean) and files that hold a live-looking key (whole file up to 1 MB, else first + last 256 KB: scan_bytes)
  (lp/secretpat.py, the no-secrets scanner's patterns), as [(relpath, reason)]. Only exact relpaths named in with_secrets bypass it.
- skipped_other: symlinks that leave root, symlinked folders (never followed), broken links, fifos/sockets/devices, unreadable
  files, as [(relpath, reason)].

Symlinks: a link to a regular file inside root is listed (as the link's path) only if its target passes every check too; the
transfer should copy links as links (rsync -a, tar without -h). Folder links are never descended.
Hard links: the content scan runs on every file that would be sent, and a file with st_nlink > 1 that shares its (dev, inode)
with a file denied in this walk, or with one of the usual secrets in $HOME (~/.ssh, ~/.aws, ~/.netrc ...: home_secret_inodes),
is skipped as "hardlink-to-secret".
Names are matched after taking off backup forms (id_rsa~, cert.key.bak, .netrc.orig, "id_rsa ", vim swaps) and per line of a
name with a newline. Public key halves (*.pub) and .env.example/.sample/.template go unless the content scan flags them.
The content scan is lp/secretpat.py: lp.scan's rules (the one source), shapes plus the context rules (url credentials,
AWS_SECRET_ACCESS_KEY=..., bearer headers); those context rules skip binary files (a NUL in the first 8 KB).
pull_reason(relpath, head) is the same gate for files coming back (xfer.pull).
Names are kept as they are (spaces, unicode, leading "-", even a newline): transfers must use NUL-separated lists
(rsync --from0 --files-from, tar --null -T) and "--" before paths.
"""
import errno
import os
import re
import stat
from dataclasses import dataclass, field

from lp import secretpat

HEAD_BYTES = 64 * 1024          # kept for callers; the scan itself reads what scan_bytes() returns
SCAN_WHOLE = 1024 * 1024        # files up to this size are scanned whole
SCAN_EDGE = 256 * 1024          # bigger files: their first and last SCAN_EDGE bytes
MAX_FILE_BYTES = 100 * 1024 * 1024

try:                                                # note owns the names of its own files (GPU-ACCESS.md, .lpc/)
    from lp.gpurent.link.note import SYNC_IGNORES
except ImportError:                                 # note not merged yet / stub
    SYNC_IGNORES = ("GPU-ACCESS.md", ".lpc/")

# Never sent and never re-included by any ignore file, at ANY depth (so SYNC_IGNORES, which note writes at the root, are covered
# there and below). Compared lowercased: .LPC and gpu-access.MD too.
HARD_IGNORE_DIRS = {".git"} | {x.rstrip("/").lower() for x in SYNC_IGNORES if x.endswith("/")}
HARD_IGNORE_FILES = {".git"} | {x.lower() for x in SYNC_IGNORES if not x.endswith("/")}   # .git as a file: a gitlink
SOFT_DEFAULTS = ("node_modules/", ".venv/", "venv/", "__pycache__/")
IGNORE_FILES = (".gitignore", ".lpcignore")         # in this order: .lpcignore beats .gitignore


@dataclass
class Selection:
    root: str
    files: list = field(default_factory=list)          # relative POSIX paths, sorted, regular files only (no symlinks out of root)
    skipped_secret: list = field(default_factory=list)  # [(relpath, reason)], reason is a short word: "env-file", "private-key", "vault", "token-content", ...
    skipped_ignored: int = 0                            # count only
    total_bytes: int = 0
    skipped_large: list = field(default_factory=list)  # [(relpath, bytes)] regular files over MAX_FILE_BYTES
    skipped_other: list = field(default_factory=list)  # [(relpath, reason)]: "symlink-out", "symlink-dir", "broken-link", "special", "unreadable"
    with_secrets: list = field(default_factory=list)   # the relpaths that bypassed the denylist because the user named them


# ------------------------------------------------------------------ the secret denylist
_DIR_REASONS = {
    ".ssh": "ssh-dir", ".gnupg": "gpg-dir", ".logicpacks": "logicpacks-dir", ".lpc": "lpc-dir",
    ".aws": "cloud-creds", "gcloud": "cloud-creds", ".azure": "cloud-creds", ".kube": "cloud-creds",
}
_NAME_REASONS = {
    ".npmrc": "token-file", ".pypirc": "token-file", ".netrc": "token-file", "_netrc": "token-file",
    ".git-credentials": "token-file", ".pgpass": "token-file", ".htpasswd": "token-file", ".dockercfg": "token-file",
    "credentials": "cloud-creds", "vault.bin": "vault", ".vault_pass": "vault", ".vault-password": "vault",
    "gpu-access.md": "gpu-note", ".my.cnf": "token-file", ".s3cfg": "cloud-creds", ".vault-token": "vault",
    "rclone.conf": "cloud-creds",
}
_DATA_EXT = r"(?:json|ya?ml|toml|ini|xml|cfg|conf|txt|csv|env|properties)"
_NAME_RULES = [(re.compile(rx, re.S), why) for rx, why in (
    (r"\.env.*", "env-file"),                                # .env, .env.local, .envrc (templates: SHARED_TEMPLATES)
    (r".*\.env", "env-file"),                                # prod.env
    (r".*\.(?:pem|key|ppk)", "private-key"),
    (r"id_(?:rsa|ed25519|ecdsa|dsa)(?:[._-].*)?", "private-key"),
    (r".*\.(?:p12|pfx|jks|keystore)", "cert-bundle"),
    (r".*credentials.*\." + _DATA_EXT, "cloud-creds"),
    (r"service[-_]?account.*\.json", "cloud-creds"),
    (r"client[-_]?secret.*\.json", "cloud-creds"),
    (r"secrets?\." + _DATA_EXT, "secrets-file"),
    (r"(?:logicpacks-vault.*|.*\.vault|vault\.(?:bin|enc|db|json|ya?ml)|.*\.kdbx)", "vault"),
    (r".*\.tfstate(?:\..*)?", "tfstate"),
    (r".*\.keychain(?:-db)?", "keychain"),
)]
_PATH_REASONS = {(".docker", "config.json"): "token-file", ("gh", "hosts.yml"): "token-file"}
# editor / manual backups keep the secret and lose the suffix: stripped (repeatedly) before matching
_BACKUP_SUFFIXES = ("~", ".bak", ".orig", ".old", ".save", ".backup", ".swp", ".swo", ".swx", ".tmp")
_SWAP = (".swp", ".swo", ".swx")


def _candidates(name):
    """Lowercased forms of one path part to match: trailing/leading spaces and dots, backup suffixes (~ .bak .orig .old .save
    .swp ...) and emacs #autosave# marks taken off until nothing changes; a vim swap's leading dot (.id_rsa.swp); each line of
    a name with a newline in it."""
    out = set()
    todo = [name.lower()]
    todo += [x for x in todo[0].splitlines() if x]
    for n in todo:
        swap = False
        while True:
            m = n.strip(" \t\r\n\v\f")
            m = m.rstrip(".") if m.strip(".") else m
            if len(m) > 2 and m.startswith("#") and m.endswith("#"):
                m = m[1:-1]
            for suf in _BACKUP_SUFFIXES:
                if m.endswith(suf) and len(m) > len(suf):
                    swap = swap or suf in _SWAP
                    m = m[: -len(suf)]
                    break
            if m == n:
                break
            n = m
        out.add(n)
        if swap and n.startswith(".") and len(n) > 1:
            out.add(n[1:])
    return out


# env templates are meant to be shared: they go when the content scan finds nothing (lead decision, M17)
SHARED_TEMPLATES = {".env.example", ".env.sample", ".env.template"}


def _name_reason(relpath):
    parts = relpath.split("/")
    for d in parts:                          # the last part too: a bare ".ssh" (a link target, a folder) is denied
        for c in _candidates(d):
            if c in _DIR_REASONS:
                return _DIR_REASONS[c]
    parent = parts[-2].lower() if len(parts) >= 2 else ""
    names = _candidates(parts[-1])
    for name in names:
        if name in SHARED_TEMPLATES or name.endswith(".pub"):   # shared templates and public key halves: content decides
            continue
        if name in _NAME_REASONS:
            return _NAME_REASONS[name]
        if (parent, name) in _PATH_REASONS:
            return _PATH_REASONS[(parent, name)]
        for rx, why in _NAME_RULES:
            if rx.fullmatch(name):
                return why
    return None


def is_secret(relpath, head=b""):
    """Reason string if relpath (and the bytes given, e.g. scan_bytes(path)) look like a secret, else None.
    Scans all of head (whatever the caller passes). Never returns or logs the content."""
    rel = str(relpath).replace("\\", "/").strip("/")
    why = _name_reason(rel)
    if why:
        return why
    if head:
        kind = secretpat.first_kind(head)
        if kind:
            return "private-key" if kind == "private-key" else "token-content"
    return None


def pull_reason(relpath, head=b""):
    """Reason a file coming BACK from the GPU box must not be written into the local folder, else None.

    For xfer.pull: anything is_secret blocks (so a remote .env / id_rsa / token file never overwrites or lands next to the local
    ones), plus the hard ignores (.git/, .lpc/, GPU-ACCESS.md at any depth: "git-dir", "lpc-state"). Pass scan_bytes(downloaded file) as
    head (after the download, before moving it into place) so the content scan runs too. This is the single gate for pull."""
    rel = str(relpath).replace("\\", "/").strip("/")
    parts = rel.lower().split("/")
    if any(d in HARD_IGNORE_DIRS for d in parts[:-1]) or parts[-1] in HARD_IGNORE_DIRS or parts[-1] in HARD_IGNORE_FILES:
        return "git-dir" if ".git" in parts else "lpc-state"
    if any(x in ("", ".", "..") for x in rel.split("/")):
        return "bad-path"
    return is_secret(rel, head)


# ------------------------------------------------------------------ gitignore matching
def _class_re(p, i):
    """Translate the [...] class starting at p[i]; (regex, next index) or (None, i) if it is not a closed class."""
    j = i + 1
    neg = j < len(p) and p[j] in "!^"
    if neg:
        j += 1
    body, first = [], True
    while j < len(p):
        c = p[j]
        if c == "]" and not first:
            inner = "".join(body)
            return ("[^/" + inner + "]" if neg else "(?!/)[" + inner + "]"), j + 1
        if c == "\\" and j + 1 < len(p):
            body.append(re.escape(p[j + 1]))
            j += 2
        else:
            body.append("\\" + c if c in "\\^[]" else c)
            j += 1
        first = False
    return None, i


def _glob_re(p):
    out, i, n = [], 0, len(p)
    while i < n:
        c = p[i]
        if c == "\\" and i + 1 < n:
            out.append(re.escape(p[i + 1]))
            i += 2
        elif p.startswith("**", i) and (i == 0 or p[i - 1] == "/") and (i + 2 == n or p[i + 2] == "/"):
            if i + 2 == n:                       # trailing /** : everything inside
                out.append(".*")
                i += 2
            else:                                # **/ : zero or more folders
                out.append("(?:.*/)?")
                i += 3
        elif c == "*":
            while i < n and p[i] == "*":         # any other ** is a plain *
                i += 1
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            rx, j = _class_re(p, i)
            if rx is None:
                out.append(re.escape(c))
                i += 1
            else:
                out.append(rx)
                i = j
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def parse_line(line):
    """(negate, dir_only, regex source matched against the path relative to the ignore file's folder) or None."""
    line = line.rstrip("\r\n")
    # trailing spaces are dropped unless escaped with a backslash
    stripped = line.rstrip(" ")
    if stripped != line and stripped.endswith("\\") and not stripped.endswith("\\\\"):
        stripped += " "
    line = stripped
    if not line or line.startswith("#"):
        return None
    neg = line.startswith("!")
    if neg:
        line = line[1:]
    elif line.startswith("\\!") or line.startswith("\\#"):
        line = line[1:]
    dir_only = line.endswith("/") and not line.endswith("\\/")
    if dir_only:
        line = line.rstrip("/")
    if not line:
        return None
    anchored = "/" in line
    line = line.lstrip("/")
    if not line:
        return None
    rx = _glob_re(line)
    if not anchored:
        rx = "(?:.*/)?" + rx
    return neg, dir_only, rx


class Rules:
    """The patterns of one ignore file (or list), relative to folder `base` ("" = root).

    Consecutive patterns with the same sign are merged into one regex, so a long .gitignore costs a few regex calls per path."""

    def __init__(self, lines, base=""):
        self.base = base
        self.prefix_len = len(base) + 1 if base else 0
        parsed = [r for r in (parse_line(x) for x in lines) if r]
        groups = []                              # [neg, [any-kind sources], [dir-only sources]]
        for neg, dir_only, rx in parsed:
            if not groups or groups[-1][0] != neg:
                groups.append([neg, [], []])
            groups[-1][2 if dir_only else 1].append(rx)
        self.groups = []                         # reversed: the last group decides first
        for neg, anyk, diro in reversed(groups):
            a = re.compile("(?:%s)\\Z" % "|".join(anyk), re.S) if anyk else None
            d = re.compile("(?:%s)\\Z" % "|".join(diro), re.S) if diro else None
            self.groups.append((neg, a, d))
        self.empty = not self.groups

    def decide(self, rel, is_dir):
        """True ignored, False re-included, None no opinion. rel is relative to root and inside base."""
        r = rel[self.prefix_len:]
        for neg, a, d in self.groups:
            if (a is not None and a.match(r)) or (is_dir and d is not None and d.match(r)):
                return not neg
        return None


def _read_rules(dirpath, base, name):
    p = os.path.join(dirpath, name)
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            return None
        with open(p, "rb") as f:
            text = f.read(4 * 1024 * 1024).decode("utf-8", "replace")
    except OSError:
        return None
    r = Rules(text.splitlines(), base)
    return None if r.empty else r


def _ignored(chain, rel, is_dir):
    """chain: Rules from lowest to highest precedence."""
    for rules in reversed(chain):
        v = rules.decide(rel, is_dir)
        if v is not None:
            return v
    return False


class Matcher:
    """The ignore rules select() uses (hard defaults + SYNC_IGNORES, soft defaults, .git/info/exclude, every .gitignore/.lpcignore
    on the way down, extra_ignores), for one path at a time without a walk. For watch: paths that appear on the box.

    Ignore files are read from the LOCAL folder (root) and cached; call reset() after one of them changes. A path is ignored if
    it or any folder above it is (nothing under an ignored folder comes back), exactly as in select()."""

    def __init__(self, root, extra_ignores=(), check_fresh=False):
        if isinstance(extra_ignores, str):
            extra_ignores = [extra_ignores]
        self.root = os.path.realpath(root)
        self.check_fresh = check_fresh              # re-stat the ignore files on each path's way down (ignored() turns it on)
        self.extra = Rules(list(extra_ignores), "") if extra_ignores else None
        self.reset()

    def reset(self):
        top = [Rules(SOFT_DEFAULTS, "")]
        if os.path.isdir(os.path.join(self.root, ".git")):
            ex = _read_rules(os.path.join(self.root, ".git", "info"), "", "exclude")
            if ex:
                top.append(ex)
        self._stamps = {}
        self._top = top
        self._chains = {"": self._with_files(top, "")}

    def _dir(self, rel_dir):
        return os.path.join(self.root, *rel_dir.split("/")) if rel_dir else self.root

    def _stamp(self, rel_dir):
        out = []
        for name in IGNORE_FILES:
            try:
                st = os.lstat(os.path.join(self._dir(rel_dir), name))
                out.append((st.st_mtime_ns, st.st_size, st.st_ino))
            except OSError:
                out.append(None)
        return tuple(out)

    def _refresh(self, parts):
        """Drop cached chains under any folder on this path whose ignore files changed since they were read."""
        for i in range(len(parts)):
            rel_dir = "/".join(parts[:i])
            if rel_dir not in self._chains:
                return
            if self._stamps.get(rel_dir) != self._stamp(rel_dir):
                pre = rel_dir + "/"
                for k in [k for k in self._chains if k == rel_dir or not rel_dir or k.startswith(pre)]:
                    del self._chains[k]
                if not rel_dir:
                    self._chains[""] = self._with_files(self._top, "")
                return

    def _with_files(self, chain, rel_dir):
        chain = list(chain)
        self._stamps[rel_dir] = self._stamp(rel_dir)
        d = self._dir(rel_dir)
        if rel_dir and (os.path.islink(d) or not os.path.isdir(d)):
            return chain                             # never read ignore files through a link (or from nowhere)
        for name in IGNORE_FILES:
            r = _read_rules(d, rel_dir, name)
            if r:
                chain.append(r)
        return chain

    def _chain(self, rel_dir):
        c = self._chains.get(rel_dir)
        if c is None:
            parent = rel_dir.rsplit("/", 1)[0] if "/" in rel_dir else ""
            c = self._chains[rel_dir] = self._with_files(self._chain(parent), rel_dir)
        return c

    def ignored(self, relpath, is_dir=None):
        """True if select() would leave relpath out by an ignore rule (the secret denylist is separate: is_secret/pull_reason).
        is_dir: None = a trailing "/" or a local folder at that path means folder. Paths with "..", or absolute, are ignored."""
        rel = str(relpath).replace("\\", "/")
        trailing = rel.endswith("/")
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.strip("/")
        if not rel or str(relpath).startswith("/"):
            return True
        parts = rel.split("/")
        if any(x in ("", ".", "..") for x in parts):
            return True
        if self.check_fresh:
            self._refresh(parts)
        if is_dir is None:
            full = os.path.join(self.root, *parts)
            is_dir = trailing or (os.path.isdir(full) and not os.path.islink(full))
        for i, name in enumerate(parts):
            last = i == len(parts) - 1
            d = (not last) or is_dir
            low = name.lower()
            if (d and low in HARD_IGNORE_DIRS) or (not d and low in HARD_IGNORE_FILES):
                return True
            rel_dir = "/".join(parts[:i])
            chain = self._chain(rel_dir)
            if _ignored(chain + [self.extra] if self.extra else chain, "/".join(parts[:i + 1]), d):
                return True
        return False


_MATCHERS = {}


def ignored(relpath, root=None, is_dir=None, extra_ignores=()):
    """Would select() leave relpath out by an ignore rule? For watch (box-created paths). One cached Matcher per root (and
    extra_ignores); it re-reads an ignore file on the path's way down when that file's mtime/size changed."""
    root = os.path.realpath(root or os.getcwd())
    key = (root, tuple([extra_ignores] if isinstance(extra_ignores, str) else extra_ignores))
    m = _MATCHERS.get(key)
    if m is None:
        if len(_MATCHERS) > 64:
            _MATCHERS.clear()
        m = _MATCHERS[key] = Matcher(root, key[1], check_fresh=True)
    return m.ignored(relpath, is_dir)


# ------------------------------------------------------------------ the walk
def _read_n(fd, n):
    chunks = []
    while n > 0:
        b = os.read(fd, n)
        if not b:
            break
        chunks.append(b)
        n -= len(b)
    return b"".join(chunks)


def _read_head(path):
    """(bytes to scan, fstat result) of a regular file, opened without following links or blocking on fifos; None if not one.
    Whole file up to SCAN_WHOLE; bigger: first + last SCAN_EDGE bytes, joined by a newline (a key is never glued across)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if not hasattr(os, "O_NOFOLLOW") and os.path.islink(path):     # Windows: no O_NOFOLLOW; never read through a link
        raise OSError(errno.ELOOP, "a link, not a file", path)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size <= SCAN_WHOLE:
            return _read_n(fd, SCAN_WHOLE + 1), st
        first = _read_n(fd, SCAN_EDGE)
        os.lseek(fd, -SCAN_EDGE, os.SEEK_END)
        return first + b"\n" + _read_n(fd, SCAN_EDGE), st
    finally:
        os.close(fd)


# The usual secret places in $HOME, for the hard-link check (only files with st_nlink > 1 are compared, so this runs rarely)
HOME_SECRET_DIRS = (".ssh", ".aws", ".config/gcloud", ".logicpacks", ".kube", ".gnupg", ".azure", ".docker")
HOME_SECRET_FILES = (".netrc", ".npmrc", ".pypirc", ".git-credentials", ".pgpass", ".my.cnf", ".s3cfg", ".vault-token",
                     ".config/gh/hosts.yml", ".config/rclone/rclone.conf")
HOME_WALK_CAP = 5000


def _entry_lstat(entry):
    """lstat of a scandir entry with a real (st_dev, st_ino, st_nlink): on Windows DirEntry.stat() leaves those 0."""
    return os.lstat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False)


def home_secret_inodes(home=None, cap=HOME_WALK_CAP):
    """{(st_dev, st_ino)} of the regular files in the usual secret places under home ($HOME): lstat only, links never
    followed, at most `cap` entries looked at."""
    home = home or os.path.expanduser("~")
    out, seen = set(), 0

    def add(p):
        try:
            st = os.lstat(p)
        except OSError:
            return
        if stat.S_ISREG(st.st_mode):
            out.add((st.st_dev, st.st_ino))

    for rel in HOME_SECRET_FILES:
        add(os.path.join(home, *rel.split("/")))
    for rel in HOME_SECRET_DIRS:
        top = os.path.join(home, *rel.split("/"))
        if os.path.islink(top) or not os.path.isdir(top):
            continue
        stack = [top]
        while stack and seen < cap:
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        seen += 1
                        if seen > cap:
                            break
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                st = _entry_lstat(e)
                                out.add((st.st_dev, st.st_ino))
                        except OSError:
                            pass
            except OSError:
                pass
    return out


def scan_bytes(path):
    """The bytes the secret scan looks at for the file at path (pass them to is_secret / pull_reason as head): the whole file up
    to 1 MB, else its first + last 256 KB. Never follows a final symlink, never blocks on a fifo; OSError if it is not a regular
    file or can't be read."""
    got = _read_head(path)
    if got is None:
        raise OSError("not a regular file: %s" % path)
    return got[0]


def _inside(real, root_real):
    return real == root_real or real.startswith(root_real.rstrip(os.sep) + os.sep)


def _norm_named(p):
    """A --with-secrets value as a root-relative POSIX path, or ValueError. Exact relpaths only: no globs are expanded."""
    if not isinstance(p, str) or not p or "\0" in p:
        raise ValueError("--with-secrets: not a path: %r" % (p,))
    q = p.replace(os.sep, "/") if os.sep != "/" else p
    if q.startswith("/") or os.path.isabs(p) or re.match(r"^[A-Za-z]:", q):
        raise ValueError("--with-secrets takes paths relative to the folder, not %r" % p)
    while q.startswith("./"):
        q = q[2:]
    parts = q.split("/")
    if not q or any(x in ("", ".", "..") for x in parts):
        raise ValueError("--with-secrets takes a plain relative path inside the folder, not %r" % p)
    return q


def select(root, with_secrets=(), extra_ignores=()):
    """Walk root: .gitignore + .lpcignore (+ default ignores: .git, node_modules, .venv, __pycache__, .lpc/) + the secret denylist.
    with_secrets: relpaths the user named with --with-secrets; only those bypass is_secret (and the ignore files, since a .env is
    nearly always gitignored). Each must be an existing regular file (or a link to one) inside root, else ValueError."""
    if isinstance(with_secrets, str):
        with_secrets = [with_secrets]
    if isinstance(extra_ignores, str):
        extra_ignores = [extra_ignores]
    root_real = os.path.realpath(root)
    if not os.path.isdir(root_real):
        raise ValueError("not a folder: %s" % root)
    sel = Selection(root=root_real)

    named = {}
    for p in with_secrets:
        rel = _norm_named(p)
        full = os.path.join(root_real, *rel.split("/"))
        real = os.path.realpath(full)
        if not os.path.lexists(full):
            raise ValueError("--with-secrets %s: no such file in %s" % (p, root_real))
        if not _inside(real, root_real) or not _inside(os.path.realpath(os.path.dirname(full)), root_real):
            raise ValueError("--with-secrets %s: leaves the folder" % p)
        try:
            st = os.stat(real)
        except OSError:
            raise ValueError("--with-secrets %s: cannot read it" % p)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("--with-secrets %s: not a regular file (name files one by one, not folders)" % p)
        named[rel] = st.st_size

    soft = Rules(SOFT_DEFAULTS, "")
    top = [soft]
    if os.path.isdir(os.path.join(root_real, ".git")):
        ex = _read_rules(os.path.join(root_real, ".git", "info"), "", "exclude")
        if ex:
            top.append(ex)
    extra = Rules(list(extra_ignores), "") if extra_ignores else None

    files, total = [], 0
    denied_inodes, multi = set(), []         # (dev, ino) of denied files; (rel, dev, ino, size) of files with st_nlink > 1

    def _deny_inode(entry):
        try:
            st = _entry_lstat(entry)
            denied_inodes.add((st.st_dev, st.st_ino))
        except OSError:
            pass
    links = []                                   # (rel, target rel) in-root file links, checked after the walk

    stack = [(root_real, "", top)]             # a stack, not recursion: any depth works
    while stack:
        dirpath, rel_dir, chain = stack.pop()
        chain = list(chain)
        for name in IGNORE_FILES:
            r = _read_rules(dirpath, rel_dir, name)
            if r:
                chain.append(r)
        full_chain = chain + [extra] if extra else chain
        try:
            with os.scandir(dirpath) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            if rel_dir:
                sel.skipped_other.append((rel_dir, "unreadable"))
            continue
        subdirs = []
        for e in entries:
            name = e.name
            rel = rel_dir + "/" + name if rel_dir else name
            low = name.lower()
            try:
                is_link = e.is_symlink()
                is_dir = (not is_link) and e.is_dir(follow_symlinks=False)
            except OSError:
                sel.skipped_other.append((rel, "unreadable"))
                continue
            if (is_dir and low in HARD_IGNORE_DIRS) or (not is_dir and low in HARD_IGNORE_FILES):
                sel.skipped_ignored += 1
                continue
            if _ignored(full_chain, rel, is_dir):
                sel.skipped_ignored += 1
                if not is_dir and not is_link and _name_reason(rel):
                    _deny_inode(e)                   # a gitignored .env can still have a hard link elsewhere
                continue
            if is_dir:
                subdirs.append((e.path, rel))
                continue
            if is_link:
                links.append((rel, e.path))
                continue
            try:
                if not e.is_file(follow_symlinks=False):
                    sel.skipped_other.append((rel, "special"))
                    continue
            except OSError:
                sel.skipped_other.append((rel, "unreadable"))
                continue
            why = _name_reason(rel)
            if why:
                sel.skipped_secret.append((rel, why))
                _deny_inode(e)
                continue
            try:
                got = _read_head(e.path)
            except OSError:
                sel.skipped_other.append((rel, "unreadable"))
                continue
            if got is None:
                sel.skipped_other.append((rel, "special"))
                continue
            head, st = got
            size = st.st_size
            why = is_secret(rel, head)
            if why:
                sel.skipped_secret.append((rel, why))
                denied_inodes.add((st.st_dev, st.st_ino))
                continue
            if st.st_nlink > 1:
                multi.append((rel, st.st_dev, st.st_ino, size))
            if size > MAX_FILE_BYTES:
                sel.skipped_large.append((rel, size))
                continue
            files.append(rel)
            total += size
        for path, rel in reversed(subdirs):
            stack.append((path, rel, chain))

    # symlinks: only to regular files inside root whose target also passes; never followed into folders
    for rel, path in links:
        if rel in named:
            continue
        try:
            real = os.path.realpath(path)
        except OSError:
            sel.skipped_other.append((rel, "broken-link"))
            continue
        if not _inside(real, root_real) or real == root_real:
            sel.skipped_other.append((rel, "symlink-out"))
            continue
        try:
            st = os.stat(real)
        except OSError:
            sel.skipped_other.append((rel, "broken-link"))
            continue
        if stat.S_ISDIR(st.st_mode):
            sel.skipped_other.append((rel, "symlink-dir"))
            continue
        if not stat.S_ISREG(st.st_mode):
            sel.skipped_other.append((rel, "special"))
            continue
        target_rel = os.path.relpath(real, root_real).replace(os.sep, "/")
        tparts = target_rel.lower().split("/")
        if any(d in HARD_IGNORE_DIRS for d in tparts[:-1]) or tparts[-1] in HARD_IGNORE_FILES:
            sel.skipped_secret.append((rel, "lpc-dir" if ".lpc" in tparts[:-1] else "ignored-target"))
            continue
        why = _name_reason(rel) or _name_reason(target_rel)
        if not why:
            try:
                got = _read_head(real)
            except OSError:
                sel.skipped_other.append((rel, "unreadable"))
                continue
            if got is None:
                sel.skipped_other.append((rel, "special"))
                continue
            why = is_secret(target_rel, got[0])
        if why:
            sel.skipped_secret.append((rel, why))
            continue
        if st.st_nlink > 1:
            multi.append((rel, st.st_dev, st.st_ino, st.st_size))
        if st.st_size > MAX_FILE_BYTES:
            sel.skipped_large.append((rel, st.st_size))
            continue
        files.append(rel)
        total += st.st_size

    # hard links: a file that shares its inode with a denied file in the folder, or with a usual secret in $HOME, stays
    if multi:
        home = None
        gone = set()
        for rel, dev, ino, size in multi:
            if (dev, ino) not in denied_inodes:
                if home is None:
                    home = home_secret_inodes()
                if (dev, ino) not in home:
                    continue
            gone.add(rel)
            sel.skipped_secret.append((rel, "hardlink-to-secret"))
            if size <= MAX_FILE_BYTES:
                total -= size
        if gone:
            files = [f for f in files if f not in gone]
            sel.skipped_large = [x for x in sel.skipped_large if x[0] not in gone]

    # the user's named secrets: in, whatever the ignore files or the denylist say
    if named:
        drop = set(named)
        sel.skipped_secret = [x for x in sel.skipped_secret if x[0] not in drop]
        sel.skipped_large = [x for x in sel.skipped_large if x[0] not in drop]
        have = set(files)
        for rel, size in named.items():
            if rel not in have:
                files.append(rel)
                total += size
        sel.with_secrets = sorted(named)

    sel.files = sorted(files)
    sel.total_bytes = total
    sel.skipped_secret.sort()
    sel.skipped_large.sort()
    sel.skipped_other.sort()
    return sel
