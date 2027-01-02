"""A small local search index over the notes of every space (ledger) on this computer.

SQLite in <LP_HOME>/cache/notes-index.sqlite (0600, never uploaded). One row per note file; a refresh only stats the folder and
re-reads files whose mtime or size changed, so a search over thousands of notes costs a directory walk plus one query.
Full-text search uses FTS5 (bm25: title 10, category/tags 4, body 1) when this Python's SQLite has it, else a plain scan
of the stored text with the same weights.
"""
import os
import re
import sqlite3
import time

from lp import util

from . import filelock

SKIP_DIRS = {".git", ".ledger", "node_modules", "__pycache__", ".obsidian", ".trash"}
SKIP_TOP = ("comments/", "skills/")
SKIP_FILES = ("INDEX.md", "README.md")
RUN_RE = re.compile(r"-run-[\d-]+\.md$")     # agent run logs (<task>-run-<date>-<time>.md): Runs, not notes
_FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)
_H1 = re.compile(r"(?m)^#\s+(.+)$")
SCHEMA_VERSION = 2


def db_path():
    return util.path("cache", "notes-index.sqlite")


def parse(text):
    """-> (frontmatter dict, body). Same rules as lp.ledger.frontmatter (kept here so the index does not import lp.ledger)."""
    m = _FM.match(text or "")
    fm = {}
    if m:
        for line in m.group(1).splitlines():
            k, sep, v = line.partition(":")
            if sep and re.match(r"^[A-Za-z_][\w-]*$", k.strip()):
                fm[k.strip()] = v.strip().strip('"').strip("'")
        body = text[m.end():]
    else:
        body = text or ""
    if "title" not in fm:
        h = _H1.search(body)
        if h:
            fm["title"] = h.group(1).strip()
    return fm, body


def note_files(root):
    """{relative path: (mtime, size)} of the note files under root (markdown, not comments/skills/INDEX/README)."""
    out = {}
    if not os.path.isdir(root):
        return out
    for d, dirs, fs in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".")]
        for f in fs:
            if f.startswith(".") or not f.lower().endswith(".md"):
                continue
            full = os.path.join(d, f)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if rel.startswith(SKIP_TOP) or rel in SKIP_FILES:
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            out[rel] = (st.st_mtime, st.st_size)
    return out


def _has_fts5(con):
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp._fts_probe USING fts5(x)")
        con.execute("DROP TABLE temp._fts_probe")
        return True
    except sqlite3.Error:
        return False


