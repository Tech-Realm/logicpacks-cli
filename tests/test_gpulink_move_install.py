"""move.install_lpc (M17-move-install): the same lpc as the local one ends up on the GPU box, idempotently, with lpws.

Runs on tests/gpulink_fakes.py box mode: the box is the kit's remote root, the fake ssh runs the command with sh,
HOME = that folder and a PATH of shims only (python3 / pip / venv / lpc fakes, uname + the minimal BOX_TOOLS), so pushes
are real copies to inspect. The fake lpc's `update` runs the real `lpc update` code against a local manifest built here
(no network). Switches: FAKE_PYPI, FAKE_NONET, FAKE_PYVER, FAKE_NOVENV, FAKE_NOPIP, FAKE_PEP668, FAKE_WRONGVER,
FAKE_UNAME, FAKE_MANIFEST, LPC_FAKE_SSH_DOWN (see make_box_bin in gpulink_fakes).
"""
import hashlib
import json
import os
import sys
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests import gpulink_fakes as gf  # noqa: E402


def _w(path, text, mode=0o755):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


@unittest.skipIf(sys.platform.startswith("win"), "box shims are posix shebang scripts")
class Base(unittest.TestCase):
    def setUp(self):
        for k in list(os.environ):
            if k.startswith(("FAKE_", "LPC_MOVE_", "LPC_BIN_", "LPC_MANIFEST")):
                del os.environ[k]
        self.kit = gf.Kit(box=True, box_tools=gf.BOX_TOOLS)
        self.addCleanup(self.kit.close)
        self.tmp = self.kit.tmp("scratch")
        self.remote = self.kit.remote_root
        self.bin = self.kit.box_bin
        # the "GitHub release": a local manifest with an lpws for the box (the fake box has this computer's real
        # os/arch as far as the real binaries code on it is concerned)
        from lp.lpc import binaries
        self.binaries = binaries
        rel = self.kit.tmp("release")
        data = b"#!/bin/sh\necho lpws-from-release\n"
        k = binaries.key("lpws")
        with open(os.path.join(rel, k), "wb") as f:
            f.write(data)
        with open(os.path.join(rel, "manifest.json"), "w") as f:
            json.dump({"schema": 1, "version": binaries.BIN_VERSION,
                       "files": {k: {"url": k, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}}}, f)
        os.environ["FAKE_MANIFEST"] = os.path.join(rel, "manifest.json")
        from lp.gpurent.link import move, remote
        self.move = move
        self.rem = remote.Remote(rid="gpu-test1", conn={"host": "198.51.100.4", "port": 2200, "user": "root"})
        import lp
        self.ver = lp.__version__

    def install(self, **kw):
        kw.setdefault("log", False)
        return self.move.install_lpc(self.rem, self.ver, **kw)

    def pip_calls(self):
        return self.kit.pip_calls()

    def ssh_count(self):
        return self.kit.ssh_count()

    def remote_lpws(self):
        return os.path.join(self.remote, ".logicpacks", "bin", self.binaries.BIN_VERSION, "lpws")

    def assertStopLine(self, e):
        from lp.util import LpError
        self.assertIsInstance(e, LpError)
        self.assertIn("lpc gpu stop gpu-test1", str(e))
        self.assertIn("still running", str(e))
        self.assertEqual(e.code, 1)


