"""The agent's Cloudflare and GitHub tools (lpws asks for them through `lpc tool`, one JSON call on stdin).

stdin (or $LPC_TOOL_REQ):  {"name": "cf_dns_list", "args": {...}, "confirmed": false, "cwd": "/the/workspace"}
stdout: one JSON line {"ok": true, "result": ...} or {"ok": false, "error": "..."}; tokens are never in it.

A destructive tool (DESTRUCTIVE) runs only with "confirmed": true, which lpws sets after the person confirmed it on the
confirm card in the UI (the model cannot set it: it is not one of the tool's arguments). The tool list and their JSON
schemas live in deployd/m-init/t3lite/lpws/src/conn_tools.json (embedded in lpws); tests/test_lpc_conn.py checks that both
sides name the same tools.
"""
import json
import os
import subprocess
import sys

from . import conn, ship
from lp.util import LpError

DESTRUCTIVE = {"cf_dns_delete", "cf_worker_delete", "cf_tunnel_delete", "cf_pages_delete", "gh_repo_delete"}
OUT_ITEMS = 100


def _need(a, *keys):
    for k in keys:
        if a.get(k) in (None, ""):
            raise LpError("missing argument: %s" % k)
    return [a[k] for k in keys]


def _zone(a):
    z = _need(a, "zone")[0]
    if len(z) == 32 and all(c in "0123456789abcdef" for c in z):
        return {"id": z, "name": z}
    hit = conn.cf("GET", "/zones", query={"name": z}) or []
    if not hit:
        hit = [ship.zone_for(z)] if "." in z else []
        hit = [h for h in hit if h]
    if not hit:
        raise LpError("no zone %s in your Cloudflare account" % z)
    return hit[0]


def _record(z, a):
    if a.get("id"):
        return {"id": a["id"]}
    name, typ = _need(a, "name")[0], a.get("type")
    full = name if name.endswith(z["name"]) or name == "@" else "%s.%s" % (name, z["name"])
    rows = [r for r in conn.cf("GET", "/zones/%s/dns_records" % z["id"], query={"name": z["name"] if full == "@" else full}) or []
            if not typ or r.get("type") == typ.upper()]
    if not rows:
        raise LpError("no DNS record %s%s in %s" % (full, " (%s)" % typ if typ else "", z["name"]))
    if len(rows) > 1:
        raise LpError("%d records named %s: give its id (from cf_dns_list) or its type" % (len(rows), full))
    return rows[0]


def _dns_row(r):
    return {k: r.get(k) for k in ("id", "type", "name", "content", "proxied", "ttl", "comment")}


def _repo(a, cwd):
    r = a.get("repo")
    if r:
        return r if "/" in r else "%s/%s" % (conn.gh_login(), r)
    full = ship.gh_full_from(ship._origin(cwd) or "") if cwd and os.path.isdir(os.path.join(cwd, ".git")) else None
    if not full:
        raise LpError("give repo as owner/name (this folder has no GitHub origin)")
    return full


def _acc():
    return conn.cf_account()


def _tunnel_id(a):
    if a.get("id"):
        return a["id"]
    n = _need(a, "name")[0]
    hit = [t for t in conn.cf("GET", "/accounts/%s/cfd_tunnel" % _acc(), query={"name": n, "is_deleted": "false"}) or []]
    if not hit:
        raise LpError("no tunnel named %s" % n)
    return hit[0]["id"]


