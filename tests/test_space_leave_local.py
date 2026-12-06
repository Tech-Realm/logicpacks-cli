"""`lp space leave` deletes the copy lp downloaded for a space shared with you (unless you changed it); accept says editor/viewer."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from lp import identity, simple, util


class LeaveLocalCopy(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-leave-")
        self.env = mock.patch.dict(os.environ, {"LP_HOME": self.d})
        self.env.start()
        with open(os.path.join(self.d, "config.json"), "w") as f:
            json.dump({"handle": "lpqa_me"}, f)

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.d, ignore_errors=True)

    def space(self, sid, owner, git=False):
        d = simple._space_dir_for(sid)
        os.makedirs(os.path.join(d, "p1"))
        with open(os.path.join(d, "p1", "README.md"), "w") as f:
            f.write("hi\n")
        if git:
            os.makedirs(os.path.join(d, ".git"))
        simple._save_state(d, {"p1": {"version": "0.1.0", "hash": simple.files_hash(os.path.join(d, "p1"))},
                               "_meta": {"owner": owner, "role": "read"}})
        return d

    def test_untouched_shared_copy_is_removed(self):
        d = self.space("team-a", "lpqa_owner")
        self.assertIn("Removed", identity._drop_local_copy("team-a"))
        self.assertFalse(os.path.exists(d))

    def test_changed_copy_is_kept(self):
        d = self.space("team-b", "lpqa_owner")
        with open(os.path.join(d, "p1", "README.md"), "a") as f:
            f.write("my edit\n")
        self.assertIn("Kept", identity._drop_local_copy("team-b"))
        self.assertTrue(os.path.isdir(d))

    def test_own_and_git_spaces_untouched(self):
        own = self.space("mine", "lpqa_me")
        g = self.space("gitspace", "lpqa_owner", git=True)
        self.assertEqual(identity._drop_local_copy("mine"), "")
        self.assertEqual(identity._drop_local_copy("gitspace"), "")
        self.assertEqual(identity._drop_local_copy("absent"), "")
        self.assertTrue(os.path.isdir(own) and os.path.isdir(g))


class AcceptRoleWords(unittest.TestCase):
    def test_accept_prints_editor(self):
        r = {"kind": "space", "target": "team", "from": "lpqa_owner", "role": "write"}
        with mock.patch("lp.client.Registry") as R, mock.patch.object(simple, "fetch_space", return_value=("/x", [], [])), \
                mock.patch.object(simple, "_cache_count"), mock.patch("builtins.print") as pr:
            R.return_value.post.return_value = r
            simple.cmd_invite(mock.Mock(id="i_1", action="accept"))
        self.assertIn("(editor)", pr.call_args[0][0])

    def test_notice_says_viewer(self):
        d = tempfile.mkdtemp(prefix="lp-notice-")
        try:
            with mock.patch.dict(os.environ, {"LP_HOME": d}):
                util.save_config({"handle": "x", "invites_checked": 9e18, "invites_pending": 1,
                                  "invites_first": {"sender": "o", "kind": "space", "target": "t", "role": "read"}})
                with mock.patch("lp.client.have_identity", return_value=True):
                    self.assertIn("(viewer)", simple.pending_notice(max_age=1e19))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class LocalMcpSpaceTools(unittest.TestCase):
    def test_create_and_leave_map_to_cli(self):
        from lp import mcp
        names = [t["name"] for t in mcp.TOOLS]
        self.assertIn("create_space", names)
        self.assertIn("leave_space", names)
        with mock.patch.object(mcp, "_json", side_effect=lambda argv: argv):
            h = identity.mcp_handlers()
            self.assertEqual(h["create_space"]({"id": "acme-agency", "title": "Acme"}),
                             ["space", "new", "acme-agency", "--title", "Acme", "--private"])
            self.assertEqual(h["leave_space"]({"space": "acme-agency"}), ["space", "leave", "acme-agency"])

    def test_missing_argument_is_named(self):
        from lp import mcp
        r = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "invite_to_space", "arguments": {"space": "x"}}})
        self.assertIn("missing argument 'user'", r["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
