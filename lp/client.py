"""Registry client: identity (ed25519, sealed with the vault master key) and signed requests."""
import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, ed25519, net, util
from .util import LpError


def b64e(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def signing_payload(method, path, ts, body):
    return ("%s\n%s\n%s\n%s" % (method.upper(), path, ts, hashlib.sha256(body or b"").hexdigest())).encode()


def _id_file():
    return util.path("identity.bin")


def have_identity():
    """A signing principal on this machine: a @handle, or a device principal (~id, registered by lp join; no account)."""
    c = util.config()
    return os.path.exists(_id_file()) and bool(c.get("handle") or c.get("device"))


NO_KEY_HERE = ("This is a LogicPacks workspace, so lp does not make an account key here. You are already signed in for work in it. "
               "For account changes use your account page: https://logicpacks.io/access")


def no_account_key_here():
    """Everyone with a shell in a workspace could use a signing key that is in it. A help for honest use: the server has its own rule."""
    if os.environ.get("LP_MACHINE"):
        raise LpError(NO_KEY_HERE)


def identity(create=False, device=False):
    """Return (handle, secret32, public32). device: the key is for a device without an account, which may be made in a workspace too."""
    from . import vault
    v = vault.Vault()
    f = _id_file()
    if os.path.exists(f):
        sk = vault.open_sealed(v.master(), f)   # an LPV1 file (lp <= 1.0.21) is upgraded to LPV2 here
    elif create:
        if not device:
            no_account_key_here()
        sk, _ = ed25519.generate()
        util.write_private(f, vault.encrypt(v.master(), sk))
    else:
        raise LpError("no identity yet: run lp login --handle <name>")
    return util.config().get("handle"), sk, ed25519.public_key(sk)


class Registry:
    def __init__(self, base=None, timeout=20):
        self.base = (base or util.registry_url()).rstrip("/")
        self.timeout = timeout

    def request(self, method, path, body=None, params=None, auth=False, sign_with=None, bearer=None):
        if params:
            params = {k: v for k, v in params.items() if v not in (None, "")}
            if params:
                path = path + "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else b""
        headers = {"Content-Type": "application/json", "User-Agent": "lp/%s" % __version__}
        if bearer:                    # this computer's `lp login` key, where a route takes one (the account's own keys list)
            headers["Authorization"] = "Bearer " + bearer
        elif auth or sign_with:
            if sign_with:
                handle, sk = sign_with
            else:
                handle, sk, _ = identity()
                handle = handle or util.config().get("device")
                if not handle:
                    raise LpError("not logged in: lp login --handle <name>")
            ts = str(int(time.time()))
            headers.update({"X-LP-User": handle or "", "X-LP-Time": ts,
                            "X-LP-Sig": b64e(ed25519.sign(sk, signing_payload(method, path, ts, data)))})
        req = urllib.request.Request(self.base + path, data=data if method not in ("GET", "HEAD") else None,   # PATCH too: the signature covers this body
                                     method=method, headers=headers)
        try:
            with net.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            kind = None
            try:
                d = json.loads(e.read().decode())
                msg, kind = d.get("error"), d.get("kind")
            except Exception:
                msg = e.reason
            # written for the person: shown as it is. signed_out: `lp login --handle` on a computer that "sign out on every device"
            # ended (registry POST /v1/users answers 409 with a code to approve in the browser), never "Signed in"
            if kind in ("launcher_only", "signed_out"):
                err = LpError(msg)
                err.kind = kind
                raise err
            raise LpError("registry %s %s: %s %s" % (method, path.split("?")[0], e.code, msg))
        except urllib.error.URLError as e:
            raise LpError("registry %s unreachable: %s" % (self.base, e.reason))

    def get(self, path, params=None, auth=False):
        return self.request("GET", path, params=params, auth=auth)

    def post(self, path, body, auth=True):
        return self.request("POST", path, body=body, auth=auth)

    def put(self, path, body, auth=True):
        return self.request("PUT", path, body=body, auth=auth)

    def delete(self, path, auth=True):
        return self.request("DELETE", path, auth=auth)


def registry_pub():
    """Registry ticket-signing key, pinned in config on first use (lp login)."""
    c = util.config()
    pins = c.get("registry_pub") or {}
    base = util.registry_url()
    if base not in pins:
        pins[base] = Registry().get("/v1/registry-key")["pub"]
        c["registry_pub"] = pins
        util.save_config(c)
    return b64d(pins[base])


def verify_ticket(ticket, pub):
    try:
        payload, sig = ticket.split(".", 1)
        if not ed25519.verify(pub, payload.encode(), b64d(sig)):
            return None
        return json.loads(b64d(payload).decode())
    except Exception:
        return None
