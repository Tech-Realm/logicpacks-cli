"""Read-only dry run: would this notes folder map cleanly into an lpc space?

`lpc spaces import-check DIR` (or $LPC_NOTES_DIR; there is no default folder) walks the folder the way the spaces index would (lp/lpc/notes_index.py) and reports what an
adopt (`lpc spaces new NAME --path DIR`) would give: note count, categories (and the spellings the index merges), notes the
index skips, files it ignores, name collisions that make `lpc note show NAME` ambiguous, files a later `lpc note edit` would
refuse (secret-looking values), and whether the LogicPacks API answers for a later sync.

It never writes: no config entry, no index cache, nothing in the folder. It never prints a note body or a secret-looking value:
only relative paths, rule names and line numbers.
"""
import os
import re
import time

from lp import ledger, scan, util

from . import notes_index

BIG_BYTES = 1024 * 1024          # the index reads whole files; bigger notes make search slow
SAMPLE = 10


def default_source():
    """$LPC_NOTES_DIR, or None: the folder is always the caller's choice, never a guessed path."""
    return os.environ.get("LPC_NOTES_DIR") or None


def _key(cat):
    return re.sub(r"[\s_-]+", "-", (cat or "").strip().lower())


def _read(full):
    """-> (text, utf8_ok). Read-only, binary-safe."""
    with open(full, "rb") as f:
        data = f.read()
    try:
        return data.decode("utf-8"), True
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), False


def _api_state(api_timeout):
    """online | offline | skipped, plus a plain sentence. No cache written (spaces.remote_spaces would write one)."""
    from . import spaces
    if spaces.offline():
        return "skipped", "offline is set (LPC_OFFLINE=1 / --offline): nothing was asked of the LogicPacks API"
    if not spaces.signed_in():
        return "skipped", "not signed in: the space would be local only (lpc login, then it can sync)"
    try:
        ledger.reg(api_timeout).request("GET", "/v1/ledgers", auth=ledger._signed())
    except Exception as e:  # noqa: BLE001 (any failure = the API is not usable right now)
        return "offline", ("the LogicPacks API did not answer (%s): the import still works, local only; "
                           "it can sync when the API is back" % type(e).__name__)
    return "online", "the LogicPacks API answered: the space can sync to your account later (--sync)"


class _Bucket:
    def __init__(self, limit):
        self.count = 0
        self.sample = []
        self.limit = limit

    def add(self, item):
        self.count += 1
        if len(self.sample) < self.limit:
            self.sample.append(item)

    def out(self):
        return {"count": self.count, "sample": self.sample}


