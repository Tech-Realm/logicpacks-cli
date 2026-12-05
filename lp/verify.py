"""Verification levels: failing / untested -> automated (checks pass) -> human-reviewed (>=1 signed approve by a non-author).

A review is outcome/reviews/<version>-<reviewer>-<date>.yaml in the pack:
  pack, space, version, reviewer, date, verdict (approve|reject|needs-work), notes, evidence?, run, pubkey, sig
sig = ed25519 over the canonical JSON of every other field, made with the reviewer's lp identity key.
"""
import datetime
import json
import os
import re
import sys

from . import lint, packs, util, yamlish
from .util import LpError

VERDICTS = ("approve", "reject", "needs-work")
L2_RUNS = 3   # L2 = all checks passed L2_RUNS of L2_RUNS runs in a row (the website definition)
LEVELS = ("catalogued", "executed", "test-verified", "human-verified", "reproducible")
MIN_NOTES = 30
FIELDS = ("pack", "space", "version", "reviewer", "date", "verdict", "notes", "evidence", "run")
# reviews made since 1.0.5 also sign who reviewed (kind), how (single | grid) and exactly what they looked at (evidence_hash)
FIELDS2 = FIELDS + ("kind", "mode", "evidence_hash")
MODES = ("single", "grid")
COMPUTED = ("verification", "reliability", "cost", "evidence_hash")   # pack.yaml fields lp computes; never part of the hash


def canonical(rec):
    keys = FIELDS2 if any(rec.get(k) is not None for k in FIELDS2[len(FIELDS):]) else FIELDS
    return json.dumps({k: rec.get(k) for k in keys}, sort_keys=True, separators=(",", ":")).encode()


def authored_by(pack_dir):
    """`authored_by: agent:<name>` (written by an AI agent) or `human:@handle` / `@handle`; default: the author/owner."""
    pd = yamlish.load_file(os.path.join(pack_dir, "pack.yaml")) or {}
    a = str(pd.get("authored_by") or "").strip()
    if a:
        return a
    au = author_of(pack_dir)
    return ("human:@" + au.lstrip("@")) if au else ""


def human_author(pack_dir):
    """The human who wrote the content, or None when an agent wrote it. Self-review is about this person, not the owner."""
    a = authored_by(pack_dir)
    if a.startswith("agent:"):
        return None
    return a.split(":", 1)[-1].lstrip("@") or None


def evidence_hash(pack_dir):
    """SHA-256 of what a reviewer judges: spec, code, checks, fixtures, evidence files and pack.yaml (minus computed fields).
    Re-running checks does not change it; changing the pack's content or evidence does, and drops L3 back to L2."""
    import hashlib
    from .simple import _files
    h = hashlib.sha256()
    for p in _files(pack_dir):
        rel = os.path.relpath(p, pack_dir).replace(os.sep, "/")
        if rel == "outcome/results.json" or rel.startswith("outcome/reviews/") or rel in ("INDEX.md", ".lp-bundle.json"):
            continue
        if rel == "pack.yaml":
            d = yamlish.load_file(p) or {}
            data = json.dumps({k: v for k, v in d.items() if k not in COMPUTED}, sort_keys=True, default=str).encode()
        else:
            with open(p, "rb") as f:
                data = f.read()
        h.update(rel.encode() + b"\0" + hashlib.sha256(data).digest())
    return "sha256:" + h.hexdigest()


def author_of(pack_dir):
    pd = yamlish.load_file(os.path.join(pack_dir, "pack.yaml")) or {}
    if pd.get("author"):
        return str(pd["author"])
    from . import maintain
    root = maintain.pack_space_root(pack_dir)
    if root:
        sd = yamlish.load_file(os.path.join(root, "space.yaml")) or {}
        return str(sd.get("owner") or "")
    return ""


def load_reviews(pack_dir):
    d = os.path.join(pack_dir, "outcome", "reviews")
    out = []
    if not os.path.isdir(d):
        return out
    for f in sorted(os.listdir(d)):
        if f.endswith((".yaml", ".yml")):
            try:
                r = yamlish.load_file(os.path.join(d, f)) or {}
                r["_file"] = f
                out.append(r)
            except Exception:
                continue
    return out


def review_valid(r):
    from . import client, ed25519
    try:
        return ed25519.verify(client.b64d(r["pubkey"]), canonical(r), client.b64d(r["sig"]))
    except Exception:
        return False


