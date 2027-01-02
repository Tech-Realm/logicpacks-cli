#!/usr/bin/env python3
"""A fake `gh api` for tests (LP_GH=<this file>). State in $FAKEGH_STATE (JSON); the caller is $FAKEGH_AS.

Emulates the GitHub REST endpoints lp invite/offboard/access use, with `gh api --include` output (status line, headers,
blank line, body) and gh's exit code 1 + "gh: ... (HTTP nnn)" on errors. Every call is appended to state["calls"] with the
environment's GH_TOKEN masked, so tests can prove where the token went (nowhere but here).
"""
import json
import os
import sys


def load():
    with open(os.environ["FAKEGH_STATE"]) as f:
        return json.load(f)


def save(st):
    with open(os.environ["FAKEGH_STATE"], "w") as f:
        json.dump(st, f, indent=1)


def out(code, body=None):
    reason = {200: "OK", 201: "Created", 204: "No Content", 403: "Forbidden", 404: "Not Found", 422: "Unprocessable Entity"}[code]
    sys.stdout.flush()   # bytes: a text stdout on Windows would turn each \r\n into \r\r\n (real gh writes plain CRLF)
    sys.stdout.buffer.write(("HTTP/2.0 %d %s\r\nContent-Type: application/json\r\n\r\n" % (code, reason)).encode())
    sys.stdout.buffer.flush()
    if body is not None:
        sys.stdout.write(json.dumps(body))
    if code >= 400:
        sys.stderr.write("gh: %s (HTTP %d)\n" % (reason, code))
        sys.exit(1)
    sys.exit(0)


def main(argv):
    assert argv[0] == "api", argv
    method, path, fields, body = "GET", None, {}, None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "-X":
            method = argv[i + 1]
            i += 2
        elif a == "-H":
            i += 2
        elif a == "-f":
            k, v = argv[i + 1].split("=", 1)
            fields[k] = v
            i += 2
        elif a == "--input":
            body = json.loads(sys.stdin.read() or "null")
            i += 2
        elif a == "--include":
            i += 1
        else:
            path = a
            i += 1
    st = load()
    me = os.environ.get("FAKEGH_AS", st["owner"])
    st.setdefault("calls", []).append({"as": me, "method": method, "path": path, "fields": fields, "body": body,
                                       "token_in_env": bool(os.environ.get("GH_TOKEN"))})
    save(st)
    p = path.strip("/").split("/")
    repo = "/".join(p[1:3]) if p[0] == "repos" and len(p) >= 3 else None
    r = st["repos"].get(repo) if repo else None
    if p[0] == "users" and len(p) == 2:
        return out(200, {"login": p[1]}) if p[1].lower() in st["users"] else out(404, {"message": "Not Found"})
    if p[0] == "user" and p[1:] == ["repository_invitations"] and method == "GET":
        mine = []
        for rn, rr in st["repos"].items():
            for inv in rr["invitations"]:
                if inv["invitee"]["login"].lower() == me.lower():
                    mine.append(dict(inv, repository={"full_name": rn}))
        return out(200, mine)
    if p[0] == "user" and len(p) == 3 and p[1] == "repository_invitations" and method == "PATCH":
        for rn, rr in st["repos"].items():
            for inv in list(rr["invitations"]):
                if str(inv["id"]) == p[2] and inv["invitee"]["login"].lower() == me.lower():
                    rr["invitations"].remove(inv)
                    rr["collaborators"][me.lower()] = inv["permissions"]
                    save(st)
                    return out(204)
        return out(404, {"message": "Not Found"})
    if r is None:
        return out(404, {"message": "Not Found"})
    is_owner = me == st["owner"]
    perm = r["collaborators"].get(me.lower())
    if len(p) == 3 and method == "GET":
        if r["private"] and not is_owner and not perm:
            return out(404, {"message": "Not Found"})
        order = ["pull", "triage", "push"]
        lvl = 3 if is_owner else (order.index(perm) + 1 if perm else (1 if not r["private"] else 0))
        return out(200, {"full_name": repo, "private": r["private"], "default_branch": "main",
                         "owner": {"login": repo.split("/")[0], "type": r.get("owner_type", "Organization")},
                         "permissions": {"admin": is_owner, "push": lvl >= 3, "triage": lvl >= 2, "pull": lvl >= 1}})
    if not is_owner:
        return out(403 if not r["private"] or perm else 404, {"message": "Must have admin rights to Repository."})
    if p[3:4] == ["invitations"]:
        if len(p) == 4 and method == "GET":
            return out(200, r["invitations"])
        inv = next((x for x in r["invitations"] if str(x["id"]) == p[4]), None)
        if not inv:
            return out(404, {"message": "Not Found"})
        if method == "PATCH":
            inv["permissions"] = fields.get("permissions", inv["permissions"])
            save(st)
            return out(200, inv)
        if method == "DELETE":
            r["invitations"].remove(inv)
            save(st)
            return out(204)
    if p[3:4] == ["collaborators"] and len(p) == 5:
        who = p[4].lower()
        if method == "PUT":
            if r.get("owner_type", "Organization") == "User" and "permission" in fields:
                return out(422, {"message": "Validation Failed"})
            if who in r["collaborators"]:
                r["collaborators"][who] = fields.get("permission", "push")
                save(st)
                return out(204)
            st["next_id"] = st.get("next_id", 100) + 1
            inv = {"id": st["next_id"], "invitee": {"login": p[4]}, "permissions": fields.get("permission", "push"),
                   "html_url": "https://github.com/%s/invitations" % repo}
            r["invitations"].append(inv)
            save(st)
            return out(201, inv)
        if method == "DELETE":
            if who not in r["collaborators"]:
                return out(404, {"message": "Not Found"})
            del r["collaborators"][who]
            save(st)
            return out(204)
    if p[3:4] == ["branches"] and p[-1] == "protection":
        if method == "GET":
            return out(200, r["protection"]) if r.get("protection") else out(404, {"message": "Branch not protected"})
        if method == "PUT":
            r["protection"] = body
            save(st)
            return out(200, body)
    return out(404, {"message": "no fake route %s %s" % (method, path)})


if __name__ == "__main__":
    main(sys.argv[1:])
