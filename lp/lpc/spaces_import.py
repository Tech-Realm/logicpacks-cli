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


# ================================================================================================ import (migrate)
"""`lpc spaces import --from cherry --dry-run | --into <LP_HOME>`: COPY the Cherry notes into a real space (owned by lpc,
under <LP_HOME>/ledgers/<owner>/<name>/), fixing what import-check warns about, without losing anything:

  frontmatter   never re-serialised: missing keys are inserted as new lines, a changed value keeps its old value in a
                source_<key> line, every other key (unknown ones too, nested blocks too) stays byte for byte
  categories    one space; a note with no category gets an explicit one (convo-* -> Conversations, mem-* agent memory ->
                Agent Memory, else General); merged spellings (How-to / How-To) are written in the most used spelling
  titles        a note with no title gets its file name; notes that share a title get "<title> (<note>)"
  tags          a YAML list (tags:\n  - a) becomes "tags: a, b" (the index reads flat keys), the list stays as source_tags
  links         file names and folders stay the same, so [[links]] and relative links keep resolving; the import checks it
  symlinks      notes that are links to files outside the folder are copied as files (the link target goes in the manifest)
  attachments   every other file is copied as is (images, pdfs, scripts without the exec bit, backups, hidden folders);
                only .git, .ledger, node_modules, __pycache__ and .DS_Store are left out
  secrets       secret-looking notes are copied verbatim (0600) and listed: lpc note edit refuses them until the value moves
                to the vault

Idempotent: <space>/.ledger/import-<from>.json maps each source file (sha256) to its note id and written sha256. A re-import
writes only what changed in the source, never overwrites a file edited in the space, never brings back one deleted there.
Reports hold counts (and, with --limit, relative paths), never a note body or a secret-looking value."""
import contextlib
import hashlib

MANIFEST_VERSION = 1
EXCLUDE_DIRS = {".git", ".ledger", "node_modules", "__pycache__"}
EXCLUDE_FILES = {".DS_Store"}
SOURCES = {"cherry": default_source}
_WIKI = re.compile(r"\[\[([^\]\|#\n]+)(?:[#|][^\]\n]*)?\]\]")
_MDLINK = re.compile(r"\]\(<?([^)\s>]+)>?\)")
KNOWN_KEYS = {"category", "tags", "title", "author"}


class Conflict(util.LpError):
    """The target space exists and was not made by this import (or is an adopted folder): nothing is written."""


class NeedsConfirm(util.LpError):
    pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


@contextlib.contextmanager
def _lp_home(into):
    """Run with LP_HOME=<into> (restored after). None = the current LP_HOME."""
    if not into:
        yield
        return
    old = os.environ.get("LP_HOME")
    os.environ["LP_HOME"] = os.path.abspath(os.path.expanduser(into))
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("LP_HOME", None)
        else:
            os.environ["LP_HOME"] = old


def _inside(path, root):
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r + os.sep)


def _walk_source(src):
    """-> (entries, skipped). entries: [{rel, full, kind, link_target?}] kind note|run|kept_md|attachment|broken_link;
    skipped: {"excluded": n, "inside_dir_links": n, "outside_dir_links": [rel]}."""
    indexed = notes_index.note_files(src)
    real_src = os.path.realpath(src)
    out, skipped = [], {"excluded": 0, "inside_dir_links": 0, "outside_dir_links": []}
    for d, dirnames, files in os.walk(src):
        rel_d = os.path.relpath(d, src).replace(os.sep, "/")
        keep = []
        for x in sorted(dirnames):
            full = os.path.join(d, x)
            rel = x if rel_d == "." else rel_d + "/" + x
            if os.path.islink(full):
                if _inside(full, real_src):
                    skipped["inside_dir_links"] += 1
                else:
                    skipped["outside_dir_links"].append(rel + "/")
                continue
            if x in EXCLUDE_DIRS:
                skipped["excluded"] += sum(len(fs) for _r, _d, fs in os.walk(full))
                continue
            keep.append(x)
        dirnames[:] = keep
        for f in sorted(files):
            full = os.path.join(d, f)
            rel = f if rel_d == "." else rel_d + "/" + f
            if f in EXCLUDE_FILES or f.endswith(".pyc"):
                skipped["excluded"] += 1
                continue
            e = {"rel": rel, "full": full}
            if os.path.islink(full):
                tgt = os.path.realpath(full)
                if not os.path.exists(full):
                    e["kind"] = "broken_link"
                    out.append(e)
                    continue
                if not _inside(tgt, real_src):
                    e["link_target"] = tgt
            if rel in indexed:
                e["kind"] = "run" if notes_index.RUN_RE.search(rel) else "note"
            elif f.lower().endswith(".md"):
                e["kind"] = "kept_md"          # INDEX.md, README.md, comments/, skills/, hidden folders: copied, not indexed
            else:
                e["kind"] = "attachment"
            out.append(e)
    return out, skipped


