// LogicPacks key host as a Cloudflare Worker in the OWNER's own account (lp keys host cloudflare KEY).
// Same relay protocol as keyd (POST /v1/relay with a registry-signed ticket, v1 JSON answer), same checks:
// ticket signature + owner + expiry, grant (owner-signed invite when adopted), revocation at the registry, key's allowed
// hosts, one placeholder per call, spend/quota caps (Durable Object counters), response scrubbing, call log (metadata).
// Key values are Worker secrets (LPKEY_<NAME>) set by the owner's lp straight into their account: LogicPacks never sees them.
// Endpoint rules (lp overlay) are NOT evaluated here: lp refuses to put a key that has rules on a Worker.

const enc = new TextEncoder();
const dec = new TextDecoder();

function b64urlToBytes(s) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4) s += "=";
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}
function bytesToB64(b) {
  let s = "";
  for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
  return btoa(s);
}
function json(code, obj, extra) {
  return new Response(JSON.stringify(obj), { status: code, headers: Object.assign({ "Content-Type": "application/json" }, extra || {}) });
}
async function ed25519Verify(pubB64, msgBytes, sigBytes) {
  try {
    const key = await crypto.subtle.importKey("raw", b64urlToBytes(pubB64), { name: "Ed25519" }, false, ["verify"]);
    return await crypto.subtle.verify({ name: "Ed25519" }, key, sigBytes, msgBytes);
  } catch (e) {
    return false;
  }
}
async function sha256hex(bytes) {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(d).map((x) => x.toString(16).padStart(2, "0")).join("");
}
// Python json.dumps(obj, sort_keys=True, separators=(",", ":")) for flat objects of strings/ints
function canon(obj) {
  return "{" + Object.keys(obj).sort().map((k) => JSON.stringify(k) + ":" + JSON.stringify(obj[k])).join(",") + "}";
}
// the same rule as keyd.wide_host: a pattern that matches hosts nobody chose ("*", "*.*", ".", "*.com", "*com", "api.*") never matches
const PUBLIC_SUFFIX2 = new Set([
  "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp",
  "com.br", "com.cn", "com.mx", "co.in", "co.za", "com.tr", "com.sg", "com.hk", "github.io",
  "pages.dev", "workers.dev", "vercel.app", "netlify.app", "herokuapp.com", "appspot.com", "cloudfront.net", "azurewebsites.net"]);
function wideHost(p) {
  p = String(p == null ? "" : p).trim().toLowerCase().split(":")[0];
  if (!p.replace(/[*?.\[\]!-]/g, "")) return true;
  const i = Math.max(p.lastIndexOf("*"), p.lastIndexOf("?"), p.lastIndexOf("]"));
  if (i < 0) return false;
  const tail = p.slice(i + 1), labels = tail.split(".").filter((x) => x);
  return !tail.startsWith(".") || labels.length < 2 || PUBLIC_SUFFIX2.has(labels.join("."));
}
function hostAllowed(host, pats) {
  host = (host || "").toLowerCase().split(":")[0];
  if (!host) return false;
  for (let p of pats || []) {
    if (typeof p !== "string" || wideHost(p)) continue;
    p = p.toLowerCase().split(":")[0];
    if (host === p) return true;
    const re = new RegExp("^" + p.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".") + "$");
    if (re.test(host)) return true;
  }
  return false;
}
function replaceBytes(hay, needle, repl) {
  if (!needle.length) return hay;
  const out = [];
  let i = 0, last = 0;
  while (i <= hay.length - needle.length) {
    let ok = true;
    for (let j = 0; j < needle.length; j++) if (hay[i + j] !== needle[j]) { ok = false; break; }
    if (ok) { out.push(hay.subarray(last, i), repl); i += needle.length; last = i; } else i++;
  }
  if (!out.length) return hay;
  out.push(hay.subarray(last));
  const n = out.reduce((a, b) => a + b.length, 0);
  const r = new Uint8Array(n);
  let o = 0;
  for (const b of out) { r.set(b, o); o += b.length; }
  return r;
}
function scrubBytes(b, value, ph) {
  const p = enc.encode(ph);
  for (const form of [value, encodeURIComponent(value), btoa(value)]) if (form.length >= 4) b = replaceBytes(b, enc.encode(form), p);
  return b;
}
function scrubStr(s, value, ph) {
  for (const form of [value, encodeURIComponent(value), btoa(value)]) if (form.length >= 4) s = s.split(form).join(ph);
  return s;
}