def level(pack_dir, version=None):
    """Return dict(level, checks, approvals, reviews) for this pack version."""
    pd = yamlish.load_file(os.path.join(pack_dir, "pack.yaml")) or {}
    v = str(version or pd.get("version"))
    res = (util.load_json(os.path.join(pack_dir, "outcome", "results.json"), {}) or {}).get(v)
    author = author_of(pack_dir)
    human = human_author(pack_dir)
    eh = evidence_hash(pack_dir)
    revs = [r for r in load_reviews(pack_dir) if str(r.get("version")) == v]
    approvals, stale = [], []
    for r in revs:
        if not (r.get("verdict") == "approve" and r.get("reviewer") != human and (r.get("kind") or "human") == "human"
                and r.get("presence") and review_valid(r) and len(str(r.get("notes") or "").strip()) >= MIN_NOTES):
            continue
        if r.get("evidence_hash") and r["evidence_hash"] != eh:
            stale.append(r)   # the pack changed after this review: it no longer counts
            continue
        approvals.append(r)
    hist = (res or {}).get("history") or ([res] if res else [])
    ok_runs = [h for h in hist if h.get("ok")]
    streak = 0
    for h in reversed(hist):
        if not h.get("ok"):
            break
        streak += 1
    reproducible = len({h.get("inputs") for h in ok_runs}) >= 3 and len({h.get("env") for h in ok_runs}) >= 2
    if not res:
        n = 0
    elif not res.get("ok") or streak < L2_RUNS:
        n = 1   # ran, but not passed L2_RUNS of L2_RUNS in a row yet
    elif not approvals:
        n = 2
    elif not reproducible:
        n = 3
    else:
        n = 4
    return {"level": LEVELS[n], "n": n, "code": "L%d" % n, "name": LEVELS[n], "version": v, "checks": res,
            "approvals": [r["reviewer"] for r in approvals], "author": author, "authored_by": authored_by(pack_dir),
            "human_author": human, "evidence_hash": eh, "stale_reviews": [r["reviewer"] for r in stale],
            "review_modes": sorted({r.get("mode") or "single" for r in approvals}), "reproducible": reproducible,
            "reliability": {"ok": len(ok_runs), "total": len(hist)}, "streak": streak,
            "next": None if n != 1 else ("checks failed: fix and run `logicpacks pack check`" if res and not res.get("ok") else
                                         "checks passed %d of %d runs needed for L2: run `logicpacks pack check --runs %d`"
                                         % (streak, L2_RUNS, L2_RUNS - streak)),
            "reviews": [{k: r.get(k) for k in ("reviewer", "date", "verdict", "notes", "run", "mode", "evidence_hash")} for r in revs]}


def queue():
    out = []
    from . import client
    reg_levels = {}
    for p in packs.local_packs():
        lv = level(p["path"])
        if lv["n"] == 2 and p["space"] not in reg_levels:
            reg_levels[p["space"]] = {}
            try:   # the registry is the source of truth for the published level (a review may already be recorded there)
                sp = client.Registry(timeout=8).get("/v1/spaces/" + p["space"], auth=client.have_identity())
                reg_levels[p["space"]] = {x.get("name"): (str(x.get("version")), x.get("verification")) for x in sp.get("packs") or []}
            except LpError:
                pass
        rv = reg_levels.get(p["space"], {}).get(p["name"])
        if lv["n"] == 2 and rv and rv[0] == lv["version"] and rv[1] in ("L3", "L4"):
            continue
        if lv["n"] == 2:
            out.append({"space": p["space"], "pack": p["name"], "version": lv["version"], "author": lv["author"],
                        "checks": "%d/%d on %s%s" % (lv["checks"]["passed"], lv["checks"]["total"], lv["checks"]["at"],
                                                    (" via " + lv["checks"]["route"]) if lv["checks"].get("route") else ""),
                        "run": lv["checks"].get("run"), "path": p["path"], "authored_by": lv["authored_by"],
                        "evidence_hash": lv["evidence_hash"], "stale_reviews": lv["stale_reviews"]})
    return out


def _resolve(ref):
    m = re.match(r"^(.+?)@(.+)$", ref or "")
    if not m:
        raise LpError("use <space/pack>@<version>, got %r" % ref)
    pdir = packs.resolve_pack(m.group(1))
    version = m.group(2)
    pd = yamlish.load_file(os.path.join(pdir, "pack.yaml")) or {}
    if str(pd.get("version")) != version:
        raise LpError("%s is at %s locally, not %s (lp space sync first)" % (m.group(1), pd.get("version"), version))
    return pdir, pd, version


