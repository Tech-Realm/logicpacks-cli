"""push / pull a folder to / from a rental. Owner: M17-xfer.

rsync when both ends have a real rsync (>= 3), else tar over the same ssh (Windows, and boxes without rsync). Both directions,
same file lists, same results. Names are passed as NUL-separated lists (never through a shell), remote paths are quoted once,
and `--` / `./` keep any name that starts with "-" from being read as an option: spaces, quotes, $(), leading dashes and
unicode in folder and file names are all fine. Names with a newline are skipped (never misread).

push sends exactly sel.files, and re-checks each one right before sending (filesel.is_secret on its name and scan bytes): a
file that turned into a secret after select() is dropped and reported in Result.skipped_secret. --with-secrets names
(sel.with_secrets) are the only exception.

pull never writes a secret: everything comes into a staging folder (root/.lpc/pull-*), each file is checked with
filesel.pull_reason(rel, filesel.scan_bytes(staged copy)), an existing local secret is never overwritten, and only approved
files are moved into place. Nothing is written through a symlinked folder or outside root.

Symlinks: copied AS LINKS only when the link is relative and resolves to a regular file inside root (both ways; rsync -a --safe-links, tar
without -h). A pulled link never replaces an existing file or folder. Any other link is skipped and listed in
Result.skipped_other as (rel, "link-outside"); a link to a folder is "link-dir", to nothing "link-dangling". On the tar path
each file is opened without following links (O_NOFOLLOW; Windows: no reparse points) and re-scanned from that same handle.

Skip-unchanged: rsync's own quick check; on the tar path the box's sha256sum, else size + mtime (GNU or BSD stat), else
everything is sent.
"""
import hashlib
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
from dataclasses import dataclass, field

from . import filesel
from . import remote as _remote

IS_WIN = sys.platform.startswith("win")

# never listed or pulled from the box (filesel's hard/soft ignores + the secret folders)
PRUNE_DIRS = (".git", "node_modules", ".venv", "__pycache__", ".lpc", ".logicpacks", ".ssh", ".aws", "gcloud")

PROXY_MSG = ("this provider's ssh proxy can't copy files; use the direct ssh port")
NO_TOOLS_MSG = "the GPU image has no GNU tar or rsync; use --image pytorch"


@dataclass
class Result:
    ok: bool
    sent: int = 0          # files (links count as files, 0 bytes)
    bytes: int = 0
    method: str = "rsync"  # rsync | tar
    changed: list = field(default_factory=list)   # relpaths written on the receiving side
    error: str = ""
    skipped_secret: list = field(default_factory=list)   # [(relpath, reason)] not sent / not written; never content
    skipped_other: list = field(default_factory=list)    # [(relpath, reason)]: "link-outside", "link-dir", "unreadable", ...


class XferError(OSError):
    pass


# ---------------------------------------------------------------- secrets

def is_secret(relpath, head=b""):
    return filesel.is_secret(relpath, head)


def pull_reason(relpath, head=b""):
    return filesel.pull_reason(relpath, head)


def _scan(path):
    """filesel.scan_bytes, or None if it can't be read (callers treat that as "don't")."""
    try:
        return filesel.scan_bytes(path)
    except OSError:
        return None


def _local_secret(rel, path):
    """reason the existing local file at path must not be overwritten, else None."""
    b = _scan(path)
    if b is None:
        return "local-unreadable"
    why = is_secret(rel, b)
    return ("local-" + why) if why else None


# ---------------------------------------------------------------- paths

def _safe_rel(rel):
    """a relative POSIX path that stays inside root, else None."""
    if not rel or "\x00" in rel or "\n" in rel or "\r" in rel:
        return None
    rel = rel.replace("\\", "/") if IS_WIN else rel
    while rel.startswith("./"):
        rel = rel[2:]
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    if IS_WIN and any(("\\" in p or ":" in p or p.rstrip(". ") != p) for p in parts):
        return None
    return rel


def _local(root, rel):
    return os.path.join(root, *rel.split("/"))


def _inside(root, path):
    """path (and every existing parent below root) is not a symlink, and it resolves inside root."""
    rr = os.path.realpath(root)
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return False
    cur = os.path.abspath(root)
    for part in ([] if rel == os.curdir else rel.split(os.sep)):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return False
    rp = os.path.realpath(path)
    return rp == rr or rp.startswith(rr.rstrip(os.sep) + os.sep)


def _parents_ok(root, path):
    """every existing parent folder of path below root is a real folder (no links), and path's folder is inside root."""
    return _inside(root, os.path.dirname(path))


def _link_target_rel(rel, target):
    """root-relative POSIX path a link at rel with this target points to, if the target is relative and stays inside
    root; else None."""
    if not target or "\x00" in target or "\n" in target:
        return None
    t = target.replace("\\", "/") if IS_WIN else target
    if t.startswith("/") or re.match(r"^[A-Za-z]:", t) or (IS_WIN and "\\" in target and ":" in target):
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(rel), t))
    if joined in (".", "..") or joined.startswith("../") or joined.startswith("/"):
        return None
    return joined


