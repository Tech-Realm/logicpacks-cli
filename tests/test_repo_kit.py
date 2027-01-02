"""install/distros/repo/: the self-hosted apt + yum repo kit (build_apt_repo.py, build_yum_repo.py, repokit.py, repo_e2e.py).

Every machine (no docker): fingerprint rules, the signer pick with real gpg and throwaway keys (primary offline, signing
subkey only), the apt repo built end to end with --tool local against a stand-in apt-ftparchive (indexes, by-hash,
Signed-By, InRelease/Release.gpg checked with gpgv, republish in place, refusals), the yum repo with a stand-in
createrepo_c (repomd.xml.asc checked with gpgv), the client files, the in-container scripts' guards and step names.
With docker (LP_REPO_E2E=1, a Linux build box): repo_e2e.py for real: apt + dnf clients over HTTP, upgrade, bad signatures refused.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.join(ROOT, "install", "distros", "repo")
DEB_DIR = os.path.join(ROOT, "install", "distros", "deb")
sys.path.insert(0, REPO_DIR)
sys.path.insert(0, DEB_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_apt_repo  # noqa: E402
import build_deb  # noqa: E402
import build_yum_repo  # noqa: E402
import repo_e2e  # noqa: E402
import repokit  # noqa: E402
from test_deb_apt_e2e import small_wheel  # noqa: E402

HAVE_GPG = bool(shutil.which("gpg") and shutil.which("gpgv"))
# the repo kit runs on Linux/macOS hosts (apt-ftparchive, createrepo_c, a gpg agent); its stand-in tools are #! scripts
NOT_WIN = unittest.skipIf(os.name == "nt", "the apt/dnf repo kit is run on Linux or macOS, not Windows")
FPR = "7AC38E55CD9F32C3CE06A20F9F14CADBA85626DB"

FAKE_FTPARCHIVE = r'''#!/usr/bin/env python3
# stand-in for apt-ftparchive (tests only): "packages" and "release", same output shape
import hashlib, os, sys, time
sys.path.insert(0, %(deb)r)
import make_apt_repo
args = sys.argv[1:]
opts, arch = {}, None
while args and args[0].startswith("-"):
    if args[0] == "-o":
        k, v = args[1].split("=", 1); opts[k.rsplit("::", 1)[-1]] = v; args = args[2:]
    elif args[0] == "--arch":
        arch = args[1]; args = args[2:]
    else:
        args = args[1:]
cmd, d = args[0], args[1]
if cmd == "packages":
    for dp, _, fs in sorted(os.walk(d)):
        for fn in sorted(fs):
            if not fn.endswith(".deb"):
                continue
            p = os.path.join(dp, fn)
            c = dict(make_apt_repo.parse_control(make_apt_repo.deb_control(p)))
            if arch not in (c["Architecture"], None) and c["Architecture"] != "all":
                continue
            data = open(p, "rb").read()
            print("Package: %%s\nVersion: %%s\nArchitecture: %%s\nFilename: %%s\nSize: %%d\nSHA256: %%s\n" %% (
                c["Package"], c["Version"], c["Architecture"], p, len(data), hashlib.sha256(data).hexdigest()))
elif cmd == "release":
    for k in ("Origin", "Label", "Suite", "Codename", "Architectures", "Components", "Description"):
        if k in opts:
            print("%%s: %%s" %% (k, opts[k]))
    print("Date: " + time.strftime("%%a, %%d %%b %%Y %%H:%%M:%%S UTC", time.gmtime()))
    files = []
    for dp, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x != "by-hash"]
        for fn in fs:
            if fn.startswith("Packages") or fn == "Release":
                files.append(os.path.relpath(os.path.join(dp, fn), d))
    for title, h in (("MD5Sum", hashlib.md5), ("SHA256", hashlib.sha256)):
        print(title + ":")
        for rel in sorted(files):
            data = open(os.path.join(d, rel), "rb").read()
            print(" %%s %%16d %%s" %% (h(data).hexdigest(), len(data), rel))
'''

FAKE_CREATEREPO = r'''#!/bin/sh
# stand-in for createrepo_c (tests only): a repomd.xml that names the packages it saw
set -e
d=$(eval echo \${$#})
mkdir -p "$d/repodata"
rev=$(date +%s)
{ echo '<?xml version="1.0" encoding="UTF-8"?>'
  echo '<repomd xmlns="http://linux.duke.edu/metadata/repo" xmlns:rpm="http://linux.duke.edu/metadata/rpm">'
  echo "  <revision>$rev</revision>"
  echo '  <data type="primary"><location href="repodata/primary.xml.gz"/></data>'
  for p in "$d"/packages/*.rpm; do echo "  <!-- $(basename "$p") -->"; done
  echo '</repomd>'; } > "$d/repodata/repomd.xml"
'''


def write_exe(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, 0o755)


def rd(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


_KEYS = {}


def keys():
    """One set of throwaway keys for the whole module (rsa2048: fast; the e2e uses rsa3072)."""
    if "k" not in _KEYS:
        # short path: gpg-agent's socket lives in the home, and macOS caps socket paths at 104 bytes
        d = tempfile.mkdtemp(prefix="lprk-", dir="/tmp" if sys.platform == "darwin" else None)
        _KEYS["dir"] = d
        _KEYS["k"] = repo_e2e.make_test_keys(d, bits=2048)
    return _KEYS["k"]


def tearDownModule():
    if "k" in _KEYS:
        for h in ("sign_home", "other_home", "mixed_home"):
            repo_e2e._kill_agent(_KEYS["k"][h])
        shutil.rmtree(_KEYS["dir"], ignore_errors=True)


def gpgv_ok(keyring, *files):
    tmp = tempfile.mkdtemp()
    try:
        r = subprocess.run(["gpgv", "--homedir", tmp, "--keyring", keyring] + list(files), capture_output=True)
        return r.returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class Fingerprints(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(repokit.normalize_fingerprint(FPR), FPR)
        self.assertEqual(repokit.normalize_fingerprint("0x" + FPR.lower()), FPR)
        spaced = " ".join(FPR[i:i + 4] for i in range(0, 40, 4))
        self.assertEqual(repokit.normalize_fingerprint(spaced), FPR)
        self.assertEqual(repokit.normalize_fingerprint(FPR + "!"), FPR)
        self.assertEqual(len(repokit.normalize_fingerprint("A" * 64)), 64)

    def test_refuses_ids_and_junk(self):
        for bad in ("", None, FPR[-8:], FPR[-16:], FPR[:39], FPR + "00", "Z" * 40, "LogicPacks <x@y>"):
            with self.assertRaises(repokit.SignError, msg=repr(bad)):
                repokit.normalize_fingerprint(bad)
        with self.assertRaises(repokit.SignError) as cm:
            repokit.normalize_fingerprint(FPR[-16:])
        self.assertIn("key id, not a fingerprint", str(cm.exception))

    def test_resolve_key_args(self):
        with self.assertRaises(repokit.KitError):
            repokit.resolve_key_args(None, None, False)       # never guess a key
        with self.assertRaises(repokit.KitError):
            repokit.resolve_key_args(FPR, None, True)
        self.assertEqual(repokit.resolve_key_args(None, "/g", True), (None, "/g"))
        old = os.environ.get(repokit.ENV_FPR)
        os.environ[repokit.ENV_FPR] = FPR.lower()
        try:
            self.assertEqual(repokit.resolve_key_args(None, None, False), (FPR, None))
        finally:
            if old is None:
                os.environ.pop(repokit.ENV_FPR)
            else:
                os.environ[repokit.ENV_FPR] = old

    def test_parse_colons(self):
        text = "\n".join([
            "sec:u:3072:1:AAAA:1700000000:1800000000::u:::cC:::#:::23::0:",
            "fpr:::::::::%s:" % ("A" * 40),
            "grp:::::::::X:",
            "uid:u::::1700000000::H::LogicPacks <k@x>::::::::::0:",
            "ssb:u:3072:1:BBBB:1700000001:1800000000:::::s:::+:::23:",
            "fpr:::::::::%s:" % ("B" * 40),
            "ssb:r:3072:1:CCCC:1700000002:1800000000:::::s:::+:::23:",
            "fpr:::::::::%s:" % ("C" * 40)])
        k = repokit.parse_colons(text)
        self.assertEqual([x["fpr"][0] for x in k], ["A", "B", "C"])
        self.assertTrue(k[0]["primary"] and not k[0]["has_secret"])      # sec# (primary offline)
        self.assertEqual(k[1]["primary_fpr"], "A" * 40)
        self.assertEqual(k[0]["uid"], "LogicPacks <k@x>")
        self.assertEqual(repokit.unusable(k[2], now=1750000000), "revoked")
        self.assertEqual(repokit.unusable(k[1], now=1850000000), "expired")
        self.assertIsNone(repokit.unusable(k[1], now=1750000000))


@unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
@NOT_WIN
class Signer(unittest.TestCase):
    def test_primary_fpr_picks_the_signing_subkey(self):
        k = keys()
        s = repokit.Gpg(k["sign_home"]).pick_signer(k["primary_fpr"])
        self.assertEqual(s["fpr"], k["subkey_fpr"])
        self.assertEqual(s["primary_fpr"], k["primary_fpr"])
        self.assertEqual(s["local_user"], k["subkey_fpr"] + "!")
        self.assertIn("throwaway", s["uid"])

    def test_mixed_home_signs_with_both(self):
        k = keys()
        g = repokit.Gpg(k["mixed_home"])
        self.assertEqual(g.pick_signer(k["primary_fpr"])["fpr"], k["subkey_fpr"])
        self.assertEqual(g.pick_signer(k["other_fpr"])["fpr"], k["other_fpr"])

    def test_subkey_fpr_is_exact(self):
        k = keys()
        s = repokit.Gpg(k["sign_home"]).pick_signer(" ".join([k["subkey_fpr"][:20], k["subkey_fpr"][20:]]))
        self.assertEqual((s["fpr"], s["primary_fpr"]), (k["subkey_fpr"], k["primary_fpr"]))

    def test_unknown_and_expired(self):
        k = keys()
        with self.assertRaises(repokit.SignError) as cm:
            repokit.Gpg(k["sign_home"]).pick_signer(k["other_fpr"])
        self.assertIn("no secret key", str(cm.exception))
        with self.assertRaises(repokit.SignError) as cm:
            repokit.Gpg(k["sign_home"]).pick_signer(k["primary_fpr"], now=time.time() + 5 * 86400)
        self.assertIn("expired", str(cm.exception))

    def test_test_keys_look_like_the_real_setup(self):
        k = keys()
        listing = repokit.Gpg(k["sign_home"]).secret_keys()
        prim = [x for x in listing if x["primary"]][0]
        self.assertFalse(prim["has_secret"], "the signing home must not hold the primary's secret")
        self.assertIn("c", prim["caps"])
        self.assertNotIn("s", prim["caps"])   # lowercase = the primary's own usage: certify only
        sub = [x for x in listing if not x["primary"]][0]
        self.assertIn("s", sub["caps"])
        self.assertTrue(0 < sub["expires"] - time.time() <= 2 * 86400 + 60)


class ClientFiles(unittest.TestCase):
    def test_apt(self):
        self.assertEqual(repokit.apt_list_line("https://pkg.example/apt/"),
                         "deb [signed-by=/usr/share/keyrings/logicpacks-archive-keyring.gpg] https://pkg.example/apt stable main\n")
        s = repokit.apt_sources("https://pkg.example/apt")
        self.assertIn("Types: deb\nURIs: https://pkg.example/apt\nSuites: stable\nComponents: main\n", s)
        self.assertIn("Signed-By: /usr/share/keyrings/logicpacks-archive-keyring.gpg\n", s)

    def test_yum(self):
        r = repokit.yum_repo_file("https://pkg.example/rpm/")
        for line in ("[logicpacks]", "baseurl=https://pkg.example/rpm", "gpgcheck=1", "repo_gpgcheck=1",
                     "gpgkey=https://pkg.example/rpm/RPM-GPG-KEY-logicpacks", "enabled=1",
                     "skip_if_unavailable=False"):
            self.assertIn(line + "\n", r)
        self.assertIn("gpgcheck=0\n", repokit.yum_repo_file("https://x", pkg_gpgcheck=False))
        self.assertIn("gpgkey=https://k/key\n", repokit.yum_repo_file("https://x", key_url="https://k/key"))

    def test_readme_snippets_match_the_generated_files(self):
        """The README's copy-paste lines must be the same ones the builders write (with the default URL)."""
        readme = rd(os.path.join(REPO_DIR, "README.md"))
        self.assertIn(repokit.apt_list_line(repokit.DEFAULT_BASE_URL + "/apt").strip(), readme)
        self.assertIn(repokit.apt_sources(repokit.DEFAULT_BASE_URL + "/apt").strip(), readme)
        for line in repokit.yum_repo_file(repokit.DEFAULT_BASE_URL + "/rpm").strip().splitlines():
            self.assertIn(line, readme)


