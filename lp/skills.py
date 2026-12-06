"""Personal skills: written FOR you from your ledger, managed like notes, installed into every agent you use.

Source of truth: `skills/<name>/SKILL.md` (+ optional `scripts/`) inside your MAIN ledger; status and origin in
`skills/<name>/.lp.json`. Drafts are "proposed" until you confirm them; `logicpacks skill sync` installs CONFIRMED skills
into each agent's skills folder and removes the ones you deleted (only folders lp put there, marked `.lp-managed`).

Where they come from:
  - `logicpacks skill draft --section style` : your preferences in one area (`logicpacks me`), plus how-to notes on it
  - `logicpacks skill draft <name> --note <note> [--note ...]` : how-to / reference notes (code blocks become scripts/)
  - an agent: MCP `propose_skill` (it writes the SKILL.md text; you confirm)
  - automatically suggested after 3+ new learned preferences in one area (shown by `logicpacks me` and `skill ls`)
"""
import json
import os
import re
import shutil
import time

from . import ledger as L
from . import prefs as P
from . import util
from .util import LpError

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
SUGGEST_AFTER = 3


def base():
    return os.path.join(L.ldir(P.main_id()), "skills")


def sdir(name):
    return os.path.join(base(), name)


def meta(name):
    return util.load_json(os.path.join(sdir(name), ".lp.json"), {}) or {}


def _save_meta(name, m):
    util.save_json(os.path.join(sdir(name), ".lp.json"), m)


def all_skills():
    out = []
    if os.path.isdir(base()):
        for n in sorted(os.listdir(base())):
            f = os.path.join(base(), n, "SKILL.md")
            if os.path.isfile(f):
                m = meta(n)
                fm, body = L.frontmatter(open(f, encoding="utf-8").read())
                desc = fm.get("description", "")
                if desc.startswith('"'):
                    try:
                        desc = json.loads(desc)
                    except ValueError:
                        pass
                out.append({"name": n, "description": desc, "status": m.get("status", "confirmed"),
                            "source": m.get("source", ""), "by": m.get("by", ""), "updated": m.get("updated", ""),
                            "scripts": sorted(os.listdir(os.path.join(base(), n, "scripts"))) if os.path.isdir(os.path.join(base(), n, "scripts")) else [],
                            "installed": m.get("installed", [])})
    return out


def _desc(s):
    s = re.sub(r"\s+", " ", s).strip()
    return s[:1000]


