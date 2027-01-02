"""The release's artifact scan stops compiled files and home folder paths, also inside binary files."""
import importlib.util
import os
import tempfile
import unittest
import zipfile
from unittest import mock

P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "scan_artifacts.py")


@unittest.skipUnless(os.path.exists(P), "the release scripts are not part of the public source")
class ScanArtifacts(unittest.TestCase):
    def scan(self, files):
        spec = importlib.util.spec_from_file_location("scan_artifacts", P)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "x.whl")
            with zipfile.ZipFile(f, "w") as z:
                for n, b in files.items():
                    z.writestr(n, b)
            with mock.patch.object(m.shutil, "which", side_effect=lambda n: n if n == "gitleaks" else None), \
                    mock.patch.object(m.subprocess, "run", return_value=mock.Mock(returncode=0)):
                return m.scan([f])

    def test_clean(self):
        self.assertEqual(self.scan({"lp/a.py": b"x = 1", "lp/b.sh": b"cd /" + b"home/agent/work; cd /" + b"home/editor"}), [])

    def test_compiled_file(self):
        for n in ("lp/__pycache__/a.cpython-314.pyc", "lp/a.pyc"):
            self.assertTrue(any("compiled file" in x for x in self.scan({n: b"\0"})), n)

    def test_home_path_in_text_and_binary(self):
        for p in (b"/" + b"Users/someone/x", b"/" + b"home/someone/x", b"/" + b"home/agent2", b"C:\\" + b"Users\\someone", os.path.expanduser("~").encode() + b"/x"):
            for data in (p, b"\0\1" + p + b"\0"):
                if len(p) > 8:
                    self.assertTrue(any("home" in x for x in self.scan({"lp/a.bin": data})), data)

    def test_export_allow_entry_passes_only_that_hit_in_that_file(self):
        hit = "pypi" + "rc"    # an entry in scripts/export-allow.tsv for lp/lpc/mailguard.py
        self.assertEqual([x for x in self.scan({"lp/lpc/mailguard.py": ("x = '~/.%s'" % hit).encode()}) if "denylist" in x], [])
        self.assertTrue(any("denylist" in x for x in self.scan({"lp/other.py": ("x = '~/.%s'" % hit).encode()})))
