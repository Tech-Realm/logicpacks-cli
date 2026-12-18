"""lp: the LogicPacks Spaces CLI."""
import argparse
import json
import os
import sys

from . import __version__


def _print_json(obj):
    sys.stdout.write(json.dumps(obj, indent=2, sort_keys=False, default=str) + "\n")


# ---------------------------------------------------------------- scan / lint
def cmd_scan(a):
    from . import scan
    if a.install_hook:
        p = scan.install_hook(a.paths[0] if a.paths else ".")
        print("pre-commit hook installed: %s" % p)
        return 0
    res = scan.scan_staged(a.paths[0] if a.paths else ".") if a.staged else scan.scan_paths(a.paths or ["."])
    if a.json:
        _print_json({"ok": not res, "findings": res})
    else:
        scan.format_findings(res)
        print("%d finding(s)" % len(res) if res else "no secrets found")
    return 1 if res else 0


def cmd_pack_lint(a):
    from . import lint
    rep, _ = lint.lint(a.path)
    if a.json:
        _print_json(rep.as_dict())
    else:
        print(rep.text())
    return 0 if rep.ok else 1


def cmd_space_init(a):
    from . import scaffold
    sid = a.id or os.path.basename(os.path.abspath(a.path))
    scaffold.init_space(a.path, sid, a.title or sid, a.category, a.owner or os.environ.get("USER") or os.environ.get("USERNAME") or "me",
                        a.visibility)
    print("space initialised at %s (run: lp pack new <name> --category %s)" % (a.path, a.category))
    return 0


def cmd_pack_new(a):
    from . import scaffold
    d = scaffold.new_pack(a.dir, a.name, a.category)
    print("pack skeleton at %s; fill spec/SPEC.md and outcome/checks.yaml, then lp pack lint" % d)
    return 0


def cmd_pack_check(a):
    from . import packs
    return packs.check(a)


def cmd_pack_find(a):
    from . import packs
    return packs.find(a)


def cmd_pack_use(a):
    from . import packs
    return packs.use(a)


def cmd_spaces_search(a):
    from . import packs
    return packs.spaces_search(a)


def cmd_space_clone(a):
    from . import packs
    return packs.space_clone(a)


def cmd_space_publish(a):
    from . import packs
    return packs.space_publish(a)


def _push_dispatch(a):
    if getattr(a, "private_part", False):
        from . import privpart, repo
        res = privpart.push(repo.need_root(a.path))
        if a.json:
            _print_json(res)
        else:
            print("private part pushed (encrypted): %d file(s) for %s%s" % (len(res["files"]), ", ".join("@" + r for r in res["recipients"]),
                  "; commit .logicpacks/pack.yaml (registry ref + private_part: true)" if res["manifest_updated"] else ""))
        return 0
    from . import simple
    return simple.cmd_push(a)


# ---------------------------------------------------------------- keys
def _lazy(mod, fn):
    def run(a):
        m = __import__("lp." + mod, fromlist=[fn])
        return getattr(m, fn)(a)
    return run


