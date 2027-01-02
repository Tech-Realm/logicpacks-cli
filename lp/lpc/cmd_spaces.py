"""lpc spaces: your notebooks (the same ledgers as `lp ledger` and the LogicPacks Mac app), local first.

  lpc spaces [ls]                 every space here (and the ones shared with you, when the LogicPacks API answers)
  lpc spaces new NAME             a new local space (--path DIR adopts a notes folder as it is; --sync keeps it on your account)
  lpc spaces open [NAME]          open the space in the Spaces page (browser); --no-open prints the link; --json the notes too
  lpc spaces search WORDS         search the notes of every space (same as lpc note search)
  lpc spaces serve                the local Spaces API + page the hub's Spaces tile uses (127.0.0.1, token)
  lpc spaces claim                register this computer's spaces key for your account's @handle (sync + shared spaces)
  lpc spaces stop                 stop the background Spaces page server
  lpc spaces import-check DIR     read-only dry run: would this notes folder (or $LPC_NOTES_DIR) map cleanly into a space?
  lpc spaces import --from cherry --source DIR --dry-run | --into LP_HOME | --yes
                                  copy a notes folder (DIR or $LPC_NOTES_DIR) into a space of its own (fixes what import-check
                                  warns about, loses nothing, re-runs write only what changed; manifest in
                                  <space>/.ledger/import-cherry.json)

Options: --json (one JSON object on stdout, human text on stderr), --offline (no network; or LPC_OFFLINE=1),
--refresh (ask the API again now), --no-open. Errors in --json: {"ok": false, "error": {"code", "message", "hint"}, "exit_code"}.
Exit codes (lpc's table, lp/lpc/out.py): 0 ok, 1 error, 2 usage, 3 not signed in, 4 LogicPacks API not answering,
5 needs --yes, 6 not found, 8 busy (another lpc holds the spaces config or notes index lock: run it again) or conflict (the
target space was not made by this import), 13 refused (a secret-looking value in a note, or no access to a shared space).
"""
import argparse
import json
import os
import sys

# the same numbers as lp/lpc/out.py EXIT (helper M14b); used directly when out.py is not in this build
EXIT = {"ok": 0, "error": 1, "usage": 2, "not_signed_in": 3, "api_unavailable": 4, "needs_confirm": 5, "not_found": 6,
        "conflict": 8, "forbidden": 13, "interrupted": 130}
EXIT_OK = 0