def has_tty():
    if os.environ.get("LP_REVIEW_KIND") == "agent":
        return False
    try:
        with open("/dev/tty", "r+") if os.name != "nt" else open(os.devnull) as _:
            pass
        return os.name != "nt" or sys.stdin.isatty()
    except OSError:
        return sys.stdin.isatty()


def make_review(pdir, pd, version, verdict, notes, evidence=None, mode="single", expect_hash=None, ident=None, kind="human", save=True):
    """Build and sign one review record; save=True also writes its file (human reviews are saved only after the passkey)."""
    from . import client, ed25519, maintain, scan
    if verdict not in VERDICTS:
        raise LpError("verdict must be approve | reject | needs-work")
    if mode not in MODES:
        raise LpError("mode must be single | grid")
    notes = (notes or "").strip()
    if len(notes) < MIN_NOTES or len(set(notes.lower().split())) < 5:
        raise LpError("notes must say what you checked and what you saw (at least %d characters, 5 different words)" % MIN_NOTES)
    res = (util.load_json(os.path.join(pdir, "outcome", "results.json"), {}) or {}).get(version)
    if verdict == "approve" and not (res and res.get("ok")):
        raise LpError("approve needs passing automated checks for %s first (lp pack check)" % version)
    eh = evidence_hash(pdir)
    if expect_hash and expect_hash != eh:
        raise LpError("the pack changed since this evidence was shown (hash %s..., now %s...): review it again" % (expect_hash[:15], eh[:15]))
    handle, sk, pk = ident or client.identity()
    if not handle:
        raise LpError("lp login --handle <name> first (reviews are signed with your identity key)")
    if scan.find_secrets(notes + " " + (evidence or "")):
        raise LpError("notes/evidence contain a secret-looking value")
    root = maintain.pack_space_root(pdir)
    sd = (yamlish.load_file(os.path.join(root, "space.yaml")) or {}) if root else {}
    rec = {"pack": pd.get("name"), "space": sd.get("id"), "version": version, "reviewer": handle,
           "date": datetime.date.today().isoformat(), "verdict": verdict, "notes": notes, "evidence": evidence,
           "run": (res or {}).get("run"), "kind": kind, "mode": mode, "evidence_hash": eh}
    rec["pubkey"] = client.b64e(pk)
    rec["sig"] = client.b64e(ed25519.sign(sk, canonical(rec)))
    rec["_pdir"], rec["_root"] = pdir, root
    if save:
        save_review(rec)
    return rec


def save_review(rec, presence=None):
    pdir = rec["_pdir"]
    if presence:
        rec["presence"] = presence
    d = os.path.join(pdir, "outcome", "reviews")
    os.makedirs(d, exist_ok=True)
    fn = os.path.join(d, "%s-%s-%s.yaml" % (rec["version"], rec["reviewer"], datetime.datetime.now().strftime("%Y%m%d%H%M%S%f")))
    keep = FIELDS2 + ("pubkey", "sig") + (("presence",) if rec.get("presence") else ())
    with open(fn, "w", encoding="utf-8", newline="\n") as f:
        f.write(yamlish.dumps({k: rec[k] for k in keep}) + "\n")
    rec["_file"] = fn
    return rec


def submit(ref, verdict, notes, evidence=None):
    from . import client, maintain
    pdir, pd, version = _resolve(ref)
    # From a terminal, a review is the person's, and it is recorded only after they confirm it with their passkey (Touch ID,
    # Windows Hello, phone). An agent (no terminal, or LP_REVIEW_KIND=agent) records kind=agent: never human verification.
    kind = "human" if has_tty() else "agent"
    rec = make_review(pdir, pd, version, verdict, notes, evidence, kind=kind, save=(kind == "agent"))
    if kind == "human":
        pid = human_confirm([rec])
        client.Registry().post("/v1/reviews", dict({k: rec[k] for k in FIELDS2 + ("sig",)}, presence=pid))
        save_review(rec, presence=pid)
        synced = True
    else:
        try:
            client.Registry().post("/v1/reviews", {k: rec[k] for k in FIELDS2 + ("sig",)})
            synced = True
        except LpError as e:
            synced = str(e)
    lv = level(pdir)
    if rec["_root"]:
        maintain.docs_build(rec["_root"])
    own = rec["reviewer"] == lv["human_author"]
    return rec["_file"], lv, synced, own, rec["kind"]


