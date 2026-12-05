"""End-to-end encryption for converted-repo packs: LogicPacks servers hold only ciphertext and never a key that opens it.

Format LPE1 (same in the converter page's JavaScript):
    "LPE1" | nonce(16) | tag(32) | ciphertext
    ek = HMAC-SHA256(key, "lpe1-enc"), mk = HMAC-SHA256(key, "lpe1-mac")
    keystream block i = SHA256(ek | nonce | i as 8-byte big endian);  tag = HMAC-SHA256(mk, "LPE1" | nonce | ciphertext)

A pack's private items are encrypted with a random 32-byte content key (CK) that only the owner holds (browser storage,
the handover link's #fragment). CK reaches a recipient only wrapped:
    to a LogicPacks handle: X25519 with the handle's ed25519 identity key (converted to Montgomery form)
        wrapped = E(32) | LPE1(SHA256("lp-wrap-v1" | shared | E | U), CK)
    to a pack code (no account): LPE1(SHA256("lp-code-key-v1:" | code), CK); the server only ever sees
        SHA256("lp-code-id-v1:" | code), never the code.
"""
import hashlib
import hmac
import os

MAGIC = b"LPE1"
P = 2 ** 255 - 19
A24 = 121665


def _ks(ek, nonce, n):
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(ek + nonce + i.to_bytes(8, "big")).digest()
        i += 1
    return bytes(out[:n])


def encrypt(key, data):
    ek, mk = hmac.new(key, b"lpe1-enc", hashlib.sha256).digest(), hmac.new(key, b"lpe1-mac", hashlib.sha256).digest()
    nonce = os.urandom(16)
    ks = _ks(ek, nonce, len(data))
    ct = (int.from_bytes(data, "big") ^ int.from_bytes(ks, "big")).to_bytes(len(data), "big") if data else b""
    return MAGIC + nonce + hmac.new(mk, MAGIC + nonce + ct, hashlib.sha256).digest() + ct


def decrypt(key, blob):
    if blob[:4] != MAGIC or len(blob) < 52:
        raise ValueError("not LPE1 ciphertext")
    nonce, tag, ct = blob[4:20], blob[20:52], blob[52:]
    ek, mk = hmac.new(key, b"lpe1-enc", hashlib.sha256).digest(), hmac.new(key, b"lpe1-mac", hashlib.sha256).digest()
    if not hmac.compare_digest(tag, hmac.new(mk, MAGIC + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("wrong key or tampered ciphertext")
    ks = _ks(ek, nonce, len(ct))
    return (int.from_bytes(ct, "big") ^ int.from_bytes(ks, "big")).to_bytes(len(ct), "big") if ct else b""


def is_ciphertext(blob):
    return isinstance(blob, (bytes, bytearray)) and blob[:4] == MAGIC and len(blob) >= 52


# ---- X25519 (RFC 7748)
def _clamp(k):
    k = bytearray(k[:32])
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    return int.from_bytes(k, "little")


def x25519(k, u):
    x1 = int.from_bytes(u, "little") & ((1 << 255) - 1)
    k = _clamp(k)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        kt = (k >> t) & 1
        swap ^= kt
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = kt
        a, b = (x2 + z2) % P, (x2 - z2) % P
        aa, bb = a * a % P, b * b % P
        e = (aa - bb) % P
        c, d = (x3 + z3) % P, (x3 - z3) % P
        da, cb = d * a % P, c * b % P
        x3, z3 = (da + cb) ** 2 % P, x1 * (da - cb) ** 2 % P
        x2, z2 = aa * bb % P, e * (aa + A24 * e) % P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, P - 2, P) % P).to_bytes(32, "little")


def x_pub_from_ed(ed_pub):
    y = int.from_bytes(ed_pub, "little") & ((1 << 255) - 1)
    return ((1 + y) * pow((1 - y) % P, P - 2, P) % P).to_bytes(32, "little")


def x_priv_from_ed(ed_seed):
    return hashlib.sha512(ed_seed).digest()[:32]


def wrap_to(ed_pub, ck):
    U = x_pub_from_ed(ed_pub)
    e = os.urandom(32)
    E = x25519(e, (9).to_bytes(32, "little"))
    s = x25519(e, U)
    return E + encrypt(hashlib.sha256(b"lp-wrap-v1" + s + E + U).digest(), ck)


def unwrap_mine(ed_seed, ed_pub, wrapped):
    E = wrapped[:32]
    U = x_pub_from_ed(ed_pub)
    s = x25519(x_priv_from_ed(ed_seed), E)
    return decrypt(hashlib.sha256(b"lp-wrap-v1" + s + E + U).digest(), wrapped[32:])


def code_id(code):
    return hashlib.sha256(b"lp-code-id-v1:" + code.strip().upper().encode()).hexdigest()


def code_key(code):
    return hashlib.sha256(b"lp-code-key-v1:" + code.strip().upper().encode()).digest()


def new_code():
    alpha = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "LP-" + "-".join("".join(alpha[b % 32] for b in os.urandom(4)) for _ in range(4))   # 80 bits