// ---------------------------------------------------------------- pricing (same table as lp/caps_pricing.json)
function hostEntry(P, host) {
  host = (host || "").toLowerCase();
  const llm = (P && P.llm) || {};
  if (llm[host]) return llm[host];
  for (const h of Object.keys(llm)) if (host.endsWith("." + h)) return llm[h];
  return null;
}
function modelPrice(P, host, model) {
  const e = hostEntry(P, host);
  if (!e) return null;
  const m = (model || "").toLowerCase();
  const ms = e.models || {};
  if (ms[m]) return ms[m];
  let best = null;
  for (const n of Object.keys(ms)) if (m.startsWith(n) && (!best || n.length > best.length)) best = n;
  return best ? ms[best] : e.default;
}
function textLen(x) {
  if (typeof x === "string") return x.length;
  if (Array.isArray(x)) return x.reduce((a, i) => a + textLen(i), 0);
  if (x && typeof x === "object") return Object.keys(x).filter((k) => !["image_url", "source", "data"].includes(k)).reduce((a, k) => a + textLen(x[k]), 0);
  return 0;
}
function globMatch(pat, s) {
  return new RegExp("^" + pat.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*") + "$").test(s);
}
function preCost(P, doc, method, url, ctype, bodyBytes) {
  if (doc && doc.price_per_call) return Number(doc.price_per_call);
  const u = new URL(url);
  let fixed = 0;
  for (const r of (P && P.per_call) || []) {
    if (r.host !== u.hostname || (r.method || "POST") !== method || !globMatch(r.path, u.pathname)) continue;
    if (r.pct_of) {
      let amt = 0;
      const t = dec.decode(bodyBytes);
      try {
        amt = ctype.includes("json") ? Number(JSON.parse(t)[r.pct_of]) : Number(new URLSearchParams(t).get(r.pct_of));
      } catch (e) {}
      fixed = ((amt || 0) / (r.minor_units || 1)) * r.pct / 100 + (r.fixed || 0);
    } else fixed = r.usd;
    break;
  }
  let est = 0;
  if (method === "POST" && hostEntry(P, u.hostname)) {
    try {
      const d = JSON.parse(dec.decode(bodyBytes));
      const pr = modelPrice(P, u.hostname, d.model);
      if (pr) est = ((textLen(d.messages) + textLen(d.system) + textLen(d.input) + textLen(d.prompt)) / 4) * pr.in / 1e6;
    } catch (e) {}
  }
  return { fixed, est };
}
function usageCost(P, host, u, model) {
  const pr = modelPrice(P, host, model);
  if (!pr || !u) return 0;
  const pin = pr.in, pout = pr.out, pcr = pr.cache_read ?? pin * 0.1, pcw = pr.cache_write ?? pin * 1.25;
  if ("prompt_tokens" in u || "completion_tokens" in u) {
    const cached = (u.prompt_tokens_details && u.prompt_tokens_details.cached_tokens) || 0;
    return (((u.prompt_tokens || 0) - cached) * pin + cached * pcr + (u.completion_tokens || 0) * pout) / 1e6;
  }
  let tin = u.input_tokens || 0, cr = u.cache_read_input_tokens || 0;
  if (u.input_tokens_details) { cr = u.input_tokens_details.cached_tokens || 0; tin -= cr; }
  return (tin * pin + (u.output_tokens || 0) * pout + cr * pcr + (u.cache_creation_input_tokens || 0) * pcw) / 1e6;
}
function responseCost(P, host, text, model) {
  if (!hostEntry(P, host)) return 0;
  try {
    const d = JSON.parse(text);
    if (d.usage) return usageCost(P, host, d.usage, model || d.model);
  } catch (e) {}
  let ain = null, aout = null, oa = null, m = model;
  for (const line of text.split("\n")) {
    if (!line.startsWith("data:")) continue;
    let d;
    try { d = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
    m = m || d.model || (d.message && d.message.model);
    if (d.type === "message_start") ain = (d.message && d.message.usage) || {};
    else if (d.type === "message_delta" && d.usage) aout = d.usage;
    else if (d.type === "response.completed") oa = d.response && d.response.usage;
    else if (d.usage) oa = d.usage;
  }
  if (ain || aout) return usageCost(P, host, Object.assign({}, ain || {}, aout ? { output_tokens: aout.output_tokens } : {}), m);
  if (oa) return usageCost(P, host, oa, m);
  return 0;
}

// ---------------------------------------------------------------- caps + call log: one Durable Object (SQLite)
function periodKeys(now) {
  const d = new Date(now * 1000);
  const p = (x) => String(x).padStart(2, "0");
  return { day: `d:${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())}`, month: `m:${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}` };
}
function resetsAt(period, now) {
  const d = new Date(now * 1000);
  return period === "day" ? Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1) / 1000 : Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1) / 1000;
}