class TestPypi(Base):
    def test_fresh_then_idempotent(self):
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": self.ver})
        r = self.install()
        self.assertEqual(r["source"], "pypi")
        self.assertEqual(r["mode"], "venv")
        self.assertEqual(r["lpc"], "~/.lpc-venv/bin/lpc")
        self.assertEqual(r["version"], self.ver)
        self.assertFalse(r["skipped"])
        calls = self.pip_calls()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["venv"])
        self.assertIn("logicpacks==%s" % self.ver, calls[0]["args"])
        self.assertTrue(os.path.isfile(os.path.join(self.remote, ".lpc-venv", "bin", "lpc")))
        with open(os.path.join(self.remote, ".lpc-venv.build")) as f:
            self.assertEqual(f.read(), "pypi:%s" % self.ver)
        self.assertTrue(os.path.isfile(self.remote_lpws()))
        self.assertTrue(r["lpws"].endswith("/lpws"))
        self.assertEqual(r["bin_version"], self.binaries.BIN_VERSION)

        n_ssh = self.ssh_count()
        r2 = self.install()
        self.assertTrue(r2["skipped"])
        self.assertEqual(r2["source"], "present")
        self.assertEqual(r2["lpc"], "~/.lpc-venv/bin/lpc")
        self.assertEqual(len(self.pip_calls()), 1, "second run must not pip install again")
        self.assertLessEqual(self.ssh_count() - n_ssh, 2, "second run: probe + lpws check only")

    def test_lpws_missing_only_is_fetched(self):
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": self.ver})
        self.install()
        os.remove(self.remote_lpws())
        r = self.install()
        self.assertFalse(r["skipped"])
        self.assertEqual(r["source"], "present")
        self.assertEqual(len(self.pip_calls()), 1)
        self.assertTrue(os.path.isfile(self.remote_lpws()))

    def test_not_on_pypi_pushes_local_build(self):
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": "0.0.1"})
        r = self.install()
        self.assertEqual(r["source"], "wheel")
        whl = os.path.join(self.remote, ".lpc-dl", "logicpacks-%s-py3-none-any.whl" % self.ver)
        self.assertTrue(os.path.isfile(whl))
        self.assertTrue(any("--force-reinstall" in c["args"] for c in self.pip_calls()))

    def test_venv_missing_falls_back_to_user_pep668(self):
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": self.ver, "FAKE_NOVENV": "1", "FAKE_PEP668": "1"})
        r = self.install()
        self.assertEqual(r["mode"], "user")
        self.assertEqual(r["lpc"], "~/.local/bin/lpc")
        calls = self.pip_calls()
        self.assertIn("--user", calls[-1]["args"])
        self.assertIn("--break-system-packages", calls[-1]["args"])
        self.assertTrue(os.path.isfile(self.remote_lpws()))
        self.assertTrue(self.install()["skipped"])


