"""Crypto: every primitive comes from the `cryptography` library, and data written by lp <= 1.0.21 still opens.

tests/fixtures/crypto-v1/ (blobs.json = the files, base64) was written by lp 1.0.21's own code (stdlib LPV1 vault and sealed identity, LPE1 files, lp-wrap-v1
wrapped keys, the hand-built CA) and by the converter page's old JavaScript (browser-*). The keys in it are counting
bytes, made for these tests only."""
import base64
import hashlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from lp import ca, client, consent, crypto, deps, e2e, ed25519, util, vault, webauthn  # noqa: E402

FX = os.path.join(HERE, "fixtures", "crypto-v1")
F = json.load(open(os.path.join(FX, "fixtures.json")))
H = bytes.fromhex


BLOBS = json.load(open(os.path.join(FX, "blobs.json")))   # the binary files lp 1.0.21 wrote, base64


def fx(name):
    return base64.b64decode(BLOBS[name])


class Home(unittest.TestCase):
    """A throwaway LP_HOME with the fixture master key in the file store."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lp-crypto-")
        self._env = {k: os.environ.get(k) for k in ("LP_HOME", "LP_MASTER_BACKEND")}
        os.environ["LP_HOME"], os.environ["LP_MASTER_BACKEND"] = self.home, "file"
        util.write_private(os.path.join(self.home, "master.key"), base64.b64encode(H(F["master_hex"])))

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.home, ignore_errors=True)

    def put(self, name, data):
        util.write_private(os.path.join(self.home, name), data)
        return os.path.join(self.home, name)


class Library(unittest.TestCase):
    def test_cryptography_is_the_backend(self):
        deps.ensure()
        self.assertGreaterEqual(deps.version(), deps.MIN)
        self.assertTrue(deps.describe().startswith("cryptography "))

    def test_no_hand_rolled_primitives_left(self):
        """No curve, cipher or prime arithmetic in lp/: a regression guard for the review finding."""
        for fn in ("ed25519.py", "e2e.py", "vault.py", "webauthn.py", "ca.py", "privpart.py"):
            src = open(os.path.join(ROOT, "lp", fn)).read()
            for needle in ("_is_probable_prime", "def _mul(", "def _add(", "A24", "def x25519(k, u)", "def _keystream(", "def _ks("):
                self.assertNotIn(needle, src, "%s still has %s" % (fn, needle))

    def test_ed25519_rfc8032_vector(self):
        sk = H("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        pk = H("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = H("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertEqual(ed25519.public_key(sk), pk)
        self.assertEqual(ed25519.sign(sk, b""), sig)
        self.assertTrue(ed25519.verify(pk, b"", sig))
        self.assertFalse(ed25519.verify(pk, b"x", sig))
        self.assertFalse(ed25519.verify(b"\x00" * 31, b"", sig))
        self.assertFalse(ed25519.verify(pk, b"", sig[:63]))

    def test_ed25519_signatures_unchanged(self):
        """Ed25519 is deterministic: the new backend makes the same signature lp 1.0.21 made, and verifies the old one."""
        seed, pub = H(F["identity_seed_hex"]), H(F["identity_pub_hex"])
        self.assertEqual(ed25519.public_key(seed), pub)
        self.assertEqual(ed25519.sign(seed, b"lp fixture message").hex(), F["ed25519_sig_hex"])
        self.assertTrue(ed25519.verify(pub, b"lp fixture message", H(F["ed25519_sig_hex"])))

    def test_aead_rejects_any_change(self):
        k = os.urandom(32)
        blob = crypto.aead_seal(k, b"hello", b"aad")
        self.assertEqual(crypto.aead_open(k, blob, b"aad"), b"hello")
        for i in range(len(blob)):
            bad = bytearray(blob)
            bad[i] ^= 1
            with self.assertRaises(ValueError):
                crypto.aead_open(k, bytes(bad), b"aad")
        with self.assertRaises(ValueError):
            crypto.aead_open(k, blob, b"other aad")
        self.assertNotEqual(crypto.aead_seal(k, b"hello", b"aad")[:12], blob[:12])   # fresh nonce every time


class VaultFormats(Home):
    def test_v1_vault_opens_upgrades_and_keeps_backup(self):
        p = self.put("vault.bin", fx("vault.bin"))
        v = vault.Vault(store=vault.FileStore())
        self.assertEqual(v.all_values(), F["vault_values"])
        new = open(p, "rb").read()
        self.assertEqual(new[:4], b"LPV2")
        self.assertEqual(open(p + ".v1.bak", "rb").read(), fx("vault.bin"))
        if os.name == "posix":
            self.assertEqual(os.stat(p + ".v1.bak").st_mode & 0o777, 0o600)
        self.assertEqual(vault.Vault(store=vault.FileStore()).all_values(), F["vault_values"])
        self.assertEqual(open(p, "rb").read(), new)            # already LPV2: not rewritten on read
        self.assertNotIn(b"fixture-value", new)
        v.put("FIXTURE_KEY_C", "fixture-value-gamma-3", {})     # writes stay LPV2, backup untouched
        self.assertEqual(open(p, "rb").read()[:4], b"LPV2")
        self.assertEqual(open(p + ".v1.bak", "rb").read(), fx("vault.bin"))
        self.assertEqual(vault.decrypt(H(F["master_hex"]), fx("vault.bin")), json.dumps(F["vault_values"]).encode())

    def test_v2_tamper_and_wrong_key(self):
        m = H(F["master_hex"])
        blob = vault.encrypt(m, b"secret-ish")
        self.assertEqual(blob[:4], b"LPV2")
        self.assertEqual(len(blob), 4 + 12 + len(b"secret-ish") + 16)
        self.assertEqual(vault.decrypt(m, blob), b"secret-ish")
        for i in (3, 4, 20, len(blob) - 1):
            bad = bytearray(blob)
            bad[i] ^= 1
            with self.assertRaises(util.LpError):
                vault.decrypt(m, bytes(bad))
        with self.assertRaises(util.LpError):
            vault.decrypt(os.urandom(32), blob)
        bad = bytearray(fx("vault.bin"))
        bad[-1] ^= 1
        with self.assertRaises(util.LpError):
            vault.decrypt(m, bytes(bad))

    def test_v1_identity_upgrades(self):
        p = self.put("identity.bin", fx("identity.bin"))
        util.save_config({"handle": "fixture"})
        handle, sk, pk = client.identity()
        self.assertEqual((handle, sk.hex(), pk.hex()), ("fixture", F["identity_seed_hex"], F["identity_pub_hex"]))
        self.assertEqual(open(p, "rb").read()[:4], b"LPV2")
        self.assertTrue(os.path.exists(p + ".v1.bak"))
        self.assertEqual(client.identity()[1].hex(), F["identity_seed_hex"])

    def test_consent_old_mac_still_counts_new_ones_use_hkdf(self):
        c = F["consent"]
        util.save_json(os.path.join(self.home, "consent.json"),
                       {c["ref"]: {"version": c["version"], "at": c["at"], "how": c["how"], "mac": c["mac"]}})
        self.assertTrue(consent.allowed(c["ref"], {"version": c["version"]}))
        self.assertFalse(consent.allowed(c["ref"], {"version": "2.0"}))
        consent.record([("@fx/other", "1")], "dialog")
        rec = util.load_json(os.path.join(self.home, "consent.json"))["@fx/other"]
        self.assertTrue(consent.allowed("@fx/other", {"version": "1"}))
        legacy = consent._mac(consent._key(legacy=True), "@fx/other", "1", rec["how"], rec["at"])
        self.assertNotEqual(rec["mac"], legacy)


class E2EFormats(unittest.TestCase):
    ck = H(F["content_key_hex"])
    rseed, rpub = H(F["recipient_seed_hex"]), H(F["recipient_pub_hex"])

    def test_old_lpe1_files_open(self):
        self.assertEqual(e2e.decrypt(self.ck, fx("file.lpe1")), base64.b64decode(F["file_plaintext_b64"]))
        self.assertEqual(e2e.decrypt(self.ck, fx("empty.lpe1")), b"")
        self.assertEqual(e2e.decrypt(self.ck, fx("browser-file.lpe1")).decode(), F["browser_file_plaintext"])
        self.assertTrue(e2e.is_ciphertext(fx("file.lpe1")))
        bad = bytearray(fx("file.lpe1"))
        bad[-1] ^= 1
        with self.assertRaises(ValueError):
            e2e.decrypt(self.ck, bytes(bad))

    def test_old_wrapped_keys_open(self):
        for n in ("wrapped-handle.v1", "browser-wrapped-handle.v1"):
            self.assertEqual(e2e.unwrap_mine(self.rseed, self.rpub, fx(n)), self.ck, n)
        for n in ("wrapped-code.v1", "browser-wrapped-code.v1"):
            self.assertEqual(e2e.decrypt(e2e.code_key(F["code"]), fx(n)), self.ck, n)
        self.assertEqual(e2e.code_id(F["code"]), F["browser_code_id"])

    def test_lpe2_round_trip(self):
        for data in (b"", b"x", os.urandom(100000)):
            blob = e2e.encrypt(self.ck, data)
            self.assertEqual(blob[:4], b"LPE2")
            self.assertTrue(e2e.is_ciphertext(blob))
            self.assertEqual(e2e.decrypt(self.ck, blob), data)
        with self.assertRaises(ValueError):
            e2e.decrypt(os.urandom(32), e2e.encrypt(self.ck, b"data"))
        self.assertFalse(e2e.is_ciphertext(b"LPE2short"))
        self.assertFalse(e2e.is_ciphertext(b"plain text file"))

    def test_wrap_v2(self):
        w = e2e.wrap_to(self.rpub, self.ck)
        self.assertEqual(w[32:36], b"LPE2")
        self.assertEqual(e2e.unwrap_mine(self.rseed, self.rpub, w), self.ck)
        other_seed, other_pub = ed25519.generate()
        with self.assertRaises(ValueError):
            e2e.unwrap_mine(other_seed, other_pub, w)
        self.assertNotEqual(e2e.wrap_to(self.rpub, self.ck)[:32], w[:32])   # fresh ephemeral key
        c = e2e.new_code()
        self.assertRegex(c, r"^LP-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")

    def test_private_part_old_and_new(self):
        from lp import privpart
        old = F["privpart_v1"]
        self.assertEqual(privpart.unwrap(old["entry"], self.rseed), self.ck)
        self.assertEqual(json.loads(vault.decrypt(self.ck, base64.b64decode(old["blob_b64"])))["files"], old["files"])
        new = privpart.wrap(self.ck, self.rpub)
        self.assertEqual(new["v"], 2)
        self.assertEqual(privpart.unwrap(new, self.rseed), self.ck)
        self.assertEqual(base64.urlsafe_b64decode(new["wrapped"] + "==")[:4], b"LPV2")
        with self.assertRaises(util.LpError):
            privpart.unwrap(dict(new, v=1), self.rseed)


@unittest.skipUnless(shutil.which("node") and os.path.exists(os.path.join(ROOT, "converter", "web", "e2e.js")),
                     "needs node and the converter page source")
class BrowserInterop(unittest.TestCase):
    """The converter page (WebCrypto) and lp (cryptography) read each other's LPE2 and lp-wrap-v2."""

    def test_browser_and_lp_agree(self):
        ck = H(F["content_key_hex"])
        from_lp = e2e.encrypt(ck, b"made by lp")
        js = """
const fs = require("fs");
const E2E = new Function(fs.readFileSync(process.argv[1], "utf8") + "\\nreturn E2E;")();
const hx = h => Uint8Array.from(h.match(/../g).map(x => parseInt(x, 16)));
(async () => {
  const ck = hx(process.argv[2]), out = {};
  out.file = E2E.b64(await E2E.encrypt(ck, E2E.enc("made by the browser")));
  out.wrapped = E2E.b64(await E2E.wrapTo(hx(process.argv[3]), ck));
  out.code = E2E.b64(await E2E.encrypt(await E2E.codeKey(process.argv[4]), ck));
  out.code_id = await E2E.codeId(process.argv[4]);
  out.from_lp = new TextDecoder().decode(await E2E.decrypt(ck, E2E.unb64(process.argv[5])));
  try { await E2E.decrypt(hx("00".repeat(32)), E2E.unb64(process.argv[5])); out.wrong_key = "opened" } catch (e) { out.wrong_key = e.message }
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1) });
"""
        r = subprocess.run(["node", "-e", js, os.path.join(ROOT, "converter", "web", "e2e.js"), F["content_key_hex"],
                            F["recipient_pub_hex"], F["code"], base64.b64encode(from_lp).decode()],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(e2e.decrypt(ck, base64.b64decode(out["file"])), b"made by the browser")
        self.assertEqual(base64.b64decode(out["file"])[:4], b"LPE2")
        self.assertEqual(e2e.unwrap_mine(H(F["recipient_seed_hex"]), H(F["recipient_pub_hex"]), base64.b64decode(out["wrapped"])), ck)
        self.assertEqual(e2e.decrypt(e2e.code_key(F["code"]), base64.b64decode(out["code"])), ck)
        self.assertEqual(out["code_id"], e2e.code_id(F["code"]))
        self.assertEqual(out["from_lp"], "made by lp")
        self.assertEqual(out["wrong_key"], "wrong key or tampered ciphertext")


class LocalCA(Home):
    def _handshake(self, host):
        """Real TLS: keyd's server context for `host`, a client trusting only ca.pem."""
        sctx = ca.server_context(host)
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        err = []

        def serve():
            try:
                conn, _ = srv.accept()
                with sctx.wrap_socket(conn, server_side=True) as s:
                    s.sendall(b"ok")
            except Exception as e:   # noqa: BLE001
                err.append(e)
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        cctx = ssl.create_default_context(cafile=ca.ca_pem_path())
        with socket.create_connection(("127.0.0.1", port), timeout=10) as raw:
            with cctx.wrap_socket(raw, server_hostname=host) as s:
                got = s.recv(2)
        t.join(10)
        srv.close()
        self.assertEqual((got, err), (b"ok", []))

    def test_old_ca_keeps_working(self):
        d = os.path.join(self.home, "ca")
        os.makedirs(d)
        shutil.copy(os.path.join(FX, "ca.json"), os.path.join(d, "ca.json"))
        shutil.copy(os.path.join(FX, "ca-cert.pem.txt"), os.path.join(d, "ca.pem"))
        leaf = ca._key_from_json(json.load(open(os.path.join(FX, "ca.json")))["leaf_key"])
        util.write_private(os.path.join(d, "leaf.key"), ca.key_pem(leaf))
        ca._ctx_cache.clear()
        before = open(os.path.join(d, "ca.pem")).read()
        self._handshake("api.fixture.example")
        self.assertEqual(open(os.path.join(d, "ca.pem")).read(), before)   # the trusted CA did not change

    def test_new_ca(self):
        ca._ctx_cache.clear()
        st = ca.ensure_ca()
        self.assertEqual(ca._key_from_json(st["ca_key"]).key_size, 2048)   # stored as PEM from now on
        self._handshake("api.new.example")
        self._handshake("127.0.0.1")


class Passkeys(unittest.TestCase):
    def test_es256_registration_and_assertion(self):
        a = webauthn.SoftAuthenticator("logicpacks.io", "https://logicpacks.io")
        ok = lambda o: o == "https://logicpacks.io"   # noqa: E731
        ch = os.urandom(32)
        r = a.create(webauthn.b64u(ch))
        reg = webauthn.verify_registration("logicpacks.io", ok, ch, webauthn.unb64u(r["clientDataJSON"]), webauthn.unb64u(r["attestationObject"]))
        ch2 = os.urandom(32)
        g = a.get(webauthn.b64u(ch2))
        n = webauthn.verify_assertion("logicpacks.io", ok, ch2, reg["pub"], reg["sign_count"], webauthn.unb64u(g["clientDataJSON"]),
                                      webauthn.unb64u(g["authenticatorData"]), webauthn.unb64u(g["signature"]))
        self.assertGreater(n, reg["sign_count"])
        bad = bytearray(webauthn.unb64u(g["signature"]))
        bad[-1] ^= 1
        with self.assertRaises(webauthn.WebAuthnError):
            webauthn.verify_assertion("logicpacks.io", ok, ch2, reg["pub"], 0, webauthn.unb64u(g["clientDataJSON"]),
                                      webauthn.unb64u(g["authenticatorData"]), bytes(bad))
        self.assertFalse(webauthn.p256_on_curve(1, 2))

    def test_rs256_and_eddsa(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        n = k.public_key().public_numbers()
        sig = k.sign(b"msg", padding.PKCS1v15(), hashes.SHA256())
        self.assertTrue(webauthn.verify_sig({"alg": -257, "n": "%x" % n.n, "e": n.e}, b"msg", sig))
        self.assertFalse(webauthn.verify_sig({"alg": -257, "n": "%x" % n.n, "e": n.e}, b"msg2", sig))
        seed, pub = ed25519.generate()
        self.assertTrue(webauthn.verify_sig({"alg": -8, "x": pub.hex()}, b"m", ed25519.sign(seed, b"m")))
        self.assertEqual(hashlib.sha256(b"").hexdigest()[:4], "e3b0")


if __name__ == "__main__":
    unittest.main()
