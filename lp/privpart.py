"""The private part of a repo pack: `.logicpacks/private/` (env files, scripts, schema dumps) that never goes in the repo.

`logicpacks push --private-part` encrypts the folder with a fresh content key (lp's vault format: HMAC-SHA256 stream +
encrypt-then-MAC) and wraps that key for every device of every person the owner granted the repo's space (X25519 from each
device's Ed25519 identity, RFC 7748 + the standard Ed25519 -> Curve25519 map). The registry stores ciphertext + wrapped keys
and answers 404 to anyone not explicitly granted; it cannot decrypt. `logicpacks up` pulls it on a granted device.
Values are never printed or logged; only file names and counts.
"""
import base64
import hashlib
import json
import os
import re
import secrets

from . import util
from .util import LpError

P = 2 ** 255 - 19
A24 = 121665
MAX_FILES = 200
MAX_BYTES = 4 * 1024 * 1024


# ------------------------------------------------------------------ X25519 (RFC 7748), stdlib only
def _clamp(k):
    k = bytearray(k[:32])
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    return int.from_bytes(bytes(k), "little")


def x25519(k, u):
    x1 = int.from_bytes(u[:32], "little") & ((1 << 255) - 1)
    k = _clamp(k)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in range(254, -1, -1):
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
        x3 = (da + cb) ** 2 % P
        z3 = x1 * (da - cb) ** 2 % P
        x2 = aa * bb % P
        z2 = e * (aa + A24 * e) % P
    if swap:
        x2, x3, z2, z3 = x3, x2, z3, z2
    return (x2 * pow(z2, P - 2, P) % P).to_bytes(32, "little")


BASE = (9).to_bytes(32, "little")


def x_secret_from_ed(seed):
    """The X25519 scalar of an Ed25519 identity (first half of SHA-512(seed), clamped by x25519)."""
    return hashlib.sha512(seed).digest()[:32]


def x_public_from_ed(pub):
    """Ed25519 public key -> X25519 public key: u = (1 + y) / (1 - y) mod p."""
    y = int.from_bytes(pub, "little") & ((1 << 255) - 1)
    if y >= P or y == 1:
        raise ValueError("bad ed25519 public key")
    u = (1 + y) * pow((1 - y) % P, P - 2, P) % P
    return u.to_bytes(32, "little")


def _b64e(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _kek(shared, eph_pub, rcpt):
    return hashlib.sha256(b"logicpacks-private-part-v1" + shared + eph_pub + rcpt).digest()


def wrap(content_key, ed_pub):
    from . import vault
    rx = x_public_from_ed(ed_pub)
    eph = secrets.token_bytes(32)
    eph_pub = x25519(eph, BASE)
    shared = x25519(eph, rx)
    return {"eph": _b64e(eph_pub), "wrapped": _b64e(vault.encrypt(_kek(shared, eph_pub, rx), content_key))}


def unwrap(entry, ed_seed):
    from . import vault
    xs = x_secret_from_ed(ed_seed)
    rx = x25519(xs, BASE)
    eph_pub = _b64d(entry["eph"])
    shared = x25519(xs, eph_pub)
    return vault.decrypt(_kek(shared, eph_pub, rx), _b64d(entry["wrapped"]))


def fingerprint(pub_b64):
    return hashlib.sha256(_b64d(pub_b64)).hexdigest()[:16]


# ------------------------------------------------------------------ files
def collect(root):
    d = os.path.join(root, ".logicpacks", "private")
    if not os.path.isdir(d):
        raise LpError("nothing to push: %s does not exist (put env files, scripts, schema dumps there; it is gitignored)" % d)
    files, total = [], 0
    for dd, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x not in (".git", "node_modules")]
        for f in sorted(fs):
            p = os.path.join(dd, f)
            rel = os.path.relpath(p, d).replace(os.sep, "/")
            with open(p, "rb") as fh:
                b = fh.read()
            total += len(b)
            files.append({"path": rel, "b64": base64.b64encode(b).decode()})
    if len(files) > MAX_FILES or total > MAX_BYTES:
        raise LpError("private part too big (%d files, %d bytes; max %d files, %d MB)" % (len(files), total, MAX_FILES, MAX_BYTES >> 20))
    return files


def space_for(handle, name):
    s = re.sub(r"[^a-z0-9-]+", "-", ("%s-%s" % (handle.replace("_", "-"), name)).lower()).strip("-")
    return s[:62].rstrip("-")