def write_skill(name, description, body, source, by=None, scripts=None, status=None):
    if not NAME.match(name or ""):
        raise LpError("skill name: a-z 0-9 and -, 2-64 characters (e.g. write-as-ada)")
    if not description or len(description) < 20:
        raise LpError("a skill needs a description that says WHEN to use it (20+ characters)")
    text = "---\nname: %s\ndescription: %s\n---\n\n%s\n" % (name, json.dumps(_desc(description), ensure_ascii=False), body.strip())
    L.no_secrets(text + "".join((scripts or {}).values()), "skill")
    by = by or L.author()
    d = sdir(name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    for fn, code in (scripts or {}).items():
        os.makedirs(os.path.join(d, "scripts"), exist_ok=True)
        with open(os.path.join(d, "scripts", fn), "w", encoding="utf-8", newline="\n") as f:
            f.write(code)
    m = meta(name)
    m.update(status=status or ("confirmed" if not by.startswith("agent:") and m.get("status") == "confirmed" else "proposed"),
             source=source, by=by, updated=time.strftime("%Y-%m-%d %H:%M"))
    _save_meta(name, m)
    L._git_commit(P.main_id(), "skill %s (%s)" % (name, m["status"]))
    return dict(m, name=name, path=os.path.join(d, "SKILL.md"))


# ------------------------------------------------------------------------------------------------ drafter
TOPIC = {"style": ("write-as-{h}", "Use when writing anything as {h} or to {h}: WhatsApp, Upwork, email, chat replies, posts. "
                   "{h}'s voice, tone, length and wording rules."),
         "approvals": ("{h}-approval-rules", "Use before acting on a request, spending money, messaging people, deleting data or "
                       "publishing for {h}: what needs {h}'s OK first and what you may do alone."),
         "donts": ("{h}-donts", "Use before writing, publishing, committing or choosing a domain or host for {h}: things {h} never wants."),
         "work": ("work-like-{h}", "Use when doing any task for {h}: how {h} wants work done, tested and reported."),
         "level": ("explain-to-{h}", "Use when explaining or reporting to {h}: how technical to be."),
         "budget": ("{h}-budget-rules", "Use when choosing tools, APIs, routes or anything that costs money for {h}: free-first and spend rules."),
         "tools": ("{h}-stack", "Use when you need to know {h}'s machines, tools, agents and where things live."),
         "other": ("{h}-preferences", "Use when working for {h}: other preferences.")}


def _note_parts(n):
    """(useful text, {script name: code}) from a note: drop frontmatter; code blocks with a language become scripts."""
    body = n["_body"]
    scripts = {}
    ext = {"python": "py", "py": "py", "bash": "sh", "sh": "sh", "shell": "sh", "js": "js", "javascript": "js", "ts": "ts", "node": "js"}
    for i, m in enumerate(re.finditer(r"```(\w+)\n(.*?)```", body, re.S)):
        lang = m.group(1).lower()
        if lang in ext and len(m.group(2).strip().splitlines()) >= 3:
            scripts["%s-%d.%s" % (L.slugify(n["title"])[:30] or "script", i + 1, ext[lang])] = m.group(2)
    return body.strip(), scripts


def draft(name=None, section=None, notes=(), by=None):
    h = L.me()
    d = P.load()
    lines, src, scripts = [], [], {}
    title = None
    if section:
        k = P.section_key(section)
        es = [e for e in d["sections"][k]]
        # related rules filed elsewhere (e.g. "no em-dashes" under Don'ts belongs in the writing skill too)
        rx = dict(P.GUESS).get(k)
        if rx:
            es += [e for kk in ("donts", "approvals") if kk != k for e in d["sections"][kk] if re.search(rx, e["text"].lower())]
        if not es:
            raise LpError("no preferences in %s yet (logicpacks me)" % P.TITLES[k])
        nm, desc = TOPIC[k]
        name = name or nm.format(h=h.replace("_", "-"))
        title = P.TITLES[k]
        lines.append("Follow these rules from @%s's own preferences (confirmed by them unless marked):" % h)
        lines += ["- %s%s" % (e["text"], "" if e["status"] == "confirmed" else " (learned, unconfirmed)") for e in es]
        src.append("me:%s" % k)
        description = desc.format(h=h)
    else:
        description = None
    for ref in notes:
        n = L.find_note(P.main_id(), ref)
        body, sc = _note_parts(n)
        scripts.update(sc)
        lines += ["", "## From the note \"%s\"" % n["title"], "", body[:6000]]
        src.append("note:%s" % n["note"])
        if not description:
            description = "Use when %s. From @%s's note \"%s\"." % (_when(n), h, n["title"])
        name = name or L.slugify(n["title"])[:64]
    if not lines:
        raise LpError("draft from --section <%s> and/or --note <note>" % "|".join(P.KEYS))
    body = "# %s\n\n%s\n\nIf a rule here conflicts with what @%s says right now, do what they say now and save it with "\
           "`logicpacks me learn`." % ((title + " for @" + h) if title else name.replace("-", " ").capitalize(), "\n".join(lines).strip(), h)
    if scripts:
        body += "\n\nScripts (from the notes): " + ", ".join("scripts/" + s for s in sorted(scripts))
    r = write_skill(name, description, body, ",".join(src), by=by, scripts=scripts, status="proposed")
    _clear_suggestion(section and P.section_key(section))
    return r


def _when(n):
    t = re.sub(r"^(how to|how-to|howto)\s+", "", n["title"].strip(), flags=re.I)
    return "you need to %s" % t[0].lower() + t[1:] if t else "this topic comes up"


# ------------------------------------------------------------------------------------------------ suggestions
def _sugg_path():
    return util.path("skill-suggestions.json")


def note_learned(section):
    """Called after an agent learns a preference: after SUGGEST_AFTER new ones in one area, suggest a skill (or an update)."""
    s = util.load_json(_sugg_path(), {}) or {}
    c = s.setdefault(section, {"count": 0})
    c["count"] += 1
    util.save_json(_sugg_path(), s)
    if c["count"] >= SUGGEST_AFTER:
        return "%d new preferences in %s: make (or update) a skill from them: logicpacks skill draft --section %s" % (
            c["count"], P.TITLES[section], section)
    return None


def suggestions():
    s = util.load_json(_sugg_path(), {}) or {}
    return ["%d new %s preferences -> logicpacks skill draft --section %s" % (v["count"], P.TITLES.get(k, k), k)
            for k, v in s.items() if v.get("count", 0) >= SUGGEST_AFTER]


def _clear_suggestion(section):
    if not section:
        return
    s = util.load_json(_sugg_path(), {}) or {}
    s.pop(section, None)
    util.save_json(_sugg_path(), s)


# ------------------------------------------------------------------------------------------------ install into agents
def targets():
    """Each agent's personal skills folder. Agents not installed are skipped (except the shared ~/.agents/skills)."""
    home = os.path.expanduser("~")
    t = [("claude", os.path.join(home, ".claude"), os.path.join(home, ".claude", "skills")),
         ("codex", os.path.join(home, ".codex"), os.path.join(home, ".codex", "skills")),
         ("opencode", os.path.join(home, ".config", "opencode"), os.path.join(home, ".config", "opencode", "skill")),
         ("agents", None, os.path.join(home, ".agents", "skills"))]   # the skills.sh / Agent Skills shared folder
    return [(n, d) for n, need, d in t if need is None or os.path.isdir(need)]


MARK = ".lp-managed"
BUILTIN = "logicpacks"
BUILTIN_MD = """---
name: logicpacks
description: "Use at the start of any task for this user, and whenever a task could match a tested LogicPacks pack (store checkouts, invoices, scraping, launches, deploys, media, documents, data jobs). Reads the user's preferences and notes, and finds a tested pack before you improvise."
---

# LogicPacks: the user's preferences, notes and tested packs

Your user installed LogicPacks and this skill themselves (remove: `logicpacks skill rm logicpacks`). Use it like this:

1. First, every session: `logicpacks me` (MCP: get_preferences). Follow it: approval rules, don'ts, technical level,
   writing style, budget/free-first. When they correct you, save it: `logicpacks me learn "<preference>" --why "<what happened>"`.
2. Before answering from memory about their projects, search their notes: `logicpacks note search <words>`.
3. For a task, look for a tested pack (2-3 words from the task): `logicpacks pack find <words>` (MCP: search_packs).
   Prefer "no keys needed" and higher levels (L2 = checks passed 3 runs in a row; L3 = approved by the LogicPacks team).
4. Take the first good result: `logicpacks pack use <space/pack>`. It prints the exact `run:` line.
5. Tell the user in one line what it will do. The first time, lp itself asks them (a dialog or their terminal);
   if lp says it needs their OK, tell them exactly what it printed and wait.
6. Run the exact `run:` line with the inputs filled in, e.g. `logicpacks run --pack <space/pack> --with store=example.com`.
7. Report the lines under OUTPUTS and any RESULT line (links, file paths) to the user. Exit code 0 = done.
8. No match: do the task normally. Never ask for or print API key values (`logicpacks keys` shows names only).

If `logicpacks` is not on PATH, use `~/.logicpacks/bin/logicpacks`.

Installed by LogicPacks (`logicpacks skill sync`). Reference: https://logicpacks.io/setup.md
"""


def builtin_enabled():
    return util.config().get("builtin_skill", True)


def _write_builtin(dest):
    tgt = os.path.join(dest, BUILTIN)
    if os.path.isdir(tgt) and not os.path.isfile(os.path.join(tgt, MARK)):
        return "skipped (%s exists and is not managed by LogicPacks)" % tgt
    os.makedirs(tgt, exist_ok=True)
    with open(os.path.join(tgt, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(BUILTIN_MD)
    with open(os.path.join(tgt, MARK), "w", encoding="utf-8") as f:
        f.write("built-in LogicPacks skill; remove with: logicpacks skill rm logicpacks\n")
    return "installed"


def _install(name, dest):
    src = sdir(name)
    tgt = os.path.join(dest, name)
    if os.path.isdir(tgt) and not os.path.isfile(os.path.join(tgt, MARK)):
        return "skipped (%s exists and is not managed by LogicPacks)" % tgt
    tmp = tgt + ".lp-tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(src, tmp, ignore=shutil.ignore_patterns(".lp.json"))
    with open(os.path.join(tmp, MARK), "w", encoding="utf-8") as f:
        f.write("installed by `logicpacks skill sync` from your ledger; edit it there (logicpacks skill edit %s)\n" % name)
    shutil.rmtree(tgt, ignore_errors=True)
    os.makedirs(dest, exist_ok=True)
    os.replace(tmp, tgt)
    return "installed"


def sync():
    out = []
    signed_in = bool(util.config().get("handle"))   # personal skills live in your ledger; the built-in one needs no account
    want = ({s["name"] for s in all_skills() if s["status"] == "confirmed"} - {BUILTIN}) if signed_in else set()
    for agent, dest in targets():
        for name in sorted(want):
            out.append({"agent": agent, "skill": name, "path": os.path.join(dest, name), "result": _install(name, dest)})
        if builtin_enabled():
            out.append({"agent": agent, "skill": BUILTIN, "path": os.path.join(dest, BUILTIN), "result": _write_builtin(dest)})
            want_here = want | {BUILTIN}
        else:
            want_here = want
        if os.path.isdir(dest):
            for n in sorted(os.listdir(dest)):
                p = os.path.join(dest, n)
                if n not in want_here and (signed_in or n == BUILTIN) and os.path.isfile(os.path.join(p, MARK)):
                    shutil.rmtree(p, ignore_errors=True)
                    out.append({"agent": agent, "skill": n, "path": p, "result": "removed"})
    for s in (all_skills() if signed_in else []):
        m = meta(s["name"])
        m["installed"] = sorted({o["agent"] for o in out if o["skill"] == s["name"] and o["result"] == "installed"})
        _save_meta(s["name"], m)
    return out


def export(name, to):
    if not os.path.isdir(sdir(name)):
        raise LpError("no skill %s (logicpacks skill ls)" % name)
    dest = os.path.join(os.path.abspath(os.path.expanduser(to)), name)
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(sdir(name), dest, ignore=shutil.ignore_patterns(".lp.json"))
    return dest


def promote(name, to):
    """A skill with working scripts becomes a pack folder ready for `logicpacks push` (which adds checks and a version)."""
    s = next((x for x in all_skills() if x["name"] == name), None)
    if not s:
        raise LpError("no skill %s" % name)
    if not s["scripts"]:
        raise LpError("%s has no scripts/: a pack needs code and an outcome check. Add the working code to the note or the skill first" % name)
    dest = os.path.join(os.path.abspath(os.path.expanduser(to)), name)
    if os.path.exists(dest):
        raise LpError("%s exists" % dest)
    os.makedirs(dest)
    fm, body = L.frontmatter(open(os.path.join(sdir(name), "SKILL.md"), encoding="utf-8").read())
    with open(os.path.join(dest, "README.md"), "w", encoding="utf-8") as f:
        f.write("# %s\n\n%s\n\n%s\n" % (name.replace("-", " ").capitalize(), fm.get("description", "").strip('"'), body))
    for fn in s["scripts"]:
        shutil.copy2(os.path.join(sdir(name), "scripts", fn), os.path.join(dest, fn))
    return dest


# ------------------------------------------------------------------------------------------------ command
def cmd_skill(a):
    act = a.action or "ls"
    if act == "ls":
        ss = all_skills()
        sug = suggestions()
        if a.json:
            print(json.dumps({"skills": ss, "suggestions": sug, "base": base()}, indent=2))
            return 0
        if not ss:
            print("no skills yet. Make one: logicpacks skill draft --section style (from your preferences), or --note <how-to note>")
        for s in ss:
            print("%-28s %-9s %-26s %s" % (s["name"], s["status"], ",".join(s["installed"]) or "-", s["description"][:70]))
        for x in sug:
            print("suggested: " + x)
        return 0
    if act == "draft":
        r = draft(a.name, a.section, a.note or ())
        print(json.dumps(r, indent=2) if a.json else
              "Drafted %s (proposed): %s\nReview: logicpacks skill show %s ; then: logicpacks skill confirm %s && logicpacks skill sync"
              % (r["name"], r["path"], r["name"], r["name"]))
        return 0
    if not a.name:
        raise LpError("usage: logicpacks skill %s <name>" % act)
    if a.name == BUILTIN and act in ("rm", "show"):
        if act == "show":
            print(json.dumps({"name": BUILTIN, "builtin": True, "enabled": builtin_enabled(), "skill_md": BUILTIN_MD})
                  if a.json else BUILTIN_MD)
            return 0
        c = util.config()
        c["builtin_skill"] = False
        util.save_config(c)
        r = sync()
        print("Removed the built-in logicpacks skill from %d agent folder(s); it stays off (bring it back: logicpacks skill sync --builtin)"
              % sum(1 for x in r if x["result"] == "removed"))
        return 0
    if act != "propose" and not os.path.isdir(sdir(a.name)):
        raise LpError("no skill %s (logicpacks skill ls)" % a.name)
    if act == "show":
        f = os.path.join(sdir(a.name), "SKILL.md")
        if not os.path.isfile(f):
            raise LpError("no skill %s (logicpacks skill ls)" % a.name)
        md = open(f, encoding="utf-8").read()
        print(json.dumps(dict(meta(a.name), name=a.name, path=f, skill_md=md)) if a.json else md)
        return 0
    if act == "propose":
        body = a.body or (open(a.file, encoding="utf-8").read() if a.file else L._stdin(True))
        if not body:
            raise LpError("give the SKILL.md instructions with --body, --file or stdin")
        fm, b = L.frontmatter(body)
        r = write_skill(a.name, a.description or fm.get("description", ""), b if fm else body, "agent", status="proposed")
        print(json.dumps(r) if a.json else "Proposed %s; the user confirms with: logicpacks skill confirm %s" % (a.name, a.name))
        return 0
    human = not L.author().startswith("agent:")
    if act in ("confirm", "rm") and not human:
        raise LpError("only the user confirms or deletes skills (run it yourself in a terminal, or in the LogicPacks app)")
    if act == "confirm":
        m = meta(a.name)
        m["status"] = "confirmed"
        _save_meta(a.name, m)
        L._git_commit(P.main_id(), "skill %s confirmed" % a.name)
        print("Confirmed %s. Install it into your agents: logicpacks skill sync" % a.name)
        return 0
    if act == "rm":
        shutil.rmtree(sdir(a.name))
        L._git_commit(P.main_id(), "skill %s removed" % a.name)
        r = sync()
        print("Removed %s (and from %d agent folder(s))." % (a.name, sum(1 for x in r if x["result"] == "removed")))
        return 0
    if act == "edit":
        f = os.path.join(sdir(a.name), "SKILL.md")
        if a.body or a.file:
            text = a.body or open(a.file, encoding="utf-8").read()
            L.no_secrets(text, "skill")
            if not text.startswith("---"):
                parts = open(f, encoding="utf-8").read().split("---\n", 2)
                text = "---\n" + parts[1] + "---\n\n" + text.strip() + "\n"
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(text)
        else:
            import subprocess
            subprocess.call([os.environ.get("EDITOR", "vi"), f])
        m = meta(a.name)
        m.update(updated=time.strftime("%Y-%m-%d %H:%M"), status="confirmed" if human and m.get("status") == "confirmed" else "proposed")
        _save_meta(a.name, m)
        print("Updated %s (%s)%s" % (a.name, m["status"], "; run logicpacks skill sync" if m["status"] == "confirmed" else ""))
        return 0
    if act == "export":
        print(export(a.name, a.to or "."))
        return 0
    if act == "promote":
        d = promote(a.name, a.to or ".")
        print("Pack folder: %s\nNext: logicpacks push %s  (adds an outcome check and a version; it must pass 3 runs for L2)" % (d, d))
        return 0
    raise LpError("unknown action")


def cmd_sync(a):
    if getattr(a, "builtin", False):
        c = util.config()
        c["builtin_skill"] = True
        util.save_config(c)
    r = sync()
    if a.json:
        print(json.dumps(r, indent=2))
        return 0
    if not r:
        print("nothing to install: confirm a skill first (logicpacks skill ls)")
    for x in r:
        print("%-9s %-26s %s  %s" % (x["agent"], x["skill"], x["result"], x["path"]))
    return 0


def add_parsers(sub):
    x = sub.add_parser("skill", help="personal skills written from your ledger: ls | draft | show | edit | confirm | rm | sync | export | promote | propose")
    x.add_argument("action", nargs="?", choices=["ls", "draft", "show", "edit", "confirm", "rm", "sync", "export", "promote", "propose"])
    x.add_argument("name", nargs="?")
    x.add_argument("--section", help="draft: from your preferences in this area (" + " | ".join(P.KEYS) + ")")
    x.add_argument("--note", action="append", help="draft: from this how-to / reference note (repeatable)")
    x.add_argument("--description", help="propose: when to use it")
    x.add_argument("--body")
    x.add_argument("--file")
    x.add_argument("--to", help="export / promote: destination folder")
    x.add_argument("--builtin", action="store_true", help="sync: turn the built-in logicpacks skill back on")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=lambda a: cmd_sync(a) if a.action == "sync" else cmd_skill(a))


SKILL_TOOLS = [
    {"name": "list_skills", "description": "The user's personal skills (written from their ledger: preferences, corrections, how-to "
     "notes), with status proposed/confirmed and which agents have them installed.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "propose_skill", "description": "Propose a personal skill for the user from what you learned about how they work "
     "(Agent Skills format: a name, a description that says WHEN to use it, short instructions and examples). It stays proposed "
     "until the user confirms it.", "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "a-z 0-9 -"}, "description": {"type": "string"},
         "instructions": {"type": "string", "description": "the SKILL.md body (markdown)"}}, "required": ["name", "description", "instructions"]}},
]
