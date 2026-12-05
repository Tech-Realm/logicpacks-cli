"""Ed25519 (RFC 8032) through the `cryptography` library (lp/crypto.py). Same API and the same signatures as before:
Ed25519 is deterministic, so keys, signatures, tickets and certificates made by older lp versions verify unchanged."""
from . import crypto


def generate():
    """Return (secret32, public32). The secret is the 32-byte RFC 8032 seed."""
    return crypto.ed25519_generate()


def public_key(secret):
    return crypto.ed25519_public(secret)


def sign(secret, msg):
    return crypto.ed25519_sign(secret, msg)


def verify(public, msg, signature):
    return crypto.ed25519_verify(public, msg, signature)