export class Ledger {
  constructor(state) {
    this.sql = state.storage.sql;
    this.sql.exec("create table if not exists usage(k text, who text, pk text, n integer, usd real, primary key(k, who, pk))");
    this.sql.exec("create table if not exists calls(ts real, row text)");
    this.sql.exec("create table if not exists events(ts real, row text)");
  }
  get(k, who, pk) {
    const r = this.sql.exec("select n, usd from usage where k=? and who=? and pk=?", k, who, pk).toArray()[0];
    return r || { n: 0, usd: 0 };
  }
  add(k, who, pks, n, usd) {
    for (const pk of pks) {
      const c = this.get(k, who, pk);
      this.sql.exec("insert or replace into usage values(?,?,?,?,?)", k, who, pk, Math.max(0, c.n + n), Math.max(0, c.usd + usd));
    }
  }
  async fetch(req) {
    const u = new URL(req.url);
    const b = req.method === "POST" ? await req.json() : {};
    if (u.pathname === "/check") {
      const pks = periodKeys(b.now);
      for (const [r, cw] of b.rules) {
        const c = this.get(b.key, cw, pks[r.period]);
        let kind = null;
        if (r.requests != null && c.n + 1 > r.requests) kind = "requests";
        else if (r.usd != null && (c.usd >= r.usd || c.usd + b.pre > r.usd)) kind = "usd";
        if (kind) {
          const ev = { ts: b.now, key: b.key, who: b.who, rule: r.id, kind, period: r.period, used: kind === "usd" ? c.usd : c.n, limit: kind === "usd" ? r.usd : r.requests };
          this.sql.exec("insert into events values(?,?)", b.now, JSON.stringify(ev));
          return json(200, { allowed: false, ev });
        }
      }
      const counters = [...new Set(b.rules.map((x) => x[1]).concat([b.who]))];
      for (const cw of counters) this.add(b.key, cw, Object.values(pks), 1, b.fixed);
      return json(200, { allowed: true, counters, pks: Object.values(pks) });
    }
    if (u.pathname === "/settle") {
      for (const cw of b.counters) this.add(b.key, cw, b.pks, b.n || 0, b.usd || 0);
      return json(200, { ok: true });
    }
    if (u.pathname === "/log") {
      this.sql.exec("insert into calls values(?,?)", b.ts, JSON.stringify(b));
      this.sql.exec("delete from calls where ts < ?", b.ts - 90 * 86400);
      return json(200, { ok: true });
    }
    if (u.pathname === "/read") {
      const since = Number(u.searchParams.get("since") || 0);
      const calls = this.sql.exec("select row from calls where ts > ? order by ts limit 5000", since).toArray().map((r) => JSON.parse(r.row));
      const events = this.sql.exec("select row from events where ts > ? order by ts", since).toArray().map((r) => JSON.parse(r.row));
      return json(200, { calls, cap_events: events });
    }
    return json(404, { error: "no" });
  }
}