def _set_line(lines, key, value):
    """Replace the first top-level `key:` line's value. -> old raw value or None."""
    rx = re.compile(r"^%s\s*:(.*)$" % re.escape(key))
    for i, ln in enumerate(lines):
        mm = rx.match(ln)
        if mm:
            lines[i] = "%s: %s" % (key, value)
            return mm.group(1).strip()
    return None


def _empty_key(lines, key):
    """Index of a top-level `key:` line with no value and no indented/list block under it (fill it in place), or None."""
    rx = re.compile(r"^%s\s*:\s*$" % re.escape(key))
    for i, ln in enumerate(lines):
        if rx.match(ln):
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            return None if re.match(r"^(\s+\S|-\s)", nxt) or nxt.strip() == "-" else i
    return None


def _has_key(lines, key):
    rx = re.compile(r"^%s\s*:" % re.escape(key))
    return any(rx.match(ln) for ln in lines)


def _yaml_tags(lines):
    """A `tags:` key with an empty value followed by `  - x` (or unindented `- x`) lines -> (index of the key line,
    [items]) or None."""
    for i, ln in enumerate(lines):
        if re.match(r"^tags\s*:\s*$", ln):
            items, j = [], i + 1
            while j < len(lines) and re.match(r"^\s*-(\s|$)", lines[j]):
                items.append(re.sub(r"^\s*-\s*", "", lines[j]).strip().strip('"').strip("'"))
                j += 1
            return (i, [x for x in items if x]) if items else None
        if re.match(r"^tags\s*:\s*\[.*\]\s*$", ln):
            inner = ln.split(":", 1)[1].strip()[1:-1]
            return (i, [x.strip().strip('"').strip("'") for x in inner.split(",") if x.strip()], "flow")
    return None


def _clean_value(v):
    return re.sub(r"[\r\n]+", " ", str(v)).strip()


def _map_note(rel, data, ctx):
    """One note's bytes -> (new bytes, info dict). Never drops a byte of the original: inserts lines or keeps replaced values."""
    info = {"added": [], "changed": [], "leftovers": []}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        info["leftovers"].append("not_utf8")
        return data, info
    if text.startswith("\ufeff"):
        info["leftovers"].append("bom")
        return data, info
    if text.startswith("---") and not notes_index._FM.match(text):
        info["leftovers"].append("bad_frontmatter")
        return data, info
    is_run = bool(notes_index.RUN_RE.search(rel))
    m = notes_index._FM.match(text)
    fm, body = notes_index.parse(text)
    # line endings are kept: a CRLF frontmatter stays CRLF (the _FM group ends in a bare \r then); a mixed one is left alone
    block = m.group(1) if m else ""
    nl, tail, mixed = "\n", "", False
    if "\r" in block:
        core = block[:-1] if block.endswith("\r") else block
        if "\r\n" in block and "\r" not in core.replace("\r\n", "") and "\n" not in core.replace("\r\n", ""):
            nl, tail = "\r\n", "\r" if block.endswith("\r") else ""
            lines = core.split("\r\n")
        else:
            mixed = True
            lines = block.splitlines()
    else:
        lines = block.split("\n") if m else []
    if not m and "\r\n" in text:
        nl = "\r\n"
    note = rel[:-3]
    base = note.rsplit("/", 1)[-1]
    adds = []

    if not is_run:
        cat = fm.get("category") or ""
        if not cat:
            adds.append(("category", ctx["default_category"](rel)))
        else:
            canon = ctx["canon"].get(_key(cat))
            if canon and canon != cat:
                old = _set_line(lines, "category", canon)
                adds.append(("source_category", old))
                info["changed"].append("category")
        title = fm.get("title")
        fm_title = _has_key(lines, "title")
        if not title:
            title = base
            adds.append(("title", title))
        new_title = ctx["retitle"].get(note)
        if new_title:
            if fm_title and _empty_key(lines, "title") is None:
                adds = [a for a in adds if a[0] != "title"]
                old = _set_line(lines, "title", _clean_value(new_title))
                adds.append(("source_title", old))
                info["changed"].append("title")
            else:
                adds = [a for a in adds if a[0] != "title"] + [("title", new_title)]
            info["retitled"] = True
        if not _has_key(lines, "tags"):
            extra = ctx["default_tags"](rel)
            if extra:
                adds.append(("tags", extra))
    yt = _yaml_tags(lines)
    if yt:
        i, items = yt[0], yt[1]
        if len(yt) == 3:      # flow list tags: [a, b]
            old = lines[i].split(":", 1)[1].strip()
            lines[i] = "tags: " + ", ".join(items)
            adds.append(("source_tags", old))
        else:
            lines[i] = "source_tags:"
            lines.insert(i, "tags: " + ", ".join(items))
        info["changed"].append("tags")
        info["tags_list"] = True

    if not adds and not info["changed"]:
        return data, info
    if mixed:
        info["leftovers"].append("mixed_line_endings")
        return data, {"added": [], "changed": [], "leftovers": ["mixed_line_endings"]}
    info["added"] = [k for k, _v in adds]
    filled, add_lines = set(), []
    for k, v in adds:
        j = _empty_key(lines, k) if k in ("category", "title") else None
        if j is not None:          # `category:` with no value: fill that line, never a second line with the same key
            lines[j] = "%s: %s" % (k, _clean_value(v))
            filled.add(k)
        else:
            add_lines.append("%s: %s" % (k, _clean_value(v)))
    if m:
        new_block = nl.join(lines + add_lines) + tail
        new = text[:m.start(1)] + new_block + text[m.end(1):]
    else:
        new = "---" + nl + nl.join(add_lines) + nl + "---" + nl + text
        info["added_frontmatter"] = True
    # self-check: nothing of the original lost. The body is identical; every old frontmatter line is still there, or its
    # key changed and the old value is kept as source_<key>.
    fm2, body2 = notes_index.parse(new)
    m2 = notes_index._FM.match(new)
    ok = bool(m2) and body2 == (body if m else text)
    if ok and m:
        b2 = m2.group(1)
        if nl == "\r\n":     # every line still ends in CRLF (no bare \n slipped in)
            ok = b2.replace("\r\n", "").count("\n") == 0 and b2.endswith(tail)
            new_lines = set((b2[:-len(tail)] if tail else b2).split("\r\n"))
        else:
            new_lines = set(b2.split("\n"))
        new_flat = _flat(b2)
        for ln in _lines_old(block, nl, tail):
            k = ln.split(":", 1)[0].strip()
            if ln in new_lines or (k in info["changed"] and "source_" + k in new_flat):
                continue
            if k in filled and re.match(r"^%s\s*:\s*$" % re.escape(k), ln):
                continue
            ok = False
    if not is_run:
        ok = ok and bool(fm2.get("category")) and bool(fm2.get("title"))
    if not ok:
        info["leftovers"].append("mapping_mismatch")
        return data, {"added": [], "changed": [], "leftovers": ["mapping_mismatch"]}
    return new.encode("utf-8"), info


