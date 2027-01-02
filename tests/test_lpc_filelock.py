"""lp/lpc/filelock.py: the cross-process advisory lock lpc uses around read-modify-write of shared local files
(the spaces config, the notes index). POSIX flock, Windows msvcrt.locking (covered here with a stand-in msvcrt that has the
same API and semantics, backed by POSIX byte-range locks, so real processes contend), timeout, re-entrancy, and the
O_EXCL owner-file fallback with stale-lock recovery. Every test works in its own temp folder."""
import errno
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from lp.lpc import filelock  # noqa: E402

POSIX = os.name == "posix"

# A stand-in for Windows' msvcrt.locking: same call shape (fd, mode, nbytes from the current position), same failure
# (OSError EACCES for LK_NBLCK when another process holds the range). Backed by fcntl.lockf byte ranges, which are
# per process like Windows' locks are per handle/process, so separate processes really exclude each other.
FAKE_MSVCRT = textwrap.dedent('''
    import errno, fcntl, os, sys, types
    calls = []
    def locking(fd, mode, nbytes):
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        calls.append((mode, nbytes, pos))
        if mode == LK_UNLCK:
            fcntl.lockf(fd, fcntl.LOCK_UN, nbytes, pos)
            return
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, nbytes, pos)
        except OSError:
            raise PermissionError(errno.EACCES, "Permission denied")
    LK_UNLCK, LK_LOCK, LK_NBLCK, LK_RLCK, LK_NBRLCK = 0, 1, 2, 3, 4
    msvcrt = types.ModuleType("msvcrt")
    msvcrt.locking, msvcrt.calls = locking, calls
    msvcrt.LK_UNLCK, msvcrt.LK_LOCK, msvcrt.LK_NBLCK, msvcrt.LK_RLCK, msvcrt.LK_NBRLCK = LK_UNLCK, LK_LOCK, LK_NBLCK, LK_RLCK, LK_NBRLCK
    sys.modules["msvcrt"] = msvcrt
''')

# a child process: [fake windows] take the lock, then either hold it (HOLD seconds) or bump a JSON counter N times
CHILD = textwrap.dedent('''
    import json, os, sys, time
    sys.path.insert(0, os.environ["ROOT"])
    if os.environ.get("FAKE_WIN") == "1":
        exec(os.environ["FAKE_MSVCRT"])
    from lp.lpc import filelock
    if os.environ.get("FAKE_WIN") == "1":
        filelock.IS_WIN = True
    lock, mode = sys.argv[1], sys.argv[2]
    if mode == "hold":
        with filelock.FileLock(lock, timeout=10):
            print("held", flush=True)
            time.sleep(float(sys.argv[3]))
    else:
        counter, n = sys.argv[3], int(sys.argv[4])
        for _ in range(n):
            with filelock.FileLock(lock, timeout=60):
                try:
                    with open(counter) as f:
                        v = json.load(f)
                except (OSError, ValueError):
                    v = {"n": 0, "who": []}
                time.sleep(0.0005)           # widen the read-modify-write window
                v["n"] += 1
                v["who"].append(os.getpid())
                with open(counter + ".tmp%d" % os.getpid(), "w") as f:
                    json.dump(v, f)
                os.replace(counter + ".tmp%d" % os.getpid(), counter)
''')


def child(args, fake_win=False, **kw):
    env = dict(os.environ, ROOT=ROOT, FAKE_MSVCRT=FAKE_MSVCRT, FAKE_WIN="1" if fake_win else "0", PYTHONPATH=ROOT)
    return subprocess.Popen([sys.executable, "-c", CHILD] + [str(a) for a in args], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, **kw)


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lpc-flock-")
        self.lock = os.path.join(self.d, "x.lock")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def hold_in_child(self, secs, fake_win=False):
        p = child([self.lock, "hold", secs], fake_win=fake_win)
        self.assertEqual(p.stdout.readline().strip(), "held", p.stderr.read() if p.poll() is not None else "")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        return p

    def counter_race(self, procs=6, n=40, fake_win=False):
        counter = os.path.join(self.d, "counter.json")
        ps = [child([self.lock, "count", counter, n], fake_win=fake_win) for _ in range(procs)]
        for p in ps:
            out, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err)
        with open(counter) as f:
            v = json.load(f)
        self.assertEqual(v["n"], procs * n, "lost updates under the lock")
        self.assertEqual(len(v["who"]), procs * n)


