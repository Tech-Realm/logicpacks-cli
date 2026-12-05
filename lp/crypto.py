"""Every cryptographic primitive lp uses, in one place, all from the `cryptography` library (pyca, OpenSSL-backed).
No cipher, curve or signature math is implemented in lp itself. See SECURITY-CRYPTO.md for which primitive is used where.

    aead_seal / aead_open      AES-256-GCM, random 96-bit nonce (vault, sealed identity, E2E pack files)
    hkdf                       HKDF-SHA256 (RFC 5869) key derivation from a 32-byte random key
    ed25519_*                  Ed25519 (RFC 8032) signatures: identity, request signing, tickets, reviews, org certs
    x25519                     X25519 (RFC 7748) key agreement: wrapping a pack's content key to a recipient
    p256_* / rs256_verify      ECDSA P-256 / RSA PKCS#1 v1.5 signature checks for passkeys (WebAuthn)

Randomness comes from `secrets` (the OS CSPRNG); secret comparisons use hmac.compare_digest.
"""
import hashlib
import secrets

from . import deps

NONCE = 12


def _lib():
    deps.ensure()


# ------------------------------------------------------------------ AEAD + KDF
def hkdf(ikm, info, salt=None, length=32):
    _lib()
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(bytes(ikm))


def aead_seal(key, plaintext, aad):
    """AES-256-GCM: returns nonce(12) | ciphertext | tag(16)."""
    _lib()
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(NONCE)
    return nonce + AESGCM(key).encrypt(nonce, bytes(plaintext), aad)


def aead_open(key, blob, aad):
    """Inverse of aead_seal. Raises ValueError on a wrong key or any change to nonce, ciphertext, tag or aad."""
    _lib()
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(blob) < NONCE + 16:
        raise ValueError("ciphertext too short")
    try:
        return AESGCM(key).decrypt(bytes(blob[:NONCE]), bytes(blob[NONCE:]), aad)
    except InvalidTag:
        raise ValueError("wrong key or tampered ciphertext")


# ------------------------------------------------------------------ Ed25519
def _raw(pub_or_priv):
    from cryptography.hazmat.primitives import serialization
    if hasattr(pub_or_priv, "private_bytes"):
        return pub_or_priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                         serialization.NoEncryption())
    return pub_or_priv.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def ed25519_generate():
    """(seed32, public32)"""
    _lib()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    return _raw(k), _raw(k.public_key())


def ed25519_public(seed):
    _lib()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return _raw(Ed25519PrivateKey.from_private_bytes(bytes(seed[:32])).public_key())


def ed25519_sign(seed, msg):
    _lib()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return Ed25519PrivateKey.from_private_bytes(bytes(seed[:32])).sign(bytes(msg))


def ed25519_verify(pub, msg, sig):
    _lib()
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes(pub)).verify(bytes(sig), bytes(msg))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


# ------------------------------------------------------------------ X25519
P25519 = 2 ** 255 - 19


def x25519_keypair():
    """(private32, public32) for an ephemeral sender key."""
    _lib()
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    k = X25519PrivateKey.generate()
    return _raw(k), _raw(k.public_key())


def x25519_public(priv):
    _lib()
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    return _raw(X25519PrivateKey.from_private_bytes(bytes(priv[:32])).public_key())


def x25519(priv, pub):
    """Shared secret. Raises ValueError for a low-order (all-zero result) peer key."""
    _lib()
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    return X25519PrivateKey.from_private_bytes(bytes(priv[:32])).exchange(X25519PublicKey.from_public_bytes(bytes(pub)))


def x25519_priv_from_ed(seed):
    """An Ed25519 seed's X25519 private scalar (RFC 8032 5.1.5: SHA-512 of the seed, low half; X25519 clamps it)."""
    return hashlib.sha512(bytes(seed[:32])).digest()[:32]


def x25519_pub_from_ed(ed_pub):
    """The birational map from an Ed25519 public key to its X25519 (Montgomery u) public key, u = (1+y)/(1-y) mod p
    (RFC 7748 section 4.1). Public data only: no secret goes through this arithmetic."""
    y = int.from_bytes(bytes(ed_pub), "little") & ((1 << 255) - 1)
    if y >= P25519 or (1 - y) % P25519 == 0:
        raise ValueError("not an Ed25519 public key")
    return ((1 + y) * pow((1 - y) % P25519, P25519 - 2, P25519) % P25519).to_bytes(32, "little")


# ------------------------------------------------------------------ WebAuthn signature checks
def p256_public(x, y):
    """Validated P-256 public key (raises ValueError if the point is not on the curve)."""
    _lib()
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.EllipticCurvePublicNumbers(int(x), int(y), ec.SECP256R1()).public_key()


def p256_verify(x, y, msg, der_sig):
    _lib()
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        p256_public(x, y).verify(bytes(der_sig), bytes(msg), ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def p256_keypair():
    """(private key object, x, y) - for the software test authenticator."""
    _lib()
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    n = k.public_key().public_numbers()
    return k, n.x, n.y


def p256_sign(key, msg):
    _lib()
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    return key.sign(bytes(msg), ec.ECDSA(hashes.SHA256()))


def rs256_verify(n, e, msg, sig):
    _lib()
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    try:
        rsa.RSAPublicNumbers(int(e), int(n)).public_key().verify(bytes(sig), bytes(msg), padding.PKCS1v15(), hashes.SHA256())
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False