def _local_link_ok(root, rel, path):
    """(ok, target string, target realpath) for a local symlink at path: relative, resolving to a regular file inside root."""
    try:
        target = os.readlink(path)
    except OSError:
        return False, None, None
    trel = _link_target_rel(rel, target)
    if trel is None:
        return False, target, None
    real = os.path.realpath(path)
    rr = os.path.realpath(root)
    if not (real.startswith(rr.rstrip(os.sep) + os.sep)) or not os.path.isfile(real):
        return False, target, None
    return True, target, real


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _same(local_path, meta):
    """the box's meta ("sha:<hex>" or "sm:<size>:<mtime>") matches the local regular file."""
    if not meta or not os.path.isfile(local_path) or os.path.islink(local_path):
        return False
    try:
        if meta.startswith("sha:"):
            return _sha(local_path) == meta[4:]
        if meta.startswith("sm:"):
            _, size, mtime = meta.split(":")
            st = os.stat(local_path)
            return st.st_size == int(size) and int(st.st_mtime) == int(mtime)
    except (OSError, ValueError):
        return False
    return False


def _nul(rels, prefix=""):
    return b"".join((prefix + r).encode("utf-8", "surrogateescape") + b"\0" for r in rels)


def _dec(b):
    return b.decode("utf-8", "surrogateescape")


def _err(proc_or_text, what):
    t = proc_or_text if isinstance(proc_or_text, str) else _dec(proc_or_text.stderr or b"")
    t = " ".join(t.strip().splitlines()[-3:])[:400]
    return "%s failed%s" % (what, (": " + t) if t else "")


# ---------------------------------------------------------------- what the box can do

_OK = b"LPC-OK"


def probe(remote, mkdir=None):
    """One ssh: (mkdir -p remote_dir,) does the box run commands at all, rsync there, a tar that takes --null -T (GNU tar,
    bsdtar; busybox's does not). Cached on the Remote (the mkdir runs every time it is asked for). Raises XferError with a
    clear message: the provider's ssh proxy can't run commands, or the image has neither tool."""
    caps = remote._caps
    known = "tar" in caps and "rsync" in caps
    if known and (mkdir is None or str(mkdir) in caps.setdefault("dirs", set())):
        return caps                           # asked before and nothing failed since: no ssh
    cmd = ""
    if mkdir is not None:
        cmd = "mkdir -p -- %s || exit 3; " % _remote.shell_path(mkdir)
    cmd += ("printf 'LPC-OK '; "
            "if command -v rsync >/dev/null 2>&1; then printf 'rsync=yes '; else printf 'rsync=no '; fi; "
            "if printf '' | tar -c -f /dev/null --null --no-recursion -T - >/dev/null 2>&1; then echo tar=yes; "
            "else echo tar=no; fi")
    try:
        r = remote.run(cmd, timeout=120)
    except subprocess.TimeoutExpired:
        raise XferError("the GPU did not answer over ssh in time")
    if r.returncode == 255:
        raise XferError(_err(r, "ssh to the GPU"))
    if _OK not in r.stdout:
        raise XferError(PROXY_MSG)
    if r.returncode == 3:
        raise XferError(_err(r, "creating %s on the GPU" % mkdir))
    line = r.stdout[r.stdout.index(_OK):].split(b"\n")[0]
    caps["rsync"] = b"rsync=yes" in line
    caps["tar"] = b"tar=yes" in line
    if mkdir is not None:
        caps.setdefault("dirs", set()).add(str(mkdir))
    return caps


def forget(remote, remote_dir=None):
    """drop what probe() learnt (after a failure): the next push / pull asks the box again."""
    caps = remote._caps
    caps.pop("rsync", None)
    caps.pop("tar", None)
    if remote_dir is None:
        caps.pop("dirs", None)
    else:
        caps.get("dirs", set()).discard(str(remote_dir))


def _method(remote, caps):
    """local rsync argv when both ends have rsync, else None (tar). XferError if the box has neither."""
    rb = _remote.rsync_bin()
    if rb and caps.get("rsync"):
        return rb
    if not caps.get("tar"):
        raise XferError(NO_TOOLS_MSG if not caps.get("rsync") else
                        "this computer has no rsync (>= 3) and the GPU image has no GNU tar; use --image pytorch")
    return None


# ---------------------------------------------------------------- remote listing

def _prune_expr():
    return "\\( " + " -o ".join("-name %s" % shlex.quote(d) for d in PRUNE_DIRS) + " \\) -prune -o"


_MARK = b"LPC-META"


def _meta_cmd(feed):
    """shell that reads a NUL name list from `feed` (a pipeline) and prints one kind line (S, G, B or N) then per-file meta."""
    return ("if command -v sha256sum >/dev/null 2>&1; then echo S; %s | xargs -0 sha256sum 2>/dev/null; "
            "elif stat -c '%%s' . >/dev/null 2>&1; then echo G; %s | xargs -0 stat -c '%%s %%Y %%n' 2>/dev/null; "
            "elif stat -f '%%z' . >/dev/null 2>&1; then echo B; %s | xargs -0 stat -f '%%z %%m %%N' 2>/dev/null; "
            "else echo N; fi" % (feed, feed, feed))


def _unesc_sum_name(line):
    # GNU sha256sum: a line starting with "\" has \\ and \n escaped in the name
    if line.startswith(b"\\"):
        h, _, n = line[1:].partition(b"  ")
        return h, n.replace(b"\\n", b"\n").replace(b"\\\\", b"\\")
    h, _, n = line.partition(b"  ")
    if not n:
        h, _, n = line.partition(b" *")
    return h, n