def _lines_old(block, nl, tail):
    core = block[:-len(tail)] if tail and block.endswith(tail) else block
    return core.split(nl)


def _flat(block):
    """Flat `key: value` lines of a frontmatter block (raw values, first wins)."""
    out = {}
    for line in block.splitlines():
        k, sep, v = line.partition(":")
        if sep and re.match(r"^[A-Za-z_][\w-]*$", k) and k not in out:
            out[k] = v.strip()
    return out


def _links(text):
    return [w.strip() for w in _WIKI.findall(text)], _MDLINK.findall(text)


def _resolve_md(rel_dir, target, present, src):
    """A markdown link target -> "outside" | "ok" | "missing" (present = set of relative paths, files and folders)."""
    t = target.split("#", 1)[0].split("?", 1)[0]
    if not t or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", t) or t.startswith("#"):
        return None
    if t.startswith("/") or t.startswith("~"):
        return "outside"
    from urllib.parse import unquote
    p = os.path.normpath(os.path.join(rel_dir, unquote(t))).replace(os.sep, "/")
    if p == ".." or p.startswith("../"):
        return "outside"
    return "ok" if p in present else "missing"


def _plan(src, name="cherry", source_kind="cherry"):
    """Everything the import would write, computed in memory from the (read-only) source."""
    entries, skipped = _walk_source(src)
    cats, titles, data_of = {}, {}, {}
    notes = [e for e in entries if e["kind"] in ("note", "run")]
    for e in notes:
        try:
            with open(e["full"], "rb") as f:
                data_of[e["rel"]] = f.read()
        except OSError:
            e["kind"] = "unreadable"
            continue
        if e["kind"] != "note":
            continue
        try:
            text = data_of[e["rel"]].decode("utf-8")
        except UnicodeDecodeError:
            continue
        fm, _b = notes_index.parse(text)
        c = fm.get("category")
        if c:
            cats.setdefault(_key(c), {}).setdefault(c, 0)
            cats[_key(c)][c] += 1
    canon = {k: max(v.items(), key=lambda x: (x[1], x[0]))[0] for k, v in cats.items()}

    def default_category(rel):
        b = rel.rsplit("/", 1)[-1]
        if b.startswith("convo-"):
            return canon.get("conversations", "Conversations")
        if b.startswith("mem-"):
            return canon.get("agent-memory", "Agent Memory")
        return canon.get("general", "General")

    link_of = {e["rel"]: e.get("link_target") for e in entries}

    def default_tags(rel):
        b = rel.rsplit("/", 1)[-1]
        if b.startswith("convo-"):
            return "convo"
        if b.startswith("mem-"):
            t = link_of.get(rel)
            agent = os.path.basename(os.path.dirname(t)) if t else ""
            agent = re.sub(r"[^A-Za-z0-9_.-]", "", agent)
            return "memory" + (", " + agent if agent else "")
        return ""

    # titles after defaults, to find the ones two notes share (runs share their task's title on purpose)
    for e in notes:
        if e["kind"] != "note" or e["rel"] not in data_of:
            continue
        try:
            fm, _b = notes_index.parse(data_of[e["rel"]].decode("utf-8"))
        except UnicodeDecodeError:
            continue
        note = e["rel"][:-3]
        t = fm.get("title") or note.rsplit("/", 1)[-1]
        titles.setdefault(t.strip().lower(), []).append((note, t.strip()))
    retitle = {}
    for _k, group in titles.items():
        if len(group) > 1:
            for note, t in sorted(group)[1:]:
                retitle[note] = "%s (%s)" % (t, note)
    ctx = {"canon": canon, "default_category": default_category, "default_tags": default_tags, "retitle": retitle}
    return entries, skipped, data_of, ctx, len([g for g in titles.values() if len(g) > 1])


