"""Fake Cloudflare API + GitHub API + the sites they serve, for lpc connect/deploy/push/tool tests. No network.

FakeConn().start() -> base URL. Cloudflare under /cf/client/v4, GitHub under /gh. A request whose Host header is a
*.pages.dev / *.workers.dev name or an attached custom domain is answered as that site (200 when deployed, else 404),
so `LPC_TEST_RESOLVE=127.0.0.1:<port>` checks the "live" URL against this server.
Every API call is logged in .calls as (method, path, auth header masked to its first 6 chars).
A repo created on the fake GitHub gets a real bare git repo under .git_root (push with LPC_GH_GIT=file://<git_root>).
Also: fake `wrangler` (FAKEWRANGLER) and fake `gh` (FAKEGH) command scripts.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CF_TOKEN = "fakecf_" + "t0k3n" * 6
GH_TOKEN = "fakegh_" + "t0k3n" * 6
ACC = {"id": "acc0000000000000000000000000000a", "name": "QA Account"}
HERE = os.path.dirname(os.path.abspath(__file__))
FAKEWRANGLER = os.path.join(HERE, "fakewrangler.py")
FAKEGH = os.path.join(HERE, "fakegh_cli.py")


class FakeConn:
    def __init__(self, git_root=None):
        self.calls = []
        self.zones = [{"id": "z" * 32, "name": "qa-zone.test", "status": "active"}]
        self.dns = {}            # zone id -> [records]
        self.pages = {}          # name -> project
        self.sites = {}          # host -> files dict
        self.workers = {}        # name -> {"body": bytes, "enabled": bool}
        self.versions = []       # `wrangler versions upload`: [{"name", "id", "alias", "body"}] (not deployed)
        self.previews = {}       # preview host -> version (served 200)
        self.pages_deploys = []  # every `wrangler pages deploy`: {"project", "branch", "production", "host"}
        self.worker_domains = []
        self.tunnels = []
        self.repos = {}          # full -> repo
        self.pulls, self.issues, self.comments = {}, {}, []
        self.runs = [{"id": 7, "name": "CI", "head_branch": "main", "status": "completed", "conclusion": "success",
                      "html_url": "https://github.com/x/y/actions/runs/7", "created_at": "2026-12-31T00:00:00Z"}]
        self.git_root = git_root
        self.cf_ok = {CF_TOKEN}
        self.gh_ok = {GH_TOKEN}
        self.n = 0

    # -------------------------------------------------------------- server
    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                host = (self.headers.get("Host") or "").split(":")[0]
                try:
                    code, hdrs, out = fake.route(self.command, self.path, self.headers, body, host)
                except Exception as e:   # a bug in the fake shows in the test
                    code, hdrs, out = 500, {}, {"error": "fake: %r" % e}
                data = out if isinstance(out, bytes) else json.dumps(out).encode()
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _go

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        return self.base

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def env(self):
        gh = FAKEGH
        if os.name == "nt":   # Windows cannot start a .py file directly: a .cmd next to the fake's temp files runs it
            gh = os.path.join(tempfile.mkdtemp(prefix="fakegh-"), "gh.cmd")
            with open(gh, "w") as f:
                f.write('@"%s" "%s" %%*\r\n' % (sys.executable, FAKEGH))
        return {"LPC_CF_API": self.base + "/cf/client/v4", "LPC_GH_API": self.base + "/gh", "LPC_TEST_RESOLVE": "127.0.0.1:%d" % self.port,
                "FAKECONN": self.base, "LP_WRANGLER": "%s %s" % (sys.executable, FAKEWRANGLER), "LPC_GH_BIN": gh,
                **({"LPC_GH_GIT": "file://" + self.git_root} if self.git_root else {})}

    def _id(self):
        self.n += 1
        return "%032x" % self.n

    # -------------------------------------------------------------- routing
    def route(self, method, path, headers, body, host):
        u = urllib.parse.urlparse(path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        p = u.path
        auth = headers.get("Authorization") or ""
        self.calls.append((method, p, auth[:13]))
        if p.startswith("/__fake/"):
            return self.fake_hook(p[8:], json.loads(body or b"{}"))
        if p.startswith("/cf/client/v4"):
            if auth[7:] not in self.cf_ok:
                return 401 if auth else 400, {}, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}
            try:
                r = self.cf(method, p[len("/cf/client/v4"):], q, body, headers)
            except KeyError as e:
                return 404, {}, {"success": False, "errors": [{"code": 8000007, "message": "not found: %s" % e}]}
            if isinstance(r, tuple):
                return r[0], {}, {"success": False, "errors": [{"code": r[0], "message": r[1]}]}
            return 200, {}, {"success": True, "result": r}
        if p.startswith("/gh"):
            if auth[7:] not in self.gh_ok:
                return 401, {}, {"message": "Bad credentials"}
            code, out = self.gh(method, p[3:], q, json.loads(body or b"{}") if body else {})
            return code, {"X-OAuth-Scopes": "repo, workflow"}, out
        # a site
        files = self.sites.get(host)
        if files is None and host in self.previews:
            return 200, {"Content-Type": "text/plain"}, b"preview " + self.previews[host]["id"].encode()
        if files is None:
            for d in self.worker_domains:
                if d["hostname"] == host and d["service"] in self.workers:
                    return 200, {"Content-Type": "text/plain"}, b"worker " + d["service"].encode()
            m = re.match(r"^([a-z0-9-]+)\.testsub\.workers\.dev$", host)
            if m and self.workers.get(m.group(1), {}).get("enabled"):
                return 200, {"Content-Type": "text/plain"}, b"worker " + m.group(1).encode()
            return 404, {}, b"no site"
        f = p.lstrip("/") or "index.html"
        if f.endswith("/"):
            f += "index.html"
        if f in files:
            return 200, {"Content-Type": "text/html"}, files[f].encode()
        return 404, {}, b"not found"

    def fake_hook(self, what, d):
        if what == "pages_deployed":
            proj = self.pages.get(d["project"])
            if not proj:
                return 404, {}, {"error": "no project"}
            sub = proj["subdomain"]
            prod = d["branch"] == proj.get("production_branch", "main")
            # Cloudflare's branch alias: lower case, anything but a-z 0-9 - -> "-", 28 characters at most
            alias = re.sub(r"[^a-z0-9-]", "-", d["branch"].lower())[:28].strip("-")
            host = sub if prod else "%s.%s" % (alias, sub)
            self.sites[host] = d["files"]
            dep = "%s.%s" % (self._id()[-8:], sub)
            self.sites[dep] = d["files"]
            self.pages_deploys.append({"project": d["project"], "branch": d["branch"], "production": prod, "host": dep})
            if prod:
                for dom in proj["domains"]:
                    self.sites[dom] = d["files"]
            return 200, {}, {"ok": True, "url": "https://" + dep, "alias_url": None if prod else "https://" + host}
        if what == "worker_deployed":
            self.workers[d["name"]] = {"body": d.get("main", "").encode(), "enabled": True, "via": "wrangler"}
            return 200, {}, {"ok": True}
        if what == "worker_version":
            # `wrangler versions upload`: a version that is NOT deployed; production (self.workers) is left as it was
            if d.get("must_exist") and d["name"] not in self.workers:
                return 200, {}, {"ok": False, "missing": True}
            vid = "%08x-0000-4000-8000-%012x" % (len(self.versions) + 0xa1b2c3d4, len(self.versions) + 1)
            v = {"name": d["name"], "id": vid, "alias": d.get("alias"), "body": d.get("main", "")}
            self.versions.append(v)
            hosts = ["%s-%s.testsub.workers.dev" % (vid[:8], d["name"])]
            if d.get("alias"):
                hosts.append("%s-%s.testsub.workers.dev" % (d["alias"], d["name"]))
            if d.get("previews", True):
                for h in hosts:
                    self.previews[h] = v
            return 200, {}, {"ok": True, "id": vid, "version_url": "https://" + hosts[0],
                             "alias_url": "https://" + hosts[1] if len(hosts) > 1 else None}
        return 404, {}, {}

    # -------------------------------------------------------------- Cloudflare
    def cf(self, method, p, q, body, headers):
        seg = p.strip("/").split("/")
        j = lambda: json.loads(body or b"{}")
        if p == "/user/tokens/verify":
            return {"id": "tok", "status": "active"}
        if p == "/accounts":
            return [ACC]
        if p == "/zones":
            return [z for z in self.zones if not q.get("name") or z["name"] == q["name"]]
        if seg[0] == "zones" and len(seg) >= 3 and seg[2] == "dns_records":
            zid = seg[1]
            if not any(z["id"] == zid for z in self.zones):
                raise KeyError(zid)
            rows = self.dns.setdefault(zid, [])
            if len(seg) == 3:
                if method == "GET":
                    return [r for r in rows if (not q.get("name") or r["name"] == q["name"]) and (not q.get("type") or r["type"] == q["type"])]
                if method == "POST":
                    r = dict(j(), id=self._id())
                    zname = [z["name"] for z in self.zones if z["id"] == zid][0]
                    if not r["name"].endswith(zname):
                        r["name"] = "%s.%s" % (r["name"], zname)
                    if any(x["name"] == r["name"] and (x["type"] == "CNAME" or r["type"] == "CNAME") for x in rows):
                        return (400, "An A, AAAA, or CNAME record with that host already exists.")
                    rows.append(r)
                    return r
            rid = seg[3]
            hit = [r for r in rows if r["id"] == rid]
            if not hit:
                raise KeyError(rid)
            if method == "DELETE":
                rows.remove(hit[0])
                return {"id": rid}
            if method in ("PUT", "PATCH"):
                if method == "PUT":
                    hit[0].clear()
                    hit[0]["id"] = rid
                hit[0].update(j())
                return hit[0]
        if seg[0] == "accounts" and len(seg) >= 3:
            if seg[1] != ACC["id"]:
                raise KeyError(seg[1])
            rest = seg[2:]
            if rest[:2] == ["pages", "projects"]:
                if len(rest) == 2:
                    if method == "GET":
                        return list(self.pages.values())
                    d = j()
                    proj = {"name": d["name"], "subdomain": "%s.pages.dev" % d["name"], "domains": [], "production_branch": "main"}
                    self.pages[d["name"]] = proj
                    return proj
                proj = self.pages[rest[2]]
                if len(rest) == 3:
                    if method == "DELETE":
                        del self.pages[rest[2]]
                        self.sites.pop(proj["subdomain"], None)
                        return None
                    return proj
                if rest[3] == "domains" and method == "POST":
                    name = j()["name"]
                    if name in proj["domains"]:
                        return (409, "You have already added this custom domain.")
                    proj["domains"].append(name)
                    if proj["subdomain"] in self.sites:
                        self.sites[name] = self.sites[proj["subdomain"]]
                    return {"name": name, "status": "pending"}
            if rest == ["workers", "subdomain"]:
                return {"subdomain": "testsub"}
            if rest[:2] == ["workers", "scripts"]:
                if len(rest) == 2:
                    return [{"id": n, "modified_on": "2026-12-31"} for n in self.workers]
                name = rest[2]
                if len(rest) == 3 and method == "PUT":
                    ct = headers.get("Content-Type") or ""
                    if not ct.startswith("multipart/form-data") or b'name="metadata"' not in body:
                        return (400, "multipart with metadata expected")
                    self.workers[name] = {"body": body, "enabled": False, "via": "api"}
                    return {"id": name}
                if len(rest) == 3 and method == "DELETE":
                    del self.workers[name]
                    return None
                if len(rest) == 4 and rest[3] == "subdomain":
                    self.workers[name]["enabled"] = bool(j().get("enabled"))
                    return {"enabled": self.workers[name]["enabled"]}
            if rest == ["workers", "domains"] and method == "PUT":
                d = j()
                self.worker_domains = [x for x in self.worker_domains if x["hostname"] != d["hostname"]] + [d]
                return dict(d, id=self._id())
            if rest[0] == "cfd_tunnel":
                if len(rest) == 1:
                    if method == "GET":
                        return [t for t in self.tunnels if not q.get("name") or t["name"] == q["name"]]
                    d = j()
                    if not d.get("tunnel_secret"):
                        return (400, "tunnel_secret required")
                    t = {"id": self._id(), "name": d["name"], "status": "inactive"}
                    self.tunnels.append(t)
                    return t
                hit = [t for t in self.tunnels if t["id"] == rest[1]]
                if not hit:
                    raise KeyError(rest[1])
                if len(rest) == 2 and method == "DELETE":
                    self.tunnels.remove(hit[0])
                    return hit[0]
                if len(rest) == 3 and rest[2] == "configurations":
                    hit[0]["config"] = j().get("config")
                    return {"tunnel_id": rest[1]}
        raise KeyError(p)

    # -------------------------------------------------------------- GitHub
    def _repo_out(self, full):
        r = self.repos[full]
        return {"full_name": full, "name": full.split("/")[1], "private": r["private"], "html_url": "https://github.com/" + full,
                "default_branch": "main", "updated_at": "2026-12-31T00:00:00Z"}

    def gh(self, method, p, q, d):
        seg = p.strip("/").split("/")
        if p == "/user":
            return 200, {"login": "lpqa-tester", "id": 4242, "name": "QA Tester"}
        if p == "/user/repos" or (seg[0] == "orgs" and seg[-1] == "repos"):
            owner = "lpqa-tester" if p == "/user/repos" else seg[1]
            if method == "GET":
                return 200, [self._repo_out(f) for f in self.repos if f.startswith(owner + "/")]
            full = "%s/%s" % (owner, d["name"])
            if full in self.repos:
                return 422, {"message": "Repository creation failed.", "errors": [{"message": "name already exists on this account"}]}
            self.repos[full] = {"private": bool(d.get("private", False))}
            if self.git_root:
                path = os.path.join(self.git_root, full + ".git")
                os.makedirs(path)
                subprocess.run(["git", "init", "-q", "--bare", path], check=True)
            return 201, self._repo_out(full)
        if seg[0] == "repos" and len(seg) >= 3:
            full = "%s/%s" % (seg[1], seg[2])
            if full not in self.repos:
                return 404, {"message": "Not Found"}
            rest = seg[3:]
            if not rest:
                if method == "DELETE":
                    del self.repos[full]
                    return 204, b""
                return 200, self._repo_out(full)
            if rest == ["pulls"]:
                lst = self.pulls.setdefault(full, [])
                if method == "GET":
                    return 200, [x for x in lst if x["state"] == q.get("state", "open")]
                pr = {"number": len(lst) + 1, "title": d["title"], "state": "open", "user": {"login": "lpqa-tester"}, "head": {"ref": d["head"]},
                      "base": {"ref": d["base"]}, "html_url": "https://github.com/%s/pull/%d" % (full, len(lst) + 1)}
                lst.append(pr)
                return 201, pr
            if rest == ["issues"]:
                lst = self.issues.setdefault(full, [])
                if method == "GET":
                    return 200, [x for x in lst if x["state"] == q.get("state", "open")]
                i = {"number": len(lst) + 1, "title": d["title"], "state": "open", "user": {"login": "lpqa-tester"},
                     "html_url": "https://github.com/%s/issues/%d" % (full, len(lst) + 1)}
                lst.append(i)
                return 201, i
            if len(rest) == 3 and rest[0] == "issues" and rest[2] == "comments":
                self.comments.append((full, int(rest[1]), d["body"]))
                return 201, {"html_url": "https://github.com/%s/issues/%s#c1" % (full, rest[1])}
            if rest == ["actions", "runs"]:
                return 200, {"total_count": len(self.runs), "workflow_runs": self.runs}
        return 404, {"message": "Not Found"}
