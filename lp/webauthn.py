"""WebAuthn (passkeys) for human-presence: just enough to verify a registration and an assertion, stdlib only.

A human review counts only when the reviewer confirmed it with a passkey: Touch ID / Face ID, Windows Hello, a phone or a
security key, with user verification. The private key never leaves the authenticator, so an agent on the same machine
cannot produce the signature without the person's finger or PIN.

Algorithms: ES256 (-7, P-256), EdDSA (-8, Ed25519), RS256 (-257). Attestation statements are not verified (we ask for
"none"): the registry trusts the FIRST passkey of an account on first use; every later passkey must be added from an
existing one. SoftAuthenticator below exists for tests (it is exactly the trust-on-first-use risk, documented).
"""
import base64
import hashlib
import json
import os
import secrets
import struct

# ------------------------------------------------------------------------------------------------ base64url
def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s):
    s = str(s or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ------------------------------------------------------------------------------------------------ CBOR (subset)
class CborError(ValueError):
    pass


def cbor_decode(data, i=0):
    """Returns (value, next index). Major types 0-5 and 7 (false/true/null); enough for attestation objects and COSE keys."""
    if i >= len(data):
        raise CborError("truncated")
    ib = data[i]
    mt, ai = ib >> 5, ib & 31
    i += 1
    if ai < 24:
        n = ai
    elif ai in (24, 25, 26, 27):
        size = 1 << (ai - 24)
        if i + size > len(data):
            raise CborError("truncated")
        n = int.from_bytes(data[i:i + size], "big")
        i += size
    else:
        raise CborError("indefinite lengths not supported")
    if mt == 0:
        return n, i
    if mt == 1:
        return -1 - n, i
    if mt in (2, 3):
        if i + n > len(data):
            raise CborError("truncated")
        v = data[i:i + n]
        return (v if mt == 2 else v.decode("utf-8")), i + n
    if mt == 4:
        out = []
        for _ in range(n):
            v, i = cbor_decode(data, i)
            out.append(v)
        return out, i
    if mt == 5:
        out = {}
        for _ in range(n):
            k, i = cbor_decode(data, i)
            v, i = cbor_decode(data, i)
            out[k] = v
        return out, i
    if mt == 7:
        return {20: False, 21: True, 22: None}.get(ai), i
    raise CborError("unsupported major type %d" % mt)


def _head(mt, n):
    if n < 24:
        return bytes([(mt << 5) | n])
    for ai, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
        if n < (1 << (8 * size)):
            return bytes([(mt << 5) | ai]) + n.to_bytes(size, "big")
    raise CborError("too big")


def cbor_encode(v):
    if isinstance(v, bool) or v is None:
        return bytes([0xf4 if v is False else 0xf5 if v is True else 0xf6])
    if isinstance(v, int):
        return _head(0, v) if v >= 0 else _head(1, -1 - v)
    if isinstance(v, bytes):
        return _head(2, len(v)) + v
    if isinstance(v, str):
        b = v.encode()
        return _head(3, len(b)) + b
    if isinstance(v, list):
        return _head(4, len(v)) + b"".join(cbor_encode(x) for x in v)
    if isinstance(v, dict):
        return _head(5, len(v)) + b"".join(cbor_encode(k) + cbor_encode(x) for k, x in v.items())
    raise CborError("cannot encode %r" % type(v))


# ------------------------------------------------------------------------------------------------ P-256 ECDSA
P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
A = P - 3
B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b
N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % P == 0:
            return None
        lam = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    return x3, (lam * (x1 - x3) - y1) % P


def _mul(k, pt):
    out = None
    while k:
        if k & 1:
            out = _add(out, pt)
        pt = _add(pt, pt)
        k >>= 1
    return out


def p256_on_curve(x, y):
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x + A * x + B)) % P == 0


def der_sig(der):
    """ECDSA DER SEQUENCE{r INTEGER, s INTEGER} -> (r, s)."""
    if len(der) < 8 or der[0] != 0x30:
        raise ValueError("bad DER signature")
    i = 2
    out = []
    for _ in range(2):
        if der[i] != 0x02:
            raise ValueError("bad DER signature")
        n = der[i + 1]
        out.append(int.from_bytes(der[i + 2:i + 2 + n], "big"))
        i += 2 + n
    return out[0], out[1]


