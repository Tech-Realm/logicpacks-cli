"""lpc gpu sync: the live two-way SyncLoop. The "box" is a folder on this computer: the fake ssh runs the listing with sh there, and
fake xfer.push/pull copy files (mtime kept, like rsync -a). filesel is stubbed until the real one lands."""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.gpurent.link import watch                      # noqa: E402
from lp.gpurent.link.filesel import Selection           # noqa: E402
from lp.gpurent.link.xfer import Result                 # noqa: E402

T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class FakeRemote:
    """ssh_argv runs the command with the local sh; flaky=n makes the next n calls fail like a dropped ssh (exit 255)."""

    def __init__(self):
        self.flaky = 0
        self.calls = []

    def ssh_argv(self, cmd=None, batch=True, tty=False):
        self.calls.append(cmd)
        if self.flaky:
            self.flaky -= 1
            return ["sh", "-c", "echo 'ssh: connect to host box port 22: Connection refused' >&2; exit 255"]
        return ["sh", "-c", cmd]


class FakeFilesel:
    Selection = Selection

    ignored_paths = ()

    @classmethod
    def ignored(cls, relpath, root):
        return relpath.startswith(cls.ignored_paths) if cls.ignored_paths else False

    @staticmethod
    def is_secret(relpath, head=b""):
        return "env-file" if os.path.basename(relpath).startswith(".env") else None

    @classmethod
    def select(cls, root, with_secrets=(), extra_ignores=()):
        sel = Selection(root=root)
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in (".git", ".lpc", "node_modules", ".venv", "__pycache__")]
            for fn in fns:
                rel = os.path.relpath(os.path.join(dp, fn), root).replace(os.sep, "/")
                if cls.is_secret(rel) and rel not in with_secrets:
                    sel.skipped_secret.append((rel, "env-file"))
                    continue
                sel.files.append(rel)
        sel.files.sort()
        return sel


class FakeXfer:
    def __init__(self, box):
        self.box = box
        self.fail = False
        self.log = []

    def push(self, remote, sel, remote_dir, delete=False):
        self.log.append(("push", list(sel.files)))
        if self.fail:
            return Result(ok=False, error="rsync: connection unexpectedly closed")
        files = [f for f in sel.files if not FakeFilesel.is_secret(f) or f in sel.with_secrets]   # xfer's push-time re-check
        for f in files:
            dst = os.path.join(remote_dir, f)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(sel.root, f), dst)
        return Result(ok=True, sent=len(files), changed=files)

    def pull(self, remote, root, remote_dir, exclude_secret=True, only=None, prefer=None):
        self.log.append(("pull", list(only or []), root))
        self.prefers = getattr(self, "prefers", []) + [prefer]
        if self.fail:
            return Result(ok=False, error="rsync: connection unexpectedly closed")
        only = [f for f in only if not f.endswith(".gated")]          # xfer's own gate (filesel.pull_reason)
        for f in only:
            dst = os.path.join(root, f)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(remote_dir, f), dst)
        return Result(ok=True, sent=len(only), changed=list(only))


def write(base, rel, text, mtime):
    p = os.path.join(base, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)
    os.utime(p, (mtime, mtime))


def read(base, rel):
    # Windows: while the sync replaces the file, opening it fails with a sharing violation (PermissionError) for a moment;
    # a poll reads it again instead of erroring out
    end = time.time() + 5
    while True:
        try:
            with open(os.path.join(base, rel)) as fh:
                return fh.read()
        except PermissionError:
            if os.name != "nt" or time.time() > end:
                raise
            time.sleep(0.05)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-watch-")
        self.local = os.path.join(self.tmp, "proj")
        self.box = os.path.join(self.tmp, "box", "proj")
        os.makedirs(self.local)
        os.makedirs(self.box)
        self.clock = Clock()
        self.remote = FakeRemote()
        self.xfer = FakeXfer(self.box)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def loop(self, **kw):
        kw.setdefault("clock", self.clock)
        return watch.SyncLoop(self.remote, self.local, self.box, xfer=self.xfer, filesel=FakeFilesel, **kw)

    def synced(self, rels):
        """both sides start with the same files (as after the first push)."""
        for i, rel in enumerate(rels):
            write(self.local, rel, "v1 " + rel, T0 - 100 + i)
            write(self.box, rel, "v1 " + rel, T0 - 100 + i)


class ListingTest(Base):
    def test_listing_parse_and_unchanged_checksum(self):
        write(self.box, "a.txt", "hello", T0)
        write(self.box, "sub dir/b c.py", "x" * 10, T0 + 5)
        write(self.box, "node_modules/x.js", "no", T0)
        write(self.box, ".git/HEAD", "no", T0)
        out = subprocess.run(["sh", "-c", watch.listing_script(self.box)], capture_output=True, text=True).stdout
        ck, files = watch.parse_listing(out)
        self.assertEqual(files, {"a.txt": (T0, 5), "sub dir/b c.py": (T0 + 5, 10)})
        out2 = subprocess.run(["sh", "-c", watch.listing_script(self.box, ck)], capture_output=True, text=True).stdout
        self.assertEqual(watch.parse_listing(out2), (ck, None))      # unchanged: only the checksum comes back

    def test_empty_and_missing_folder(self):
        out = subprocess.run(["sh", "-c", watch.listing_script(self.box)], capture_output=True, text=True).stdout
        self.assertEqual(watch.parse_listing(out)[1], {})
        p = subprocess.run(["sh", "-c", watch.listing_script(self.box + "-gone")], capture_output=True, text=True)
        self.assertEqual(p.returncode, 3)
        with self.assertRaises(ValueError):
            watch.parse_listing(p.stdout)
        with self.assertRaises(ValueError):
            watch.parse_listing("LPCW1 1 2\n1.0 3 ./a\n")             # cut short: no end marker

    def test_home_relative_dir_is_expandable(self):
        self.assertTrue(watch.listing_script("~/proj x").startswith("cd \"$HOME\"/'proj x' "))


