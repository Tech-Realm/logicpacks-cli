"""Identity in lp: who you are (a @handle, or a device principal with no account), handles, space roles, shareable links,
joining by link (no account needed), offboarding and owner usage. Also the MCP tools for the same, and the keyd hooks for
grants that came from a key link.

  lp whoami                          principal (@handle or ~device), registry
  lp handle check <h> | rename <new>
  lp space new|members|invite|role|remove|leave|transfer|visibility
  lp pack move <space/pack> <to-space>
  lp link create|ls|log|revoke
  lp join <code|url>                 no account: registers this machine as a device principal, silently
  lp offboard @h [--dry-run]
  lp usage [--week] [--pack p]
"""
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import uuid

from . import util
from .util import LpError

SITE = "https://logicpacks.io"
CODE_RX = re.compile(r"(LP-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4})", re.I)
ROLE_IN = {"viewer": "read", "read": "read", "editor": "write", "write": "write"}
ROLE_OUT = {"read": "viewer", "write": "editor", "owner": "owner", "use": "use"}


def _reg(timeout=20):
    from . import client
    return client.Registry(timeout=timeout)


def _q(s):
    return urllib.parse.quote(s, safe="")


def _out(a, data, text):
    if getattr(a, "json", False):
        sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")
    else:
        print(text)
    return 0


def _when(ts):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "-"


def _who(h):
    h = (h or "").strip()
    return h if h.startswith("~") else h.lstrip("@").lower()


# ------------------------------------------------------------------ principals
def device_id(pub):
    """Same rule as the registry: ~ + 10 base32 chars of sha256(public key)."""
    return "~" + base64.b32encode(hashlib.sha256(pub).digest()).decode().lower()[:10]


def principal():
    """The principal this machine signs as: the @handle, else the registered device id, else None."""
    c = util.config()
    return c.get("handle") or c.get("device")


def ensure_device(label=None):
    """No account: register this machine's lp key as a device principal (once). Returns the principal id."""
    from . import client
    c = util.config()
    if c.get("handle") and client.have_identity():
        return c["handle"]
    if c.get("device") and os.path.exists(client._id_file()):
        return c["device"]
    _, sk, pk = client.identity(create=True, device=True)
    did = device_id(pk)
    r = client.Registry().request("POST", "/v1/devices", {"pubkey": client.b64e(pk), "label": (label or "lp")[:40]},
                                  sign_with=(did, sk))
    c = util.config()
    c["device"] = r["id"]
    util.save_config(c)
    try:
        client.registry_pub()
    except Exception:
        pass
    return r.get("handle") or r["id"]


def cmd_whoami(a):
    from . import client
    c = util.config()
    me = None
    box = []
    th = None
    if client.have_identity():   # the pack registry and the LogicPacks account are read at the same time
        def reg_me():
            try:
                box.append(util.cached("regme-" + str(c.get("handle") or c.get("device")), util.ME_TTL,
                                       lambda: _reg(8).get("/v1/me", auth=True)))
            except LpError as e:
                box.append({"error": str(e)})
            except Exception as e:   # noqa: BLE001  (same shape as before for anything else)
                box.append({"error": str(e)})
        import threading
        th = threading.Thread(target=reg_me, daemon=True)
        th.start()
    from . import lplogin
    acc = lplogin.account(check=not getattr(a, "offline", False))
    if th:
        th.join(30)
        me = box[0] if box else {"error": "registry did not answer"}
    data = {"principal": principal(), "handle": c.get("handle"), "device": c.get("device"), "registry": util.registry_url(),
            "identity": client.have_identity(), "registry_view": me, "logicpacks": acc}
    kind = "@" + c["handle"] if c.get("handle") else (c.get("device") + " (device, no account)" if c.get("device") else "-")
    if acc.get("source") == "machine":
        line = "@%s (inside LogicPacks workspace %s)" % (acc.get("handle") or "?", acc.get("machine"))
        if (acc.get("signin") or {}).get("from") == "vault LPD_TOKEN":
            line += "\n  lp deploy and lp gpu use a sign-in that was made in this workspace, not the workspace's own"
    elif acc.get("source"):
        line = "@%s (%s%s)" % (acc.get("handle") or acc.get("deploy_handle") or "?", acc["source"],
                               ", key \"%s\": %s" % (acc["key"], ", ".join(acc.get("services") or [])) if acc.get("key") else "")
    elif os.environ.get("LP_SANDBOXED"):
        # a sandboxed terminal has no network of its own: "lp login" and "lp join" can't work there (r3-share-lp-sandboxed-signin-hints)
        line = "not signed in: this is a sandboxed terminal; it uses what the workspace owner allows through the workspace"
    elif c.get("handle"):
        # `lp login --handle` signs packs only: it read as "not signed in" with no word about it (r3-keys-cli-signin-credits-messages)
        line = "not signed in for apps, GPUs and AI (run: lp login); packs are signed as @%s (below)" % c["handle"]
    else:
        line = "not signed in (run: lp login)"
    if acc.get("tier"):
        line += "\n  plan %s, %s compute credits, apps: %s" % (acc["tier"], acc.get("credits"), ", ".join(acc.get("apps") or []) or "-")
    if acc.get("check"):
        line += "\n  (could not check: %s)" % acc["check"]
    sandboxed = bool(os.environ.get("LP_SANDBOXED"))
    txt = "logicpacks: %s\npack registry: %s\nregistry: %s\nsigning key: %s" % (line, kind, util.registry_url(),
                                                        "yes" if client.have_identity() else "no" if sandboxed else "no (lp login --handle <name>, or lp join <link>)")
    if me and me.get("renamed_from"):
        txt += "\nrenamed from: @%s" % me["renamed_from"]
    _out(a, data, txt)
    return 1 if acc.get("invalid") else 0       # a key that is not valid is an error for scripts too