def _parse_meta(body, names):
    kind, _, rest = body.partition(b"\n")
    kind = kind.strip()
    out = {}
    for line in rest.split(b"\n"):
        if not line:
            continue
        if kind == b"S":
            h, n = _unesc_sum_name(line)
            rel = _safe_rel(_dec(n))
            if rel in names and re.fullmatch(rb"[0-9a-f]{64}", h):
                out[rel] = "sha:" + _dec(h)
        elif kind in (b"G", b"B"):
            parts = line.split(b" ", 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].lstrip(b"-").isdigit():
                rel = _safe_rel(_dec(parts[2]))
                if rel in names:
                    out[rel] = "sm:%d:%d" % (int(parts[0]), int(parts[1]))
    return out


def remote_files(remote, remote_dir, sums=False, files=None):
    """{relpath: meta or None} of regular files and symlinks under remote_dir on the box (PRUNE_DIRS skipped). meta (sums=True,
    regular files only): "sha:<hex>" (sha256sum there), else "sm:<size>:<mtime>" (stat), else None. files: only these relpaths
    (those that exist there). An absent remote_dir is {}."""
    d = _remote.shell_path(remote_dir)
    if files is not None:
        files = [f for f in (_safe_rel(x) for x in files) if f]
        if not files:
            return {}
        if not sums:
            want = set(files)
            return {k: v for k, v in remote_files(remote, remote_dir).items() if k in want}
        r = remote.run("cd %s 2>/dev/null || exit 0; %s; exit 0" % (d, _meta_cmd("cat")), timeout=600, input=_nul(files, "./"))
        if r.returncode != 0:
            raise XferError(_err(r, "listing %s on the GPU" % remote_dir))
        return _parse_meta(r.stdout, set(files)) if r.stdout.strip() else {}
    names_cmd = "find . %s \\( -type f -o -type l \\) -print0" % _prune_expr()
    cmd = "cd %s 2>/dev/null || exit 0; %s" % (d, names_cmd)
    if sums:
        # the exact NUL name list first, then the meta; a meta line counts only for a name in the list (a name with a newline
        # would split a line: such names are skipped, never misread)
        cmd += "; printf '\\000%s\\000'; %s" % (_MARK.decode(), _meta_cmd("find . %s -type f -print0" % _prune_expr()))
    r = remote.run(cmd + "; exit 0", timeout=600)
    if r.returncode != 0:
        raise XferError(_err(r, "listing %s on the GPU" % remote_dir))
    if not r.stdout.strip():
        return {}                             # no such folder on the box
    head, body = r.stdout, b""
    if sums:
        head, _, body = r.stdout.partition(b"\0" + _MARK + b"\0")
    names = {_safe_rel(_dec(n)) for n in head.split(b"\0") if n} - {None}
    out = {n: None for n in names}
    if sums and body:
        out.update(_parse_meta(body, names))
    return out


# ---------------------------------------------------------------- rsync helpers

_ESC = re.compile(r"\\#([0-7]{3})")


def _rsync_names(stdout):
    """[(relpath, bytes)] rsync transferred (files + links), from --out-format='%i %l %n'."""
    got = []
    for line in _dec(stdout).split("\n"):
        parts = line.split(" ", 2)
        if len(parts) != 3 or len(parts[0]) < 2:
            continue
        flag, kind = parts[0][0], parts[0][1]
        if not ((flag in "<>" and kind == "f") or (flag in "<>c" and kind == "L")):
            continue
        name = parts[2]
        if "\\#" in name:
            name = _ESC.sub(lambda m: chr(int(m.group(1), 8)), name)
            try:
                name = name.encode("latin-1", "surrogateescape").decode("utf-8", "surrogateescape")
            except UnicodeError:
                pass
        if kind == "L" and " -> " in name:
            name = name.split(" -> ", 1)[0]
        try:
            size = int(parts[1].replace(",", "")) if kind == "f" else 0
        except ValueError:
            size = 0
        got.append((name, size))
    return got


def _rsync_base(rb, remote):
    return rb + ["-a", "--safe-links", "--no-owner", "--no-group", "--no-devices", "--no-specials", "-s", "-8", "--from0",
                 "--out-format=%i %l %n",
                 "-e", remote.rsync_e()]


def _listfile(rels, tmpdir):
    p = os.path.join(tmpdir, "files.lst")
    with open(p, "wb") as f:
        f.write(_nul(rels))
    return p


def _rsync_ok(code):
    return code in (0, 24)          # 24: some source files vanished while copying (a live folder)


def _stderr_pump(p):
    buf = []
    t = threading.Thread(target=lambda: buf.append(p.stderr.read()), daemon=True)
    t.start()
    return t, buf


# ---------------------------------------------------------------- push