// ---------------------------------------------------------------- grants
const statusCache = new Map();
async function registryGrant(cfg, gid) {
  const hit = statusCache.get(gid);
  if (hit && Date.now() - hit[0] < 15000) return hit[1];
  let g;
  try {
    const r = await fetch(cfg.registry + "/v1/grants/" + encodeURIComponent(gid) + "/status", { headers: { "User-Agent": "lp-keyhost-worker/1" } });
    g = r.status === 200 ? await r.json() : { _error: r.status };
  } catch (e) {
    g = { _error: "unreachable" };
  }
  statusCache.set(gid, [Date.now(), g]);
  return g;
}
async function ownerSigned(cfg, payloadBytes, sigB64) {
  for (const p of cfg.owner_pubs || []) if (await ed25519Verify(p, payloadBytes, b64urlToBytes(sigB64))) return true;
  return false;
}
async function findGrant(cfg, gid) {
  let g = (cfg.grants || {})[gid];
  if (!g) {
    // adopted only with the owner's signature on the invite (same rule as keyd on the laptop)
    const r = await registryGrant(cfg, gid);
    if (!r || r._error || r.revoked || !r.invite || !r.owner_sig || r.owner !== cfg.owner || !(cfg.keys || {})[r.key]) return null;
    const msg = enc.encode(canon({ v: 1, invite: r.invite, kind: "key", key: r.key, to: r.grantee, ttl: Number(r.invite_ttl) }));
    if (!(await ownerSigned(cfg, msg, r.owner_sig))) return null;
    if (r.exp > r.created + Number(r.invite_ttl) + 120) return null;
    g = { key: r.key, grantee: r.grantee, exp: r.exp, pack: r.pack, space: r.space };
  }
  return g;
}
async function revoked(cfg, gid) {
  if ((cfg.revoked || []).includes(gid)) return true;
  const r = await registryGrant(cfg, gid);
  if (r._error) return r._error === 404;
  return !!r.revoked;
}