def cmd_device(a):
    if a.action == "approve":
        from . import keycmds
        if not a.code:
            raise LpError("lp device approve <code>")
        return keycmds.device_approve(a)
    c = util.config()
    did = a.code or c.get("device")
    if not did:
        raise LpError("this machine has no device principal")
    r = _reg().delete("/v1/devices/" + _q(did))
    if did == c.get("device"):
        c.pop("device", None)
        util.save_config(c)
    print("Device %s deleted on the registry (what it joined is gone)." % r["deleted"])
    return 0


# ------------------------------------------------------------------ handles
def cmd_handle(a):
    if a.action == "check":
        r = _reg().get("/v1/handles/check", params={"handle": a.name.lstrip("@")})
        return _out(a, r, "@%s: %s" % (r["handle"], "available" if r["available"] else r.get("reason") or "not available"))
    if a.action == "rename":
        from . import client
        c = util.config()
        old = c.get("handle")
        if not old:
            raise LpError("sign in first: lp login --handle <name>")
        new = a.name.lstrip("@")
        r = _reg().post("/v1/users/%s/rename" % _q(old), {"new": new, "force": bool(a.force)})
        c = util.config()
        c["handle"] = r["handle"]
        util.save_config(c)
        ok, bad = verify_given_grants()
        try:
            from . import keycmds
            keycmds._reload_keyd()
        except Exception:
            pass
        txt = ("Renamed @%s -> @%s. Profile: %s. @%s redirects for 90 days and nobody else can take it until %s.\n"
               "Grants you gave: %d verified with your key%s." % (old, r["handle"], r["profile"], old, _when(r["alias_until"]), ok,
                                                                 (", %d need re-sharing" % bad) if bad else ""))
        if r.get("revoked_received_grants"):
            txt += "\nKey grants you held were revoked (their owners must share again): %d" % len(r["revoked_received_grants"])
        return _out(a, dict(r, grants_verified=ok, grants_bad=bad), txt)
    raise LpError("lp handle check <h> | rename <new>")


def verify_given_grants():
    """After a rename: every grant I gave still verifies with my key (signatures cover invite/link ids, key, grantee and ttl,
    never the owner handle, so they survive a rename). Returns (ok, bad)."""
    from . import client, ed25519, simple
    try:
        given = _reg(10).get("/v1/grants", auth=True).get("given", [])
        _, _, pk = client.identity()
    except Exception:
        return 0, 0
    ok = bad = 0
    for g in given:
        if g.get("revoked"):
            continue
        try:
            if g.get("link") and g.get("link_sig"):
                good = ed25519.verify(pk, link_canon(g["link"], g["key"], g["link_ttl"], g.get("overlay_profile")), client.b64d(g["link_sig"]))
            elif g.get("invite") and g.get("owner_sig"):
                good = ed25519.verify(pk, simple.invite_canon(g["invite"], g["key"], g["grantee"], g["invite_ttl"]), client.b64d(g["owner_sig"]))
            else:
                continue
        except Exception:
            good = False
        ok += bool(good)
        bad += not good
    return ok, bad


# ------------------------------------------------------------------ spaces
def cmd_space_new(a):
    vis = "unlisted" if a.unlisted else ("public-approved" if a.public else "private")
    r = _reg().post("/v1/spaces", {"id": a.id, "title": a.title or a.id, "category": a.category, "visibility": vis,
                                   "description": a.description or "", "packs": []})
    try:   # the local space folder carries the same visibility, so a later lp push does not send an older value
        from . import simple
        simple._ensure_space(r["id"], util.config().get("handle"), vis, a.category)
    except Exception:
        pass
    return _out(a, r, "Space %s created (%s)%s. Push packs with: lp push <folder> --space %s"
                % (r["id"], r["visibility"], (" - " + r["note"]) if r.get("note") else "", r["id"]))


def who_text(p):
    """@handle for an account, ~id (device, no account) as it is: never '@~id'."""
    p = str(p or "")
    return p if p.startswith("~") or p == "anonymous" else "@" + p.lstrip("@")


def cmd_space_members(a):
    r = _reg().get("/v1/spaces/%s/members" % _q(a.id), auth=True)
    lines = ["%s (owner %s)" % (a.id, who_text(r["owner"]))]
    for m in r["members"]:
        lines.append("  %s  %s" % (who_text(m["handle"]), m["role"]) if isinstance(m, dict) else "  %s" % who_text(m))
    for m in r.get("pack_members") or []:
        lines.append("  %s  %s of pack %s" % (who_text(m["handle"]), m["role"], m["pack"]))
    for i in r.get("pending_invites") or []:
        lines.append("  %s  invited (%s, %s)" % (who_text(i["recipient"]), i["kind"], ROLE_OUT.get(i["role"], i["role"])))
    return _out(a, r, "\n".join(lines))