@unittest.skipUnless(POSIX, "POSIX flock path")
class PosixLock(_Tmp):
    def test_context_manager_and_lock_file_kept(self):
        with filelock.FileLock(self.lock) as lk:
            self.assertIsInstance(lk, filelock.FileLock)
            self.assertFalse(lk.fallback)
            with open(self.lock) as f:
                self.assertEqual(f.read().split()[0], str(os.getpid()))     # holder noted for waiters' messages
        self.assertTrue(os.path.exists(self.lock))      # never deleted (that would let two processes hold it)
        self.assertEqual(oct(os.stat(self.lock).st_mode & 0o777), "0o600")

    def test_other_process_excluded_then_timeout_names_holder(self):
        p = self.hold_in_child(3)
        t0 = time.monotonic()
        with self.assertRaises(filelock.LockTimeout) as cm:
            filelock.FileLock(self.lock, timeout=0.4).acquire()
        self.assertGreaterEqual(time.monotonic() - t0, 0.35)
        self.assertIn("pid %d" % p.pid, str(cm.exception))
        p.communicate()
        with filelock.FileLock(self.lock, timeout=2):
            pass

    def test_waiter_gets_it_when_holder_releases(self):
        self.hold_in_child(0.5)
        t0 = time.monotonic()
        with filelock.FileLock(self.lock, timeout=10):
            self.assertGreaterEqual(time.monotonic() - t0, 0.2)

    def test_crashed_holder_never_leaves_a_stale_lock(self):
        p = self.hold_in_child(60)
        os.kill(p.pid, signal.SIGKILL)
        p.communicate()
        t0 = time.monotonic()
        with filelock.FileLock(self.lock, timeout=2):
            pass
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_no_lost_updates_across_processes(self):
        self.counter_race()

    def test_reentrant_in_one_thread(self):
        with filelock.FileLock(self.lock, timeout=1):
            with filelock.locked(self.lock, timeout=1):     # nested: no self-deadlock
                pass
            with filelock.FileLock(os.path.join(self.d, ".", "x.lock"), timeout=1):    # same file, other spelling
                pass
        # fully released: another process can take it right away
        p = child([self.lock, "hold", 0])
        self.assertEqual(p.stdout.readline().strip(), "held")
        p.communicate()

    def test_threads_of_one_process_take_turns(self):
        inside, peak, errors = [0], [0], []
        mu = threading.Lock()

        def work():
            try:
                for _ in range(30):
                    with filelock.FileLock(self.lock, timeout=10):
                        with mu:
                            inside[0] += 1
                            peak[0] = max(peak[0], inside[0])
                        time.sleep(0.0005)
                        with mu:
                            inside[0] -= 1
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=work) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(peak[0], 1)

    def test_exception_inside_releases(self):
        with self.assertRaises(ZeroDivisionError):
            with filelock.FileLock(self.lock):
                1 / 0
        p = child([self.lock, "hold", 0])
        self.assertEqual(p.stdout.readline().strip(), "held")
        p.communicate()


class FakeWindowsLock(_Tmp):
    """The msvcrt.locking path, with the stand-in msvcrt (this suite also runs on Windows CI with the real one)."""

    def setUp(self):
        super().setUp()
        if os.name == "nt":
            import msvcrt
            self.msvcrt = msvcrt
            return
        if not POSIX:
            self.skipTest("needs POSIX byte-range locks for the stand-in")
        ns = {}
        exec(FAKE_MSVCRT, ns)
        self.msvcrt = ns["msvcrt"]
        self._old_mod = sys.modules.get("msvcrt")
        self._old_win = filelock.IS_WIN
        filelock.IS_WIN = True

        def undo():
            filelock.IS_WIN = self._old_win
            if self._old_mod is None:
                sys.modules.pop("msvcrt", None)
            else:
                sys.modules["msvcrt"] = self._old_mod
        self.addCleanup(undo)

    def test_uses_msvcrt_locking_on_byte_zero(self):
        with filelock.FileLock(self.lock, timeout=1):
            with open(self.lock, "rb") as f:
                f.seek(1)      # byte 0 is the locked byte; the holder is noted after it
                self.assertEqual(f.read().split()[0], str(os.getpid()).encode())
        if hasattr(self.msvcrt, "calls"):
            modes = [c[0] for c in self.msvcrt.calls]
            self.assertEqual(modes, [self.msvcrt.LK_NBLCK, self.msvcrt.LK_UNLCK])
            self.assertTrue(all(c[1] == 1 and c[2] == 0 for c in self.msvcrt.calls), self.msvcrt.calls)

    def test_other_process_excluded_then_timeout(self):
        p = self.hold_in_child(3, fake_win=os.name != "nt")   # on Windows the child uses the real msvcrt
        with self.assertRaises(filelock.LockTimeout) as cm:
            filelock.FileLock(self.lock, timeout=0.4).acquire()
        self.assertIn("pid %d" % p.pid, str(cm.exception))
        p.communicate()
        with filelock.FileLock(self.lock, timeout=2):
            pass

    def test_no_lost_updates_across_processes(self):
        self.counter_race(fake_win=os.name != "nt")

    def test_reentrant(self):
        with filelock.FileLock(self.lock, timeout=1):
            with filelock.FileLock(self.lock, timeout=1):
                pass


