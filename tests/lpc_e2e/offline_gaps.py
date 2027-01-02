"""Owner-tagged register of the offline / API-down gaps (tests/lpc_e2e/test_e2e_offline.py KNOWN_GAPS).

Each entry in BUGS is one root cause: the owning milestone (LPC-BRIEF.md "File ownership"), the files to change, what happens
today, what is wanted, and the repro test in tests/lpc_e2e/test_offline_gap_repros.py that shows it in seconds.
KNOWN_GAPS in the suite points at these ids; every cell the suite marks xfail names its bug and owner.

When an owner fixes a bug:
  1. its repro test turns red ("unexpected success"): drop its @gap marker;
  2. the suite reports the KNOWN_GAPS entries of that bug as stale: delete them;
  3. delete the BUGS entry and the repro class (test_register_is_consistent checks they agree).
The triage write-up with counts: tests/lpc_e2e/OFFLINE-GAPS.md.
"""

# id -> owner (milestone), files, now (what happens), want (what it should do), repro (TestCase class in the repro file)
BUGS = {
    "OFF-01": {
        "owner": "M0", "files": ["lp/lpc/binaries.py (fetch_manifest)"],
        "now": "the binaries manifest fetch puts urllib's text in the message: 'cannot read the binaries manifest <url>: "
               "<urlopen error [Errno 61] Connection refused>' or 'HTTP Error 503: Service Unavailable'; `lpc update` and "
               "`lpc mail` (no lpmail binary yet) show it as it is",
        "want": "a plain sentence that the download server is not answering (and what still works), no library text",
        "repro": "Off01ManifestRawError",
    },
    "OFF-02": {
        "owner": "M0", "files": ["lp/lpc/binaries.py (fetch_manifest timeout=15)"],
        "now": "a server that accepts the connection and never answers holds `lpc update` / `lpc mail` for 15 s",
        "want": "give up within the 8 s budget (a short connect/read timeout), then the same plain sentence",
        "repro": "Off02ManifestSlow",
    },
    "OFF-03": {
        "owner": "M0", "files": ["lp/lpc/cmd_update.py"],
        "now": "every BinError becomes exit 1 'error', also when the manifest server cannot be reached",
        "want": "exit 12 network (documented in lpc update's exits) when the manifest cannot be fetched",
        "repro": "Off03UpdateExitCode",
    },
    "OFF-04": {
        "owner": "M7", "files": ["lp/lpc/cloudflared.py (ensure)"],
        "now": "'lpc share: could not download cloudflared: <urlopen error Tunnel connection failed: 503 Service Unavailable>' "
               "(or '[Errno 61] Connection refused')",
        "want": "a plain sentence that GitHub (where cloudflared comes from) cannot be reached, exit 12 network as today",
        "repro": "Off04CloudflaredRawError",
    },
    "OFF-05": {
        "owner": "M7", "files": ["lp/lpc/cloudflared.py (_fetch timeout=120)"],
        "now": "with the network path silent (accepts, never answers) `lpc share` waits 120 s per read: killed at 30 s in the suite",
        "want": "a connect/first-byte timeout within the 8 s budget (a slow but moving download may take longer)",
        "repro": "Off05CloudflaredHang",
    },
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
    "OFF-09": {
        "owner": "M4", "files": ["lp/lpc/cmd_gen.py (pick)", "lp/lpc/account.py (Credentials route when api is None)"],
        "now": "signed in, no API probe cached yet: the route is 'credits', the gateway gives no models, and pick() ends in the "
               "generic 'no image model you can use here ... or sign in to LogicPacks' (exit 1 error) to a signed-in user",
        "want": "say the LogicPacks API is not answering so credits are off (own keys still work); exit 4 api_unavailable",
        "repro": "Off09GenFreshOffline",
    },
    "OFF-10": {
        "owner": "M4", "files": ["lp/lpc/cmd_gen.py (GATEWAY_WAIT = 6.0)", "lp/agent.py (503 retry honours Retry-After)"],
        "now": "a 503 from the gateway is retried (Retry-After honoured up to 20 s) while gen waits GATEWAY_WAIT = 6 s: every "
               "signed-in `lpc gen` and `gen --models` takes ~6 s against a 5 s budget; --models does it even with the 'down' "
               "state cached",
        "want": "a 503 answers at once (no retry for a model list), and gen skips the gateway when the cached probe says down",
        "repro": "Off10Gen503Slow",
    },
    "OFF-11": {
        "owner": "M4", "files": ["lp/lpc/cmd_gen.py (fail_code, SPEC exits)"],
        "now": "second run (the 'down' state cached): NoRoute exits 3 not_signed_in while its message says the API is not "
               "answering; api_unavailable is not in gen's documented exits",
        "want": "exit 4 api_unavailable when the reason is the API (Credentials.api is False), and the SPEC lists it",
        "repro": "Off11GenWarmExitCode",
    },
    "OFF-12": {
        "owner": "M4", "files": ["lp/lpc/cmd_gen.py (_do --models)"],
        "now": "`lpc gen image --models` signed in with the API down lists nothing and says 'add your own key ... or sign in' to a "
               "signed-in user; --json {ok: true, models: []} with no api field",
        "want": "say credits' models are not listed because the API is not answering; --json carries api: false",
        "repro": "Off12GenModelsSilent",
    },
}

OWNERS = {"M0": "core (lp/lpc router, binaries, update)", "M4": "creative/gen", "M5": "gpu", "M7": "share transport",
          "M14a": "login/account"}


def label(bug_id):
    """'OFF-01 (owner M0, lp/lpc/binaries.py ...)' for test output."""
    b = BUGS[bug_id]
    return "%s (owner %s, %s)" % (bug_id, b["owner"], "; ".join(b["files"]))
