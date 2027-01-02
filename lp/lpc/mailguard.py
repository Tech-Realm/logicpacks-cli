"""What `lpc mail` may put in a message from the local disk (--attach on send/draft/reply/forward, --text-file).

A prompt-injected agent must not be able to mail ~/.ssh/id_ed25519 (or an AWS key, a .env, the LogicPacks vault) out, not
as a draft and not with --dry-run then --yes. So before lpmail runs, every such path is checked here, and a refused file
never reaches lpmail:

  1. the path as given (made absolute) AND the real file (symlinks followed) are checked by name:
     ~/.ssh, ~/.aws, ~/.gnupg, ~/.azure, ~/.kube, ~/.config/gcloud, ~/.config/gh, ~/.docker/config.json, ~/.netrc, ~/.pypirc,
     ~/.npmrc, ~/.git-credentials (~ is %USERPROFILE% on Windows; there %APPDATA%\\gcloud and %APPDATA%\\GitHub CLI too),
     the LogicPacks home (LP_HOME, ~/.logicpacks) except its mail/ and spaces/ folders, and
     the shared secret-file rules (is_secret below: the GPU file selector's) (.env*, *.pem/*.key/*.p12/*.pfx, id_rsa..., tfstate,
     credentials files, vaults, keychains, anywhere), plus id_* and *.ppk/*.jks/*.keystore;
  2. a hard link (st_nlink > 1) to a file in those home folders is refused;
  3. the content (whole file up to 1 MB, else its first and last 256 KB: scan_bytes) is scanned with lp.secretpat
     for private key blocks and live-looking tokens.
A refusal is exit 13 (forbidden). The one way past it: `--with-secrets PATH` naming that exact file, honoured only for a
person at a terminal (never with --json, --no-input, without a TTY, or for lpmail's agent route), after a typed yes that
--yes does not answer. lpmail 0.1.1 and later check the same places again on the files they read (the agent's
draft attachments included); lpmail 0.1.0 did not, so there this was the only check.
Nothing here prints or returns file content.
"""
import os
import re
import stat
import sys

from lp import secretpat

from . import out

HOME_DIRS = (".ssh", ".aws", ".gnupg", ".azure", ".kube", ".config/gcloud", ".config/gh")
HOME_FILES = (".docker/config.json", ".netrc", "_netrc", ".pypirc", ".npmrc", ".git-credentials")
# Windows keeps some sign-ins under %APPDATA% instead of the home folder (gcloud, the GitHub CLI's hosts.yml)
APPDATA_DIRS = ("gcloud", "github cli")
LP_OPEN = ("mail", "spaces")                                      # the LogicPacks home parts that hold user files
LP_MAIL_STATE = ("accounts.json", "dryruns.json", "picks.json", "server")
_LP_SECRET = re.compile(r"(vault|keys|keyd|identity|auth|consent|token|session|credential|cloudflare)")
_KEY_NAME = re.compile(r"(?:id_.+|.*\.(?:pem|key|p12|pfx|ppk|jks|keystore))")
_FOLD = sys.platform == "darwin" or sys.platform.startswith("win")
LP_WALK_CAP = 2000


# ------------------------------------------------------------------ the secret-file rules
# The same rules as the GPU file selector's (lp/gpurent/link/filesel.py on the 1.1.2 line: is_secret, scan_bytes,
# home_secret_inodes), carried here so lpc mail behaves the same without that package. Keep the two in step.
SCAN_WHOLE = 1024 * 1024        # files up to this size are scanned whole
SCAN_EDGE = 256 * 1024          # bigger files: their first and last SCAN_EDGE bytes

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
                                add(e.path)         # os.lstat: DirEntry.stat() has no st_ino/st_dev on Windows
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


class Refused(Exception):
    """A file that must not go out; str() is a short reason (never content)."""


def _norm(p):
    p = os.path.normpath(p)
    return os.path.normcase(p).lower() if _FOLD else p


