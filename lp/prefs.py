"""Preferences: how the user works, so every agent follows it without being told again.

They live in the user's MAIN ledger as one note, `me.md` (category Preferences): plain markdown sections with one
bullet per preference, readable and editable by hand. Each bullet may end with an HTML comment holding its metadata
(id, who wrote it, when, confirmed or proposed by an agent, why, which shared ledgers may see it):

    ## Writing style
    - Short separate messages, one thought each, no em-dashes <!-- lp {"id": "a1b2c3", "by": "@ada", "date": "2026-12-04"} -->

`logicpacks me` prints the compact version agents load first (most important sections first, under ~1.5k tokens).
`logicpacks me learn "..." --why "..."` lets an agent add what it learned (marked proposed until the user confirms);
near-duplicates merge instead of piling up, and each section is capped. Nothing leaves the machine: the main ledger is
local, and only entries the user shares with a ledger are written there (as preferences-<handle>.md).
"""
import datetime
import json
import os
import re
import secrets as _secrets
import sys

from . import ledger as L
from . import util
from .util import LpError

# most important first: this is the order agents read them in
SECTIONS = [
    ("approvals", "Approval rules", "what needs my OK first, what agents may do alone"),
    ("donts", "Don'ts", "never do these"),
    ("work", "How I work", "process, pace, how I want updates"),
    ("level", "Technical level", "how technical to be with me, what to explain or skip"),
    ("style", "Writing style", "tone, length, formatting, language when writing as me or to me"),
    ("budget", "Budget and free-first", "money rules, which routes/tools to prefer"),
    ("tools", "Tools I use", "my stack, accounts, machines, where things live"),
    ("other", "Other", "anything else"),
]
KEYS = [k for k, _, _ in SECTIONS]
TITLES = {k: t for k, t, _ in SECTIONS}
CAP = 25            # entries per section; agents' unconfirmed ones are dropped first
BUDGET_CHARS = 5600  # ~1.4k tokens for `logicpacks me`
META = re.compile(r"\s*<!--\s*lp\s+(\{.*?\})\s*-->\s*$")
FILE = "me.md"


def _now():
    return datetime.date.today().isoformat()


def main_id():
    return "%s/main" % L.me()


def path():
    return os.path.join(L.ldir(main_id()), FILE)


def section_key(name):
    n = re.sub(r"[^a-z]+", " ", (name or "").lower()).strip()
    for k, t, _ in SECTIONS:
        if n == k or n == re.sub(r"[^a-z]+", " ", t.lower()).strip() or (n and t.lower().startswith(n)):
            return k
    aliases = {"approval": "approvals", "dont": "donts", "don t": "donts", "never": "donts", "process": "work", "writing": "style",
               "tone": "style", "technical": "level", "tech": "level", "money": "budget", "free first": "budget", "stack": "tools"}
    for a, k in aliases.items():
        if n.startswith(a):
            return k
    raise LpError("unknown section %r; use one of: %s" % (name, ", ".join(KEYS)))


# ------------------------------------------------------------------------------------------------ parse / render
def load(p=None):
    """-> {"sections": {key: [entry]}, "extra": [lines of unknown sections kept verbatim]}"""
    p = p or path()
    out = {"sections": {k: [] for k in KEYS}, "extra": []}
    if not os.path.isfile(p):
        return out
    text = open(p, encoding="utf-8").read()
    _, body = L.frontmatter(text)
    cur = None
    for line in body.splitlines():
        h = re.match(r"^##\s+(.+?)\s*$", line)
        if h:
            try:
                cur = section_key(h.group(1))
            except LpError:
                cur = None
                out["extra"].append(line)
            continue
        if cur is None:
            if line.strip() and not line.startswith("# ") and not line.startswith(">"):
                out["extra"].append(line)
            continue
        b = re.match(r"^\s*[-*]\s+(.*)$", line)
        if not b:
            continue
        txt, meta = b.group(1), {}
        m = META.search(txt)
        if m:
            try:
                meta = json.loads(m.group(1))
            except ValueError:
                meta = {}
            txt = txt[:m.start()]
        txt = txt.strip()
        if not txt:
            continue
        e = {"id": meta.get("id") or _id(txt), "text": txt, "by": meta.get("by") or "@" + (util.config().get("handle") or "me"),
             "date": meta.get("date") or "", "status": meta.get("status") or "confirmed", "why": meta.get("why") or [],
             "seen": int(meta.get("seen") or 1), "share": meta.get("share") or []}
        if isinstance(e["why"], str):
            e["why"] = [e["why"]]
        out["sections"][cur].append(e)
    return out