def to_der(r, s):
    def enc(x):
        b = x.to_bytes((x.bit_length() + 8) // 8 or 1, "big")
        return b"\x02" + bytes([len(b)]) + b
    body = enc(r) + enc(s)
    return b"\x30" + bytes([len(body)]) + body


def p256_verify(x, y, msg, der):
    try:
        r, s = der_sig(der)
    except (ValueError, IndexError):
        return False
    if not (1 <= r < N and 1 <= s < N) or not p256_on_curve(x, y):
        return False
    e = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    w = pow(s, -1, N)
    pt = _add(_mul(e * w % N, G), _mul(r * w % N, (x, y)))
    return pt is not None and pt[0] % N == r


def p256_keypair():
    d = secrets.randbelow(N - 1) + 1
    return d, _mul(d, G)


def p256_sign(d, msg):
    e = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    while True:
        k = secrets.randbelow(N - 1) + 1
        r = _mul(k, G)[0] % N
        s = pow(k, -1, N) * (e + r * d) % N
        if r and s:
            return to_der(r, s)


# ------------------------------------------------------------------------------------------------ RS256
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def rs256_verify(n, e, msg, sig):
    k = (n.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    t = _SHA256_PREFIX + hashlib.sha256(msg).digest()
    return em == b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


# ------------------------------------------------------------------------------------------------ COSE keys
def cose_to_json(cose):
    """Store a COSE public key as JSON (ints/hex)."""
    alg, kty = cose.get(3), cose.get(1)
    if kty == 2 and alg == -7 and cose.get(-1) == 1:
        x, y = int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-3], "big")
        if not p256_on_curve(x, y):
            raise ValueError("P-256 point not on the curve")
        return {"alg": -7, "x": "%064x" % x, "y": "%064x" % y}
    if kty == 1 and alg == -8 and cose.get(-1) == 6:
        return {"alg": -8, "x": cose[-2].hex()}
    if kty == 3 and alg == -257:
        return {"alg": -257, "n": cose[-1].hex(), "e": int.from_bytes(cose[-2], "big")}
    raise ValueError("unsupported passkey algorithm (want ES256, EdDSA or RS256)")


def verify_sig(pub, msg, sig):
    try:
        if pub["alg"] == -7:
            return p256_verify(int(pub["x"], 16), int(pub["y"], 16), msg, sig)
        if pub["alg"] == -8:
            from . import ed25519
            return ed25519.verify(bytes.fromhex(pub["x"]), msg, sig)
        if pub["alg"] == -257:
            return rs256_verify(int(pub["n"], 16), int(pub["e"]), msg, sig)
    except Exception:
        return False
    return False


# ------------------------------------------------------------------------------------------------ ceremonies
UP, UV, AT = 0x01, 0x04, 0x40


class WebAuthnError(ValueError):
    pass


def parse_auth_data(ad):
    if len(ad) < 37:
        raise WebAuthnError("authenticatorData too short")
    out = {"rp_id_hash": ad[:32], "flags": ad[32], "sign_count": struct.unpack(">I", ad[33:37])[0]}
    if ad[32] & AT:
        if len(ad) < 55:
            raise WebAuthnError("attested credential data truncated")
        out["aaguid"] = ad[37:53].hex()
        ln = struct.unpack(">H", ad[53:55])[0]
        out["cred_id"] = ad[55:55 + ln]
        cose, _ = cbor_decode(ad, 55 + ln)
        out["cose"] = cose
    return out


def _client_data(cdj, typ, challenge, origin_ok):
    try:
        cd = json.loads(cdj.decode("utf-8"))
    except Exception:
        raise WebAuthnError("clientDataJSON is not JSON")
    if cd.get("type") != typ:
        raise WebAuthnError("clientData type %r, want %s" % (cd.get("type"), typ))
    if cd.get("challenge") != b64u(challenge):
        raise WebAuthnError("challenge mismatch (old or replayed confirmation)")
    if not origin_ok(cd.get("origin") or ""):
        raise WebAuthnError("origin %r not allowed" % cd.get("origin"))
    return cd


