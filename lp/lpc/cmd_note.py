"""lpc note: notes in your spaces (main by default; --space S, or write space:note).

  lpc note ls [--space S] [--category C]
  lpc note read NOTE                 the note and its comments (NOTE = name, title, or space:note from a search hit)
  lpc note new "Title" [--body TEXT | --file F | stdin] [--category C] [--tags T]
  lpc note edit NOTE [--body TEXT | --file F | stdin | --append TEXT] [--title T] [--category C]   (no flags at a terminal: $EDITOR)
  lpc note search WORDS [--space S] [--limit N]    ranked hits with a path and a snippet, over every space here
  lpc note comment NOTE "text" [--kind comment|issue|fix|run]

Options: --json (one JSON object on stdout), --offline (no network; or LPC_OFFLINE=1).
Exit codes: 0 ok, 1 error, 2 usage, 6 not found, 8 busy (another lpc holds the lock: run it again), 13 refused (a
secret-looking value, or no access to a shared space).
Notes never hold secrets: a write with a secret-looking value is refused; keep the value in the vault and write {{key:NAME}}.
"""
import os
import subprocess
import sys

from .cmd_spaces import EXIT_OK, Usage, _common, _search_text, emit, guarded, json_mode, parser

SPEC = {
    "summary": "notes in your spaces: ls, read, new, edit, search (ranked, with path + snippet), comment",
    "usage": "lpc note [ls|read NOTE|new TITLE|edit NOTE|search WORDS|comment NOTE TEXT] [--space S]",
    "args": [{"name": "NOTE", "help": "name, title or space:note (the ref of a search hit)"}],
    "subcommands": {"ls": "notes of a space, newest first", "read": "a note + its comments", "new": "a new note (--body/--file/stdin)",
                    "edit": "change a note (--body/--file/stdin, --append, --title, --category)",
                    "search": "ranked hits over every space: {query, results: [{ref, space, note, title, category, path, snippet, score}]}",
                    "comment": "comment on a note (--kind comment|issue|fix|run)"},
    "options": [{"flag": "--space S", "help": "main (default) | slug | owner/slug"}, {"flag": "--limit N", "help": "ls/search"},
                {"flag": "--category C", "help": "ls/search filter; new/edit set it"}, {"flag": "--offline", "help": "no network"}],
    "json": {"space": "the space listed (ls, the default)", "notes": "[{note, title, category, tags, author, mtime}] newest first",
             "categories": "[{name, notes}]", "runs": "count of agent run logs"},
    "exits": ["ok", "error", "usage", "not_found", "conflict", "forbidden"],
    "prompts": "edit with no change flags at a terminal opens $EDITOR (never with --json or without a TTY)",
    "example": "lpc note search \"deploy steps\" --json",
}

# For `lpc agent-help` and llms.txt (helper M14b includes this block).
AGENT_HELP = """\
Notes and spaces (your notebooks; local first, shared ones sync when the LogicPacks API answers):
- "check lpc for X" / "look in my notes for X":  lpc note search X --json
    -> {"ok": true, "results": [{"ref": "owner/space:note", "title", "space", "path", "snippet", "score"}, ...]} (best first)
- read a hit:                                    lpc note read <ref> --json   (-> body, frontmatter, comments, path)
- add a note:                                    lpc note new "Title" --body "text" [--space S] [--category C] --json
- append to a note:                              lpc note edit <ref> --append "text" --json
- comment on a note:                             lpc note comment <ref> "text" [--kind issue] --json
- spaces:                                        lpc spaces ls --json | lpc spaces new NAME --json | lpc spaces open NAME --json --no-open
Set LP_AGENT=<your name> so notes and comments are signed as your agent. Never put secret values in notes (refused, exit 13).
Exit codes: 0 ok, 1 error, 2 usage, 6 not found, 8 busy (run it again), 13 refused.
"""


def _body(a, wait=0.3):
    if getattr(a, "body", None) is not None:
        return a.body
    if getattr(a, "file", None):
        with open(os.path.expanduser(a.file), encoding="utf-8", errors="replace") as f:
            return f.read()
    from lp import ledger
    return ledger._stdin(wait)


def _ls(argv):
    p = parser("lpc note ls")
    _common(p)
    p.add_argument("--space")
    p.add_argument("--category")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--runs", action="store_true")
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.list_notes(a.space, category=a.category, limit=a.limit, runs=a.runs)
    return emit(r, None, lambda r: "\n".join("%-40s %-16s %s" % (n["note"][:40], (n["category"] or "")[:16], n["title"][:60])
                                               for n in r["notes"]) or "no notes in %s yet: lpc note new \"Title\"" % r["space"])