class Index:
    def __init__(self, path=None, fts=None):
        self.path = path or db_path()
        # Writers (schema setup, refresh, forget) hold <db>.lock: a refresh reads the folder and the rows and then writes, and
        # two lpc processes doing that at once lost rows or hit UNIQUE(space, path). Readers need no lock (SQLite WAL).
        self.lock = filelock.FileLock(self.path + ".lock")
        with self.lock:
            new = not os.path.exists(self.path)
            self.con = sqlite3.connect(self.path, timeout=10)
            try:
                if new and not util.IS_WIN:
                    try:
                        os.chmod(self.path, 0o600)
                    except OSError:
                        pass
                self.con.execute("PRAGMA journal_mode=WAL")
                self.con.execute("PRAGMA synchronous=NORMAL")
                self.fts = _has_fts5(self.con) if fts is None else fts
                self._schema()
            except BaseException:
                self.con.close()
                raise

    def close(self):
        self.con.close()

    def _schema(self):
        c = self.con
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        has_fts = bool(c.execute("SELECT 1 FROM sqlite_master WHERE name='notes_fts'").fetchone())
        has_files = bool(c.execute("SELECT 1 FROM sqlite_master WHERE name='files'").fetchone())
        if has_files and (ver != SCHEMA_VERSION or has_fts != self.fts):
            # an older layout, or built by a Python whose SQLite did (not) have FTS5: start over (it is only a cache)
            try:
                for t in ("files_ai", "files_ad", "files_au"):
                    c.execute("DROP TRIGGER IF EXISTS %s" % t)
                for t in ("notes_fts", "files", "spaces"):
                    c.execute("DROP TABLE IF EXISTS %s" % t)
                c.commit()
            except sqlite3.Error:
                self.con.close()
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.remove(self.path + suffix)
                    except OSError:
                        pass
                self.con = c = sqlite3.connect(self.path, timeout=10)
        c.execute("""CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY, space TEXT NOT NULL, path TEXT NOT NULL, mtime REAL, size INTEGER,
            title TEXT, category TEXT, tags TEXT, author TEXT, runs INTEGER DEFAULT 0, meta TEXT, body TEXT,
            UNIQUE(space, path))""")
        c.execute("CREATE TABLE IF NOT EXISTS spaces (space TEXT PRIMARY KEY, root TEXT, refreshed REAL)")
        if self.fts:
            c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(title, meta, body, content='files', content_rowid='id', "
                      "tokenize='unicode61 remove_diacritics 2')")
            c.execute("CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON files BEGIN "
                      "INSERT INTO notes_fts(rowid, title, meta, body) VALUES (new.id, new.title, new.meta, new.body); END")
            c.execute("CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON files BEGIN "
                      "INSERT INTO notes_fts(notes_fts, rowid, title, meta, body) VALUES ('delete', old.id, old.title, old.meta, old.body); END")
            c.execute("CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE ON files BEGIN "
                      "INSERT INTO notes_fts(notes_fts, rowid, title, meta, body) VALUES ('delete', old.id, old.title, old.meta, old.body); "
                      "INSERT INTO notes_fts(rowid, title, meta, body) VALUES (new.id, new.title, new.meta, new.body); END")
        c.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
        c.commit()

    # ------------------------------------------------------------------------------------------------ refresh
    def refresh(self, space, root):
        """Bring the rows of one space in line with its folder. -> {"added", "changed", "removed"} counts.
        The folder walk, the read of the rows and the writes all happen under the index lock (see __init__)."""
        with self.lock:
            return self._refresh(space, root)

    def _refresh(self, space, root):
        c = self.con
        disk = note_files(root)
        have = {r[0]: (r[1], r[2]) for r in c.execute("SELECT path, mtime, size FROM files WHERE space=?", (space,))}
        added = changed = 0
        gone = [p for p in have if p not in disk]
        with c:
            for p in gone:
                c.execute("DELETE FROM files WHERE space=? AND path=?", (space, p))
            for rel, (mt, sz) in disk.items():
                old = have.get(rel)
                if old and abs((old[0] or 0) - mt) < 1e-6 and old[1] == sz:
                    continue
                try:
                    with open(os.path.join(root, *rel.split("/")), encoding="utf-8", errors="replace") as f:
                        text = f.read()
                except OSError:
                    continue
                fm, body = parse(text)
                runs = 1 if RUN_RE.search(rel) else 0
                title = fm.get("title") or rel[:-3]
                cat = fm.get("category") or ("Runs" if runs else "General")
                tags = fm.get("tags") or ""
                meta = "%s %s %s" % (cat, tags, rel[:-3].replace("/", " ").replace("-", " "))
                row = (mt, sz, title, cat, tags, fm.get("author") or "", runs, meta, body)
                if old:
                    c.execute("UPDATE files SET mtime=?, size=?, title=?, category=?, tags=?, author=?, runs=?, meta=?, body=? "
                              "WHERE space=? AND path=?", row + (space, rel))
                    changed += 1
                else:
                    c.execute("INSERT INTO files (mtime, size, title, category, tags, author, runs, meta, body, space, path) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?)", row + (space, rel))
                    added += 1
            c.execute("INSERT OR REPLACE INTO spaces (space, root, refreshed) VALUES (?,?,?)", (space, root, time.time()))
        return {"added": added, "changed": changed, "removed": len(gone)}

    def forget(self, space):
        with self.lock, self.con:
            self.con.execute("DELETE FROM files WHERE space=?", (space,))
            self.con.execute("DELETE FROM spaces WHERE space=?", (space,))

    def drop_others(self, keep):
        """Rows of spaces no longer on this computer go."""
        keep = set(keep)
        with self.lock:
            for (s,) in self.con.execute("SELECT DISTINCT space FROM files").fetchall():
                if s not in keep:
                    self.forget(s)

    # ------------------------------------------------------------------------------------------------ queries
    def notes(self, space, category=None, runs=False, limit=None):
        q = "SELECT path, title, category, tags, author, mtime FROM files WHERE space=? AND runs=?"
        args = [space, 1 if runs else 0]
        if category:
            q += " AND lower(replace(replace(category,' ','-'),'_','-'))=?"
            args.append(re.sub(r"[\s_-]+", "-", category.strip().lower()))
        q += " ORDER BY mtime DESC"
        if limit:
            q += " LIMIT %d" % int(limit)
        return [{"note": r[0][:-3], "path": r[0], "title": r[1], "category": r[2], "tags": r[3], "author": r[4], "mtime": r[5]}
                for r in self.con.execute(q, args)]

    def categories(self, space):
        """Merged by case/spacing (How-to = How-To = how to); the most used spelling wins."""
        cats = {}
        for cat, n in self.con.execute("SELECT category, count(*) FROM files WHERE space=? AND runs=0 GROUP BY category", (space,)):
            k = re.sub(r"[\s_-]+", "-", (cat or "").strip().lower())
            cats.setdefault(k, {})[cat] = n
        return sorted(({"key": k, "name": max(v.items(), key=lambda x: (x[1], x[0]))[0], "notes": sum(v.values())}
                       for k, v in cats.items()), key=lambda x: -x["notes"])

    def count(self, space, runs=False):
        return self.con.execute("SELECT count(*) FROM files WHERE space=? AND runs=?", (space, 1 if runs else 0)).fetchone()[0]

    def search(self, query, spaces=None, limit=20, category=None, runs=False):
        words = [w for w in re.findall(r"\w+", (query or "").lower()) if len(w) > 1 or w.isdigit()]
        if not words:
            return []
        if self.fts:
            hits = self._fts(words, " AND ", spaces, limit, category, runs)
            if not hits and len(words) > 1:
                hits = self._fts(words, " OR ", spaces, limit, category, runs)
            return hits
        return self._scan(words, spaces, limit, category, runs)

    def _filters(self, spaces, category, runs, alias="f"):
        sql, args = " AND %s.runs=?" % alias, [1 if runs else 0]
        if spaces:
            sql += " AND %s.space IN (%s)" % (alias, ",".join("?" * len(spaces)))
            args += list(spaces)
        if category:
            sql += " AND lower(replace(replace(%s.category,' ','-'),'_','-'))=?" % alias
            args.append(re.sub(r"[\s_-]+", "-", category.strip().lower()))
        return sql, args

    def _fts(self, words, joiner, spaces, limit, category, runs):
        match = joiner.join('"%s"*' % w.replace('"', "") for w in words)
        fsql, fargs = self._filters(spaces, category, runs)
        sql = ("SELECT f.space, f.path, f.title, f.category, f.tags, f.mtime, bm25(notes_fts, 10.0, 4.0, 1.0) AS rank, "
               "snippet(notes_fts, 2, '', '', ' ... ', 28) FROM notes_fts JOIN files f ON f.id = notes_fts.rowid "
               "WHERE notes_fts MATCH ?" + fsql + " ORDER BY rank, f.mtime DESC LIMIT ?")
        try:
            rows = self.con.execute(sql, [match] + fargs + [int(limit)]).fetchall()
        except sqlite3.OperationalError:
            return self._scan(words, spaces, limit, category, runs)
        out = []
        for sp, path, title, cat, tags, mt, rank, snip in rows:
            out.append(_hit(sp, path, title, cat, tags, mt, round(-rank, 6), snip))
        return out

    def _scan(self, words, spaces, limit, category, runs):
        fsql, fargs = self._filters(spaces, category, runs)
        rows = self.con.execute("SELECT f.space, f.path, f.title, f.category, f.tags, f.mtime, f.meta, f.body FROM files f WHERE 1=1"
                                + fsql, fargs).fetchall()
        hits = []
        for sp, path, title, cat, tags, mt, meta, body in rows:
            ht, hm, hb = (title + " " + path).lower(), (meta or "").lower(), (body or "").lower()
            per = [10 * (w in ht) + 4 * (w in hm) + min(hb.count(w), 5) for w in words]
            if not all(per) and not (len(words) > 1 and any(per)):
                continue
            sc = sum(per) * (2 if all(per) else 1)
            i = min([hb.find(w) for w in words if w in hb] or [0])
            snip = re.sub(r"\s+", " ", (body or "")[max(0, i - 60):i + 200]).strip()
            hits.append(_hit(sp, path, title, cat, tags, mt, float(sc), snip))
        hits.sort(key=lambda h: (-h["score"], -(h["mtime"] or 0)))
        return hits[:limit]


def _hit(space, path, title, cat, tags, mt, score, snippet):
    return {"space": space, "note": path[:-3], "ref": "%s:%s" % (space, path[:-3]), "title": title, "category": cat,
            "tags": tags, "file": path, "score": score, "mtime": mt, "snippet": re.sub(r"\s+", " ", snippet or "").strip()}