def build_parser():
    p = argparse.ArgumentParser(prog="lp", description="LogicPacks Spaces: packs, spaces and sealed keys for AI agents.")
    p.add_argument("--version", action="version", version="lp " + __version__)
    sub = p.add_subparsers(dest="cmd")
    from . import mcp as _mcp
    _mcp.add_parser(sub)

    s = sub.add_parser("scan", help="scan files (or staged git changes) for secret values")
    s.add_argument("paths", nargs="*")
    s.add_argument("--staged", action="store_true", help="scan the git index (pre-commit)")
    s.add_argument("--install-hook", action="store_true", help="install a git pre-commit hook running lp scan --staged")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_scan)

    # pack
    ss = sub.add_parser("superskill", help="LogicPacks Super Skills: a verified pack as a standard Agent Skill (skills.sh, Claude, Codex, Cursor, OpenCode)")
    sss = ss.add_subparsers(dest="superskill_cmd")
    x = sss.add_parser("export", help="write <pack>/SKILL.md + scripts/run.sh for ~/.claude/skills, Codex, Cursor, OpenCode, npx skills add")
    x.add_argument("pack")
    x.add_argument("--to", default=".", help="folder to write <pack>/ into (default: current folder)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("skillexport", "cmd_export_skill"))

    pk = sub.add_parser("pack", help="lint / new / find / use / check packs")
    psub = pk.add_subparsers(dest="pcmd")
    from . import org as _org
    _org.add_parsers(sub, psub)
    x = psub.add_parser("lint", help="validate a space root or a pack folder")
    x.add_argument("path", nargs="?", default=".")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_pack_lint)
    x = psub.add_parser("new", help="create a pack skeleton")
    x.add_argument("name")
    x.add_argument("--category", required=True)
    x.add_argument("--dir", default=".")
    x.set_defaults(fn=cmd_pack_new)
    x = psub.add_parser("find", help="search packs (registry + local spaces)")
    x.add_argument("query", nargs="*")
    x.add_argument("--category")
    x.add_argument("--space")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_pack_find)
    x = psub.add_parser("use", help="print a pack's spec, routes, env needs and key status")
    x.add_argument("pack", help="pack name, space/pack, or a path")
    x.add_argument("--route", help="force a route id (default: first ready, free first)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_pack_use)
    x = psub.add_parser("export-skill", help="same as `logicpacks superskill export`: the pack as a LogicPacks Super Skill")
    x.add_argument("pack")
    x.add_argument("--to", default=".", help="folder to write <pack>/SKILL.md into (default: current folder)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("skillexport", "cmd_export_skill"))

    x = psub.add_parser("allow", help="the person allows a pack they did not write to run (asked once per version)")
    x.add_argument("pack")
    x.add_argument("--revoke", action="store_true", help="ask again before its next run")
    x.set_defaults(fn=_lazy("consent", "cmd_allow"))
    x = psub.add_parser("check", help="run a pack's outcome/checks.yaml")
    x.add_argument("pack", nargs="?", default=".", help="pack name, space/pack, or a path")
    x.add_argument("--only", help="run one check by name")
    x.add_argument("--runs", type=int, default=1, help="run the checks N times, stopping at the first failure (L2 needs 3 of 3)")
    x.add_argument("--json", action="store_true")
    x.add_argument("--no-keys", action="store_true", help="do not run checks through lp run (no key placeholders)")
    x.add_argument("--route", help="verify on this route (default: first ready, free first)")
    x.add_argument("--input", action="append", metavar="NAME=value", help="input for this run (LP_IN_NAME); vary it for L4")
    x.set_defaults(fn=cmd_pack_check)
    x = psub.add_parser("bump", help="bump version, append CHANGELOG.md, re-run + record checks")
    x.add_argument("pack")
    x.add_argument("part", nargs="?", default="patch", choices=["patch", "minor", "major"])
    x.add_argument("-m", "--message", required=True)
    x.add_argument("--route")
    x.add_argument("--no-check", action="store_true")
    x.add_argument("--commit", action="store_true", help="git commit the bump")
    x.set_defaults(fn=_lazy("maintain", "cmd_bump"))
    x = psub.add_parser("diff", help="diff a pack between two versions: lp pack diff <pack>@1.0.0..1.1.0")
    x.add_argument("spec")
    x.set_defaults(fn=_lazy("maintain", "cmd_diff"))
    x = psub.add_parser("rm", help="remove a pack (asks to confirm; --yes for agents after the user said so)")
    x.add_argument("pack")
    x.add_argument("--yes", action="store_true")
    x.set_defaults(fn=_lazy("simple", "cmd_pack_rm"))
    x = psub.add_parser("propose", help="propose pack changes to a space you don't own (PR via gh, else registry)")
    x.add_argument("pack")
    x.add_argument("-m", "--message", required=True)
    x.set_defaults(fn=_lazy("maintain", "cmd_propose"))

    wf = sub.add_parser("workflow", help="run workflow packs (chains of packs)")
    wsub = wf.add_subparsers(dest="wcmd")
    x = wsub.add_parser("run", help="run each step via lp run; a step's checks must pass before the next")
    x.add_argument("workflow", help="space/pack (or a path) of a pack with workflow.yaml")
    x.add_argument("--with", dest="with_", action="append", metavar="NAME=value", help="workflow input (${{ inputs.NAME }})")
    x.add_argument("--json", action="store_true")
    x.add_argument("--no-keys", action="store_true")
    x.set_defaults(fn=_lazy("workflow", "cmd_workflow_run"))
    x = sub.add_parser("runs", help="list recent workflow runs")
    x.add_argument("-n", type=int, default=20)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("workflow", "cmd_runs"))

    x = sub.add_parser("notify", help="post to a Discord/Slack/Telegram/email channel using a vault key (sealed)")
    x.add_argument("channel", help="channel name from `lp channel add`")
    x.add_argument("message", nargs="?")
    x.add_argument("--run", help="post the summary of a workflow run id")
    x.set_defaults(fn=_lazy("notify", "cmd_notify"))
    ch = sub.add_parser("channel", help="add / ls / rm notification channels (names + key names only)")
    chs = ch.add_subparsers(dest="ccmd")
    x = chs.add_parser("add")
    x.add_argument("name")
    x.add_argument("--type", required=True, choices=["discord", "slack", "telegram", "email"])
    x.add_argument("--key", required=True, help="vault key NAME holding the webhook URL / bot token / email API key")
    x.add_argument("--chat-id", help="telegram chat id")
    x.add_argument("--to", help="email recipient")
    x.add_argument("--from", dest="frm", help="email sender")
    x.add_argument("--provider", default="resend", choices=["resend"], help="email API provider")
    x.set_defaults(fn=_lazy("notify", "cmd_channel_add"))
    x = chs.add_parser("ls")
    x.set_defaults(fn=_lazy("notify", "cmd_channel_ls"))
    x = chs.add_parser("rm")
    x.add_argument("name")
    x.set_defaults(fn=_lazy("notify", "cmd_channel_rm"))

    # spaces
    sp = sub.add_parser("spaces", help="search spaces")
    ssub = sp.add_subparsers(dest="scmd")
    x = ssub.add_parser("search", help="search public-approved spaces (and yours when logged in)")
    x.add_argument("query", nargs="*")
    x.add_argument("--category")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_spaces_search)
    x = ssub.add_parser("categories", help="list categories")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("packs", "categories"))

    sc = sub.add_parser("space", help="init / clone / publish a space")
    scs = sc.add_subparsers(dest="scmd")
    x = scs.add_parser("init", help="create a space skeleton")
    x.add_argument("path", nargs="?", default=".")
    x.add_argument("--id")
    x.add_argument("--title")
    x.add_argument("--category", required=True)
    x.add_argument("--owner")
    x.add_argument("--visibility", default="private", choices=["private", "unlisted", "team", "public-approved"])
    x.set_defaults(fn=cmd_space_init)
    x = scs.add_parser("clone", help="clone a space repo into ~/.logicpacks/spaces")
    x.add_argument("space", help="space id or git URL")
    x.add_argument("--dir")
    x.set_defaults(fn=cmd_space_clone)
    x = scs.add_parser("publish", help="lint + scan, then send the space/pack index (metadata only) to the registry")
    x.add_argument("path", nargs="?", default=".")
    x.add_argument("--repo", help="git URL of the space repo")
    x.add_argument("--quiet", action="store_true")
    x.set_defaults(fn=cmd_space_publish)
    x = scs.add_parser("sync", help="pull (fast-forward/rebase, never overwrite) + push + refresh the registry index")
    x.add_argument("space", nargs="?")
    x.add_argument("--all", action="store_true")
    x.add_argument("--no-push", action="store_true")
    x.set_defaults(fn=_lazy("maintain", "cmd_sync"))
    x = scs.add_parser("hooks", help="install the pre-commit (docs+lint+scan) and pre-push (registry refresh) hooks")
    x.add_argument("path", nargs="?", default=".")
    x.set_defaults(fn=lambda a: print("\n".join(__import__("lp.maintain", fromlist=["x"]).install_hooks(a.path))) or 0)

    x = sub.add_parser("status", help="each local space: ahead/behind, uncommitted packs, lint/scan state")
    x.add_argument("space", nargs="?")
    x.add_argument("--json", action="store_true")
    x.add_argument("--no-fetch", action="store_true")
    x.set_defaults(fn=_lazy("maintain", "cmd_status"))
    dc = sub.add_parser("docs", help="generated docs")
    dcs = dc.add_subparsers(dest="dcmd")
    x = dcs.add_parser("build", help="regenerate README.md/AGENTS.md (between lp:generated markers) and INDEX.md")
    x.add_argument("space", nargs="?")
    x.add_argument("--quiet", action="store_true")
    x.set_defaults(fn=_lazy("maintain", "cmd_docs_build"))
    x = sub.add_parser("review", help="human verification: `lp review queue`, `lp review <space/pack>@<ver> --verdict ... --notes ...`, "
                                      "`lp review apply decisions.json` (many at once), `lp review list <space/pack>`, `lp review proposals`")
    x.add_argument("target", nargs="?", help="queue | apply | list | proposals | <space/pack>@<version>")
    x.add_argument("file", nargs="?", help="apply: decisions.json from an evidence grid; list: <space/pack>")
    x.add_argument("--verdict", choices=["approve", "reject", "needs-work"])
    x.add_argument("--notes")
    x.add_argument("--evidence", help="file path or URL that shows the outcome")
    x.add_argument("--space", dest="space_opt")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("verify", "cmd_review"))
    x = sub.add_parser("passkey", help="your passkeys (Touch ID / Windows Hello / phone) that confirm human reviews: ls | add | rm <id>")
    x.add_argument("action", nargs="?", choices=["ls", "add", "rm"])
    x.add_argument("id", nargs="?")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("verify", "cmd_passkey"))
    x = sub.add_parser("accept", help="accept a proposal (pr:<space>/<n> or a registry id)")
    x.add_argument("id")
    x.set_defaults(fn=_lazy("maintain", "cmd_accept"))
    x = sub.add_parser("self-update", help="update lp from logicpacks.io (sha256-checked)")
    x.add_argument("--check", action="store_true")
    x.add_argument("--force", action="store_true")
    x.set_defaults(fn=_lazy("selfupdate", "cmd_self_update"))
    # `lp machine add|rm <name>` (route machine names, routes.cmd_machine) lives in lp/machine/cli.py with the compute layer

    # keys
    k = sub.add_parser("key", help="add / ls / kill keys in the local vault")
    ks = k.add_subparsers(dest="kcmd")
    x = ks.add_parser("add", help="store a key (value from stdin or a hidden prompt, never argv)")
    x.add_argument("name")
    x.add_argument("--provider")
    x.add_argument("--hosts", help="comma-separated hosts the key may be sent to (e.g. api.openai.com,*.openai.com)")
    x.add_argument("--packs", help="comma-separated packs allowed to use it (default: any)")
    x.add_argument("--rate", type=int, default=0, help="max requests per minute (0 = no limit)")
    x.add_argument("--force", action="store_true", help="replace an existing key")
    x.add_argument("--no-sync", action="store_true", help="do not send masked metadata to the registry")
    x.set_defaults(fn=_lazy("keycmds", "key_add"))
    x = ks.add_parser("ls", help="list keys (masked)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("keycmds", "key_ls"))
    x = ks.add_parser("kill", help="delete a key locally and revoke every grant")
    x.add_argument("name")
    x.set_defaults(fn=_lazy("keycmds", "key_kill"))
    x = ks.add_parser("policy", help="change a key's hosts/packs/rate (signed locally)")
    x.add_argument("name")
    x.add_argument("--hosts")
    x.add_argument("--packs")
    x.add_argument("--rate", type=int)
    x.set_defaults(fn=_lazy("keycmds", "key_policy"))

    from . import overlaycmds as _ovc
    _ovc.add_key_give(ks)
    x = sub.add_parser("keys", help="agent overlay: which keys each space/pack can use (masked); `keys rules`: the rule names "
                                    "that apply to you on keys shared with you; also `keys status`, `keys host install user@host`, "
                                     "`keys managed on KEY`, `keys cap KEY @who --usd 5`")
    x.add_argument("action", nargs="?", choices=["rules"])
    x.add_argument("--json", action="store_true")
    x.add_argument("--pack")
    x.set_defaults(fn=lambda a: _ovc.cmd_keys_rules(a) if a.action == "rules" else _lazy("keycmds", "keys_overlay")(a))
    _ovc.add_parsers(sub)

    x = sub.add_parser("run", help="run a command with sealed key placeholders + the keyd proxy")
    x.add_argument("--pack")
    x.add_argument("--route", help="force a pack route id (default: first ready, free first)")
    x.add_argument("--space")
    x.add_argument("--keys", help="comma-separated key names (default: the pack's needs.env, else all)")
    x.add_argument("--inject", action="store_true", help="fallback: put REAL values in env (logged + flagged)")
    x.add_argument("--with", dest="with_", action="append", metavar="NAME=value", help="pack input (env LP_IN_NAME)")
    x.add_argument("--mock", action="append", metavar="HOST=URL", help="send HTTPS calls for HOST to a local mock (e.g. api.stripe.com=http://127.0.0.1:4010/stripe); also env LP_MOCK_ROUTES")
    x.add_argument("argv", nargs=argparse.REMAINDER)
    x.set_defaults(fn=_lazy("runner", "cmd_run"))

    x = sub.add_parser("handover", help="send a repo's private parts to a converter handover link: keys stay in your local vault, files go end-to-end encrypted")
    x.add_argument("action", choices=["push"])
    x.add_argument("link", help="the handover link INCLUDING its #k=... fragment")
    x.add_argument("paths", nargs="*", help="local-only files or folders (scripts, configs, logs, schema, notes)")
    x.add_argument("--env", action="append", help=".env file: secret values go to your local vault, config is encrypted")
    x.add_argument("--key", action="append", help="a key NAME already in your local vault that the pack needs")
    x.add_argument("--details", help="notes for the dev (encrypted)")
    x.add_argument("--done", action="store_true", help="close the link after this push")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("handover", "cmd_handover"))

    x = sub.add_parser("mock", help="local STATEFUL mocks with demo data: serve (repo mock server, state in .lp-mock/state.json) | "
                                    "up | down | reset | seed | state | logs | tick | wire | unwire (per-project Stripe, OpenAI, email, "
                                    "generic REST)")
    x.add_argument("mock_cmd", nargs="?", default="serve",
                   choices=["serve", "up", "down", "reset", "seed", "state", "logs", "tick", "wire", "unwire"])
    x.add_argument("--port", type=int, default=None, help="serve: default 4010; up: a free port")
    x.add_argument("--state", default=".lp-mock/state.json", help="serve: state file of the repo mock server")
    x.add_argument("--path", default=None, help="project folder (default: here); `serve --path` runs the per-project mock")
    x.add_argument("--full", action="store_true", help="state: every object")
    x.add_argument("--mocks-only", action="store_true", help="reset/seed: leave the app's own DB alone")
    x.add_argument("--force", action="store_true")
    x.add_argument("-n", type=int, default=50)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("mock.cli", "cmd_mock_any"))

    x = sub.add_parser("keyd", help="the local key daemon: on demand by default (started when a run needs keys, stops when idle); "
                                    "`keyd install --at-login` to keep it running from login")
    x.add_argument("action", nargs="?", default="run", choices=["run", "start", "stop", "restart", "restart-if-stale", "status", "install", "uninstall"])
    x.add_argument("--at-login", action="store_true", help="install: start keyd at every login (opt-in)")
    x.set_defaults(fn=_lazy("keyd", "cmd_keyd"))

    x = sub.add_parser("share", help="invite @someone to a space, pack or key (nothing is shared until they accept)")
    x.add_argument("name", help="key NAME, space id, or pack (name, space/pack, @handle/pack)")
    x.add_argument("user", nargs="?", help="@handle")
    x.add_argument("--to", help="@handle (same as the positional)")
    x.add_argument("--role", choices=["read", "write", "use"], help="spaces/packs: read (default) or write; keys: use")
    x.add_argument("--ttl", default="7d", help="keys: how long the grant lasts after acceptance (30m, 12h, 7d)")
    x.add_argument("--notify", help="also post the invite to this channel")
    x.set_defaults(fn=_lazy("simple", "cmd_share"))
    x = sub.add_parser("unshare", help="remove @someone's access to a space, pack or key (immediate)")
    x.add_argument("name")
    x.add_argument("user")
    x.set_defaults(fn=_lazy("simple", "cmd_unshare"))
    x = sub.add_parser("invites", help="pending invites for you (and ones you sent)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("simple", "cmd_invites"))
    from . import invite as _invite
    _invite.add_parsers(sub)   # invite <github-user> (one step) + invite accept|reject|cancel <id>, offboard, access verify
    x = sub.add_parser("push", help="make this folder a pack (if needed), check it, and push it to your space")
    x.add_argument("path", nargs="?", default=".")
    x.add_argument("--space", help="space id (default: your private @handle/packs)")
    x.add_argument("-m", "--message", help="changelog line (default: from the diff)")
    x.add_argument("--public", action="store_true", help="ask for public listing (reviewed before it is listed)")
    x.add_argument("--authored-by", help="who wrote it: agent:<name> (an AI agent; the owner may then review it) or human:@handle. "
                                        "Default: $LP_AUTHORED_BY, else you")
    x.add_argument("--json", action="store_true")
    x.add_argument("--private-part", action="store_true", help="repo packs: encrypt .logicpacks/private/ for the people you granted")
    x.set_defaults(fn=_push_dispatch)
    x = sub.add_parser("add", help="add a converted-repo pack: logicpacks add <gh-owner-repo | LP-XXXX-XXXX-XXXX code | URL>")
    x.add_argument("pack")
    x.add_argument("--dir", help="where to put it (default ~/.logicpacks/added/<pack>; with --clone ./<repo>)")
    x.add_argument("--clone", action="store_true", help="also clone the repo and wire it to run locally (real keys or local mocks)")
    x.add_argument("--mock-port", type=int, default=4010)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("addpack", "cmd_add"))
    x = sub.add_parser("edit", help="get a pack locally (download if needed) and print its path")
    x.add_argument("pack")
    x.add_argument("--print-only", action="store_true")
    x.set_defaults(fn=_lazy("simple", "cmd_edit"))
    x = sub.add_parser("packs", help="your packs and the ones shared with you, with counts")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("simple", "cmd_packs"))
    from . import ledger as _ledger
    _ledger.add_parsers(sub)
    from . import prefs as _prefs
    _prefs.add_parsers(sub)
    from . import skills as _skills
    _skills.add_parsers(sub)
    from . import uninstall as _uninstall
    _uninstall.add_parser(sub)
    from . import identity as _identity   # handles, space roles, links, join (no account), offboard, usage
    _identity.add_parsers(sub, scs, psub)
    x = sub.add_parser("device", help="approve another machine signing in as you: lp device approve <code>; "
                                      "lp device forget [~id] deletes this machine's no-account device principal")
    x.add_argument("action", choices=["approve", "forget"])
    x.add_argument("code", nargs="?")
    x.set_defaults(fn=_lazy("identity", "cmd_device"))
    from . import repo as _repo, guard as _guard, contrib as _contrib   # repo packs (.logicpacks/ in a code repo)
    _repo.add_parsers(sub)
    _guard.add_parser(sub)
    _contrib.add_parser(sub)
    x = sub.add_parser("admin", help="registry admin: approve public spaces")
    x.add_argument("action", choices=["approve", "unlist"])
    x.add_argument("space")
    x.set_defaults(fn=_lazy("keycmds", "admin"))
    x = sub.add_parser("revoke", help="revoke grants for a key (all, or --from a user)")
    x.add_argument("name")
    x.add_argument("--from", dest="frm")
    x.set_defaults(fn=_lazy("keycmds", "revoke"))
    x = sub.add_parser("grants", help="list grants (given and received)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("keycmds", "grants"))
    x = sub.add_parser("login", help="sign in to LogicPacks in the browser; this computer gets its own key (deploy, agent, MCP, CI). "
                                     "--handle NAME: the pack-registry signing key instead")
    x.add_argument("--handle", help="pack registry: pick your @handle and register this computer's signing key (publishing packs)")
    x.add_argument("--registry")
    x.add_argument("--no-browser", action="store_true", help="print the link only (SSH sessions, servers)")
    x.add_argument("--start", action="store_true", help="for agents: print the link and code as JSON, then run --finish")
    x.add_argument("--finish", action="store_true", help="for agents: wait for the approval started with --start")
    x.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("lplogin", "login"))
    x = sub.add_parser("logout", help="forget this computer's LogicPacks key (lp login)")
    x.set_defaults(fn=_lazy("lplogin", "logout"))
    x = sub.add_parser("whoami", help="the principal this machine acts as: @handle, or ~device (no account)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("identity", "cmd_whoami"))
    x = sub.add_parser("host", help="expose your keyd relay to teammates through a Cloudflare tunnel")
    x.add_argument("action", choices=["up", "down", "status"])
    x.add_argument("--url", help="use an existing public URL instead of starting a tunnel")
    x.add_argument("--named", help="named tunnel token file (default: quick tunnel)")
    x.set_defaults(fn=_lazy("tunnel", "cmd_host"))
    x = sub.add_parser("ssh", add_help=False, help="a shell on your LogicPacks workspace over the fast route: lp ssh [workspace] [command...]; "
                                                   "lp ssh --config adds ~/.ssh/config entries (ssh <workspace>.lp, scp, VS Code)")
    x.add_argument("words", nargs=argparse.REMAINDER)
    x.set_defaults(fn=_lazy("sshcmd", "cmd_ssh"))
    from .machine import cli as machine_cli  # lp machine (compute layer), lp/machine/
    machine_cli.add_parser(sub)
    x = sub.add_parser("doctor", help="check install, vault, keyd, registry, cloudflared")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("doctor", "cmd_doctor"))
    from . import stats as _stats   # logicpacks stats: local agent token totals; opt-in push to logicpacks.io/leaderboard
    _stats.add_parsers(sub)
    from . import deploy as _deploy   # logicpacks deploy: frontends to your Cloudflare, backends to LogicPacks Deploy
    _deploy.add_parsers(sub)
    from . import cflogin as _cflogin   # lp cloudflare login|status|logout|use: the user's own Cloudflare (wrangler device sign-in)
    _cflogin.add_parsers(sub)
    from . import gpu as _gpu   # logicpacks gpu: prices, grants, launches (own Vast account or sponsored credits)
    _gpu.add_parsers(sub)
    from . import credits as _credits   # logicpacks credits / ai: managed keys (a token per pack, metered on your credits)
    _credits.add_parsers(sub)
    from . import accesskeys as _accesskeys   # lp access-keys: managed keys on logicpacks.io/access (`lp keys` is the vault overlay)
    _accesskeys.add_parsers(sub)
    from . import agent as _agent   # lp agent: a light multi-turn agent on the user's LogicPacks AI tokens
    _agent.add_parsers(sub)
    from . import lab as _lab   # lp lab setup|check <lesson>: course labs (scripts from logicpacks.io/labs)
    _lab.add_parsers(sub)
    _add_recipient_parsers(sub)
    from . import remix as _remix
    _remix.add_parsers(sub)   # remix <github.com/o/r> (Edit this app: fork, clone, pack on mocks, credit) + edit-button
    _invite.hook_offboard(sub)   # one `offboard`: invited contributors (GitHub) and, when present, LogicPacks @handles
    return p


