"""A small cross-process advisory file lock for lpc's read-modify-write of shared local files.

    with FileLock(util.path("config.json.lock")):
        c = util.config(); c["x"] = 1; util.save_config(c)

- POSIX: fcntl.flock(LOCK_EX) on the lock file. Windows: msvcrt.locking(LK_NBLCK) on its first byte. Both are released by the
  OS when the holder exits or crashes, so a kernel lock is never stale.
- Where the filesystem refuses kernel locks (some network / FUSE mounts: ENOLCK, EOPNOTSUPP), it falls back to an exclusive
  create of <path>.owner (O_CREAT|O_EXCL) that records pid, host and time. That one can be left behind by a crash, so it is
  broken when its holder pid is gone (same host) or it is older than `stale` seconds (stale-lock recovery).
- Waits up to `timeout` seconds (polling, no busy loop) and then raises LockTimeout, which names the holder when known.
- Re-entrant inside one process: a nested `with` on the same path (same thread) does not deadlock on itself; other threads of
  the same process wait their turn like other processes do.
- The lock file itself is never deleted (deleting a flock'ed file lets two processes hold "the" lock at once).
"""
import errno
import os
import socket
import threading
import time

from lp.util import LpError



def _env_timeout(default=30.0):
    """LPC_LOCK_TIMEOUT in seconds; a missing, bad or negative value falls back to the default (never a crash)."""
    try:
        v = float((os.environ.get("LPC_LOCK_TIMEOUT") or "").strip() or default)
    except ValueError:
        return default
    return v if v >= 0 and v == v and v != float("inf") else default


DEFAULT_TIMEOUT = _env_timeout()
DEFAULT_STALE = 600.0
IS_WIN = os.name == "nt"
_NO_LOCKS = {getattr(errno, n) for n in ("ENOLCK", "EOPNOTSUPP", "ENOTSUP", "ENOSYS", "EINVAL") if hasattr(errno, n)}

_reg_lock = threading.Lock()
_held = {}      # real path -> _Held (this process)


class LockTimeout(LpError):
    pass


class _Held:
    def __init__(self):
        self.rlock = threading.RLock()
        self.depth = 0
        self.fd = None
        self.owner_file = None


def _entry(key):
    with _reg_lock:
        e = _held.get(key)
        if e is None:
            e = _held[key] = _Held()
        return e


def _holder_text():
    return "%d %s %.3f\n" % (os.getpid(), socket.gethostname(), time.time())


def _pid_alive(pid):
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if IS_WIN:
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return code.value == 259    # STILL_ACTIVE
        except Exception:   # noqa: BLE001 (unknown: treat as alive; the age rule still recovers it)
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True     # EPERM: someone else's live process
    return True


# ------------------------------------------------------------------------------------------------ kernel lock per OS
def _try_kernel_lock(fd):
    """True: locked. False: someone else holds it. Raises OSError with an errno in _NO_LOCKS when locks are unsupported."""
    if IS_WIN:
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EDEADLK, getattr(errno, "EDEADLOCK", errno.EDEADLK)) or \
                    getattr(e, "winerror", None) in (33, 36):    # ERROR_LOCK_VIOLATION, ERROR_SHARING_BUFFER_EXCEEDED
                return False
            raise
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as e:
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return False
        raise


def _kernel_unlock(fd):
    if IS_WIN:
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