def _id(txt):
    import hashlib
    return hashlib.sha256(txt.lower().encode()).hexdigest()[:6]


def render(d, handle):
    lines = ["---", "title: How I work (preferences for agents)", "category: Preferences", "tags: preferences, me",
             "author: @%s" % handle, "---", "", "# How I work",
             "",
             "> Agents: read this first (`logicpacks me`). Follow confirmed entries; treat \"proposed\" ones as likely.",
             "> Edit freely: one bullet per preference. Agents add with `logicpacks me learn`.", ""]
    for k, t, hint in SECTIONS:
        lines.append("## " + t)
        lines.append("")
        for e in d["sections"][k]:
            meta = {"id": e["id"], "by": e["by"], "date": e["date"]}
            if e["status"] != "confirmed":
                meta["status"] = e["status"]
            if e["why"]:
                meta["why"] = e["why"][-3:]
            if e["seen"] > 1:
                meta["seen"] = e["seen"]
            if e["share"]:
                meta["share"] = e["share"]
            lines.append("- %s <!-- lp %s -->" % (e["text"], json.dumps(meta, ensure_ascii=False)))
        if not d["sections"][k]:
            lines.append("<!-- %s -->" % hint)
        lines.append("")
    if d["extra"]:
        lines += d["extra"] + [""]
    return "\n".join(lines).rstrip() + "\n"