class OwnerFileFallback(_Tmp):
    """Filesystems that refuse kernel locks: <lock>.owner (O_EXCL), broken when stale."""

    def setUp(self):
        super().setUp()
        self._orig = filelock._try_kernel_lock

        def refuse(fd):
            raise OSError(errno.ENOLCK, "No locks available")
        filelock._try_kernel_lock = refuse
        self.addCleanup(lambda: setattr(filelock, "_try_kernel_lock", self._orig))
        self.owner = self.lock + ".owner"

    def write_owner(self, text, age=0):
        with open(self.owner, "w") as f:
            f.write(text)
        if age:
            t = time.time() - age
            os.utime(self.owner, (t, t))

    def test_owner_file_made_and_removed(self):
        with filelock.FileLock(self.lock, timeout=1) as lk:
            self.assertTrue(lk.fallback)
            with open(self.owner) as f:
                pid, host, _ = f.read().split()
            self.assertEqual((int(pid), host), (os.getpid(), socket.gethostname()))
            with filelock.FileLock(self.lock, timeout=1):       # re-entrant here too
                pass
            self.assertTrue(os.path.exists(self.owner))
        self.assertFalse(os.path.exists(self.owner))

    def test_live_holder_blocks_until_timeout(self):
        self.write_owner("%d %s %f\n" % (os.getppid(), socket.gethostname(), time.time()))
        with self.assertRaises(filelock.LockTimeout) as cm:
            filelock.FileLock(self.lock, timeout=0.3).acquire()
        self.assertIn("pid %d" % os.getppid(), str(cm.exception))
        self.assertIn(self.owner, str(cm.exception))
        self.assertTrue(os.path.exists(self.owner))     # not ours, not stale: left alone

    def test_dead_pid_is_stale(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.communicate()
        self.write_owner("%d %s %f\n" % (p.pid, socket.gethostname(), time.time()))
        with filelock.FileLock(self.lock, timeout=2) as lk:
            with open(self.owner) as f:
                self.assertEqual(int(f.read().split()[0]), os.getpid())
            self.assertTrue(lk.fallback)

    def test_old_owner_file_is_stale(self):
        self.write_owner("%d %s %f\n" % (os.getppid(), "some-other-host", time.time() - 9999), age=9999)
        with filelock.FileLock(self.lock, timeout=2, stale=600):
            pass
        self.assertFalse(os.path.exists(self.owner))

    def test_other_host_fresh_is_respected(self):
        self.write_owner("1 some-other-host %f\n" % time.time())
        with self.assertRaises(filelock.LockTimeout):
            filelock.FileLock(self.lock, timeout=0.2).acquire()

    def test_empty_owner_file_from_a_crash_is_stale(self):
        self.write_owner("", age=30)
        with filelock.FileLock(self.lock, timeout=2):
            pass

    def test_threads_serialize_on_owner_file(self):
        inside, peak = [0], [0]
        mu = threading.Lock()

        def work():
            for _ in range(20):
                with filelock.FileLock(self.lock, timeout=10):
                    with mu:
                        inside[0] += 1
                        peak[0] = max(peak[0], inside[0])
                    time.sleep(0.0005)
                    with mu:
                        inside[0] -= 1
        ts = [threading.Thread(target=work) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(peak[0], 1)

    def test_unexpected_os_error_is_raised(self):
        def boom(fd):
            raise OSError(errno.EIO, "I/O error")
        filelock._try_kernel_lock = boom
        with self.assertRaises(OSError):
            filelock.FileLock(self.lock, timeout=1).acquire()
        filelock._try_kernel_lock = self._orig
        with filelock.FileLock(self.lock, timeout=1):       # nothing left half-held in this process
            pass


if __name__ == "__main__":
    unittest.main()