def _read(argv):
    p = parser("lpc note read")
    _common(p)
    p.add_argument("note", nargs="+")
    p.add_argument("--space")
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.read_note(" ".join(a.note), space=a.space)

    def text(r):
        out = [r["text"].rstrip()]
        for c in r["comments"]:
            out.append("\n-- %s %s (%s)\n%s" % (c.get("kind", "comment"), c.get("author", ""), c.get("created", ""), c.get("body", "")))
        return "\n".join(out)
    return emit(r, None, text)


def _new(argv):
    p = parser("lpc note new")
    _common(p)
    p.add_argument("title", nargs="*")
    p.add_argument("--space")
    p.add_argument("--body")
    p.add_argument("--file")
    p.add_argument("--category")
    p.add_argument("--tags")
    p.add_argument("--link")
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.new_note(" ".join(a.title), _body(a), space=a.space, category=a.category, tags=a.tags, link=a.link)
    return emit(r, None, lambda r: "Added %s" % r["ref"] + ("  (%s)" % r["note_sync"] if r.get("note_sync") else ""))


def _edit(argv):
    p = parser("lpc note edit")
    _common(p)
    p.add_argument("note", nargs="+")
    p.add_argument("--space")
    p.add_argument("--body")
    p.add_argument("--file")
    p.add_argument("--append")
    p.add_argument("--title")
    p.add_argument("--category")
    p.add_argument("--tags")
    a = p.parse_args(argv)
    from . import spaces
    target = " ".join(a.note)
    body = _body(a)
    used_editor = False
    if not body and a.append is None and not a.title and not a.category and a.tags is None:
        if not sys.stdin.isatty() or json_mode():
            raise Usage("nothing to change: --body, --file, stdin, --append, --title or --category")
        sid, name = spaces.split_ref(target, a.space)
        n = spaces.find_note(sid, name)
        path = os.path.join(spaces.space_dir(sid), *n["path"].split("/"))
        with open(path, encoding="utf-8", errors="replace") as f:
            before = f.read()
        subprocess.call([os.environ.get("EDITOR") or ("notepad" if os.name == "nt" else "vi"), path])
        with open(path, encoding="utf-8", errors="replace") as f:
            after = f.read()
        if after == before:
            return emit({"ok": True, "changed": False}, None, "no change")
        with open(path, "w", encoding="utf-8", newline="\n") as f:     # put it back, then save through the secret gate
            f.write(before)
        body, used_editor = after, True
    try:
        r = spaces.edit_note(target, space=a.space, body=body if body else None, append=a.append, title=a.title,
                             category=a.category, tags=a.tags)
    except spaces.LpError as e:
        if used_editor and str(e).startswith("refused"):      # keep what was typed, outside the space (never synced)
            from lp import util
            draft = util.path("drafts", "note-edit-%d.md" % int(__import__("time").time()))
            util.write_private(draft, body)
            raise spaces.LpError("%s Your text is kept in %s." % (e, draft))
        raise
    return emit(r, None, lambda r: ("Updated %s" % r["ref"]) if r.get("changed") else "no change")


def _search(argv):
    p = parser("lpc note search")
    _common(p)
    p.add_argument("words", nargs="+")
    p.add_argument("--space")
    p.add_argument("--category")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--runs", action="store_true")
    p.add_argument("--sync", action="store_true")
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.search(" ".join(a.words), space=a.space, limit=a.limit, category=a.category, runs=a.runs, sync=a.sync)
    return emit(r, None, _search_text)


def _comment(argv):
    p = parser("lpc note comment")
    _common(p)
    p.add_argument("note")
    p.add_argument("text", nargs="*")
    p.add_argument("--space")
    p.add_argument("--body")
    p.add_argument("--kind", choices=["comment", "issue", "fix", "run"], default="comment")
    a = p.parse_args(argv)
    from . import spaces
    text = a.body if a.body is not None else " ".join(a.text)
    if not text:
        from lp import ledger
        text = ledger._stdin(0.3)
    r = spaces.add_comment(a.note, text, space=a.space, kind=a.kind)
    return emit(r, None, lambda r: "%s added on %s (%s)" % (r["kind"], r["ref"], r["id"]))


ACTIONS = {"ls": _ls, "read": _read, "new": _new, "add": _new, "edit": _edit, "search": _search, "comment": _comment}


def _run(argv):
    if not argv:
        return _ls(argv)
    if argv[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__.strip() + "\n")
        return EXIT_OK
    fn = ACTIONS.get(argv[0])
    if not fn:
        raise Usage("unknown action %r: ls | read | new | edit | search | comment" % argv[0])
    return fn(argv[1:])


def run(argv):
    return guarded("note", _run, list(argv))


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
