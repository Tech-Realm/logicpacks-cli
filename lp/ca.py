"""Local CA for keyd's TLS interception (pure Python: RSA-2048 + X.509 DER, stdlib only).

The CA is generated on first use under ~/.logicpacks/ca/ and is never added to the OS trust store: `lp run` points only the
child process at bundle.pem (system roots + this CA) through SSL_CERT_FILE / REQUESTS_CA_BUNDLE / NODE_EXTRA_CA_CERTS etc.
"""
import base64
import datetime
import hashlib
import ipaddress
import os
import secrets
import ssl
import threading

from . import util

_lock = threading.Lock()


# ------------------------------------------------------------------ RSA
def _is_probable_prime(n, k=40):
    if n < 2:
        return False
    for sp in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % sp == 0:
            return n == sp
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(k):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits):
    while True:
        c = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _is_probable_prime(c):
            return c


def rsa_generate(bits=2048):
    e = 65537
    while True:
        p, q = _prime(bits // 2), _prime(bits // 2)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        try:
            dd = pow(e, -1, phi)
        except ValueError:
            continue
        n = p * q
        if n.bit_length() == bits:
            return {"n": n, "e": e, "d": dd, "p": p, "q": q}


def _rsa_sign_sha256(key, msg):
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(msg).digest()
    k = (key["n"].bit_length() + 7) // 8
    em = b"\x00\x01" + b"\xff" * (k - len(digest_info) - 3) + b"\x00" + digest_info
    return pow(int.from_bytes(em, "big"), key["d"], key["n"]).to_bytes(k, "big")


# ------------------------------------------------------------------ DER
def _len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, body):
    return bytes([tag]) + _len(len(body)) + body