class SyncTest(Base):
    def test_edit_local_goes_up(self):
        self.synced(["a.txt", "src/m.py"])
        s = self.loop()
        self.assertTrue(s.run_once())
        self.assertEqual(s.status()["pushed"], 0)
        write(self.local, "src/m.py", "v2 local", T0 + 10)
        write(self.local, "new/n.txt", "brand new", T0 + 11)
        self.assertTrue(s.run_once())
        self.assertEqual(read(self.box, "src/m.py"), "v2 local")
        self.assertEqual(read(self.box, "new/n.txt"), "brand new")
        self.assertEqual(s.status()["pushed"], 2)
        self.assertIsNotNone(s.status()["last_push"])
        s.run_once()                                                   # the pushed copies are adopted: nothing moves back
        self.assertTrue(s.run_once())
        self.assertEqual(s.status()["pulled"], 0)
        self.assertEqual(s.status()["pushed"], 2)

    def test_edit_remote_comes_down(self):
        self.synced(["a.txt"])
        s = self.loop()
        s.run_once()
        write(self.box, "a.txt", "v2 box", T0 + 10)
        write(self.box, "out/result.csv", "1,2", T0 + 11)
        write(self.box, ".env", "TOKEN=box", T0 + 11)                 # a secret made on the box stays there
        write(self.box, "node_modules/x.js", "x", T0 + 11)
        s.run_once()
        self.assertEqual(read(self.local, "a.txt"), "v2 box")
        self.assertEqual(read(self.local, "out/result.csv"), "1,2")
        self.assertFalse(os.path.exists(os.path.join(self.local, ".env")))
        self.assertFalse(os.path.exists(os.path.join(self.local, "node_modules")))
        s.run_once()
        s.run_once()
        st = s.status()
        self.assertEqual((st["pulled"], st["pushed"]), (2, 0))

    def test_both_edit_newest_wins_and_loser_saved(self):
        self.synced(["a.txt", "b.txt"])
        s = self.loop()
        s.run_once()
        write(self.local, "a.txt", "local newer", T0 + 20)
        write(self.box, "a.txt", "box older!", T0 + 10)
        write(self.local, "b.txt", "local older", T0 + 10)
        write(self.box, "b.txt", "box newer!!", T0 + 20)
        self.clock.t = T0 + 30
        s.run_once()
        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(T0 + 30))
        cdir = os.path.join(self.local, ".lpc", "conflicts", ts)
        self.assertEqual(read(self.box, "a.txt"), "local newer")
        self.assertEqual(read(cdir, "a.txt"), "box older!")
        self.assertEqual(read(self.local, "b.txt"), "box newer!!")
        self.assertEqual(read(cdir, "b.txt"), "local older")
        log = read(self.local, ".lpc/conflicts.log").splitlines()
        self.assertEqual(len(log), 2)
        self.assertIn("a.txt\tkept=local", log[0])
        self.assertIn("b.txt\tkept=remote", log[1])
        self.assertEqual(s.status()["conflicts"], 2)
        s.run_once()
        s.run_once()                                                   # settled: no more conflicts, nothing moves
        self.assertEqual(s.status()["conflicts"], 2)
        self.assertFalse(os.path.exists(os.path.join(self.box, ".lpc")))

    def test_delete_semantics(self):
        self.synced(["gone_local.txt", "gone_box.txt", "del_here_edit_there.txt", "del_there_edit_here.txt", "keep.txt"])
        s = self.loop()
        s.run_once()
        os.remove(os.path.join(self.local, "gone_local.txt"))
        os.remove(os.path.join(self.box, "gone_box.txt"))
        os.remove(os.path.join(self.local, "del_here_edit_there.txt"))
        write(self.box, "del_here_edit_there.txt", "edited on box", T0 + 10)
        os.remove(os.path.join(self.box, "del_there_edit_here.txt"))
        write(self.local, "del_there_edit_here.txt", "edited here", T0 + 10)
        s.run_once()
        self.assertFalse(os.path.exists(os.path.join(self.box, "gone_local.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.local, "gone_box.txt")))
        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(T0))
        self.assertEqual(read(self.local, ".lpc/trash/%s/gone_box.txt" % ts), "v1 gone_box.txt")   # never removed outright
        self.assertIn("gone_box.txt\tdeleted on the GPU: moved to .lpc/trash/", read(self.local, ".lpc/conflicts.log"))
        self.assertEqual(read(self.local, "del_here_edit_there.txt"), "edited on box")
        self.assertEqual(read(self.box, "del_there_edit_here.txt"), "edited here")
        self.assertTrue(os.path.exists(os.path.join(self.local, "keep.txt")))
        self.assertEqual(s.status()["deleted"], 2)

    def test_never_delete_on_failed_listing(self):
        self.synced(["a.txt", "b.txt"])
        s = self.loop()
        s.run_once()
        os.remove(os.path.join(self.local, "a.txt"))
        shutil.rmtree(self.box)                                        # box folder gone / wrong: listing fails, nothing deleted
        self.assertFalse(s.run_once())
        self.assertTrue(os.path.exists(os.path.join(self.local, "b.txt")))
        self.assertIn("exit 3", s.status()["error"])
        os.makedirs(self.box)
        write(self.box, "b.txt", "v1 b.txt", T0 - 99)

    def test_flaky_ssh_backs_off_and_recovers(self):
        self.synced(["a.txt"])
        s = self.loop()
        s.run_once()
        write(self.local, "a.txt", "v2", T0 + 10)
        os.remove(os.path.join(self.box, "a.txt"))                    # even with a deleted remote file, a failed round does nothing
        self.remote.flaky = 6
        delays = []
        for _ in range(6):
            self.assertFalse(s.run_once())
            delays.append(s.delay)
            self.assertEqual(s.status()["state"], "error")
            self.assertIn("Connection refused", s.status()["error"])
        self.assertEqual(delays, [1, 2, 4, 8, 16, 30])
        self.assertTrue(os.path.exists(os.path.join(self.local, "a.txt")))
        self.assertTrue(s.run_once())
        self.assertEqual(s.status()["error"], "")
        self.assertEqual(s.delay, 1.0)
        self.assertEqual(read(self.box, "a.txt"), "v2")                # changed here + missing there: the change wins

    def test_failed_push_is_retried(self):
        self.synced(["a.txt"])
        s = self.loop()
        s.run_once()
        write(self.local, "a.txt", "v2", T0 + 10)
        self.xfer.fail = True
        self.assertFalse(s.run_once())
        self.assertIn("push failed", s.status()["error"])
        self.xfer.fail = False
        self.assertTrue(s.run_once())
        self.assertEqual(read(self.box, "a.txt"), "v2")

    def test_with_secrets_file_keeps_syncing(self):
        write(self.local, ".env", "A=1", T0)
        write(self.local, "other/.env.local", "B=1", T0)
        s = self.loop(with_secrets=(".env",))
        s.run_once()
        self.assertEqual(read(self.box, ".env"), "A=1")
        write(self.local, ".env", "A=22", T0 + 10)                      # a later edit of the named secret still goes up
        s.run_once()
        self.assertEqual(read(self.box, ".env"), "A=22")
        self.assertFalse(os.path.exists(os.path.join(self.box, "other")))   # an unnamed secret never does

    def test_failed_pull_is_retried_after_an_unchanged_listing(self):
        self.synced(["a.txt"])
        s = self.loop()
        s.run_once()
        write(self.box, "a.txt", "v2 box", T0 + 10)
        self.xfer.fail = True
        self.assertFalse(s.run_once(full=False))
        self.xfer.fail = False
        self.assertTrue(s.run_once(full=False))                        # the box is unchanged since: still pulled
        self.assertEqual(read(self.local, "a.txt"), "v2 box")

    def test_long_idle_in_place_edit_is_seen_within_the_cold_cycle(self):
        self.synced(["f%02d.txt" % i for i in range(10)])
        s = self.loop()
        for _ in range(30):
            self.clock.t += 1
            s.tick()
        for i in range(10):                                            # in-place edits: no directory change
            write(self.local, "f%02d.txt" % i, "edited %d" % i, T0 + 50)
        for _ in range(9):                                             # 8 s bound: cold_slices (2) x idle_interval (4 s) + 1
            self.clock.t += 1
            s.tick()
        self.assertEqual([read(self.box, "f%02d.txt" % i) for i in range(10)], ["edited %d" % i for i in range(10)])

    def test_idle_slows_down_but_local_edits_go_at_once(self):
        self.synced(["a.txt", "b.txt"])
        s = self.loop(idle_interval=4)
        seen = []
        for _ in range(6):
            s.run_once()
            seen.append(s.remote_every)
        self.assertEqual(seen, [1.0, 1.0, 2.0, 4.0, 4.0, 4.0])
        n = len(self.remote.calls)
        for _ in range(8):                                             # 8 idle ticks, 1 s apart: the box is listed twice
            self.clock.t += 1
            s.tick()
        self.assertEqual(len(self.remote.calls) - n, 2)
        self.clock.t += 1
        s.tick()                                                       # a fresh round just ran: next box listing is 4 s away
        write(self.local, "a.txt", "v2 local", T0 + 10)                # an in-place edit (no directory change)
        for _ in range(4):                                             # seen within one slice cycle, and pushed right away
            if read(self.box, "a.txt") == "v2 local":
                break
            self.clock.t += 1
            s.tick()
        self.assertEqual(read(self.box, "a.txt"), "v2 local")
        self.assertEqual(s.remote_every, 1.0)
        write(self.local, "c.txt", "new file", T0 + 11)                # a new file changes the directory: seen on the next tick
        self.clock.t += 1
        s.tick()
        self.assertEqual(read(self.box, "c.txt"), "new file")


class SafetyTest(Base):
    def tearDown(self):
        FakeFilesel.ignored_paths = ()
        super().tearDown()

    def test_mass_delete_on_the_box_is_held(self):
        rels = ["f%03d.txt" % i for i in range(40)]
        self.synced(rels)
        s = self.loop()
        s.run_once()
        for r in rels[:30]:                                            # rm on the box: 30 > max(20, 40/4)
            os.remove(os.path.join(self.box, r))
        write(self.local, "f039.txt", "still syncing", T0 + 10)
        self.assertTrue(s.run_once())
        st = s.status()
        self.assertEqual(st["state"], "error")
        self.assertIn("the GPU folder lost 30 files; run `lpc gpu sync", st["error"])
        self.assertEqual(st["held_deletes"], {"local": 30, "remote": 0})
        self.assertEqual(len([r for r in rels if os.path.exists(os.path.join(self.local, r))]), 40)
        self.assertEqual(read(self.box, "f039.txt"), "still syncing")   # the rest keeps syncing
        s.run_once()
        self.assertIn("lost 30 files", s.status()["error"])            # still held until the user decides
        self.assertTrue(s.resolve_deletes("local"))                    # --push: the box gets them back
        s.run_once()
        self.assertEqual(len(os.listdir(self.box)), 40)
        self.assertEqual(s.status()["error"], "")

    def test_mass_delete_resolved_as_remote_goes_to_trash(self):
        rels = ["f%03d.txt" % i for i in range(40)]
        self.synced(rels)
        s = self.loop()
        s.run_once()
        for r in rels[:30]:
            os.remove(os.path.join(self.box, r))
        s.run_once()
        self.assertTrue(s.resolve_deletes("remote"))                   # --pull: accept the box's state
        left = sorted(f for f in os.listdir(self.local) if f.endswith(".txt"))
        self.assertEqual(left, rels[30:])
        ts = os.listdir(os.path.join(self.local, ".lpc", "trash"))[0]
        self.assertEqual(len(os.listdir(os.path.join(self.local, ".lpc", "trash", ts))), 30)
        self.assertIsNone(s.guard)

    def test_mass_delete_here_is_held_too(self):
        rels = ["f%03d.txt" % i for i in range(40)]
        self.synced(rels)
        s = self.loop()
        s.run_once()
        for r in rels[:25]:
            os.remove(os.path.join(self.local, r))
        s.run_once()
        self.assertIn("25 files were deleted here", s.status()["error"])
        self.assertEqual(len(os.listdir(self.box)), 40)

    def test_trash_older_than_7_days_is_pruned_at_start(self):
        old = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(T0 - 8 * 86400))
        new = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(T0 - 6 * 86400))
        for n in (old, new, "mine"):
            write(self.local, ".lpc/trash/%s/x.txt" % n, "x", T0)
        s = self.loop(interval=100, idle_interval=100)
        s.start()
        s.stop(final=False)
        self.assertEqual(sorted(os.listdir(os.path.join(self.local, ".lpc", "trash"))), sorted([new, "mine"]))

    def test_filesel_ignored_box_paths_stay_there(self):
        FakeFilesel.ignored_paths = ("build/",)
        s = self.loop()
        write(self.box, "build/big.bin", "x" * 100, T0)
        write(self.box, "ok.txt", "ok", T0)
        s.run_once()
        self.assertFalse(os.path.exists(os.path.join(self.local, "build")))
        self.assertEqual(read(self.local, "ok.txt"), "ok")

    def test_refused_pull_is_not_recorded_nor_retried(self):
        s = self.loop()
        write(self.box, "weights.gated", "secret-ish", T0)
        s.run_once()
        self.assertFalse(os.path.exists(os.path.join(self.local, "weights.gated")))
        self.assertNotIn("weights.gated", s.base)
        n = len(self.xfer.log)
        s.run_once()
        s.run_once()
        self.assertEqual(len(self.xfer.log), n)                        # not asked again while it is unchanged
        write(self.box, "weights.gated", "changed!!", T0 + 5)
        s.run_once()
        self.assertEqual(len(self.xfer.log), n + 1)

    def test_symlinked_parent_is_never_written_through(self):
        self.synced(["sub/a.txt", "top.txt"])
        outside = os.path.join(self.tmp, "elsewhere")
        os.makedirs(outside)
        s = self.loop()
        s.run_once()
        shutil.rmtree(os.path.join(self.local, "sub"))
        os.symlink(outside, os.path.join(self.local, "sub"))          # made here after the selection
        write(outside, "a.txt", "v1 sub/a.txt", T0 - 100)             # looks like the synced file, through the link
        if os.utime in os.supports_follow_symlinks:                   # not on Windows
            os.utime(os.path.join(self.local, "sub"), (T0 - 100, T0 - 100), follow_symlinks=False)
        write(self.box, "sub/new.txt", "from box", T0 + 5)
        os.remove(os.path.join(self.box, "sub/a.txt"))
        s._sel_at = None
        s.run_once()
        s.run_once()
        self.assertEqual(sorted(os.listdir(outside)), ["a.txt"])      # nothing pulled into or trashed out of /elsewhere
        self.assertIn("symlink out of the project: skipped", read(self.local, ".lpc/conflicts.log"))

    @unittest.skipIf(os.name == "nt", "no newline in a Windows file name")
    def test_newline_names_logged_once(self):
        write(self.box, "bad\nname.txt", "x", T0)
        write(self.box, "good.txt", "g", T0)
        write(self.local, "also\nbad.txt", "y", T0)
        s = self.loop()
        for _ in range(3):
            self.assertTrue(s.run_once())
        self.assertEqual(read(self.local, "good.txt"), "g")
        self.assertFalse(os.path.exists(os.path.join(self.box, "also\nbad.txt")))
        log = read(self.local, ".lpc/conflicts.log")
        self.assertEqual(log.count("with a newline in the name"), 1)
        self.assertEqual(log.count("a newline in the name: not synced"), 1)
        self.assertFalse(os.path.exists(os.path.join(self.local, "bad")))