def cmd_space_invite(a):
    role = ROLE_IN.get(a.role)
    to = _who(a.user)
    r = _reg().post("/v1/invites", {"to": to, "kind": "space", "target": a.id, "role": role})
    return _out(a, r, "Invited @%s to %s as %s. Nothing changes until they accept (invite %s)." % (to, a.id, a.role, r["id"]))


def cmd_space_role(a):
    r = _reg().post("/v1/spaces/%s/members/%s" % (_q(a.id), _q(_who(a.user))), {"role": a.role})
    return _out(a, r, "@%s is now %s of %s (effective on their next request)." % (r["member"], r["role"], a.id))


def cmd_space_remove(a):
    r = _reg().delete("/v1/spaces/%s/members/%s" % (_q(a.id), _q(_who(a.user))))
    return _out(a, r, "Removed %s from %s." % (r["removed"], a.id))


def cmd_space_leave(a):
    me = principal()
    if not me:
        raise LpError("nothing to leave: this machine has no principal")
    r = _reg().delete("/v1/spaces/%s/members/%s" % (_q(a.id), _q(me)))
    note = _drop_local_copy(a.id)
    if isinstance(r, dict):
        r["local_copy"] = note
    return _out(a, r, "You left %s.%s" % (a.id, (" " + note) if note else ""))


def _drop_local_copy(sid):
    """After leaving: delete the copy lp downloaded for a space shared with you, unless you changed files in it.
    Your own spaces (and git spaces) are never touched."""
    import shutil
    from . import simple
    d = simple._space_dir_for(sid)
    if not os.path.isdir(d) or os.path.isdir(os.path.join(d, ".git")):
        return ""
    st = simple._state(d)
    meta = st.get("_meta") or {}
    me = util.config().get("handle")
    if not meta or not meta.get("owner") or meta.get("owner") == me:
        return ""
    changed = [n for n, v in st.items() if n != "_meta" and isinstance(v, dict) and v.get("hash")
               and os.path.isdir(os.path.join(d, n)) and simple.files_hash(os.path.join(d, n)) != v["hash"]]
    if changed:                  # kept for the person, but no longer found, listed or run as a pack
        st["_meta"] = dict(meta, removed=util.now())
        simple._save_state(d, st)
        return ("Kept your local copy at %s because you changed %s; it is no longer found or run as a pack. Delete it when you are "
                "done." % (d, ", ".join(sorted(changed))))
    shutil.rmtree(d, ignore_errors=True)
    return "Removed the downloaded copy (%s)." % d


def cmd_space_transfer(a):
    r = _reg().post("/v1/spaces/%s/transfer" % _q(a.id), {"to": _who(a.user)})
    return _out(a, r, "Offered %s to @%s (invite %s). They own it once they accept; you stay on as editor." % (a.id, r.get("to") or _who(a.user), r["id"]))


def cmd_space_visibility(a):
    r = _reg().request("PATCH", "/v1/spaces/" + _q(a.id), {"visibility": a.visibility}, auth=True)
    try:   # keep a local space.yaml in step, so the next push does not send the old value
        from . import yamlish
        p = util.path("spaces", a.id, "space.yaml")
        if os.path.isfile(p) and r["visibility"] in ("private", "unlisted", "team"):
            txt = open(p, encoding="utf-8").read()
            txt2 = re.sub(r"(?m)^visibility:.*$", "visibility: %s" % r["visibility"], txt)
            if txt2 != txt:
                with open(p, "w", encoding="utf-8") as f:
                    f.write(txt2)
        _ = yamlish
    except Exception:
        pass
    return _out(a, r, "%s is now %s%s" % (a.id, r["visibility"], (" (" + r["note"] + ")") if r.get("note") else ""))


def cmd_space_web(a):
    """Open your space page signed in: the registry mints a 7-day web session for this account (same as signing in there)."""
    try:
        r = _reg().post("/v1/web/session", {}, auth=True)
    except LpError as e:
        # The key opens the page only before the account has a browser sign-in; after that the person signs in there (e2e r1).
        if getattr(e, "kind", None) == "launcher_only" and "/u/" not in str(e):
            h = util.config().get("handle")
            raise LpError("You already sign in to LogicPacks on the web, so lp doesn't open the page for you.\n"
                          "Open your space page and sign in (Google, an emailed code or a passkey): %s/u/%s" % (SITE, h or ""))
        raise
    if r.get("note"):
        # "Spaces on the web are not open for @h yet": the text said "Your space: <link>" over it (r5-signin-small-wrong-text c)
        return _out(a, r, "%s\nYour account page, signed in (the link signs this browser in; do not share it):\n  %s" % (r["note"], r["url"]))
    return _out(a, r, "Your space: %s/@%s\nOpen it signed in (the link signs this browser in; do not share it):\n  %s"
                % (SITE, r["handle"], r["url"]))


def cmd_space_pin(a):
    """Pin a pack to the top of your space page (6 at most), or unpin it. Does not change who can see the pack."""
    if a.pack is None:
        r = _reg().post("/v1/web/space", {}, auth=True)
        pins = r.get("pinned") or []
        return _out(a, pins, "\n".join("%d. %s/%s  (%s, %s)" % (i + 1, p["space"], p["pack"], p["kind"], p.get("visibility") or "public")
                                       for i, p in enumerate(pins)) or "Nothing pinned. Pin one with: lp space pin <pack>")
    r = _reg().post("/v1/web/space/pin", {"pack": a.pack, "pinned": not a.unpin}, auth=True)
    return _out(a, r, "%s %s. Pinned now: %s" % ("Unpinned" if a.unpin else "Pinned", a.pack,
                                                 ", ".join(p["pack"] for p in r["pinned"]) or "nothing"))


