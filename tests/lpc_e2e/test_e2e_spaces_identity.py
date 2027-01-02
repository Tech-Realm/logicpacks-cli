"""Spaces identity, sync and share, end to end: the real `lpc` (python -m lp.lpc.main, separate processes) against the fake
LogicPacks API (tests/fakes/fake_lp_api.py). The contract these tests hold is docs/dev/lpc-spaces-identity-contract.md.

  * before sign-in: spaces are local (owner `local`), nothing is sent anywhere
  * after `lpc login`: the account is known, but spaces need this computer's signing key: sync = claim_needed, said plainly
  * `lpc spaces claim` (and `lpc spaces new --sync`, which claims by itself): POST /v1/users {handle, pubkey}, self-signed;
    a handle whose key lives on another computer -> exit 13 with `lp device approve CODE`; local spaces stay local and stay
    the default (never uploaded by a claim)
  * sync and share: own synced spaces, a space a friend shares read / write, access removed -> local copy only
  * the API down or failing: exit 4 for what needs it, every local command still works; never a traceback, never a secret

Only fake lpqa_ handles on a 127.0.0.1 fake: no real account is used, nothing leaves this computer, nothing is paid.
Portable: temp folders, os.path, sys.executable; no POSIX-only calls (runs on Windows, Linux and macOS).
    python3 -m unittest tests.lpc_e2e.test_e2e_spaces_identity
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.fakes.fake_lp_api import FakeLpApi, start_fake_api  # noqa: E402

ME = "lpqa_fake"            # the fake account `lpc login` signs in to (FakeLpApi default handle)
FRIEND = "lpqa_friend"      # another (fake) person who shares a space with ME

# what `lp login --handle` leaves on a computer: a signing key in the local vault and config handle (no registration)
SEED_IDENTITY = r"""
import sys
from lp import client, util
client.identity(create=True, device=True)
c = util.config()
c["handle"] = sys.argv[1]
util.save_config(c)
"""


def setUpModule():
    try:
        import cryptography  # noqa: F401  (lp's vault and signatures; without it lp would try to pip-install it mid-test)
    except ImportError:
        raise unittest.SkipTest("needs the `cryptography` package (a logicpacks dependency): pip install -e .")


def http(api, method, path, body=None, signer=None):
    """A call to the fake as another person would make it (signed with signer=(handle, sk)), without lp's client."""
    raw = json.dumps(body).encode() if body is not None else b""
    h = {"Content-Type": "application/json"}
    if signer:
        h.update(FakeLpApi.sign_headers(signer[0], signer[1], method, path, raw))
    req = urllib.request.Request(api.url + path, data=raw if method not in ("GET", "HEAD") else None, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        finally:
            e.close()


class SpacesIdentityE2E(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-spaces-id-")
        self.outputs = []

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    # ------------------------------------------------------------------------------------------------ helpers
    def env(self, api):
        return api.child_env(home=self.home, PYTHONPATH=ROOT, LPC_NO_BROWSER="1", NO_PROXY="127.0.0.1,localhost",
                             LPC_API_TIMEOUT="4", PYTHONIOENCODING="utf-8")

    def lpc(self, api, *args, code=0):
        """Run lpc; check the exit code; --json runs must print exactly one JSON object (returned), never a traceback."""
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=self.home, env=self.env(api),
                           capture_output=True, text=True, timeout=180, encoding="utf-8")
        self.outputs.append(r.stdout + r.stderr)
        what = "lpc %s -> %s\nstdout: %s\nstderr: %s" % (" ".join(args), r.returncode, r.stdout[-2000:], r.stderr[-2000:])
        self.assertNotIn("Traceback (most recent call last)", r.stdout + r.stderr, what)
        if code is not None:
            self.assertEqual(r.returncode, code, what)
        if "--json" in args:
            d = json.loads(r.stdout)            # strict: the whole stdout is one JSON object
            self.assertIsInstance(d, dict, what)
            self.assertEqual(d.get("ok"), r.returncode == 0, what)
            if r.returncode:
                self.assertEqual(d.get("exit_code"), r.returncode, what)
                self.assertTrue(d["error"]["message"], what)
            return d
        return r

    def login(self, api):
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "login", "--no-open", "--json"], cwd=self.home, env=self.env(api),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            api.wait_for("POST", "/v1/web/access/device/start", timeout=60)
            api.approve(wait=5)
            out, err = p.communicate(timeout=90)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        self.outputs.append(out + err)
        self.assertEqual(p.returncode, 0, err)
        d = json.loads(out)
        self.assertEqual(d["handle"], ME)
        return d

    def seed_identity(self, api, handle):
        r = subprocess.run([sys.executable, "-c", SEED_IDENTITY, handle], cwd=self.home, env=self.env(api), capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)

    def config(self):
        with open(os.path.join(self.home, ".logicpacks", "config.json"), encoding="utf-8") as f:
            return json.load(f)

    def friend_space(self, api, slug="team", notes=None):
        """FRIEND makes FRIEND/<slug> on the fake registry (signed HTTP, not lpc) with some notes. Returns FRIEND's signer."""
        signer = api.new_identity(FRIEND)
        self.assertEqual(http(api, "POST", "/v1/ledgers", {"slug": slug, "title": "Team notes"}, signer)[0], 200)
        files = [{"path": p, "text": t, "base": None} for p, t in (notes or {"onboarding.md": "# Onboarding\n\nvpn first\n"}).items()]
        st, r = http(api, "PUT", "/v1/ledgers/%s/%s/files" % (FRIEND, slug), {"files": files}, signer)
        self.assertEqual((st, r["conflicts"]), (200, []))
        return signer

    def assert_clean(self, api):
        """No fake secret in any output, no secret in a URL, and no identity key or vault value in what lpc printed."""
        self.assertEqual(api.secrets_seen_in("\n".join(self.outputs)), [])
        self.assertEqual(api.violations, [])
        for o in self.outputs:
            self.assertNotRegex(o, r"lpk_fake[A-Za-z0-9_]{6,}")

    def ledger_calls_signed_by(self, api):
        return {next((v for k, v in r["headers"].items() if k.lower() == "x-lp-user"), None) for r in api.find(None, "/v1/ledgers*")}

    # ------------------------------------------------------------------------------------------------ identity
    def test_before_sign_in_spaces_are_local_and_nothing_is_sent(self):
        with start_fake_api("ok") as api:
            ls = self.lpc(api, "spaces", "ls", "--json")
            self.assertEqual((ls["handle"], ls["signed_in"], ls["account"], ls["sync"], ls["api"]),
                             ("local", False, None, "local", "skipped"))
            n = self.lpc(api, "note", "new", "Before login", "--body", "kiwi plan", "--json")
            self.assertEqual(n["space"], "local/main")
            self.assertNotIn("sync", n)                                  # a local space never tries to sync
            self.assertEqual(self.lpc(api, "spaces", "ls", "--json")["spaces"][0]["id"], "local/main")
            r = self.lpc(api, "spaces", "claim", "--json", code=3)       # nothing to claim for: not signed in
            self.assertEqual(r["error"]["code"], "not_signed_in")
            self.assertIn("lpc login", r["error"]["message"])
            r = self.lpc(api, "spaces", "new", "demo", "--sync", "--json", code=3)
            self.assertEqual(r["error"]["code"], "not_signed_in")
            self.assertEqual(api.requests, [])                            # not one request: local first means local
            self.assert_clean(api)

    def test_login_claim_keeps_local_spaces_and_syncs_new_ones(self):
        with start_fake_api("ok") as api:
            self.lpc(api, "note", "new", "Early idea", "--body", "written before sign-in: kiwi", "--json")
            self.login(api)
            ls = self.lpc(api, "spaces", "ls", "--json")
            # signed in to the account, but spaces cannot sign yet: said plainly, with the one command that fixes it
            self.assertEqual((ls["account"], ls["handle"], ls["signed_in"], ls["sync"], ls["api"]),
                             (ME, "local", False, "claim_needed", "skipped"))
            self.assertIn("lpc spaces claim", ls["hint"])
            txt = self.lpc(api, "spaces", "ls")
            self.assertIn("lpc spaces claim", txt.stdout)
            self.assertFalse(api.find(None, "/v1/ledgers*"))

            c = self.lpc(api, "spaces", "claim", "--json")
            self.assertEqual((c["handle"], c["account"], c["claimed"], c["already"], c["local_spaces"]),
                             (ME, ME, True, False, ["local/main"]))
            self.assertIn("never uploaded", c["note"])
            claim = api.find("POST", "/v1/users")
            self.assertEqual([(x["status"], x["body"]["handle"]) for x in claim], [(200, ME)])
            self.assertNotIn("secret", json.dumps(claim[0]["body"]))     # {handle, pubkey}: the public half only
            self.assertIn(ME, api.handles())
            self.assertEqual(self.config()["handle"], ME)

            again = self.lpc(api, "spaces", "claim", "--json")           # idempotent: no second registration
            self.assertEqual((again["claimed"], again["already"]), (False, True))
            self.assertEqual(len(api.find("POST", "/v1/users")), 1)

            ls = self.lpc(api, "spaces", "ls", "--refresh", "--json")
            self.assertEqual((ls["handle"], ls["signed_in"], ls["sync"], ls["api"]), (ME, True, "ready", "online"))
            self.assertNotIn("hint", ls)
            # the notes written before sign-in are still the default space: not hidden behind an empty <handle>/main
            notes = self.lpc(api, "note", "ls", "--json")
            self.assertEqual((notes["space"], [x["title"] for x in notes["notes"]]), ("local/main", ["Early idea"]))
            hit = self.lpc(api, "note", "search", "kiwi", "--json")["results"][0]
            self.assertEqual(hit["ref"], "local/main:early-idea")

            d = self.lpc(api, "spaces", "new", "demo", "--sync", "--json")
            self.assertEqual((d["space"], d["synced"], d.get("claimed")), (ME + "/demo", True, None))
            n = self.lpc(api, "note", "new", "Synced", "--body", "this one goes up", "--space", "demo", "--json")
            self.assertEqual((n["space"], n["sync"]), (ME + "/demo", "ok"))
            self.assertIn("this one goes up", api._ledgers[ME + "/demo"]["files"]["synced.md"]["text"])
            # the claim never uploaded the local space
            self.assertEqual(sorted(api._ledgers), [ME + "/demo"])
            self.assertFalse([f for lg in api._ledgers.values() for f in lg["files"].values() if "kiwi" in f["text"]])
            calls = api.find(None, "/v1/ledgers*")
            self.assertEqual({x["auth"] for x in calls}, {"signed"})
            self.assertEqual(self.ledger_calls_signed_by(api), {ME})
            self.assertEqual({x["status"] for x in calls}, {200})
            self.assert_clean(api)

    def test_new_sync_claims_the_account_handle_by_itself(self):
        with start_fake_api("ok") as api:
            self.login(api)
            d = self.lpc(api, "spaces", "new", "work", "--sync", "--json")
            self.assertEqual((d["space"], d["synced"], d["claimed"]), (ME + "/work", True, ME))
            self.assertEqual([x["status"] for x in api.find("POST", "/v1/users")], [200])
            self.assertIn(ME + "/work", api._ledgers)
            self.assert_clean(api)

    def test_a_handle_held_by_another_computer_needs_approval_there(self):
        with start_fake_api("ok") as api:
            api.new_identity(ME)                          # ME already signs spaces on another computer
            self.login(api)
            r = self.lpc(api, "spaces", "claim", "--json", code=13)
            self.assertEqual(r["error"]["code"], "forbidden")
            code = re.search(r"lp device approve (\d{4}-\d{4})", r["error"]["message"])
            self.assertTrue(code, r["error"]["message"])
            self.assertIn("lpc spaces claim", r["error"]["message"])
            self.assertEqual(api.find("POST", "/v1/users")[-1]["status"], 409)
            self.assertNotIn("handle", self.config())     # nothing half-done: still claim_needed
            self.assertEqual(self.lpc(api, "spaces", "ls", "--json")["sync"], "claim_needed")
            r = self.lpc(api, "spaces", "new", "x", "--sync", "--json", code=13)   # the auto-claim says the same
            self.assertIn("lp device approve", r["error"]["message"])
            self.assertNotIn(ME + "/x", api._ledgers)
            api.approve_device_link()                     # `lp device approve CODE` on the other computer
            c = self.lpc(api, "spaces", "claim", "--json")
            self.assertEqual((c["handle"], c["claimed"]), (ME, True))
            self.assertEqual(self.lpc(api, "spaces", "new", "x", "--sync", "--json")["space"], ME + "/x")
            self.assert_clean(api)

    def test_claim_refusals(self):
        with start_fake_api("ok") as api:
            self.login(api)
            r = self.lpc(api, "spaces", "claim", "--handle", "local", "--json", code=13)    # the local-only owner name
            self.assertIn("only on this computer", r["error"]["message"])
            r = self.lpc(api, "spaces", "claim", "--handle", "No!", "--json", code=1)
            self.assertIn("not a handle", r["error"]["message"])
            r = self.lpc(api, "spaces", "claim", "--handle", "admin", "--json", code=1)     # the registry's reserved names
            self.assertIn("reserved", r["error"]["message"])
            self.assertFalse([x for x in api.find("POST", "/v1/users") if x["body"]["handle"] in ("local", "no!")])
            self.assertEqual(api.handles(), [])
            self.assert_clean(api)

    def test_mismatch_between_account_and_spaces_key(self):
        with start_fake_api("ok") as api:
            self.seed_identity(api, "lpqa_other")          # this computer's spaces sign as another handle
            api.new_identity("lpqa_other")
            self.login(api)
            ls = self.lpc(api, "spaces", "ls", "--json")
            self.assertEqual((ls["handle"], ls["account"], ls["sync"]), ("lpqa_other", ME, "mismatch"))
            self.assertIn("--force", ls["hint"])
            r = self.lpc(api, "spaces", "claim", "--json", code=13)
            self.assertIn("lpqa_other", r["error"]["message"])
            self.assertFalse(api.find("POST", "/v1/users"))
            c = self.lpc(api, "spaces", "claim", "--force", "--json")
            self.assertEqual((c["handle"], c["claimed"]), (ME, True))
            self.assertEqual(self.lpc(api, "spaces", "ls", "--json")["sync"], "ready")
            self.assert_clean(api)

    def test_the_registry_refuses_a_handle_this_computer_does_not_own(self):
        """The registry's owner check (lpc/wf-registry-users-owner-check): a key that signs as @ME makes no second handle, even
        with --force, and nothing changes here."""
        with start_fake_api("ok") as api:
            self.login(api)
            self.lpc(api, "spaces", "claim", "--json")
            r = self.lpc(api, "spaces", "claim", "--handle", "lpqa_second", "--force", "--json", code=1)
            self.assertIn("already signs as @" + ME, r["error"]["message"])
            self.assertEqual(api.find("POST", "/v1/users")[-1]["status"], 403)
            self.assertEqual((self.config()["handle"], api.handles()), (ME, [ME]))
            self.assertEqual(self.lpc(api, "spaces", "ls", "--json")["sync"], "ready")
            self.assert_clean(api)

    # ------------------------------------------------------------------------------------------------ share
    def test_a_shared_space_read_then_write_then_removed(self):
        with start_fake_api("ok") as api:
            friend = self.friend_space(api)
            self.login(api)
            self.lpc(api, "spaces", "claim", "--json")
            lid = FRIEND + "/team"
            ls = self.lpc(api, "spaces", "ls", "--refresh", "--json")
            self.assertNotIn(lid, [x["id"] for x in ls["spaces"]])          # not shared yet: not listed

            api.share_ledger(lid, ME, "read")
            ls = self.lpc(api, "spaces", "ls", "--refresh", "--json")
            team = next(x for x in ls["spaces"] if x["id"] == lid)
            self.assertEqual((team["group"], team["role"], team["owner"], team["synced"]), ("shared", "read", FRIEND, True))
            notes = self.lpc(api, "note", "ls", "--space", lid, "--json")      # syncs: pulls the friend's note
            self.assertEqual([x["note"] for x in notes["notes"]], ["onboarding"])
            body = self.lpc(api, "note", "read", lid + ":onboarding", "--json")["body"]
            self.assertIn("vpn first", body)
            # a bare slug that is not yours resolves to the one space shared with you
            self.assertEqual(self.lpc(api, "note", "ls", "--space", "team", "--json")["space"], lid)

            r = self.lpc(api, "note", "new", "Mine", "--body", "hello", "--space", lid, "--json", code=13)
            self.assertEqual(r["error"]["code"], "forbidden")
            self.assertIn("write access", r["error"]["message"])
            self.assertEqual(sorted(api._ledgers[lid]["files"]), ["onboarding.md"])

            api.share_ledger(lid, ME, "write")
            n = self.lpc(api, "note", "new", "Mine", "--body", "hello from me", "--space", lid, "--json")
            self.assertEqual(n["sync"], "ok")
            self.assertIn("hello from me", api._ledgers[lid]["files"]["mine.md"]["text"])
            self.assertIn("@" + ME, api._ledgers[lid]["files"]["mine.md"]["text"])       # the author line names ME
            st, m = http(api, "GET", "/v1/ledgers/%s/members" % lid, signer=friend)
            self.assertEqual((st, m["members"]), (200, [{"handle": ME, "role": "write"}]))

            self.assertEqual(http(api, "DELETE", "/v1/ledgers/%s/members/%s" % (lid, ME), signer=friend)[0], 200)
            ls = self.lpc(api, "spaces", "ls", "--refresh", "--json")
            team = next(x for x in ls["spaces"] if x["id"] == lid)
            self.assertTrue(team.get("removed"))                              # the local copy stays, marked
            o = self.lpc(api, "spaces", "open", lid, "--no-open", "--json")
            self.assertEqual((o["removed"], o["offline"], o["total"]), (True, False, 2))
            r = self.lpc(api, "note", "new", "After", "--body", "x", "--space", lid, "--json", code=13)
            self.assertIn("no access", r["error"]["message"])
            self.assertEqual(self.ledger_calls_signed_by(api) - {FRIEND}, {ME})
            self.assert_clean(api)

    # ------------------------------------------------------------------------------------------------ degrade
    def test_api_down_or_failing_is_said_plainly_and_local_work_goes_on(self):
        with start_fake_api("ok") as api:
            self.login(api)
            api.set_mode("down")
            r = self.lpc(api, "spaces", "claim", "--json", code=4)
            self.assertEqual(r["error"]["code"], "api_unavailable")
            self.assertIn("did not answer", r["error"]["message"])
            self.assertNotIn("handle", self.config())
            ls = self.lpc(api, "spaces", "ls", "--json")                   # still answers, from this computer
            self.assertEqual(ls["sync"], "claim_needed")
            self.assertEqual(self.lpc(api, "note", "new", "Offline note", "--body", "still works", "--json")["space"], "local/main")
            r = self.lpc(api, "spaces", "new", "cloud", "--sync", "--json", code=4)
            self.assertEqual(r["error"]["code"], "api_unavailable")       # the auto-claim could not reach the API: said so
            self.assertIn("did not answer", r["error"]["message"])
            self.assertIn("without --sync", r["error"]["hint"])

            api.set_mode("err5xx")
            self.assertEqual(self.lpc(api, "spaces", "claim", "--json", code=4)["error"]["code"], "api_unavailable")

            api.set_mode("ok")
            self.lpc(api, "spaces", "claim", "--json")
            self.lpc(api, "spaces", "new", "cloud", "--sync", "--json")
            api.set_mode("down")
            ls = self.lpc(api, "spaces", "ls", "--refresh", "--json")
            self.assertEqual((ls["api"], ls["sync"]), ("offline", "ready"))
            self.assertIn("did not answer", self.lpc(api, "spaces", "ls", "--refresh").stdout)
            n = self.lpc(api, "note", "new", "Later", "--body", "queued", "--space", "cloud", "--json")
            self.assertEqual(n["sync"], "later")                           # saved here, syncs when the API is back
            self.assertIn("syncs when", n["note_sync"])
            api.set_mode("ok")
            s = self.lpc(api, "note", "ls", "--space", "cloud", "--json")
            self.assertNotIn("offline", s)
            self.assertIn("queued", api._ledgers[ME + "/cloud"]["files"]["later.md"]["text"])
            self.lpc(api, "spaces", "ls", "--offline", "--json")           # --offline: no request at all
            self.assert_clean(api)


if __name__ == "__main__":
    unittest.main()