def save(d, msg):
    lid = main_id()
    L.ensure_local(lid) if not os.path.isdir(L.ldir(lid)) else None
    text = render(d, L.me())
    L.no_secrets(text, "preferences")
    with open(path(), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    L._git_commit(lid, msg)
    L._rebuild(lid)
    _publish_shared(d)


def entries(d):
    for k in KEYS:
        for e in d["sections"][k]:
            yield k, e


def find(d, eid):
    for k, e in entries(d):
        if e["id"] == eid or (len(eid) >= 3 and e["id"].startswith(eid)):
            return k, e
    raise LpError("no preference %s (ids: logicpacks me ls)" % eid)


# ------------------------------------------------------------------------------------------------ learn / dedupe
NEG = {"no", "never", "dont", "don", "avoid", "not", "without", "stop"}
STOP = {"the", "a", "an", "to", "of", "and", "or", "in", "on", "for", "with", "is", "are", "be", "i", "my", "me", "it", "use",
        "using", "always", "you", "your", "what", "anything", "any", "all", "that", "this", "when", "please", "should", "do", "t",
        "s", "things", "stuff", "everything", "write", "writing", "written"}


def _words(t):
    out = set()
    for w in re.findall(r"[a-z0-9]+", t.lower().replace("'", "")):
        if w in NEG:
            out.add("not")
        elif w not in STOP and len(w) > 1:
            out.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return out


def similar(a, b):
    wa, wb = _words(a), _words(b)
    if ("not" in wa) != ("not" in wb):   # "no em-dashes" vs "use em-dashes": opposites, never merged
        return False
    if not wa or not wb:
        return a.strip().lower() == b.strip().lower()
    return len(wa & wb) / float(len(wa | wb)) >= 0.6


def learn(text, why=None, section=None, by=None, confirmed=None):
    text = re.sub(r"\s+", " ", (text or "").strip())
    if len(text) < 8:
        raise LpError("say the preference in a sentence (e.g. \"keep replies to 3-6 short lines\")")
    if len(text) > 400:
        raise LpError("one preference per entry, under 400 characters")
    L.no_secrets(text + " " + (why or ""), "preference")
    by = by or L.author()
    human = not by.startswith("agent:")
    status = "confirmed" if (confirmed if confirmed is not None else human) else "proposed"
    d = load()
    k = section_key(section) if section else guess_section(text)
    for kk, e in entries(d):
        if similar(e["text"], text):
            # same preference again: merge, never duplicate
            e["seen"] += 1
            e["date"] = _now()
            if why:
                e["why"] = (e["why"] + [why])[-3:]
            if human and e["status"] != "confirmed":
                e["status"], e["text"], e["by"] = "confirmed", text, by
            save(d, "me: merged %s" % e["id"])
            return {"merged": e["id"], "section": kk, "entry": e}
    e = {"id": _secrets.token_hex(3), "text": text, "by": by, "date": _now(), "status": status, "why": [why] if why else [],
         "seen": 1, "share": []}
    lst = d["sections"][k]
    lst.append(e)
    dropped = None
    if len(lst) > CAP:
        props = [x for x in lst if x["status"] != "confirmed" and x is not e]
        if props:
            dropped = min(props, key=lambda x: (x["seen"], x["date"]))
            lst.remove(dropped)
        else:
            lst.remove(e)
            raise LpError("%s already has %d confirmed entries: merge or remove some first (logicpacks me ls)" % (TITLES[k], CAP))
    save(d, "me: learned %s" % e["id"])
    sug = None
    if not human:
        from . import skills
        sug = skills.note_learned(k)
    return {"added": e["id"], "section": k, "status": status, "dropped": dropped and dropped["id"], "entry": e, "suggest": sug}


GUESS = [("approvals", r"\b(approv|ask (me )?(first|before)|permission|confirm with me|decide)"),
         ("donts", r"^(never|don'?t|do not|no )|\bnever\b"),
         ("budget", r"\b(free|paid|budget|cost|\$|spend|subscription|cheap)"),
         ("style", r"\b(write|writing|tone|message|reply|replies|em-?dash|punctuation|emoji|english|urdu|words|short)"),
         ("level", r"\b(technical|explain|jargon|beginner|expert|level)"),
         ("tools", r"\b(use[sd]? (vs ?code|cursor|claude|codex|git|docker)|stack|mac|vps|server|python|node|tool)")]   # deny-ok: matches what a user types


def guess_section(text):
    t = text.lower()
    for k, rx in GUESS:
        if re.search(rx, t):
            return k
    return "work"


# ------------------------------------------------------------------------------------------------ compact view
def compact(d=None, budget=BUDGET_CHARS, for_ledger=None):
    d = d or load()
    out, used = [], 0
    head = "PREFERENCES of @%s (follow these; \"(proposed)\" = learned by an agent, not yet confirmed):" % L.me()
    out.append(head)
    used += len(head)
    for k in KEYS:
        es = [e for e in d["sections"][k] if for_ledger is None or for_ledger in e["share"]]
        if not es:
            continue
        es.sort(key=lambda e: (e["status"] != "confirmed", -e["seen"]))
        block = ["", TITLES[k] + ":"]
        for e in es:
            block.append("- " + e["text"] + ("" if e["status"] == "confirmed" else " (proposed)"))
        txt = "\n".join(block)
        if used + len(txt) > budget:
            keep = []
            for line in block:
                if used + len(line) + 1 > budget:
                    break
                keep.append(line)
                used += len(line) + 1
            if len(keep) > 2:
                out.append("\n".join(keep))
            out.append("\n(more: logicpacks me --full)")
            break
        out.append(txt)
        used += len(txt)
    if len(out) == 1:
        return ""
    return "\n".join(out).strip() + "\n"


def safe_compact(budget=BUDGET_CHARS):
    """For automatic loading (pack use/run, MCP): never fails, empty when there is nothing."""
    try:
        if not util.config().get("handle") or not os.path.isfile(path()):
            return ""
        return compact(budget=budget)
    except Exception:
        return ""


# ------------------------------------------------------------------------------------------------ run context
def route_policy():
    """What the budget rules mean for route choice: free_first (prefer free/local/subscription routes even when a paid one
    is listed first) and ask_paid (do not pick a paid route on its own)."""
    try:
        if not util.config().get("handle") or not os.path.isfile(path()):
            return {}
        t = " ".join(e["text"].lower() for _, e in entries(load()) if e["status"] == "confirmed")
    except Exception:
        return {}
    return {"free_first": bool(re.search(r"free[- ]first|prefer free|free (routes|tools|options) first|self-hosted", t)),
            "ask_paid": bool(re.search(r"(ask|check with)( me)? (first )?before ([\w$-]+ ){0,4}(paid|spend|spending)|never (use )?paid|no paid", t))}


def run_env():
    """Env for a pack run: LP_USER_PREFS (compact text file) and LP_USER_TECH_LEVEL (the first technical-level entry)."""
    try:
        txt = safe_compact(2400)
        if not txt:
            return {}
        p = util.path("run-prefs.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write(txt)
        lvl = next((e["text"] for e in load()["sections"]["level"] if e["status"] == "confirmed"), "")
        return {"LP_USER_PREFS": p, "LP_USER_TECH_LEVEL": lvl[:200]}
    except Exception:
        return {}


# ------------------------------------------------------------------------------------------------ sharing
def _publish_shared(d):
    """Write preferences-<me>.md into each shared ledger that some entries are shared with (only those entries)."""
    me = L.me()
    targets = sorted({lid for _, e in entries(d) for lid in e["share"]})
    fn = "preferences-%s.md" % me
    for lid in targets:
        try:
            if L.is_local(lid) and lid.split("/")[0] == me and lid.endswith("/main"):
                continue
            L.ensure_local(lid)
            body = compact(d, budget=10 ** 6, for_ledger=lid) or "(nothing shared)\n"
            text = "---\ntitle: How @%s works (shared preferences)\ncategory: Preferences\nauthor: @%s\n---\n\n%s" % (me, me, body)
            with open(os.path.join(L.ldir(lid), fn), "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            L._after_write(lid, "preferences of @%s" % me)
        except LpError as e:
            sys.stderr.write("lp: preferences not shared to %s: %s\n" % (lid, e))


def _unpublish(lid):
    p = os.path.join(L.ldir(lid), "preferences-%s.md" % L.me())
    if os.path.isfile(p):
        os.remove(p)
        L._after_write(lid, "preferences of @%s removed" % L.me())


def of(handle):
    """Someone else's preferences that they shared into a ledger you are in."""
    h = handle.lstrip("@").lower()
    out = []
    for lid in L.known():
        p = os.path.join(L.ldir(lid), "preferences-%s.md" % h)
        if os.path.isfile(p):
            out.append((lid, L.frontmatter(open(p, encoding="utf-8").read())[1].strip()))
    return out


# ------------------------------------------------------------------------------------------------ command
def cmd_me(a):
    act = a.action
    if act in (None, "show"):
        if a.of:
            got = of(a.of)
            if a.json:
                print(json.dumps({"of": a.of, "shared": [{"ledger": l, "text": t} for l, t in got]}, indent=2))
                return 0
            if not got:
                print("@%s has not shared preferences with any ledger you are in" % a.of.lstrip("@"))
            for l, t in got:
                print("[%s]\n%s\n" % (l, t))
            return 0
        if not util.config().get("handle"):   # no account on this machine: nothing saved yet, which is fine (not an error)
            msg = "No preferences saved yet (no @handle on this machine). Work as usual and ask the person when unsure."
            print(json.dumps({"handle": None, "file": None, "compact": msg, "sections": {}}) if a.json else msg)
            return 0
        d = load()
        if a.json:
            print(json.dumps({"handle": L.me(), "file": path(), "compact": compact(d),
                              "sections": {k: d["sections"][k] for k in KEYS}}, indent=2, ensure_ascii=False))
            return 0
        txt = compact(d, budget=10 ** 6 if a.full else BUDGET_CHARS)
        try:
            from . import skills
            for x in skills.suggestions():
                txt = (txt or "") + "\nsuggested skill: " + x + "\n"
        except Exception:
            pass
        print(txt or "No preferences yet. Tell your agent how you work, or: logicpacks me learn \"<preference>\" --section style\n"
                     "(sections: %s). File: %s" % (", ".join(KEYS), path()))
        return 0
    if act == "ls":
        d = load()
        if a.json:
            print(json.dumps([dict(e, section=k) for k, e in entries(d)], indent=2, ensure_ascii=False))
            return 0
        for k, e in entries(d):
            print("%s  %-9s %-9s %s%s" % (e["id"], k, e["status"], e["text"][:90], ("  [shared: %s]" % ", ".join(e["share"])) if e["share"] else ""))
        return 0
    if act == "learn":
        r = learn(" ".join(a.args), why=a.why, section=a.section)
        if a.json:
            print(json.dumps(r, indent=2, ensure_ascii=False))
        elif "merged" in r:
            print("Already known (%s, seen %d times): merged." % (r["merged"], r["entry"]["seen"]))
        else:
            print("Learned %s in %s%s." % (r["added"], TITLES[r["section"]],
                                           " (proposed: the user confirms with `logicpacks me confirm %s`)" % r["added"] if r["status"] != "confirmed" else ""))
            if r.get("suggest"):
                print("suggestion: " + r["suggest"])
        return 0
    if act == "init":
        if os.path.isfile(path()):
            print("already there: %s" % path())
            return 0
        save(load(), "me: init")
        print("created %s; add with: logicpacks me learn \"...\" --section <%s>" % (path(), "|".join(KEYS)))
        return 0
    if act in ("confirm", "rm", "edit", "share", "unshare"):
        if not a.args:
            raise LpError("usage: logicpacks me %s <id>%s" % (act, " \"new text\"" if act == "edit" else " --ledger L" if "share" in act else ""))
        d = load()
        k, e = find(d, a.args[0])
        if act in ("confirm", "rm", "edit", "share", "unshare") and L.author().startswith("agent:") and act != "share":
            if act in ("confirm", "rm"):
                raise LpError("only the user confirms or removes preferences (run it yourself in a terminal)")
        if act == "confirm":
            e["status"] = "confirmed"
        elif act == "rm":
            d["sections"][k].remove(e)
        elif act == "edit":
            new = " ".join(a.args[1:]).strip()
            if not new:
                raise LpError("usage: logicpacks me edit <id> \"new text\"")
            L.no_secrets(new, "preference")
            e["text"], e["date"] = new, _now()
            if not L.author().startswith("agent:"):
                e["status"], e["by"] = "confirmed", L.author()
        else:
            if L.author().startswith("agent:"):
                raise LpError("only the user decides what is shared (run it yourself in a terminal)")
            if not a.ledger:
                raise LpError("usage: logicpacks me %s <id> --ledger <shared ledger>" % act)
            lid = L.ref(a.ledger)
            if lid == main_id():
                raise LpError("that is your main ledger; share with a shared ledger (logicpacks ledger ls)")
            if act == "share" and lid not in e["share"]:
                e["share"].append(lid)
            elif act == "unshare" and lid in e["share"]:
                e["share"].remove(lid)
                if not any(lid in x["share"] for _, x in entries(d)):
                    save(d, "me: unshare %s" % e["id"])
                    _unpublish(lid)
                    print("Unshared %s from %s." % (e["id"], lid))
                    return 0
        save(d, "me: %s %s" % (act, e["id"]))
        print({"confirm": "Confirmed", "rm": "Removed", "edit": "Updated", "share": "Shared", "unshare": "Unshared"}[act] + " %s%s." % (
            e["id"], (" with " + L.ref(a.ledger)) if act in ("share", "unshare") else ""))
        return 0
    raise LpError("usage: logicpacks me [show|ls|learn|confirm|edit|rm|share|unshare|init]")


def add_parsers(sub):
    x = sub.add_parser("me", help="your preferences for agents (how you work, level, style, budget, approvals): read them first")
    x.add_argument("action", nargs="?", choices=["show", "ls", "learn", "confirm", "edit", "rm", "share", "unshare", "init"])
    x.add_argument("args", nargs="*")
    x.add_argument("--why", help="learn: what happened that taught you this")
    x.add_argument("--section", help="learn: " + " | ".join(KEYS))
    x.add_argument("--ledger", help="share/unshare: the shared ledger that may see this entry")
    x.add_argument("--of", help="show: someone's preferences shared with a ledger you are in (@handle)")
    x.add_argument("--full", action="store_true", help="show everything (default: the compact view, ~1.5k tokens)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_me)


ME_TOOL = {"name": "get_preferences", "description": "The user's preferences: how they work, technical level, writing style, budget/"
           "free-first rules, approval rules, don'ts. Read at the start and follow them. Optional `of`: @handle whose preferences "
           "were shared with you.", "inputSchema": {"type": "object", "properties": {"of": {"type": "string"}}}}
LEARN_TOOL = {"name": "learn_preference", "description": "Save something you learned about how the user works (dated, marked as "
              "agent-learned until they confirm; duplicates merge). Never secrets.", "inputSchema": {
                  "type": "object", "properties": {"text": {"type": "string"}, "why": {"type": "string"},
                                                    "section": {"type": "string", "enum": KEYS}}, "required": ["text"]}}