def cmd_pack_move(a):
    if "/" not in a.pack:
        raise LpError("give space/pack: lp pack move s1/mypack s2")
    sid, pk = a.pack.split("/", 1)
    r = _reg().post("/v1/spaces/%s/packs/%s/move" % (_q(sid), _q(pk)), {"to_space": a.to})
    return _out(a, r, "Moved %s/%s to %s. The old ref keeps resolving (%s); usage history and links moved with it."
                % (sid, pk, r["to"], r["alias"]))


# ------------------------------------------------------------------ links
def link_canon(lid, key, grant_ttl, overlay_profile):
    return json.dumps({"v": 1, "via": "link", "link": lid, "kind": "key", "key": key, "ttl": int(grant_ttl),
                       "overlay": overlay_profile or None}, sort_keys=True, separators=(",", ":")).encode()


def create_link(target, single_use=False, uses=0, expires="7d", role="viewer", key_for=None, profile=None, label=None):
    from . import client, ed25519
    ttl = util.parse_ttl(expires or "7d")
    if ttl < 60:
        raise LpError("--expires must be at least 1m (got %r); links last 1m to 366d" % expires)
    body = {"single_use": bool(single_use), "max_uses": int(uses or 0), "ttl": ttl, "label": label or ""}
    if target.startswith("key:"):
        name = target[4:]
        from . import keycmds
        meta = keycmds._vault().meta()
        if name not in meta:
            raise LpError("no key %s in your vault (lp key add %s)" % (name, name))
        keycmds.sync_key(name, meta[name])
        gttl = util.parse_ttl(key_for or "1d")
        lid = "lk_" + uuid.uuid4().hex[:16]
        _, sk, _ = client.identity()
        body.update(kind="key", target=name, id=lid, grant_ttl=gttl, overlay_profile=profile,
                    owner_sig=client.b64e(ed25519.sign(sk, link_canon(lid, name, gttl, profile))))
    else:
        kind = "space"
        t = target
        if t.startswith(("space:", "pack:", "bundle:")):
            kind, t = t.split(":", 1)
        elif "/" in t:
            kind = "pack"
        body.update(kind=kind, target=t, role=ROLE_IN.get(role or "viewer", "read"))
    return _reg().post("/v1/links", body)


def cmd_link(a):
    if a.action == "create":
        if not a.target:
            raise LpError("lp link create <space | space/pack | key:NAME> [--single-use | --uses N] [--expires 7d]")
        r = create_link(a.target, a.single_use, a.uses, a.expires, a.role, a.key_for, a.profile, a.label)
        extra = ""
        if r["kind"] == "key":
            hj = util.load_json(util.path("host.json"))
            if not hj or not hj.get("url"):
                extra = "\nKeep your key host on for them: lp host up (the key value never leaves this machine)."
        uses = "single use" if r["single_use"] else ("%d uses" % r["max_uses"] if r["max_uses"] else "unlimited uses")
        return _out(a, r, "Link %s (%s %s, %s, expires %s)\n  %s\n  Give it to them (no account needed): logicpacks join %s\n"
                          "  The code is shown once. Log: lp link log %s   Revoke: lp link revoke %s%s"
                    % (r["id"], r["kind"], r["target"], uses, _when(r["exp"]), r["url"], r["url"], r["id"], r["id"], extra))
    if a.action == "ls":
        r = _reg().get("/v1/links", auth=True)
        lines = ["%-20s %-6s %-30s %-8s %s/%s  exp %s  %s" % (x["id"], x["kind"], x["target"][:30], x["status"], x["uses"],
                                                            x["max_uses"] or "inf", _when(x["exp"]), x.get("label") or "")
                 for x in r["links"]] or ["No links. Make one: lp link create <space|space/pack|key:NAME>"]
        return _out(a, r, "\n".join(lines))
    if a.action in ("log", "revoke") and not a.target:
        raise LpError("give a link id: lp link %s <id> (ids: lp link ls)" % a.action)
    if a.action == "log":
        r = _reg().get("/v1/links/%s/log" % _q(a.target), auth=True)
        lines = ["%s  %s (%s; %s of %s uses)" % (r["link"]["id"], r["link"]["target"], r["link"]["status"], r["link"]["uses"],
                                                 r["link"]["max_uses"] or "unlimited")]
        for e in r["events"]:
            lines.append("  %s  %-9s %s%s" % (_when(e["at"]), e["action"], e["principal"] if e["principal"].startswith("~") or e["principal"] == "anonymous" else "@" + e["principal"],
                                             ("  (" + e["reason"] + ")") if e.get("reason") else ""))
        return _out(a, r, "\n".join(lines))
    if a.action == "revoke":
        r = _reg().delete("/v1/links/" + _q(a.target))
        note = re.sub(r"(?i)^\s*new (redeems|joins) get (404|not-found)[.;,]?\s*", "", str(r.get("note") or "")).strip()
        return _out(a, r, "Revoked %s: the link no longer works for anyone new.%s" % (
            r["revoked"], (" " + note[:1].upper() + note[1:]) if note else ""))
    raise LpError("lp link create | ls | log <id> | revoke <id>")


