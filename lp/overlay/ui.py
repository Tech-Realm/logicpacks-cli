"""`lp ui`: a local page served by keyd at http://127.0.0.1:<proxy port>/_lp/ui (Keys, Devs, Rules, Calls).

Nothing is hosted: the page and its data come from this machine's keyd only. Access: `lp ui` asks keyd (with the control
secret) for a one-time token valid 60 s; opening /_lp/ui?t=<token> swaps it for an HttpOnly SameSite=Strict cookie. Requests
whose Host is not 127.0.0.1/localhost:<port> are refused (DNS rebinding). The page shows masked hints, rule names and
call metadata only; it never sees key values.
"""
import json
import os
import secrets
import time

from .. import util

TOKENS = {}
SESSIONS = {}
COOKIE = "lp_ui"


def new_token():
    t = secrets.token_urlsafe(24)
    TOKENS[t] = time.time() + 60
    return t


def _cookie(headers):
    for k, v in headers:
        if k.lower() == "cookie":
            for part in v.split(";"):
                n, _, val = part.strip().partition("=")
                if n == COOKIE:
                    return val
    return None


def _host_ok(headers, port):
    host = ""
    for k, v in headers:
        if k.lower() == "host":
            host = v.strip().lower()
    return host in ("127.0.0.1:%d" % port, "localhost:%d" % port)


def state():
    from .. import vault
    from . import calllog, catalog, policy as pol
    meta = vault.Vault().meta()
    grants = util.load_json(util.path("grants.json"), {}) or {}
    now = util.now()
    keys = []
    for n, m in sorted(meta.items()):
        p = pol.load(n)
        keys.append({"name": n, "masked": m.get("hint"), "provider": pol.provider_for(n, meta), "hosts": m.get("hosts") or [],
                     "rules": len((p or {}).get("rules") or []), "default": (p or {}).get("default", "allow"),
                     "policy": bool(p), "verified": bool(p) and pol.verify(p)})
    devs = {}
    for gid, g in grants.items():
        w = "@" + str(g.get("grantee") or "").lstrip("@")
        st = "revoked" if g.get("revoked") else ("expired" if g.get("exp", 0) <= now else "active")
        devs.setdefault(w, []).append({"grant": gid, "key": g.get("key"), "exp": g.get("exp"), "status": st})
    rules = []
    for k, p in sorted(pol.all_policies().items()):
        for r in p.get("rules") or []:
            rules.append({"key": k, "id": r.get("id"), "name": r.get("name"), "effect": r.get("effect"), "who": r.get("who"),
                          "match": describe_rule(r), "expires": r.get("expires"), "created_by": r.get("created_by")})
    calls = calllog.read(since_ts=now - 86400, limit=500)
    return {"keys": keys, "devs": [{"who": w, "grants": gs} for w, gs in sorted(devs.items())], "rules": rules,
            "calls": calls[::-1], "providers": [{"id": p["id"], "ops": p["ops"]} for p in catalog.providers()],
            "generated": now}


def describe_rule(r):
    from .engine import where_text
    parts = []
    if r.get("methods") or r.get("path"):
        parts.append("%s %s" % ("|".join(r.get("methods") or ["*"]), r.get("path") or "*"))
    for k in ("groups", "tags", "ops"):
        if r.get(k):
            parts.append("%s=%s" % (k, ",".join(r[k])))
    if r.get("params"):
        parts.append("where " + where_text(r["params"]))
    if r.get("quota"):
        parts.append(", ".join("%s=%s" % kv for kv in sorted(r["quota"].items())))
    if r.get("profile"):
        parts.append("profile " + r["profile"])
    return "; ".join(parts)