def _earlier_import(home, slug, source_kind, src, skip=None):
    """-> (owner, space dir, manifest path, manifest) of an import of `src` into <home>/ledgers/<owner>/<slug> by another
    owner than `skip`, or None. Local owner first."""
    root = os.path.join(home, "ledgers")
    try:
        owners = sorted(os.listdir(root), key=lambda o: (o != "local", o))
    except OSError:
        return None
    for owner in owners:
        if owner == skip:
            continue
        sdir = os.path.join(root, owner, slug)
        mpath = os.path.join(sdir, ".ledger", "import-%s.json" % source_kind)
        if not os.path.isfile(mpath):
            continue
        man = util.load_json(mpath, {}) or {}
        if man.get("source") and os.path.realpath(man["source"]) == os.path.realpath(src):
            return owner, sdir, mpath, man
    return None


GITIGNORE_BEGIN = "# lpc spaces import: begin (secret-looking notes stay out of git until the value is in the vault)"
GITIGNORE_END = "# lpc spaces import: end"
TMP_SUFFIX = ".lpc-import.tmp"


def _gitignore(sdir, secret_rels):
    """Keep the import's block in <space>/.gitignore current: *.lpc-import.tmp and every secret-looking note."""
    path = os.path.join(sdir, ".gitignore")
    try:
        with open(path, encoding="utf-8") as f:
            cur = f.read()
    except OSError:
        cur = ""
    keep, inside = [], False
    for ln in cur.splitlines():
        if ln == GITIGNORE_BEGIN:
            inside = True
        elif ln == GITIGNORE_END:
            inside = False
        elif not inside:
            keep.append(ln)
    while keep and not keep[-1].strip():
        keep.pop()

    def esc(rel):
        return "/" + re.sub(r"([\\*?\[\]!# ])", r"\\\1", rel)
    block = [GITIGNORE_BEGIN, "*" + TMP_SUFFIX] + [esc(r) for r in sorted(secret_rels)] + [GITIGNORE_END]
    new = "\n".join(keep + ([""] if keep else []) + block) + "\n"
    if new != cur:
        with open(path, "w", encoding="utf-8") as f:
            f.write(new)


