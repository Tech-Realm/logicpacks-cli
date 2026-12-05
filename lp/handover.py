"""`logicpacks handover push <link#k=...> [paths...]`: send a repo's private parts to a converter draft without LogicPacks
ever seeing a key value or a plaintext byte.

On this machine: secrets found in the files and secret values in --env files are stored in the LOCAL vault (use-only keys,
shareable later with `logicpacks share NAME @dev`) and replaced by ${NAME} in the copies; every file is then encrypted
with the content key from the link's #k= fragment (never sent to the server). The server receives key NAMES, file paths
and LPE2 (AES-256-GCM) ciphertext only.
"""
import base64
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, e2e, util
from .util import LpError

SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".lp-mock", ".logicpacks"}
NAME_RX = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
CHUNK = 6 * 1024 * 1024


def parse_link(link):
    base, _, frag = link.strip().partition("#")
    m = re.search(r"(?:^|&)k=([A-Za-z0-9_\-]+)", frag)
    if not m:
        raise LpError("the handover link needs its #k=<content key> fragment (copy it again from the converter page)")
    ck = base64.urlsafe_b64decode(m.group(1) + "=" * (-len(m.group(1)) % 4))
    if len(ck) != 32 or "/h/" not in base:
        raise LpError("not a handover link")
    return base, ck