def join(code_or_url, fetch=True):
    m = CODE_RX.search(code_or_url or "")
    if not m:
        raise LpError("give a LogicPacks link (https://logicpacks.io/j/LP-XXXX-XXXX-XXXX) or its code")
    code = m.group(1).upper()
    try:
        info = _reg().get("/v1/links/resolve", params={"code": code})
    except LpError as e:
        if " 404 " in str(e):
            raise LpError("that link is not valid: wrong, expired, used up or revoked. Ask whoever sent it for a new one.")
        raise
    who = ensure_device()
    try:
        r = _reg().post("/v1/links/redeem", {"code": code})
    except LpError as e:
        if " 404 " in str(e):    # someone used a single-use link a moment before (or it was revoked since it resolved)
            raise LpError("that link is not valid: wrong, expired, used up or revoked. Ask whoever sent it for a new one.")
        raise
    out = dict(r, principal=who, title=info.get("title"))
    if r["kind"] in ("space", "pack", "bundle") and fetch:
        from . import simple
        sid = r["target"].split("/")[0]
        d, got, _ = simple.fetch_space(sid, only_pack=r["target"].split("/", 1)[1] if "/" in r["target"] else None)
        out["path"] = os.path.join(d, r["target"].split("/", 1)[1]) if "/" in r["target"] else d
        out["fetched"] = got
    elif r["kind"] == "key":
        from . import keycmds
        try:
            keycmds.refresh_remote()
        except Exception as e:  # noqa
            out["warning"] = "could not refresh received keys yet: %s" % e
    return out


def cmd_join(a):
    r = join(a.link, fetch=not a.no_fetch)
    who = r["principal"]
    acct = "" if not str(who).startswith("~") else " as device %s (no account; lp login later keeps this)" % who
    if r["kind"] == "key":
        txt = ("Joined%s: you can use @%s's %s for %s%s. Run: lp run --keys %s -- <command>. The value stays on their machine."
               % (acct, r["owner"], r["target"], "until " + _when(r.get("exp")),
                  (" with the %s profile" % r["overlay_profile"]) if r.get("overlay_profile") else "", r["target"]))
    else:
        txt = "Joined%s: %s %s from @%s (%s).%s Next: %s" % (acct, r["kind"], r["target"], r["owner"], r["role"],
                                                           (" Files: " + r["path"] + ".") if r.get("path") else "", r.get("next"))
    return _out(a, r, txt)


# ------------------------------------------------------------------ offboard + usage
def cmd_offboard(a):
    who = _who(a.user)
    r = _reg().post("/v1/offboard", {"who": who, "dry_run": bool(a.dry_run)})
    local = []
    conv = []
    if not a.dry_run:
        from . import keycmds
        for g in r["key_grants"]:
            try:
                keycmds._local_revoke(g["key"], g["who"])
                local.append(g["grant"])
            except Exception:
                pass
        try:
            keycmds._reload_keyd()
        except Exception:
            pass
        conv = converter_revoke(r["principals"])
    r = dict(r, local_revoked=local, converter=conv)
    lines = ["%s %s:" % ("Would remove" if a.dry_run else "Removed", r["who"] if r["who"].startswith("~") else "@" + r["who"])]
    for k, label in (("spaces", "space"), ("packs", "pack"), ("key_grants", "key grant"), ("links", "link"), ("invites", "invite"),
                     ("ledgers", "ledger")):
        for x in r[k]:
            lines.append("  %-10s %s" % (label, x.get("space") or x.get("pack") or ("%s (%s)" % (x.get("key"), x.get("grant")) if k == "key_grants" else None)
                                         or x.get("target") or x.get("ledger")))
    if not r["total"]:
        lines.append("  nothing of yours")
    for c in conv:
        lines.append("  converter  %s" % c)
    if a.dry_run:
        lines.append("Dry run: nothing changed. Run it without --dry-run to remove these.")
    else:
        lines.append("Done: removed %d thing(s)%s; their access ends now." % (
            r["total"], (" and revoked %d key grant(s) on this machine" % len(local)) if local else ""))
    lines.append("Not touched: anything outside LogicPacks (server logins, git hosting, cloud consoles).")
    return _out(a, r, "\n".join(lines))


def converter_revoke(principals):
    """Converted repos (logicpacks.io/<owner>/<repo>) keep their own grants on the converter: revoke there too for every draft
    this machine owns (converter.json: {"url": ..., "drafts": {draft_id: owner_token}}). Returns lines."""
    cfg = util.load_json(util.path("converter.json"), {}) or {}
    base = (os.environ.get("LP_CONVERTER_URL") or cfg.get("url") or "").rstrip("/")
    drafts = cfg.get("drafts") or {}
    if not base or not drafts:
        return []
    import urllib.request
    out = []
    for did, tok in drafts.items():
        for p in principals:
            if p.startswith("~"):
                continue
            req = urllib.request.Request("%s/v1/drafts/%s/grants/%s" % (base, _q(did), _q(p)), method="DELETE",
                                         headers={"Authorization": "Bearer " + tok, "User-Agent": "lp"})
            try:
                urllib.request.urlopen(req, timeout=15).read()
                out.append("%s: revoked @%s" % (did, p))
            except Exception as e:
                code = getattr(e, "code", None)
                if code != 404:
                    out.append("%s: could not revoke @%s (%s)" % (did, p, code or e))
    return out