def check(source=None, name="notes", limit=SAMPLE, api=True, api_timeout=None):
    """The dry-run report (the --json shape). Raises spaces.NotFound when the folder is missing."""
    from . import spaces
    t0 = time.time()
    src = source or default_source()
    if not src:
        raise ValueError("which notes folder? lpc spaces import-check DIR (or set LPC_NOTES_DIR)")
    src = os.path.abspath(os.path.expanduser(src))
    if not os.path.isdir(src):
        raise spaces.NotFound("no notes folder %s (give one: lpc spaces import-check DIR, or set LPC_NOTES_DIR)" % src)
    slug = (name or "notes").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", slug):
        raise ValueError("space name: a-z 0-9 and -, up to 40 characters (e.g. notes, team-notes)")
    limit = max(0, int(limit))

    indexed = notes_index.note_files(src)       # exactly what the index would pick up
    b = {k: _Bucket(limit) for k in ("no_frontmatter", "bad_frontmatter", "no_category", "no_title", "not_utf8", "too_big",
                                     "secret_looking", "reserved_skipped", "hidden_skipped", "ignored_files", "symlink_outside",
                                     "unreadable")}
    cats = {}
    slugs, titles = {}, {}
    notes = runs = 0
    dirs_with_notes = set()
    ignored_kinds = {}

    real_src = os.path.realpath(src)
    for d, dirnames, files in os.walk(src):
        rel_d = os.path.relpath(d, src).replace(os.sep, "/")
        keep = []
        for x in dirnames:
            full = os.path.join(d, x)
            rel = x if rel_d == "." else rel_d + "/" + x
            if os.path.islink(full):
                tgt = os.path.realpath(full)
                if not (tgt + os.sep).startswith(real_src + os.sep):
                    b["symlink_outside"].add(rel + "/")
                continue      # os.walk does not follow dir links; neither does the index
            if x in notes_index.SKIP_DIRS or x.startswith("."):
                n = sum(1 for _r, _d, fs in os.walk(full) for f in fs if f.lower().endswith(".md"))
                if n:
                    b["hidden_skipped"].add({"dir": rel + "/", "md_files": n})
                continue
            keep.append(x)
        dirnames[:] = keep
        for f in files:
            full = os.path.join(d, f)
            rel = f if rel_d == "." else rel_d + "/" + f
            if not f.lower().endswith(".md") or f.startswith("."):
                if not f.startswith("."):
                    ext = os.path.splitext(f)[1].lower()
                    kind = "backup" if re.search(r"\.md[.~]|\.bak|~$|\.before-", f) else (ext or "(none)")
                    ignored_kinds[kind] = ignored_kinds.get(kind, 0) + 1
                    b["ignored_files"].add(rel)
                continue
            if os.path.islink(full) and not (os.path.realpath(full) + os.sep).startswith(real_src + os.sep):
                b["symlink_outside"].add(rel)
            if not os.path.exists(full):
                b["unreadable"].add(rel)            # a broken link: the index cannot stat it either
                continue
            if rel not in indexed:
                b["reserved_skipped"].add(rel)      # INDEX.md, README.md, comments/, skills/
                continue
            try:
                size = os.path.getsize(full)
                text, utf8 = _read(full)
            except OSError:
                b["unreadable"].add(rel)
                continue
            if not utf8:
                b["not_utf8"].add(rel)
            if size > BIG_BYTES:
                b["too_big"].add({"note": rel, "bytes": size})
            is_run = bool(notes_index.RUN_RE.search(rel))
            if text.startswith("---") and not notes_index._FM.match(text):
                b["bad_frontmatter"].add(rel)
            fm, _body = notes_index.parse(text)
            if not notes_index._FM.match(text):
                b["no_frontmatter"].add(rel)
            if "title" not in fm:
                b["no_title"].add(rel)          # the index falls back to the file name
            if is_run:
                runs += 1
            else:
                notes += 1
                cat = fm.get("category") or ""
                if not cat:
                    b["no_category"].add(rel)    # lands in "General"
                cat = cat or "General"
                cats.setdefault(_key(cat), {}).setdefault(cat, 0)
                cats[_key(cat)][cat] += 1
            note = rel[:-3]
            if "/" in note:
                dirs_with_notes.add(note.rsplit("/", 1)[0])
            slugs.setdefault(ledger.slugify(note), []).append(note)
            if not is_run:     # run logs share their task's title on purpose; lpc note show picks runs by file name
                t = (fm.get("title") or note).strip().lower()
                titles.setdefault(t, []).append(note)
            found = scan.find_secrets(text)
            if found:   # rule names + line numbers only, never the value (masked or not)
                b["secret_looking"].add({"note": rel, "rules": sorted({x["rule"] for x in found}),
                                         "lines": sorted({x["line"] for x in found})[:5]})

    categories = sorted(({"key": k, "name": max(v.items(), key=lambda x: (x[1], x[0]))[0], "notes": sum(v.values()),
                          "spellings": sorted(v)} for k, v in cats.items()), key=lambda x: (-x["notes"], x["key"]))
    slug_coll = [{"slug": s, "notes": sorted(v)} for s, v in sorted(slugs.items()) if len(v) > 1]
    title_coll = [{"notes": sorted(v)} for _t, v in sorted(titles.items()) if len(v) > 1]

    issues = {k: v.out() for k, v in b.items()}
    issues["slug_collisions"] = {"count": len(slug_coll), "sample": slug_coll[:limit]}
    issues["title_collisions"] = {"count": len(title_coll), "sample": title_coll[:limit]}
    issues["category_spellings_merged"] = {"count": sum(1 for c in categories if len(c["spellings"]) > 1),
                                           "sample": [c for c in categories if len(c["spellings"]) > 1][:limit]}

    # blockers: the adopt would lose or garble notes; warnings: it works, but something reads differently in lpc
    blockers = [k for k in ("not_utf8", "bad_frontmatter") if issues[k]["count"]]
    warnings = [k for k in ("symlink_outside", "unreadable", "secret_looking", "slug_collisions", "title_collisions", "no_category",
                            "no_title", "too_big",
                            "hidden_skipped", "reserved_skipped", "category_spellings_merged") if issues[k]["count"]]
    verdict = "blocked" if blockers else ("maps_with_warnings" if warnings else "clean")

    me = spaces.handle()
    sid = "%s/%s" % (me, slug)
    existing = spaces.local_spaces()
    adopted = [s for s, v in existing.items() if os.path.realpath(v["path"]) == real_src]
    api_state, api_note = _api_state(api_timeout or spaces.REMOTE_TIMEOUT) if api else ("skipped", "not asked (--no-api)")

    side = []
    if os.path.isfile(os.path.join(src, "rebuild.sh")) and os.access(os.path.join(src, "rebuild.sh"), os.X_OK):   # lpc-posix-ok: a notes folder's rebuild.sh hook is a POSIX script; on Windows X_OK is just 'exists'
        side.append("rebuild.sh in the folder: lpc note new/edit runs it after each write (LP_NO_REBUILD=1 turns that off)")
    if os.path.isdir(os.path.join(src, ".git")):
        side.append("the folder is a git repo: lpc note writes commit there with git add -A (every changed file, not only notes)")
    if issues["symlink_outside"]["count"]:
        side.append("%d notes are links to files outside the folder: they are indexed, and lpc note edit would change the "
                    "file they point to" % issues["symlink_outside"]["count"])
    if issues["unreadable"]["count"]:
        side.append("%d note files cannot be read (e.g. broken links): the space skips them" % issues["unreadable"]["count"])
    if issues["secret_looking"]["count"]:
        side.append("%d notes hold secret-looking values: lpc note edit refuses to save them until the value moves to the vault"
                    % issues["secret_looking"]["count"])

    return {
        "ok": True, "read_only": True, "source": src, "space": sid, "space_exists": sid in existing, "already_adopted_as": adopted,
        "would_run": "lpc spaces new %s --path %s" % (slug, src),
        "verdict": verdict, "clean": verdict == "clean", "blockers": blockers, "warnings": warnings,
        "counts": {"notes": notes, "runs": runs, "indexed_files": len(indexed), "folders_with_notes": len(dirs_with_notes),
                   "categories": len(categories), "ignored_files": issues["ignored_files"]["count"],
                   "ignored_kinds": dict(sorted(ignored_kinds.items(), key=lambda x: -x[1]))},
        "categories": categories[:max(limit, 25)], "issues": issues, "side_effects_after_adopt": side,
        "api": api_state, "api_note": api_note, "ms": int((time.time() - t0) * 1000),
    }