def _add_recipient_parsers(sub):
    """Super Skills, local stateful mocks, `open`/`up`/`down` and `share-repo` (no account on this path). Registered last and
    only when the name is free, so another module that already owns a command name keeps it."""
    from . import superskills, open as _open, sharerepo
    from .mock import cli as _mock_cli
    for mod in (superskills, _mock_cli, _open, sharerepo):
        mod.add_parsers(sub)


def lp_first_on_path():
    """Children of lp (routes, checks, workflow steps, MCP runs) that call `lp` or `logicpacks` must get THIS lp, not
    macOS/CUPS /usr/bin/lp (the printer) or an older copy: a small shim dir goes first on PATH for everything lp starts."""
    from . import util
    from .keyd import lp_command
    d = util.path("shim-bin")
    cmd = lp_command()
    enc = util.CMD_ENCODING if util.IS_WIN else "utf-8"   # cmd.exe reads .cmd files in the OEM code page
    os.makedirs(d, exist_ok=True)
    for name in ("lp", "logicpacks"):
        if util.IS_WIN:
            f, body = os.path.join(d, name + ".cmd"), "@echo off\r\n%s %%*\r\n" % " ".join('"%s"' % c for c in cmd)
        else:
            f = os.path.join(d, name)
            body = "#!/bin/sh\nexec %s \"$@\"\n" % " ".join("'%s'" % c.replace("'", "'\\''") for c in cmd)
        try:
            with open(f, encoding=enc) as fh:
                same = fh.read() == body
        except OSError:
            same = False
        if not same:
            with open(f + ".tmp", "w", newline="", encoding=enc, errors="replace") as fh:
                fh.write(body)
            os.chmod(f + ".tmp", 0o755)
            os.replace(f + ".tmp", f)
    parts = [x for x in os.environ.get("PATH", "").split(os.pathsep) if x and x != d]
    os.environ["PATH"] = os.pathsep.join([d] + parts)