class TestWheel(Base):
    def test_dev_build_pushed_and_verified(self):
        # the tests run from a source checkout: that is a dev build -> a wheel of the running code
        self.assertEqual(self.move._inst_local_kind(), "wheel")
        r = self.install()
        self.assertEqual(r["source"], "wheel")
        whl = os.path.join(self.remote, ".lpc-dl", "logicpacks-%s-py3-none-any.whl" % self.ver)
        with zipfile.ZipFile(whl) as z:
            names = z.namelist()
            self.assertIn("lp/lpc/main.py", names)
            self.assertIn("lp/gpurent/link/move.py", names)
            self.assertFalse([n for n in names if n.endswith(".pyc") or "__pycache__" in n])
            di = "logicpacks-%s.dist-info/" % self.ver
            self.assertIn("Version: %s" % self.ver, z.read(di + "METADATA").decode())
            self.assertIn("lpc = lp.lpc.main:entry", z.read(di + "entry_points.txt").decode())
            self.assertIn(di + "RECORD", names)
            with open(os.path.join(ROOT, "lp", "lpc", "main.py"), "rb") as f:
                self.assertEqual(z.read("lp/lpc/main.py"), f.read())
        with open(os.path.join(self.remote, ".lpc-venv.build")) as f:
            self.assertTrue(f.read().startswith("wheel:%s:" % self.ver))
        self.assertEqual(len(self.pip_calls()), 2)          # --force-reinstall --no-deps, then the deps
        self.assertTrue(self.install()["skipped"])
        self.assertEqual(len(self.pip_calls()), 2)

    def test_wheel_is_deterministic(self):
        a, b = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "b")
        os.makedirs(a)
        os.makedirs(b)
        wa = self.move._inst_build_wheel(self.ver, a)
        wb = self.move._inst_build_wheel(self.ver, b)
        self.assertEqual(self.move._inst_sha256(wa), self.move._inst_sha256(wb))

    def test_wheel_leaves_out_secrets(self):
        pkg = os.path.join(self.tmp, "src", "lp")
        for rel, data in {"__init__.py": "__version__ = '9.9.9'\n", "lpc/main.py": "x = 1\n", "lpc/page.html": "<p>\n",
                          ".env": "API_KEY=planted\n", ".env.local": "K=planted\n", "x.pem": "-----BEGIN " "PRIVATE KEY-----\n",
                          "sub/id_ed25519": "planted\n", "sub/server.key": "planted\n", "aws-credentials.json": "{}\n",
                          ".lpc/gpu.json": "{}\n", ".ssh/config": "planted\n", "__pycache__/main.cpython-312.pyc": "b",
                          "lpc/__pycache__/x.pyc": "b", "lpc/old.pyc": "b"}.items():
            p = os.path.join(pkg, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(data)
        w = self.move._inst_build_wheel("9.9.9", self.tmp, dirs=[pkg])
        with zipfile.ZipFile(w) as z:
            names = set(z.namelist())
            blob = b"".join(z.read(n) for n in names)
        self.assertTrue({"lp/__init__.py", "lp/lpc/main.py", "lp/lpc/page.html"} <= names)
        self.assertEqual(sorted(n for n in names if not n.startswith("logicpacks-9.9.9.dist-info/")),
                         ["lp/__init__.py", "lp/lpc/main.py", "lp/lpc/page.html"])
        self.assertNotIn(b"planted", blob)
        self.assertNotIn(b"PRIVATE KEY", blob)

    def test_given_wheel_and_sha(self):
        w = self.move._inst_build_wheel(self.ver, self.tmp)
        sha = self.move._inst_sha256(w)
        with self.assertRaises(self.move.InstallError) as cm:
            self.install(wheel=w, wheel_sha256="0" * 64)
        self.assertStopLine(cm.exception)
        self.assertEqual(self.pip_calls(), [])
        r = self.install(wheel=w, wheel_sha256=sha)
        self.assertEqual(r["source"], "wheel")

    def test_other_build_same_version_reinstalls(self):
        r = self.install()
        self.assertEqual(r["source"], "wheel")
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": self.ver})
        r = self.install()
        self.assertEqual(r["source"], "pypi")
        self.assertFalse(r["skipped"])


class TestLpwsPush(Base):
    def test_same_arch_pushes_local_lpws(self):
        o, a = self.binaries.os_arch()
        os.environ["FAKE_UNAME"] = {"darwin": "Darwin", "linux": "Linux"}.get(o, o) + " " + (
            "arm64" if a == "arm64" else "x86_64")
        devbin = os.path.join(self.tmp, "devbin")
        os.makedirs(devbin)
        _w(os.path.join(devbin, "lpws"), "#!/bin/sh\necho local-dev-lpws\n")
        os.environ["LPC_BIN_DIR"] = devbin
        os.environ.pop("FAKE_MANIFEST")          # the box could not download it: the push must be what worked
        r = self.install()
        with open(self.remote_lpws()) as f:
            self.assertIn("local-dev-lpws", f.read())
        self.assertTrue(r["lpws"].endswith("/lpws"))


class TestErrors(Base):
    def test_no_python3(self):
        os.remove(os.path.join(self.bin, "python3"))
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("no python3", str(cm.exception))
        self.assertStopLine(cm.exception)

    def test_old_python(self):
        os.environ["FAKE_PYVER"] = "3.8"
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("3.9", str(cm.exception))
        self.assertStopLine(cm.exception)

    def test_no_network_pypi(self):
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": self.ver, "FAKE_NONET": "1"})
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("no network", str(cm.exception))
        self.assertStopLine(cm.exception)
        self.assertFalse(os.path.exists(os.path.join(self.remote, ".lpc-dl")), "offline is not 'not on PyPI'")

    def test_no_network_wheel(self):
        os.environ["FAKE_NONET"] = "1"
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("no network", str(cm.exception))
        self.assertStopLine(cm.exception)

    def test_no_venv_no_pip(self):
        os.environ.update({"FAKE_NOVENV": "1", "FAKE_NOPIP": "1"})
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("neither venv nor pip", str(cm.exception))
        self.assertStopLine(cm.exception)

    def test_wrong_version_after_install(self):
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": self.ver, "FAKE_WRONGVER": "0.9.9"})
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("0.9.9", str(cm.exception))
        self.assertStopLine(cm.exception)
        self.assertFalse(os.path.exists(os.path.join(self.remote, ".lpc-venv.build")))

    def test_ssh_down(self):
        os.environ["LPC_FAKE_SSH_DOWN"] = "1"
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("cannot reach the box", str(cm.exception))
        self.assertIn("Connection refused", str(cm.exception))
        self.assertStopLine(cm.exception)

    def test_lpws_unavailable(self):
        os.environ.update({"LPC_MOVE_SOURCE": "pypi", "FAKE_PYPI": self.ver})
        os.environ.pop("FAKE_MANIFEST")
        with self.assertRaises(self.move.InstallError) as cm:
            self.install()
        self.assertIn("lpc update --version", str(cm.exception))
        self.assertStopLine(cm.exception)


if __name__ == "__main__":
    unittest.main()
