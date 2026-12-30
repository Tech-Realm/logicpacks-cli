"""The $1 plan's included always-on app is free only at small size: the launcher sends `included_note` and lp prints it as given,
on its own line, in `lp deploy settings`, `lp deploy ls` (also `list`) and `lp deploy credits`. No network: lpd is mocked."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import cli, deploy  # noqa: E402

NOTE = "Free only at small size; this size uses your hours from 1 Jan"
SIZES = {"small": {"cpus": "0.25", "ram": "256 MB", "credits_per_hour": 1}, "medium": {"cpus": "1", "ram": "1 GB", "credits_per_hour": 4}}


def answer(method, path, body=None, **k):
    if path.endswith("/settings"):
        return {"app": "site", "size": "medium", "always_on": True, "always_on_included": False, "included_note": NOTE,
                "credits_per_hour_awake": 4}
    if path == "/v1/apps":
        return {"used": 1, "max": 3, "always_on_included": {"of": 1, "left": 0, "size": "small", "note": NOTE},
                "apps": [{"name": "site", "state": "live", "size": "medium", "url": "https://site.example", "included_note": NOTE}]}
    if path == "/v1/credits":
        return {"balance": 10, "monthly_allowance": 0, "resets": "2027-01-01", "burn_per_hour_now": 4,
                "runs_out_at_current_rate": None, "sizes": SIZES, "more": "enter a credits code", "included_note": NOTE}
    raise AssertionError(path)


class IncludedNoteTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.d)

    def tearDown(self):
        os.chdir(self.cwd)

    def lp(self, *argv):
        a = cli.build_parser().parse_args(["deploy"] + list(argv))
        buf = io.StringIO()
        with mock.patch.object(deploy, "lpd", side_effect=answer), contextlib.redirect_stdout(buf):
            self.assertEqual(deploy.run(a), 0)
        return buf.getvalue().splitlines()

    def test_settings_prints_the_note_on_its_own_line(self):
        self.assertIn(NOTE, self.lp("settings", "--app", "site", "--size", "medium"))

    def test_ls_and_list_print_the_note_once(self):
        for cmd in ("ls", "list"):
            out = self.lp(cmd)
            self.assertEqual(out.count(NOTE), 1, out)

    def test_credits_prints_the_note(self):
        self.assertIn(NOTE, self.lp("credits"))

    def test_no_note_no_line(self):
        def plain(method, path, body=None, **k):
            d = answer(method, path, body)
            d.pop("included_note", None)
            for x in d.get("apps") or []:
                x.pop("included_note", None)
            (d.get("always_on_included") or {}).pop("note", None)
            return d
        a = cli.build_parser().parse_args(["deploy", "settings", "--app", "site", "--size", "medium"])
        buf = io.StringIO()
        with mock.patch.object(deploy, "lpd", side_effect=plain), contextlib.redirect_stdout(buf):
            deploy.run(a)
        self.assertEqual(len(buf.getvalue().strip().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