class SlowLinkTest(Base):
    """A far box: every ssh session costs L s of fake time; xfer opens one per call (its probe is cached and pull(only=) skips
    the box listing). The thread is driven with step() on the fake clock: no wall sleeps."""
    L = 0.3

    def setUp(self):
        super().setUp()
        clock, L = self.clock, self.L

        def slow_run(argv, timeout=60):
            clock.t += L
            return watch._run(argv)
        self.slow_run = slow_run
        xf = self.xfer
        push, pull = xf.push, xf.pull

        def slow_push(*a, **k):
            clock.t += L
            return push(*a, **k)

        def slow_pull(*a, **k):
            clock.t += L
            return pull(*a, **k)
        xf.push, xf.pull = slow_push, slow_pull

    def drive(self, s, until, limit=60.0):
        t0 = self.clock.t
        while not until():
            self.assertLess(self.clock.t - t0, limit, "never synced")
            self.clock.t += s.step()
        return self.clock.t - t0

    def idle_loop(self):
        self.synced(["a.txt", "src/hot.py"])
        s = self.loop(run=self.slow_run)
        write(self.local, "src/hot.py", "edited once", self.clock.t)      # in the working set from now on
        for _ in range(40):                                              # settle: idle cadence (box every 4 s)
            self.clock.t += s.step()
        self.assertEqual(s.remote_every, 4.0)
        return s

    def test_local_edit_reaches_the_box_fast(self):
        s = self.idle_loop()
        worst = 0.0
        for i, (rel, text) in enumerate([("new/n.txt", "new file"), ("src/hot.py", "edited again"), ("a.txt", "renamed in")]):
            w = s.step()                                                 # the edit lands right after a tick looked
            t_edit = self.clock.t
            if rel == "a.txt":                                           # an editor that saves by rename
                write(self.local, "a.tmp", text, t_edit)
                os.replace(os.path.join(self.local, "a.tmp"), os.path.join(self.local, rel))
            else:
                write(self.local, rel, text, t_edit)
            self.clock.t += w
            self.drive(s, lambda: os.path.exists(os.path.join(self.box, rel)) and read(self.box, rel) == text)
            worst = max(worst, self.clock.t - t_edit)
            lr = s.status()["last_round"]                               # a change seen by the scan starts its round at once
            self.assertEqual(lr["seen"], 0.0)
            self.assertLessEqual(lr["list_end"], self.L + 1e-6)
            self.assertIn("push_end", lr)
            for _ in range(20):
                self.clock.t += s.step()
        # one tick (1 s) + the listing (1 ssh) + the push (1 ssh)
        self.assertLessEqual(worst, 1.0 + 2 * self.L + 1e-6)
        self.assertLessEqual(worst, 5.0)

    def test_cold_in_place_edit_without_a_feed_is_bounded_by_the_cold_cycle(self):
        s = self.idle_loop()                                             # no start(): polling only, as on Windows
        w = s.step()
        t_edit = self.clock.t
        with open(os.path.join(self.local, "a.txt"), "a") as fh:
            fh.write(" in place")
        self.clock.t += w
        self.drive(s, lambda: read(self.box, "a.txt").endswith(" in place"))
        # cold_slices x idle_interval (8 s) + one tick + the round (listing + push)
        self.assertLessEqual(self.clock.t - t_edit, s.cold_slices * s.idle_interval + 1.0 + 2 * self.L + 1e-6)

    def test_box_edit_comes_down_within_idle_interval_plus_a_round(self):
        s = self.idle_loop()
        r0 = s.rounds
        while s.rounds == r0:                                           # worst case: the edit lands right after a listing
            self.clock.t += s.step()
        t_edit = self.clock.t
        write(self.box, "a.txt", "from the box", t_edit)
        self.drive(s, lambda: read(self.local, "a.txt") == "from the box")
        took = self.clock.t - t_edit
        # polling (no box events): idle_interval after the last listing STARTED + 1 tick, then the listing + the pull
        self.assertLessEqual(took, s.idle_interval + 2 * self.L + 1.0 + 1e-6)


