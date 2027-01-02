"""`lp mcp`: Pack Mode for any MCP client (Claude Code, Codex, OpenCode, Cursor, Gemini CLI, remote connectors).

Transports:
  stdio (default)             newline-delimited JSON-RPC 2.0 on stdin/stdout
  --http [--port 7490]        streamable HTTP: POST /mcp (JSON responses), bound to 127.0.0.1 unless --host is given.
                              With --token-file (or LP_MCP_TOKEN) every request needs `Authorization: Bearer <token>`.
Each tool shells out to this same lp (so keys stay in keyd and the model only ever sees placeholders and masked hints).
"""
import json
import os
import re
import subprocess
import sys
import threading
import uuid

from . import yamlish, __version__, util

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
STOP = set("a an the that this for to of and or with in on by me my i you it is be make makes making find use run some any "
           "pack packs logicpacks please can could should would which what how do does from into".split())

RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}


def _s(props, req=()):
    return {"type": "object", "properties": props, "required": list(req)}


STR = {"type": "string"}
TOOLS = [
    {"name": "search_packs", "annotations": dict(RO, title="Search packs"),
     "description": "Find LogicPacks packs (tested, reusable task recipes with code and outcome checks) for a job described in plain "
                    "words, e.g. 'shopify checkout link' or 'reconcile invoices'. Searches your local spaces, packs shared with you "
                    "and public packs. Returns pack refs (space/pack), summary, verification level (L0-L4) and the keys each needs. "
                    "Read-only. Call this first when the user asks to do something with logicpacks.io.",
     "inputSchema": _s({"query": dict(STR, description="what the pack should do, in plain words"),
                        "category": dict(STR, description="optional category slug, e.g. ecommerce, data")}, ["query"])},
    {"name": "get_pack", "annotations": dict(RO, title="Get pack"),
     "description": "Get one pack: its spec (goal, steps, edge cases, don'ts), needed key NAMES and whether each is ready, routes "
                    "(which way it will run here, free first), checks and local folder. Downloads it if it is shared or public. "
                    "Read-only (no code runs). Call before run_pack.",
     "inputSchema": _s({"pack": dict(STR, description="space/pack, e.g. demo-packs/shopify-checkout-link")}, ["pack"])},
    {"name": "run_pack", "annotations": dict(ACT, title="Run pack"),
     "description": "RUNS CODE ON THIS COMPUTER: executes a pack through `lp run` in the pack's folder. Without `command` it runs the "
                    "pack's chosen route (first ready route, free first; `route` forces one). Inputs become env LP_IN_<NAME>. "
                    "API keys are given as sealed placeholders and swapped in by the local key service only for allowed hosts; "
                    "the real values never reach you. Returns the program's output and exit code. Tell the user what you are "
                    "about to run.",
     "inputSchema": _s({"pack": STR, "inputs": {"type": "object", "additionalProperties": {"type": "string"},
                                                  "description": "e.g. {\"store\": \"demo.myshopify.com\", \"variant\": \"123\"}"},
                        "route": dict(STR, description="optional route id"),
                        "command": dict(STR, description="optional shell command to run in the pack folder instead of the route")},
                       ["pack"])},
    {"name": "check_pack", "annotations": dict(ACT, title="Check pack"),
     "description": "RUNS THE PACK'S OUTCOME CHECKS on this computer (`lp pack check`) and records the result (sets level L1/L2). "
                    "Use to verify a pack works here. Returns pass/fail per check.",
     "inputSchema": _s({"pack": STR, "route": STR, "inputs": {"type": "object", "additionalProperties": {"type": "string"}}},
                       ["pack"])},
    {"name": "push_pack", "annotations": dict(ACT, title="Push pack"),
     "description": "PUBLISHES A FOLDER as a pack (`lp push`): writes pack.yaml if missing, scans for secrets (stops on any), runs "
                    "checks, bumps the version on re-push and uploads to the user's PRIVATE space (public only if public=true, "
                    "and then only after review). Confirm with the user first.",
     "inputSchema": _s({"path": dict(STR, description="folder to push"), "public": {"type": "boolean"},
                        "space": dict(STR, description="optional space id (default: the user's private packs space)")}, ["path"])},
    {"name": "share", "annotations": dict(ACT, title="Share"),
     "description": "INVITES someone to a pack, space or key (`lp share`). Nothing is shared until they accept. Keys are shared for "
                    "use only (never the value) and need ttl. Confirm with the user first.",
     "inputSchema": _s({"thing": dict(STR, description="pack (name or space/pack), space id, or KEY_NAME"),
                        "user": dict(STR, description="@handle"), "role": {"type": "string", "enum": ["read", "write", "use"]},
                        "ttl": dict(STR, description="keys: 30m, 7d, ...")}, ["thing", "user"])},
    {"name": "list_invites", "annotations": dict(RO, title="List invites"),
     "description": "Invites waiting for the user (incoming) and ones they sent. Read-only.", "inputSchema": _s({})},
    {"name": "accept_invite", "annotations": dict(ACT, title="Accept invite"),
     "description": "ACCEPTS an invite by id (gets access; downloads shared packs). Ask the user before accepting.",
     "inputSchema": _s({"id": STR}, ["id"])},
    {"name": "reject_invite", "annotations": dict(ACT, title="Reject invite"),
     "description": "Rejects an invite by id.", "inputSchema": _s({"id": STR}, ["id"])},
    {"name": "review_pack", "annotations": dict(ACT, title="Review pack"),
     "description": "Records a SIGNED review in the user's name as an AGENT review (`lp review`): verdict approve|reject|needs-work "
                    "with notes saying what was checked and seen (30+ chars). It never counts as human verification (L3): for that "
                    "the person runs `logicpacks review` in their own terminal.",
     "inputSchema": _s({"pack": dict(STR, description="space/pack@version"),
                        "verdict": {"type": "string", "enum": ["approve", "reject", "needs-work"]},
                        "notes": STR, "evidence": STR}, ["pack", "verdict", "notes"])},
    {"name": "my_packs", "annotations": dict(RO, title="My packs"),
     "description": "The user's own packs and packs shared with them, with counts. Read-only.", "inputSchema": _s({})},
    {"name": "add_pack", "annotations": dict(ACT, title="Add pack"),
     "description": "Add a converted-repo pack the user was given (pack name like gh-owner-repo, a pack code LP-XXXX-XXXX-XXXX, or a "
                    "logicpacks.io URL). Downloads the public part plus whatever the owner granted (private files, use-only key grants) "
                    "and returns the manifest and the run line. Key values are never returned.",
     "inputSchema": _s({"pack": STR}, ["pack"])},
    {"name": "list_keys", "annotations": dict(RO, title="List keys"),
     "description": "Key NAMES the user has (own vault or shared grants), masked hints, which packs can use them and, for keys shared "
                    "with the user, the NAMES of the owner's rules that apply to them (`rules`). Never values. "
                    "Read-only.", "inputSchema": _s({})},
]
CORE_NAMES = [t["name"] for t in TOOLS]
from .ledger import LEDGER_TOOLS  # noqa: E402
from .prefs import LEARN_TOOL, ME_TOOL  # noqa: E402
from .skills import SKILL_TOOLS  # noqa: E402
from .overlaycmds import OVERLAY_TOOLS  # noqa: E402
NOTE_DELETE_TOOL = {"name": "note_delete", "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False, "title": "Delete note"},
                    "description": "DELETES one note from a ledger the user may write to (a shared ledger: for everyone in it). Confirm "
                                   "with the user first. Local ledgers keep it in their git history.",
                    "inputSchema": _s({"note": {"type": "string", "description": "note name or title (from note_search)"},
                                       "ledger": {"type": "string", "description": "main (default) | @owner/slug"}}, ["note"])}
