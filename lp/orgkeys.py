"""LogicPacks org signing: an offline ROOT key certifies a rotatable online SUBKEY; the subkey signs evidence (and later
pack versions, releases, the revocation list). lp pins the root public keys below and checks the whole chain.

ROOTS holds the pinned roots. A root marked dev=True is TEMPORARY (made before the key ceremony on a maintainer's machine); output
says so wherever it is used. At the ceremony: `lp org root init` (key kept only in the vault), recertify the subkey, replace
the dev entry here, release lp, and revoke the dev root.
"""
import json
import time

from . import ed25519
from .util import LpError

ROOTS = [
    {"kid": "lp-root-dev-2026-12", "pub": "54f785f3dfaf0544289edb29058531edba94d30ea75c86400ad06637aa0cd3c1", "dev": True,
     "note": "TEMPORARY development root until the key ceremony; evidence signed under it is marked DEV"},
]


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def root(kid):
    for r in ROOTS:
        if r["kid"] == kid and r["pub"]:
            return r
    return None


def make_cert(root_kid, root_secret, sub_pub_hex, days=90, sub_kid=None, purpose=("evidence",)):
    now = int(time.time())
    cert = {"role": "subkey", "root": root_kid, "kid": sub_kid or "lp-sub-%s" % time.strftime("%Y%m%d"),
            "pub": sub_pub_hex, "not_before": now, "not_after": now + int(days) * 86400, "purpose": list(purpose)}
    cert["sig"] = ed25519.sign(root_secret, canon(cert)).hex()
    return cert


def check_cert(cert, now=None, roots=None):
    """The subkey's public key if `cert` is signed by a pinned root and valid now; raises otherwise."""
    if not isinstance(cert, dict) or cert.get("role") != "subkey":
        raise LpError("not a LogicPacks subkey certificate")
    r = None
    for x in (roots if roots is not None else ROOTS):
        if x["kid"] == cert.get("root") and x.get("pub"):
            r = x
    if not r:
        raise LpError("certificate is signed by an unknown root %r (update lp: logicpacks self-update)" % cert.get("root"))
    body = {k: v for k, v in cert.items() if k != "sig"}
    if not ed25519.verify(bytes.fromhex(r["pub"]), canon(body), bytes.fromhex(cert.get("sig") or "")):
        raise LpError("subkey certificate signature is invalid")
    t = now or time.time()
    if not (cert["not_before"] - 300 <= t <= cert["not_after"]):
        raise LpError("subkey certificate %s is expired or not yet valid" % cert.get("kid"))
    return bytes.fromhex(cert["pub"]), r


def sign_doc(sub_secret, cert, payload):
    return {"payload": payload, "cert": cert, "sig": ed25519.sign(sub_secret, canon(payload)).hex()}


def check_doc(doc, roots=None):
    """(payload, root) of a signed document, after checking signature, certificate and root; raises otherwise."""
    issued = (doc.get("payload") or {}).get("issued_at")   # valid when it was signed (later expiry does not void it)
    pub, r = check_cert(doc.get("cert"), now=issued, roots=roots)
    if not ed25519.verify(pub, canon(doc.get("payload")), bytes.fromhex(doc.get("sig") or "")):
        raise LpError("evidence signature is invalid")
    return doc["payload"], r