class NotifierTest(Base):
    @unittest.skipUnless(sys.platform.startswith("linux"), "inotify is Linux")
    def test_inotify_close_never_reads_a_reused_fd(self):
        seen = []
        n = watch._Inotify(self.local, lambda: seen.append(1))
        n.watch_dirs([""])
        write(self.local, "x.txt", "x", T0)
        deadline = time.time() + 5
        while not seen and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(seen)
        n.close()
        self.assertFalse(n._t.is_alive())                              # the reader is gone before close() returns
        self.assertEqual(n._fd, -1)                                    # and it closed the fd itself
        r, w = os.pipe()                                               # the same fd number may come back now
        try:
            os.write(w, b"hello")
            time.sleep(0.2)
            self.assertEqual(os.read(r, 5), b"hello")                  # nobody stole the bytes
        finally:
            os.close(r)
            os.close(w)
        n.close()                                                      # twice: fine
        n.watch_dirs(["sub"])                                          # after close: a no-op, no error

    @unittest.skipUnless(sys.platform == "darwin", "FSEvents is macOS")
    def test_fsevents_close_releases_the_queue_and_is_idempotent(self):
        n = watch._FSEvents(self.local, lambda: None)
        self.assertIsNotNone(n._queue)
        n.close()
        self.assertIsNone(n._queue)
        self.assertIsNone(n._stream)
        n.close()
        n.__del__()

    def test_notify_off_or_broken_falls_back_to_polling_quietly(self):
        import contextlib
        import io
        from unittest import mock
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with mock.patch.dict(os.environ, {"LPC_SYNC_NOTIFY": "0"}):
                self.assertIsNone(watch.make_notifier(self.local, lambda: None))

            def boom(*a, **k):
                raise OSError("ctypes said no")
            with mock.patch.object(watch, "_FSEvents", boom), mock.patch.object(watch, "_Inotify", boom):
                self.assertIsNone(watch.make_notifier(self.local, lambda: None))
                self.synced(["a.txt"])
                s = watch.SyncLoop(self.remote, self.local, self.box, interval=0.02, idle_interval=0.02, xfer=self.xfer,
                                   filesel=FakeFilesel)
                s.start()
                try:
                    self.assertIsNone(s.status()["notify"])
                    deadline = time.time() + 10
                    while s.status()["rounds"] < 2 and time.time() < deadline:
                        time.sleep(0.01)
                    write(self.local, "a.txt", "polled", T0 + 10)
                    deadline = time.time() + 10
                    while read(self.box, "a.txt") != "polled" and time.time() < deadline:
                        time.sleep(0.02)
                    self.assertEqual(read(self.box, "a.txt"), "polled", s.status())
                finally:
                    s.stop(final=False)
        self.assertEqual(err.getvalue(), "")