SPEC = {
    "summary": "your spaces (notebooks; the same ledgers as lp and the Mac app), local first: ls, new, open, search, serve;"
               " import copies a notes folder into a space (its JSON: verdict, leftovers, counts, classes, changes, verify,"
               " manifest, dry_run; verdict import_mismatch = ok false, exit 1)",
    "usage": "lpc spaces [ls|new NAME|open [NAME]|search WORDS|claim|serve|stop|import-check DIR|import --from cherry --source DIR]",
    "args": [{"name": "NAME", "help": "space: main (default) | slug | owner/slug", "default": "main"}],
    "subcommands": {"ls": "every space here (+ shared ones when the API answers)", "new": "a new local space (--path adopts a folder, --sync)",
                    "open": "open the space in the Spaces page (the hub tile); --json lists its notes",
                    "search": "ranked note search over every space (= lpc note search)",
                    "serve": "the local Spaces API + page the hub's Spaces tile proxies (127.0.0.1, X-LPC-Token)",
                    "claim": "register this computer's spaces signing key for your account's @handle (--handle H, --force)",
                    "stop": "stop the background Spaces page server",
                    "import-check": "read-only dry run: how a notes folder (DIR or $LPC_NOTES_DIR) maps into a space; writes nothing",
                    "import": "copy a notes folder (--source DIR or $LPC_NOTES_DIR) into its own space, lossless + idempotent (--dry-run, --into LP_HOME, --yes)."
                              " --json: {verdict: maps_clean | maps_with_leftovers | import_mismatch (then ok false, exit 1),"
                              " leftovers {class: n}, counts {notes, runs, attachments, kept_not_indexed, files, secret_looking},"
                              " classes (what was fixed per import-check warning), resolved_warnings, changes {added, updated,"
                              " unchanged, kept_local_edits, deleted_here, not_ours}, verify (the space read back; null on"
                              " --dry-run), manifest, space, space_path, dry_run, samples (with --limit)}"},
    "options": [{"flag": "--offline", "help": "no network (local copies only)"}, {"flag": "--refresh", "help": "ls: ask the API now"},
                {"flag": "--path DIR", "help": "new: adopt this notes folder (never rewritten)"},
                {"flag": "--sync", "help": "new: keep the space on your LogicPacks account too"},
                {"flag": "--name SLUG", "help": "import-check: the space name the adopt would use (default notes); import: the space (default cherry)"},
                {"flag": "--source DIR", "help": "import: the notes folder (default $LPC_NOTES_DIR; there is no built-in folder)"},
                {"flag": "--dry-run", "help": "import: report only (verdict maps_clean | maps_with_leftovers), write nothing"},
                {"flag": "--into LP_HOME", "help": "import: write into this LogicPacks home instead of yours"},
                {"flag": "--from cherry", "help": "import: where the notes come from (only cherry)"},
                {"flag": "--yes, -y", "help": "import: into your own LogicPacks home without asking"},
                {"flag": "--limit N", "help": "import/import-check: sample relative paths per leftover class"},
                {"flag": "--no-git", "help": "import: do not commit in the space's git"}],
    "json": {"spaces": "[{id, owner, slug, title, notes, local, synced, role, group, path}] (new/open answer {space, path, notes, url}; open --no-open --json: page instead of url)",
             "api": "online | offline | skipped (the LogicPacks API, for shared spaces)", "handle": "owner of your spaces here",
             "signed_in": "false: local spaces only (owner local)", "account": "signed-in account handle or null",
             "sync": "ready | claim_needed | mismatch | local (claim answers {handle, claimed, already, local_spaces})"},
    "exits": ["ok", "error", "usage", "needs_confirm", "not_found", "not_signed_in", "api_unavailable", "conflict", "forbidden"],
    "prompts": "import into your own LogicPacks home (--yes; --dry-run and --into never ask)",
    "example": "lpc spaces ls --json",
}


def _on(name):
    return (os.environ.get(name) or "").strip().lower() not in ("", "0", "false", "no", "off")


def json_mode():
    return _on("LPC_JSON")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        from . import out      # the bad argument is never repeated when it looks like a key (usage-echoes-argv)
        raise Usage("%s (%s --help)" % (out.clean_usage(message), self.prog))


class Usage(Exception):
    pass


_Usage = Usage


def parser(prog):
    return _Parser(prog=prog, add_help=True)


def emit(obj, as_json=None, text=None):
    """The command's result: one JSON object on stdout in --json mode, else the human text."""
    if as_json or json_mode():
        obj = dict({"ok": True}, **obj) if isinstance(obj, dict) else {"ok": True, "result": obj}
        sys.stdout.write(json.dumps(obj, default=str, ensure_ascii=False, separators=(",", ":")) + "\n")
    elif text is not None:
        out = text(obj) if callable(text) else text
        if out:
            sys.stdout.write(out.rstrip("\n") + "\n")
    sys.stdout.flush()
    return EXIT_OK


