"""MCP tools for the no-account recipient path: open a repo locally, Super Skills, mock state, share your own repo.

(Named *_super_skill(s): `list_skills` / `propose_skill` are the user's personal skills from their ledger.)"""
import json
import os

STR = {"type": "string"}
PATH = dict(STR, description="project folder (default: the current folder of the MCP server)")
RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}


def _s(props, req=()):
    return {"type": "object", "properties": props, "required": list(req)}


RECIPIENT_TOOLS = [
    {"name": "open_repo", "annotations": dict(ACT, title="Open a repo locally"),
     "description": "RUNS SOMEONE'S REPO ON THIS COMPUTER (no account): `logicpacks open <owner>/<repo>` clones it, uses the user's own "
                    "keys if they have them (local vault, use-only) or local STATEFUL mocks with demo data, runs setup/start, waits for "
                    "health and returns the URL and the project's Super Skills. The first run of someone else's repo asks the person "
                    "on their screen. Tell the user what you are about to run.",
     "inputSchema": _s({"repo": dict(STR, description="owner/repo, github.com URL or logicpacks.io/<owner>/<repo> link"),
                        "dir": dict(STR, description="where to clone (default ./<repo>)"),
                        "keys": {"type": "string", "enum": ["ask", "mock", "real"], "description": "default ask (mocks when no key)"}},
                       ["repo"])},
    {"name": "list_super_skills", "annotations": dict(RO, title="List Super Skills"),
     "description": "The project's Super Skills (project skills with file:line references and demo-data steps). Read the matching one "
                    "before changing code. Read-only.", "inputSchema": _s({"path": PATH})},
    {"name": "get_super_skill", "annotations": dict(RO, title="Get Super Skill"),
     "description": "One Super Skill: SKILL.md plus refs resolved to the CURRENT line numbers (moved or changed code is flagged in "
                    "`stale`). Read-only.", "inputSchema": _s({"path": PATH, "name": STR}, ["name"])},
    {"name": "generate_super_skill", "annotations": dict(ACT, title="Generate Super Skill"),
     "description": "Writes a first Super Skill for one flow from a deterministic scan of the code (routes, components, functions, "
                    "demo data) and returns a brief for YOU to improve it (no LogicPacks model calls). Then edit SKILL.md/refs.yaml "
                    "and call it again with validate_only=true until it validates.",
     "inputSchema": _s({"path": PATH, "name": dict(STR, description="kebab-case, e.g. change-order-status"),
                        "flow": dict(STR, description="e.g. orders (see the scan's candidates)"),
                        "validate_only": {"type": "boolean"}}, ["name"])},
    {"name": "mock_state", "annotations": dict(RO, title="Mock state"),
     "description": "What the project's local stateful mocks hold (Stripe objects, OpenAI stored items, emails), counts or full. "
                    "Read-only.", "inputSchema": _s({"path": PATH, "full": {"type": "boolean"}})},
    {"name": "share_my_repo", "annotations": dict(ACT, title="Share my repo"),
     "description": "Shares the USER'S OWN repo the way they just received one (no account): a logicpacks.io/<owner>/<repo> link + "
                    "the one prompt. Call without confirm first: it returns what it will do; ask the user, then call again with "
                    "confirm=true.", "inputSchema": _s({"path": PATH, "confirm": {"type": "boolean"}})},
]


def _path(a):
    return os.path.abspath(os.path.expanduser(a.get("path") or "."))


def open_repo(a, _json):
    args = ["open", a["repo"], "--keys", a.get("keys") or "ask"]
    if a.get("dir"):
        args += ["--dir", a["dir"]]
    d = _json(args, env_extra={"LP_NO_INPUT": "1"})
    d["next_step"] = ("Read the Super Skills listed here before you change code (get_super_skill). When the user is done, offer to "
                      "share their own repo the same way: share_my_repo (no account).")
    return d


def generate(a, _json):
    p = _path(a)
    if a.get("validate_only"):
        _json(["skills", "refresh", a["name"], "--path", p])
        return _json(["skills", "validate", a["name"], "--path", p])
    return _json(["skills", "gen", a["name"], "--path", p] + (["--flow", a["flow"]] if a.get("flow") else []))


def share_my_repo(a, _json):
    from . import sharerepo, superskills
    p = _path(a)
    if not a.get("confirm"):
        root = superskills.find_root(p)
        owner, repo = sharerepo.parse_remote(sharerepo.remote_of(root))
        return {"needs_approval": True,
                "will_do": ("Create a public LogicPacks link for github.com/%s/%s (anonymous converter draft; no account) and count one "
                            "reshare" % (owner, repo)) if owner else "Explain how to share this repo (it has no GitHub remote yet)",
                "ask_user": "Share your repo %s as a LogicPacks link anyone can run locally?" % ("%s/%s" % (owner, repo) if owner else "(local)"),
                "then": "call share_my_repo again with confirm=true"}
    r = sharerepo.share_repo(p, via="mcp")
    return r


def handlers(_json):
    return {
        "open_repo": lambda a: open_repo(a, _json),
        "list_super_skills": lambda a: _json(["skills", "ls", "--path", _path(a)]),
        "get_super_skill": lambda a: _json(["skills", "show", a["name"], "--path", _path(a)]),
        "generate_super_skill": lambda a: generate(a, _json),
        "mock_state": lambda a: _json(["mock", "state", "--path", _path(a)] + (["--full"] if a.get("full") else [])),
        "share_my_repo": lambda a: share_my_repo(a, _json),
    }