class SlowLinkKRTest(SlowLinkTest):
    """The same at the e2e's Korea numbers: 1.2 s per ssh session over the shared connection."""
    L = 1.2


class FakeFeed:
    """Stands in for _BoxFeed: the test injects box events; die() is a dropped channel."""
    made = []

    def __init__(self, remote, remote_dir, on_event):
        self.on_event = on_event
        self.alive = self.ready = False
        self.notool = False
        self.changes, self.rescan, self.closed = {}, False, False
        FakeFeed.made.append(self)

    def start(self):
        self.alive = self.ready = True
        return self

    def inject(self, rel, sig):
        self.changes[rel] = sig
        self.on_event()

    def pending(self):
        return bool(self.changes or self.rescan)

    def take(self):
        c, r = self.changes, self.rescan
        self.changes, self.rescan = {}, False
        return c, r

    def die(self):
        self.alive = False
        self.on_event()

    def close(self):
        self.closed = True
        self.alive = False


class BoxEventsTest(SlowLinkKRTest):
    def setUp(self):
        super().setUp()
        FakeFeed.made = []

    def feed_loop(self, **kw):
        self.synced(["a.txt", "b.txt"])
        s = self.loop(run=self.slow_run, feed_factory=FakeFeed, **kw)
        s._feed_start()                                                # what start() does, without the thread
        for _ in range(80):
            self.clock.t += s.step()
        self.assertEqual(s.status()["box_events"], "live")
        self.assertEqual(s.remote_every, s.safety_interval)            # the listing is only a safety net now
        return s, FakeFeed.made[-1]

    def test_box_event_is_pulled_within_a_tick_and_one_session(self):
        s, feed = self.feed_loop()
        n = len(self.remote.calls)
        self.clock.t += 0.4                                            # somewhere inside the 1 s wait
        t_edit = self.clock.t
        write(self.box, "a.txt", "from the box", t_edit)
        st = os.stat(os.path.join(self.box, "a.txt"))
        feed.inject("a.txt", (float(int(st.st_mtime)), st.st_size))    # the watcher's line (the wait wakes on it)
        self.clock.t += 0.2                                            # the settle after the kick
        s.step()
        took = self.clock.t - t_edit
        self.assertEqual(read(self.local, "a.txt"), "from the box")
        self.assertLessEqual(took, 1.0 + self.L + 1e-6)                # 1 tick + 1 session (the pull)
        self.assertEqual(len(self.remote.calls), n)                    # no listing ssh for it
        self.assertEqual(s.status()["last_round"]["mode"], "events")
        self.assertEqual(self.xfer.prefers[-1], "tar")                  # a small file: one tar exec, not an rsync session
        s.run_once()                                                   # the next listing agrees: nothing moves
        s.run_once()
        self.assertEqual((s.status()["pulled"], s.status()["conflicts"]), (1, 0))

    def test_consecutive_events_stay_on_the_fast_path(self):
        s, feed = self.feed_loop()
        n = len(self.remote.calls)
        for i, text in enumerate(("first", "second!", "third!!!")):
            self.clock.t += 3
            write(self.box, "a.txt", text, self.clock.t)
            st = os.stat(os.path.join(self.box, "a.txt"))
            feed.inject("a.txt", (float(int(st.st_mtime)), st.st_size))
            self.clock.t += 0.2
            s.step()
            self.assertEqual(read(self.local, "a.txt"), text)
            self.assertEqual(s.status()["last_round"]["mode"], "events")
        self.assertEqual(len(self.remote.calls), n)                    # not one listing ssh for three box edits

    def test_local_change_lists_the_box_first_by_default(self):
        s, feed = self.feed_loop()                                     # conflict safety: no push from a cached picture
        self.clock.t += 3
        n = len(self.remote.calls)
        write(self.local, "c.txt", "new here", self.clock.t)
        self.clock.t += 1
        s.step()
        self.assertEqual(read(self.box, "c.txt"), "new here")
        self.assertEqual(len(self.remote.calls), n + 1)
        self.assertEqual(s.status()["last_round"]["mode"], "listing")

    def test_local_change_with_a_live_channel_pushes_without_a_listing(self):
        s, feed = self.feed_loop(cached_push=True)                     # opt-in until xfer keeps the box copy
        self.clock.t += 3
        n = len(self.remote.calls)
        w = s.step()
        t_edit = self.clock.t
        write(self.local, "c.txt", "new here", t_edit)                 # (the OS change feed would make an in-place edit as fast)
        self.clock.t += w
        self.drive(s, lambda: os.path.exists(os.path.join(self.box, "c.txt")))
        self.assertEqual(len(self.remote.calls), n)                    # no listing ssh before the push
        self.assertEqual(s.status()["last_round"]["mode"], "local-cached")
        self.assertLessEqual(self.clock.t - t_edit, 1.0 + self.L + 1e-6)  # 1 tick + the push
        os.remove(os.path.join(self.local, "b.txt"))                   # a local delete still lists the box first
        self.clock.t += 1
        s._sel_at = None
        s.step()
        self.assertEqual(len(self.remote.calls), n + 2)                # the listing + the rm
        self.assertFalse(os.path.exists(os.path.join(self.box, "b.txt")))

    def test_box_edit_with_a_pending_push_conflict_uses_the_event_picture(self):
        s, feed = self.feed_loop()
        self.clock.t += 3
        write(self.box, "a.txt", "box newer", self.clock.t + 50)       # the box edited it and told us
        st = os.stat(os.path.join(self.box, "a.txt"))
        feed.inject("a.txt", (float(int(st.st_mtime)), st.st_size))
        write(self.local, "a.txt", "local older", self.clock.t)        # and we edited it too
        s._hot["a.txt"] = self.clock.t
        self.clock.t += 0.2
        s.step()
        self.assertEqual(read(self.local, "a.txt"), "box newer")       # newest wins; ours is kept as the conflict copy
        self.assertEqual(s.status()["conflicts"], 1)

    def test_deletes_and_local_changes_still_go_through_a_listing(self):
        s, feed = self.feed_loop()
        os.remove(os.path.join(self.box, "b.txt"))
        feed.inject("b.txt", None)
        self.clock.t += 0.2
        n = len(self.remote.calls)
        s.step()
        self.assertEqual(len(self.remote.calls), n + 1)                # a real listing decided the delete
        self.assertFalse(os.path.exists(os.path.join(self.local, "b.txt")))
        self.assertEqual(s.status()["last_round"]["mode"], "listing")

    def test_channel_death_falls_back_to_polling_and_restarts(self):
        s, feed = self.feed_loop()
        feed.die()
        self.clock.t += s.step()
        self.assertTrue(feed.closed)
        self.assertEqual(s.remote_every, s.interval)                   # listing again right away
        t_edit = self.clock.t
        write(self.box, "a.txt", "while the channel is down", t_edit)
        self.drive(s, lambda: read(self.local, "a.txt") == "while the channel is down")
        self.assertLessEqual(self.clock.t - t_edit, s.idle_interval + 2 * self.L + 1.0 + 1e-6)
        self.assertGreaterEqual(len(FakeFeed.made), 2)                 # restarted after its backoff
        self.assertTrue(FakeFeed.made[-1].alive)