def _ensure_registry_space(reg, sid, name, summary):
    try:
        reg.get("/v1/spaces/%s" % sid, auth=True)
        return
    except LpError as e:
        if " 404 " not in str(e):
            raise
    reg.post("/v1/spaces", {"id": sid, "category": "web-development", "title": "repo pack %s" % name, "visibility": "private",
                            "description": "Private part of a repo pack (encrypted)", "packs": [{"name": name, "version": "1",
                                                                                               "summary": summary[:200]}]})


def push(root):
    """Encrypt .logicpacks/private/ and upload it for the owner + everyone granted the repo's space. Returns a summary."""
    from . import client, repo, vault
    m = repo.load_manifest(root)
    h, sk, pk = client.identity()
    if not h:
        raise LpError("the private part needs an account for the owner: logicpacks login (recipients of public parts need none)")
    files = collect(root)
    regref = m.get("registry") or {}
    sid = regref.get("space") or space_for(h, m["name"])
    pname = regref.get("pack") or m["name"]
    reg = client.Registry()
    _ensure_registry_space(reg, sid, pname, m.get("summary") or "")
    rc = reg.get("/v1/spaces/%s/packs/%s/private/recipients" % (sid, pname), auth=True)
    ckey = secrets.token_bytes(32)
    blob = vault.encrypt(ckey, json.dumps({"files": files}).encode("utf-8"))
    keys = {}
    for r in rc.get("recipients") or []:
        for pub in r.get("pubkeys") or []:
            try:
                keys["%s:%s" % (r["handle"], fingerprint(pub))] = dict(wrap(ckey, _b64d(pub)), handle=r["handle"])
            except ValueError:
                continue
    res = reg.put("/v1/spaces/%s/packs/%s/private" % (sid, pname), {"version": str(util.now()), "blob": _b64e(blob), "keys": keys})
    changed = False
    if regref.get("space") != sid or regref.get("pack") != pname or not m.get("private_part"):
        _set_manifest(root, sid, pname)
        changed = True
    return {"space": sid, "pack": pname, "files": [f["path"] for f in files], "recipients": res.get("recipients") or [],
            "manifest_updated": changed}


def _set_manifest(root, sid, pname):
    p = os.path.join(root, ".logicpacks", "pack.yaml")
    txt = open(p, encoding="utf-8").read()
    txt = re.sub(r"(?m)^private_part:.*$", "private_part: true", txt) if re.search(r"(?m)^private_part:", txt) else \
        txt.rstrip("\n") + "\nprivate_part: true\n"
    blk = "registry:\n  space: %s\n  pack: %s\n" % (sid, pname)
    if re.search(r"(?m)^registry:", txt):
        txt = re.sub(r"(?ms)^registry:.*?(?=^\S|\Z)", blk, txt)
    else:
        txt = txt.rstrip("\n") + "\n" + blk
    with open(p, "w", encoding="utf-8") as f:
        f.write(txt)


def pull(root, sid, pname):
    """Fetch + decrypt the private part into .logicpacks/private/ (only on a granted device). Raises LpError with a clear reason."""
    from . import client, vault
    if not client.have_identity():
        raise LpError("this machine is not signed in, and the private part is only for people the owner granted")
    h, sk, pk = client.identity()
    try:
        d = client.Registry(timeout=20).get("/v1/spaces/%s/packs/%s/private" % (sid, pname), auth=True)
    except LpError as e:
        if " 404 " in str(e):
            raise LpError("not shared with you (404)")
        raise
    fp = fingerprint(_b64e(pk))
    ent = (d.get("keys") or {}).get("%s:%s" % (h, fp))
    if not ent:
        raise LpError("you were granted it, but the owner has not sealed it for this device yet; ask them to run "
                      "`logicpacks push --private-part` again")
    ckey = unwrap(ent, sk)
    data = json.loads(vault.decrypt(ckey, _b64d(d["blob"])).decode("utf-8"))
    out = os.path.join(root, ".logicpacks", "private")
    os.makedirs(out, exist_ok=True)
    written = []
    for f in data.get("files") or []:
        rel = f["path"]
        if rel.startswith("/") or ".." in rel.split("/"):
            continue
        p = os.path.join(out, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        util.write_private(p, base64.b64decode(f["b64"]), mode="wb")
        written.append(rel)
    return {"files": written, "version": d.get("version")}