def classify(e):
    """An exception -> (code name, hint)."""
    from . import spaces
    from lp.util import LpError
    if isinstance(e, Usage):
        return "usage", None
    try:
        from . import out as _out
        if _out.lock_busy(e) is not None:
            return "conflict", _out.LOCK_HINT
    except ImportError:
        pass
    from . import spaces_import
    if isinstance(e, spaces_import.Conflict):
        return "conflict", "pick another --name, or --into another LP_HOME"
    if isinstance(e, spaces_import.NeedsConfirm):
        return "needs_confirm", "rerun with --yes, or --dry-run / --into LP_HOME"
    if isinstance(e, spaces.NotFound):
        return "not_found", "lpc spaces ls / lpc note search WORDS"
    if isinstance(e, spaces.NotSignedIn):
        return "not_signed_in", "lpc login"
    if isinstance(e, spaces.ApiDown):
        return "api_unavailable", "make it local now (without --sync); it can sync later"
    if isinstance(e, spaces.Refused) or (isinstance(e, LpError) and str(e).startswith("refused")):
        return "forbidden", None
    return "error", None


def fail(e, cmd):
    name, hint = classify(e)
    code = EXIT[name]
    msg = str(e)
    if json_mode():
        try:
            from . import out as _out
            obj = _out.error_obj(name, msg, hint, "%s" % cmd)
        except ImportError:
            obj = {"ok": False, "error": dict({"code": name, "message": msg}, **({"hint": hint} if hint else {})),
                   "exit_code": code, "command": cmd}
        sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    else:
        sys.stderr.write("lpc %s: %s\n" % (cmd, msg))
        if hint and name != "usage":
            sys.stderr.write("  hint: %s\n" % hint)
    return code


def strip_flags(argv):
    """--json / --no-open / --offline anywhere: the router (lp/lpc/out.strip_globals) does the same before we run."""
    rest = []
    for i, a in enumerate(argv):
        if a == "--":
            rest.extend(argv[i:])
            break
        if a == "--json":
            os.environ["LPC_JSON"] = "1"
        elif a == "--no-open":
            os.environ["LPC_NO_BROWSER"] = "1"
        elif a == "--offline":
            os.environ["LPC_OFFLINE"] = "1"
        else:
            rest.append(a)
    return rest


def guarded(cmd, fn, argv):
    argv = strip_flags(argv)
    try:
        return fn(argv)
    except SystemExit as e:      # --help
        return e.code if isinstance(e.code, int) else 0
    except KeyboardInterrupt:
        return EXIT["interrupted"]
    except Exception as e:  # noqa: BLE001 (every expected error becomes one line / one JSON object with an exit code)
        from lp.util import LpError
        from . import spaces
        if not isinstance(e, (LpError, Usage, spaces.NotFound, OSError, ValueError)):
            raise
        return fail(e, cmd)


def no_open():
    return _on("LPC_NO_BROWSER") or bool(os.environ.get("LP_NO_BROWSER"))


def _common(p):
    pass     # --json / --offline / --no-open are global (strip_flags)


# ------------------------------------------------------------------------------------------------ text views
def _ls_text(r):
    lines = []
    if not r["spaces"]:
        lines.append("no spaces yet: lpc spaces new main (or lpc note new \"first note\")")
    for v in r["spaces"]:
        state = ("removed: local copy only" if v.get("removed") else
                 "local only" if v["local"] else ("synced" + ("" if v.get("here") else ", not here yet")))
        lines.append("%-32s %-7s %5d notes  %s" % (v["id"], v.get("role") or "-", v.get("notes") or 0, state))
    if r["api"] == "offline":
        lines.append("(the LogicPacks API did not answer: shared spaces show their local copies)")
    elif r.get("hint"):
        lines.append("(%s)" % r["hint"])
    elif not r["signed_in"]:
        lines.append("(not signed in: local spaces only; lpc login shows the ones shared with you)")
    return "\n".join(lines)


def _search_text(r):
    if not r["results"]:
        return "no notes match %r" % r["query"]
    return "\n".join("%s  %s\n    %s" % (h["ref"], h["title"], h["snippet"][:160]) for h in r["results"])


