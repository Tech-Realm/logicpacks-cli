"""Low packs/sharing bugs, sweep round 3 batch A2 (e2e-swarm/bugs/r2-packs-*, r3-packs-*, r4-packs-*, r5-packs-* in lp-A.tsv).
No network: mocks and local folders only."""
import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-low3-a2-"))
os.environ.setdefault("LP_NO_UPDATE_CHECK", "1")
from lp import cli, util  # noqa: E402
from lp.util import LpError  # noqa: E402


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    rc = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def _capture(fn, *a, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a, **kw)
    return rc, out.getvalue(), err.getvalue()


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class Home(unittest.TestCase):
    """Each test gets its own LP_HOME (file vault) and HOME, no sign-in, and an unreachable registry."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-low3-a2-")
        env = {"LP_HOME": os.path.join(self.tmp, "lp"), "HOME": self.tmp, "LP_MASTER_BACKEND": "file", "LP_NO_UPDATE_CHECK": "1",
               "LP_NO_NOTICES": "1", "LP_REGISTRY": "http://127.0.0.1:9"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in ("LOGICPACKS_API_KEY", "LP_AGENT", "LP_MCP_TOOLS", "LP_NO_FETCH", "LP_SPACES_PATH"):
            os.environ.pop(k, None)
        util.uncache("")
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def config(self, **kw):
        c = util.config()
        c.update(kw)
        util.save_config(c)

    def space(self, sid, packs=("qa-echo",), bundle=None):
        root = util.path("spaces", sid)
        _write(os.path.join(root, "space.yaml"), "id: %s\ntitle: %s\ncategory: testing\nvisibility: private\nowner: x\nenv: []\n" % (sid, sid))
        for p in packs:
            _write(os.path.join(root, p, "pack.yaml"), "name: %s\nversion: 0.1.1\ncategory: testing\nsummary: echo\n"
                                                         "needs: {env: [], tools: []}\n" % p)
            _write(os.path.join(root, p, "spec", "SPEC.md"), "# %s\n" % p)
        if bundle is not None:
            from lp import simple
            simple._save_state(root, bundle)
        return root


def _registry(get=None, post=None, delete=None):
    reg = mock.MagicMock()
    if get is not None:
        reg.get.side_effect = get
    if post is not None:
        reg.post.side_effect = post
    if delete is not None:
        reg.delete.side_effect = delete
    return mock.MagicMock(return_value=reg)


# ---------------------------------------------------------------- r2-packs-expired-grant-says-revoked
class GrantState(Home):
    def test_a_grant_past_its_ttl_is_expired_not_revoked(self):
        from lp import keycmds
        past = int(time.time()) - 30
        self.assertEqual(keycmds.grant_state({"status": "revoked", "exp": past}), "expired")
        self.assertEqual(keycmds.grant_state({"status": "revoked", "exp": past, "revoked_at": past - 600}), "revoked")
        self.assertEqual(keycmds.grant_state({"status": "active", "exp": past + 3600}), "active")

    def test_an_old_revoked_grant_is_hidden_by_the_new_active_one(self):
        from lp import keycmds
        now = int(time.time())
        rows = [{"name": "K", "owner": "a", "status": "revoked", "exp": now + 50, "revoked_at": now - 5},
                {"name": "K", "owner": "a", "status": "active", "exp": now + 60}]
        got = keycmds.received_current(rows)
        self.assertEqual([r["status"] for r in got], ["active"])

    def test_run_says_expired_after_the_ttl(self):
        from lp import client, runner
        past = int(time.time()) - 10
        reg = _registry(get=lambda *a, **k: {"received": [{"name": "QA_KEY", "owner": "alice", "status": "revoked", "exp": past}]})
        with mock.patch.object(client, "have_identity", return_value=True), mock.patch.object(client, "Registry", reg):
            msg = runner.missing_reason("QA_KEY")
        self.assertIn("expired", msg)
        self.assertNotIn("revoked", msg)

    def test_key_ls_lists_keys_shared_with_you(self):
        from lp import keycmds
        util.save_json(util.path("remote.json"), {"lp_sealed_abcdefabcdef": {"owner": "alice", "name": "QA_KEY",
                                                                            "exp": int(time.time()) + 600}})
        rc, out, _ = _capture(keycmds.key_ls, argparse.Namespace(json=False))
        self.assertNotIn("no keys", out)
        self.assertIn("QA_KEY", out)
        self.assertIn("shared by @alice", out)


# ---------------------------------------------------------------- r2-packs-push-space-typo-creates-space
class PushSpaceTypo(Home):
    def _check(self, sid, known="alice-team"):
        from lp import client, simple
        self.space(known)
        reg = _registry(get=mock.Mock(side_effect=LpError("registry GET /v1/spaces/%s: 404 not found" % sid)))
        with mock.patch.object(client, "Registry", reg):
            return simple._check_can_write(sid, "alice")

    def test_a_typo_of_a_known_space_is_refused(self):
        from lp import simple
        simple.NEW_SPACE.update(ok=False, made=None)
        with self.assertRaises(LpError) as e:
            self._check("alice-teem")
        self.assertIn("Did you mean alice-team", str(e.exception))
        self.assertIn("--new-space", str(e.exception))

    def test_new_space_flag_and_unlike_ids_go_ahead(self):
        from lp import simple
        simple.NEW_SPACE.update(ok=True, made=None)
        self._check("alice-teem")
        self.assertEqual(simple.NEW_SPACE["made"], "alice-teem")
        simple.NEW_SPACE.update(ok=False, made=None)
        self._check("totally-different-id")
        self.assertEqual(simple.NEW_SPACE["made"], "totally-different-id")

    def test_push_parser_has_new_space(self):
        rc, out, _ = _run(["push", "--help"])
        self.assertIn("--new-space", out)

    def test_409_on_create_is_said_in_words(self):
        from lp import simple
        a = argparse.Namespace(path=".", space="lpqa-team", message=None, public=False, json=False, new_space=False)
        with mock.patch.object(simple, "push", side_effect=LpError("registry POST /v1/spaces: 409 that space id is not available")):
            with self.assertRaises(LpError) as e:
                simple.cmd_push(a)
        self.assertIn("can't push to it", str(e.exception))
        self.assertNotIn("409", str(e.exception))


# ---------------------------------------------------------------- r2-packs-cli-text-sharing-misc / r2-packs-sharing-ledger-wording-r2
class SharingText(Home):
    def test_device_members_have_no_at(self):
        from lp import identity
        self.assertEqual(identity.who_text("~sf4wgcrrsx"), "~sf4wgcrrsx")
        self.assertEqual(identity.who_text("bob"), "@bob")
        reg = _registry(get=lambda *a, **k: {"owner": "alice", "members": [{"handle": "~sf4wgcrrsx", "role": "viewer"}]})
        with mock.patch.object(identity, "_reg", reg):
            rc, out, _ = _capture(identity.cmd_space_members, argparse.Namespace(id="s1", json=False))
        self.assertIn("~sf4wgcrrsx", out)
        self.assertNotIn("@~", out)

    def test_unshare_a_device_says_its_id(self):
        from lp import client, simple
        with mock.patch.object(simple, "resolve_thing", return_value=("pack", "s1/p")), \
                mock.patch.object(client, "Registry", _registry(post=lambda *a, **k: {})):
            line = simple.unshare("s1/p", "~64c3hhpzev")
        self.assertIn("from ~64c3hhpzev", line)
        self.assertNotIn("@~", line)

    def test_link_revoke_and_log_text(self):
        from lp import identity
        reg = _registry(delete=lambda *a, **k: {"revoked": "lk_1", "note": "new redeems get 404; people who already joined keep "
                                                                            "access (remove them with lp space remove)"},
                        get=lambda *a, **k: {"link": {"id": "lk_1", "target": "s1", "status": "used", "uses": 1, "max_uses": 1},
                                             "events": []})
        with mock.patch.object(identity, "_reg", reg):
            _, out, _ = _capture(identity.cmd_link, argparse.Namespace(action="revoke", target="lk_1", json=False))
            _, log, _ = _capture(identity.cmd_link, argparse.Namespace(action="log", target="lk_1", json=False))
        self.assertNotIn("not-found", out)
        self.assertNotIn("404", out)
        self.assertIn("People who already joined", out)
        self.assertNotIn("1/1 used", log)
        self.assertIn("1 of 1 uses", log)

    def test_a_used_up_link_race_is_said_in_words(self):
        from lp import identity
        reg = _registry(get=lambda *a, **k: {"title": "t"},
                        post=mock.Mock(side_effect=LpError("registry POST /v1/links/redeem: 404 not found")))
        with mock.patch.object(identity, "_reg", reg), mock.patch.object(identity, "ensure_device", return_value="~dev"):
            with self.assertRaises(LpError) as e:
                identity.join("LP-ABCD-EFGH-JKLM")
        self.assertIn("used up", str(e.exception))
        self.assertNotIn("404", str(e.exception))

    def test_note_plurals(self):
        from lp import ledger
        self.assertEqual(ledger._n_notes(1), "1 note")
        self.assertEqual(ledger._n_notes(6), "6 notes")

    def test_spaces_search_names_the_category(self):
        from lp import client, packs
        with mock.patch.object(client, "Registry", _registry(get=lambda *a, **k: {"spaces": []})):
            _, out, _ = _capture(packs.spaces_search, argparse.Namespace(query=[], category="nope", json=False))
        self.assertIn("in category nope", out)

    def test_category_guess_needs_whole_words(self):
        from lp import simple
        d = os.path.join(self.tmp, "r2pack")
        _write(os.path.join(d, "README.md"), "# r2 qa pack\n\nAn r2 qa pack for the sweep: it just prints hello.\n")
        self.assertEqual(simple.infer(d)["category"], "general")

    def test_push_says_when_checks_only_test_files(self):
        from lp import simple
        d = os.path.join(self.tmp, "p")
        _write(os.path.join(d, "outcome", "checks.yaml"), "checks:\n  - name: readme\n    run: test -f README.md\n")
        self.assertTrue(simple.files_only_checks(d))
        _write(os.path.join(d, "outcome", "checks.yaml"), "checks:\n  - name: smoke\n    run: python3 code/main.py\n")
        self.assertFalse(simple.files_only_checks(d))

    def test_revoke_counts_one_grant_once(self):
        from lp import client, keycmds
        with mock.patch.object(keycmds, "_local_revoke", return_value=[]), \
                mock.patch.object(keycmds, "close_sent_invites", return_value=[]), \
                mock.patch.object(keycmds, "_reload_keyd"), mock.patch.object(keycmds, "_cancel_key_invites", return_value=[]), \
                mock.patch.object(client, "have_identity", return_value=True), \
                mock.patch.object(client, "Registry", _registry(post=lambda *a, **k: {"revoked": ["g1"]})):
            rc, out, _ = _capture(keycmds.revoke, argparse.Namespace(name="QA_PW", frm="x"))
        self.assertEqual(rc, 0)
        self.assertIn("Revoked 1 grant for QA_PW from @x", out)
        self.assertNotIn("revoked 0", out)

    def test_grantee_calls_are_not_labelled_self(self):
        from lp import overlaycmds
        self.assertEqual(overlaycmds._who_col({"who": "self", "via": "@alice"}), "you(@alice key)")
        self.assertEqual(overlaycmds._who_col({"who": "@bob"}), "@bob")


# ---------------------------------------------------------------- r2-packs-pack-find-bad-clone-hint
class FindHint(Home):
    def test_a_registry_hit_points_at_pack_use_not_space_clone(self):
        from lp import client, packs
        hit = {"space": "lpqa-r2sa-packs", "name": "qa-echo", "category": "testing", "summary": "echo", "needs": {"env": []}}
        with mock.patch.object(client, "Registry", _registry(get=lambda *a, **k: {"packs": [hit]})):
            _, out, _ = _capture(packs.find, argparse.Namespace(query=["echo"], category=None, space=None, json=False))
        self.assertIn("lp pack use lpqa-r2sa-packs/qa-echo", out)
        self.assertNotIn("space clone", out)


# ---------------------------------------------------------------- r2-packs-same-version-local-edits-unflagged
class LocalEdits(Home):
    def test_sync_names_a_same_version_local_edit(self):
        from lp import simple
        root = self.space("lpqa-r2sa-packs")
        good = simple.files_hash(os.path.join(root, "qa-echo"))
        simple._save_state(root, {"qa-echo": {"version": "0.1.1", "hash": good}, "_meta": {"owner": "alice"}})
        self.assertEqual(simple.local_edits(root), [])
        with open(os.path.join(root, "qa-echo", "spec", "SPEC.md"), "a", encoding="utf-8") as f:
            f.write("b edit\n")
        self.assertEqual(simple.local_edits(root), ["qa-echo"])
        with mock.patch.object(simple, "fetch_space", return_value=(root, [], [])):
            rep = simple.sync_bundle_space(root)
        self.assertFalse(rep["ok"])
        self.assertIn("qa-echo", rep["why"])
        self.assertNotIn("up to date", rep["actions"])


# ---------------------------------------------------------------- r2-packs-packs-offline-shows-zero, r3-packs-vault-key-missing-as-network
class PacksOffline(Home):
    def test_packs_lists_local_packs_when_the_registry_fails(self):
        from lp import client, simple
        self.space("lpqa-r2sa-packs")
        reg = _registry(get=mock.Mock(side_effect=LpError("registry GET /v1/me/packs: unreachable: timed out")))
        with mock.patch.object(client, "have_identity", return_value=True), mock.patch.object(client, "Registry", reg):
            rc, out, _ = _capture(simple.cmd_packs, argparse.Namespace(json=False))
        self.assertNotIn("You have 0 packs", out)
        self.assertIn("On this computer: 1 pack in 1 space", out)
        self.assertIn("qa-echo", out)

    def test_a_missing_vault_key_is_not_a_network_problem(self):
        from lp import packs
        t = packs.offline_reason("vault exists but its master key is missing")
        self.assertIn("keychain", t)
        self.assertNotIn("not reachable", t)
        self.assertIn("not reachable", packs.offline_reason("unreachable: timed out"))

    def test_shared_counts_name_packs(self):
        from lp import client, simple
        reg = _registry(get=lambda *a, **k: {"own": [], "shared": [{"space": "s1", "owner": "a", "packs": ["p"], "role": "read"}]})
        with mock.patch.object(client, "have_identity", return_value=True), mock.patch.object(client, "Registry", reg):
            _, out, _ = _capture(simple.cmd_packs, argparse.Namespace(json=False))
        self.assertIn("shared with you: 1 pack in 1 space", out)


# ---------------------------------------------------------------- r4-packs-viewer-stale-versions
class ViewerFreshen(Home):
    def test_pack_use_gets_the_owners_new_version(self):
        from lp import client, simple
        self.config(handle="bob")
        root = self.space("alice-packs")
        simple._save_state(root, {"qa-echo": {"version": "0.1.1", "hash": simple.files_hash(os.path.join(root, "qa-echo"))},
                                  "_meta": {"owner": "alice"}})
        reg = _registry(get=lambda *a, **k: {"packs": [{"name": "qa-echo", "version": "0.1.2"}]})
        with mock.patch.object(client, "Registry", reg), mock.patch.object(simple, "fetch_space", return_value=(root, [], [])) as f:
            msg = simple.freshen(os.path.join(root, "qa-echo"))
        self.assertIn("0.1.2", msg)
        f.assert_called_once_with("alice-packs", only_pack="qa-echo")

    def test_a_changed_copy_is_kept_and_named(self):
        from lp import client, simple
        self.config(handle="bob")
        root = self.space("alice-packs")
        simple._save_state(root, {"qa-echo": {"version": "0.1.1", "hash": "changed"}, "_meta": {"owner": "alice"}})
        reg = _registry(get=lambda *a, **k: {"packs": [{"name": "qa-echo", "version": "0.1.2"}]})
        with mock.patch.object(client, "Registry", reg), mock.patch.object(simple, "fetch_space") as f:
            msg = simple.freshen(os.path.join(root, "qa-echo"))
        f.assert_not_called()
        self.assertIn("your own changes", msg)


# ---------------------------------------------------------------- r4-packs-push-accepts-todo-skeleton
class Skeleton(Home):
    def test_pack_new_skeleton_is_flagged(self):
        from lp import lint, scaffold
        sp = os.path.join(self.tmp, "sp")
        d = scaffold.new_pack(sp, "qa-hello", "testing")
        ph = lint.placeholders(d)
        self.assertTrue(any("summary" in x for x in ph))
        self.assertTrue(any("SPEC.md" in x for x in ph))
        rep = lint.Report()
        lint.lint_pack(d, rep)
        self.assertTrue(any("skeleton text left" in w["msg"] for w in rep.warnings))

    def test_a_written_pack_has_no_placeholders(self):
        from lp import lint, scaffold
        d = scaffold.new_pack(os.path.join(self.tmp, "sp"), "qa-hello", "testing", "Say hello")
        _write(os.path.join(d, "spec", "SPEC.md"), "# qa-hello\n\n## Goal\nPrint hello.\n")
        self.assertEqual(lint.placeholders(d), [])


# ---------------------------------------------------------------- r5-packs-note-read-full-ref
class NoteReadRef(Home):
    def test_note_read_takes_the_ref_add_and_search_print(self):
        from lp import ledger
        note = {"note": "first-note", "title": "First", "category": "Inbox", "_text": "hi"}
        with mock.patch.object(ledger, "me", return_value="alice"), mock.patch.object(ledger, "is_local", return_value=True), \
                mock.patch.object(ledger, "find_note", return_value=note) as fn, \
                mock.patch.object(ledger, "comments_of", return_value=[]):
            rc, out, _ = _capture(ledger.cmd_note, argparse.Namespace(action="read", ledger=None,
                                                                       args=["lpqa_r5p/r5-team:first-note"], json=True))
        fn.assert_called_once_with("lpqa_r5p/r5-team", "first-note")
        self.assertEqual(json.loads(out)["ledger"], "lpqa_r5p/r5-team")


# ---------------------------------------------------------------- r5-packs-key-add-packs-bare-name-cwd
class KeyScopeFromPackFolder(Home):
    def test_bare_name_from_the_pack_source_folder_is_saved_as_space_pack(self):
        from lp import keycmds
        self.space("alice-packs")
        work = os.path.join(self.tmp, "work")
        _write(os.path.join(work, "qa-echo", "pack.yaml"), "name: qa-echo\nversion: 0.1.1\ncategory: testing\nsummary: echo\n")
        os.chdir(work)
        self.assertEqual(keycmds.scope_packs("qa-echo"), ["alice-packs/qa-echo"])


# ---------------------------------------------------------------- r5-packs-consent-dialog-orphaned
@unittest.skipIf(os.name == "nt" or not os.path.exists("/bin/sh"), "POSIX only")
class ConsentDialogDiesWithLp(Home):
    def test_the_dialog_ends_when_lp_is_killed(self):
        from lp import consent
        fake = os.path.join(self.tmp, "fake-osascript")
        pidf = os.path.join(self.tmp, "dialog.pid")
        _write(fake, "#!/bin/sh\necho $$ > %s\nexec sleep 60\n" % pidf)
        os.chmod(fake, 0o755)
        parent = subprocess.Popen(["sleep", "60"])
        w = subprocess.Popen(consent.watched(fake, "display dialog", parent=parent.pid))
        try:
            t0 = time.time()
            while not (os.path.exists(pidf) and open(pidf).read().strip()) and time.time() - t0 < 10:
                time.sleep(0.1)
            dpid = int(open(pidf).read().strip())
            parent.kill()
            parent.wait()
            w.wait(timeout=15)
            with self.assertRaises(OSError):
                os.kill(dpid, 0)
        finally:
            for p in (parent, w):
                if p.poll() is None:
                    p.kill()


# ---------------------------------------------------------------- r4-packs-run-missing-command-traceback
class RunMissingCommand(Home):
    def test_command_not_found_is_rc127(self):
        from lp import runner
        with mock.patch.object(runner, "prepare_env", return_value=({}, None)):
            rc, out, err = _run(["run", "--", "/nonexistent/lp-no-such-cmd"])
        self.assertEqual(rc, 127)
        self.assertIn("command not found", err)


# ---------------------------------------------------------------- r4-packs-invite-accept-no-id
class InviteAcceptNoId(Home):
    def test_accept_without_an_id_asks_which_invite(self):
        rc, out, err = _run(["invite", "accept"])
        self.assertNotEqual(rc, 0)
        self.assertIn("which invite?", err + out)
        self.assertNotIn("which repo", err + out)


# ---------------------------------------------------------------- r4-packs-raw-registry-errors
class RawRegistryErrors(Home):
    def test_registry_refusals_in_words(self):
        from lp import simple
        e = simple.plain_registry_error(LpError("registry POST /v1/invites/i_1/accept: 409 invite already accepted"),
                                        "could not accept invite i_1")
        self.assertIn("already accepted", str(e))
        self.assertNotIn("registry POST", str(e))
        e = simple.plain_registry_error(LpError("registry POST /v1/invites: 400 you cannot invite yourself"), "could not share x")
        self.assertIn("that is you", str(e))

    def test_pack_use_json_error_is_json_and_names_what_was_asked(self):
        rc, out, err = _run(["pack", "use", "@nobody_xyz/none", "--json"])
        self.assertEqual(rc, 1)
        d = json.loads(out)
        self.assertFalse(d["ok"])
        self.assertIn("@nobody_xyz/none", d["error"])


# ---------------------------------------------------------------- r5-packs-share-pack-ttl-ignored, r5-packs-sharing-wording-nits
class ShareWording(Home):
    def test_ttl_on_a_space_share_is_refused(self):
        from lp import simple
        self.space("alice-packs")
        with mock.patch.object(simple, "share") as sh:
            with self.assertRaises(LpError) as e:
                simple.cmd_share(argparse.Namespace(name="alice-packs", to="@bob", user=None, role=None, ttl="1h", notify=None))
        sh.assert_not_called()
        self.assertIn("--ttl is for keys only", str(e.exception))

    def test_owner_is_not_told_to_ask_the_owner(self):
        from lp import packs
        self.config(handle="alice")
        root = self.space("alice-packs")
        _write(os.path.join(root, "qa-echo", "pack.yaml"), "name: qa-echo\nversion: 0.1.1\ncategory: testing\nsummary: echo\n"
                                                            "needs: {env: [QA_TOKEN], tools: []}\n")
        with mock.patch.dict(os.environ, {"LP_NO_FETCH": "1"}):
            rc, out, _ = _capture(packs.use, argparse.Namespace(pack="alice-packs/qa-echo", json=False, route=None))
        self.assertIn("MISSING", out)
        self.assertNotIn("ask the owner", out)


# ---------------------------------------------------------------- r5-packs-sharing-wording-nits (6): host up
class HostUpProgress(Home):
    def test_host_up_says_what_it_is_doing(self):
        from lp import client, tunnel
        said = []
        with mock.patch.object(tunnel.keyd, "ensure_running", return_value={"relay_port": 1}), \
                mock.patch.object(tunnel, "start_quick_tunnel", return_value=(None, "https://x.example")), \
                mock.patch.object(tunnel, "_health", return_value=True), \
                mock.patch.object(client, "have_identity", return_value=False):
            url, ok = tunnel.host_up(say=said.append)
        self.assertTrue(ok)
        self.assertTrue(said and "starting" in said[0])


# ---------------------------------------------------------------- r3-packs-mcp-139-tools, r2-packs-mcp-missing-unshare-raw-errors
class McpTools(Home):
    def test_tool_groups_and_capped_clients(self):
        from lp import mcp
        core = mcp.tool_list("core", client="")
        self.assertLessEqual(len(core), mcp.TOOL_CAP)
        self.assertIn("search_packs", {t["name"] for t in core})
        self.assertLessEqual(len(mcp.tool_list(client="codex-mcp-client")), 128)
        self.assertEqual(len(mcp.tool_list(client="claude-code")), len(mcp.TOOLS))
        self.assertEqual({t["name"] for t in mcp.tool_list("gpu", client="")}, mcp.GROUPS["gpu"])
        with self.assertRaises(LpError):
            mcp.tool_list("nope", client="")
        with mock.patch.dict(os.environ, {"LP_MCP_TOOLS": "packs"}):
            r = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual({t["name"] for t in r["result"]["tools"]}, mcp.GROUPS["packs"])

    def test_unshare_tool_and_annotations(self):
        from lp import mcp
        names = {t["name"]: t for t in mcp.TOOLS}
        self.assertIn("unshare", names)
        self.assertIn("unshare", mcp.HANDLERS)
        for t in mcp.TOOLS:
            self.assertIn("annotations", t, t["name"])
        for n in ("machine_restore", "leave_space", "remove_member"):
            self.assertTrue(names[n]["annotations"]["destructiveHint"], n)

    def test_wrong_typed_arguments_are_tool_errors(self):
        from lp import mcp
        r = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_packs", "arguments": {"query": 123}}})
        self.assertNotIn("error", r)
        self.assertTrue(r["result"]["isError"])
        self.assertIn("must be a string", r["result"]["content"][0]["text"])
        r = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "share", "arguments": {"thing": "p", "user": "bob", "role": "admin"}}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("must be one of", r["result"]["content"][0]["text"])
        self.assertNotIn("usage:", r["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