def _say(msg):
    try:
        with open("/dev/tty", "w") as t:
            t.write(msg)
            return
    except OSError:
        pass
    sys.stderr.write(msg)


def human_confirm(recs):
    """The person confirms exactly these review records with their passkey on logicpacks.io (one Touch ID per batch).
    Returns the confirmation id the registry checks; raises when it is not confirmed in time (nothing is recorded)."""
    import time
    import webbrowser
    from . import client, webauthn
    digest = webauthn.review_digest([canonical(r) for r in recs])
    items = [{"pack": "%s/%s" % (r["space"], r["pack"]), "version": r["version"], "verdict": r["verdict"], "notes": r["notes"][:300],
              "evidence_hash": r["evidence_hash"]} for r in recs]
    reg = client.Registry()
    p = reg.post("/v1/presence", {"purpose": "review", "digest": digest, "items": items})
    n_ap = sum(1 for r in recs if r["verdict"] == "approve")
    _say("\nConfirm %d review(s) (%d approve) as @%s with your passkey (Touch ID / Windows Hello / phone)%s:\n  %s\n"
         "Waiting (Ctrl-C to cancel)...\n" % (len(recs), n_ap, recs[0]["reviewer"],
                                              "" if p.get("has_passkey") else "; first time, this also creates your passkey", p["url"]))
    if not os.environ.get("LP_NO_BROWSER"):
        try:
            webbrowser.open(p["url"])
        except Exception:
            pass
    deadline = time.time() + float(os.environ.get("LP_PRESENCE_TIMEOUT") or 600)
    while time.time() < deadline:
        st = reg.request("GET", "/v1/presence/" + p["id"], auth=True)
        if st.get("status") == "confirmed":
            _say("Confirmed with passkey %s.\n" % st.get("passkey"))
            return p["id"]
        time.sleep(1.5)
    raise LpError("not confirmed with your passkey in time; nothing recorded (agents cannot confirm human reviews)")


def cmd_passkey(a):
    import time
    import webbrowser
    from . import client
    reg = client.Registry()
    if a.action in (None, "ls"):
        ks = reg.request("GET", "/v1/passkeys", auth=True)["passkeys"]
        if a.json:
            print(json.dumps({"passkeys": ks}, indent=2))
            return 0
        if not ks:
            print("no passkey yet: your first human review creates one (or: logicpacks passkey add)")
        for k in ks:
            print("%s  %-20s added %s  last used %s" % (k["id"], k["name"], time.strftime("%Y-%m-%d", time.localtime(k["created"])),
                                                     time.strftime("%Y-%m-%d", time.localtime(k["last_used"])) if k["last_used"] else "never"))
        return 0
    if a.action == "rm" and not a.id:
        raise LpError("usage: logicpacks passkey rm <id>  (ids: logicpacks passkey ls)")
    p = reg.post("/v1/presence", {"purpose": "add" if a.action == "add" else "remove", "target": a.id or ""})
    _say("%s: open this and use %s passkey:\n  %s\n" % ("Add a passkey" if a.action == "add" else "Remove passkey " + a.id,
                                                       "the new device's" if not p.get("has_passkey") else "an existing", p["url"]))
    if not os.environ.get("LP_NO_BROWSER"):
        try:
            webbrowser.open(p["url"])
        except Exception:
            pass
    return 0