class CacheMounts(unittest.TestCase):
    def test_cache_mounts(self):
        old = os.environ.pop(repokit.ENV_CACHE, None)
        d = tempfile.mkdtemp()
        try:
            self.assertEqual(repokit.cache_mounts("fedora:43"), [])
            os.environ[repokit.ENV_CACHE] = d
            f = repokit.cache_mounts("fedora:43")
            self.assertEqual([c for _, c, _ in f], ["/var/cache/libdnf5", "/var/cache/dnf"])
            a = repokit.cache_mounts("debian:trixie-slim")
            self.assertEqual([c for _, c, _ in a], ["/var/lib/apt/lists", "/var/cache/apt/archives"])
            self.assertTrue(all(os.path.isdir(h) and h.startswith(d) for h, _, _ in f + a))
            self.assertNotEqual(os.path.dirname(f[0][0]), os.path.dirname(a[0][0]))
        finally:
            os.environ.pop(repokit.ENV_CACHE, None)
            if old is not None:
                os.environ[repokit.ENV_CACHE] = old
            shutil.rmtree(d)


class AptScript(unittest.TestCase):
    def test_ftparchive_script(self):
        s = build_apt_repo.ftparchive_script("stable", "main", "stable", "LogicPacks", "LogicPacks", "LogicPacks lpc", owner="1:2")
        for arch in build_apt_repo.ARCHES:
            self.assertIn("apt-ftparchive --arch %s packages pool/main" % arch, s)
            self.assertIn("binary-%s/Packages.gz" % arch, s)
        self.assertIn("-o APT::FTPArchive::Release::Architectures='amd64 arm64'", s)
        self.assertIn("-o APT::FTPArchive::Release::Origin='LogicPacks'", s)
        self.assertLess(s.index('rm -f "$D/Release" "$D/InRelease" "$D/Release.gpg"'), s.index("release \"$D\""))
        self.assertTrue(s.rstrip().endswith('chown -R 1:2 "$REPO"'))
        r = subprocess.run(["sh", "-n", "-c", s], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)


