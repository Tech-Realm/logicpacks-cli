"""End-to-end encryption for converted-repo packs: LogicPacks servers hold only ciphertext and never a key that opens it.

Format LPE2 (same in the converter page, with WebCrypto; primitives from the `cryptography` library, lp/crypto.py):
    "LPE2" | nonce(12) | AES-256-GCM ciphertext | tag(16)
    aes key = HKDF-SHA256(key, info "lpe2 aes-256-gcm"), AAD = "LPE2"

A pack's private items are encrypted with a random 32-byte content key (CK) that only the owner holds (browser storage,
the handover link's #fragment). CK reaches a recipient only wrapped:
    to a LogicPacks handle: X25519 between a fresh ephemeral key E and the handle's ed25519 identity key in Montgomery
        form U:  wrapped = E(32) | LPE2(HKDF-SHA256(shared, salt E|U, info "lp-wrap-v2"), CK)
    to a pack code (no account): LPE2(SHA256("lp-code-key-v1:" | code), CK); the server only ever sees
        SHA256("lp-code-id-v1:" | code), never the code (80 random bits).

Read-only legacy (lp <= 1.0.21 and the converter page before it; third-party handover clients may still send it):
    LPE1 = "LPE1" | nonce(16) | HMAC-SHA256 tag(32) | ct, a SHA-256 counter keystream with encrypt-then-MAC, and
    lp-wrap-v1 = E | LPE1(SHA256("lp-wrap-v1" | shared | E | U), CK). Both still decrypt; nothing new is written in them.
"""
import hashlib
import hmac
import secrets

from . import crypto

MAGIC = b"LPE2"
LEGACY_MAGIC = b"LPE1"
_INFO = b"lpe2 aes-256-gcm"


def encrypt(key, data):
    return MAGIC + crypto.aead_seal(crypto.hkdf(key, _INFO), data, MAGIC)


def decrypt(key, blob):
    blob = bytes(blob)
    if blob[:4] == MAGIC:
        return crypto.aead_open(crypto.hkdf(key, _INFO), blob[4:], MAGIC)
    if blob[:4] == LEGACY_MAGIC and len(blob) >= 52:
        return _decrypt_lpe1(key, blob)
    raise ValueError("not LPE2/LPE1 ciphertext")


def _decrypt_lpe1(key, blob):
    nonce, tag, ct = blob[4:20], blob[20:52], blob[52:]
    ek, mk = hmac.new(key, b"lpe1-enc", hashlib.sha256).digest(), hmac.new(key, b"lpe1-mac", hashlib.sha256).digest()
    if not hmac.compare_digest(tag, hmac.new(mk, LEGACY_MAGIC + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("wrong key or tampered ciphertext")
    ks = bytearray()
    i = 0
    while len(ks) < len(ct):
        ks += hashlib.sha256(ek + nonce + i.to_bytes(8, "big")).digest()
        i += 1
    return bytes(a ^ b for a, b in zip(ct, ks))


def is_ciphertext(blob):
    if not isinstance(blob, (bytes, bytearray)):
        return False
    return (blob[:4] == MAGIC and len(blob) >= 4 + crypto.NONCE + 16) or (blob[:4] == LEGACY_MAGIC and len(blob) >= 52)


# ---- wrapping a content key to a handle (X25519) or a pack code
def x_pub_from_ed(ed_pub):
    return crypto.x25519_pub_from_ed(ed_pub)


def x_priv_from_ed(ed_seed):
    return crypto.x25519_priv_from_ed(ed_seed)


def _wrap_key_v2(s, E, U):
    return crypto.hkdf(s, b"lp-wrap-v2", salt=E + U)


def wrap_to(ed_pub, ck):
    U = x_pub_from_ed(ed_pub)
    e, E = crypto.x25519_keypair()
    return E + encrypt(_wrap_key_v2(crypto.x25519(e, U), E, U), ck)


def unwrap_mine(ed_seed, ed_pub, wrapped):
    wrapped = bytes(wrapped)
    E = wrapped[:32]
    U = x_pub_from_ed(ed_pub)
    s = crypto.x25519(x_priv_from_ed(ed_seed), E)
    if wrapped[32:36] == LEGACY_MAGIC:
        return decrypt(hashlib.sha256(b"lp-wrap-v1" + s + E + U).digest(), wrapped[32:])
    return decrypt(_wrap_key_v2(s, E, U), wrapped[32:])


def code_id(code):
    return hashlib.sha256(b"lp-code-id-v1:" + code.strip().upper().encode()).hexdigest()


def code_key(code):
    return hashlib.sha256(b"lp-code-key-v1:" + code.strip().upper().encode()).digest()


def new_code():
    alpha = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "LP-" + "-".join("".join(alpha[b % 32] for b in secrets.token_bytes(4)) for _ in range(4))   # 80 bits