def cmd_usage(a):
    since = "7" if a.week else (a.since or "7").rstrip("d")
    r = _reg().get("/v1/me/usage", params={"since": since, "pack": a.pack}, auth=True)
    lines = ["Fetches of your packs since %s (one per principal per pack per day):" % r["since"]]
    for pk, e in sorted(r["packs"].items()):
        lines.append("  %-40s %-10s %d" % (pk, e["visibility"], e["total"]))
        for who, n in sorted(e["by_principal"].items(), key=lambda x: -x[1]):
            lines.append("      %-24s %d" % (who, n))
    if not r["packs"]:
        lines.append("  none yet")
    return _out(a, r, "\n".join(lines))


# ------------------------------------------------------------------ keyd hooks (owner side)
def adopt_link_grant(st, gid, g):
    """A grant created when someone redeemed my key link: adopt it only if the link carries MY pre-signature."""
    from . import client, ed25519
    try:
        _, _, pk = client.identity()
        ok = ed25519.verify(pk, link_canon(g["link"], g["key"], g["link_ttl"], g.get("overlay_profile")), client.b64d(g["link_sig"]))
    except Exception:
        ok = False
    if not ok:
        util.log("refused unsigned link grant %s" % gid)
        return None
    if g["exp"] > g["created"] + int(g["link_ttl"]) + 120:
        return None
    rec = {"key": g["key"], "grantee": g["grantee"], "exp": g["exp"], "space": g.get("space"), "pack": g.get("pack"),
           "created": g["created"], "link": g["link"]}
    if g.get("overlay_profile"):
        rec["overlay"] = {"profile": g["overlay_profile"]}
    gp = util.path("grants.json")
    grants = util.load_json(gp, {}) or {}
    if gid in grants:
        return grants[gid]
    grants[gid] = rec
    util.save_json(gp, grants)
    st.reload(force=True)
    util.log("grant adopted %s key=%s grantee=%s (link %s, owner-signed%s)" % (gid, g["key"], g["grantee"], g["link"],
                                                                               ", profile " + g["overlay_profile"] if g.get("overlay_profile") else ""))
    return rec


BUILTIN_PROFILES = {"read-only": ("GET", "HEAD", "OPTIONS")}


def overlay_gate(g, method, u, claims=None, meta=None, headers=(), body=b"", target=None):
    """Per-grant overlay profile at the relay (a profile carried by a link or `key give --profile`). When the overlay engine
    (lp/overlay) is installed it evaluates the profile against the provider catalog; otherwise the built-in profiles apply.
    An unknown profile fails closed. Returns None (allow) or a provider-shaped error dict."""
    prof = ((g or {}).get("overlay") or {}).get("profile")
    if not prof:
        return None
    who = (claims or {}).get("grantee") or g.get("grantee")
    msg = None
    try:
        from .overlay import catalog, engine, policy as pol
    except Exception:
        engine = None
    if engine is not None:
        pid = ((meta or {}).get("provider") or "").lower() or catalog.for_host(u.hostname or "")
        cat = catalog.load(pid) if pid else None
        p = pol.new_policy((claims or {}).get("key") or g.get("key"), pid)
        try:
            p["rules"].append(pol.profile_rule(p, prof, "*", created_by="link"))
        except Exception:
            msg = "LogicPacks overlay: profile %s is not known on the owner's machine; all calls are blocked" % prof
        else:
            tgt = target or ((u.path or "/") + ("?" + u.query if u.query else ""))
            d = engine.evaluate(p, cat, "@" + str(who or "").lstrip("@"), engine.Req(method, tgt, headers, body, u.hostname), time.time())
            if d["decision"] == "allow":
                return None
            msg = "LogicPacks overlay: %s" % (d.get("message") or "blocked by profile %s" % prof)
    else:
        allowed = BUILTIN_PROFILES.get(prof)
        if allowed is None:
            msg = "LogicPacks overlay: profile %s is not known on the owner's machine; all calls are blocked" % prof
        elif str(method or "GET").upper() in allowed:
            return None
        else:
            msg = "LogicPacks overlay: %s %s is blocked for %s by profile %s" % (str(method).upper(), u.path or "/", who, prof)
    util.log("overlay deny grantee=%s profile=%s method=%s host=%s" % (who, prof, method, u.hostname))
    return {"error": {"type": "logicpacks_overlay_denied", "code": "overlay_rule", "rule": prof, "message": msg}}