def _int(n):
    b = n.to_bytes(max(1, (n.bit_length() + 8) // 8), "big", signed=False)
    if b[0] & 0x80:
        b = b"\x00" + b
    while len(b) > 1 and b[0] == 0 and not b[1] & 0x80:
        b = b[1:]
    return _tlv(0x02, b)


def _seq(*xs):
    return _tlv(0x30, b"".join(xs))


def _set(*xs):
    return _tlv(0x31, b"".join(xs))


def _oid(s):
    parts = [int(x) for x in s.split(".")]
    out = bytes([parts[0] * 40 + parts[1]])
    for v in parts[2:]:
        enc = [v & 0x7F]
        v >>= 7
        while v:
            enc.append(0x80 | (v & 0x7F))
            v >>= 7
        out += bytes(reversed(enc))
    return _tlv(0x06, out)


def _bitstr(b):
    return _tlv(0x03, b"\x00" + b)


def _octet(b):
    return _tlv(0x04, b)


def _utf8(s):
    return _tlv(0x0C, s.encode())


def _time(dt):
    if dt.year < 2050:
        return _tlv(0x17, dt.strftime("%y%m%d%H%M%SZ").encode())
    return _tlv(0x18, dt.strftime("%Y%m%d%H%M%SZ").encode())


def _explicit(n, body):
    return _tlv(0xA0 + n, body)


SHA256_RSA = _seq(_oid("1.2.840.113549.1.1.11"), b"\x05\x00")


def _name(cn, org="LogicPacks keyd (local)"):
    return _seq(_set(_seq(_oid("2.5.4.10"), _utf8(org))), _set(_seq(_oid("2.5.4.3"), _utf8(cn))))


def _spki(key):
    return _seq(_seq(_oid("1.2.840.113549.1.1.1"), b"\x05\x00"), _bitstr(_seq(_int(key["n"]), _int(key["e"]))))


def _key_id(key):
    return hashlib.sha1(_seq(_int(key["n"]), _int(key["e"]))).digest()


def _ext(oid, critical, value):
    return _seq(_oid(oid), (b"\x01\x01\xff" if critical else b""), _octet(value))


def make_cert(subject_cn, key, issuer_cn, issuer_key, is_ca, sans=(), days=825):
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    nb = now - datetime.timedelta(days=1)
    na = now + datetime.timedelta(days=days)
    exts = []
    if is_ca:
        exts.append(_ext("2.5.29.19", True, _seq(b"\x01\x01\xff")))
        exts.append(_ext("2.5.29.15", True, _bitstr(bytes([0x06]))))  # keyCertSign | cRLSign
    else:
        exts.append(_ext("2.5.29.19", True, _seq()))
        exts.append(_ext("2.5.29.15", True, _bitstr(bytes([0xA0]))))  # digitalSignature | keyEncipherment
        exts.append(_ext("2.5.29.37", False, _seq(_oid("1.3.6.1.5.5.7.3.1"))))
        names = b""
        for s in sans:
            try:
                ip = ipaddress.ip_address(s)
                names += _tlv(0x87, ip.packed)
            except ValueError:
                names += _tlv(0x82, s.encode("idna"))
        exts.append(_ext("2.5.29.17", False, _seq(names)))
    exts.append(_ext("2.5.29.14", False, _octet(_key_id(key))))
    exts.append(_ext("2.5.29.35", False, _seq(_tlv(0x80, _key_id(issuer_key)))))
    tbs = _seq(
        _explicit(0, _int(2)),
        _int(secrets.randbits(120)),
        SHA256_RSA,
        _name(issuer_cn),
        _seq(_time(nb), _time(na)),
        _name(subject_cn),
        _spki(key),
        _explicit(3, _seq(*exts)),
    )
    return _seq(tbs, SHA256_RSA, _bitstr(_rsa_sign_sha256(issuer_key, tbs)))


def _pem(label, der):
    b = base64.encodebytes(der).decode().replace("\n", "")
    return "-----BEGIN %s-----\n%s\n-----END %s-----\n" % (label, "\n".join(b[i:i + 64] for i in range(0, len(b), 64)), label)


def key_pem(key):
    dp, dq = key["d"] % (key["p"] - 1), key["d"] % (key["q"] - 1)
    qi = pow(key["q"], -1, key["p"])
    der = _seq(_int(0), _int(key["n"]), _int(key["e"]), _int(key["d"]), _int(key["p"]), _int(key["q"]), _int(dp), _int(dq), _int(qi))
    return _pem("RSA PRIVATE KEY", der)


def _key_to_json(k):
    return {x: hex(v) for x, v in k.items()}


def _key_from_json(j):
    return {x: int(v, 16) for x, v in j.items()}


# ------------------------------------------------------------------ CA store
CA_CN = "LogicPacks keyd local CA"


def ca_dir():
    return util.path("ca", "")


def ensure_ca():
    with _lock:
        d = ca_dir()
        state = util.load_json(os.path.join(d, "ca.json"))
        if not state:
            ca_key = rsa_generate()
            leaf_key = rsa_generate()
            cert = make_cert(CA_CN, ca_key, CA_CN, ca_key, True, days=3650)
            state = {"ca_key": _key_to_json(ca_key), "leaf_key": _key_to_json(leaf_key)}
            util.save_json(os.path.join(d, "ca.json"), state)
            util.write_private(os.path.join(d, "ca.pem"), _pem("CERTIFICATE", cert))
            util.write_private(os.path.join(d, "leaf.key"), key_pem(leaf_key))
            write_bundle()
        return state


def system_roots_pem():
    paths = ssl.get_default_verify_paths()
    for p in (os.environ.get("LP_SYSTEM_CA"), paths.cafile, paths.openssl_cafile, "/etc/ssl/cert.pem",
              "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
        if p and os.path.isfile(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                return f.read()
    out = []
    if util.IS_WIN:
        for store in ("ROOT", "CA"):
            try:
                for cert, enc, trust in ssl.enum_certificates(store):
                    if enc == "x509_asn":
                        out.append(_pem("CERTIFICATE", cert))
            except Exception:
                pass
    if not out:
        ctx = ssl.create_default_context()
        for der in ctx.get_ca_certs(binary_form=True):
            out.append(_pem("CERTIFICATE", der))
    return "".join(out)


def write_bundle():
    d = ca_dir()
    with open(os.path.join(d, "ca.pem")) as f:
        ca = f.read()
    util.write_private(os.path.join(d, "bundle.pem"), ca + "\n" + system_roots_pem())
    os.chmod(os.path.join(d, "bundle.pem"), 0o644) if not util.IS_WIN else None


def bundle_path():
    ensure_ca()
    return os.path.join(ca_dir(), "bundle.pem")


def ca_pem_path():
    ensure_ca()
    return os.path.join(ca_dir(), "ca.pem")


_ctx_cache = {}


def server_context(host):
    """SSLContext presenting a leaf cert for `host` signed by the local CA (cached per host)."""
    host = host.lower()
    if host in _ctx_cache:
        return _ctx_cache[host]
    state = ensure_ca()
    d = ca_dir()
    safe = hashlib.sha256(host.encode()).hexdigest()[:16]
    cp = os.path.join(d, "leaf-%s.pem" % safe)
    if not os.path.exists(cp):
        cert = make_cert(host, _key_from_json(state["leaf_key"]), CA_CN, _key_from_json(state["ca_key"]), False, sans=[host])
        with open(os.path.join(d, "ca.pem")) as f:
            chain = _pem("CERTIFICATE", cert) + f.read()
        util.write_private(cp, chain)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cp, os.path.join(d, "leaf.key"))
    ctx.set_alpn_protocols(["http/1.1"])
    _ctx_cache[host] = ctx
    return ctx