def _rel(p, base):
    """p below base as a list of parts, or None."""
    p, base = _norm(p), _norm(base)
    if p == base:
        return []
    if p.startswith(base.rstrip(os.sep) + os.sep):
        return [x for x in p[len(base.rstrip(os.sep)) + 1:].split(os.sep) if x]
    return None


def _homes():
    home = os.path.expanduser("~")
    lp = [os.path.join(home, ".logicpacks")]
    if os.environ.get("LP_HOME"):
        lp.append(os.path.abspath(os.environ["LP_HOME"]))
    both = []
    for h in lp:
        both += [h, os.path.realpath(h)]
    return home, [home, os.path.realpath(home)], both


def _appdata():
    a = os.environ.get("APPDATA")
    return [a, os.path.realpath(a)] if a and os.path.isabs(a) else []


def _split_homes(home, lp_homes):
    if home is None:
        _h, homes, lp_homes = _homes()
        return homes, lp_homes
    return [home], list(lp_homes or ())


def _place_reason(path, homes, lp_homes, mail_state=LP_MAIL_STATE, appdata=None):
    """(reason or None, the path inside a LogicPacks home's mail/ or spaces/ or None): the home key folders and files
    (and the %APPDATA% ones on Windows) and the LogicPacks home, by place only."""
    for h in homes:
        r = _rel(path, h)
        if r:
            low = "/".join(x.lower() for x in r)
            for d in HOME_DIRS:
                if low == d or low.startswith(d + "/"):
                    return "a key or sign-in folder (~/%s)" % d, None
            if low in HOME_FILES:
                return "a sign-in file (~/%s)" % low, None
    for a in (appdata or ()):
        r = _rel(path, a)
        if r and r[0].lower() in APPDATA_DIRS:
            return "a key or sign-in folder (%%APPDATA%%\\%s)" % r[0], None
    for h in lp_homes:
        r = _rel(path, h)
        if r is None:
            continue
        if not r or r[0].lower() not in LP_OPEN or any(_LP_SECRET.match(x.lower()) for x in r) or \
                (r[0].lower() == "mail" and len(r) > 1 and r[1].lower() in mail_state):
            return "the LogicPacks home (keys, vault, sign-ins)", None
        return None, "/".join(r)
    return None, None


def name_reason(path, home=None, lp_homes=None):
    """Why this path (absolute) is never mailed, by its name and place only, or None. No disk access."""
    appdata = _appdata() if home is None else ()
    homes, lp_homes = _split_homes(home, lp_homes)
    why, inside = _place_reason(path, homes, lp_homes, appdata=appdata)
    if why:
        return why
    check = inside        # mail/ or spaces/: the usual name rules below, on the part inside the home
    if check is None:
        check = os.path.abspath(path).replace("\\", "/").lstrip("/")
    why = is_secret(check)
    if why:
        return "a key or sign-in file (%s)" % why
    base = os.path.basename(path).lower()
    if _KEY_NAME.fullmatch(base) and not base.endswith(".pub"):
        return "a key file (%s)" % ("ssh key name" if base.startswith("id_") else os.path.splitext(base)[1])
    return None


def _lp_secret_inodes(lp_homes):
    """(dev, ino) of files in the LogicPacks homes outside mail/ and spaces/ (only asked for a file with st_nlink > 1)."""
    got, seen = set(), 0
    for h in set(lp_homes):
        if not os.path.isdir(h):
            continue
        for d, dirs, files in os.walk(h):
            if _norm(d) == _norm(h):
                dirs[:] = [x for x in dirs if x.lower() not in LP_OPEN and x != "bin"]
            for f in files:
                seen += 1
                if seen > LP_WALK_CAP:
                    return got
                try:
                    st = os.lstat(os.path.join(d, f))
                    if stat.S_ISREG(st.st_mode):
                        got.add((st.st_dev, st.st_ino))
                except OSError:
                    pass
    return got