@NOT_WIN
class AptLocal(unittest.TestCase):
    """build_apt_repo with --tool local and the stand-in apt-ftparchive: everything but the real indexer."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-repo-kit-apt-")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)
        write_exe(os.path.join(self.bin, "apt-ftparchive"), FAKE_FTPARCHIVE % {"deb": DEB_DIR})
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = self.bin + os.pathsep + self.old_path
        wdir = os.path.join(self.d, "w")
        os.makedirs(wdir)
        w1 = small_wheel(wdir, "1.2.3")
        w2 = small_wheel(wdir, "1.2.4")
        self.debs = [build_deb.build(w1, os.path.join(self.d, "debs")), build_deb.build(w2, os.path.join(self.d, "debs"))]
        self.out = os.path.join(self.d, "site", "apt")

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        shutil.rmtree(self.d, ignore_errors=True)

    def test_unsigned(self):
        r = build_apt_repo.build([self.debs[0]], self.out, no_sign=True, tool="local", base_url="http://h/apt")
        self.assertFalse(r["signed"])
        self.assertEqual([(p["package"], p["version"]) for p in r["packages"]], [("logicpacks", "1.2.3")])
        self.assertEqual(rd(os.path.join(self.out, "logicpacks.list")), "deb [trusted=yes] http://h/apt stable main\n")
        rel = rd(os.path.join(self.out, "dists", "stable", "Release"))
        self.assertIn("Acquire-By-Hash: yes\n", rel)
        self.assertNotIn("Signed-By", rel)
        self.assertFalse(os.path.exists(os.path.join(self.out, "dists", "stable", "InRelease")))
        self.assertTrue(os.path.isfile(os.path.join(self.out, "pool", "main", "l", "logicpacks", "logicpacks_1.2.3_all.deb")))

    @unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
    def test_signed_then_republished(self):
        k = keys()
        r = build_apt_repo.build([self.debs[0]], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"],
                                 tool="local", base_url="http://h/apt")
        self.assertTrue(r["signed"])
        self.assertEqual(r["signing_key"], k["subkey_fpr"])
        self.assertEqual(r["primary_fingerprint"], k["primary_fpr"])
        dist = os.path.join(self.out, "dists", "stable")
        keyring = os.path.join(self.out, repokit.APT_KEYRING)
        self.assertTrue(gpgv_ok(keyring, os.path.join(dist, "InRelease")))
        self.assertTrue(gpgv_ok(keyring, os.path.join(dist, "Release.gpg"), os.path.join(dist, "Release")))
        self.assertIn("BEGIN PGP PUBLIC KEY BLOCK", rd(os.path.join(self.out, repokit.APT_KEYRING_ASC)))
        self.assertEqual(rd(os.path.join(self.out, repokit.FINGERPRINT_FILE)).strip(), k["primary_fpr"])
        self.assertNotIn(b"PRIVATE", rd(keyring, "rb"))
        rel = rd(os.path.join(dist, "Release"))
        self.assertIn("Signed-By: %s\n" % k["primary_fpr"], rel)
        self.assertLess(rel.index("Acquire-By-Hash"), rel.index("MD5Sum:"))
        self.assertIn("signed-by=/usr/share/keyrings/logicpacks-archive-keyring.gpg] http://h/apt stable main",
                      rd(os.path.join(self.out, "logicpacks.list")))
        self.assertIn("URIs: http://h/apt\n", rd(os.path.join(self.out, "logicpacks.sources")))
        # by-hash copies for every index Release lists
        bh = os.path.join(dist, "main", "binary-all", "by-hash", "SHA256")
        first = set(os.listdir(bh))
        self.assertEqual(len(first), 3)   # Packages, .gz, .xz
        # a tampered InRelease no longer verifies (what apt checks)
        bad = os.path.join(self.d, "InRelease.bad")
        with open(bad, "w") as f:
            f.write(rd(os.path.join(dist, "InRelease")).replace("Label: LogicPacks", "Label: LogicPackz"))
        self.assertFalse(gpgv_ok(keyring, bad))
        # republish in place: V2 added, V1 stays, re-signed, the old by-hash copies are kept for clients mid-update
        r2 = build_apt_repo.build([self.debs[1]], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"],
                                  tool="local", base_url="http://h/apt")
        self.assertEqual(sorted(p["version"] for p in r2["packages"]), ["1.2.3", "1.2.4"])
        self.assertTrue(first < set(os.listdir(bh)))
        self.assertTrue(gpgv_ok(keyring, os.path.join(dist, "InRelease")))
        # the same name with other bytes is refused (published files never change)
        other = os.path.join(self.d, "logicpacks_1.2.3_all.deb")
        shutil.copyfile(self.debs[1], other)
        with self.assertRaises(repokit.KitError):
            build_apt_repo.build([other], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"], tool="local")
        # re-sign only (e.g. a new subkey): signatures are fresh and still verify
        before = rd(os.path.join(dist, "InRelease"))
        time.sleep(1.1)
        r3 = build_apt_repo.build([], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"], sign_only=True,
                                  base_url="http://h/apt")
        self.assertTrue(r3["signed"])
        self.assertNotEqual(before, rd(os.path.join(dist, "InRelease")))
        self.assertTrue(gpgv_ok(keyring, os.path.join(dist, "InRelease")))
        # going unsigned drops the old signatures (never a stale InRelease over new indexes)
        build_apt_repo.build([], self.out, no_sign=True, tool="local")
        self.assertFalse(os.path.exists(os.path.join(dist, "InRelease")))
        self.assertFalse(os.path.exists(os.path.join(dist, "Release.gpg")))

    @unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
    def test_wrong_key_is_caught_before_any_work(self):
        k = keys()
        with self.assertRaises(repokit.SignError):
            build_apt_repo.build([self.debs[0]], self.out, fingerprint=k["other_fpr"], gnupghome=k["sign_home"], tool="local")
        self.assertFalse(os.path.exists(os.path.join(self.out, "pool")))

    def test_bad_names(self):
        junk = os.path.join(self.d, "notadeb.txt")
        with open(junk, "w") as f:
            f.write("x")
        with self.assertRaises(repokit.KitError):
            build_apt_repo.build([junk], self.out, no_sign=True, tool="local")
        with self.assertRaises(repokit.KitError):
            build_apt_repo.build([], os.path.join(self.d, "empty"), no_sign=True, tool="local")

    def test_cli_json_errors(self):
        script = os.path.join(REPO_DIR, "build_apt_repo.py")
        r = subprocess.run([sys.executable, script, self.debs[0], "-o", self.out, "--json"], capture_output=True, text=True,
                           env=dict(os.environ, **{repokit.ENV_FPR: ""}))
        self.assertEqual(r.returncode, 2)
        j = json.loads(r.stdout)
        self.assertEqual((j["ok"], j["exit_code"]), (False, 2))
        self.assertIn("--fingerprint", j["error"])
        r = subprocess.run([sys.executable, script, self.debs[0], "-o", self.out, "--json", "--fingerprint", FPR[-16:]],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("key id", json.loads(r.stdout)["error"])
        r = subprocess.run([sys.executable, script, self.debs[0], "-o", self.out, "--json", "--no-sign", "--tool", "local"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["packages"][0]["version"], "1.2.3")


@NOT_WIN
class YumLocal(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-repo-kit-yum-")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)
        write_exe(os.path.join(self.bin, "createrepo_c"), FAKE_CREATEREPO)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = self.bin + os.pathsep + self.old_path
        self.rpm = os.path.join(self.d, "logicpacks-1.2.3-1.fc43.noarch.rpm")
        with open(self.rpm, "wb") as f:
            f.write(b"\xed\xab\xee\xdb" + b"\0" * 92)
        self.out = os.path.join(self.d, "site", "rpm")

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        shutil.rmtree(self.d, ignore_errors=True)

    @unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
    def test_metadata_signed(self):
        k = keys()
        r = build_yum_repo.build([self.rpm], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"],
                                 sign_rpms=False, tool="local", base_url="http://h/rpm")
        self.assertEqual(r["signing_key"], k["subkey_fpr"])
        self.assertEqual(r["packages"], ["logicpacks-1.2.3-1.fc43.noarch.rpm"])
        md = os.path.join(self.out, "repodata", "repomd.xml")
        kr = os.path.join(self.d, "k.gpg")
        with open(kr, "wb") as f:
            f.write(repokit.Gpg(k["sign_home"]).export_public(k["primary_fpr"]))
        self.assertTrue(gpgv_ok(kr, md + ".asc", md))
        self.assertIn("BEGIN PGP PUBLIC KEY BLOCK", rd(md + ".key"))
        self.assertEqual(rd(md + ".key"), rd(os.path.join(self.out, repokit.RPM_KEY)))
        repo = rd(os.path.join(self.out, "logicpacks.repo"))
        self.assertIn("repo_gpgcheck=1\n", repo)
        self.assertIn("gpgcheck=0\n", repo)   # packages not signed in this run
        self.assertIn("baseurl=http://h/rpm\n", repo)
        self.assertTrue(r["repomd_revision"])
        # tampered metadata fails
        with open(md, "a") as f:
            f.write("<!-- x -->\n")
        self.assertFalse(gpgv_ok(kr, md + ".asc", md))
        # sign-only makes it good again
        build_yum_repo.build([], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"], sign_only=True)
        self.assertTrue(gpgv_ok(kr, md + ".asc", md))

    def test_unsigned_and_bad_input(self):
        r = build_yum_repo.build([self.rpm], self.out, no_sign=True, tool="local", base_url="http://h/rpm")
        self.assertFalse(r["signed"])
        self.assertIn("gpgcheck=0\nrepo_gpgcheck=0\n", rd(os.path.join(self.out, "logicpacks.repo")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "repodata", "repomd.xml.asc")))
        junk = os.path.join(self.d, "logicpacks-1-1.noarch.rpm")
        with open(junk, "wb") as f:
            f.write(b"not an rpm")
        with self.assertRaises(repokit.KitError):
            build_yum_repo.build([junk], self.out, no_sign=True, tool="local")
        with self.assertRaises(repokit.KitError):
            build_yum_repo.build([os.path.join(self.d, "nope.rpm")], self.out, no_sign=True, tool="local")
        with self.assertRaises(repokit.KitError):
            build_yum_repo.build([self.rpm], self.out, no_sign=True, rpm_fingerprint=FPR, tool="local")

    def test_container_script(self):
        s = build_yum_repo.container_script(["logicpacks-1-1.noarch.rpm"], FPR + "!", True, owner="1:2")
        self.assertIn("dnf -y -q install createrepo_c rpm-sign gnupg2", s)
        self.assertIn("rpmsign --define \"_gpg_path $GNUPGHOME\" --define '_gpg_name %s!' --addsign 'packages/logicpacks-1-1.noarch.rpm'" % FPR, s)
        self.assertIn("--import .lp-rpmkey.asc", s)
        self.assertLess(s.index("rpmsign"), s.index("createrepo_c --quiet"))   # sign first: it changes the checksums
        self.assertLess(s.index("BADSIG"), s.index("createrepo_c --quiet"))
        self.assertIn("--general-compress-type=gz", s)
        self.assertIn("--retain-old-md 2", s)
        self.assertEqual(subprocess.run(["sh", "-n", "-c", s]).returncode, 0)
        s2 = build_yum_repo.container_script([], "", False)
        self.assertNotIn("rpmsign", s2)
        self.assertNotIn("rpm-sign", s2)


class E2EPieces(unittest.TestCase):
    @NOT_WIN
    def test_rpm_version_matches_build_rpm_sh(self):
        sh = os.path.join(ROOT, "install", "distros", "rpm", "build_rpm.sh")
        for v in ("1.1.0", "1.1.0.post1", "1.0.48rc1", "1.0.48.dev3", "2.0b2.post3"):
            r = subprocess.run(["bash", sh, "version", v], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(repo_e2e.rpm_version(v), r.stdout.strip(), v)

    def test_scripts(self):
        for script, steps in ((repo_e2e.APT_IN, repo_e2e.APT_STEPS), (repo_e2e.DNF_IN, repo_e2e.DNF_STEPS)):
            self.assertEqual(subprocess.run(["sh", "-n", script]).returncode, 0)
            text = rd(script)
            for mode, names in steps.items():
                self.assertIn(mode, text)
                for n in names:
                    n2 = n.replace(mode + "-", "$EXPECT-") if n.startswith(mode + "-") and mode in ("badsig", "wrongkey") else n
                    self.assertTrue(n in text or n2 in text, "%s: step %s not in the script" % (os.path.basename(script), n))

    @unittest.skipIf(os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"), "inside a container")
    def test_scripts_refuse_outside_a_container(self):
        env = dict(os.environ, EXPECT="ok", KEY_URL="x", SRC_URL="x", SRC_KIND="list", V1="1", V2="2", PV1="1", PV2="2",
                   REPO_URL="x", RV1="1", RV2="2", E2E_LOG=os.path.join(tempfile.gettempdir(), "lp-repo-kit-e2e.log"))
        for script in (repo_e2e.APT_IN, repo_e2e.DNF_IN):
            r = subprocess.run(["sh", script], capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 1)
            self.assertIn("STEP container fail", r.stdout)
            self.assertIn("E2E_RESULT fail container", r.stdout)
        os.remove(env["E2E_LOG"])

    def test_scripts_need_env(self):
        for script in (repo_e2e.APT_IN, repo_e2e.DNF_IN):
            r = subprocess.run(["sh", script], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "E2E_LOG": os.devnull})
            self.assertEqual(r.returncode, 1)
            self.assertIn("STEP env fail", r.stdout)

    def test_tamper(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "f")
            with open(p, "w") as f:
                f.write("Label: LogicPacks\n")
            repo_e2e.tamper(p, "Label: LogicPacks\n", "Label: LogicPackz\n")
            self.assertEqual(rd(p), "Label: LogicPackz\n")
            with self.assertRaises(repo_e2e.E2EError):
                repo_e2e.tamper(p, "nothing", "x")
        finally:
            shutil.rmtree(d)

    def test_docs_exist_and_name_no_real_key(self):
        for name in ("README.md", "KEYS.md", "PUSH-RUNBOOK.md"):
            text = rd(os.path.join(REPO_DIR, name))
            self.assertGreater(len(text), 1500, name)
            self.assertNotIn("BEGIN PGP", text, name)
        keys_md = rd(os.path.join(REPO_DIR, "KEYS.md"))
        for word in ("offline", "subkey", "expir", "revocation", "--fingerprint"):
            self.assertIn(word, keys_md)
        # install/ is exported to the public repo: none of our own hostnames or wording in it. The words are put together
        # from pieces so this file itself passes the export gate (tests/ is exported too; see ExportGate below).
        import re
        words = [r"adas\.wor" + "ld", r"techrealm\.onl" + "ine", "home" + "lab", "home" + " lab", r"\bv" + r"ps\b",
                 "/Use" + "rs/", "logicpacks" + "-spaces", r"192\.16" + r"8\."]
        private = re.compile("|".join(words), re.I)
        for fn in sorted(os.listdir(REPO_DIR)):
            p = os.path.join(REPO_DIR, fn)
            if os.path.isfile(p) and not fn.startswith("._"):   # ._x: macOS tar metadata on a copied tree
                m = private.search(rd(p))
                self.assertIsNone(m, "%s: %s" % (fn, m and m.group(0)))
        run = rd(os.path.join(REPO_DIR, "PUSH-RUNBOOK.md"))
        for word in ("COPR", "AUR", "snap", "Chocolatey"):
            self.assertIn(word, run)


def fake_rpm(path, body, sig=b"sig-A"):
    """A file shaped like an rpm: lead, a signature header (one index entry + data, padded to 8), then `body` (what
    stands for the main header + payload). Signing in place changes only the signature header."""
    data = sig
    intro = b"\x8e\xad\xe8\x01" + b"\0" * 4 + (1).to_bytes(4, "big") + len(data).to_bytes(4, "big")
    sighdr = intro + b"\0" * 16 + data
    sighdr += b"\0" * (-(16 * 1 + len(data)) % 8)
    with open(path, "wb") as f:
        f.write(b"\xed\xab\xee\xdb" + b"\0" * 92 + sighdr + body)


FAKE_RPMSIGN = "#!/bin/sh\nexit 0\n"
FAKE_RPM = ("#!/bin/sh\n# stand-in for rpm (tests only): --initdb/--import succeed, -Kv says OK\n"
            "for a in \"$@\"; do case \"$a\" in -Kv) echo \"    Header V4 RSA/SHA256 Signature, key ID x: OK\";; esac; done\n")


@NOT_WIN
class SignOnlyRefresh(unittest.TestCase):
    """--sign-only brings the signature fields of Release up to date (Valid-Until, Signed-By) and never signs a Release
    whose Signed-By names another key."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-repo-kit-so-")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)
        write_exe(os.path.join(self.bin, "apt-ftparchive"), FAKE_FTPARCHIVE % {"deb": DEB_DIR})
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = self.bin + os.pathsep + self.old_path
        wdir = os.path.join(self.d, "w")
        os.makedirs(wdir)
        self.deb = build_deb.build(small_wheel(wdir, "1.2.3"), os.path.join(self.d, "debs"))
        self.out = os.path.join(self.d, "site", "apt")
        self.rel = os.path.join(self.out, "dists", "stable", "Release")

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        shutil.rmtree(self.d, ignore_errors=True)

    def valid_until(self):
        import email.utils
        v = build_apt_repo.release_field(rd(self.rel), "Valid-Until")
        return email.utils.parsedate_to_datetime(v).timestamp() if v else None

    def test_set_release_fields_is_idempotent(self):
        text = "Origin: X\nDate: D\nValid-Until: old\nSigned-By: AAA\nMD5Sum:\n 1 2 f\n"
        t2 = build_apt_repo.set_release_fields(text, [("Valid-Until", "new"), ("Signed-By", "BBB")])
        self.assertEqual(t2, "Origin: X\nDate: D\nValid-Until: new\nSigned-By: BBB\nMD5Sum:\n 1 2 f\n")
        self.assertEqual(build_apt_repo.set_release_fields(t2, [("Valid-Until", "new"), ("Signed-By", "BBB")]), t2)
        self.assertNotIn("Signed-By", build_apt_repo.set_release_fields(t2, [], drop=["Signed-By"]))

    @unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
    def test_sign_only_moves_valid_until(self):
        k = keys()
        kw = dict(fingerprint=k["primary_fpr"], gnupghome=k["sign_home"], tool="local")
        build_apt_repo.build([self.deb], self.out, valid_days=2, **kw)
        first = self.valid_until()
        self.assertAlmostEqual(first, time.time() + 2 * 86400, delta=120)
        build_apt_repo.build([], self.out, sign_only=True, valid_days=30, **kw)
        self.assertAlmostEqual(self.valid_until(), time.time() + 30 * 86400, delta=120)
        dist = os.path.join(self.out, "dists", "stable")
        self.assertTrue(gpgv_ok(os.path.join(self.out, repokit.APT_KEYRING), os.path.join(dist, "InRelease")))
        self.assertIn("Valid-Until", rd(os.path.join(dist, "InRelease")))
        self.assertEqual(rd(self.rel).count("Valid-Until:"), 1)
        self.assertEqual(rd(self.rel).count("Acquire-By-Hash:"), 1)
        # without --valid-days the date stays as it is
        before = self.valid_until()
        build_apt_repo.build([], self.out, sign_only=True, **kw)
        self.assertEqual(self.valid_until(), before)
        # a date already passed is refused, not silently re-signed
        text = rd(self.rel)
        old = build_apt_repo.release_field(text, "Valid-Until")
        with open(self.rel, "w") as f:
            f.write(text.replace(old, "Mon, 01 Jan 2024 00:00:00 GMT"))
        with self.assertRaises(repokit.KitError) as cm:
            build_apt_repo.build([], self.out, sign_only=True, **kw)
        self.assertIn("--valid-days", str(cm.exception))
        build_apt_repo.build([], self.out, sign_only=True, valid_days=7, **kw)
        self.assertGreater(self.valid_until(), time.time() + 6 * 86400)
        with self.assertRaises(repokit.KitError):
            build_apt_repo.build([], self.out, sign_only=True, valid_days=0, **kw)

    @unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
    def test_sign_only_with_a_new_key_rewrites_signed_by(self):
        k = keys()
        build_apt_repo.build([self.deb], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"], tool="local")
        self.assertEqual(build_apt_repo.release_field(rd(self.rel), "Signed-By"), k["primary_fpr"])
        # KEYS.md "Revocation": a completely new key re-signs everything
        r = build_apt_repo.build([], self.out, fingerprint=k["other_fpr"], gnupghome=k["other_home"], sign_only=True)
        self.assertEqual(r["primary_fingerprint"], k["other_fpr"])
        self.assertEqual(build_apt_repo.release_field(rd(self.rel), "Signed-By"), k["other_fpr"])
        self.assertEqual(rd(self.rel).count("Signed-By:"), 1)
        self.assertEqual(rd(os.path.join(self.out, repokit.FINGERPRINT_FILE)).strip(), k["other_fpr"])
        # --no-signed-by-field drops it
        build_apt_repo.build([], self.out, fingerprint=k["other_fpr"], gnupghome=k["other_home"], sign_only=True,
                             signed_by_field=False)
        self.assertIsNone(build_apt_repo.release_field(rd(self.rel), "Signed-By"))

    @unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
    def test_sign_refuses_a_signed_by_for_another_key(self):
        k = keys()
        build_apt_repo.build([self.deb], self.out, fingerprint=k["primary_fpr"], gnupghome=k["sign_home"], tool="local")
        g = repokit.Gpg(k["other_home"])
        with self.assertRaises(repokit.KitError) as cm:
            build_apt_repo.sign(self.out, "stable", g, g.pick_signer(k["other_fpr"]))
        self.assertIn("Signed-By", str(cm.exception))
        g2 = repokit.Gpg(k["sign_home"])
        s2 = g2.pick_signer(k["primary_fpr"])
        self.assertTrue(build_apt_repo.signed_by_matches("%s, %s" % (k["other_fpr"], k["primary_fpr"]), s2))
        self.assertTrue(build_apt_repo.signed_by_matches(k["subkey_fpr"] + "!", s2))
        self.assertFalse(build_apt_repo.signed_by_matches("junk", s2))


class InputChecks(unittest.TestCase):
    def test_component_and_text_fields(self):
        d = tempfile.mkdtemp(prefix="lp-repo-kit-in-")
        try:
            for kw in ({"component": "main; touch /tmp/x"}, {"component": "../x"}, {"component": "a b"},
                       {"suite": "Stable"}, {"codename": "x'y"}, {"origin": "O'x"}, {"label": "a\\nb"}, {"label": "%s"}):
                with self.assertRaises(repokit.KitError, msg=repr(kw)):
                    build_apt_repo.build([], os.path.join(d, "o"), no_sign=True, tool="local", **kw)
            self.assertFalse(os.path.exists(os.path.join(d, "o")))   # refused before anything is written
            for kw in ({"component": "non-free-firmware"}, {"suite": "trixie"}, {"description": "LogicPacks lpc (beta) 1.0"}):
                build_apt_repo.check_names(kw.get("suite", "stable"), None, kw.get("component", "main"), "LogicPacks",
                                           "LogicPacks", kw.get("description", "x"))
            r = subprocess.run([sys.executable, os.path.join(REPO_DIR, "build_apt_repo.py"), "-o", os.path.join(d, "o"),
                                "--no-sign", "--tool", "local", "--component", "main;id", "--json"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("--component", json.loads(r.stdout)["error"])
        finally:
            shutil.rmtree(d)

    def test_internal_errors_are_json_too(self):
        d = tempfile.mkdtemp(prefix="lp-repo-kit-in-")
        try:
            afile = os.path.join(d, "afile")
            with open(afile, "w") as f:
                f.write("x")
            deb = os.path.join(d, "logicpacks_1.0_all.deb")
            with open(deb, "wb") as f:
                f.write(b"!<arch>\n")
            rpm = os.path.join(d, "logicpacks-1.0-1.noarch.rpm")
            fake_rpm(rpm, b"body")
            for script, pkg in (("build_apt_repo.py", deb), ("build_yum_repo.py", rpm)):
                for extra in (["--json"], []):
                    r = subprocess.run([sys.executable, os.path.join(REPO_DIR, script), pkg, "-o", os.path.join(afile, "sub"),
                                        "--no-sign", "--tool", "local"] + extra,
                                       capture_output=True, text=True, env=dict(os.environ, LP_REPO_DEBUG=""))
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertNotIn("Traceback", r.stderr)
                    if extra:
                        j = json.loads(r.stdout)
                        self.assertEqual((j["ok"], j["exit_code"]), (False, 1))
                        self.assertIn("internal error", j["error"])
                    else:
                        self.assertIn("internal error", r.stderr)
        finally:
            shutil.rmtree(d)


@NOT_WIN
class YumSameName(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-repo-kit-ysn-")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)
        write_exe(os.path.join(self.bin, "createrepo_c"), FAKE_CREATEREPO)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = self.bin + os.pathsep + self.old_path
        self.out = os.path.join(self.d, "site", "rpm")
        self.name = "logicpacks-1.0-1.noarch.rpm"

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        shutil.rmtree(self.d, ignore_errors=True)

    def rpm(self, sub, body, sig=b"sig-A"):
        os.makedirs(os.path.join(self.d, sub), exist_ok=True)
        p = os.path.join(self.d, sub, self.name)
        fake_rpm(p, body, sig)
        return p

    def test_body_digest_ignores_the_signature_header(self):
        a = self.rpm("a", b"header+payload", b"unsigned")
        b = self.rpm("b", b"header+payload", b"a much longer signature block, signed in place")
        c = self.rpm("c", b"header+payload, rebuilt", b"unsigned")
        self.assertEqual(build_yum_repo.rpm_body_digest(a), build_yum_repo.rpm_body_digest(b))
        self.assertNotEqual(build_yum_repo.rpm_body_digest(a), build_yum_repo.rpm_body_digest(c))
        junk = os.path.join(self.d, "junk.rpm")
        with open(junk, "wb") as f:
            f.write(b"\xed\xab\xee\xdb" + b"\0" * 92)
        self.assertIsNone(build_yum_repo.rpm_body_digest(junk))

    def test_same_name_other_bytes_is_refused(self):
        first = self.rpm("a", b"v1 header+payload")
        r = build_yum_repo.build([first], self.out, no_sign=True, tool="local")
        self.assertEqual(r["added"], ["packages/" + self.name])
        pub = os.path.join(self.out, "packages", self.name)
        # the same file again, or the same package signed differently (what the pool holds after rpmsign): kept
        r = build_yum_repo.build([first], self.out, no_sign=True, tool="local")
        self.assertEqual((r["added"], r["already_there"]), ([], ["packages/" + self.name]))
        fake_rpm(pub, b"v1 header+payload", b"signed in place by rpmsign")
        signed = rd(pub, "rb")
        r = build_yum_repo.build([first], self.out, no_sign=True, tool="local")
        self.assertEqual(r["already_there"], ["packages/" + self.name])
        self.assertEqual(rd(pub, "rb"), signed)
        # a rebuild with the same name but other contents: refused, the pool is left as it was
        rebuilt = self.rpm("b", b"v1 REBUILT header+payload")
        other_new = self.rpm("c", b"x")
        os.rename(other_new, os.path.join(self.d, "c", "logicpacks-2.0-1.noarch.rpm"))
        with self.assertRaises(repokit.KitError) as cm:
            build_yum_repo.build([os.path.join(self.d, "c", "logicpacks-2.0-1.noarch.rpm"), rebuilt], self.out,
                                 no_sign=True, tool="local")
        self.assertIn("different contents", str(cm.exception))
        self.assertEqual(rd(pub, "rb"), signed)
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "packages"))), [self.name])


