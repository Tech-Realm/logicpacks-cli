"""A static site uploads its folder and every file in it is public: key and credential files never go (r3, lp 1.0.44 published
.npmrc, id_rsa, *.key, *.pem, .aws/credentials, .ssh/*, .git-credentials, .netrc, service-account.json). No network."""
import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import deploy  # noqa: E402

KEPT = ["index.html", "css/app.css", ".well-known/security.txt", ".htaccess", "env.example.txt"]
LEFT = [".npmrc", "id_rsa", "server.key", "cert.pem", ".aws/credentials", ".ssh/id_ed25519", ".git-credentials", ".netrc",
        "service-account.json", ".env.production.local", "sub/client.p12"]


class SiteSecretsTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        for rel in KEPT + LEFT:
            p = os.path.join(self.d, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("marker-" + os.path.basename(rel))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def names(self, blob):
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
            return sorted(m.name for m in tf.getmembers() if m.isfile())

    def test_secret_files_are_not_packed(self):
        out = deploy.pack_site(self.d)
        self.assertEqual(self.names(out[0]), sorted(KEPT))
        self.assertEqual(out[1], len(KEPT))

    def test_the_upload_names_each_skipped_file_and_never_its_contents(self):
        said = []
        with mock.patch.object(deploy, "build_frontend", return_value=self.d), \
             mock.patch.object(deploy, "say", side_effect=lambda *a, **k: said.append(" ".join(map(str, a)))), \
             mock.patch.object(deploy, "lpd", return_value={"url": "u", "release": 1, "files": 1, "bytes": 1}) as up:
            deploy.deploy_site({"dir": self.d}, "app", "main", None)
        text = "\n".join(said)
        for rel in [".npmrc", "id_rsa", "server.key", "cert.pem", ".git-credentials", ".netrc", "service-account.json",
                    ".env.production.local", "sub/client.p12", ".aws/", ".ssh/"]:
            self.assertIn(rel, text)
        self.assertNotIn("marker-", text)
        self.assertNotIn(b"marker-id_rsa", up.call_args.kwargs["raw"])


if __name__ == "__main__":
    unittest.main()