def check(path):
    """The real path of a file that may be mailed; Refused(reason) if not; OSError if it is not a readable regular file."""
    home, _homes_, lp_homes = _homes()
    given = os.path.abspath(path)
    why = name_reason(given)
    real = os.path.realpath(given)
    if not why and real != given:
        why = name_reason(real)
    if why:
        raise Refused(why)
    st = os.stat(real)
    if not stat.S_ISREG(st.st_mode):
        raise OSError("not a regular file: %s" % path)
    if st.st_nlink > 1:
        ino = (st.st_dev, st.st_ino)
        if ino in home_secret_inodes(home) or ino in _lp_secret_inodes(lp_homes):
            raise Refused("a hard link to a key or sign-in file")
    kind = secretpat.first_kind(scan_bytes(real))
    if kind:
        raise Refused("it holds a private key" if kind == "private-key" else "it holds a live-looking token (%s)" % kind)
    return real


def _same(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return _norm(os.path.realpath(a)) == _norm(os.path.realpath(b))


def guard(paths, with_secrets=(), agent=False):
    """Check every local file a message would carry. Returns the real paths the person let through with --with-secrets
    (to pass to lpmail as --allow-secret). out.Fail: forbidden for a refused file, not_found for a missing one, usage for
    a --with-secrets that names no attached file."""
    with_secrets = list(with_secrets or ())
    person = out.interactive() and not agent
    if with_secrets and not person:
        raise out.Fail("forbidden", "--with-secrets is only honoured for a person at a terminal (not with --json, --no-input, "
                       "without a terminal, or for an agent)", hint="run the command yourself in a terminal")
    for w in with_secrets:
        if not any(_same(w, p) for p in paths if os.path.exists(p)):
            raise out.Fail("usage", "--with-secrets %s: that exact file is not attached" % out.shown_arg(w))
    allowed = []
    for p in paths:
        try:
            check(p)
        except Refused as e:
            if any(_same(w, p) for w in with_secrets):
                sys.stderr.write("%s: %s. Mail it anyway? Type yes: " % (p, e))
                sys.stderr.flush()
                if (sys.stdin.readline() or "").strip().lower() != "yes":
                    raise out.Fail("forbidden", "not attached: %s (%s)" % (p, e))
                allowed.append(os.path.realpath(p))
                continue
            raise out.Fail("forbidden", "never mailed: %s: %s" % (p, e),
                           hint="keys and sign-ins are never attached; a person at a terminal can name one file with "
                                "--with-secrets PATH")
        except FileNotFoundError:
            if agent:
                continue            # lpmail's attach policy answers (one answer for anything outside, no disk probing)
            raise out.Fail("not_found", "no such file to attach: %s" % p)
        except OSError as e:
            if agent:
                continue
            raise out.Fail("usage", "cannot attach %s: %s" % (p, e.strerror or e))
    return allowed


# ------------------------------------------------------------------ where `lpc mail save` may write
# A prompt-injected agent saving an incoming attachment as ~/.ssh/authorized_keys, ~/.bashrc, a LaunchAgent, a git hook or
# a command on PATH is remote code execution. Refused (exit 13), on the path as given and on the real folder + name:
#   the key/sign-in places above (~/.ssh/* included) and the LogicPacks home except mail/ and spaces/ (and never mail's
#   own state: accounts, picks, dry runs, server, drafts, cache); .env* / .envrc files; shell startup files anywhere;
#   autostart, LaunchAgents/Daemons, systemd units, cron, the Windows Startup folder; .git/hooks and .git/config; system
#   folders (/etc, /usr, /bin, ...); any folder on PATH; an existing executable; a symlink at the destination.
SHELL_RC = {".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".profile", ".zshrc", ".zprofile", ".zshenv",
            ".zlogin", ".zlogout", ".cshrc", ".tcshrc", ".kshrc", ".login", ".logout", ".xprofile", ".xsessionrc", ".xinitrc",
            ".pam_environment", ".envrc", "config.fish", "profile.ps1", "microsoft.powershell_profile.ps1", "crontab",
            "authorized_keys", "authorized_keys2", ".inputrc", ".wgetrc", ".curlrc", ".gitconfig", ".npmrc", ".pypirc"}
_RCE_PAIRS = ((".config", "autostart"), (".config", "systemd"), (".config", "fish"), ("library", "launchagents"),
              ("library", "launchdaemons"), ("library", "startupitems"), (".git", "hooks"), (".git", "config"),
              ("programs", "startup"), (".local", "bin"))
_SYSTEM_TOP = {"etc", "usr", "bin", "sbin", "boot", "lib", "lib32", "lib64", "opt", "system", "library", "applications"}
_WIN_TOP = {"windows", "program files", "program files (x86)", "programdata"}
MAIL_WRITE_STATE = LP_MAIL_STATE + ("drafts", "cache")


def write_reason(path, home=None, lp_homes=None):
    """Why `lpc mail save` must never write to this absolute path (by name and place only), or None."""
    appdata = _appdata() if home is None else ()
    homes, lp_homes = _split_homes(home, lp_homes)
    why, _inside = _place_reason(path, homes, lp_homes, MAIL_WRITE_STATE, appdata=appdata)
    if why:
        return why
    parts = [x.lower() for x in os.path.abspath(path).replace("\\", "/").split("/") if x]
    if not parts:
        return "not a file"
    base = parts[-1]
    if base in SHELL_RC:
        return "a shell startup or sign-in file (%s)" % base
    if base.startswith(".env"):
        return "an .env file"
    for i, p in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if (p, nxt) in _RCE_PAIRS:
            return "a folder whose files run by themselves (%s/%s)" % (p, nxt)
        if p.startswith("cron") or p.startswith("anacron"):
            return "a cron folder"
    top, sub = parts[0], parts[1:] + ["", ""]
    if re.match(r"^[a-z]:$", top):
        system = sub[0] in _WIN_TOP
    elif top == "private":            # macOS: /private/etc, /private/var (but its tmp and folders are temp space)
        system = sub[0] == "etc" or (sub[0] == "var" and sub[1] not in ("folders", "tmp"))
    elif top == "var":
        system = sub[0] not in ("folders", "tmp")
    else:
        system = top in _SYSTEM_TOP
    if system and len(parts) > 1:
        return "a system folder"
    return None


def _path_dirs():
    out = set()
    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        if d:
            out.add(_norm(os.path.realpath(os.path.abspath(d))))
    return out


def check_dest(path):
    """The real path `lpc mail save` may write (folder resolved, name kept); Refused(reason) if not. The folder must exist.
    An existing file there is lpmail's answer (exit 8 without --force), unless it is a link or an executable."""
    given = os.path.abspath(path)
    name = os.path.basename(given)
    if not name or name in (".", ".."):
        raise Refused("not a file name")
    parent = os.path.dirname(given)
    if not os.path.isdir(parent):
        raise FileNotFoundError("no such folder: %s" % parent)
    real = os.path.join(os.path.realpath(parent), name)
    why = write_reason(given) or (write_reason(real) if real != given else None)
    if why:
        raise Refused(why)
    if _norm(os.path.dirname(real)) in _path_dirs():
        raise Refused("a folder on PATH (a file saved there could run as a command)")
    for p in {given, real}:
        if os.path.islink(p):
            raise Refused("a symbolic link (lpc never writes through one)")
    try:
        st = os.lstat(real)
    except FileNotFoundError:
        return real
    if not stat.S_ISREG(st.st_mode):
        raise Refused("not a regular file")
    if st.st_mode & 0o111:   # lpc-posix-ok: on Windows os.lstat sets these bits for .exe/.bat/.cmd/.com, so it refuses those there too
        raise Refused("an executable file")
    return real


def guard_save(path):
    """check_dest as out.Fail: forbidden (refused), not_found (no folder)."""
    try:
        return check_dest(path)
    except Refused as e:
        raise out.Fail("forbidden", "never saved: %s: %s" % (path, e),
                       hint="save attachments to an ordinary folder (Downloads, Documents, the project)")
    except FileNotFoundError as e:
        raise out.Fail("not_found", str(e))