def run(name, a, confirmed=False, cwd=None):
    a = a or {}
    cwd = cwd or os.getcwd()
    if name in DESTRUCTIVE and not confirmed:
        raise LpError("%s deletes something: it runs only after the person confirms it in the LogicPacks window" % name)
    # ---------------- Cloudflare
    if name == "conn_status":
        return conn.ls()
    if name == "cf_zones_list":
        rows = conn.cf("GET", "/zones", query={"per_page": 50, "name": a.get("name")}) or []
        return [{"id": z["id"], "name": z["name"], "status": z.get("status")} for z in rows][:OUT_ITEMS]
    if name == "cf_dns_list":
        z = _zone(a)
        rows = conn.cf("GET", "/zones/%s/dns_records" % z["id"], query={"per_page": 100, "name": a.get("name"), "type": a.get("type")}) or []
        return [_dns_row(r) for r in rows][:OUT_ITEMS]
    if name == "cf_dns_create":
        z = _zone(a)
        typ, rname, content = _need(a, "type", "name", "content")
        body = {"type": typ.upper(), "name": rname, "content": content, "ttl": int(a.get("ttl") or 1), "comment": a.get("comment") or "lpc agent"}
        if typ.upper() in ("A", "AAAA", "CNAME"):
            body["proxied"] = bool(a.get("proxied", True))
        if a.get("priority") is not None:
            body["priority"] = int(a["priority"])
        return _dns_row(conn.cf("POST", "/zones/%s/dns_records" % z["id"], body))
    if name == "cf_dns_update":
        z = _zone(a)
        r = _record(z, a)
        body = {k: a[k] for k in ("content", "proxied", "ttl", "comment") if a.get(k) is not None}
        if a.get("new_name"):
            body["name"] = a["new_name"]
        if not body:
            raise LpError("nothing to change: give content, proxied, ttl, new_name or comment")
        return _dns_row(conn.cf("PATCH", "/zones/%s/dns_records/%s" % (z["id"], r["id"]), body))
    if name == "cf_dns_delete":
        z = _zone(a)
        r = _record(z, a)
        conn.cf("DELETE", "/zones/%s/dns_records/%s" % (z["id"], r["id"]))
        return {"deleted": r.get("name") or r["id"], "zone": z["name"]}
    if name == "cf_pages_list":
        rows = conn.cf("GET", "/accounts/%s/pages/projects" % _acc()) or []
        return [{"name": p["name"], "url": "https://" + (p.get("subdomain") or p["name"] + ".pages.dev"), "domains": p.get("domains")} for p in rows][:OUT_ITEMS]
    if name == "cf_pages_delete":
        n = _need(a, "name")[0]
        conn.cf("DELETE", "/accounts/%s/pages/projects/%s" % (_acc(), n))
        return {"deleted": n}
    if name == "cf_workers_list":
        rows = conn.cf("GET", "/accounts/%s/workers/scripts" % _acc()) or []
        return [{"name": w.get("id"), "modified": w.get("modified_on")} for w in rows][:OUT_ITEMS]
    if name == "cf_worker_delete":
        n = _need(a, "name")[0]
        conn.cf("DELETE", "/accounts/%s/workers/scripts/%s" % (_acc(), n), query={"force": "true"})
        return {"deleted": n}
    if name in ("cf_deploy", "cf_pages_deploy", "cf_worker_deploy"):
        path = os.path.join(cwd, a.get("path") or ".")
        lines = []
        res = ship.deploy(path, name=a.get("name"), domain=a.get("domain"), branch=a.get("branch"), out=lines.append)
        res["log"] = lines[-20:]
        return res
    if name == "cf_tunnels_list":
        rows = conn.cf("GET", "/accounts/%s/cfd_tunnel" % _acc(), query={"is_deleted": "false"}) or []
        return [{"id": t["id"], "name": t.get("name"), "status": t.get("status")} for t in rows][:OUT_ITEMS]
    if name == "cf_tunnel_create":
        import base64
        import secrets
        n = _need(a, "name")[0]
        t = conn.cf("POST", "/accounts/%s/cfd_tunnel" % _acc(), {"name": n, "config_src": "cloudflare",
                                                                 "tunnel_secret": base64.b64encode(secrets.token_bytes(32)).decode()})  # lp-scan: allow (not a secret)
        out = {"id": t["id"], "name": t.get("name")}
        if a.get("hostname") and a.get("service"):
            host = a["hostname"].lower()
            conn.cf("PUT", "/accounts/%s/cfd_tunnel/%s/configurations" % (_acc(), t["id"]),
                    {"config": {"ingress": [{"hostname": host, "service": a["service"]}, {"service": "http_status:404"}]}})
            z = ship.zone_for(host)
            if not z:
                raise LpError("tunnel %s made, but %s is not on a zone in your account (no DNS record made)" % (n, host))
            ship.dns_upsert(z, host, "%s.cfargotunnel.com" % t["id"], comment="lpc tunnel")
            out.update(hostname=host, url="https://" + host)
        out["run"] = "cloudflared tunnel run --token <token>  (lpc share runs it for you; the token is not shown here)"
        return out
    if name == "cf_tunnel_delete":
        tid = _tunnel_id(a)
        conn.cf("DELETE", "/accounts/%s/cfd_tunnel/%s" % (_acc(), tid))
        return {"deleted": a.get("name") or tid}
    # ---------------- GitHub
    if name == "gh_repos_list":
        q = {"per_page": min(int(a.get("limit") or 30), 100), "sort": "updated"}
        path = "/orgs/%s/repos" % a["org"] if a.get("org") else "/user/repos"
        rows = conn.gh("GET", path, query=q) or []
        return [{"full_name": r["full_name"], "private": r.get("private"), "url": r.get("html_url"), "updated": r.get("updated_at")} for r in rows]
    if name == "gh_repo_create":
        n = _need(a, "name")[0]
        body = {"name": n, "private": bool(a.get("private", True)), "description": a.get("description") or ""}
        r = conn.gh("POST", "/orgs/%s/repos" % a["org"] if a.get("org") else "/user/repos", body)
        return {"full_name": r["full_name"], "private": r.get("private"), "url": r.get("html_url")}
    if name == "gh_repo_delete":
        full = _need(a, "repo")[0]
        conn.gh("DELETE", "/repos/" + full)
        return {"deleted": full}
    if name == "gh_push":
        lines = []
        res = ship.push(os.path.join(cwd, a.get("path") or "."), name=a.get("name"), org=a.get("org"),
                        private=a.get("private", True), message=a.get("message"), yes=True, out=lines.append)
        res["log"] = lines[-20:]
        return res
    if name == "gh_prs_list":
        rows = conn.gh("GET", "/repos/%s/pulls" % _repo(a, cwd), query={"state": a.get("state") or "open", "per_page": 30}) or []
        return [{"number": p["number"], "title": p["title"], "user": (p.get("user") or {}).get("login"), "head": (p.get("head") or {}).get("ref"),
                 "url": p.get("html_url")} for p in rows]
    if name == "gh_pr_create":
        title, head = _need(a, "title", "head")
        full = _repo(a, cwd)
        base = a.get("base") or (conn.gh("GET", "/repos/" + full) or {}).get("default_branch") or "main"
        p = conn.gh("POST", "/repos/%s/pulls" % full, {"title": title, "head": head, "base": base, "body": a.get("body") or "",
                                                       "draft": bool(a.get("draft", False))})
        return {"number": p["number"], "url": p.get("html_url")}
    if name == "gh_issues_list":
        rows = conn.gh("GET", "/repos/%s/issues" % _repo(a, cwd), query={"state": a.get("state") or "open", "per_page": 30}) or []
        return [{"number": i["number"], "title": i["title"], "user": (i.get("user") or {}).get("login"), "url": i.get("html_url")}
                for i in rows if "pull_request" not in i]
    if name == "gh_issue_create":
        title = _need(a, "title")[0]
        i = conn.gh("POST", "/repos/%s/issues" % _repo(a, cwd), {"title": title, "body": a.get("body") or "", "labels": a.get("labels") or []})
        return {"number": i["number"], "url": i.get("html_url")}
    if name == "gh_issue_comment":
        num, body = _need(a, "number", "body")
        c = conn.gh("POST", "/repos/%s/issues/%s/comments" % (_repo(a, cwd), int(num)), {"body": body})
        return {"url": c.get("html_url")}
    if name == "gh_actions_runs":
        d = conn.gh("GET", "/repos/%s/actions/runs" % _repo(a, cwd), query={"per_page": min(int(a.get("limit") or 10), 50),
                                                                           "branch": a.get("branch")}) or {}
        return [{"id": r["id"], "name": r.get("name"), "branch": r.get("head_branch"), "status": r.get("status"),
                 "conclusion": r.get("conclusion"), "url": r.get("html_url"), "created": r.get("created_at")} for r in d.get("workflow_runs") or []]
    raise LpError("unknown tool %s" % name)


def call(req):
    """One request dict -> one answer dict (never raises)."""
    try:
        res = run(req.get("name") or "", req.get("args") or {}, bool(req.get("confirmed")), req.get("cwd"))
        return {"ok": True, "result": json.loads(conn.scrub(json.dumps(res)))}
    except LpError as e:
        return {"ok": False, "error": conn.scrub(e)}
    except subprocess.TimeoutExpired as e:
        return {"ok": False, "error": "timed out: %s" % conn.scrub(e)}
    except Exception as e:   # a bug must not show a token either
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, conn.scrub(e))}


def main_stdin():
    """The request from $LPC_TOOL_REQ (lpws: its runner gives commands no stdin) or stdin."""
    try:
        req = json.loads(os.environ.get("LPC_TOOL_REQ") or sys.stdin.read() or "{}")
    except ValueError:
        req = {}
    ans = call(req if isinstance(req, dict) else {})
    sys.stdout.write(json.dumps(ans) + "\n")
    return 0 if ans["ok"] else 1