def _push_list(root, sel):
    """(files, links, skipped_secret, skipped_other): sel.files re-checked right now (TOCTOU: a file may have become a secret
    since select())."""
    named = set(getattr(sel, "with_secrets", None) or ())
    files, links, sec, other = [], [], [], []
    for f in sel.files:
        rel = _safe_rel(f)
        if not rel:
            other.append((f, "bad-path"))
            continue
        p = _local(root, rel)
        if not _parents_ok(root, p):
            other.append((rel, "link-outside"))
            continue
        if os.path.islink(p):
            ok, target, real = _local_link_ok(root, rel, p)
            if not ok:
                other.append((rel, "link-outside"))
                continue
            if rel not in named:
                trel = os.path.relpath(real, os.path.realpath(root)).replace(os.sep, "/")
                b = _scan(real)
                why = is_secret(rel) or (is_secret(trel, b) if b is not None else "unreadable")
                if why:
                    sec.append((rel, why))
                    continue
            links.append(rel)
            continue
        if not os.path.isfile(p):
            if os.path.lexists(p):
                other.append((rel, "special"))
            continue                          # vanished since select(): nothing to send
        if rel not in named:
            b = _scan(p)
            if b is None:
                other.append((rel, "unreadable"))
                continue
            why = is_secret(rel, b)
            if why:
                sec.append((rel, why))
                continue
        files.append(rel)
    return files, links, sec, other


def push(remote, sel, remote_dir, delete=False):
    """Copy exactly sel.files (filesel.Selection) to remote_dir (created). Never anything outside sel.files; each file is
    re-checked for secrets right before it goes. delete=True also removes files under remote_dir that are not in sel.files
    (a file that looks like a secret is kept: one made on the box stays there)."""
    root = os.path.abspath(sel.root)
    files, links, sec, other = _push_list(root, sel)
    method = "rsync"
    try:
        caps = probe(remote, mkdir=remote_dir)
        rb = _method(remote, caps)
        method = "rsync" if rb else "tar"
        if rb:
            res = _push_rsync(rb, remote, root, files + links, remote_dir)
        else:
            res = _push_tar(remote, root, files, links, remote_dir, named=set(getattr(sel, "with_secrets", None) or ()))
        if res.ok and delete:
            _delete_extra(remote, remote_dir, set(files) | set(links))
    except (OSError, subprocess.SubprocessError, tarfile.TarError) as e:
        res = Result(False, method=method, error=str(e))
    if not res.ok:
        forget(remote, remote_dir)            # re-probe (mkdir, tools) next time
    res.skipped_secret = sec + res.skipped_secret
    res.skipped_other = other + res.skipped_other
    return res


def _push_rsync(rb, remote, root, rels, remote_dir):
    if not rels:
        return Result(True, method="rsync")
    with tempfile.TemporaryDirectory(prefix="lpc-xfer-") as td:
        argv = _rsync_base(rb, remote) + ["--files-from=" + _listfile(sorted(rels), td), "--",
                                          root.rstrip(os.sep) + os.sep, remote.target(remote_dir) + "/"]
        r = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)
    got = _rsync_names(r.stdout)
    res = Result(_rsync_ok(r.returncode), sent=len(got), bytes=sum(s for _, s in got), method="rsync",
                 changed=sorted(n for n, _ in got))
    if not res.ok:
        res.error = _err(r, "rsync to the GPU")
    return res


