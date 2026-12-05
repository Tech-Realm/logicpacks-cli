"""sqlite state for the local mocks: objects per (namespace, kind, id), events, a request log (no bodies, no keys)."""
import json
import os
import secrets
import sqlite3
import threading
import time

SCHEMA = """
create table if not exists objects(ns text, kind text, id text, data text, seq integer, created int, primary key(ns, kind, id));
create table if not exists events(seq integer primary key autoincrement, ns text, id text, type text, data text, created int,
  delivered text);
create table if not exists log(seq integer primary key autoincrement, ts int, method text, ns text, path text, status int, ms int);
create table if not exists meta(k text primary key, v text);
"""


def new_id(prefix, n=14):
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return prefix + "".join(secrets.choice(alphabet) for _ in range(n))


class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self._seq = int(self.db.execute("select coalesce(max(seq), 0) from objects").fetchone()[0])

    def _q(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    # ---------------- objects
    def put(self, ns, kind, obj):
        with self.lock:
            row = self.db.execute("select seq, created from objects where ns=? and kind=? and id=?", (ns, kind, obj["id"])).fetchone()
            if row:
                seq, created = row
            else:
                self._seq += 1
                seq, created = self._seq, int(obj.get("created") or time.time())
            self.db.execute("insert or replace into objects values(?,?,?,?,?,?)", (ns, kind, obj["id"], json.dumps(obj), seq, created))
        return obj

    def get(self, ns, kind, oid):
        r = self._q("select data from objects where ns=? and kind=? and id=?", (ns, kind, oid))
        return json.loads(r[0][0]) if r else None

    def delete(self, ns, kind, oid):
        with self.lock:
            return self.db.execute("delete from objects where ns=? and kind=? and id=?", (ns, kind, oid)).rowcount

    def list(self, ns, kind, where=None, newest_first=True):
        rows = self._q("select data from objects where ns=? and kind=? order by seq %s" % ("desc" if newest_first else "asc"), (ns, kind))
        out = [json.loads(r[0]) for r in rows]
        for k, v in (where or {}).items():
            out = [o for o in out if str(_dig(o, k)) == str(v)]
        return out

    def counts(self):
        out = {}
        for ns, kind, n in self._q("select ns, kind, count(*) from objects group by ns, kind"):
            out.setdefault(ns, {})[kind] = n
        return out

    def dump(self, ns=None):
        out = {}
        rows = self._q("select ns, kind, data from objects %s order by seq" % ("where ns=?" if ns else ""), (ns,) if ns else ())
        for n, kind, data in rows:
            out.setdefault(n, {}).setdefault(kind, []).append(json.loads(data))
        return out

    # ---------------- events + log
    def add_event(self, ns, etype, obj):
        eid = new_id("evt_", 20)
        ev = {"id": eid, "object": "event", "type": etype, "created": int(time.time()), "livemode": False,
              "data": {"object": obj}, "api_version": "2024-06-20", "pending_webhooks": 0}
        with self.lock:
            self.db.execute("insert into events(ns, id, type, data, created, delivered) values(?,?,?,?,?,?)",
                            (ns, eid, etype, json.dumps(ev), ev["created"], "[]"))
        return ev

    def events(self, ns=None, limit=100):
        rows = self._q("select data, delivered from events %s order by seq desc limit ?" % ("where ns=?" if ns else ""),
                       ((ns, limit) if ns else (limit,)))
        out = []
        for d, dl in rows:
            e = json.loads(d)
            e["_deliveries"] = json.loads(dl or "[]")
            out.append(e)
        return out

    def event(self, eid):
        r = self._q("select data from events where id=?", (eid,))
        return json.loads(r[0][0]) if r else None

    def mark_delivery(self, eid, rec):
        with self.lock:
            r = self.db.execute("select delivered from events where id=?", (eid,)).fetchone()
            cur = json.loads(r[0] or "[]") if r else []
            cur.append(rec)
            self.db.execute("update events set delivered=? where id=?", (json.dumps(cur), eid))

    def log(self, method, ns, path, status, ms):
        with self.lock:
            self.db.execute("insert into log(ts, method, ns, path, status, ms) values(?,?,?,?,?,?)",
                            (int(time.time()), method, ns, path, status, ms))

    def logs(self, n=50):
        return [{"ts": r[0], "method": r[1], "ns": r[2], "path": r[3], "status": r[4], "ms": r[5]}
                for r in reversed(self._q("select ts, method, ns, path, status, ms from log order by seq desc limit ?", (n,)))]

    def meta_get(self, k, default=None):
        r = self._q("select v from meta where k=?", (k,))
        return json.loads(r[0][0]) if r else default

    def meta_set(self, k, v):
        with self.lock:
            self.db.execute("insert or replace into meta values(?,?)", (k, json.dumps(v)))

    def wipe(self):
        with self.lock:
            for t in ("objects", "events", "log"):
                self.db.execute("delete from %s" % t)
            self._seq = 0


def _dig(o, dotted):
    for p in dotted.split("."):
        if not isinstance(o, dict):
            return None
        o = o.get(p)
    return o
