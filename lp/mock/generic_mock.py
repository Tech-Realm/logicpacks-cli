"""Generic stateful REST mock from `.logicpacks/mocks.yaml` (or an OpenAPI JSON file): collection/item CRUD with ids,
equality filters and limit/offset pagination.

mocks.yaml:
  hosts: [api.myshop.example]          # requests to these hosts (through keyd) land here; also /generic/<path> on the mock
  openapi: openapi.json                # optional: resources from paths like /things and /things/{id}
  resources:
    - name: orders
      path: /api/orders
      id: id                           # id field (default id)
      seed: demo/orders.json           # list, or an object whose first list value is used
"""
import json
import os
import re

from .. import util, yamlish
from .store import new_id

NS = "generic"


class GenericMock:
    ns = NS

    def __init__(self, server):
        self.s = server
        self.st = server.store
        self.resources = []
        self.hosts = ()
        self.load(server.root)

    def load(self, root):
        cfg = {}
        p = os.path.join(root, ".logicpacks", "mocks.yaml")
        if os.path.isfile(p):
            try:
                cfg = yamlish.load_file(p) or {}
            except Exception:
                cfg = {}
        self.hosts = tuple(str(h).lower() for h in cfg.get("hosts") or [])
        res = [r for r in cfg.get("resources") or [] if isinstance(r, dict) and r.get("path")]
        if cfg.get("openapi"):
            spec = util.load_json(os.path.join(root, str(cfg["openapi"])), {}) or {}
            paths = list((spec.get("paths") or {}).keys())
            for pth in paths:
                if "{" in pth:
                    continue
                if any(re.match(re.escape(pth.rstrip("/")) + r"/\{[^}]+\}$", q) for q in paths):
                    res.append({"name": pth.strip("/").split("/")[-1], "path": pth.rstrip("/")})
        for r in res:
            r.setdefault("name", r["path"].strip("/").split("/")[-1])
            r.setdefault("id", "id")
        self.resources = sorted(res, key=lambda r: -len(r["path"]))

    def auth(self, headers):
        return None   # generic resources take any (mock) credentials

    def match(self, path):
        p = path.split("?")[0].rstrip("/")
        if p.startswith("/generic/"):
            p = p[len("/generic"):]
        for r in self.resources:
            base = r["path"].rstrip("/")
            if p == base:
                return r, None
            if p.startswith(base + "/") and "/" not in p[len(base) + 1:]:
                return r, p[len(base) + 1:]
        return None, None

    def handle(self, method, path, query, body, headers):
        r, oid = self.match(path)
        if not r:
            return 404, {"error": "no mock resource for %s (add it to .logicpacks/mocks.yaml)" % path.split("?")[0]}, path.split("?")[0]
        tpl = r["path"] + ("/{id}" if oid else "")
        kind = r["name"]
        idf = r["id"]
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            return 400, {"error": "body must be JSON"}, tpl
        if oid is None:
            if method == "GET":
                q = dict(x.split("=", 1) for x in (query or "").split("&") if "=" in x)
                lim = int(q.pop("limit", 50) or 50)
                off = int(q.pop("offset", 0) or 0)
                items = [o for o in self.st.list(NS, kind, newest_first=False) if all(str(o.get(k)) == v for k, v in q.items())]
                return 200, {"data": items[off:off + lim], "total": len(items), "limit": lim, "offset": off}, tpl
            if method == "POST":
                if not isinstance(data, dict):
                    return 400, {"error": "body must be a JSON object"}, tpl
                data.setdefault(idf, new_id(kind[:3] + "_", 10))
                self.st.put(NS, kind, dict(data, id=str(data[idf])) if idf != "id" else data)
                return 201, data, tpl
            return 405, {"error": "method not allowed"}, tpl
        o = self.st.get(NS, kind, oid)
        if method == "PUT" and isinstance(data, dict):
            data[idf] = o.get(idf, oid) if o else oid
            self.st.put(NS, kind, dict(data, id=oid))
            return (200 if o else 201), data, tpl
        if not o:
            return 404, {"error": "%s %s not found" % (kind, oid)}, tpl
        if method == "GET":
            return 200, o, tpl
        if method == "PATCH" or method == "POST":
            o.update(data if isinstance(data, dict) else {})
            o["id"] = oid
            self.st.put(NS, kind, o)
            return 200, o, tpl
        if method == "DELETE":
            self.st.delete(NS, kind, oid)
            return 204, b"", tpl
        return 405, {"error": "method not allowed"}, tpl

    def seed(self, data=None):
        n = 0
        for r in self.resources:
            if not r.get("seed"):
                continue
            d = util.load_json(os.path.join(self.s.root, str(r["seed"])), None)
            rows = d if isinstance(d, list) else next((v for v in (d or {}).values() if isinstance(v, list)), []) if isinstance(d, dict) else []
            for o in rows:
                if isinstance(o, dict) and o.get(r["id"]) is not None:
                    self.st.put(NS, r["name"], dict(o, id=str(o[r["id"]])))
                    n += 1
        return n

    def tick(self):
        return 0