@unittest.skipIf(os.name == "nt", "the box side is a POSIX sh in its own session (os.setsid): the box is Linux, never Windows")
class BoxFeedRealTest(Base):
    """The real box watcher script, run by a local sh in its own session (as sshd would)."""

    class SessionRemote(FakeRemote):
        def __init__(self, path=None):
            super().__init__()
            self.path = path

        def ssh_argv(self, cmd=None, batch=True, tty=False):
            self.calls.append(cmd)
            env = ("PATH=%s; export PATH; " % shlex.quote(self.path)) if self.path else ""
            return [sys.executable, "-c", "import os, sys; os.setsid(); os.execv('/bin/sh', ['sh', '-c', sys.argv[1]])",
                    env + cmd]

    def test_events_pull_and_stop_leaves_no_process(self):
        self.synced(["a.txt", "sub/b.txt"])
        self.remote = self.SessionRemote()
        s = watch.SyncLoop(self.remote, self.local, self.box, interval=100, idle_interval=100, xfer=self.xfer,
                           filesel=FakeFilesel)
        s.start()
        try:
            deadline = time.time() + 15
            while (s.status()["box_events"] != "live" or s.status()["rounds"] < 1) and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(s.status()["box_events"], "live")
            feed = s._feed
            self.assertTrue(feed.pid and feed.wpids)
            time.sleep(0.2)
            write(self.box, "sub/b.txt", "edited on the box", T0 + 50)   # interval=100 s: only an event can wake the loop
            deadline = time.time() + 10
            while read(self.local, "sub/b.txt") != "edited on the box" and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(read(self.local, "sub/b.txt"), "edited on the box")
            while not (s.status()["last_round"] or {}).get("pull_end") and time.time() < deadline:
                time.sleep(0.01)                                       # the file lands before the round has finished
            lr = s.status()["last_round"]
            self.assertEqual(lr["mode"], "events")
            self.assertLess(lr["rx_abs"] - lr["box_ts"], 1.5)              # box saw it -> read here: same clock in this test
            self.assertLessEqual(lr["rx"], 0.0)                            # read before the round started
            self.assertEqual(s.remote_every, s.safety_interval) if s.status()["box_events"] == "live" else None
        finally:
            s.stop(final=False)
        deadline = time.time() + 5
        pids = [feed.pid] + feed.wpids
        alive = pids
        while alive and time.time() < deadline:
            alive = [p for p in pids if _alive(p)]
            time.sleep(0.05)
        self.assertEqual(alive, [], "box watcher processes left after stop()")
        self.assertFalse(feed._t.is_alive())

    def test_box_without_a_watcher_tool_polls(self):
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        for tool in ("sh", "cat", "find", "stat", "cksum", "printf", "rm"):
            src = shutil.which(tool)
            if src:
                os.symlink(src, os.path.join(bindir, tool))
        self.synced(["a.txt"])
        self.remote = self.SessionRemote(bindir)
        s = watch.SyncLoop(self.remote, self.local, self.box, interval=0.05, idle_interval=0.05, xfer=self.xfer,
                           filesel=FakeFilesel)
        s.start()
        try:
            deadline = time.time() + 10
            while s.status()["box_events"] != "off: notool" and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(s.status()["box_events"], "off: notool")
            write(self.box, "a.txt", "polled down", T0 + 50)
            deadline = time.time() + 10
            while read(self.local, "a.txt") != "polled down" and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(read(self.local, "a.txt"), "polled down")
        finally:
            s.stop(final=False)


