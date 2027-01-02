"""Local CA for keyd's TLS interception: RSA-2048 keys and X.509 certificates from the `cryptography` library.

The CA is generated on first use under ~/.logicpacks/ca/ and is never added to the OS trust store: `lp run` points only the
child process at bundle.pem (system roots + this CA) through SSL_CERT_FILE / REQUESTS_CA_BUNDLE / NODE_EXTRA_CA_CERTS etc.
A CA made by lp <= 1.0.21 (ca.json holding the RSA numbers as hex) keeps working: its keys are loaded as they are, so the
CA certificate a child process trusts does not change.
"""
import base64
import datetime
import hashlib
import ipaddress
import os
import ssl
import threading

from . import deps, util

_lock = threading.Lock()


# ------------------------------------------------------------------ keys + certificates (cryptography)
def rsa_generate(bits=2048):
    deps.ensure()
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def _name(cn, org="LogicPacks keyd (local)"):
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, org), x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_cert(subject_cn, key, issuer_cn, issuer_key, is_ca, sans=(), days=825):
    """DER certificate for `key`, signed (SHA-256, RSA PKCS#1 v1.5) by `issuer_key`."""
    deps.ensure()
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    pub, ipub = key.public_key(), issuer_key.public_key()
    b = (x509.CertificateBuilder().subject_name(_name(subject_cn)).issuer_name(_name(issuer_cn)).public_key(pub)
         .serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=days)))
    if is_ca:
        b = b.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        b = b.add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                          data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                                          encipher_only=False, decipher_only=False), critical=True)
    else:
        b = b.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        b = b.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=True,
                                          data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
                                          encipher_only=False, decipher_only=False), critical=True)
        b = b.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        names = []
        for s in sans:
            try:
                names.append(x509.IPAddress(ipaddress.ip_address(s)))
            except ValueError:
                names.append(x509.DNSName(s))
        b = b.add_extension(x509.SubjectAlternativeName(names), critical=False)
    b = b.add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
    b = b.add_extension(x509.AuthorityKeyIdentifier(x509.SubjectKeyIdentifier.from_public_key(ipub).digest, None, None),
                        critical=False)
    return b.sign(issuer_key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)


def _pem(label, der):
    b = base64.encodebytes(der).decode().replace("\n", "")
    return "-----BEGIN %s-----\n%s\n-----END %s-----\n" % (label, "\n".join(b[i:i + 64] for i in range(0, len(b), 64)), label)


def key_pem(key):
    from cryptography.hazmat.primitives import serialization
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption()).decode()


def _key_to_json(k):
    return key_pem(k)


def _key_from_json(j):
    """A key from ca.json: a PEM string (lp >= 1.0.22) or the RSA numbers as hex (lp <= 1.0.21)."""
    deps.ensure()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    if isinstance(j, str):
        return serialization.load_pem_private_key(j.encode(), password=None)
    n, e, d, p, q = (int(j[x], 16) for x in ("n", "e", "d", "p", "q"))
    return rsa.RSAPrivateNumbers(p, q, d, rsa.rsa_crt_dmp1(d, p), rsa.rsa_crt_dmq1(d, q), rsa.rsa_crt_iqmp(p, q),
                                 rsa.RSAPublicNumbers(e, n)).private_key()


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
    # lpc-posix-ok: probed with os.path.isfile; Windows falls through to the certificate store below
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
    with open(os.path.join(d, "ca.pem"), encoding="utf-8") as f:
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
        with open(os.path.join(d, "ca.pem"), encoding="utf-8") as f:
            chain = _pem("CERTIFICATE", cert) + f.read()
        util.write_private(cp, chain)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cp, os.path.join(d, "leaf.key"))
    ctx.set_alpn_protocols(["http/1.1"])
    _ctx_cache[host] = ctx
    return ctx
