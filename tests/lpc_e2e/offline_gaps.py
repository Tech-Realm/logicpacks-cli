"""Owner-tagged register of the offline / API-down gaps (tests/lpc_e2e/test_e2e_offline.py KNOWN_GAPS).

Each entry in BUGS is one root cause: the owning milestone (LPC-BRIEF.md "File ownership"), the files to change, what happens
today, what is wanted, and the repro test in tests/lpc_e2e/test_offline_gap_repros.py that shows it in seconds.
KNOWN_GAPS in the suite points at these ids; every cell the suite marks xfail names its bug and owner.

When an owner fixes a bug:
  1. its repro test turns red ("unexpected success"): drop its @gap marker;
  2. the suite reports the KNOWN_GAPS entries of that bug as stale: delete them;
  3. delete the BUGS entry and the repro class (test_register_is_consistent checks they agree).
The triage write-up with counts: tests/lpc_e2e/OFFLINE-GAPS.md.
Fixed and gone from here: OFF-01..05 (lp/lpc/netfetch.py, regression tests in the repro file).
"""

# id -> owner (milestone), files, now (what happens), want (what it should do), repro (TestCase class in the repro file)
BUGS = {
    "OFF-06": {
        "owner": "M14a", "files": ["lp/lpc/cmd_login.py (whoami, credits_line, _money)"],
        "now": "signed in with nothing cached and the API down, `lpc whoami` prints '@?' and 'Credits: AI ?'",
        "want": "words for what is not known ('handle not known yet', 'credits: not known (API not answering)'), never a bare '?'",
        "repro": "Off06WhoamiPlaceholders",
    },
    "OFF-07": {
        "owner": "M14a", "files": ["lp/lpc/cmd_login.py (do_login, _human)"],
        "now": "with a key and the API down, `lpc login` swallows account.Offline and says 'Already signed in as @? ...' (exit 0); "
               "--json gives {already: true, handle: null} with no word about the API",
        "want": "say the LogicPacks API is not answering (the key is kept, credits not checked); --json carries api: false",
        "repro": "Off07LoginAlreadyOffline",
    },
    "OFF-08": {
        "owner": "M14a", "files": ["lp/lpc/cmd_init.py"],
        "now": "signed in with the API down, `lpc init` says 'account signed_in' (handle null) and never checks or says the API "
               "is not answering",
        "want": "the same OFFLINE_TEXT line the signed-out path prints; --json carries api: false",
        "repro": "Off08InitSignedInOffline",
    },
}

OWNERS = {"M0": "core (lp/lpc router, binaries, update)", "M4": "creative/gen", "M5": "gpu", "M7": "share transport",
          "M14a": "login/account"}


def label(bug_id):
    """'OFF-01 (owner M0, lp/lpc/binaries.py ...)' for test output."""
    b = BUGS[bug_id]
    return "%s (owner %s, %s)" % (bug_id, b["owner"], "; ".join(b["files"]))