def _utf8_streams():
    """Windows: a pipe (an agent, an IDE chat, CI) gets the ANSI code page by default, so a non-ASCII character in a pack
    name or a message would crash the print. Write UTF-8 to pipes and replace what a console cannot show."""
    from . import util
    if not util.IS_WIN:
        return
    for s in (sys.stdout, sys.stderr):
        try:
            if s.isatty():
                s.reconfigure(errors="replace")
            else:
                s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _offer_agent():
    """Bare `lp` in a terminal: offer the agent (never in scripts, pipes or CI)."""
    try:
        if os.environ.get("LP_NO_AGENT_OFFER") or os.environ.get("CI") or not (sys.stdin.isatty() and sys.stdout.isatty()):
            return False
        ans = input("\nStart lp agent here, an AI that can use these commands for you? [y/N] ")
    except (EOFError, KeyboardInterrupt, OSError):
        return False
    return ans.strip().lower() in ("y", "yes")


KEYS_SUB = ("status", "host", "managed", "cap", "caps")


def _machine_env(path="/etc/lpm/env"):
    """Inside a LogicPacks machine: LPD_TOKEN, LP_MACHINE and LP_HANDLE from the machine's own env file when this shell
    did not load it (a terminal that is not a login shell, e.g. the Workspace's integrated terminal)."""
    if os.environ.get("LPD_TOKEN") or not os.path.isfile(path):
        return
    try:
        for line in open(path):
            k, _, v = line.strip().replace("export ", "", 1).partition("=")
            if k in ("LPD_TOKEN", "LP_MACHINE", "LP_HANDLE") and v:
                os.environ.setdefault(k, v.strip().strip("'\""))
    except OSError:
        pass