# ------------------------------------------------------------------ parsers
def add_parsers(sub, space_sub, pack_sub):
    def j(x):
        x.add_argument("--json", action="store_true")
        return x

    x = j(sub.add_parser("handle", help="your @handle: check <h> (free? reserved?) | rename <new> (once per 30 days)"))
    x.add_argument("action", choices=["check", "rename"])
    x.add_argument("name")
    x.add_argument("--force", action="store_true", help="rename even while you hold key grants (they are revoked)")
    x.set_defaults(fn=cmd_handle)

    x = j(space_sub.add_parser("new", help="create a space on the registry (private by default)"))
    x.add_argument("id")
    x.add_argument("--title")
    x.add_argument("--description")
    x.add_argument("--category", default="general")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--private", action="store_true")
    g.add_argument("--unlisted", action="store_true", help="anyone with the id or a link reads it; never listed or searched")
    g.add_argument("--public", action="store_true", help="ask for public listing (reviewed first)")
    x.set_defaults(fn=cmd_space_new)
    x = j(space_sub.add_parser("members", help="people in a space and their roles"))
    x.add_argument("id")
    x.set_defaults(fn=cmd_space_members)
    x = j(space_sub.add_parser("invite", help="invite @someone (they accept with lp invites)"))
    x.add_argument("id")
    x.add_argument("user")
    x.add_argument("--role", default="viewer", choices=["viewer", "editor"])
    x.set_defaults(fn=cmd_space_invite)
    x = j(space_sub.add_parser("role", help="change a member's role: viewer | editor"))
    x.add_argument("id")
    x.add_argument("user")
    x.add_argument("role", choices=["viewer", "editor"])
    x.set_defaults(fn=cmd_space_role)
    x = j(space_sub.add_parser("remove", help="remove @someone from a space"))
    x.add_argument("id")
    x.add_argument("user")
    x.set_defaults(fn=cmd_space_remove)
    x = j(space_sub.add_parser("leave", help="leave a space shared with you"))
    x.add_argument("id")
    x.set_defaults(fn=cmd_space_leave)
    x = j(space_sub.add_parser("transfer", help="offer the space to @someone (they own it once they accept)"))
    x.add_argument("id")
    x.add_argument("user")
    x.set_defaults(fn=cmd_space_transfer)
    x = j(space_sub.add_parser("visibility", help="private | unlisted | team | request-public"))
    x.add_argument("id")
    x.add_argument("visibility", choices=["private", "unlisted", "team", "request-public"])
    x.set_defaults(fn=cmd_space_visibility)

    x = j(space_sub.add_parser("web", help="your space page on logicpacks.io, with a link that opens it signed in"))
    x.set_defaults(fn=cmd_space_web)
    x = j(space_sub.add_parser("pin", help="pin a pack to the top of your space page (6 at most); no pack = list the pins"))
    x.add_argument("pack", nargs="?", help="pack, or space/pack when the name is in more than one space")
    x.set_defaults(fn=cmd_space_pin, unpin=False)
    x = j(space_sub.add_parser("unpin", help="take a pack off the top of your space page"))
    x.add_argument("pack")
    x.set_defaults(fn=cmd_space_pin, unpin=True)

    x = j(pack_sub.add_parser("move", help="move a pack to another space (old ref, usage and links keep working)"))
    x.add_argument("pack", help="space/pack")
    x.add_argument("to", help="target space id")
    x.set_defaults(fn=cmd_pack_move)

    x = j(sub.add_parser("link", help="shareable links (no account needed to join): create | ls | log <id> | revoke <id>"))
    x.add_argument("action", choices=["create", "ls", "log", "revoke"])
    x.add_argument("target", nargs="?", help="create: space | space/pack | key:NAME ; log/revoke: link id")
    u = x.add_mutually_exclusive_group()
    u.add_argument("--single-use", action="store_true")
    u.add_argument("--uses", type=int, default=0, help="how many principals can join (0 = unlimited)")
    x.add_argument("--expires", default="7d", help="link lifetime (30m, 12h, 7d)")
    x.add_argument("--role", default="viewer", choices=["viewer", "editor"])
    x.add_argument("--key-for", help="key links: how long access lasts after joining (default 1d)")
    x.add_argument("--profile", help="key links: overlay profile, e.g. read-only")
    x.add_argument("--label")
    x.set_defaults(fn=cmd_link)

    x = j(sub.add_parser("join", help="join from a link or code; no account needed (this machine becomes a device principal)"))
    x.add_argument("link", help="https://logicpacks.io/j/LP-XXXX-XXXX-XXXX or the code")
    x.add_argument("--no-fetch", action="store_true", help="do not download the files now")
    x.set_defaults(fn=cmd_join)

    x = j(sub.add_parser("offboard", help="remove @someone from everything of yours (spaces, packs, key grants, links)"))
    x.add_argument("user", help="@handle or ~device")
    x.add_argument("--dry-run", action="store_true", help="list what would be removed")
    x.set_defaults(fn=cmd_offboard)

    x = j(sub.add_parser("usage", help="who fetched your packs (per principal), private packs included; only you see it"))
    w = x.add_mutually_exclusive_group()
    w.add_argument("--week", action="store_true")
    w.add_argument("--since", help="days, e.g. 30d")
    x.add_argument("--pack")
    x.set_defaults(fn=cmd_usage)


# ------------------------------------------------------------------ MCP (local lp mcp)
def _s(props, req=()):
    return {"type": "object", "properties": props, "required": list(req)}


