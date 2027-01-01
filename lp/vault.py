"""Local key vault: an encrypted file whose master key lives in the OS secret store.

Cipher (format LPV2, from the `cryptography` library, see lp/crypto.py and SECURITY-CRYPTO.md):
    "LPV2" | nonce(12) | AES-256-GCM ciphertext | tag(16)      the 4th byte is the format version
    key = HKDF-SHA256(master key, info "logicpacks-vault-v2 aes-256-gcm"), AAD = "LPV2"
The master key is 32 random bytes (secrets.token_bytes) kept in the OS secret store, so no password KDF is involved.
Files written by lp <= 1.0.21 (format LPV1, a stdlib HMAC-SHA256 stream cipher + HMAC) are still read; the first unlock
re-encrypts them as LPV2 and keeps the old file as <name>.v1.bak (0600, still encrypted). Values never leave this
module except to keyd's swap path.

Master key stores: macOS `security` keychain (written through `security -i` on stdin, so never in argv),
Windows Credential Manager (CredWriteW via ctypes: the same store the `keyring` package uses, no extra dependency; DPAPI
when Credential Manager is unavailable, e.g. a service account without a profile), Linux libsecret (`secret-tool`, value on
stdin) when present, else a 0600 file with a warning. LP_MASTER_BACKEND=file|keychain|wincred|dpapi|libsecret forces one.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys

from . import crypto, util
from .util import LpError

VERSION = b"LPV2"
LEGACY_V1 = b"LPV1"
SERVICE = "logicpacks-keyd"
_INFO = b"logicpacks-vault-v2 aes-256-gcm"


# ------------------------------------------------------------------ crypto
def encrypt(master, plaintext):
    return VERSION + crypto.aead_seal(crypto.hkdf(master, _INFO), plaintext, VERSION)


def decrypt(master, blob):
    if blob[:4] == VERSION:
        try:
            return crypto.aead_open(crypto.hkdf(master, _INFO), blob[4:], VERSION)
        except ValueError:
            raise LpError("vault: integrity check failed (wrong master key or tampered file)")
    if blob[:4] == LEGACY_V1:
        return _decrypt_v1(master, blob)
    raise LpError("vault: unknown format")


def is_legacy(blob):
    return blob[:4] == LEGACY_V1


def _decrypt_v1(master, blob):
    """Read-only support for LPV1 (lp <= 1.0.21): HKDF-SHA256 (salt "logicpacks-vault") -> enc/mac keys,
    HMAC-SHA256(mac, "LPV1"|nonce|ct) checked first, then XOR with the HMAC-SHA256(enc, nonce|ctr) keystream.
    Never used to write: every write is LPV2."""
    nonce, tag, ct = blob[4:20], blob[20:52], blob[52:]
    ek = crypto.hkdf(master, b"enc", salt=b"logicpacks-vault")
    mk = crypto.hkdf(master, b"mac", salt=b"logicpacks-vault")
    if len(blob) < 52 or not hmac.compare_digest(tag, hmac.new(mk, LEGACY_V1 + nonce + ct, hashlib.sha256).digest()):
        raise LpError("vault: integrity check failed (wrong master key or tampered file)")
    ks = bytearray()
    ctr = 0
    while len(ks) < len(ct):
        ks += hmac.new(ek, nonce + ctr.to_bytes(8, "big"), hashlib.sha256).digest()
        ctr += 1
    return bytes(a ^ b for a, b in zip(ct, ks))


def open_sealed(master, path):
    """Decrypt a sealed file; an LPV1 file is upgraded in place to LPV2 (old file kept as <path>.v1.bak)."""
    with open(path, "rb") as f:
        blob = f.read()
    plain = decrypt(master, blob)
    if is_legacy(blob):
        bak = path + ".v1.bak"
        if not os.path.exists(bak):
            util.write_private(bak, blob)
        util.write_private(path, encrypt(master, plain))
    return plain


# ------------------------------------------------------------------ master key stores
def _account():
    """The OS secret store's name for this home's master key. Made from the home's path once, then kept in its config: a home that was
    moved or copied to another path kept its vault but found no master key, and was signed out (r5-deploy-lp-home-move-signs-out)."""
    try:
        n = util.config().get("master_account")
    except Exception:
        n = None
    if isinstance(n, str) and re.match(r"^master-[0-9a-f]{12}$", n):
        return n
    return "master-" + hashlib.sha256(os.path.abspath(util.home()).encode()).hexdigest()[:12]


def _keep_account(store):
    """Write the name into the config, once, for the stores that are found by it (not the 0600 file, which moves with the home)."""
    if store.name == "file":
        return
    try:
        cfg = util.config()
        if not cfg.get("master_account"):
            cfg["master_account"] = _account()
            util.save_config(cfg)
    except Exception:
        pass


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

    TIMEOUT = 20     # a keychain that wants a password (SSH session, CI, no login keychain) must fail, not hang

    def _run(self, argv, **kw):
        try:
            # subprocess.run kills `security` when it times out, so no `security -i` is left behind
            return subprocess.run(argv, capture_output=True, text=True, timeout=self.TIMEOUT, **kw)
        except subprocess.TimeoutExpired:
            raise LpError("the macOS keychain did not answer within %ds (locked, or it wants a password no one can type here). "
                          "Unlock it (security unlock-keychain), or use a file instead: LP_MASTER_BACKEND=file" % self.TIMEOUT)

    def get(self):
        r = self._run(["security", "find-generic-password", "-s", SERVICE, "-a", _account(), "-w"], stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            return None
        return bytes.fromhex(r.stdout.strip())

    def put(self, key):
        cmd = 'add-generic-password -U -s %s -a %s -l "LogicPacks vault master key" -w %s\n' % (SERVICE, _account(), key.hex())
        r = self._run(["security", "-i"], input=cmd)
        if r.returncode != 0 or self.get() != key:
            raise LpError("could not store the master key in the macOS keychain: %s" % (r.stderr.strip() or r.stdout.strip()))

    def delete(self):
        try:
            self._run(["security", "delete-generic-password", "-s", SERVICE, "-a", _account()], stdin=subprocess.DEVNULL)
        except LpError:
            pass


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


class WinCredStore:
    """Windows Credential Manager (generic credential, this user, not roaming). Shows in Control Panel > Credential Manager
    > Windows Credentials as logicpacks-keyd:<account>."""
    name = "wincred"
    CRED_TYPE_GENERIC, CRED_PERSIST_LOCAL_MACHINE, ERROR_NOT_FOUND = 1, 2, 1168

    def __init__(self, advapi32=None):
        self._adv = advapi32

    def _api(self):
        import ctypes
        from ctypes import wintypes

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]
        adv = self._adv
        if adv is None:
            adv = ctypes.WinDLL("advapi32", use_last_error=True)
            P = ctypes.POINTER(CREDENTIAL)
            adv.CredWriteW.argtypes = [P, wintypes.DWORD]
            adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(P)]
            adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
            adv.CredFree.argtypes = [ctypes.c_void_p]
            for f in (adv.CredWriteW, adv.CredReadW, adv.CredDeleteW):
                f.restype = wintypes.BOOL
        return ctypes, CREDENTIAL, adv

    def target(self):
        return "%s:%s" % (SERVICE, _account())

    def _err(self, ctypes, adv):
        e = getattr(adv, "last_error", None)
        return e if e is not None else ctypes.get_last_error()

    def get(self):
        ctypes, CREDENTIAL, adv = self._api()
        p = ctypes.POINTER(CREDENTIAL)()
        if not adv.CredReadW(self.target(), self.CRED_TYPE_GENERIC, 0, ctypes.byref(p)):
            err = self._err(ctypes, adv)
            if err in (self.ERROR_NOT_FOUND, 0):
                return None
            raise LpError("Windows Credential Manager read failed (error %d)" % err)
        try:
            c = p.contents
            raw = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
        finally:
            adv.CredFree(p)
        return bytes.fromhex(raw.decode("ascii"))

    def put(self, key):
        ctypes, CREDENTIAL, adv = self._api()
        blob = key.hex().encode("ascii")
        buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        c = CREDENTIAL()
        c.Type = self.CRED_TYPE_GENERIC
        c.TargetName = self.target()
        c.Comment = "LogicPacks vault master key"
        c.CredentialBlobSize = len(blob)
        c.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        c.Persist = self.CRED_PERSIST_LOCAL_MACHINE
        c.UserName = _account()
        if not adv.CredWriteW(ctypes.byref(c), 0):
            raise LpError("could not store the master key in Windows Credential Manager (error %d)" % self._err(ctypes, adv))
        if self.get() != key:
            raise LpError("Windows Credential Manager did not keep the master key")

    def delete(self):
        ctypes, _, adv = self._api()
        adv.CredDeleteW(self.target(), self.CRED_TYPE_GENERIC, 0)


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
        return {"file": FileStore, "keychain": KeychainStore, "wincred": WinCredStore, "dpapi": DpapiStore,
                "libsecret": LibsecretStore}[forced]()
    if util.IS_MAC and shutil.which("security"):
        return KeychainStore()
    if util.IS_WIN:
        # a vault made before Credential Manager support keeps its DPAPI master key
        return DpapiStore() if os.path.exists(os.path.join(util.home(), "master.dpapi")) else WinCredStore()
    if shutil.which("secret-tool") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return LibsecretStore()
    return FileStore()


# ------------------------------------------------------------------ vault
_MASTERS = {}   # this process only: (store, account) -> master key
_READS = {}     # this process only: vault file -> ((path, mtime_ns, size), values)


class Vault:
    def __init__(self, store=None):
        self.store = store or master_store()
        self.file = util.path("vault.bin")
        self.meta_file = util.path("keys.json")
        self._master = None

    def master(self):
        if self._master is None:
            ck = (self.store.name, _account())
            k = _MASTERS.get(ck) or self.store.get()   # one OS secret-store lookup per run (macOS: a `security` process each)
            if k is None:
                if os.path.exists(self.file):
                    raise LpError("vault exists but its master key is missing from the %s store" % self.store.name)
                k = secrets.token_bytes(32)
                try:
                    self.store.put(k)
                except LpError:
                    if self.store.name != "wincred" or os.environ.get("LP_MASTER_BACKEND"):
                        raise
                    self.store = DpapiStore()   # no usable Credential Manager (service account, locked-down host)
                    self.store.put(k)
                if self.store.name == "file" and not os.environ.get("LP_MASTER_BACKEND"):
                    sys.stderr.write("lp: warning: no OS secret store found; master key kept in a 0600 file (%s)\n"
                                     % util.path("master.key"))
                cfg = util.config()
                cfg["master_backend"] = self.store.name
                util.save_config(cfg)
            _keep_account(self.store)
            self._master = k
            _MASTERS[ck] = k
        return self._master

    def _read(self):
        try:
            st = os.stat(self.file)
        except OSError:
            return {}
        ck = (self.file, st.st_mtime_ns, st.st_size)
        hit = _READS.get(self.file)
        if hit and hit[0] == ck:   # same file as the last read in this run: no second decrypt
            return dict(hit[1])
        d = json.loads(open_sealed(self.master(), self.file).decode("utf-8"))
        _READS[self.file] = (ck, dict(d))
        return d

    def _write(self, data):
        _READS.pop(self.file, None)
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