def handle(method, target, headers, port):
    """-> (status, headers, body bytes)."""
    sec = [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
           ("X-Frame-Options", "DENY")]
    if not _host_ok(headers, port):
        return 403, sec + [("Content-Type", "text/plain")], b"lp ui: open it from this machine (127.0.0.1)\n"
    path, _, qs = target.partition("?")
    now = time.time()
    for t in [t for t, exp in TOKENS.items() if exp < now]:
        TOKENS.pop(t, None)
    if path == "/_lp/ui" and method == "GET":
        q = dict(x.split("=", 1) for x in qs.split("&") if "=" in x)
        tok = q.get("t")
        if tok and TOKENS.pop(tok, 0) > now:
            sid = secrets.token_urlsafe(24)
            SESSIONS[sid] = now + 8 * 3600
            return 303, sec + [("Location", "/_lp/ui"), ("Set-Cookie", "%s=%s; HttpOnly; SameSite=Strict; Path=/_lp/ui" % (COOKIE, sid))], b""
        if SESSIONS.get(_cookie(headers) or "", 0) > now:
            return 200, sec + [("Content-Type", "text/html; charset=utf-8"),
                               ("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'")], PAGE.encode()
        return 403, sec + [("Content-Type", "text/plain")], b"lp ui: this link was used or expired. Run `logicpacks ui` again.\n"
    if path == "/_lp/ui/api/state" and method == "GET":
        if SESSIONS.get(_cookie(headers) or "", 0) <= now:
            return 403, sec + [("Content-Type", "application/json")], b'{"error":"run logicpacks ui again"}'
        return 200, sec + [("Content-Type", "application/json")], json.dumps(state()).encode()
    return 404, sec + [("Content-Type", "text/plain")], b"not found\n"


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LogicPacks keys on this machine</title>
<style>
:root{--ink:#16181d;--mute:#6b7080;--line:#e6e7eb;--bg:#fbfbfa;--deny:#b42318;--ok:#067647;--warn:#b54708;--chip:#f1f2f4}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 ui-sans-serif,-apple-system,"Segoe UI",system-ui,sans-serif;color:var(--ink);background:var(--bg)}
header{padding:22px 28px 10px;display:flex;align-items:baseline;gap:14px;flex-wrap:wrap}
h1{font-size:18px;margin:0;font-weight:650;letter-spacing:-.01em}header p{margin:0;color:var(--mute)}
nav{display:flex;gap:4px;padding:0 24px;border-bottom:1px solid var(--line)}
nav button{font:inherit;background:none;border:0;padding:10px 12px;color:var(--mute);cursor:pointer;border-bottom:2px solid transparent}
nav button.on{color:var(--ink);border-color:var(--ink)}
main{padding:18px 28px 40px}table{border-collapse:collapse;width:100%;background:#fff;border:1px solid var(--line);border-radius:8px;overflow:hidden}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}th{font-weight:600;color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.04em;background:#fafafa}
tr:last-child td{border-bottom:0}code{font:12.5px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--chip);padding:1px 5px;border-radius:4px}
.deny,.refused,.quota{color:var(--deny);font-weight:600}.allow{color:var(--ok)}.muted{color:var(--mute)}.empty{padding:30px;text-align:center;color:var(--mute);background:#fff;border:1px dashed var(--line);border-radius:8px}
.bar{display:flex;gap:10px;margin-bottom:12px;align-items:center}.bar input,.bar select{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px;background:#fff}
</style></head><body>
<header><h1>Keys on this machine</h1><p>Read from your local keyd. Nothing here leaves this computer; values are never shown.</p></header>
<nav id="tabs"></nav><main id="main"><div class="empty">Loading…</div></main>
<script>
const T=["Keys","Devs","Rules","Calls"];let S=null,tab=location.hash.slice(1)||"Keys";
const e=s=>String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const when=t=>t?new Date(t*1000).toLocaleString():"";
function tabs(){document.getElementById("tabs").innerHTML=T.map(t=>`<button class="${t==tab?"on":""}" onclick="tab='${t}';location.hash=tab;draw()">${t}</button>`).join("")}
function table(h,rows){return rows.length?`<table><tr>${h.map(x=>`<th>${x}</th>`).join("")}</tr>${rows.map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join("")}</tr>`).join("")}</table>`:`<div class="empty">Nothing yet.</div>`}
function draw(){tabs();const m=document.getElementById("main");if(!S)return;
if(tab=="Keys")m.innerHTML=table(["Key","Masked","Provider","Hosts","Rules","Policy"],S.keys.map(k=>[`<code>${e(k.name)}</code>`,e(k.masked),e(k.provider||"-"),e(k.hosts.join(", ")||"none"),k.rules,k.policy?(k.verified?"signed, default "+e(k.default):"<span class=deny>does not verify</span>"):"<span class=muted>none (hosts only)</span>"]));
if(tab=="Devs")m.innerHTML=table(["Who","Key","Status","Expires","Grant"],S.devs.flatMap(d=>d.grants.map(g=>[e(d.who),`<code>${e(g.key)}</code>`,`<span class="${g.status=="active"?"allow":"muted"}">${e(g.status)}</span>`,when(g.exp),`<code>${e(g.grant)}</code>`])));
if(tab=="Rules")m.innerHTML=table(["Key","Rule","Effect","For","Matches","By","Expires"],S.rules.map(r=>[`<code>${e(r.key)}</code>`,`<b>${e(r.name)}</b>`,`<span class="${r.effect=="allow"?"allow":"deny"}">${e(r.effect)}</span>`,e(r.who),e(r.match),e(r.created_by),when(r.expires)||"<span class=muted>never</span>"]));
if(tab=="Calls"){m.innerHTML=`<div class="bar"><input id="f" placeholder="filter: who, key, path, rule" oninput="draw2()"><span class="muted">${S.calls.length} calls in the last 24 h</span></div><div id="c"></div>`;draw2()}}
function draw2(){const q=(document.getElementById("f")||{}).value||"";const rows=S.calls.filter(c=>!q||JSON.stringify(c).toLowerCase().includes(q.toLowerCase()));
document.getElementById("c").innerHTML=table(["Time","Who","Key","Call","Status","Decision","Rule","Params (names)"],rows.map(c=>[when(c.ts),e(c.who)+(c.via?` <span class=muted>via ${e(c.via)}</span>`:""),`<code>${e(c.key)}</code>`,`<code>${e(c.method)} ${e(c.path_tpl||"?")}</code><div class=muted>${e(c.host)}</div>`,e(c.status),`<span class="${e(c.decision)}">${e(c.decision)}</span>`,e(c.rule||""),e((c.params||[]).join(", "))]))}
fetch("/_lp/ui/api/state",{credentials:"same-origin"}).then(r=>r.json()).then(d=>{S=d;draw()}).catch(()=>{document.getElementById("main").innerHTML='<div class="empty">Could not read keyd. Run <code>logicpacks ui</code> again.</div>'});
tabs();
</script></body></html>
"""