def main(argv=None):
    _utf8_streams()
    _machine_env()
    av = list(sys.argv[1:] if argv is None else argv)
    if av and av[0] == "ssh":   # lp ssh (lp/sshcmd.py): its own small parser; ssh starts `lp ssh --proxy` once per connection
        from . import sshcmd
        try:
            return sshcmd.main(av[1:]) or 0
        except KeyboardInterrupt:
            return 130
    if av and av[0] == "keyhost":   # server side of the managed key host (sealer, router); not for owners
        from . import managed
        return managed.cmd_keyhost(av[1:])
    if len(av) >= 2 and av[0] == "keys" and av[1] in KEYS_SUB:
        # lp keys status | host | managed | cap | caps (lp/keyhostcmds.py): where keys are served from, and spend caps
        from . import keyhostcmds
        from .util import LpError
        try:
            return keyhostcmds.dispatch(av[1:]) or 0
        except LpError as e:
            if os.environ.get("LP_DEBUG"):
                raise
            sys.stderr.write("lp: %s\n" % e)
            return e.code
        except KeyboardInterrupt:
            return 130
    p = build_parser()
    a = p.parse_args(argv)
    if not getattr(a, "fn", None):
        p.print_help()
        if not av and _offer_agent():
            a = p.parse_args(["agent"])
        else:
            return 2
    if a.cmd not in ("self-update", "keyd", "run", "mcp") and not os.environ.get("LP_NO_UPDATE_CHECK"):
        try:
            from . import selfupdate
            selfupdate.maybe_notify()
        except Exception:
            pass
    if a.cmd not in ("keyd", "invites", "invite", "login", "device", "mcp") and not os.environ.get("LP_NO_NOTICES"):
        try:
            from . import simple
            n = simple.pending_notice()
            if n:
                sys.stderr.write("lp: %s\n" % n)
        except Exception:
            pass
    try:
        lp_first_on_path()
    except Exception:
        pass
    try:
        return a.fn(a) or 0
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # user-facing errors without tracebacks
        if os.environ.get("LP_DEBUG"):
            raise
        from .util import LpError
        if isinstance(e, LpError):
            sys.stderr.write("lp: %s\n" % e)
            return e.code
        raise