// ---------------------------------------------------------------- relay
async function relay(env, cfg, data, ctx) {
  const now = Date.now() / 1000;
  const t = String(data.ticket || "");
  const dot = t.indexOf(".");
  if (dot < 0 || !(await ed25519Verify(cfg.registry_pub, enc.encode(t.slice(0, dot)), b64urlToBytes(t.slice(dot + 1))))) return json(403, { error: "bad ticket signature" });
  const claims = JSON.parse(dec.decode(b64urlToBytes(t.slice(0, dot))));
  if (claims.owner !== cfg.owner) return json(403, { error: "ticket is for another owner" });
  const g = await findGrant(cfg, claims.grant);
  if (!g || g.revoked) return json(403, { error: "grant revoked or unknown on the owner's key host" });
  if (g.exp <= now) return json(403, { error: "grant expired" });
  if (claims.exp <= now) return json(403, { error: "ticket expired" });
  if (g.grantee !== claims.grantee || g.key !== claims.key) return json(403, { error: "ticket does not match the grant" });
  if (g.pack && claims.pack !== g.pack) return json(403, { error: "grant is limited to pack " + g.pack });
  if (await revoked(cfg, claims.grant)) return json(403, { error: "grant revoked" });
  const name = claims.key;
  const m = (cfg.keys || {})[name];
  const value = env["LPKEY_" + name];
  if (!m || !value) return json(410, { error: "key " + name + " no longer exists" });
  let url;
  try { url = new URL(data.url); } catch (e) { return json(400, { error: "bad url" }); }
  if (!["http:", "https:"].includes(url.protocol)) return json(400, { error: "bad url" });
  // a sealed key never goes out in cleartext (r4-packs-keyd-swaps-into-plain-http); this host has no loopback to allow
  if (url.protocol !== "https:") return json(403, { error: "the sealed key " + name + " goes only over https, never in a plain http:// request. Nothing was sent.", code: "https_only" });
  if (!hostAllowed(url.hostname, m.hosts)) return json(403, { error: "host " + url.hostname + " not allowed for " + name });
  if (m.packs && m.packs.length && !m.packs.includes(claims.pack)) return json(403, { error: "pack not allowed for " + name });
  let body = b64urlToBytes((data.body || "").replace(/=+$/, ""));
  const headers = (data.headers || []).map(([k, v]) => [k, v]);
  const all = data.url + "\n" + headers.map((h) => h[1]).join("\n") + "\n" + dec.decode(body);
  const phs = new Set(all.match(/lp_sealed_[a-z0-9]{12,40}/g) || []);
  phs.delete(m.placeholder);
  if (phs.size) return json(403, { error: "request carries placeholders the ticket does not cover" });
  const who = "@" + String(claims.grantee).replace(/^@/, "").toLowerCase();
  const method = String(data.method || "GET").toUpperCase();
  const ctype = (headers.find((h) => h[0].toLowerCase() === "content-type") || ["", ""])[1].toLowerCase();
  // caps
  const doc = (cfg.caps || {})[name];
  const ledger = env.LEDGER.get(env.LEDGER.idFromName("ledger"));
  let ticket = null;
  if (doc) {
    const rules = [];
    for (const r of doc.rules || []) {
      if (r.who === "total") rules.push([r, "total"]);
      else if ((r.who === "*" && who !== "self") || r.who === who) rules.push([r, who]);
    }
    const pre = preCost(cfg.pricing, doc, method, data.url, ctype, body);
    const fixed = typeof pre === "number" ? pre : pre.fixed;
    const est = typeof pre === "number" ? 0 : pre.est;
    const res = await (await ledger.fetch("https://l/check", { method: "POST", body: JSON.stringify({ key: name, who, rules, now, pre: fixed + est, fixed }) })).json();
    if (!res.allowed) {
      const ev = res.ev;
      const resets = new Date(resetsAt(ev.period, now) * 1000).toISOString().replace(/\.\d+Z$/, "Z");
      const msg = ev.kind === "requests"
        ? `cap ${ev.rule} reached: ${ev.used} of ${ev.limit} requests this ${ev.period} used by ${who} with ${name}`
        : `cap ${ev.rule} reached: about $${Number(ev.used).toFixed(4)} of the $${Number(ev.limit).toFixed(2)} ${ev.period}ly budget used by ${who} with ${name}`;
      return json(429, { error: { type: "logicpacks_cap_reached", code: "cap_reached", rule: ev.rule, message: "LogicPacks: " + msg, retry: false,
        next_step: `Do not retry: this is a hard cap, not a rate limit. It resets at ${resets}. To go on now, ask @${cfg.owner} to raise it (lp keys cap ${name} ${who} --${ev.kind === "usd" ? "usd" : "requests"} <higher>).`,
        key: name, who, period: ev.period, used: ev.used, limit: ev.limit, unit: ev.kind === "usd" ? "usd" : "requests", resets_at: resets } },
        { "X-LogicPacks-Rule": ev.rule, "X-LogicPacks-Decision": "cap-reached" });
    }
    ticket = { counters: res.counters, pks: res.pks, fixed };
  }
  // inject
  const urlStr = data.url.split(m.placeholder).join(encodeURIComponent(value));
  const h2 = new Headers();
  for (const [k, v] of headers) {
    if (["host", "content-length", "connection", "accept-encoding", "proxy-authorization", "transfer-encoding"].includes(k.toLowerCase())) continue;
    h2.append(k, v.split(m.placeholder).join(value));
  }
  h2.set("Accept-Encoding", "identity");
  body = replaceBytes(body, enc.encode(m.placeholder), enc.encode(value));
  const t0 = Date.now();
  let resp;
  try {
    resp = await fetch(urlStr, { method, headers: h2, body: ["GET", "HEAD"].includes(method) ? undefined : body, redirect: "manual" });
  } catch (e) {
    if (ticket) await ledger.fetch("https://l/settle", { method: "POST", body: JSON.stringify({ key: name, counters: ticket.counters, pks: ticket.pks, n: -1, usd: -ticket.fixed }) });
    return json(502, { error: "upstream unreachable" });
  }
  // The Workers runtime hands a body with ONE gzip or br coding over decoded (arrayBuffer; checked in wrangler dev); any
  // other content coding, or stacked codings ("gzip, gzip": only one layer comes off), would reach the scrub below still
  // encoded and could carry the value past it, so it is refused (same rule as keyd).
  const codings = (resp.headers.get("content-encoding") || "").toLowerCase().split(",").map((t) => t.trim()).filter((t) => t && t !== "identity");
  const badCoding = codings.length > 1 ? codings.join(", ") : codings.find((t) => !["gzip", "x-gzip", "br"].includes(t));
  let rb = badCoding ? new Uint8Array(0) : new Uint8Array(await resp.arrayBuffer());
  if (!badCoding && codings.length && rb.length > 2 && rb[0] === 0x1f && rb[1] === 0x8b) {
    try { rb = new Uint8Array(await new Response(new Blob([rb]).stream().pipeThrough(new DecompressionStream("gzip"))).arrayBuffer()); }
    catch (e) { rb = null; }
  }
  if (badCoding || rb === null) {
    return json(200, { status: 502, reason: "Bad Gateway", headers: [["Content-Type", "application/json"], ["X-LogicPacks-Rule", "encoded-response"]],
      body: bytesToB64(enc.encode(JSON.stringify({ error: { type: "logicpacks_keyd", code: "encoded_response",
        message: `LogicPacks key host: ${url.hostname} answered with an encoded body (${badCoding || "gzip"}) that cannot be checked for your key, so it was not passed on.` } }))) });
  }
  if (ticket) {
    let extra = responseCost(cfg.pricing, url.hostname, dec.decode(rb), null);
    if (!(resp.status >= 200 && resp.status < 300)) extra -= ticket.fixed;
    if (extra) await ledger.fetch("https://l/settle", { method: "POST", body: JSON.stringify({ key: name, counters: ticket.counters, pks: ticket.pks, usd: extra }) });
  }
  rb = scrubBytes(rb, value, m.placeholder);
  const rh = [];
  resp.headers.forEach((v, k) => { if (!["content-encoding", "content-length"].includes(k.toLowerCase())) rh.push([k, scrubStr(v, value, m.placeholder)]); });
  ctx.waitUntil(ledger.fetch("https://l/log", { method: "POST", body: JSON.stringify({ ts: now, key: name, grant: claims.grant, who, via: "cloudflare",
    method, host: url.hostname.toLowerCase(), path_tpl: null, params: [], status: resp.status, req_bytes: body.length, resp_bytes: rb.length,
    ms: Date.now() - t0, decision: "allow", rule: null }) }));
  return json(200, { status: resp.status, reason: resp.statusText || "", headers: rh, body: bytesToB64(rb) });
}