def text(r):
    c = r["counts"]
    lines = ["%s -> %s (%s)" % (r["source"], r["space"], r["verdict"].replace("_", " ")),
             "  %d notes, %d run logs, %d categories, %d sub-folders with notes; %d other files ignored (%s)" % (
                 c["notes"], c["runs"], c["categories"], c["folders_with_notes"], c["ignored_files"],
                 ", ".join("%s %d" % kv for kv in list(c["ignored_kinds"].items())[:5]) or "none")]
    top = ", ".join("%s %d" % (x["name"], x["notes"]) for x in r["categories"][:8])
    if top:
        lines.append("  categories: " + top)
    for k in r["blockers"] + r["warnings"]:
        it = r["issues"][k]
        ex = []
        for s in it["sample"][:3]:
            if isinstance(s, str):
                ex.append(s)
            elif "spellings" in s:
                ex.append("/".join(s["spellings"]))
            else:
                ns = s.get("notes") or []
                ex.append(s.get("note") or s.get("dir") or ("%s (%s)" % (s["slug"], len(ns)) if s.get("slug") else "") or
                          ", ".join(ns[:3]) + (" +%d" % (len(ns) - 3) if len(ns) > 3 else ""))
        lines.append("  %s %s: %d  e.g. %s" % ("BLOCK" if k in r["blockers"] else "warn ", k, it["count"], "; ".join(ex)))
    for s in r["side_effects_after_adopt"]:
        lines.append("  note: " + s)
    lines.append("  api: %s (%s)" % (r["api"], r["api_note"]))
    if r["already_adopted_as"]:
        lines.append("  already adopted here as " + ", ".join(r["already_adopted_as"]))
    lines.append("  nothing was written. To adopt it: " + r["would_run"])
    return "\n".join(lines)