TOOLS += LEDGER_TOOLS + [NOTE_DELETE_TOOL, ME_TOOL, LEARN_TOOL] + SKILL_TOOLS + OVERLAY_TOOLS
from .identity import MCP_TOOLS as IDENTITY_TOOLS  # noqa: E402
TOOLS += IDENTITY_TOOLS
from .mcp_recipient import RECIPIENT_TOOLS  # noqa: E402
TOOLS += [t for t in RECIPIENT_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .repo import REPO_TOOLS, REPO_HANDLERS  # noqa: E402  (repo packs: repo_pack, repo_check, repo_up)
TOOLS += REPO_TOOLS
from .invite import MCP_TOOLS as INVITE_TOOLS  # noqa: E402
TOOLS += [t for t in INVITE_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .remix import MCP_TOOLS as REMIX_TOOLS  # noqa: E402  (Edit this app: remix_app, edit_button)
TOOLS += [t for t in REMIX_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .deploy import MCP_TOOLS as DEPLOY_TOOLS  # noqa: E402
TOOLS += [t for t in DEPLOY_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .keyhostcmds import KEYHOST_TOOLS  # noqa: E402  (key hosting + spend caps)
TOOLS += [t for t in KEYHOST_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .stats import MCP_TOOLS as STATS_TOOLS  # noqa: E402  (push_stats: opt-in leaderboard push, preview first)
TOOLS += [t for t in STATS_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .gpu import MCP_TOOLS as GPU_TOOLS  # noqa: E402
TOOLS += [t for t in GPU_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .machine.hosted import MCP_TOOLS as MACHINE_TOOLS  # noqa: E402
TOOLS += [t for t in MACHINE_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .machine.t3 import MCP_TOOLS as T3_TOOLS  # noqa: E402  (workspaces, invites, AI keys on a machine)
TOOLS += [t for t in T3_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
from .actions import MCP_TOOLS as PRODUCT_TOOLS  # noqa: E402  (Studio, ask, models, billing, settings, bell, sharing, zones, codes, own keys)
TOOLS += [t for t in PRODUCT_TOOLS if t["name"] not in {x["name"] for x in TOOLS}]
TOOLS.append({"name": "unshare", "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True,
                                                  "title": "Unshare"},
              "description": "TAKES BACK @someone's access to a pack, space or key the user shared (`lp unshare`): effective at "
                             "once, a key's grant is revoked. Confirm with the user first.",
              "inputSchema": _s({"thing": dict(STR, description="pack (name or space/pack), space id, or KEY_NAME"),
                                 "user": dict(STR, description="@handle or ~device")}, ["thing", "user"])})
# Tools that take something away (access, a copy, a running state): clients ask before calling them.
for _t in TOOLS:
    _t.setdefault("annotations", {"readOnlyHint": _t["name"].startswith(("get_", "list_")), "destructiveHint": False,
                                  "openWorldHint": False, "title": _t["name"].replace("_", " ").capitalize()})
    if _t["name"] in ("machine_restore", "leave_space", "remove_member"):
        _t["annotations"] = dict(_t["annotations"], destructiveHint=True, readOnlyHint=False)

# Tool groups. Some clients take only so many tools (the OpenAI tools API: 128; Cursor fewer), so `lp mcp --tools` /
# LP_MCP_TOOLS picks groups, and a client known to have a cap gets the core groups unless told otherwise.
TOOL_CAP = 100
_GROUP_OF = {"repo": REPO_TOOLS, "remix": REMIX_TOOLS, "deploy": DEPLOY_TOOLS, "keys": KEYHOST_TOOLS, "stats": STATS_TOOLS,
             "gpu": GPU_TOOLS, "workspace": MACHINE_TOOLS + T3_TOOLS, "product": PRODUCT_TOOLS, "overlay": OVERLAY_TOOLS,
             "ledger": LEDGER_TOOLS + [NOTE_DELETE_TOOL], "me": [ME_TOOL, LEARN_TOOL] + SKILL_TOOLS,
             "sharing": IDENTITY_TOOLS + RECIPIENT_TOOLS + INVITE_TOOLS}
GROUPS = {"packs": set(CORE_NAMES) | {"unshare"}}
for _g, _ts in _GROUP_OF.items():
    GROUPS[_g] = {t["name"] for t in _ts} - set().union(*GROUPS.values())
CORE_GROUPS = ("packs", "sharing", "ledger", "me", "keys", "repo")
CAPPED_CLIENTS = re.compile(r"(?i)codex|cursor|openai|chatgpt|gpt")


def tool_list(spec=None, client=None):
    """The tools tools/list offers: spec = 'all', 'core' or groups ('packs,ledger,gpu'); default LP_MCP_TOOLS, else all tools,
    or the core groups for a client with a tool cap."""
    spec = (spec if spec is not None else os.environ.get("LP_MCP_TOOLS") or "").strip().lower()
    client = CLIENT["name"] if client is None else client
    if not spec:
        spec = "core" if client and CAPPED_CLIENTS.search(client) and len(TOOLS) > TOOL_CAP else "all"
    if spec == "all":
        return TOOLS
    want = set()
    for g in re.split(r"[,\s]+", spec):
        if not g:
            continue
        if g == "core":
            want.update(*(GROUPS[x] for x in CORE_GROUPS))
        elif g in GROUPS:
            want.update(GROUPS[g])
        else:
            raise util.LpError("unknown tool group %r: use all, core or %s" % (g, ", ".join(sorted(GROUPS))))
    return [t for t in TOOLS if t["name"] in want]


CLIENT = {"name": ""}


def _lp(args, env_extra=None, cwd=None, timeout=900, stdin=None):
    from .keyd import lp_command
    env = dict(os.environ, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1")
    if CLIENT["name"] and not env.get("LP_AGENT"):
        env["LP_AGENT"] = CLIENT["name"]   # notes and comments say which agent wrote them
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if ".pyz" not in root:
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.update(env_extra or {})
    p = subprocess.run(lp_command() + list(args), capture_output=True, text=True, env=env, cwd=cwd, timeout=timeout,
                       input=stdin if stdin is not None else "", encoding="utf-8", errors="replace")
    return p.returncode, p.stdout, p.stderr


def _json(args, **kw):
    rc, out, err = _lp(args + ["--json"], **kw)
    if rc != 0:
        raise ToolError((err or out).strip()[-2000:])
    return json.loads(out)


class ToolError(Exception):
    pass


def _words(q):
    return [w for w in re.findall(r"[a-z0-9]+", (q or "").lower()) if w not in STOP and len(w) > 1]


def search_packs(query, category=None):
    args = ["pack", "find"]
    if category:
        args += ["--category", category]
    res = _json(args).get("packs", [])
    words = _words(query)
    scored = []
    for p in res:
        hay = " ".join(str(p.get(k) or "") for k in ("name", "summary", "category", "space", "outcome_id")).lower()
        hay_words = set(re.findall(r"[a-z0-9]+", hay))
        score = sum(2 if w in hay_words else (1 if w in hay else 0) for w in words)
        if score or not words:
            m = re.match(r"^(L[0-4])\b", str(p.get("verification") or p.get("check_status") or ""))
            lvl = m.group(1) if m else None
            if not lvl and p.get("path"):
                try:
                    from . import verify
                    lvl = verify.level(p["path"])["code"]
                except Exception:
                    lvl = None
            scored.append((score, {"pack": "%s/%s" % (p.get("space"), p.get("name")), "version": p.get("version"),
                                   "summary": p.get("summary"), "category": p.get("category"), "level": lvl,
                                   "needs_env": (p.get("needs") or {}).get("env") if isinstance(p.get("needs"), dict) else p.get("env"),
                                   "source": p.get("source") or "registry"}))
    for _, r in scored:
        r["keys"] = "no keys needed" if not r["needs_env"] else "needs keys: " + ", ".join(r["needs_env"])
    # same relevance: packs that need no API keys first (they run for anyone, right now), then higher verification
    scored.sort(key=lambda x: (-x[0], bool(x[1]["needs_env"]), -int((x[1]["level"] or "L0")[1])))
    out = [x[1] for x in scored[:15]]
    return {"query": query, "results": out,
            "next": "get_pack with a result's pack ref" if out else "no match: try other words or a category"}


def get_pack(pack):
    d = _json(["pack", "use", pack])
    spec = ""
    try:
        with open(os.path.join(d["path"], "spec", "SPEC.md"), encoding="utf-8") as f:
            spec = f.read()[:12000]
    except OSError:
        pass
    d["spec"] = spec
    files = {}
    budget = 8000
    for sub in ("code", "README.md"):
        base = os.path.join(d["path"], sub)
        paths = [base] if os.path.isfile(base) else [os.path.join(r, f) for r, _, fs in os.walk(base) for f in sorted(fs)]
        for fp in paths[:10]:
            try:
                txt = open(fp, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            rel = os.path.relpath(fp, d["path"])
            files[rel] = txt[:min(len(txt), budget)]
            budget -= len(files[rel])
            if budget <= 0:
                break
    d["files"] = files
    pk = d.get("pack") or {}
    route = d.get("route")
    d["how_to_run"] = ("Call run_pack with pack=%r and inputs as a JSON object (each becomes env LP_IN_<NAME>; inputs this pack "
                       "takes: %s). %s Do not run the files yourself; run_pack handles keys and routes. Then check_pack to verify."
                       % (pack, ", ".join(map(str, pk.get("inputs") or [])) or "see spec/files",
                          ("It will run route %r: %s." % (route, next((r.get("run") for r in d.get("routes") or [] if r.get("id") == route), "")))
                          if route else "No route is ready; pass command= to run a command in the pack folder."))
    return d


def _in_env(inputs):
    env = {}
    for k, v in (inputs or {}).items():
        k2 = re.sub(r"[^A-Za-z0-9_]", "_", str(k)).upper()
        env["LP_IN_" + k2] = str(v)
    return env


def run_pack(pack, inputs=None, route=None, command=None):
    args = ["run", "--pack", pack]
    if route:
        args += ["--route", route]
    cwd = None
    if command:
        info = _json(["pack", "use", pack])
        cwd = info["path"]
        args += ["--", "sh", "-c", command] if not util.IS_WIN else ["--", "cmd", "/c", command]
    if not command and not route:
        info = _json(["pack", "use", pack])
        pd = yamlish.load_file(os.path.join(info["path"], "pack.yaml")) or {}
        if not pd.get("routes"):
            raise ToolError("%s has no routes, so there is nothing to run by default. Pass `command` (e.g. the run line from "
                            "get_pack's spec, like \"python3 code/main.py\"); it runs in the pack folder with keys as placeholders."
                            % pack)
    rc, out, err = _lp(args, env_extra=_in_env(inputs), cwd=cwd)
    if rc != 0 and ("needs_user_confirmation" in err or "did not allow" in err):
        prompt = err.split("--- what they will be asked ---", 1)[-1].strip() if "---" in err else ""
        return {"did": "nothing was run", "needs_user_confirmation": True, "pack": pack, "prompt": prompt,
                "tell_the_user": ("This is the first run of %s, so LogicPacks needs your OK. Run this in your own terminal: "
                                  "logicpacks pack allow %s" % (pack, pack)) if "needs_user_confirmation" in err else
                                 "You chose not to run %s; nothing was run." % pack}
    res = {"did": "ran %s%s%s" % (pack, " route " + route if route else "", " command: " + command if command else ""),
           "exit_code": rc, "stdout": out[-20000:], "stderr": err[-6000:]}
    got = _outputs_from(out)
    if got:
        res["outputs"] = got
        res["tell_the_user"] = "Show the user these outputs (they are the result they asked for): " + \
            "; ".join("%s = %s" % kv for kv in got.items())
    return res


def _outputs_from(text):
    """step.name = value lines after OUTPUTS (printed by `lp workflow run`, also when a route runs a workflow)."""
    got, on = {}, False
    for ln in text.splitlines():
        if ln.startswith("RESULT") and not on:   # a pack's own result line: RESULT link=https://... / RESULT: out.pdf
            body = ln[6:].lstrip(" :")
            k, v = body.split("=", 1) if "=" in body.split(" ", 1)[0] else ("RESULT", body)
            got.setdefault(k.strip(), v.strip())
            continue
        if ln.startswith("OUTPUTS"):
            on = True
        elif on and ln.startswith("  ") and " = " in ln:
            k, v = ln.strip().split(" = ", 1)
            got[k] = v
        elif on:
            on = False
    return got


def check_pack(pack, route=None, inputs=None):
    args = ["pack", "check", pack]
    if route:
        args += ["--route", route]
    for k, v in (inputs or {}).items():
        args += ["--input", "%s=%s" % (k, v)]
    rc, out, err = _lp(args)
    return {"did": "ran the outcome checks of %s" % pack, "passed": rc == 0, "exit_code": rc, "output": (out + err)[-12000:]}


def push_pack(path, public=False, space=None):
    args = ["push", os.path.expanduser(path)]
    if space:
        args += ["--space", space]
    if public:
        args.append("--public")
    rc, out, err = _lp(args)
    if rc != 0:
        raise ToolError((err or out).strip()[-3000:])
    return {"did": out.strip().splitlines()[-1] if out.strip() else "pushed", "output": out[-4000:]}


def share(thing, user, role=None, ttl=None):
    args = ["share", thing, "@" + user.lstrip("@")]
    if role:
        args += ["--role", role]
    if ttl:
        args += ["--ttl", ttl]
    rc, out, err = _lp(args)
    if rc != 0:
        raise ToolError((err or out).strip()[-2000:])
    return {"did": out.strip()}


def _simple(args, env_extra=None):
    rc, out, err = _lp(args, env_extra=env_extra)
    if rc != 0:
        raise ToolError((err or out).strip()[-2000:])
    return {"did": out.strip()}


def review_pack(pack, verdict, notes, evidence=None):
    args = ["review", pack, "--verdict", verdict, "--notes", notes]
    if evidence:
        args += ["--evidence", evidence]
    return _simple(args, {"LP_REVIEW_KIND": "agent"})   # an agent's review never counts as human verification


HANDLERS = {
    "search_packs": lambda a: search_packs(a.get("query", ""), a.get("category")),
    "get_pack": lambda a: get_pack(a["pack"]),
    "run_pack": lambda a: run_pack(a["pack"], a.get("inputs"), a.get("route"), a.get("command")),
    "check_pack": lambda a: check_pack(a["pack"], a.get("route"), a.get("inputs")),
    "push_pack": lambda a: push_pack(a["path"], bool(a.get("public")), a.get("space")),
    "share": lambda a: share(a["thing"], a["user"], a.get("role"), a.get("ttl")),
    "unshare": lambda a: _simple(["unshare", a["thing"], a["user"] if a["user"].startswith("~") else "@" + a["user"].lstrip("@")]),
    "list_invites": lambda a: _json(["invites"]),
    "accept_invite": lambda a: _simple(["invite", "accept", a["id"]]),
    "reject_invite": lambda a: _simple(["invite", "reject", a["id"]]),
    "review_pack": lambda a: review_pack(a["pack"], a["verdict"], a["notes"], a.get("evidence")),
    "my_packs": lambda a: _json(["packs"]),
    "list_keys": lambda a: _json(["keys"]),
    "add_pack": lambda a: _json(["add", a["pack"]]),
    "ledger_list": lambda a: _json(["ledger", "ls"]),
    "note_search": lambda a: _json(["note", "search"] + a["query"].split() + _opt(a, "ledger", "category")),
    "note_read": lambda a: _json(["note", "read", a["note"]] + _opt(a, "ledger")),
    "note_add": lambda a: _json(["note", "add", a["title"], "--body", a.get("body") or ""] + _opt(a, "ledger", "category", "tags")),
    "note_delete": lambda a: _json(["note", "rm", a["note"]] + _opt(a, "ledger")),
    "note_dump": lambda a: _json(["note", "dump"] + _opt(a, "ledger"), stdin=a["text"]),
    "comment_add": lambda a: _json(["comment", "add", a["target"], "--body", a["text"], "--kind", a.get("kind") or "comment"]
                                   + _opt(a, "ledger", "closes")),
    "inbox": lambda a: _json(["inbox"] + (["--all"] if a.get("all") else [])),
    "ledger_share": lambda a: _json(["ledger", "share", a["ledger"], "--to", a["user"]] + _opt(a, "role")),
    "get_preferences": lambda a: _json(["me"] + _opt(a, "of")),
    "learn_preference": lambda a: _json(["me", "learn", a["text"]] + _opt(a, "why", "section")),
    "list_skills": lambda a: _json(["skill", "ls"]),
    "propose_skill": lambda a: _json(["skill", "propose", a["name"], "--description", a["description"], "--body", a["instructions"]]),
}
from . import mcp_recipient as _rcp  # noqa: E402
for _k, _v in _rcp.handlers(lambda args, **kw: _json(args, **kw)).items():
    HANDLERS.setdefault(_k, _v)


def _identity_handlers():
    from .identity import mcp_handlers
    return mcp_handlers()


HANDLERS.update(_identity_handlers())
from .overlaycmds import mcp_handlers as _overlay_handlers  # noqa: E402
HANDLERS.update(_overlay_handlers(lambda args, **kw: _json(args, **kw)))
HANDLERS.update(REPO_HANDLERS)


def _invite_handlers():
    from . import invite
    return invite.mcp_handlers(sys.modules[__name__])


HANDLERS.update(_invite_handlers())
from .keyhostcmds import mcp_handlers as _kh_handlers  # noqa: E402
for _k, _v in _kh_handlers(lambda args, **kw: _json(args, **kw)).items():
    HANDLERS.setdefault(_k, _v)


def _remix_handlers():
    from . import remix
    return remix.mcp_handlers(sys.modules[__name__])


HANDLERS.update(_remix_handlers())


def _deploy_handlers():
    from . import deploy
    return deploy.mcp_handlers(sys.modules[__name__])


HANDLERS.update(_deploy_handlers())


def _stats_handlers():
    from . import stats
    return stats.mcp_handlers()


HANDLERS.update(_stats_handlers())


def _gpu_handlers():
    from . import gpu
    return gpu.mcp_handlers(sys.modules[__name__])


HANDLERS.update(_gpu_handlers())


def _machine_handlers():
    from .machine import hosted, t3
    return dict(hosted.mcp_handlers(sys.modules[__name__]), **t3.mcp_handlers(sys.modules[__name__]))


HANDLERS.update(_machine_handlers())


def _product_handlers():
    from . import actions
    return actions.mcp_handlers(sys.modules[__name__])


HANDLERS.update(_product_handlers())


def _opt(a, *keys):
    out = []
    for k in keys:
        if a.get(k):
            out += ["--" + k, str(a[k])]
    return out

INSTRUCTIONS = ("LogicPacks Pack Mode. Packs are tested recipes (spec + code + outcome checks) for finishing a job. "
                "For a task: search_packs -> get_pack -> run_pack (or follow its spec) -> check_pack. "
                "Never ask for or print API key values: packs get sealed placeholders that the local key service swaps in. "
                "Ask the user before push_pack, share, accept_invite, review_pack and share_my_repo. To run someone's repo here: "
                "open_repo (no account; keys or local stateful mocks), then list_super_skills / get_super_skill before changing code. "
                "Ledgers are the user's notebooks (shared with people and their agents): note_search before answering from "
                "memory, note_add / note_dump to save things ('add this to my ledger'), comment_add for issues and fixes, inbox for "
                "what is new. Never put secret values in notes. The user's preferences (how they work, level, style, budget, "
                "approvals) come first: follow them; get_preferences re-reads them, learn_preference saves something new you "
                "learned about how they work. Keys the user shares with other devs: overlay_rules shows what each dev may "
                "call, overlay_rule_add changes it from the user's words ('block refunds for ben', 'read-only orders for the "
                "new dev'), call_log answers 'what did <dev>'s agent call today', give_key shares a key for a while.")


def _prefs_block():
    from . import prefs
    me = prefs.safe_compact(4000)
    return ("\n\n" + me) if me else ""


def _audit(name, args):
    """mcp.log: which tool ran with which arguments (arguments never hold key values; they are scanned anyway)."""
    try:
        from . import scan
        txt = json.dumps(args, sort_keys=True)
        if scan.find_secrets(txt):
            txt = "<arguments withheld: secret-looking value>"
        with open(util.path("mcp.log"), "a", encoding="utf-8") as f:
            f.write("%s %s %s\n" % (util.now(), name, txt[:2000]))
    except Exception:
        pass


_JSON_TYPES = {"string": str, "boolean": bool, "object": dict, "array": list}


def _bad_args(name, args):
    """A sentence when an argument breaks the tool's inputSchema (wrong type, a value not in its enum), else None."""
    if not isinstance(args, dict):
        return "arguments must be an object"
    tool = next((t for t in TOOLS if t["name"] == name), None)
    props = ((tool or {}).get("inputSchema") or {}).get("properties") or {}
    for k, v in args.items():
        sch = props.get(k)
        if not isinstance(sch, dict) or v is None:
            continue
        typ = sch.get("type")
        if typ in _JSON_TYPES and not isinstance(v, _JSON_TYPES[typ]):
            return "argument %s must be a %s, got %s" % (k, typ, type(v).__name__)
        if typ in ("integer", "number") and (isinstance(v, bool) or not isinstance(v, (int, float))):
            return "argument %s must be a number, got %s" % (k, type(v).__name__)
        if sch.get("enum") and v not in sch["enum"]:
            return "argument %s must be one of %s, got %r" % (k, ", ".join(map(str, sch["enum"])), v)
    return None


def handle(msg):
    """One JSON-RPC message -> response dict (or None for notifications)."""
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if mid is None:
        return None
    try:
        if method == "initialize":
            CLIENT["name"] = re.sub(r"[^A-Za-z0-9_.-]", "-", str((params.get("clientInfo") or {}).get("name") or "mcp"))[:40]
            want = params.get("protocolVersion")
            ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            res = {"protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "logicpacks", "title": "LogicPacks", "version": __version__},
                   "instructions": INSTRUCTIONS + _prefs_block()}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": tool_list()}
        elif method == "tools/call":
            name = params.get("name")
            if name not in HANDLERS:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool %s" % name}}
            _audit(name, params.get("arguments") or {})
            try:
                bad = _bad_args(name, params.get("arguments") or {})
                if bad:
                    raise ToolError(bad)
                data = HANDLERS[name](params.get("arguments") or {})
                res = {"content": [{"type": "text", "text": json.dumps(data, indent=1)}], "structuredContent": data,
                       "isError": bool(isinstance(data, dict) and data.get("exit_code"))}
            except KeyError as e:   # a required argument is missing: say which one
                res = {"content": [{"type": "text", "text": "error: missing argument %s" % e}], "isError": True}
            except (ToolError, util.LpError, subprocess.TimeoutExpired) as e:
                res = {"content": [{"type": "text", "text": "error: %s" % e}], "isError": True}
        elif method in ("resources/list", "prompts/list"):
            res = {method.split("/")[0]: []}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found: %s" % method}}
        return {"jsonrpc": "2.0", "id": mid, "result": res}
    except Exception as e:  # never kill the server on one bad call
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)[:500]}}


def serve_stdio(inp=None, out=None):
    inp = inp or sys.stdin
    out = out or sys.stdout
    lock = threading.Lock()
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            if isinstance(msg, list):
                resp = [r for r in (handle(m) for m in msg) if r]
                resp = resp or None
            else:
                resp = handle(msg)
        if resp is not None:
            with lock:
                out.write(json.dumps(resp) + "\n")
                out.flush()


def make_http_server(host="127.0.0.1", port=7490, token=None):
    from http.server import BaseHTTPRequestHandler
    from lp.fasthttp import FastHTTPServer as ThreadingHTTPServer
    import hmac

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _auth(self):
            if not token:
                return True
            got = self.headers.get("Authorization", "")
            if got.startswith("Bearer ") and hmac.compare_digest(got[7:].strip(), token):
                return True
            self._send(401, b'{"error":"bearer token required"}', extra={"WWW-Authenticate": 'Bearer realm="logicpacks"'})
            return False

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, json.dumps({"ok": True, "service": "lp-mcp", "version": __version__}).encode())
            self._send(405, b'{"error":"use POST /mcp"}', extra={"Allow": "POST"})

        def do_DELETE(self):
            self._send(200 if self._auth() else 401)

        def do_POST(self):
            if self.path.split("?")[0] != "/mcp":
                return self._send(404, b'{"error":"not found"}')
            if not self._auth():
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4 * 1024 * 1024:
                return self._send(413, b'{"error":"too large"}')
            try:
                msg = json.loads(self.rfile.read(n) or b"null")
            except ValueError:
                return self._send(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"parse error"}}')
            extra = {}
            if isinstance(msg, dict) and msg.get("method") == "initialize":
                extra["Mcp-Session-Id"] = uuid.uuid4().hex
            if isinstance(msg, list):
                resp = [r for r in (handle(m) for m in msg) if r] or None
            elif isinstance(msg, dict):
                resp = handle(msg)
            else:
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
            if resp is None:
                return self._send(202, extra=extra)
            self._send(200, json.dumps(resp).encode(), extra=extra)

    return ThreadingHTTPServer((host, port), H)


# ---------------------------------------------------------------- client config installers
def _server_cmd():
    from .keyd import lp_command
    cmd = lp_command()
    env = {}
    if cmd[-2:] == ["-m", "lp"]:
        env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    h = os.environ.get("LP_HOME")
    if h:     # a home other than ~/.logicpacks: the client starts the server as this same account, not the default one
        h = os.path.abspath(os.path.expanduser(h))
        if h != os.path.abspath(os.path.join(os.path.expanduser("~"), ".logicpacks")):
            env["LP_HOME"] = h
    return cmd + ["mcp"], env


def client_config(client):
    cmd, env = _server_cmd()
    if client == "claude":
        return {"mcpServers": {"logicpacks": {"type": "stdio", "command": cmd[0], "args": cmd[1:], "env": env}}}
    if client in ("cursor", "gemini"):
        return {"mcpServers": {"logicpacks": {"command": cmd[0], "args": cmd[1:], "env": env}}}
    if client == "opencode":
        return {"$schema": "https://opencode.ai/config.json",
                "mcp": {"logicpacks": {"type": "local", "command": cmd, "enabled": True, "environment": env}}}
    if client == "codex":
        lines = ["[mcp_servers.logicpacks]", "command = %s" % json.dumps(cmd[0]), "args = %s" % json.dumps(cmd[1:])]
        if env:
            lines.append("env = { %s }" % ", ".join("%s = %s" % (k, json.dumps(v)) for k, v in env.items()))
        return "\n".join(lines) + "\n"
    raise util.LpError("clients: claude | codex | opencode | cursor | gemini")


CONFIG_PATHS = {
    "codex": "~/.codex/config.toml",
    "opencode": "~/.config/opencode/opencode.json",
    "cursor": "~/.cursor/mcp.json",
    "gemini": "~/.gemini/settings.json",
}


def install(client, apply=False):
    """Print (default) or apply the config for a client. Applying backs the file up first and only adds the logicpacks entry."""
    cfg = client_config(client)
    if client == "claude":
        cmd, env = _server_cmd()
        line = "claude mcp add --scope user logicpacks %s-- %s" % ("".join("-e %s=%s " % kv for kv in env.items()),
                                                                     " ".join(cmd))
        if not apply:
            return "Run:\n  %s\n\nor put this in .mcp.json:\n%s" % (line, json.dumps(cfg, indent=2))
        args = ["claude", "mcp", "add", "--scope", "user", "logicpacks"]
        for kv in env.items():
            args += ["-e", "%s=%s" % kv]
        subprocess.run(args + ["--"] + cmd, check=True)
        return "added logicpacks to Claude Code (user scope). Undo: claude mcp remove --scope user logicpacks"
    path = os.path.expanduser(CONFIG_PATHS[client])
    if not apply:
        body = cfg if isinstance(cfg, str) else json.dumps(cfg, indent=2)
        return "Add to %s:\n%s" % (path, body)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old is not None:
        with open(path + ".lp-backup", "w", encoding="utf-8") as f:
            f.write(old)
    if client == "codex":
        if old and "[mcp_servers.logicpacks]" in old:
            return "%s already has [mcp_servers.logicpacks]" % path
        new = (old or "").rstrip("\n") + ("\n\n" if old else "") + cfg
    else:
        data = json.loads(old) if old and old.strip() else {}
        key = "mcp" if client == "opencode" else "mcpServers"
        data.setdefault(key, {})["logicpacks"] = (cfg[key]["logicpacks"])
        if client == "opencode":
            data.setdefault("$schema", cfg["$schema"])
        new = json.dumps(data, indent=2) + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(new)
    return "added logicpacks to %s%s" % (path, " (backup: %s.lp-backup)" % path if old is not None else "")


def cmd_mcp(a):
    if getattr(a, "mcp_cmd", None) == "install":
        print(install(a.client, apply=a.apply))
        if a.apply:
            try:   # so the agent checks preferences and packs by itself, without "use logicpacks.io" each time
                from . import skills
                got = [x for x in skills.sync() if x["skill"] == skills.BUILTIN and x["result"] == "installed"]
                if got:
                    print("installed the logicpacks skill (preferences + packs first) in: %s. Remove: logicpacks skill rm logicpacks"
                          % ", ".join(x["path"] for x in got))
            except Exception as e:
                print("note: logicpacks skill not installed (%s)" % e)
        return 0
    if getattr(a, "mcp_cmd", None) == "config":
        cfg = client_config(a.client)
        print(cfg if isinstance(cfg, str) else json.dumps(cfg, indent=2))
        return 0
    if getattr(a, "tools", None):
        tool_list(a.tools, client="")          # an unknown group stops here, before any client connects
        os.environ["LP_MCP_TOOLS"] = a.tools
    if a.http:
        token = os.environ.get("LP_MCP_TOKEN")
        if a.token_file:
            token = open(os.path.expanduser(a.token_file), encoding="utf-8").read().strip()
        if a.host not in ("127.0.0.1", "localhost", "::1") and not token:
            raise util.LpError("refusing to listen on %s without a bearer token (--token-file or LP_MCP_TOKEN)" % a.host)
        srv = make_http_server(a.host, a.port, token)
        sys.stderr.write("lp mcp: streamable HTTP on http://%s:%d/mcp%s\n" % (a.host, srv.server_address[1],
                                                                             " (bearer token required)" if token else ""))
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    serve_stdio()
    return 0


def add_parser(sub):
    x = sub.add_parser("mcp", help="MCP server (Pack Mode) for Claude Code, Codex, OpenCode, Cursor, Gemini CLI; or install it there")
    x.add_argument("--http", action="store_true", help="streamable HTTP instead of stdio")
    x.add_argument("--host", default="127.0.0.1")
    x.add_argument("--port", type=int, default=7490)
    x.add_argument("--token-file", help="file holding the bearer token HTTP clients must send")
    x.add_argument("--tools", help="tool groups to offer: all, core, or a list like packs,ledger,gpu (default $LP_MCP_TOOLS, "
                                   "else all; core for clients with a tool cap such as Codex and Cursor)")
    s = x.add_subparsers(dest="mcp_cmd")
    i = s.add_parser("install", help="print (or --apply) the config that adds lp mcp to a client")
    i.add_argument("client", choices=["claude", "codex", "opencode", "cursor", "gemini"])
    i.add_argument("--apply", action="store_true", help="write it (backs up the file first)")
    c = s.add_parser("config", help="print the raw config snippet for a client")
    c.add_argument("client", choices=["claude", "codex", "opencode", "cursor", "gemini"])
    x.set_defaults(fn=cmd_mcp)