_STR = {"type": "string"}
_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
MCP_TOOLS = [
    {"name": "create_link", "annotations": dict(_ACT, title="Create share link"),
     "description": "Make a shareable link (https://logicpacks.io/j/<code>) to a space, a pack (space/pack) or the use of a key "
                    "(key:NAME, the value never leaves the user's machine). The person opening it needs no account. Ask the user "
                    "first. single_use or uses=N, expires (7d), key_for (1d) and profile (read-only) for key links.",
     "inputSchema": _s({"target": _STR, "single_use": {"type": "boolean"}, "uses": {"type": "integer"}, "expires": _STR,
                        "role": {"type": "string", "enum": ["viewer", "editor"]}, "key_for": _STR, "profile": _STR, "label": _STR},
                       ["target"])},
    {"name": "list_links", "annotations": dict(_RO, title="List links"),
     "description": "The user's share links with status and use counts (never the codes). Read-only.", "inputSchema": _s({})},
    {"name": "link_log", "annotations": dict(_RO, title="Link log"),
     "description": "Who joined through a link and when (handles, or ~device ids for people without an account). Read-only.",
     "inputSchema": _s({"id": _STR}, ["id"])},
    {"name": "revoke_link", "annotations": dict(_ACT, title="Revoke link"),
     "description": "Revoke a share link: new joins get not-found (people who joined keep access until offboard).",
     "inputSchema": _s({"id": _STR}, ["id"])},
    {"name": "redeem_link", "annotations": dict(_ACT, title="Join from link"),
     "description": "Join a space, pack or key from a LogicPacks link or code (no account needed; this machine becomes a device "
                    "principal). Downloads the files. Ask the user first.", "inputSchema": _s({"link": _STR}, ["link"])},
    {"name": "create_space", "annotations": dict(_ACT, title="Create space"),
     "description": "Create a private space for the user's team or agency (shared packs, keys and members). id: lowercase "
                    "letters, digits and dashes (e.g. acme-agency). Then add people with invite_to_space. Ask the user first.",
     "inputSchema": _s({"id": _STR, "title": _STR, "description": _STR,
                        "visibility": {"type": "string", "enum": ["private", "unlisted"]}}, ["id"])},
    {"name": "leave_space", "annotations": dict(_ACT, title="Leave space"),
     "description": "Leave a space someone else shared with the user (the downloaded copy is removed unless the user changed it). "
                    "Ask the user first.", "inputSchema": _s({"space": _STR}, ["space"])},
    {"name": "space_members", "annotations": dict(_RO, title="Space members"),
     "description": "People in a space and their roles (owner sees roles and pending invites). Read-only.",
     "inputSchema": _s({"space": _STR}, ["space"])},
    {"name": "invite_to_space", "annotations": dict(_ACT, title="Invite to space"),
     "description": "Invite @handle to a space as viewer or editor; nothing changes until they accept. Ask the user first.",
     "inputSchema": _s({"space": _STR, "user": _STR, "role": {"type": "string", "enum": ["viewer", "editor"]}}, ["space", "user"])},
    {"name": "remove_member", "annotations": dict(_ACT, title="Remove member"),
     "description": "Remove @handle (or ~device) from a space. Ask the user first.", "inputSchema": _s({"space": _STR, "user": _STR}, ["space", "user"])},
    {"name": "offboard", "annotations": dict(_ACT, destructiveHint=True, title="Offboard"),
     "description": "Remove a person from everything the user owns: spaces, packs, key grants, links. dry_run=true lists first; "
                    "always show the dry run to the user and ask before the real run.",
     "inputSchema": _s({"user": _STR, "dry_run": {"type": "boolean"}}, ["user"])},
    {"name": "pack_usage", "annotations": dict(_RO, title="Pack usage"),
     "description": "Who fetched the user's packs (per handle / ~device / anon), private packs included. 'who used my packs this "
                    "week'. Read-only.", "inputSchema": _s({"since": _STR, "pack": _STR})},
    {"name": "whoami", "annotations": dict(_RO, title="Who am I"),
     "description": "The principal this machine acts as (@handle, or ~device with no account). Read-only.", "inputSchema": _s({})},
]


def mcp_handlers():
    from . import mcp as M

    def opt(a, *pairs):
        out = []
        for k, flag in pairs:
            v = a.get(k)
            if v is True:
                out.append(flag)
            elif v not in (None, "", False, 0):
                out += [flag, str(v)]
        return out
    return {
        "create_link": lambda a: M._json(["link", "create", a["target"]] + opt(a, ("single_use", "--single-use"), ("uses", "--uses"),
                                                                            ("expires", "--expires"), ("role", "--role"), ("key_for", "--key-for"),
                                                                            ("profile", "--profile"), ("label", "--label"))),
        "list_links": lambda a: M._json(["link", "ls"]),
        "link_log": lambda a: M._json(["link", "log", a["id"]]),
        "revoke_link": lambda a: M._json(["link", "revoke", a["id"]]),
        "redeem_link": lambda a: M._json(["join", a["link"]]),
        "create_space": lambda a: M._json(["space", "new", a["id"]] + opt(a, ("title", "--title"), ("description", "--description"))
                                          + (["--unlisted"] if a.get("visibility") == "unlisted" else ["--private"])),
        "leave_space": lambda a: M._json(["space", "leave", a["space"]]),
        "space_members": lambda a: M._json(["space", "members", a["space"]]),
        "invite_to_space": lambda a: M._json(["space", "invite", a["space"], a["user"], "--role", a.get("role") or "viewer"]),
        "remove_member": lambda a: M._json(["space", "remove", a["space"], a["user"]]),
        "offboard": lambda a: M._json(["offboard", a["user"]] + (["--dry-run"] if a.get("dry_run") else [])),
        "pack_usage": lambda a: M._json(["usage"] + opt(a, ("since", "--since"), ("pack", "--pack"))),
        "whoami": lambda a: M._json(["whoami"]),
    }