# ------------------------------------------------------------------------------------------------ commands
def _ls(argv):
    p = parser("lpc spaces ls")
    _common(p)
    p.add_argument("--refresh", action="store_true")
    a = p.parse_args(argv)
    from . import spaces
    return emit(spaces.list_spaces(refresh=a.refresh), None, _ls_text)


def _new(argv):
    p = parser("lpc spaces new")
    _common(p)
    p.add_argument("name")
    p.add_argument("--title")
    p.add_argument("--path", help="adopt this notes folder as the space (nothing in it is rewritten)")
    p.add_argument("--sync", action="store_true", help="keep it on your LogicPacks account too (needs the API)")
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.new_space(a.name, title=a.title, path=a.path, sync=a.sync)
    return emit(r, None, lambda r: "space %s at %s (%d notes)%s" % (
        r["space"], r["path"], r["notes"], "; synced with your account" if r["synced"] else "; local only (never uploaded)"))


def _open(argv):
    p = parser("lpc spaces open")
    _common(p)
    p.add_argument("name", nargs="?")
    p.add_argument("--category")
    p.add_argument("--limit", type=int, default=50)
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.open_space(a.name, category=a.category, limit=a.limit)
    from . import spaces_api
    url = spaces_api.page_url(r["space"], start=not (_on("LPC_NO_BROWSER") and json_mode()))   # --no-open --json: no server
    if url:
        r["url"] = url
        if not no_open():
            spaces_api.open_browser(url)
            r["opened"] = True
    else:                       # --no-open --json (an agent reading notes): no page server is started, and the answer says so
        r["page"] = "not started (--no-open with --json); lpc spaces open %s without --no-open starts it and prints its link" % r["space"]

    def text(r):
        lines = ["%s  (%d notes%s)  %s" % (r["space"], r["total"], ", local only" if r["local"] else "", r["path"])]
        if r.get("offline"):
            lines.append("(offline: showing the local copy)")
        for n in r["notes"][:20]:
            lines.append("  %-40s %-14s %s" % (n["note"][:40], (n["category"] or "")[:14], n["title"][:60]))
        if r.get("url"):
            lines.append(("opened " if r.get("opened") else "open ") + r["url"])
        return "\n".join(lines)
    return emit(r, None, text)


def _search(argv):
    p = parser("lpc spaces search")
    _common(p)
    p.add_argument("words", nargs="+")
    p.add_argument("--space")
    p.add_argument("--category")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--runs", action="store_true", help="agent run logs instead of notes")
    p.add_argument("--sync", action="store_true", help="sync shared spaces first (when the API answers)")
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.search(" ".join(a.words), space=a.space, limit=a.limit, category=a.category, runs=a.runs, sync=a.sync)
    return emit(r, None, _search_text)


def _serve(argv):
    p = parser("lpc spaces serve")
    _common(p)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--token", help="the token clients send (X-LPC-Token); default: LPC_SPACES_TOKEN or a new random one")
    p.add_argument("--idle-min", type=float, default=0, help="stop after this many minutes without a request (0: never)")
    p.add_argument("--state", help="write {pid, port, token, url} here (0600) once listening")
    a = p.parse_args(argv)
    from . import spaces_api
    return spaces_api.serve(host=a.host, port=a.port, token=a.token, idle_min=a.idle_min, state=a.state, as_json=json_mode())


def _import_check(argv):
    p = parser("lpc spaces import-check")
    _common(p)
    p.add_argument("dir", nargs="?", help="notes folder (required unless LPC_NOTES_DIR is set)")
    p.add_argument("--name", default="notes", help="space name the adopt would use")
    p.add_argument("--limit", type=int, default=10, help="sample paths per issue")
    p.add_argument("--no-api", action="store_true", help="do not ask the LogicPacks API")
    a = p.parse_args(argv)
    from . import spaces_import
    if not (a.dir or spaces_import.default_source()):
        raise Usage("which notes folder? lpc spaces import-check DIR (or set LPC_NOTES_DIR)")
    r = spaces_import.check(a.dir, name=a.name, limit=a.limit, api=not a.no_api)
    return emit(r, None, spaces_import.text)