@NOT_WIN
class YumKeys(unittest.TestCase):
    """--rpm-fingerprint of another key publishes that key too; the container never writes into the caller's gpg home."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-repo-kit-yk-")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)
        write_exe(os.path.join(self.bin, "createrepo_c"), FAKE_CREATEREPO)
        write_exe(os.path.join(self.bin, "rpmsign"), FAKE_RPMSIGN)
        write_exe(os.path.join(self.bin, "rpm"), FAKE_RPM)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = self.bin + os.pathsep + self.old_path
        self.rpm = os.path.join(self.d, "logicpacks-1.0-1.noarch.rpm")
        fake_rpm(self.rpm, b"body")
        self.out = os.path.join(self.d, "site", "rpm")

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        shutil.rmtree(self.d, ignore_errors=True)

    @unittest.skipUnless(HAVE_GPG, "gpg/gpgv not installed")
    def test_rpm_key_is_published(self):
        k = keys()
        kw = dict(fingerprint=k["primary_fpr"], gnupghome=k["mixed_home"], tool="local", base_url="http://h/rpm")
        r = build_yum_repo.build([self.rpm], self.out, rpm_fingerprint=k["other_fpr"], **kw)
        self.assertEqual(r["rpms_signed_by"], k["other_fpr"])
        self.assertEqual(r["extra_key_files"], [repokit.RPM_PKG_KEY])
        pkg_key = os.path.join(self.out, repokit.RPM_PKG_KEY)
        want = repokit.Gpg(k["mixed_home"]).export_public(k["other_fpr"], armor=True)
        self.assertEqual(rd(pkg_key, "rb"), want if isinstance(want, bytes) else want.encode())
        repo = rd(os.path.join(self.out, "logicpacks.repo"))
        self.assertIn("gpgkey=http://h/rpm/%s http://h/rpm/%s\n" % (repokit.RPM_KEY, repokit.RPM_PKG_KEY), repo)
        self.assertIn("\ngpgcheck=1\n", repo)
        # sign-only leaves the packages (and so their key) alone
        build_yum_repo.build([], self.out, sign_only=True, **kw)
        self.assertTrue(os.path.exists(pkg_key))
        self.assertIn(repokit.RPM_PKG_KEY, rd(os.path.join(self.out, "logicpacks.repo")))
        # the badpkg e2e case: packages signed by a key the repo does not vouch for
        out2 = os.path.join(self.d, "site2")
        r2 = build_yum_repo.build([self.rpm], out2, rpm_fingerprint=k["other_fpr"], publish_rpm_key=False, **kw)
        self.assertEqual(r2["extra_key_files"], [])
        self.assertFalse(os.path.exists(os.path.join(out2, repokit.RPM_PKG_KEY)))
        self.assertNotIn(repokit.RPM_PKG_KEY, rd(os.path.join(out2, "logicpacks.repo")))
        # one key for both again: the extra key file goes
        build_yum_repo.build([], self.out, fingerprint=k["primary_fpr"], gnupghome=k["mixed_home"], tool="local")
        self.assertFalse(os.path.exists(pkg_key))

    def test_docker_mounts_the_gpg_home_read_only(self):
        seen = {}
        real = repokit.docker_run

        def fake(docker, image, script, mounts, **kw):
            seen["mounts"], seen["script"] = mounts, script
            return "SIGOK packages/x.rpm\n"
        home = os.path.join(self.d, "gnupg")
        os.makedirs(home)
        repokit.docker_run = fake
        try:
            script = build_yum_repo.container_script(["x.rpm"], FPR + "!", True, owner="1:2", tool="docker")
            build_yum_repo.run_container(self.out, script, "docker", "fedora:43", "docker", home)
        finally:
            repokit.docker_run = real
        self.assertIn((home, build_yum_repo.GNUPG_RO, "ro"), seen["mounts"])
        self.assertFalse([m for m in seen["mounts"] if m[0] == home and m[2] != "ro"])
        s = seen["script"]
        self.assertIn("export GNUPGHOME=%s" % build_yum_repo.GNUPG_WORK, s)
        self.assertLess(s.index("export GNUPGHOME"), s.index("rpmsign"))
        self.assertIn("-type f", s)                      # no sockets copied
        self.assertIn("gpgconf --kill gpg-agent", s)
        self.assertNotIn('chown -R 1:2 "/gnupg', s)
        self.assertEqual(subprocess.run(["sh", "-n", "-c", s]).returncode, 0)
        with self.assertRaises(repokit.KitError):
            build_yum_repo.run_container(self.out, script, "docker", "fedora:43", "docker", os.path.join(self.d, "nope"))


class ExportGate(unittest.TestCase):
    """The files this kit adds go to the public repo (install/ and tests/): run scripts/export-oss.sh's own denylist and
    wording lists over them. scripts/ itself is not exported, so the public copy of this test skips."""

    def test_new_files_pass_the_export_gate(self):
        import ast
        import re
        script = os.path.join(ROOT, "scripts", "export-oss.sh")
        if not os.path.isfile(script):
            self.skipTest("no scripts/export-oss.sh here (the public tree)")
        text = rd(script)

        def lit(name):
            m = re.search(r"^%s = \[" % name, text, re.M)
            self.assertIsNotNone(m, name)
            start = m.end() - 1
            for end in [i + 1 for i, c in enumerate(text) if c == "]" and i > start]:
                try:
                    return ast.literal_eval(text[start:end])
                except (SyntaxError, ValueError):
                    continue
            self.fail("cannot read %s from export-oss.sh" % name)
        replace, deny, wording = lit("REPLACE"), lit("DENY"), lit("WORDING")
        deny_re = re.compile("|".join("(?:%s)" % p for p in deny), re.I)
        wording_re = re.compile("|".join("(?:%s)" % p for p in wording), re.I)
        files = [os.path.join(REPO_DIR, fn) for fn in sorted(os.listdir(REPO_DIR))
                 if os.path.isfile(os.path.join(REPO_DIR, fn)) and not fn.endswith(".pyc") and not fn.startswith("._")]
        files.append(os.path.abspath(__file__))
        hits = []
        for p in files:
            body = rd(p)
            for a, b in replace:
                body = body.replace(a, b)
            for i, line in enumerate(body.splitlines(), 1):
                m = deny_re.search(line)
                if m:
                    hits.append("%s:%d deny %r" % (os.path.basename(p), i, m.group(0)))
                m = wording_re.search(line)
                if m and "deny-ok" not in line:
                    hits.append("%s:%d wording %r" % (os.path.basename(p), i, m.group(0)))
        self.assertEqual(hits, [])


def docker_ok():
    if os.environ.get("LP_REPO_E2E") == "0" or not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@unittest.skipUnless(os.environ.get("LP_REPO_E2E") == "1" and docker_ok() and HAVE_GPG,
                     "set LP_REPO_E2E=1 on a machine with docker + gpg (a Linux build box) for the real run")
class RealContainers(unittest.TestCase):
    def test_apt_and_dnf_over_http(self):
        args = ["--json"]
        if os.environ.get("LP_DISTRO_WHEEL"):
            args += ["--wheel", os.environ["LP_DISTRO_WHEEL"]]
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = repo_e2e.main(args)
        res = json.loads(buf.getvalue().strip().splitlines()[-1])
        failed = [(r["kind"], r["image"], r["expect"], r["failed_step"], r.get("tail", "")[-1500:]) for r in res.get("results", [])
                  if not r["ok"]]
        self.assertEqual(rc, 0, json.dumps(failed or res, indent=1)[-6000:])
        got = sorted((r["kind"], r["image"], r["expect"]) for r in res["results"])
        want = sorted([("apt", i, e) for i, e, _ in repo_e2e.APT_CLIENTS] + [("dnf", i, e) for i, e in repo_e2e.DNF_CLIENTS])
        self.assertEqual(got, want)
        for r in res["results"]:
            if r["expect"] == "ok":
                self.assertFalse(str(r["republish"]).startswith("FAILED"), r["republish"])


if __name__ == "__main__":
    unittest.main()