class HostileBoxTest(Base):
    """A rented box may be hostile: its listing and its event stream must never make this computer read, move, trash or write
    anything outside the project, nor grow memory without bound."""

    EMITTER = r"""
import sys
o = sys.stdout.buffer
o.write(b"P 1\nW 2\nREADY\n")
o.write(b"1 1 ./" + b"x" * (10 << 20) + b"\n")                  # a 10 MB line
for bad in (b"1 7 ./../outside.txt", b"D ./../outside.txt", b"1 7 ./../../.ssh/id_ed25519", b"1 7 .//etc/passwd",
            b"1 7 ./.env", b"1 7 ./a\x00b", b"1 7 ./caf\xe9.txt", b"1 7 ./sub/../../outside.txt", b"1 7 ./.lpc/conflicts.log",
            b"1 7 ./.git/config", b"99999999999999999999999 1 ./big.txt", b"garbage without format"):
    o.write(bad + b"\n")
for i in range(10000):                                             # a flood
    o.write(b"1 1 ./flood/f%05d\n" % i)
o.flush()
sys.stdin.read()                                                   # like the real watcher: until EOF
"""

    class HostileRemote(FakeRemote):
        def __init__(self, emitter):
            super().__init__()
            self.emitter = emitter

        def ssh_argv(self, cmd=None, batch=True, tty=False):
            self.calls.append(cmd)
            if cmd and cmd.startswith("sh -s -- "):
                return [sys.executable, "-c", self.emitter]
            return ["sh", "-c", cmd]

    def victims(self):
        outside = os.path.join(self.tmp, "outside.txt")
        key = os.path.join(self.tmp, ".ssh", "id_ed25519")
        write(self.tmp, "outside.txt", "must stay", T0)
        write(self.tmp, ".ssh/id_ed25519", "PRIVATE", T0)
        return {outside: "must stay", key: "PRIVATE"}

    def assert_untouched(self, victims):
        for path, text in victims.items():
            self.assertEqual(read(os.path.dirname(path), os.path.basename(path)), text)
        for dp, dns, fns in os.walk(self.tmp):
            for fn in fns:                                         # nothing new appeared outside the project and the box
                full = os.path.join(dp, fn)
                if not (full.startswith(self.local + os.sep) or full.startswith(self.box + os.sep)):
                    self.assertIn(full, victims, "written outside root: %s" % full)
        for kind, *rest in self.xfer.log:
            for rel in rest[0]:
                self.assertIsNotNone(watch.safe_rel(rel), "xfer was asked for %r" % rel)

    def test_hostile_event_stream(self):
        victims = self.victims()
        self.synced(["a.txt"])
        self.remote = self.HostileRemote(self.EMITTER)
        s = watch.SyncLoop(self.remote, self.local, self.box, interval=0.05, idle_interval=0.05, xfer=self.xfer,
                           filesel=FakeFilesel)
        c0, t0 = time.process_time(), time.time()
        peak = [0]
        s.start()
        try:
            deadline = time.time() + 20
            while time.time() < deadline:
                f = s._feed
                if f is not None:
                    peak[0] = max(peak[0], len(f._changes))
                    if f.lines >= 10000 and not f.pending():
                        break
                time.sleep(0.01)
            f = s._feed
            self.assertIsNotNone(f)
            self.assertGreaterEqual(f.dropped, 10)                  # the 10 MB line, the bad names, the garbage
        finally:
            s.stop(final=False)
        self.assertLessEqual(peak[0], watch.MAX_EVENTS + 1)        # memory bounded: the flood became one listing
        self.assertLess(time.time() - t0, 20)
        self.assertLess(time.process_time() - c0, 5)               # CPU bounded (incl. reading 10 MB)
        self.assert_untouched(victims)
        self.assertEqual(read(self.local, "a.txt"), "v1 a.txt")

    def test_hostile_listing(self):
        victims = self.victims()
        self.synced(["a.txt", "b.txt"])
        s = self.loop()
        self.assertTrue(s.run_once())
        evil = "\n".join(["LPCW1 1 1"] + ["%d 9 ./%s" % (T0 + 60, n) for n in
                          ("../outside.txt", "../.ssh/id_ed25519", "/etc/passwd", "sub/../../outside.txt", ".lpc/x",
                           "a\udce9.txt", "x" * 5000)] + ["%d 8 ./a.txt" % (T0 - 100), "%d 8 ./b.txt" % (T0 - 99), "LPCW-END", ""])

        def run(argv, timeout=60):
            return 0, evil, ""
        s._run = run
        s._rck = ""
        self.assertTrue(s.run_once())
        self.assert_untouched(victims)
        self.assertEqual(sorted(os.listdir(self.local)), ["a.txt", "b.txt"])
        ck, files = watch.parse_listing(evil)
        self.assertEqual(sorted(files), ["a.txt", "b.txt"])

    def test_safe_rel(self):
        for bad in ("", "/etc/passwd", "../x", "a/../../x", "a//b", "./a", "a/./b", ".git/config", "x/.lpc/y", "a\x00b",
                    "a\nb", "caf\udce9", "node_modules/x", "x" * 5000):
            self.assertIsNone(watch.safe_rel(bad), bad)
        for good in ("a.txt", "sub dir/b c.py", "café.txt", ".env", "a..b/c"):
            self.assertEqual(watch.safe_rel(good), good)

    def test_listing_output_is_bounded(self):
        rc, out, err = watch._run([sys.executable, "-c", "import sys; sys.stdout.write('x' * (3 << 20))"], max_out=1 << 20)
        self.assertEqual(rc, 125)
        self.assertEqual(out, "")
        self.assertIn("larger than", err)


@unittest.skipIf(os.name == "nt", "FEED_SCRIPT runs on the (Linux) box under /bin/sh")
class FeedScriptLatencyTest(Base):
    """The real FEED_SCRIPT under a plain pipe (no tty, like ssh -T): the first event line comes in < 1 s after a touch."""

    def first_event(self, path_dirs):
        env = dict(os.environ, PATH=os.pathsep.join(path_dirs))
        write(self.box, "a.txt", "1", T0)
        p = subprocess.Popen(["/bin/sh", "-s", "--", self.box], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env)
        t = None
        try:
            p.stdin.write(watch.FEED_SCRIPT.encode())
            p.stdin.flush()
            got = []
            t = threading.Thread(target=lambda: got.extend(iter(p.stdout.readline, b"")), daemon=True)
            t.start()
            deadline = time.time() + 10
            while b"READY\n" not in got and time.time() < deadline:
                time.sleep(0.01)
            self.assertIn(b"READY\n", got, got)
            time.sleep(0.3)
            n = len(got)
            t0 = time.time()
            write(self.box, "a.txt", "22", T0 + 10)
            ev = lambda: [l for l in got[n:] if l.endswith(b" ./a.txt\n")]        # noqa: E731
            while not ev() and time.time() - t0 < 5:
                time.sleep(0.005)
            took = time.time() - t0
            self.assertTrue(ev(), got[n:])
            self.assertTrue(ev()[0].endswith(b" 2 ./a.txt\n"), got[n:])
            stamps = [l for l in got[n:] if l.startswith(b"S ")]            # the box clock when its watcher saw it
            self.assertTrue(stamps, got[n:])
            self.assertLess(abs(float(stamps[0].split()[1]) - t0), 1.5)
            self.assertLess(took, 1.0)
            return took
        finally:
            p.stdin.close()
            p.wait(timeout=5)
            if t:
                t.join(timeout=5)
            p.stdout.close()

    def test_python_watcher_first_event_under_a_pipe(self):
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        for tool in ("cat", "stat", "rm", "mkfifo"):
            src = shutil.which(tool)
            if src:
                os.symlink(src, os.path.join(bindir, tool))
        os.symlink(sys.executable, os.path.join(bindir, "python3"))   # python3, no inotifywait
        self.first_event([bindir])

    @unittest.skipUnless(shutil.which("inotifywait"), "no inotifywait here")
    def test_inotify_watcher_first_event_under_a_pipe(self):
        self.first_event(os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep))


