"""Overlay profiles attached to a grant (used by `logicpacks contributor grant` and `lp key give --profile`).

A grant to @handle gets a signed per-key rule for that person that expires with the grant. A no-account link carries its
profile inside the owner-signed link grant (lp/identity.link_canon), which keyd evaluates at the relay, so nothing is
written here for links beyond checking that the profile exists for this key's provider (fail closed)."""
from .. import util
from ..util import LpError
from . import catalog, policy


def apply_profile(key, who, profile, ttl):
    pol = policy.get_or_new(key)
    if profile not in catalog.profiles(catalog.load(pol.get("provider"))):
        raise LpError("no overlay profile %r for %s (lp overlay profiles %s)" % (profile, key, key))
    if str(who or "").startswith("link:"):
        return {"key": key, "who": who, "profile": profile, "where": "carried in the signed link grant"}
    exp = util.now() + int(ttl) if ttl else None
    rule = policy.profile_rule(pol, profile, who, created_by="contributor", expires=exp)
    policy.add_rule(pol, rule, replace=True)
    policy.save(pol)
    return {"key": key, "who": rule["who"], "profile": profile, "rule": rule["id"], "expires": exp}
