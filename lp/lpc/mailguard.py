"""What `lpc mail` may put in a message from the local disk (--attach on send/draft/reply/forward, --text-file).

A prompt-injected agent must not be able to mail ~/.ssh/id_ed25519 (or an AWS key, a .env, the LogicPacks vault) out, not
as a draft and not with --dry-run then --yes. So before lpmail runs, every such path is checked here, and a refused file
never reaches lpmail:

  1. the path as given (made absolute) AND the real file (symlinks followed) are checked by name:
     ~/.ssh, ~/.aws, ~/.gnupg, ~/.azure, ~/.kube, ~/.config/gcloud, ~/.config/gh, ~/.docker/config.json, ~/.netrc, ~/.pypirc,
     ~/.npmrc, ~/.git-credentials (~ is %USERPROFILE% on Windows; there %APPDATA%\\gcloud and %APPDATA%\\GitHub CLI too),
     the LogicPacks home (LP_HOME, ~/.logicpacks) except its mail/ and spaces/ folders, and
     the shared secret rules of lp.gpurent.link.filesel.is_secret (.env*, *.pem/*.key/*.p12/*.pfx, id_rsa..., tfstate,
     credentials files, vaults, keychains, anywhere), plus id_* and *.ppk/*.jks/*.keystore;
  2. a hard link (st_nlink > 1) to a file in those home folders is refused;
  3. the content (whole file up to 1 MB, else its first and last 256 KB: filesel.scan_bytes) is scanned with lp.secretpat
     for private key blocks and live-looking tokens.
A refusal is exit 13 (forbidden). The one way past it: `--with-secrets PATH` naming that exact file, honoured only for a
person at a terminal (never with --json, --no-input, without a TTY, or for lpmail's agent route), after a typed yes that
--yes does not answer. lpmail (attach_policy.rs) checks the same places again on the bytes it reads.
Nothing here prints or returns file content.
"""
import os
import re
import stat
import sys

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


def _split_homes(home, lp_homes):
    if home is None:
        _h, homes, lp_homes = _homes()
        return homes, lp_homes
    return [home], list(lp_homes or ())


def _appdata():
    a = os.environ.get("APPDATA")
    return [a, os.path.realpath(a)] if a and os.path.isabs(a) else []


def _place_reason(path, homes, lp_homes, mail_state=LP_MAIL_STATE, appdata=None):
    """(reason or None, the path inside a LogicPacks home's mail/ or spaces/ or None): the home key folders and files and
    the LogicPacks home, by place only."""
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
    from lp.gpurent.link import filesel
    why, inside = _place_reason(path, homes, lp_homes, appdata=appdata)
    if why:
        return why
    check = inside        # mail/ or spaces/: the usual name rules below, on the part inside the home
    if check is None:
        check = os.path.abspath(path).replace("\\", "/").lstrip("/")
    why = filesel.is_secret(check)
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
    from lp import secretpat
    from lp.gpurent.link import filesel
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
        if ino in filesel.home_secret_inodes(home) or ino in _lp_secret_inodes(lp_homes):
            raise Refused("a hard link to a key or sign-in file")
    kind = secretpat.first_kind(filesel.scan_bytes(real))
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
    if st.st_mode & 0o111:   # lpc-posix-ok: on Windows os.lstat sets the x bits for .exe/.bat/.cmd/.com, the same refusal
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