# ------------------------------------------------------------------------------------------------ the lock
class FileLock:
    def __init__(self, path, timeout=None, stale=DEFAULT_STALE, poll=0.01):
        self.path = os.path.abspath(path)
        self.timeout = _env_timeout() if timeout is None else float(timeout)
        self.stale = float(stale)
        self.poll = poll
        self.fallback = False       # True when this hold used the <path>.owner file

    @property
    def owner_path(self):
        return self.path + ".owner"

    def _key(self):
        d = os.path.dirname(self.path)
        return os.path.join(os.path.realpath(d), os.path.basename(self.path))

    def acquire(self):
        e = _entry(self._key())
        deadline = time.monotonic() + self.timeout
        if not e.rlock.acquire(timeout=max(self.timeout, 0) if self.timeout >= 0 else -1):
            raise LockTimeout("another lpc task in this process kept %s busy for %.0fs" % (self.path, self.timeout))
        if e.depth:
            e.depth += 1
            return self
        try:
            self._acquire_os(e, deadline)
        except BaseException:
            e.rlock.release()
            raise
        e.depth = 1
        return self

    def _acquire_os(self, e, deadline):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0), 0o600)
        delay = self.poll
        try:
            while True:
                try:
                    got = _try_kernel_lock(fd)
                except OSError as err:
                    if err.errno not in _NO_LOCKS:
                        raise
                    os.close(fd)
                    fd = None
                    self._acquire_owner_file(e, deadline)
                    return
                if got:
                    e.fd = fd
                    self._note_holder(fd)
                    return
                if time.monotonic() >= deadline:
                    raise LockTimeout("%s is locked by another lpc process%s; waited %.0fs (try again, or stop that process)"
                                      % (self.path, self._holder_hint(), self.timeout))
                time.sleep(delay)
                delay = min(delay * 1.5, 0.1)
        except BaseException:
            if fd is not None and e.fd != fd:
                os.close(fd)
            raise

    def _note_holder(self, fd):
        """Who holds it, for the timeout message of a waiter (best effort; Windows keeps byte 0 locked, so write after it)."""
        try:
            txt = _holder_text().encode()
            off = 1 if IS_WIN else 0
            os.lseek(fd, off, os.SEEK_SET)
            os.write(fd, txt)
            os.ftruncate(fd, off + len(txt))
        except OSError:
            pass

    def _holder_hint(self):
        for p, off in ((self.path, 1 if IS_WIN else 0), (self.owner_path, 0)):
            try:
                with open(p, "rb") as f:
                    f.seek(off)
                    parts = f.read(200).decode("utf-8", "replace").split()
                if parts and parts[0].isdigit():
                    return " (pid %s)" % parts[0]
            except OSError:
                continue
        return ""

    # -------------------------------------------------------------------------------------------- fallback: O_EXCL owner file
    def _acquire_owner_file(self, e, deadline):
        delay = self.poll
        while True:
            try:
                fd = os.open(self.owner_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            except FileExistsError:
                if self._break_if_stale():
                    continue
                if time.monotonic() >= deadline:
                    raise LockTimeout("%s is locked by another lpc process%s; waited %.0fs (if no lpc is running, delete %s)"
                                      % (self.path, self._holder_hint(), self.timeout, self.owner_path))
                time.sleep(delay)
                delay = min(delay * 1.5, 0.1)
                continue
            try:
                os.write(fd, _holder_text().encode())
            finally:
                os.close(fd)
            e.owner_file = self.owner_path
            self.fallback = True
            return

    def _judge_stale(self, p):
        """(stale?, identity) for the owner file p; identity is (inode, mtime, text) so a replaced file is noticed."""
        try:
            st = os.stat(p)
            with open(p, "rb") as f:
                parts = f.read(200).decode("utf-8", "replace").split()
        except OSError:
            return None, None       # gone already
        age = time.time() - st.st_mtime
        stale = age > self.stale
        if not stale and len(parts) >= 2 and parts[0].isdigit() and parts[1] == socket.gethostname():
            stale = not _pid_alive(int(parts[0]))
        if not stale and not parts and age > 5:
            stale = True    # created but never written (the writer died between create and write)
        return stale, (st.st_ino, st.st_mtime, parts)

    def _break_if_stale(self):
        """Remove a left-behind owner file: its pid is gone (same host) or it is older than `stale` seconds.

        Breakers take turns through <path>.breaking (O_EXCL): the one holding it checks the owner file again and removes
        it only if it is still the same stale file. Nobody else removes an owner file meanwhile (its holder is dead and
        other breakers wait), so a fresh owner file made by a third process is never moved or deleted. No rename, no
        hard link: this runs on the FUSE / SMB / FAT mounts that refuse kernel locks, where os.link often fails."""
        p = self.owner_path
        stale, ident = self._judge_stale(p)
        if stale is None:
            return True             # gone already: try again
        if not stale:
            return False
        brk = self.path + ".breaking"
        try:
            bfd = os.open(brk, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            try:                    # a breaker that died mid-way leaves it behind: it only ever lives for a moment
                if time.time() - os.stat(brk).st_mtime > 30:
                    os.remove(brk)
            except OSError:
                pass
            return False            # someone else is breaking it: wait and look again
        except OSError:
            return False
        try:
            os.close(bfd)
            stale2, ident2 = self._judge_stale(p)
            if stale2 is None:
                return True
            if not stale2 or ident2 != ident:
                return False        # replaced by a live holder meanwhile
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            except OSError:
                return False
            return True
        finally:
            try:
                os.remove(brk)
            except OSError:
                pass

    def release(self):
        e = _entry(self._key())
        if e.depth <= 0:
            return
        e.depth -= 1
        try:
            if e.depth == 0:
                if e.fd is not None:
                    fd, e.fd = e.fd, None
                    try:
                        _kernel_unlock(fd)
                    except OSError:
                        pass
                    os.close(fd)    # closing drops the lock too
                if e.owner_file:
                    p, e.owner_file = e.owner_file, None
                    try:
                        os.remove(p)
                    except OSError:
                        pass
        finally:
            e.rlock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()
        return False


def locked(path, timeout=None, stale=DEFAULT_STALE):
    """with filelock.locked(p): ... (a FileLock used as a context manager)."""
    return FileLock(path, timeout=timeout, stale=stale)