def _claim(argv):
    p = parser("lpc spaces claim")
    _common(p)
    p.add_argument("--handle", help="the @handle to claim (default: the signed-in account's)")
    p.add_argument("--force", action="store_true", help="switch from another handle this computer already signs as")
    a = p.parse_args(argv)
    from . import spaces
    r = spaces.claim_handle(a.handle, force=a.force)

    def text(r):
        if r.get("already"):
            return "spaces here already sign as @%s" % r["handle"]
        return "spaces here now sign as @%s" % r["handle"] + ("\n(%s)" % r["note"] if r.get("note") else "")
    return emit(r, None, text)


def _import(argv):
    p = parser("lpc spaces import")
    _common(p)
    p.add_argument("--from", dest="source_kind", default="cherry", choices=["cherry"], help="where the notes come from")
    p.add_argument("--source", help="notes folder (default $LPC_NOTES_DIR); never written")
    p.add_argument("--name", default="cherry", help="the space to import into (default cherry)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    g.add_argument("--into", metavar="LP_HOME", help="write into this LogicPacks home (default: yours, needs --yes)")
    p.add_argument("--yes", "-y", action="store_true", help="import into your own LogicPacks home without asking")
    p.add_argument("--limit", type=int, default=0, help="relative paths per leftover class (default 0: counts only)")
    p.add_argument("--no-git", action="store_true", help="do not commit the import in the space's git")
    a = p.parse_args(argv)
    from . import spaces_import
    if not a.dry_run and not a.into and not (a.yes or _on("LPC_YES")):
        tty = False
        try:
            tty = sys.stdin.isatty() and not json_mode() and not _on("LPC_NO_INPUT")
        except (AttributeError, ValueError, OSError):
            pass
        if not tty:
            raise spaces_import.NeedsConfirm("lpc spaces import writes a new space into your LogicPacks home: confirm with --yes")
        sys.stderr.write("import the notes into a new space %r in your LogicPacks home? [y/N] " % a.name)
        sys.stderr.flush()
        if (sys.stdin.readline() or "").strip().lower() not in ("y", "yes"):
            raise spaces_import.NeedsConfirm("not confirmed; nothing written")
    r = spaces_import.run_import(a.source, name=a.name, into=a.into, dry_run=a.dry_run, source_kind=a.source_kind,
                                 limit=a.limit, git=not a.no_git)
    if r["verdict"] == "import_mismatch":
        # the documented error shape for a non-zero exit, with the report kept beside it
        r["ok"] = False
        r["error"] = {"code": "error", "message": "the space read back does not match what was imported (see verify)",
                      "hint": "rerun lpc spaces import; if it stays, compare verify with the notes folder"}
        r["exit_code"] = EXIT["error"]
    emit(r, None, spaces_import.import_text)
    return EXIT["error"] if r["verdict"] == "import_mismatch" else EXIT_OK


def _stop(argv):
    p = parser("lpc spaces stop")
    _common(p)
    p.parse_args(argv)
    from . import spaces_api
    return emit(spaces_api.stop_background(), None, lambda r: "stopped" if r.get("stopped") else "not running")


ACTIONS = {"ls": _ls, "new": _new, "open": _open, "search": _search, "claim": _claim, "serve": _serve, "stop": _stop,
           "import-check": _import_check, "import": _import}


def _run(argv):
    if not argv or argv[0] == "--refresh":
        return _ls(argv)
    if argv[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__.strip() + "\n")
        return EXIT_OK
    fn = ACTIONS.get(argv[0])
    if not fn:
        raise Usage("unknown action %r: ls | new | open | search | claim | serve | stop | import-check | import" % argv[0])
    return fn(argv[1:])


def run(argv):
    return guarded("spaces", _run, list(argv))


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
