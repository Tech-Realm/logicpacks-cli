"""lp.gpurent.link.note: GPU-ACCESS.md + .lpc/gpu.json (M17 note mode). No network, throwaway LP_HOME/HOME."""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
_HOME = tempfile.mkdtemp(prefix="lp-gpulink-note-")
os.environ["LP_HOME"] = os.path.join(_HOME, "lp")

from lp import scan, util                        # noqa: E402
from lp.gpurent import keys                      # noqa: E402
from lp.gpurent.link import note                 # noqa: E402

# a throwaway "key pair" so keys.ensure_key never runs ssh-keygen (these bytes are not a key)
_k = os.path.join(keys.ssh_dir(), "id_ed25519")
for _p, _t in ((_k, "not a key\n"), (_k + ".pub", "ssh-ed25519 AAAAtest logicpacks-gpu\n")):
    with open(_p, "w") as _f:
        _f.write(_t)

FAKE_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"       # looks like a GitHub token to the scanner (not a real one)
FAKE_SK = "sk-ant-" + "api03-" + "x7Yz" * 8


def rec(**kw):
    r = {"id": "gpu-1a2b3c", "image": "lpc-gpu", "lpc": True, "provider": "vast", "gpu": "RTX 4090", "dph": 0.29,
         "state": "running", "created": 1767300000, "ready_at": 1767300090, "billing_start": 1767300060,
         "deadline": 1767303600, "idle_stop_minutes": 20, "conn": {"host": "203.0.113.7", "port": 40122, "user": "root"}}
    r.update(kw)
    return r