async function ownerRequest(cfg, req, bodyBytes) {
  const u = new URL(req.url);
  const who = (req.headers.get("X-LP-User") || "").replace(/^@/, "").toLowerCase();
  const ts = req.headers.get("X-LP-Time") || "", sig = req.headers.get("X-LP-Sig") || "";
  if (who !== cfg.owner || Math.abs(Date.now() / 1000 - Number(ts)) > 300) return false;
  const payload = enc.encode(`${req.method.toUpperCase()}\n${u.pathname}${u.search}\n${ts}\n${await sha256hex(bodyBytes)}`);
  return ownerSigned(cfg, payload, sig);
}

export default {
  async fetch(req, env, ctx) {
    let cfg;
    try { cfg = JSON.parse(env.LP_CONFIG || "{}"); } catch (e) { cfg = {}; }
    const u = new URL(req.url);
    if (u.pathname === "/v1/health" || u.pathname === "/v1/host/info")
      return json(200, { ok: true, service: "lp-keyhost", mode: "cloudflare", owner: cfg.owner || null, host_id: cfg.host_id || null, x_pub: null, version: cfg.version || null });
    const bodyBytes = new Uint8Array(await req.arrayBuffer());
    if (u.pathname.startsWith("/v1/relay") && req.method === "POST") {
      let data;
      try { data = JSON.parse(dec.decode(bodyBytes)); } catch (e) { return json(400, { error: "bad json" }); }
      return relay(env, cfg, data, ctx);
    }
    if (u.pathname === "/v1/host/log" || u.pathname === "/v1/host/status") {
      if (!(await ownerRequest(cfg, req, bodyBytes))) return json(403, { error: "owner signature required" });
      const ledger = env.LEDGER.get(env.LEDGER.idFromName("ledger"));
      if (u.pathname === "/v1/host/log") return ledger.fetch("https://l/read?since=" + (u.searchParams.get("since") || "0"));
      return json(200, { owner: cfg.owner, host_id: cfg.host_id, mode: "cloudflare", keys: Object.keys(cfg.keys || {}).filter((k) => env["LPKEY_" + k]),
        grants: Object.entries(cfg.grants || {}).map(([id, g]) => ({ id, key: g.key, grantee: g.grantee, state: g.revoked ? "revoked" : g.exp <= Date.now() / 1000 ? "expired" : "active" })) });
    }
    return json(404, { error: "not found" });
  },
};
