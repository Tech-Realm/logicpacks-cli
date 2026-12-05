"""Thin API over the identity links (lp/identity.py) for other modules (repo contributor grants)."""
from .util import LpError


def create(kind, target, ttl, overlay_profile=None, single_use=True, expires="7d"):
    from . import identity
    if kind != "key":
        raise LpError("links.create here only makes key links; use lp link create for spaces and packs")
    return identity.create_link("key:" + target, single_use=single_use, expires=expires, key_for=int(ttl),
                                profile=None if overlay_profile in (None, "", "full", "none") else overlay_profile,
                                label="contributor")


def revoke(link_id):
    from . import identity
    return identity._reg().delete("/v1/links/" + identity._q(link_id))