def all_strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from all_strings(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from all_strings(x)


class NoteTest(unittest.TestCase):
    def setUp(self):
        # the full suite imports every module first; another module may leave its own LP_HOME behind: pin ours per test
        env = mock.patch.dict(os.environ, {"LP_HOME": os.path.join(_HOME, "lp")})
        env.start()
        self.addCleanup(env.stop)
        self.root = tempfile.mkdtemp(prefix="proj-", dir=_HOME)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def files(self):
        with open(os.path.join(self.root, "GPU-ACCESS.md"), encoding="utf-8") as f:
            md = f.read()
        with open(os.path.join(self.root, ".lpc", "gpu.json"), encoding="utf-8") as f:
            js = json.load(f)
        return md, js

    def test_info_schema(self):
        i = note.info_from(rec(), "note", remote_dir="~/proj")
        self.assertEqual(i["v"], 1)
        self.assertEqual(i["kind"], "lpc-gpu")
        for k in ("id", "state", "mode", "provider", "gpu", "price_per_hour", "started", "deadline", "idle_stop_minutes", "ended",
                  "cost_usd", "host", "port", "user", "ssh", "ssh_key_path", "remote_dir", "sync", "stop", "sync_cmd", "terminal"):
            self.assertIn(k, i)
        self.assertEqual(i["state"], "running")
        self.assertEqual(i["started"], 1767300090)
        self.assertEqual(i["started_utc"], "2026-01-01T20:41:30Z")
        self.assertEqual(i["stop"], "lpc gpu stop gpu-1a2b3c")
        self.assertEqual(i["sync_cmd"]["push"], "lpc gpu sync gpu-1a2b3c --push")
        self.assertTrue(i["ssh"].startswith("ssh "))
        self.assertIn("-p 40122", i["ssh"])
        self.assertIn("root@203.0.113.7", i["ssh"])
        self.assertEqual(i["ssh_key_path"], _k)
        self.assertIn(_k, i["ssh"])
        self.assertIsNone(i["cost_usd"])

    def test_write_both_files_atomic_private(self):
        p = note.write(self.root, note.info_from(rec(), "note", remote_dir="~/proj"))
        self.assertEqual(p, os.path.join(self.root, "GPU-ACCESS.md"))
        md, js = self.files()
        for h in ("# GPU access", "## Connect", "## Files", "## Stop", "## For agents", "```sh", "lpc gpu stop gpu-1a2b3c",
                  ".lpc/gpu.json", "~/proj", "RTX 4090", "$0.29", "after 20 min idle", "**Running**"):
            self.assertIn(h, md)
        self.assertEqual(js["id"], "gpu-1a2b3c")
        self.assertNotIn("root", js)
        note.write(self.root, note.info_from(rec(), "note"))
        self.assertEqual(self.files()[1]["remote_dir"], "~/" + os.path.basename(self.root))
        left = [n for n in os.listdir(self.root) + os.listdir(os.path.join(self.root, ".lpc")) if n.endswith(".tmp")]
        self.assertEqual(left, [])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.root, ".lpc", "gpu.json")).st_mode), 0o600)

    def test_atomic_failure_keeps_old(self):
        note.write(self.root, note.info_from(rec(), "note"))
        before = self.files()
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                note.write(self.root, note.info_from(rec(gpu="H100"), "note"))
        self.assertEqual(self.files(), before)
        left = [n for n in os.listdir(self.root) + os.listdir(os.path.join(self.root, ".lpc")) if n.endswith(".tmp")]
        self.assertEqual(left, [])

    def test_read(self):
        self.assertIsNone(note.read(self.root))
        note.write(self.root, note.info_from(rec(), "sync", remote_dir="~/proj", sync={"state": "watching", "pushed": 3}))
        r = note.read(self.root)
        self.assertEqual(r["id"], "gpu-1a2b3c")
        self.assertEqual(r["mode"], "sync")
        self.assertEqual(r["sync"], {"state": "watching", "pushed": 3})
        self.assertEqual(r["root"], os.path.abspath(self.root))
        sub = os.path.join(self.root, "src", "deep")
        os.makedirs(sub)
        self.assertIsNone(note.read(sub))
        self.assertEqual(note.read(sub, walk_up=True)["id"], "gpu-1a2b3c")

    def test_read_broken_or_foreign(self):
        os.makedirs(os.path.join(self.root, ".lpc"))
        p = os.path.join(self.root, ".lpc", "gpu.json")
        for body in ("{not json", "[]", json.dumps({"kind": "other", "id": "x"})):
            with open(p, "w") as f:
                f.write(body)
            self.assertIsNone(note.read(self.root))

    def test_mark_stopped_keeps_and_updates(self):
        note.write(self.root, note.info_from(rec(), "note", remote_dir="~/proj"))
        p = note.mark_stopped(self.root, 0.1234567, ended=1767301890)
        self.assertEqual(p, os.path.join(self.root, "GPU-ACCESS.md"))
        md, js = self.files()
        self.assertEqual(js["state"], "stopped")
        self.assertEqual(js["cost_usd"], 0.1235)
        self.assertEqual(js["ended"], 1767301890)
        self.assertIsNone(js["ssh"])
        self.assertEqual(js["id"], "gpu-1a2b3c")
        self.assertEqual(js["v"], 1)
        self.assertIn("**Stopped**", md)
        self.assertIn("$0.12", md)
        self.assertNotIn("```sh\nssh ", md)
        self.assertIsNone(note.mark_stopped(tempfile.mkdtemp(dir=_HOME), 1.0))

    def test_info_from_destroyed_rec(self):
        i = note.info_from(rec(state="destroyed", ended=1767303690), "note")
        self.assertEqual(i["state"], "stopped")
        self.assertIsNone(i["ssh"])
        self.assertAlmostEqual(i["cost_usd"], round((1767303690 - 1767300060) / 3600 * 0.29, 4))

    def test_lpcignore_only_if_present(self):
        note.write(self.root, note.info_from(rec(), "note"))
        self.assertFalse(os.path.exists(os.path.join(self.root, ".lpcignore")))
        ig = os.path.join(self.root, ".lpcignore")
        with open(ig, "w") as f:
            f.write("data/\n.lpc\n")
        note.write(self.root, note.info_from(rec(), "note"))
        note.write(self.root, note.info_from(rec(), "note"))          # twice: no duplicates
        with open(ig) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines.count("GPU-ACCESS.md"), 1)
        self.assertNotIn(".lpc/", lines)                               # ".lpc" was already there
        self.assertEqual(lines[:2], ["data/", ".lpc"])
        self.assertEqual(note.SYNC_IGNORES, ("GPU-ACCESS.md", ".lpc/"))

    def test_no_secret_ever(self):
        """A rec whose conn (and other fields) carry secret-looking values: all of them are dropped, nothing flags."""
        bad = rec(gpu="RTX " + FAKE_GH, provider="vast token=" + FAKE_SK, label=FAKE_GH, api_key=FAKE_SK,
                  conn={"host": "203.0.113.7", "port": 22, "user": "root", "password": FAKE_SK, "token": FAKE_GH,
                        "jupyter_url": "https://203.0.113.7:8080/?token=" + FAKE_GH, "ssh_key": "-----BEGIN " "OPENSSH PRIVATE KEY-----"})  # lp-scan: allow
        i = note.info_from(bad, "note", remote_dir="~/" + FAKE_GH, sync={"state": "ok", "err": "auth " + FAKE_SK, FAKE_GH: 1})
        note.write(self.root, i)
        md, js = self.files()
        for s in list(all_strings(i)) + list(all_strings(js)) + [md, json.dumps(js)]:
            self.assertFalse(scan.contains_secret(s), "scanner flags: %r" % (scan.find_secrets(s),))
        for t in (FAKE_GH, FAKE_SK, "PRIVATE KEY", "password", "jupyter"):
            self.assertNotIn(t, md)
            self.assertNotIn(t, json.dumps(js))
        self.assertIsNone(js["gpu"])
        self.assertIsNone(js["provider"])
        self.assertEqual(js["remote_dir"], "~/" + os.path.basename(self.root))   # dropped, so the ~/<folder> default
        self.assertEqual(js["sync"], {"state": "ok"})
        self.assertEqual(js["host"], "203.0.113.7")                   # the usable parts stay
        self.assertTrue(js["ssh"].endswith("root@203.0.113.7"))

    def test_secret_in_host_or_user_drops_connection(self):
        for conn in ({"host": FAKE_GH, "user": "root"}, {"host": "u:" + FAKE_SK + "@h.example", "user": "root"},
                     {"host": "h.example; curl x", "user": "root"}, {"host": "h.example", "user": FAKE_GH}):
            i = note.info_from(rec(conn=conn), "note")
            for s in all_strings(i):
                self.assertFalse(scan.contains_secret(s))
            self.assertNotIn(FAKE_GH, json.dumps(i))
            self.assertNotIn(FAKE_SK, json.dumps(i))
            self.assertNotIn("curl", json.dumps(i))

    def test_read_scrubs_a_tampered_file(self):
        note.write(self.root, note.info_from(rec(), "note"))
        p = os.path.join(self.root, ".lpc", "gpu.json")
        with open(p) as f:
            js = json.load(f)
        js["remote_dir"] = "~/x token=" + FAKE_SK
        with open(p, "w") as f:
            json.dump(js, f)
        self.assertIsNone(note.read(self.root)["remote_dir"])

    def test_markdown_table_safe(self):
        i = note.info_from(rec(gpu="A|B\nC"), "note")
        self.assertIsNone(i["gpu"])                                    # newline: dropped
        md = note.render(note.info_from(rec(gpu="A|B"), "note"))
        self.assertIn("A\\|B", md)

    # ---- git: .git/info/exclude, never .gitignore
    def _git(self):
        os.makedirs(os.path.join(self.root, ".git", "objects"))
        with open(os.path.join(self.root, ".git", "HEAD"), "w") as f:
            f.write("ref: refs/heads/main\n")
        return os.path.join(self.root, ".git", "info", "exclude")

    def test_git_exclude(self):
        ex = self._git()
        note.write(self.root, note.info_from(rec(), "note"))
        note.write(self.root, note.info_from(rec(), "note"))          # twice: no duplicates
        with open(ex) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines.count("GPU-ACCESS.md"), 1)
        self.assertEqual(lines.count(".lpc/"), 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".gitignore")))

    def test_git_exclude_keeps_existing_and_mode(self):
        ex = self._git()
        os.makedirs(os.path.dirname(ex))
        with open(ex, "w") as f:
            f.write("# git ls-files --others --exclude-from=.git/info/exclude\n*.log")
        os.chmod(ex, 0o664)
        with open(os.path.join(self.root, ".gitignore"), "w") as f:
            f.write("build/\n")
        note.write(self.root, note.info_from(rec(), "note"))
        with open(ex) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[:2], ["# git ls-files --others --exclude-from=.git/info/exclude", "*.log"])
        self.assertIn("GPU-ACCESS.md", lines)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(ex).st_mode), 0o664)
        with open(os.path.join(self.root, ".gitignore")) as f:
            self.assertEqual(f.read(), "build/\n")

    def test_git_worktree_file(self):
        main = tempfile.mkdtemp(prefix="main-", dir=_HOME)
        os.makedirs(os.path.join(main, ".git", "objects"))
        with open(os.path.join(main, ".git", "HEAD"), "w") as f:
            f.write("ref: refs/heads/main\n")
        wt = os.path.join(main, ".git", "worktrees", "w1")
        os.makedirs(wt)
        with open(os.path.join(wt, "HEAD"), "w") as f:
            f.write("ref: refs/heads/w1\n")
        with open(os.path.join(wt, "commondir"), "w") as f:
            f.write("../..\n")
        with open(os.path.join(self.root, ".git"), "w") as f:
            f.write("gitdir: %s\n" % wt)
        note.write(self.root, note.info_from(rec(), "note"))
        with open(os.path.join(main, ".git", "info", "exclude")) as f:
            self.assertIn("GPU-ACCESS.md", f.read().splitlines())
        self.assertFalse(os.path.exists(os.path.join(wt, "info")))

    def test_git_file_pointing_at_junk_is_skipped(self):
        junk = tempfile.mkdtemp(prefix="junk-", dir=_HOME)
        with open(os.path.join(self.root, ".git"), "w") as f:
            f.write("gitdir: %s\n" % junk)
        note.write(self.root, note.info_from(rec(), "note"))
        self.assertEqual(os.listdir(junk), [])

    def test_no_git_is_noop(self):
        note.write(self.root, note.info_from(rec(), "note"))
        self.assertEqual(sorted(os.listdir(self.root)), [".lpc", "GPU-ACCESS.md"])

    # ---- symlink guard
    def test_lpc_symlink_refused(self):
        if not hasattr(os, "symlink"):
            self.skipTest("no symlinks")
        outside = tempfile.mkdtemp(prefix="outside-", dir=_HOME)
        os.symlink(outside, os.path.join(self.root, ".lpc"))
        with self.assertRaises(util.LpError):
            note.write(self.root, note.info_from(rec(), "note"))
        self.assertEqual(os.listdir(outside), [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "GPU-ACCESS.md")))
        self.assertIsNone(note.read(self.root))
        with open(os.path.join(outside, "gpu.json"), "w") as f:   # a planted rental behind the link is not this folder's
            json.dump({"kind": "lpc-gpu", "id": "gpu-evil", "v": 1}, f)
        self.assertIsNone(note.read(self.root))
        self.assertIsNone(note.mark_stopped(self.root, 1.0))

    def test_note_or_state_symlink_refused(self):
        if not hasattr(os, "symlink"):
            self.skipTest("no symlinks")
        outside = tempfile.mkdtemp(prefix="outside-", dir=_HOME)
        target = os.path.join(outside, "victim")
        with open(target, "w") as f:
            f.write("keep\n")
        os.symlink(target, os.path.join(self.root, "GPU-ACCESS.md"))
        with self.assertRaises(util.LpError):
            note.write(self.root, note.info_from(rec(), "note"))
        os.remove(os.path.join(self.root, "GPU-ACCESS.md"))
        os.makedirs(os.path.join(self.root, ".lpc"))
        os.symlink(target, os.path.join(self.root, ".lpc", "gpu.json"))
        with self.assertRaises(util.LpError):
            note.write(self.root, note.info_from(rec(), "note"))
        with open(target) as f:
            self.assertEqual(f.read(), "keep\n")
        self.assertEqual(sorted(os.listdir(outside)), ["victim"])

    def test_ignore_file_symlinks_left_alone(self):
        if not hasattr(os, "symlink"):
            self.skipTest("no symlinks")
        outside = tempfile.mkdtemp(prefix="outside-", dir=_HOME)
        t1, t2 = os.path.join(outside, "a"), os.path.join(outside, "b")
        for t in (t1, t2):
            with open(t, "w") as f:
                f.write("x\n")
        os.symlink(t1, os.path.join(self.root, ".lpcignore"))
        ex = self._git()
        os.makedirs(os.path.dirname(ex))
        os.symlink(t2, ex)
        note.write(self.root, note.info_from(rec(), "note"))            # the note itself is fine: written
        for t in (t1, t2):
            with open(t) as f:
                self.assertEqual(f.read(), "x\n")
        self.assertTrue(os.path.exists(os.path.join(self.root, "GPU-ACCESS.md")))

    def test_windows_quoting(self):
        with mock.patch.object(note.os, "name", "nt"):
            line, _ = note._ssh("gpu-1a2b3c", "203.0.113.7", 22, "root")
        self.assertTrue(line.startswith("ssh "))
        self.assertNotIn("'", line)

    def test_bad_id(self):
        with self.assertRaises(ValueError):
            note.info_from(rec(id="../../etc"), "note")


if __name__ == "__main__":
    unittest.main()