def _flags(ad, rp_id):
    if ad["rp_id_hash"] != hashlib.sha256(rp_id.encode()).digest():
        raise WebAuthnError("passkey is for another site (rpId hash mismatch)")
    if not ad["flags"] & UP:
        raise WebAuthnError("no user presence")
    if not ad["flags"] & UV:
        raise WebAuthnError("no user verification: the passkey must ask for Touch ID / Windows Hello / PIN")


def verify_registration(rp_id, origin_ok, challenge, client_data_json, attestation_object):
    """-> {cred_id (bytes), pub (json), aaguid, sign_count}."""
    _client_data(client_data_json, "webauthn.create", challenge, origin_ok)
    att, _ = cbor_decode(attestation_object)
    if not isinstance(att, dict) or not isinstance(att.get("authData"), bytes):
        raise WebAuthnError("bad attestationObject")
    ad = parse_auth_data(att["authData"])
    _flags(ad, rp_id)
    if "cose" not in ad:
        raise WebAuthnError("no credential in the registration")
    try:
        pub = cose_to_json(ad["cose"])
    except (ValueError, KeyError) as e:
        raise WebAuthnError(str(e))
    return {"cred_id": ad["cred_id"], "pub": pub, "aaguid": ad.get("aaguid"), "sign_count": ad["sign_count"], "fmt": att.get("fmt")}


def verify_assertion(rp_id, origin_ok, challenge, pub, stored_count, client_data_json, authenticator_data, signature):
    """-> new sign count. Raises WebAuthnError."""
    _client_data(client_data_json, "webauthn.get", challenge, origin_ok)
    ad = parse_auth_data(authenticator_data)
    _flags(ad, rp_id)
    if not verify_sig(pub, authenticator_data + hashlib.sha256(client_data_json).digest(), signature):
        raise WebAuthnError("passkey signature does not verify")
    if ad["sign_count"] and stored_count and ad["sign_count"] <= stored_count:
        raise WebAuthnError("passkey counter went backwards (cloned authenticator?)")
    return ad["sign_count"]


def review_digest(canons):
    """What a human confirms: sha256 over the sorted sha256 of every signed review record (pack, version, verdict, notes,
    evidence_hash, ...) in the batch. Any change to any decision changes the digest."""
    return hashlib.sha256("\n".join(sorted(hashlib.sha256(c).hexdigest() for c in canons)).encode()).hexdigest()


def challenge_for(nonce_hex, purpose, digest):
    return hashlib.sha256(("lp-presence|%s|%s|%s" % (purpose, nonce_hex, digest or "")).encode()).digest()


# ------------------------------------------------------------------------------------------------ test authenticator
class SoftAuthenticator:
    """A software passkey (ES256), for tests. It is what a browser automation tool's virtual authenticator does: it can
    pass the FIRST registration of an account that has no passkey yet (trust on first use), never a later one."""

    def __init__(self, rp_id, origin, uv=True):
        self.rp_id, self.origin, self.uv = rp_id, origin, uv
        self.d, (self.x, self.y) = p256_keypair()
        self.cred_id = os.urandom(16)
        self.count = 0

    def _ad(self, attested):
        self.count += 1
        flags = UP | (UV if self.uv else 0) | (AT if attested else 0)
        ad = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        if attested:
            cose = {1: 2, 3: -7, -1: 1, -2: self.x.to_bytes(32, "big"), -3: self.y.to_bytes(32, "big")}
            ad += b"\x00" * 16 + struct.pack(">H", len(self.cred_id)) + self.cred_id + cbor_encode(cose)
        return ad

    def _cd(self, typ, challenge_b64u):
        return json.dumps({"type": typ, "challenge": challenge_b64u, "origin": self.origin, "crossOrigin": False}).encode()

    def create(self, challenge_b64u):
        cdj = self._cd("webauthn.create", challenge_b64u)
        att = cbor_encode({"fmt": "none", "attStmt": {}, "authData": self._ad(True)})
        return {"id": b64u(self.cred_id), "clientDataJSON": b64u(cdj), "attestationObject": b64u(att)}

    def get(self, challenge_b64u):
        cdj = self._cd("webauthn.get", challenge_b64u)
        ad = self._ad(False)
        sig = p256_sign(self.d, ad + hashlib.sha256(cdj).digest())
        return {"id": b64u(self.cred_id), "clientDataJSON": b64u(cdj), "authenticatorData": b64u(ad), "signature": b64u(sig)}
