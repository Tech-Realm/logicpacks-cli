"""Local key vault: an encrypted file whose master key lives in the OS secret store.

Cipher (stdlib only): HKDF-SHA256 derives enc/mac keys from the 32-byte master key; the plaintext is XORed with an
HMAC-SHA256 counter-mode keystream (PRF-CTR, random 16-byte nonce) and authenticated with HMAC-SHA256 over
version|nonce|ciphertext (encrypt-then-MAC). Values never leave this module except to keyd's swap path.

Master key stores: macOS `security` keychain (written through `security -i` on stdin, so never in argv),
Windows DPAPI (CryptProtectData via ctypes, user scope), Linux libsecret (`secret-tool`, value on stdin) when present,
else a 0600 file with a warning. LP_MASTER_BACKEND=file|keychain|dpapi|libsecret forces one.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys

from . import util
from .util import LpError

VERSION = b"LPV1"
SERVICE = "logicpacks-keyd"


# ------------------------------------------------------------------ crypto
def _hkdf(key, info, n=32):
    prk = hmac.new(b"logicpacks-vault", key, hashlib.sha256).digest()
    out, t, i = b"", b"", 1
    while len(out) < n:
        t = hmac.new(prk, t + info + bytes([i]), hashlib.sha256).digest()
        out += t
        i += 1
    return out[:n]


def _keystream(k, nonce, n):
    out = bytearray()
    ctr = 0
    while len(out) < n:
        out += hmac.new(k, nonce + ctr.to_bytes(8, "big"), hashlib.sha256).digest()
        ctr += 1
    return bytes(out[:n])


def encrypt(master, plaintext):
    ek, mk = _hkdf(master, b"enc"), _hkdf(master, b"mac")
    nonce = secrets.token_bytes(16)
    ct = bytes(a ^ b for a, b in zip(plaintext, _keystream(ek, nonce, len(plaintext))))
    tag = hmac.new(mk, VERSION + nonce + ct, hashlib.sha256).digest()
    return VERSION + nonce + tag + ct


def decrypt(master, blob):
    if blob[:4] != VERSION:
        raise LpError("vault: unknown format")
    nonce, tag, ct = blob[4:20], blob[20:52], blob[52:]
    ek, mk = _hkdf(master, b"enc"), _hkdf(master, b"mac")
    if not hmac.compare_digest(tag, hmac.new(mk, VERSION + nonce + ct, hashlib.sha256).digest()):
        raise LpError("vault: integrity check failed (wrong master key or tampered file)")
    return bytes(a ^ b for a, b in zip(ct, _keystream(ek, nonce, len(ct))))


# ------------------------------------------------------------------ master key stores
def _account():
    return "master-" + hashlib.sha256(os.path.abspath(util.home()).encode()).hexdigest()[:12]


class FileStore:
    name = "file"

    def _p(self):
        return util.path("master.key")

    def get(self):
        try:
            with open(self._p(), "rb") as f:
                return base64.b64decode(f.read().strip())
        except OSError:
            return None

    def put(self, key):
        util.write_private(self._p(), base64.b64encode(key))

    def delete(self):
        try:
            os.remove(self._p())
        except OSError:
            pass


class KeychainStore:
    """macOS login keychain via /usr/bin/security; the secret is passed on stdin to `security -i`."""
    name = "keychain"

    def get(self):
        r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", _account(), "-w"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return None
        return bytes.fromhex(r.stdout.strip())

    def put(self, key):
        cmd = 'add-generic-password -U -s %s -a %s -l "LogicPacks vault master key" -w %s\n' % (SERVICE, _account(), key.hex())
        r = subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True)
        if r.returncode != 0 or self.get() != key:
            raise LpError("could not store the master key in the macOS keychain: %s" % (r.stderr.strip() or r.stdout.strip()))

    def delete(self):
        subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", _account()], capture_output=True)


class DpapiStore:
    """Windows DPAPI (CurrentUser scope). The protected blob is stored in master.dpapi."""
    name = "dpapi"

    def __init__(self, crypt32=None, kernel32=None):
        self._crypt32 = crypt32
        self._kernel32 = kernel32

    def _api(self):
        import ctypes
        from ctypes import wintypes

        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
        c32 = self._crypt32 or ctypes.windll.crypt32
        k32 = self._kernel32 or ctypes.windll.kernel32
        return ctypes, BLOB, c32, k32

    def _call(self, fn_name, data):
        ctypes, BLOB, c32, k32 = self._api()
        buf = ctypes.create_string_buffer(data, len(data))
        bin_ = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        bout = BLOB()
        entropy_raw = b"logicpacks-vault"
        ebuf = ctypes.create_string_buffer(entropy_raw, len(entropy_raw))
        ent = BLOB(len(entropy_raw), ctypes.cast(ebuf, ctypes.POINTER(ctypes.c_char)))
        fn = getattr(c32, fn_name)
        CRYPTPROTECT_UI_FORBIDDEN = 0x1
        if fn_name == "CryptProtectData":
            ok = fn(ctypes.byref(bin_), "logicpacks", ctypes.byref(ent), None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(bout))
        else:
            ok = fn(ctypes.byref(bin_), None, ctypes.byref(ent), None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(bout))
        if not ok:
            raise LpError("DPAPI %s failed" % fn_name)
        try:
            return ctypes.string_at(bout.pbData, bout.cbData)
        finally:
            k32.LocalFree(bout.pbData)

    def _p(self):
        return util.path("master.dpapi")

    def get(self):
        try:
            with open(self._p(), "rb") as f:
                blob = f.read()
        except OSError:
            return None
        return self._call("CryptUnprotectData", blob)

    def put(self, key):
        util.write_private(self._p(), self._call("CryptProtectData", key))

    def delete(self):
        try:
            os.remove(self._p())
        except OSError:
            pass


class LibsecretStore:
    name = "libsecret"

    def get(self):
        r = subprocess.run(["secret-tool", "lookup", "service", SERVICE, "account", _account()], capture_output=True, text=True)
        return bytes.fromhex(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None

    def put(self, key):
        r = subprocess.run(["secret-tool", "store", "--label=LogicPacks vault master key", "service", SERVICE, "account", _account()],
                           input=key.hex(), capture_output=True, text=True)
        if r.returncode != 0:
            raise LpError("secret-tool store failed: %s" % r.stderr.strip())

    def delete(self):
        subprocess.run(["secret-tool", "clear", "service", SERVICE, "account", _account()], capture_output=True)


def master_store():
    forced = os.environ.get("LP_MASTER_BACKEND") or util.config().get("master_backend")
    if forced:
        return {"file": FileStore, "keychain": KeychainStore, "dpapi": DpapiStore, "libsecret": LibsecretStore}[forced]()
    if util.IS_MAC and shutil.which("security"):
        return KeychainStore()
    if util.IS_WIN:
        return DpapiStore()
    if shutil.which("secret-tool") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return LibsecretStore()
    return FileStore()


# ------------------------------------------------------------------ vault
class Vault:
    def __init__(self, store=None):
        self.store = store or master_store()
        self.file = util.path("vault.bin")
        self.meta_file = util.path("keys.json")
        self._master = None

    def master(self):
        if self._master is None:
            k = self.store.get()
            if k is None:
                if os.path.exists(self.file):
                    raise LpError("vault exists but its master key is missing from the %s store" % self.store.name)
                k = secrets.token_bytes(32)
                self.store.put(k)
                if self.store.name == "file" and not os.environ.get("LP_MASTER_BACKEND"):
                    sys.stderr.write("lp: warning: no OS secret store found; master key kept in a 0600 file (%s)\n"
                                     % util.path("master.key"))
                cfg = util.config()
                cfg["master_backend"] = self.store.name
                util.save_config(cfg)
            self._master = k
        return self._master

    def _read(self):
        if not os.path.exists(self.file):
            return {}
        with open(self.file, "rb") as f:
            return json.loads(decrypt(self.master(), f.read()).decode("utf-8"))

    def _write(self, data):
        util.write_private(self.file, encrypt(self.master(), json.dumps(data).encode("utf-8")))

    def meta(self):
        return util.load_json(self.meta_file, {}) or {}

    def save_meta(self, m):
        util.save_json(self.meta_file, m)

    def put(self, name, value, meta):
        data = self._read()
        data[name] = value
        self._write(data)
        m = self.meta()
        m[name] = meta
        self.save_meta(m)

    def get(self, name):
        return self._read().get(name)

    def all_values(self):
        return self._read()

    def delete(self, name):
        data = self._read()
        existed = data.pop(name, None) is not None
        self._write(data)
        m = self.meta()
        existed = m.pop(name, None) is not None or existed
        self.save_meta(m)
        return existed
