"""Concurrent `lpc spaces new` / `lpc note new` through the real CLI (python -m lp.lpc.main) against one LP_HOME:
8 processes at a time x 50 rounds each. Nothing may be lost: every space lands in config.json, every note file exists, and the
notes index (SQLite) matches the folder exactly without a fresh refresh. Before lp/lpc/filelock.py guarded the spaces config
read-modify-write and the index refresh, spaces went missing from config.json and `note new` crashed on the index
(UNIQUE constraint / rows of a fresh note deleted by a concurrent refresh)."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

WORKERS = int(os.environ.get("LPC_RACE_WORKERS") or 8)
ROUNDS = int(os.environ.get("LPC_RACE_ROUNDS") or 50)
DEAD = "http://127.0.0.1:9"


def env_for(home):
    e = dict(os.environ, LP_HOME=home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1", PYTHONPATH=ROOT,
             LPC_API_TIMEOUT="2", LP_NO_REBUILD="1")
    for k in ("LPC_OFFLINE", "LP_AGENT", "LPC_HUB_URL", "LPC_SPACES_TOKEN", "LPC_JSON", "HTTP_PROXY", "http_proxy",
              "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        e.pop(k, None)
    return e


def lpc(env, *args):
    return subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), env=env, capture_output=True, text=True,
                          encoding="utf-8", timeout=180, cwd=ROOT)


class SpacesRace(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lpc-race-")
        self.home = os.path.join(self.base, "home")
        self.env = env_for(self.home)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_concurrent_spaces_new_and_note_new_lose_nothing(self):
        r = lpc(self.env, "spaces", "new", "shared", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        failures, lock = [], threading.Lock()

        def worker(w):
            for i in range(ROUNDS):
                for args in (("spaces", "new", "w%d-%d" % (w, i), "--json"),
                             ("note", "new", "worker %d note %d" % (w, i), "--space", "shared", "--body",
                              "body of w%d n%d" % (w, i), "--json")):
                    p = lpc(self.env, *args)
                    ok = p.returncode == 0
                    if ok:
                        try:
                            ok = json.loads(p.stdout).get("ok") is True
                        except ValueError:
                            ok = False
                    if not ok:
                        with lock:
                            failures.append((args[:3], p.returncode, (p.stdout + p.stderr)[-400:]))

        ts = [threading.Thread(target=worker, args=(w,)) for w in range(WORKERS)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        want_spaces = {"local/w%d-%d" % (w, i) for w in range(WORKERS) for i in range(ROUNDS)} | {"local/shared"}
        with open(os.path.join(self.home, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        have = set(cfg.get("ledgers") or {})
        self.assertEqual(sorted(want_spaces - have)[:10], [], "%d spaces lost from config.json" % len(want_spaces - have))
        self.assertEqual(failures[:3], [], "%d of %d commands failed" % (len(failures), 2 * WORKERS * ROUNDS))
        for sid in want_spaces:
            self.assertTrue(cfg["ledgers"][sid].get("local"), sid)
            self.assertTrue(os.path.isdir(os.path.join(self.home, "ledgers", *sid.split("/"))), sid)

        from lp.lpc import notes_index
        root = os.path.join(self.home, "ledgers", "local", "shared")
        disk = notes_index.note_files(root)
        want_notes = {"worker-%d-note-%d.md" % (w, i) for w in range(WORKERS) for i in range(ROUNDS)}
        self.assertEqual(set(disk), want_notes, "note files lost or duplicated")

        # the index as the last writer left it (no refresh here): one row per file, mtime/size current, no strays
        con = sqlite3.connect(os.path.join(self.home, "cache", "notes-index.sqlite"))
        try:
            rows = {p: (mt, sz) for p, mt, sz in con.execute("SELECT path, mtime, size FROM files WHERE space='local/shared'")}
            dupes = con.execute("SELECT count(*) - count(DISTINCT space || '/' || path) FROM files").fetchone()[0]
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='notes_fts'").fetchone():
                con.execute("INSERT INTO notes_fts(notes_fts) VALUES('integrity-check')")    # raises if FTS is out of step
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(integrity, "ok")
        self.assertEqual(dupes, 0)
        self.assertEqual(sorted(set(disk) ^ set(rows))[:10], [], "index out of step with the folder")
        stale = [p for p in disk if abs(rows[p][0] - disk[p][0]) > 1e-6 or rows[p][1] != disk[p][1]]
        self.assertEqual(stale[:10], [])

        # and the CLI agrees
        ls = json.loads(lpc(self.env, "spaces", "ls", "--json").stdout)
        ids = {s["id"]: s for s in ls["spaces"]}
        self.assertTrue(want_spaces <= set(ids))
        self.assertEqual(ids["local/shared"]["notes"], len(want_notes))
        hit = json.loads(lpc(self.env, "note", "search", "w%d n%d" % (WORKERS - 1, ROUNDS - 1), "--space", "shared", "--json").stdout)
        self.assertEqual(hit["results"][0]["note"], "worker-%d-note-%d" % (WORKERS - 1, ROUNDS - 1))


if __name__ == "__main__":
    unittest.main()