def apply_decisions(path, confirm=True):
    """decisions.json: {"mode": "grid", "notes": "<shared note, used when a decision has none>",
                        "decisions": [{"pack": "space/pack@version", "verdict": "approve|reject|needs-work",
                                       "notes": "...", "evidence_hash": "sha256:..."}]}"""
    from . import client, maintain
    d = util.load_json(path, None)
    if not isinstance(d, dict) or not isinstance(d.get("decisions"), list) or not d["decisions"]:
        raise LpError("%s: want {\"mode\": \"grid\", \"notes\": \"...\", \"decisions\": [{\"pack\": \"space/pack@ver\", "
                      "\"verdict\": \"approve\", \"evidence_hash\": \"sha256:...\"}]}" % path)
    mode = d.get("mode") or "grid"
    shared = d.get("notes") or ""
    decs = d["decisions"]
    for x in decs:
        if x.get("verdict") in ("reject", "needs-work") and len(str(x.get("notes") or "").strip()) < MIN_NOTES:
            raise LpError("%s: a %s needs its own reasons in notes (%d+ characters) so the owner can fix it"
                          % (x.get("pack"), x.get("verdict"), MIN_NOTES))
        if not x.get("evidence_hash"):
            raise LpError("%s: evidence_hash missing (from `lp review queue --json`): it proves what you looked at" % x.get("pack"))
    if not has_tty():
        raise LpError("lp review apply records HUMAN reviews: run it yourself in a terminal (you confirm with your passkey)")
    ident = client.identity()
    recs, errors, roots = [], [], set()
    for x in decs:
        try:
            pdir, pd, version = _resolve(x.get("pack"))
            rec = make_review(pdir, pd, version, x.get("verdict"), x.get("notes") or shared, x.get("evidence"), mode,
                              x.get("evidence_hash"), ident, save=False)
            recs.append(rec)
            if rec["_root"]:
                roots.add(rec["_root"])
        except LpError as e:
            errors.append({"pack": x.get("pack"), "error": str(e)})
    reg = None
    if recs:
        pid = human_confirm(recs)   # one passkey confirmation for the whole batch; it signs exactly these records
        reg = client.Registry().post("/v1/reviews/batch", {"presence": pid, "reviews": [{k: r[k] for k in FIELDS2 + ("sig",)} for r in recs]})
        for r, res in zip(recs, reg.get("results") or []):
            if res.get("ok"):
                save_review(r, presence=pid)
    for r in roots:
        maintain.docs_build(r)
    return {"recorded": len(recs), "errors": errors, "registry": reg,
            "approved": sum(1 for r in recs if r["verdict"] == "approve"), "mode": mode}


def cmd_review(a):
    t = a.target
    if t in (None, "proposals"):
        from . import maintain
        a.space = a.space_opt
        return maintain.cmd_review(a)
    if t == "queue":
        q = queue()
        if a.json:
            print(json.dumps({"queue": q}, indent=2))
            return 0
        if not q:
            print("nothing waiting: no pack has passing checks without a human review")
        for x in q:
            print("%-40s %-8s by %-12s checks %s" % ("%s/%s@%s" % (x["space"], x["pack"], x["version"]), "", x["author"] or "-", x["checks"]))
        return 0
    if t == "apply":
        if not a.file:
            raise LpError("usage: lp review apply decisions.json")
        r = apply_decisions(a.file)
        if a.json:
            print(json.dumps(r, indent=2))
        else:
            print("recorded %d review(s) (%d approve, mode %s)" % (r["recorded"], r["approved"], r["mode"]))
            for e in r["errors"]:
                print("  skipped %s: %s" % (e["pack"], e["error"]))
            reg = r["registry"] or {}
            print("registry: %s" % (reg["error"] if "error" in reg else "%d saved, %d count as human review" % (reg.get("saved", 0), reg.get("counted", 0))))
        return 0 if not r["errors"] else 1
    if t == "list":
        from . import client
        ref = (a.file or "").split("@")[0]
        if "/" not in ref:
            raise LpError("usage: lp review list <space/pack>")
        sid, name = ref.split("/", 1)
        r = client.Registry().request("GET", "/v1/reviews", params={"space": sid, "pack": name}, auth=client.have_identity())
        if a.json:
            print(json.dumps(r, indent=2))
            return 0
        if not r["reviews"]:
            print("no reviews yet")
        for x in r["reviews"]:
            print("%s  %-10s @%-14s v%-8s %-6s %s" % (x["date"], x["verdict"], x["reviewer"], x["version"], x.get("mode") or "single", x["notes"]))
        return 0
    if not a.verdict:
        raise LpError("give --verdict approve|reject|needs-work and --notes")
    fn, lv, synced, own, kind = submit(t, a.verdict, a.notes, a.evidence)
    print("review saved: %s" % fn)
    note = ""
    if a.verdict == "approve" and kind == "agent":
        note = " (recorded as an AGENT review: it does not count as human verification; a person runs `lp review` in a terminal)"
    elif own and a.verdict == "approve":
        note = " (you wrote this pack: your approval does not count)"
    print("pack level: %s %s%s" % (lv["code"], lv["level"], note))
    print("registry: %s" % ("synced" if synced is True else "not synced (%s)" % synced))
    return 0