def _untrack(sdir, rels):
    """Secret-looking notes a commit from an earlier run may hold: drop them from the index (the files stay)."""
    if not rels or not os.path.isdir(os.path.join(sdir, ".git")):
        return
    import subprocess
    try:
        subprocess.run(["git", "-C", sdir, "rm", "-q", "--cached", "--ignore-unmatch", "--"] + sorted(rels),
                       capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass


def _clean_tmp(sdir):
    """Remove <file>.lpc-import.tmp files an import killed half way left in the space (only that name; files only)."""
    n = 0
    for d, dirnames, files in os.walk(sdir):
        dirnames[:] = [x for x in dirnames if x != ".git"]
        for f in files:
            full = os.path.join(d, f)
            if f.endswith(TMP_SUFFIX) and os.path.isfile(full) and not os.path.islink(full):
                os.remove(full)
                n += 1
    return n


def _bucket():
    return {"count": 0, "sample": []}


def run_import(source=None, name="cherry", into=None, dry_run=True, source_kind="cherry", limit=0, api=False, git=True):
    """The import (or its dry run). Returns the report (the --json shape). Writes only into <into or LP_HOME>/ledgers/<owner>/<name>/."""
    from . import spaces
    t0 = time.time()
    if source_kind not in SOURCES:
        raise ValueError("--from: only %s for now" % ", ".join(sorted(SOURCES)))
    src = source or SOURCES[source_kind]()
    if not src:
        raise ValueError("which notes folder? lpc spaces import --source DIR (or set LPC_NOTES_DIR)")
    src = os.path.abspath(os.path.expanduser(src))
    if not os.path.isdir(src):
        raise spaces.NotFound("no notes folder %s (give one: --source DIR, or set LPC_NOTES_DIR)" % src)
    slug = (name or "cherry").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", slug):
        raise ValueError("space name: a-z 0-9 and -, up to 40 characters (e.g. cherry, notes)")
    limit = max(0, int(limit or 0))
    home_dir = os.path.abspath(os.path.expanduser(into)) if into else None
    if home_dir and _inside(home_dir, src):
        raise Conflict("--into %s is inside the notes folder; pick a folder outside it" % home_dir)

    entries, skipped, data_of, ctx, title_groups = _plan(src, slug, source_kind)

    fresh_home = bool(home_dir) and not os.path.isdir(home_dir)
    with _lp_home(home_dir):
        if dry_run and fresh_home:
            me, cfg_entry, sdir = spaces.LOCAL_OWNER, {}, os.path.join(home_dir, "ledgers", spaces.LOCAL_OWNER, slug)
        else:
            me = spaces.handle()
            cfg_entry = (util.config().get("ledgers") or {}).get("%s/%s" % (me, slug)) or {}
            # ledger.ldir() would make <LP_HOME>/ledgers/<owner>/ (util.path): compute it without touching anything
            sdir = (os.path.expanduser(cfg_entry["path"]) if cfg_entry.get("path") else
                    os.path.join(util.home(), "ledgers", me, slug))
        lp_home = home_dir or os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
        mpath = os.path.join(sdir, ".ledger", "import-%s.json" % source_kind)
        manifest = util.load_json(mpath, {}) if os.path.isfile(mpath) else {}
        if not manifest and not (dry_run and fresh_home):
            # the same notes imported before under another owner (signed out = local/<name>, then lpc login = <handle>/<name>,
            # or the other way round): keep using that space, never write a second full copy
            prev = _earlier_import(util.home(), slug, source_kind, src, skip=me)
            if prev:
                me, sdir, mpath, manifest = prev
                cfg_entry = (util.config().get("ledgers") or {}).get("%s/%s" % (me, slug)) or {}
        sid = "%s/%s" % (me, slug)
        if manifest and os.path.realpath(manifest.get("source") or "") != os.path.realpath(src):
            raise Conflict("space %s was imported from another folder (%s); pick another --name" % (sid, manifest.get("source")))
        if cfg_entry.get("path"):
            raise Conflict("space %s is an adopted folder (%s): an import never writes there; pick another --name"
                           % (sid, cfg_entry["path"]))
        if not manifest and os.path.isdir(sdir) and any(x not in (".git", ".gitignore", ".ledger") for x in os.listdir(sdir)):
            raise Conflict("space %s already exists with notes that were not imported; pick another --name" % sid)
        if _inside(sdir, src) or _inside(src, sdir):
            raise Conflict("the space folder and the notes folder overlap; nothing written")
        old = manifest.get("entries") or {}

        leftovers, info = {}, {}
        samples = {}

        def left(cls, rel):
            leftovers[cls] = leftovers.get(cls, 0) + 1
            if limit and len(samples.setdefault(cls, [])) < limit:
                samples[cls].append(rel)

        def inc(group, k, n=1):
            info.setdefault(group, {})
            info[group][k] = info[group].get(k, 0) + n

        changes = {k: 0 for k in ("added", "updated", "unchanged", "kept_local_edits", "deleted_here", "not_ours")}
        new_entries, writes = {}, []
        present = set()
        for e in entries:
            if e["kind"] in ("broken_link", "unreadable"):
                continue
            parts = e["rel"].split("/")
            for i in range(1, len(parts)):
                present.add("/".join(parts[:i]))
            present.add(e["rel"])
        md_names = set()
        for e in entries:
            if e["rel"].lower().endswith(".md") and e["kind"] not in ("broken_link", "unreadable"):
                n = e["rel"][:-3].lower()
                md_names.add(n)
                md_names.add(n.rsplit("/", 1)[-1])
        src_names = set(md_names)
        for e in entries:
            if e["kind"] in ("broken_link",) and e["rel"].lower().endswith(".md"):
                n = e["rel"][:-3].lower()
                src_names.add(n)
                src_names.add(n.rsplit("/", 1)[-1])

        cat_totals, sec_notes, secret_rels = {}, 0, []
        for e in entries:
            rel, kind = e["rel"], e["kind"]
            if kind == "broken_link":
                left("broken_links", rel)
                continue
            if kind == "unreadable":
                left("unreadable", rel)
                continue
            if rel in data_of:
                data = data_of[rel]
            else:
                try:
                    with open(e["full"], "rb") as f:
                        data = f.read()
                except OSError:
                    left("unreadable", rel)
                    continue
            ssha = _sha(data)
            out_bytes, mode = data, 0o600          # the space is private: every copied file is 0600
            entry = {"src_sha256": ssha, "kind": kind}
            if e.get("link_target"):
                entry["link_target"] = e["link_target"]
                inc("symlinks", "materialized")
            if kind in ("note", "run"):
                out_bytes, mi = _map_note(rel, data, ctx)
                for cls in mi["leftovers"]:
                    left(cls, rel)
                if mi["leftovers"]:
                    entry["leftover"] = mi["leftovers"]
                entry["note_id"] = "%s:%s" % (sid, rel[:-3])
                if mi["added"] or mi["changed"]:
                    entry["added"] = mi["added"]
                    entry["changed"] = mi["changed"]
                if mi.get("added_frontmatter"):
                    inc("frontmatter", "added_frontmatter")
                for k in mi["added"]:
                    if k in ("category", "title"):
                        inc("frontmatter", "added_" + k)
                if "category" in mi["changed"]:
                    inc("categories", "spelling_merged")
                if mi.get("retitled"):
                    inc("titles", "retitled")
                if mi.get("tags_list"):
                    inc("tags", "yaml_lists_flattened")
                if "tags" in mi["added"]:
                    inc("tags", "added")
                try:
                    text = out_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    text = ""
                m = notes_index._FM.match(text)
                flat = _flat(m.group(1)) if m else {}
                unknown = [k for k in flat if k not in KNOWN_KEYS and not k.startswith("source_")]
                if unknown:
                    inc("frontmatter", "notes_with_other_keys")
                if m and any(re.match(r"^\s+\S", ln) for ln in m.group(1).splitlines()):
                    inc("frontmatter", "nested_blocks_kept")
                fm, _b = notes_index.parse(text)
                if kind == "note":
                    c = fm.get("category") or "General"
                    cat_totals[c] = cat_totals.get(c, 0) + 1
                    if fm.get("tags"):
                        inc("tags", "notes_with_tags")
                    b = rel.rsplit("/", 1)[-1]
                    if b.startswith("convo-"):
                        inc("convo", "notes")
                        if _key(c) == "conversations":
                            inc("convo", "in_conversations")
                        else:
                            left("convo_other_category", rel)
                    if b.startswith("mem-"):
                        inc("agent_memory", "notes")
                if text and scan.find_secrets(text):
                    sec_notes += 1
                    left("secret_looking", rel)
                    secret_rels.append(rel)
                # links: every link that resolved in the source must resolve in the space
                wl, ml = _links(text)
                rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
                for w in wl:
                    wn = w.lower()
                    if wn.endswith(".md"):
                        wn = wn[:-3]
                    inc("links", "wikilinks")
                    if wn in md_names:
                        inc("links", "wikilinks_resolved")
                    elif wn in src_names:
                        left("wikilinks_broken_by_import", rel)
                    else:
                        inc("source_issues", "wikilinks_unresolved")
                for t in ml:
                    st = _resolve_md(rel_dir, t, present, src)
                    if st is None:
                        continue
                    inc("links", "file_links")
                    if st == "outside":
                        inc("links", "file_links_outside_folder")
                    elif st == "ok":
                        inc("links", "file_links_resolved")
                    else:
                        full_t = os.path.normpath(os.path.join(os.path.dirname(e["full"]), t.split("#", 1)[0]))
                        if os.path.exists(full_t):
                            left("file_links_broken_by_import", rel)
                        else:
                            inc("source_issues", "file_links_missing")
            elif kind == "attachment":
                ext = os.path.splitext(rel)[1].lower() or "(none)"
                inc("attachments", "files")
                inc("attachments", "bytes", len(data))
                info.setdefault("attachment_kinds", {})
                info["attachment_kinds"][ext] = info["attachment_kinds"].get(ext, 0) + 1
                try:
                    if os.name != "nt" and os.access(e["full"], os.X_OK):      # Windows: X_OK is true for every file
                        inc("attachments", "exec_bit_dropped")
                except OSError:
                    pass
            else:
                inc("kept_not_indexed", "files")
            dsha = _sha(out_bytes)
            entry["dst_sha256"] = dsha
            dst = os.path.join(sdir, *rel.split("/"))
            prev = old.get(rel)
            status = "added"
            if prev:
                cur = None
                if os.path.isfile(dst):
                    with open(dst, "rb") as f:
                        cur = _sha(f.read())
                if cur is None:
                    status = "deleted_here"
                elif cur != prev.get("dst_sha256"):
                    status = "kept_local_edits"
                elif prev.get("src_sha256") == ssha:
                    status = "unchanged"
                else:
                    status = "updated"
            elif os.path.lexists(dst):
                if os.path.isfile(dst) and not os.path.islink(dst):
                    with open(dst, "rb") as f:
                        status = "unchanged" if _sha(f.read()) == dsha else "not_ours"
                else:
                    status = "not_ours"          # a folder or link there that this import did not make: left alone
            changes[status] += 1
            if status in ("added", "updated"):
                writes.append((dst, out_bytes, mode, e["full"]))
                new_entries[rel] = entry
            elif status == "unchanged":
                new_entries[rel] = dict(entry, dst_sha256=(prev or entry)["dst_sha256"]) if prev else entry
            else:
                new_entries[rel] = prev or dict(entry, dst_sha256=None)
                if status == "not_ours":
                    left("not_ours_in_space", rel)
        for rel, prev in old.items():
            if rel not in new_entries:
                changes["source_removed"] = changes.get("source_removed", 0) + 1
                new_entries[rel] = dict(prev, source_removed=True)
        slug_seen = {}
        for e in entries:     # names only a slug tells apart (alpha.md / Alpha_.md): lpc note show by slug is ambiguous
            if e["kind"] in ("note", "run"):
                slug_seen.setdefault(ledger.slugify(e["rel"][:-3]), []).append(e["rel"])
        for group in slug_seen.values():
            for rel in sorted(group)[1:]:
                left("slug_collisions", rel)
        for rel in skipped["outside_dir_links"]:
            left("dir_links_outside", rel)
        info.setdefault("symlinks", {})["inside_dir_links_skipped"] = skipped["inside_dir_links"]
        info["excluded"] = {"files": skipped["excluded"], "rule": "/".join(sorted(EXCLUDE_DIRS | EXCLUDE_FILES)) + ", *.pyc"}
        info.setdefault("titles", {})["shared_titles"] = title_groups
        cat_list = sorted(({"name": k, "notes": v} for k, v in cat_totals.items()), key=lambda x: (-x["notes"], x["name"]))
        info["categories"] = dict(info.get("categories") or {}, space=sid, categories=len(cat_list))
        counts = {k: sum(1 for e in entries if e["kind"] == k) for k in ("note", "run", "kept_md", "attachment")}
        counts = {"notes": counts["note"], "runs": counts["run"], "kept_not_indexed": counts["kept_md"],
                  "attachments": counts["attachment"], "files": len(entries), "secret_looking": sec_notes}

        verify = None
        if not dry_run:
            spaces.ensure_space(sid, title=slug)
            os.makedirs(os.path.dirname(mpath), exist_ok=True)
            head = {"version": MANIFEST_VERSION, "from": source_kind, "source": src, "space": sid}
            # a stub first: an import stopped half way is picked up by the next run (same bytes = unchanged)
            util.save_json(mpath, dict(head, in_progress=True, entries=old))
            tmp_cleaned = _clean_tmp(sdir)
            if tmp_cleaned:
                info.setdefault("interrupted", {})["tmp_files_removed"] = tmp_cleaned
            _gitignore(sdir, secret_rels)
            for dst, data, mode, srcfull in writes:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = dst + TMP_SUFFIX
                with open(tmp, "wb") as f:
                    f.write(data)
                os.chmod(tmp, mode)
                try:
                    st = os.stat(srcfull)
                    os.utime(tmp, (st.st_atime, st.st_mtime))
                except OSError:
                    pass
                os.replace(tmp, dst)
            util.save_json(mpath, dict(head, imported_at=util.now(), entries=new_entries))
            if git:
                _untrack(sdir, secret_rels)
            if git and (writes or secret_rels):
                spaces._commit(sid, "import from %s: %d added, %d updated" % (source_kind, changes["added"], changes["updated"]))
            spaces.reindex(sid)
            verify = _verify(sid, sdir, new_entries, counts, changes)

    # how each import-check warning class is handled
    resolved = {
        "no_frontmatter": "frontmatter added (%d)" % info.get("frontmatter", {}).get("added_frontmatter", 0),
        "no_category": "explicit category added (%d): convo-* Conversations, mem-* Agent Memory, else General"
                       % info.get("frontmatter", {}).get("added_category", 0),
        "no_title": "title from the file name (%d)" % info.get("frontmatter", {}).get("added_title", 0),
        "category_spellings_merged": "written in the most used spelling, old value kept as source_category (%d)"
                                     % info.get("categories", {}).get("spelling_merged", 0),
        "title_collisions": "\"<title> (<note>)\" for all but the first of each group (%d notes), old value kept"
                            % info.get("titles", {}).get("retitled", 0),
        "symlink_outside": "copied as files, link target in the manifest (%d)" % info.get("symlinks", {}).get("materialized", 0),
        "hidden_skipped": "copied as is, not indexed (same as in Cherry)",
        "reserved_skipped": "copied as is, not indexed (same as in Cherry)",
        "ignored_files": "attachments copied as is (%d, exec bit dropped)" % info.get("attachments", {}).get("files", 0),
        "secret_looking": "copied verbatim (0600), kept out of the space's git (.gitignore) and listed as a leftover: "
                          "move the value to the vault",
    }
    verdict = "maps_clean" if not leftovers else "maps_with_leftovers"
    if verify is not None and not verify["ok"]:
        verdict = "import_mismatch"
    r = {"ok": True, "dry_run": bool(dry_run), "from": source_kind, "source": src, "lp_home": lp_home, "space": sid,
         "space_path": sdir, "verdict": verdict, "clean": verdict == "maps_clean",
         "leftovers": dict(sorted(leftovers.items())), "counts": counts, "classes": info, "resolved_warnings": resolved,
         "changes": changes, "manifest": mpath, "verify": verify, "ms": int((time.time() - t0) * 1000)}
    if limit:
        r["samples"] = samples
    if api:
        r["api"], r["api_note"] = _api_state(spaces.REMOTE_TIMEOUT)
    return r


def _verify(sid, sdir, entries, counts, changes):
    """Read the space back: every imported file is there with the bytes written, the index sees exactly the note files in
    the space, every imported note has an explicit category, and the categories the index shows are the ones in the files."""
    want_notes = want_runs = missing = changed = no_cat = 0
    want_cats = {}
    files = notes_index.note_files(sdir)
    for rel in files:
        is_run = bool(notes_index.RUN_RE.search(rel))
        if is_run:
            want_runs += 1
            continue
        want_notes += 1
        try:
            with open(os.path.join(sdir, *rel.split("/")), "rb") as f:
                fm, _b = notes_index.parse(f.read().decode("utf-8", errors="replace"))
        except OSError:
            fm = {}
        c = fm.get("category") or "General"
        want_cats[_key(c)] = want_cats.get(_key(c), 0) + 1
        e = entries.get(rel)
        if e and e.get("kind") == "note" and not fm.get("category") and not e.get("leftover"):
            no_cat += 1
    for rel, e in entries.items():
        if e.get("source_removed") or e.get("dst_sha256") is None:
            continue
        dst = os.path.join(sdir, *rel.split("/"))
        if not os.path.isfile(dst):
            missing += 1            # deleted in the space on purpose (changes.deleted_here) or lost
            continue
        with open(dst, "rb") as f:
            if _sha(f.read()) != e["dst_sha256"]:
                changed += 1        # edited in the space (kept_local_edits)
    idx = notes_index.Index()
    try:
        idx.refresh(sid, sdir)
        got_notes, got_runs = idx.count(sid), idx.count(sid, runs=True)
        got_cats = {c["key"]: c["notes"] for c in idx.categories(sid)}
    finally:
        idx.close()
    v = {"notes": got_notes, "runs": got_runs, "want_notes": want_notes, "want_runs": want_runs,
         "source_notes": counts["notes"], "source_runs": counts["runs"], "categories_match": got_cats == want_cats,
         "notes_without_category": no_cat, "missing": missing, "edited_here": changed}
    v["ok"] = (got_notes == want_notes and got_runs == want_runs and v["categories_match"] and no_cat == 0
               and missing == changes["deleted_here"] and changed == changes["kept_local_edits"])
    return v


def import_text(r):
    c, ch = r["counts"], r["changes"]
    lines = ["%s %s -> %s (%s)%s" % ("dry run:" if r["dry_run"] else "imported", r["source"], r["space"],
                                      r["verdict"].replace("_", " "), "" if r["dry_run"] else " at " + r["space_path"]),
             "  %d notes, %d run logs, %d attachments, %d kept not indexed" % (c["notes"], c["runs"], c["attachments"],
                                                                               c["kept_not_indexed"]),
             "  %s: %s" % ("would write" if r["dry_run"] else "wrote",
                           ", ".join("%s %d" % (k.replace("_", " "), v) for k, v in ch.items() if v) or "nothing")]
    for k, v in r["classes"].items():
        if isinstance(v, dict) and k != "attachment_kinds":
            vals = ", ".join("%s %s" % (kk.replace("_", " "), vv) for kk, vv in v.items() if vv not in (0, None, ""))
            if vals:
                lines.append("  %s: %s" % (k.replace("_", " "), vals))
    if r["leftovers"]:
        lines.append("  leftovers: " + ", ".join("%s %d" % kv for kv in r["leftovers"].items()))
    if r.get("verify"):
        v = r["verify"]
        lines.append("  verify: %s (index %d notes / %d runs, want %d / %d)" % ("ok" if v["ok"] else "MISMATCH", v["notes"],
                                                                                v["runs"], v["want_notes"], v["want_runs"]))
    if r["dry_run"]:
        lines.append("  nothing was written")
    return "\n".join(lines)