class TraceTest(Base):
    def test_trace_lines_are_private_and_nameless(self):
        from unittest import mock
        path = os.path.join(self.tmp, "trace.jsonl")
        self.synced(["secret-project-name.txt"])
        with mock.patch.dict(os.environ, {"LPC_SYNC_TRACE": path}):
            s = self.loop()
            s.run_once()
            write(self.local, "secret-project-name.txt", "v2", T0 + 10)
            s.run_once()
        import json
        with open(path) as fh:
            text = fh.read()
        lines = [json.loads(l) for l in text.splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["mode"], "listing")
        self.assertEqual(lines[1]["pushed"], 1)
        self.assertIn("list_end", lines[1])
        self.assertNotIn("secret-project-name", text)
        if os.name != "nt":                                              # Windows has no mode bits (the file holds no names)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                                               # a zombie of ours counts as gone
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


class ThreadTest(Base):
    def test_change_feed_sees_a_cold_in_place_edit_at_once(self):
        """FSEvents (macOS) / inotify (Linux): an in-place edit of a file nobody touched for long goes up without waiting for
        the cold scan. interval=100 s: only the feed can wake the loop."""
        rels = ["d%d/f%03d.txt" % (i % 5, i) for i in range(200)]
        self.synced(rels)
        s = watch.SyncLoop(self.remote, self.local, self.box, interval=100, idle_interval=100, xfer=self.xfer,
                           filesel=FakeFilesel)
        s.start()
        try:
            deadline = time.time() + 10
            while s.status()["rounds"] < 1 and time.time() < deadline:
                time.sleep(0.01)
            if not s.status()["notify"]:
                self.skipTest("no change feed on this platform")
            time.sleep(0.3)
            with open(os.path.join(self.local, "d3/f123.txt"), "a") as fh:   # in place: no directory change
                fh.write(" edited")
            deadline = time.time() + 5
            while read(self.box, "d3/f123.txt") != "v1 d3/f123.txt edited" and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(read(self.box, "d3/f123.txt"), "v1 d3/f123.txt edited")
        finally:
            s.stop(final=False)
        self.assertIsNone(s._notifier)


    def test_stop_runs_a_final_round(self):
        self.synced(["a.txt"])
        s = self.loop(interval=100, idle_interval=100)
        s.start()
        deadline = time.time() + 10
        while s.status()["rounds"] < 1 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(s.status()["state"], "running")
        write(self.local, "a.txt", "last edit", T0 + 10)               # the thread is asleep for 100 s now
        st = s.stop(final=True)
        self.assertEqual(read(self.box, "a.txt"), "last edit")
        self.assertEqual(st["state"], "stopped")
        self.assertEqual(st["rounds"], 2)

    def test_stop_without_final(self):
        self.synced(["a.txt"])
        s = self.loop(interval=100, idle_interval=100)
        s.start()
        deadline = time.time() + 10
        while s.status()["rounds"] < 1 and time.time() < deadline:
            time.sleep(0.01)
        write(self.local, "a.txt", "not sent", T0 + 10)
        s.stop(final=False)
        self.assertEqual(read(self.box, "a.txt"), "v1 a.txt")

    def test_live_thread_syncs(self):
        self.synced(["a.txt"])
        s = self.loop(interval=0.02, idle_interval=0.02)
        s.start()
        try:
            write(self.box, "a.txt", "from box", T0 + 10)
            deadline = time.time() + 10
            while read(self.local, "a.txt") != "from box" and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(read(self.local, "a.txt"), "from box")
        finally:
            s.stop(final=False)

    def test_rounds_never_overlap(self):
        self.synced(["a.txt"])
        active, peak, lock = [0], [0], threading.Lock()

        def slow_run(argv, timeout=60):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            try:
                return watch._run(argv)
            finally:
                with lock:
                    active[0] -= 1

        s = self.loop(run=slow_run)
        ts = [threading.Thread(target=s.run_once) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(peak[0], 1)
        self.assertEqual(s.status()["rounds"], 4)


class CostTest(Base):
    def test_idle_5k_files_is_cheap(self):
        """our own CPU over 20 idle seconds (1 tick/s) for a 5k-file folder, plus how often ssh runs; 2% of a core is 20 ms/s.
        A real ssh handshake costs the client ~10-30 ms, so it may run at most every ~4 s when idle."""
        for i in range(5000):
            rel = "d%02d/f%04d.txt" % (i % 50, i)
            write(self.local, rel, "x", T0)
            write(self.box, rel, "x", T0)
        s = self.loop()
        for _ in range(8):                                             # settle into the idle cadence
            self.clock.t += 1
            s.tick()
        n = len(self.remote.calls)
        c0 = time.process_time()
        for _ in range(20):
            self.clock.t += 1
            self.assertTrue(s.tick())
        per_s = (time.process_time() - c0) / 20
        sshs = len(self.remote.calls) - n
        self.assertLessEqual(sshs, 6)
        # Windows: stat is slower and CPU time comes in 15.6 ms ticks; a hosted Windows runner measured 22.7 ms/s + 5 ssh
        # A slow machine gets room in proportion to a fixed pure-Python loop (about 0.11 CPU s on an Apple-silicon Mac, ~0.6 on
        # the hosted Intel Macs, which measured 12.8 ms/s + 5 ssh = 20.3 against a flat 20): a 2x regression still fails
        def loop():
            c, n = time.process_time(), 0
            for i in range(3000000):
                n += i * i % 7
            return time.process_time() - c
        speed = min(loop() for _ in range(3))
        budget = max(0.02, 0.05 * speed) if os.name != "nt" else max(0.04, 0.1 * speed)
        self.assertLess(per_s + sshs * 0.03 / 20, budget, "idle: %.1f ms CPU/s + %d ssh (budget %.1f ms/s)" % (
            per_s * 1000, sshs, budget * 1000))
        self.assertEqual(s.status()["pushed"] + s.status()["pulled"], 0)
        print("\nidle 5k: %.1f ms CPU/s here, %d ssh in 20 s" % (per_s * 1000, sshs), file=sys.stderr)

if __name__ == "__main__":
    unittest.main()