def _open_regular(path):
    """(binary file object, stat) of a regular file, never through a symlink: O_NOFOLLOW on POSIX; on Windows the path must
    not be a reparse point (symlink / junction) right before opening. OSError if it is anything else."""
    if IS_WIN:
        lst = os.lstat(path)
        if getattr(lst, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(lst.st_mode):   # FILE_ATTRIBUTE_REPARSE_POINT
            raise OSError("reparse point: %s" % path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file: %s" % path)
        return os.fdopen(fd, "rb"), st
    except BaseException:
        os.close(fd)
        raise


def _scan_fd(fh, size):
    """the bytes filesel.scan_bytes would give, read from an open file (the same one that is sent)."""
    whole, edge = getattr(filesel, "SCAN_WHOLE", 1 << 20), getattr(filesel, "SCAN_EDGE", 256 << 10)
    fh.seek(0)
    if size <= whole:
        return fh.read(whole + 1)
    first = fh.read(edge)
    fh.seek(-edge, os.SEEK_END)
    return first + b"\n" + fh.read(edge)


def _tarinfo(path, rel, link=None, st=None):
    st = st or os.lstat(path)
    ti = tarfile.TarInfo(rel)
    ti.mtime = int(st.st_mtime)
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    if link is not None:
        ti.type = tarfile.SYMTYPE
        ti.linkname = link.replace("\\", "/") if IS_WIN else link
        ti.mode = 0o777
        return ti
    ti.size = st.st_size
    ti.mode = (st.st_mode & 0o777) if not IS_WIN else 0o644
    return ti


def _push_tar(remote, root, files, links, remote_dir, named=()):
    res = Result(True, method="tar")
    if not files and not links:
        return res
    # skip what the box already has (sha256, else size + mtime; else everything goes)
    have = remote_files(remote, remote_dir, sums=True, files=files) if files else {}
    todo = [f for f in files if not _same(_local(root, f), have.get(f))]
    if not todo and not links:
        return res
    d = _remote.shell_path(remote_dir)
    cmd = "mkdir -p -- %s && cd %s && tar -x -o -f -" % (d, d)
    p = subprocess.Popen(remote.ssh_argv(cmd), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    t, errbuf = _stderr_pump(p)
    sent, nbytes, err = [], 0, b""
    try:
        with tarfile.open(fileobj=p.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tf:
            for rel in todo:
                path = _local(root, rel)
                try:
                    fh, st = _open_regular(path)
                except FileNotFoundError:
                    continue                  # vanished meanwhile
                except OSError:
                    res.skipped_other.append((rel, "not-a-file"))
                    continue
                with fh:
                    if rel not in named:
                        why = is_secret(rel, _scan_fd(fh, st.st_size))
                        if why:
                            res.skipped_secret.append((rel, why))
                            continue
                        fh.seek(0)
                    ti = _tarinfo(path, rel, st=st)
                    tf.addfile(ti, fh)
                sent.append(rel)
                nbytes += ti.size
            for rel in links:
                path = _local(root, rel)
                try:
                    tf.addfile(_tarinfo(path, rel, link=os.readlink(path)))
                except FileNotFoundError:
                    continue
                sent.append(rel)
    except (BrokenPipeError, OSError) as e:
        err = str(e).encode()
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        p.wait()
        t.join(5)
        try:
            p.stderr.close()
        except OSError:
            pass
        err = b"".join(x or b"" for x in errbuf) + err
    if p.returncode != 0:
        return Result(False, method="tar", error=_err(_dec(err), "tar to the GPU"))
    return Result(True, sent=len(sent), bytes=nbytes, method="tar", changed=sorted(sent),
                  skipped_secret=res.skipped_secret, skipped_other=res.skipped_other)


def _delete_extra(remote, remote_dir, keep):
    there = remote_files(remote, remote_dir)
    gone = [r for r in there if r not in keep and not is_secret(r)]
    if gone:
        r = remote.run("cd %s && xargs -0 rm -f --" % _remote.shell_path(remote_dir), timeout=600, input=_nul(gone, "./"))
        if r.returncode != 0:
            raise XferError(_err(r, "removing old files on the GPU"))
    return gone


# ---------------------------------------------------------------- pull

def pull(remote, root, remote_dir, exclude_secret=True, only=None, prefer=None, max_bytes=None, max_file_bytes=None):
    """Bring remote_dir back into root (any folder, e.g. <project>/.lpc/conflicts/<ts>; made if missing). Files that
    filesel.pull_reason flags are never written locally over existing ones and never pulled up if they did not exist locally
    (a secret created on the box stays there). only: relpaths subset. prefer="tar" (with only=, when the box's tar can):
    one tar exec over the ssh connection instead of an rsync session (a few small files on a far box: 1 round trip instead
    of ~4); the same staging and gates. max_bytes / max_file_bytes: the most the box may send on the tar path (all files /
    one file); beyond it the pull aborts as a bad tar stream and nothing is settled. Defaults: EVENT_MAX_TOTAL /
    EVENT_MAX_FILE for prefer="tar" (small event pulls), TAR_MAX_TOTAL / TAR_MAX_FILE for the plain tar fallback."""
    root = os.path.abspath(root)
    method = "rsync"
    try:
        caps = probe(remote)
        rb = _method(remote, caps)
        only = None if only is None else {_safe_rel(o) for o in only} - {None}
        if prefer == "tar" and only is not None and caps.get("tar"):
            rb = None
        method = "rsync" if rb else "tar"
        if only is not None and (rb or prefer == "tar"):
            # the names go straight to rsync --files-from (no find round trip); the same gates run on them below and on
            # what arrives; PRUNE_DIRS stay out exactly as the listing would have left them out
            listing = {r: None for r in only if not any(part in PRUNE_DIRS for part in r.split("/")[:-1])
                       and r.split("/")[-1] not in PRUNE_DIRS}
        else:
            listing = remote_files(remote, remote_dir, sums=not rb)
    except (OSError, subprocess.SubprocessError) as e:
        forget(remote)
        return Result(False, method=method, error=str(e))
    want, skipped = [], []
    for rel in sorted(listing):
        if only is not None and rel not in only:
            continue
        lp = _local(root, rel)
        why = exclude_secret and (pull_reason(rel) or (os.path.isfile(lp) and not os.path.islink(lp)
                                                       and _local_secret(rel, lp)))
        if why:
            skipped.append((rel, why))
            continue
        if not rb and _same(lp, listing[rel]):
            continue                          # tar path: already the same here
        want.append(rel)
    res = Result(True, method=method, skipped_secret=skipped)
    if not want:
        return res
    os.makedirs(root, exist_ok=True)
    lpc = os.path.join(root, ".lpc")
    lpc_made = not os.path.lexists(lpc)
    os.makedirs(lpc, exist_ok=True)
    if os.path.islink(lpc) or not _inside(root, lpc):
        return Result(False, method=method, error="%s is a link; not pulling through it" % lpc)
    stage = tempfile.mkdtemp(prefix="pull-", dir=lpc)
    try:
        if rb:
            ok, err = _pull_rsync(rb, remote, root, remote_dir, want, stage)
        else:
            event = prefer == "tar"
            cap_total = max_bytes if max_bytes is not None else (EVENT_MAX_TOTAL if event else TAR_MAX_TOTAL)
            cap_file = max_file_bytes if max_file_bytes is not None else (EVENT_MAX_FILE if event else TAR_MAX_FILE)
            ok, err = _pull_tar(remote, remote_dir, want, stage, tolerant=event, max_total=cap_total, max_file=cap_file)
        _settle(root, stage, set(want), exclude_secret, res)
        if not ok:
            res.ok, res.error = False, err
            forget(remote)
        return res
    except (OSError, subprocess.SubprocessError, tarfile.TarError) as e:
        res.ok, res.error = False, str(e)
        return res
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if lpc_made:
            try:
                os.rmdir(lpc)                 # only if empty
            except OSError:
                pass


_MISSING = re.compile(r'(link_stat ".*" failed: No such file or directory|file has vanished: |'
                      r'some files/attrs were not transferred|^\s*$)')


def _only_missing(stderr):
    """rc 23 caused only by names that are not on the box (a file removed there since it was asked for)."""
    lines = _dec(stderr or b"").splitlines()
    return bool(lines) and all(_MISSING.search(x) for x in lines) and any("No such file" in x or "vanished" in x
                                                                           for x in lines)


def _pull_rsync(rb, remote, root, remote_dir, want, stage):
    """names the box may no longer have are skipped: --ignore-missing-args (rsync >= 3.1 on the box), else rc 23 is accepted
    when every error line is a missing name."""
    caps = remote._caps
    with tempfile.TemporaryDirectory(prefix="lpc-xfer-") as td:
        lst = _listfile(want, td)
        for ima in ([True, False] if caps.get("ima", True) else [False]):
            argv = _rsync_base(rb, remote) + (["--ignore-missing-args"] if ima else []) + [
                "--files-from=" + lst, "--compare-dest=" + root, "--", remote.target(remote_dir) + "/", stage + os.sep]
            r = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)
            if ima and r.returncode in (1, 2) and b"ignore-missing-args" in (r.stderr or b""):
                caps["ima"] = False           # an old rsync on the box: try again without it
                continue
            break
    ok = _rsync_ok(r.returncode) or (r.returncode == 23 and _only_missing(r.stderr))
    return ok, ("" if ok else _err(r, "rsync from the GPU"))


def _pull_tar(remote, remote_dir, want, stage, tolerant=False, max_total=None, max_file=None):
    d = _remote.shell_path(remote_dir)
    # names from stdin, NUL separated, ./ so a leading dash is never an option; links stay links (no -h).
    # COPYFILE_DISABLE: a BSD tar (macOS) adds an AppleDouble "._name" entry for a file with xattrs, which the strict
    # parser would (rightly) refuse as not asked for; GNU tar ignores the variable.
    cmd = "cd %s && COPYFILE_DISABLE=1 tar -c -f - --null --no-recursion -T -" % d
    wanted = set(want)
    p = subprocess.Popen(remote.ssh_argv(cmd), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    t, errbuf = _stderr_pump(p)
    names = _nul(want, "./")
    feeder = threading.Thread(target=_feed, args=(p.stdin, names), daemon=True)   # a long list must not block on a full pipe
    feeder.start()
    hostile = True
    try:
        extract_tar(p.stdout, stage, wanted, max_file=max_file, max_total=max_total)   # hostile: see extract_tar
        hostile = False
    finally:
        if hostile:
            try:
                p.kill()                      # a bad stream: stop it now, nothing of it is settled (pull drops the stage)
            except OSError:
                pass
        try:
            p.stdout.close()
        except OSError:
            pass
        feeder.join(5)
        p.wait()
        t.join(5)
        try:
            p.stderr.close()
        except OSError:
            pass
    if p.returncode != 0 and not (tolerant and p.returncode in (1, 2)):
        # tolerant (named files, prefer="tar"): a name gone meanwhile makes GNU tar exit 2 after sending the rest; what
        # arrived went through the gates and the caller sees which files changed
        return False, _err(_dec(b"".join(x or b"" for x in errbuf)), "tar from the GPU")
    return True, ""


def _feed(pipe, data):
    try:
        pipe.write(data)
    except OSError:
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


# ---------------------------------------------------------------- hostile tar (the box builds it)
#
# The tar a pull reads was made on the rented box: treat it as made by an attacker. It is parsed by hand (ustar / GNU / pax
# headers; Python's tarfile is not used: 3.9 has no extraction filter, and it reads pax / long-name headers of any size into
# memory). Rules, all enforced while reading:
#   - bytes read from the stream are counted: more than TAR_MAX_TOTAL (+ headers) aborts, whatever the headers claim;
#   - a file over TAR_MAX_FILE, a pax / GNU long-name header over TAR_MAX_META, or more than TAR_MAX_MEMBERS headers for
#     the names asked for aborts;
#   - a name that was not asked for, an absolute or ".." name, a duplicate name, a bad checksum or a short stream aborts;
#   - only regular files are written (into the fresh staging folder, O_EXCL | O_NOFOLLOW, mode & 0o755 at most); links, hard
#     links, devices, fifos are skipped, folders only ever appear as parents we make ourselves;
#   - an abort raises XferError: pull() then settles nothing from the stream and removes the staging folder.
# What is written then goes through _settle's gates (pull_reason on name + scan_bytes, local secrets, links) as before.

TAR_MAX_FILE = 4 << 30          # one file       (the plain tar fallback: full pulls on busybox / Windows)
TAR_MAX_TOTAL = 32 << 30        # all file data in one pull
EVENT_MAX_FILE = 4 << 20        # one file       (prefer="tar": small event pulls from watch)
EVENT_MAX_TOTAL = 8 << 20       # all file data in one event pull
TAR_MAX_META = 64 << 10         # one pax / GNU long-name record
TAR_BLOCK = 512


class _Counted:
    """a read-only stream that counts bytes and refuses to go past a limit."""

    def __init__(self, fp, limit):
        self.fp, self.limit, self.n = fp, limit, 0

    def read_exact(self, n):
        if n < 0 or self.n + n > self.limit:
            raise XferError("the GPU sent a bad tar stream: more data than the pull allows")
        chunks, left = [], n
        while left:
            b = self.fp.read(min(left, 1 << 20))
            if not b:
                raise XferError("the GPU sent a bad tar stream: it ended in the middle of a file")
            chunks.append(b)
            left -= len(b)
        self.n += n
        return b"".join(chunks)


def _tar_num(field):
    """ustar numeric field: octal text, or GNU base-256 (first byte 0x80 / 0xff)."""
    if field[:1] in (b"\x80", b"\xff"):
        v = int.from_bytes(field[1:], "big")
        if field[:1] == b"\xff":
            raise XferError("the GPU sent a bad tar stream: negative number in a header")
        return v
    t = field.split(b"\0", 1)[0].strip(b" ")
    if not t:
        return 0
    if not re.fullmatch(rb"[0-7]+", t):
        raise XferError("the GPU sent a bad tar stream: bad number in a header")
    return int(t, 8)


def _tar_checksum_ok(h):
    want = _tar_num(h[148:156])
    s = sum(h[:148]) + 8 * 32 + sum(h[156:])
    return want == s


def _pax_records(data):
    out, i = {}, 0
    while i < len(data):
        sp = data.find(b" ", i)
        if sp < 0:
            raise XferError("the GPU sent a bad tar stream: bad pax header")
        try:
            ln = int(data[i:sp])
        except ValueError:
            raise XferError("the GPU sent a bad tar stream: bad pax header")
        if ln <= sp - i or i + ln > len(data):
            raise XferError("the GPU sent a bad tar stream: bad pax header")
        rec = data[sp + 1:i + ln]
        if not rec.endswith(b"\n") or b"=" not in rec:
            raise XferError("the GPU sent a bad tar stream: bad pax header")
        k, _, v = rec[:-1].partition(b"=")
        out[k.decode("ascii", "replace")] = v
        i += ln
    return out


def extract_tar(fp, stage, wanted, max_file=None, max_total=None):
    """Read an (untrusted) tar stream from fp and write the regular files whose names are in wanted into stage (a fresh,
    empty folder of ours). Returns the relpaths written. XferError on anything hostile (see the rules above)."""
    max_file = TAR_MAX_FILE if max_file is None else max_file
    max_total = TAR_MAX_TOTAL if max_total is None else max_total
    max_members = 3 * len(wanted) + 32       # a pax header + a long-name header per file at most, plus slack
    src = _Counted(fp, max_total + TAR_BLOCK * (max_members + 4) + 2 * TAR_MAX_META * (len(wanted) + 2))
    seen, written = set(), []
    headers, data_total = 0, 0
    pax_global, pax_next, long_name = {}, {}, None
    while True:
        h = src.read_exact(TAR_BLOCK)
        if h == b"\0" * TAR_BLOCK:
            break                             # end of archive (the second zero block, if any, is not needed)
        headers += 1
        if headers > max_members:
            raise XferError("the GPU sent a bad tar stream: more entries than names asked for")
        if not _tar_checksum_ok(h):
            raise XferError("the GPU sent a bad tar stream: bad header checksum")
        typ = h[156:157]
        size = _tar_num(h[124:136])
        padded = (size + TAR_BLOCK - 1) // TAR_BLOCK * TAR_BLOCK
        if typ in (b"x", b"g", b"L", b"K"):
            if size > TAR_MAX_META:
                raise XferError("the GPU sent a bad tar stream: an oversized header record")
            data = src.read_exact(padded)[:size]
            if typ == b"x":
                pax_next = _pax_records(data)
            elif typ == b"g":
                pax_global.update(_pax_records(data))
            elif typ == b"L":
                long_name = data.split(b"\0", 1)[0]
            continue                          # K (long link name): links are never written
        name = h[0:100].split(b"\0", 1)[0]
        if h[257:262] == b"ustar":
            prefix = h[345:500].split(b"\0", 1)[0]
            if prefix:
                name = prefix + b"/" + name
        if long_name is not None:
            name = long_name
        meta = dict(pax_global)
        meta.update(pax_next)
        if "path" in meta:
            name = meta["path"]
        if "size" in meta:
            try:
                size = int(meta["size"])
            except ValueError:
                raise XferError("the GPU sent a bad tar stream: bad pax size")
            if size < 0:
                raise XferError("the GPU sent a bad tar stream: bad pax size")
            padded = (size + TAR_BLOCK - 1) // TAR_BLOCK * TAR_BLOCK
        pax_next, long_name = {}, None
        raw = _dec(name)
        rel = _safe_rel(raw)
        if typ == b"5":                       # a folder entry: never made from the stream (parents are ours)
            if raw.rstrip("/") not in (".", "") and _safe_rel(raw.rstrip("/")) is None:
                raise XferError("the GPU sent a bad tar stream: a name outside the folder")
            src.read_exact(padded)
            continue
        if rel is None:
            raise XferError("the GPU sent a bad tar stream: a name outside the folder (absolute or ..)")
        if rel not in wanted:
            raise XferError("the GPU sent a bad tar stream: a file that was not asked for")
        if rel in seen:
            raise XferError("the GPU sent a bad tar stream: the same name twice")
        seen.add(rel)
        if size > max_file:
            raise XferError("the GPU sent a bad tar stream: a file over the size limit")
        if typ not in (b"0", b"\0", b"7"):   # symlink, hard link, device, fifo, anything else: skipped, never written
            src.read_exact(padded)
            continue
        data_total += size
        if data_total > max_total:
            raise XferError("the GPU sent a bad tar stream: more data than the pull allows")
        dst = _local(stage, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if not _inside(stage, dst):
            raise XferError("the GPU sent a bad tar stream: a name outside the folder")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(dst, flags, 0o600)
        with os.fdopen(fd, "wb") as out:
            left = size
            while left:
                n = min(left, 1 << 20)
                out.write(src.read_exact(n))
                left -= n
        src.read_exact(padded - size)
        try:
            mode = _tar_num(h[100:108]) & 0o755
            mtime = int(float(meta["mtime"])) if "mtime" in meta else _tar_num(h[136:148])
            if not IS_WIN:
                os.chmod(dst, mode or 0o644)
            os.utime(dst, (mtime, mtime))
        except (OSError, ValueError, OverflowError, XferError):
            pass
        written.append(rel)
    # the rest is the end-of-archive padding (tar writes whole 10 KB records): read it so the box's tar and ssh end cleanly,
    # but never more than a little
    left = 1 << 20
    while left > 0:
        b = fp.read(min(left, 65536))
        if not b:
            break
        left -= len(b)
    return written


def _settle(root, stage, wanted, exclude_secret, res):
    """move staged files / links into root, with the secret, link and symlinked-folder checks."""
    seen = set()
    links = []
    for d, dirs, fs in os.walk(stage):
        for name in list(dirs):
            sp = os.path.join(d, name)
            if os.path.islink(sp):                   # a folder link from the box: never copied
                rel = _safe_rel(os.path.relpath(sp, stage).replace(os.sep, "/"))
                if rel in wanted:
                    res.skipped_other.append((rel, "link-dir"))
                    seen.add(rel)
                dirs.remove(name)
        for fn in fs:
            sp = os.path.join(d, fn)
            rel = _safe_rel(os.path.relpath(sp, stage).replace(os.sep, "/"))
            if rel is None or rel not in wanted:
                continue
            seen.add(rel)
            dst = _local(root, rel)
            if os.path.islink(sp):
                links.append((rel, sp, dst))
                continue
            if exclude_secret:
                b = _scan(sp)
                why = pull_reason(rel, b) if b is not None else "unreadable"
                if not why and os.path.isfile(dst) and not os.path.islink(dst):
                    why = _local_secret(rel, dst)
                if why:
                    res.skipped_secret.append((rel, why))
                    continue
            if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isfile(dst)):
                res.skipped_other.append((rel, "link-outside" if os.path.islink(dst) else "not-a-file"))
                continue                      # a link or a folder here: never write through or over it
            if not _inside(root, dst):
                res.skipped_other.append((rel, "link-outside"))
                continue                      # a linked folder on the way, or outside root
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            size = os.path.getsize(sp)
            os.replace(sp, dst)
            res.changed.append(rel)
            res.sent += 1
            res.bytes += size
    for rel, sp, dst in links:
        _settle_link(root, rel, sp, dst, exclude_secret, res)
    res.changed.sort()


def _settle_link(root, rel, sp, dst, exclude_secret, res):
    target = os.readlink(sp)
    trel = _link_target_rel(rel, target)
    if trel is None:
        res.skipped_other.append((rel, "link-outside"))
        return
    if exclude_secret:
        # the target also as a folder (pull_reason's folder rules look at the parts before the last one: ".ssh/x")
        why = pull_reason(rel) or pull_reason(trel) or pull_reason(trel + "/x")
        if why:
            res.skipped_secret.append((rel, why))
            return
    if os.path.islink(dst):
        try:
            if os.readlink(dst) == target:
                return                        # already this link
        except OSError:
            pass
    elif os.path.lexists(dst):
        res.skipped_other.append((rel, "link-over-file"))
        return                                # a pulled link never replaces a file or folder
    if not _parents_ok(root, dst):
        res.skipped_other.append((rel, "link-outside"))
        return
    tabs = _local(root, trel)
    # the target (as it resolves locally) must stay inside root too (a linked folder on its way would leave it)
    rr = os.path.realpath(root)
    rt = os.path.realpath(tabs)
    if not (rt == rr or rt.startswith(rr.rstrip(os.sep) + os.sep)):
        res.skipped_other.append((rel, "link-outside"))
        return
    # only links to regular files: a folder link would let a later pull write through it (k -> .ssh, then k/authorized_keys)
    if os.path.isdir(rt):
        res.skipped_other.append((rel, "link-dir"))
        return
    if not os.path.lexists(rt):
        res.skipped_other.append((rel, "link-dangling"))
        return
    if not os.path.isfile(rt):
        res.skipped_other.append((rel, "link-special"))
        return
    if exclude_secret:
        rtrel = os.path.relpath(rt, rr).replace(os.sep, "/")
        why = pull_reason(rtrel)
        if why:
            res.skipped_secret.append((rel, why))
            return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".lpc-link-tmp"
    try:
        if os.path.lexists(tmp):
            os.remove(tmp)
        os.symlink(target, tmp)
        os.replace(tmp, dst)
    except (OSError, NotImplementedError):
        try:
            os.remove(tmp)
        except OSError:
            pass
        res.skipped_other.append((rel, "link-unsupported"))
        return
    res.changed.append(rel)
    res.sent += 1