def _send(method, url, body=None, raw=None, headers=None):
    from . import client, ed25519
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
    h = {"Content-Type": "application/json" if raw is None else "application/octet-stream", "User-Agent": "lp/%s" % __version__}
    h.update(headers or {})
    path = urllib.parse.urlsplit(url)
    if client.have_identity():   # signed: the draft learns the owner's handle (needed so devs can accept your key shares)
        hd, sk, _ = client.identity()
        ts = str(int(time.time()))
        rp = path.path + ("?" + path.query if path.query else "")
        h.update({"X-LP-User": hd, "X-LP-Time": ts, "X-LP-Sig": client.b64e(ed25519.sign(sk, client.signing_payload(method, rp, ts, data)))})
    req = urllib.request.Request(url, data=data if method != "GET" else None, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error")
        except Exception:
            msg = e.reason
        raise LpError("handover %s: %s %s" % (method, e.code, msg))



def _name_for(text, start, rule, taken):
    pre = text[max(0, start - 80):start]
    m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*[:=]\s*['\"]?$", pre)
    n = None
    if m:
        n = re.sub(r"[^A-Z0-9_]", "_", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", m.group(1)).upper()).strip("_")
    if not n or not NAME_RX.match(n):
        n = "FOUND_%s" % re.sub(r"[^A-Z0-9]", "_", rule.upper())
    base, i = n, 2
    while n in taken:
        n, i = "%s_%d" % (base, i), i + 1
    return n


def _store_local(name, value, vault_meta, v):
    from . import keycmds, scan
    m = {"placeholder": (vault_meta.get(name) or {}).get("placeholder") or "lp_sealed_" + secrets.token_hex(10),
         "hint": scan.mask(value), "provider": None, "hosts": [], "packs": [], "rate": 0, "created": util.now()}
    v.put(name, value, m)
    vault_meta[name] = m
    try:
        keycmds.sync_key(name, m)   # name + "…***" + policy only
    except Exception:
        pass


def scrub_text(text, path, v, meta, by_value, moved):
    """Move secrets in text into the local vault; return text with ${NAME} in their place."""
    from . import scan
    out, last = [], 0
    for s, e, rule, val in _spans(text):
        n = by_value.get(val)
        if not n:
            n = _name_for(text, s, rule, set(by_value.values()))
            if n in meta and v.get(n) != val:   # a different key already has this name here
                n = _name_for(text, s, rule, set(meta) | set(by_value.values()))
            _store_local(n, val, meta, v)
            by_value[val] = n
        moved.append({"key": n, "file": path, "line": text.count("\n", 0, s) + 1, "masked": scan.mask(val)})
        out.append(text[last:s])
        out.append("${%s}" % n)
        last = e
    out.append(text[last:])
    return "".join(out)


def _spans(text):
    from . import scan
    res = []
    for ln_start, line in _lines(text):
        if scan.ALLOW_MARK in line:
            continue
        taken = []
        for rid, rx in scan.COMPILED:
            for m in rx.finditer(line):
                g = 1 if (m.groups() and m.group(1)) else 0
                val = m.group(g)
                if rid in ("generic-assignment", "bearer-header", "url-credentials"):
                    if not scan._looks_generic_secret(val):
                        continue
                elif scan.ALLOW_VALUE.match(val):
                    continue
                s, e = m.span(g)
                if rid == "private-key":
                    mm = re.compile(r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----").search(text, ln_start + s)
                    e = (mm.end() if mm else len(text)) - ln_start
                if any(a < e and s < b for a, b in taken):
                    continue
                taken.append((s, e))
                res.append((ln_start + s, ln_start + e, rid, text[ln_start + s:ln_start + e]))
    res.sort()
    merged = []
    for x in res:
        if merged and x[0] < merged[-1][1]:
            continue
        merged.append(x)
    return merged


def _lines(text):
    pos = 0
    for line in text.split("\n"):
        yield pos, line
        pos += len(line) + 1


def env_to_local(text, path, v, meta, by_value, moved, names):
    """.env: secret values -> local vault (${NAME} left in the copy); plain config stays (encrypted with the rest)."""
    from . import scan
    out = []
    for line in text.splitlines():
        m = re.match(r"^\s*(export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if not m or line.lstrip().startswith("#"):
            out.append(line)
            continue
        n, val = m.group(2).upper(), m.group(3).strip().strip("'\"")
        secretish = bool(val) and (re.search(r"KEY|SECRET|TOKEN|PASSWORD|PASS|PWD|CREDENTIAL|PRIVATE|DSN|_URL$", n) and len(val) >= 8
                                   or scan.contains_secret("%s=%s" % (n, val)) or (len(val) >= 16 and scan._looks_generic_secret(val)))
        if secretish and not re.match(r"^(https?://)?(localhost|127\.0\.0\.1)", val):
            if by_value.get(val):
                n2 = by_value[val]
            else:
                n2 = n if NAME_RX.match(n) and (n not in meta or v.get(n) == val) else _name_for(line, len(line), "env", set(meta) | {n})
                _store_local(n2, val, meta, v)
                by_value[val] = n2
            names.add(n2)
            moved.append({"key": n2, "file": path, "line": 0, "masked": scan.mask(val)})
            out.append("%s=${%s}" % (n, n2))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def collect(paths):
    for p in paths:
        p = os.path.expanduser(p)
        if os.path.isdir(p):
            for d, dirs, files in os.walk(p):
                dirs[:] = [x for x in dirs if x not in SKIP]
                for f in files:
                    full = os.path.join(d, f)
                    if not os.path.islink(full):
                        yield full, os.path.relpath(full, os.path.dirname(os.path.abspath(p)))
        elif os.path.isfile(p):
            yield p, os.path.basename(p)
        else:
            raise LpError("no such file: %s" % p)


def kind_of(rel):
    b = rel.lower()
    if b.endswith((".log",)) or "/logs/" in b or b.startswith("logs/"):
        return "log"
    if b.endswith((".sql", ".prisma", ".graphql")) or "schema" in b:
        return "schema"
    if b.endswith((".csv", ".jsonl", ".parquet")) or "sample" in b or "fixture" in b:
        return "sample"
    if b.endswith((".md", ".txt", ".rst")):
        return "doc"
    if os.path.basename(b).startswith(".env"):
        return "env-config"
    return "code"


def push(link, paths=(), env_files=(), details=None, keys=(), done=False):
    from . import vault
    base, ck = parse_link(link)
    info = _send("GET", base)
    v = vault.Vault()
    meta = v.meta()
    by_value, moved, names = {}, [], set()
    for k in keys:
        k = k.strip().upper()
        if not NAME_RX.match(k):
            raise LpError("key names are UPPER_SNAKE: %s" % k)
        if k not in meta:
            raise LpError("%s is not in your local vault yet: logicpacks key add %s (hidden prompt), then push again" % (k, k))
        names.add(k)
    items = []
    for ef in env_files:
        with open(os.path.expanduser(ef), encoding="utf-8", errors="replace") as f:
            txt = env_to_local(f.read(), os.path.basename(ef), v, meta, by_value, moved, names)
        items.append(("env/" + os.path.basename(ef), "env-config", txt.encode()))
    for full, rel in collect(paths):
        with open(full, "rb") as f:
            data = f.read()
        if b"\x00" not in data[:8192]:
            try:
                txt = data.decode("utf-8")
                if os.path.basename(rel).startswith(".env") and not rel.endswith((".example", ".sample", ".template")):
                    txt = env_to_local(txt, rel, v, meta, by_value, moved, names)
                else:
                    txt = scrub_text(txt, rel, v, meta, by_value, moved)
                data = txt.encode()
            except UnicodeDecodeError:
                pass
        items.append((rel, kind_of(rel), data))
    if details:
        items.append(("details-for-the-dev.md", "details", details.encode()))
    names |= {m["key"] for m in moved}
    try:
        from . import keycmds
        keycmds._reload_keyd()
    except Exception:
        pass
    sent = []
    small = []
    for rel, kind, data in items:
        blob = e2e.encrypt(ck, data)
        if len(blob) > CHUNK:
            off = 0
            q = "path=%s&kind=%s&total=%d" % (urllib.parse.quote(rel), kind, len(blob))
            while off < len(blob):
                r = _send("PUT", "%s/upload?%s&offset=%d" % (base, q, off), raw=blob[off:off + CHUNK])
                off = r["received"]
            sent.append(rel)
        else:
            small.append({"path": rel, "kind": kind, "enc_b64": base64.b64encode(blob).decode()})
    batch, size = [], 0
    for it in small:
        if batch and size + len(it["enc_b64"]) > 9 * 1024 * 1024:
            _send("POST", base, {"items": batch})
            sent += [x["path"] for x in batch]
            batch, size = [], 0
        batch.append(it)
        size += len(it["enc_b64"])
    rep = _send("POST", base, {"keys": sorted(names), "items": batch,
                               "moved": [{"key": m["key"], "file": m["file"]} for m in moved], "done": bool(done)})
    sent += [x["path"] for x in batch]
    return {"repo": info.get("repo"), "keys": sorted(names), "files": sent, "moved": moved, "done": bool(rep.get("done")),
            "note": "LogicPacks received key names and ciphertext only; values stay in this machine's vault."}


def cmd_handover(a):
    r = push(a.link, a.paths or [], a.env or [], a.details, a.key or [], a.done)
    if a.json:
        print(json.dumps(r, indent=2))
        return 0
    print("Handover for %s: %d key name(s), %d encrypted file(s)%s" % (r["repo"], len(r["keys"]), len(r["files"]), " (closed)" if r["done"] else ""))
    for m in r["moved"]:
        print("  moved %s:%s %s -> local vault as %s" % (m["file"], m["line"] or "-", m["masked"], m["key"]))
    if r["keys"]:
        print("Keys stay on this machine. Share one with a dev: logicpacks share NAME @dev --ttl 7d")
    return 0
