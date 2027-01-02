"""Recipe 8: list your spaces, add a note, find it again (the same as `lpc spaces ls` and `lpc note new`).

    python 08_spaces_and_notes.py            # mock mode: notes go to a throwaway folder unless LP_HOME is set
    python 08_spaces_and_notes.py --real     # your real spaces under ~/.logicpacks (or LP_HOME)

Spaces are your notebooks (the same ledgers as `lp ledger` and the LogicPacks Mac app). They are local first: they work
with no sign-in and no LogicPacks API; shared spaces sync when the API answers. A note with a secret-looking value is
refused: keep the value in the vault and write {{key:NAME}} instead.
Exit codes: 0 done, 77 the notes part (lp.lpc.spaces) is not in this version of logicpacks yet.
"""
import os
import sys
import tempfile

REAL = "--real" in sys.argv
if not REAL:
    os.environ["LOGICPACKS_MOCK"] = "1"
    os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lpc-cookbook-home-"))   # never touch your real notes
    os.environ.setdefault("LPC_OFFLINE", "1")                                            # local copies only, no network

import logicpacks as lpc  # noqa: E402


def main():
    # Public spaces and packs (the SDK's spaces module; in mock mode a stand-in answers).
    print(lpc.spaces.search("pdf"))

    try:
        from lp.lpc import spaces as S      # the module behind `lpc spaces` / `lpc note`; returns the --json shapes
    except ImportError:
        print("SKIP: notes (lp.lpc.spaces, behind `lpc note`) are not in this version of logicpacks: they came in 1.1.0; pip install -U logicpacks")
        sys.exit(77)

    print("spaces:", [s.get("id") for s in S.list_spaces().get("spaces", [])])

    n = S.new_note("Cookbook: deploy steps", body="1. lpc deploy --json\n2. check the URL\n", category="Projects", tags="cookbook")
    print("added:", n["ref"], "at", n["path"])

    hits = S.search("deploy steps")
    print("search:", [(h["ref"], h["title"]) for h in hits["results"]])
    assert any(h["ref"] == n["ref"] for h in hits["results"]), "the new note was not found"

    S.add_comment(n["ref"], "checked from the SDK cookbook")
    note = S.read_note(n["ref"])
    print("read back:", note.get("title"), "with", len(note.get("comments") or []), "comment(s)")

    print("spaces now:", [s.get("id") for s in S.list_spaces().get("spaces", [])])


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
