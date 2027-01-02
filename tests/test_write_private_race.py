"""util.write_private: unique temp file, 0600 from creation, fsync, atomic rename, cleanup."""
import json
import multiprocessing
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import util  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import privfile  # noqa: E402

POSIX = not sys.platform.startswith("win")


def _writer(args):
    p, n, rounds = args
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lp import util as u
    for i in range(rounds):
        u.save_json(p, {"writer": n, "i": i, "pad": "x" * (4096 * (n + 1))})
    return n


class WritePrivateRace(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-wpr-")
        self.p = os.path.join(self.d, "config.json")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _leftovers(self):
        return sorted(f for f in os.listdir(self.d) if f.endswith(".tmp"))

    def test_basic_text_and_bytes(self):
        util.write_private(self.p, "héllo")
        self.assertEqual(open(self.p, encoding="utf-8").read(), "héllo")
        util.write_private(self.p, b"\x00\x01", mode="wb")
        self.assertEqual(open(self.p, "rb").read(), b"\x00\x01")
        self.assertEqual(self._leftovers(), [])

    def test_bad_mode_and_type_rejected(self):
        with self.assertRaises(ValueError):
            util.write_private(self.p, "x", mode="a")
        with self.assertRaises(TypeError):
            util.write_private(self.p, 123)
        self.assertFalse(os.path.exists(self.p))
        self.assertEqual(self._leftovers(), [])

    def test_unique_temp_per_write(self):
        seen = []
        real = os.replace

        def spy(src, dst):
            seen.append(src)
            return real(src, dst)
        with mock.patch.object(util.os, "replace", side_effect=spy):
            util.write_private(self.p, "a")
            util.write_private(self.p, "b")
        self.assertEqual(len(set(seen)), 2)
        for s in seen:
            self.assertEqual(os.path.dirname(s), self.d)
            self.assertNotEqual(s, self.p + ".tmp")

    @unittest.skipUnless(POSIX, "POSIX modes")
    def test_mode_0600_with_stale_world_readable_tmp(self):
        stale = self.p + ".tmp"
        with open(stale, "w") as f:
            f.write("old")
        os.chmod(stale, 0o644)
        old_umask = os.umask(0)
        try:
            modes = []
            real = os.replace

            def spy(src, dst):
                modes.append(stat.S_IMODE(os.stat(src).st_mode))
                return real(src, dst)
            with mock.patch.object(util.os, "replace", side_effect=spy):
                util.write_private(self.p, "secret")
        finally:
            os.umask(old_umask)
        self.assertEqual(modes, [0o600])
        self.assertEqual(stat.S_IMODE(os.stat(self.p).st_mode), 0o600)
        self.assertEqual(open(stale).read(), "old")  # not ours: untouched

    @unittest.skipUnless(POSIX, "symlinks")
    def test_planted_symlink_tmp_not_followed(self):
        victim = os.path.join(self.d, "victim")
        with open(victim, "w") as f:
            f.write("keep")
        os.chmod(victim, 0o644)
        os.symlink(victim, self.p + ".tmp")
        util.write_private(self.p, "secret")
        self.assertEqual(open(victim).read(), "keep")
        self.assertEqual(stat.S_IMODE(os.stat(victim).st_mode), 0o644)
        self.assertEqual(open(self.p).read(), "secret")
        self.assertFalse(os.path.islink(self.p))

    @unittest.skipUnless(POSIX, "POSIX modes")
    def test_existing_world_readable_target_becomes_0600(self):
        with open(self.p, "w") as f:
            f.write("{}")
        os.chmod(self.p, 0o644)
        util.save_json(self.p, {"k": 1})
        self.assertEqual(stat.S_IMODE(os.stat(self.p).st_mode), 0o600)

    def test_fsync_before_replace(self):
        order = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch.object(util.os, "fsync", side_effect=lambda fd: (order.append("fsync"), real_fsync(fd))[1]), \
                mock.patch.object(util.os, "replace", side_effect=lambda a, b: (order.append("replace"), real_replace(a, b))[1]):
            util.write_private(self.p, "x")
        self.assertIn("replace", order)
        self.assertEqual(order[0], "fsync")
        self.assertLess(order.index("fsync"), order.index("replace"))

    def test_cleanup_when_write_fails(self):
        util.write_private(self.p, "orig")
        with mock.patch.object(util.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                util.write_private(self.p, "new")
        self.assertEqual(open(self.p).read(), "orig")
        self.assertEqual(self._leftovers(), [])

    def test_cleanup_when_replace_fails(self):
        with mock.patch.object(util.os, "replace", side_effect=OSError("nope")):
            with self.assertRaises(OSError):
                util.write_private(self.p, "new")
        self.assertFalse(os.path.exists(self.p))
        self.assertEqual(self._leftovers(), [])

    def test_windows_replace_retries_permission_error(self):
        calls = []
        real = os.replace

        def flaky(a, b):
            calls.append(a)
            if len(calls) < 3:
                raise PermissionError(13, "in use")
            return real(a, b)
        with mock.patch.object(util, "IS_WIN", True), mock.patch.object(util.os, "replace", side_effect=flaky), \
                mock.patch.object(util.time, "sleep") as sl:
            util.write_private(self.p, "win")
        self.assertEqual(len(calls), 3)
        self.assertEqual(sl.call_count, 2)
        self.assertEqual(open(self.p).read(), "win")
        self.assertEqual(self._leftovers(), [])

    def test_windows_replace_gives_up_and_cleans(self):
        with mock.patch.object(util, "IS_WIN", True), \
                mock.patch.object(util.os, "replace", side_effect=PermissionError(13, "in use")), \
                mock.patch.object(util.time, "sleep"):
            with self.assertRaises(PermissionError):
                util.write_private(self.p, "win")
        self.assertEqual(self._leftovers(), [])

    def test_private_to_this_user_even_in_a_shared_folder(self):
        """POSIX: 0600. Windows: a protected DACL (this user + SYSTEM), also when the folder grants everyone read, as a
        folder shared with other users does (icacls /grant *S-1-1-0:(OI)(CI)R)."""
        if not POSIX:
            import subprocess
            r = subprocess.run(["icacls", self.d, "/grant", "*S-1-1-0:(OI)(CI)R"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            plain = os.path.join(self.d, "plain.txt")
            with open(plain, "w") as f:
                f.write("x")
            self.assertIsNotNone(privfile.problem(plain), "the shared folder must really let others read a plain file")
        util.write_private(self.p, "secret")
        self.assertIsNone(privfile.problem(self.p))
        util.write_private(self.p, "again")               # a rewrite (rename over the old file) stays private
        self.assertIsNone(privfile.problem(self.p))

    def test_posix_permission_error_not_retried(self):
        with mock.patch.object(util, "IS_WIN", False), \
                mock.patch.object(util.os, "replace", side_effect=PermissionError(13, "denied")) as rp, \
                mock.patch.object(util.time, "sleep") as sl:
            with self.assertRaises(PermissionError):
                util.write_private(self.p, "x")
        self.assertEqual(rp.call_count, 1)
        sl.assert_not_called()

    def test_concurrent_threads(self):
        errs = []

        def run(n):
            try:
                for i in range(50):
                    util.save_json(self.p, {"writer": n, "i": i, "pad": "y" * 8192})
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))
        ts = [threading.Thread(target=run, args=(n,)) for n in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs, [])
        obj = json.load(open(self.p))
        self.assertIn(obj["writer"], range(8))
        self.assertEqual(obj["i"], 49)
        self.assertEqual(self._leftovers(), [])

    def test_concurrent_processes(self):
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(4) as pool:
            done = pool.map(_writer, [(self.p, n, 40) for n in range(4)])
        self.assertEqual(sorted(done), [0, 1, 2, 3])
        obj = json.load(open(self.p))  # always a whole, valid file
        self.assertEqual(len(obj["pad"]), 4096 * (obj["writer"] + 1))
        self.assertEqual(obj["i"], 39)
        self.assertEqual(self._leftovers(), [])
        if POSIX:
            self.assertEqual(stat.S_IMODE(os.stat(self.p).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
