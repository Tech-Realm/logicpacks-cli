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


class _Dummy:
    """Stands in for every parser the command being run does not need (lazy build): any call, attribute or item is itself,
    iteration is empty. Building all ~300 argparse parsers and importing every command module cost 0.1 s on a laptop and
    over a second on a small workspace, for every command."""
    def __getattr__(self, k):
        return self

    def __call__(self, *a, **k):
        return self

    def __getitem__(self, k):
        return self

    def __setitem__(self, k, v):
        pass

    def __iter__(self):
        return iter(())

    def __contains__(self, k):
        return False


_DUMMY = _Dummy()


class _Sub:
    """The top-level subparsers action, building real parsers only for the wanted command names (want=None: all)."""
    def __init__(self, real, want):
        self._real, self._want = real, want

    def add_parser(self, name, **kw):
        if self._want is None or name in self._want or any(x in self._want for x in kw.get("aliases") or ()):
            return self._real.add_parser(name, **kw)
        return _DUMMY

    def __getattr__(self, k):
        return getattr(self._real, k)


def _index():
    try:
        from . import cmdindex
        return cmdindex
    except ImportError:
        return None


DESCRIPTION = "LogicPacks: workspaces, AI, deploys, GPUs, packs and sealed keys for you and your AI agents."


def build_parser(want=None, _record=None):
    """The lp parser. want: a set of top-level command names; only those get real parsers and only the modules that
    register them are imported (lp/cmdindex.py, made by scripts/gen_cmdindex.py, says which module registers what).
    _record: a dict the index generator fills with {registrar: [names it added]}."""
    p = argparse.ArgumentParser(prog=_prog(), description=DESCRIPTION)
    p.add_argument("--version", action="version", version="lp " + __version__)
    real = p.add_subparsers(dest="cmd")
    sub = _Sub(real, set(want) if want is not None else None)
    idx = _index() if want is not None else None

    def needed(key, touches=()):
        if want is None:
            return True
        names = (idx.MODS.get(key) if idx else None)
        if names is None:   # a registrar the index does not know (stale index): build it
            return True
        return bool((set(names) | set(touches)) & sub._want)

    def reg(key, call, touches=()):
        if not needed(key, touches):
            return
        before = set(real.choices)
        call()
        if _record is not None:
            _record.setdefault(key, []).extend(n for n in real.choices if n not in before)

    reg("mcp", lambda: __import__("lp.mcp", fromlist=["x"]).add_parser(sub))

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
    reg("org", lambda: __import__("lp.org", fromlist=["x"]).add_parsers(sub, psub), touches=("pack",))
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
    x.add_argument("--check", action="store_true", help="only say whether a newer lp is out; change nothing")
    x.add_argument("--force", action="store_true", help="install the latest even when this lp is already that version")
    x.set_defaults(fn=_lazy("selfupdate", "cmd_self_update"))
    # `lp machine add|rm <name>` (route machine names, routes.cmd_machine) lives in lp/machine/cli.py with the compute layer

    # keys
    k = sub.add_parser("key", help="add / ls / kill keys in the local vault")
    ks = k.add_subparsers(dest="kcmd")
    x = ks.add_parser("add", help="store a key (value from stdin or a hidden prompt, never argv)")
    x.add_argument("name", help="env-style UPPER_SNAKE name, e.g. OPENAI_API_KEY")
    x.add_argument("value", nargs="?", help=argparse.SUPPRESS)       # refused, never echoed (keycmds.key_add)
    x.add_argument("--stdin", action="store_true", help="read the value from stdin (as lp keys own add; piped input is read anyway)")
    x.add_argument("--provider")
    x.add_argument("--hosts", help="comma-separated hosts the key may be sent to (e.g. api.openai.com,*.openai.com)")
    x.add_argument("--packs", help="comma-separated packs allowed to use it (default: any). Each is stored as space/pack: "
                   "a bare name, @handle/pack or folder path is resolved to the one local pack it names, so the key "
                   "works however lp run names that pack and never for a same-named pack from another space")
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
    x.add_argument("--packs", help="comma-separated packs, stored as space/pack (see lp key add --help)")
    x.add_argument("--rate", type=int)
    x.add_argument("--header", help="header(s) the key goes in besides Authorization, for sandboxed people (e.g. x-api-key)")
    x.add_argument("--query", help="query parameter(s) the key goes in, for sandboxed people (e.g. key)")
    x.set_defaults(fn=_lazy("keycmds", "key_policy"))

    _ovc = None
    if needed("overlaycmds", touches=("key", "keys")):
        from . import overlaycmds as _ovc
        _ovc.add_key_give(ks)
    x = sub.add_parser("keys", help="agent overlay: which keys each space/pack can use (masked); `keys rules`: the rule names "
                                    "that apply to you on keys shared with you; also `keys own` (your own provider keys), `keys status`, `keys host install user@host`, "
                                     "`keys managed on KEY`, `keys cap KEY @who --usd 5`")
    # status/host/managed/cap/caps run before argparse (main(), lp/keyhostcmds.py); listed here so usage and errors name them
    x.add_argument("action", nargs="?", choices=["rules"] + list(KEYS_SUB) + list(KEYS_MORE))
    x.add_argument("--json", action="store_true")
    x.add_argument("--pack")
    x.set_defaults(fn=_keys_cmd)
    if _ovc is not None:
        reg("overlaycmds", lambda: _ovc.add_parsers(sub), touches=("key", "keys"))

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
    x.add_argument("--ttl", help="keys only: how long the grant lasts after acceptance (30m, 12h, 7d; default 7d)")
    x.add_argument("--notify", help="also post the invite to this channel")
    x.set_defaults(fn=_lazy("simple", "cmd_share"))
    x = sub.add_parser("unshare", help="remove @someone's access to a space, pack or key (immediate)")
    x.add_argument("name")
    x.add_argument("user")
    x.set_defaults(fn=_lazy("simple", "cmd_unshare"))
    x = sub.add_parser("invites", help="pending invites for you (and ones you sent)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("simple", "cmd_invites"))
    reg("invite", lambda: __import__("lp.invite", fromlist=["x"]).add_parsers(sub))   # invite <github-user> (one step) + invite accept|reject|cancel <id>, offboard, access verify
    x = sub.add_parser("push", help="make this folder a pack (if needed), check it, and push it to your space")
    x.add_argument("path", nargs="?", default=".")
    x.add_argument("--space", help="space id (default: your private @handle/packs)")
    x.add_argument("--new-space", action="store_true", help="make --space as a new space even when its id is close to one of yours")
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
    for m in ("ledger", "prefs", "skills"):
        reg(m, lambda m=m: __import__("lp." + m, fromlist=["x"]).add_parsers(sub))
    reg("uninstall", lambda: __import__("lp.uninstall", fromlist=["x"]).add_parser(sub))
    # handles, space roles, links, join (no account), offboard, usage
    reg("identity", lambda: __import__("lp.identity", fromlist=["x"]).add_parsers(sub, scs, psub), touches=("space", "pack"))
    x = sub.add_parser("device", help="approve another machine's pack-registry signing key: lp device approve <code> (an `lp login` "
                                      "code is approved in the browser instead); lp device forget [~id] deletes this machine's "
                                      "no-account device principal")
    x.add_argument("action", choices=["approve", "forget"])
    x.add_argument("code", nargs="?")
    x.set_defaults(fn=_lazy("identity", "cmd_device"))
    # repo packs (.logicpacks/ in a code repo)
    reg("repo", lambda: __import__("lp.repo", fromlist=["x"]).add_parsers(sub))
    reg("guard", lambda: __import__("lp.guard", fromlist=["x"]).add_parser(sub))
    reg("contrib", lambda: __import__("lp.contrib", fromlist=["x"]).add_parser(sub))
    x = sub.add_parser("admin", help="registry admin: approve public spaces; give @handle <usd> (credits, the person rebalances); event-code [--rotate]")
    x.add_argument("action", choices=["approve", "unlist", "give", "event-code"])
    x.add_argument("space", nargs="?", help="the space (approve/unlist) or @handle (give)")
    x.add_argument("--rotate", action="store_true", help="event-code: stop the current code and make a new one")
    x.add_argument("--uses", type=int, help="event-code --rotate: how many people (default: as before, else 100)")
    x.add_argument("--days", type=int, help="event-code --rotate: how long it works (default: as before, else 14)")
    x.add_argument("amount", nargs="?", help="give: dollars, e.g. 3")
    x.add_argument("--note", default="")
    x.add_argument("--yes", action="store_true", help="give: confirm above $20 for this person")
    x.set_defaults(fn=_lazy("keycmds", "admin"))
    x = sub.add_parser("revoke", help="revoke grants for a key (all, or --from a user)")
    x.add_argument("name")
    x.add_argument("--from", dest="frm")
    x.set_defaults(fn=_lazy("keycmds", "revoke"))
    x = sub.add_parser("grants", help="key grants: vault keys you lent (lp key give, lp share) or were lent; credit grants are on logicpacks.io/access")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_lazy("keycmds", "grants"))
    x = sub.add_parser("login", help="sign in to LogicPacks in the browser; this computer gets its own key (deploy, agent, MCP, CI). "
                                     "--handle NAME: the pack-registry signing key instead")
    x.add_argument("--handle", help="pack registry: pick your @handle and register this computer's signing key (publishing packs)")
    x.add_argument("--registry", help="the pack registry to use (a URL; default https://api.logicpacks.io)")
    x.add_argument("--no-browser", action="store_true", help="print the link only (SSH sessions, servers)")
    x.add_argument("--start", action="store_true", help="for agents: print the link and code as JSON, then run --finish")
    x.add_argument("--finish", action="store_true", help="for agents: wait for the approval started with --start")
    x.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    x.add_argument("--json", action="store_true", help="one JSON object on stdout (errors too: {\"ok\": false, \"error\": ...})")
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
    reg("machine", lambda: __import__("lp.machine.cli", fromlist=["x"]).add_parser(sub))  # lp workspace / machine, lp/machine/
    x = sub.add_parser("doctor", help="check install, vault, keyd, registry, cloudflared")
    x.add_argument("--json", action="store_true", help="the checks as JSON: {ok, checks: [{check, ok, detail}]}")
    x.set_defaults(fn=_lazy("doctor", "cmd_doctor"))
    # stats: local agent token totals; deploy: LogicPacks Deploy; cflogin: lp cloudflare (the user's own Cloudflare);
    # gpu: prices, grants, launches; credits: credits / ai (managed keys); accesskeys: lp access-keys; agent: lp agent;
    # lab: course labs
    for m in ("stats", "deploy", "cflogin", "gpu", "credits", "accesskeys", "agent", "lab"):
        reg(m, lambda m=m: __import__("lp." + m, fromlist=["x"]).add_parsers(sub))
    # the web's features from the terminal (docs/parity/README.md): Creative Studio, chat, models, billing, settings, the bell, zones
    for m in ("studio", "chatcmd", "models", "billing", "settings", "notifs", "zones", "plan"):
        reg(m, lambda m=m: __import__("lp." + m, fromlist=["x"]).add_parsers(sub))
    reg("wsweb", lambda: __import__("lp.wsweb", fromlist=["x"]).add_top(sub))   # lp beta
    # Super Skills, local mocks, open/up/down, share-repo: registered last and only when the name is free
    for m in ("superskills", "mock.cli", "open", "sharerepo"):
        reg(m, lambda m=m: __import__("lp." + m, fromlist=["x"]).add_parsers(sub))
    reg("remix", lambda: __import__("lp.remix", fromlist=["x"]).add_parsers(sub))   # remix + edit-button
    if want is None or "offboard" in sub._want:   # one `offboard`: invited contributors (GitHub) and LogicPacks @handles
        __import__("lp.invite", fromlist=["x"]).hook_offboard(sub)
    p.__class__ = _Top      # unknown options get the subcommand's usage (a subclass: parse_args only)
    return p


class _Top(argparse.ArgumentParser):
    """The top-level parser. An option the subcommand does not know is refused with that subcommand's usage: the top-level usage of a
    parser built for one command read "usage: logicpacks [-h] [--version] {gpu} ...", as if gpu were the only command
    (r5-gpu-wrong-subcommand-usage)."""
    def parse_args(self, args=None, namespace=None):
        a, extra = self.parse_known_args(args, namespace)
        if extra:
            words = list(sys.argv[1:] if args is None else args)
            (_deepest(self, words) or self).error("unrecognized arguments: %s" % " ".join(extra))
        return a


def _deepest(p, words):
    """The innermost subparser the words name (gpu, then prices), or None."""
    hit = None
    for w in words:
        acts = [x for x in p._actions if isinstance(x, argparse._SubParsersAction)]
        nxt = acts[0].choices.get(w) if acts else None
        if nxt is not None:
            p = hit = nxt
    return hit


def lp_first_on_path():
    """Children of lp (routes, checks, workflow steps, MCP runs) that call `lp` or `logicpacks` must get THIS lp, not
    macOS/CUPS /usr/bin/lp (the printer) or an older copy: a small shim dir goes first on PATH for everything lp starts."""
    from . import util
    d = util.path("shim-bin")
    cmd = util.lp_command()   # not lp.keyd: importing keyd (1,600 lines) for this cost every command time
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
KEYS_MORE = ("own",)      # `lp keys own ...` runs before argparse (_early); listed so help and usage name it (r3-keys-keys-help-own-exit-codes)


def _early(av):
    """Commands that live under an older command's name: `lp keys own`, `lp invite codes`, `lp invite redeem`."""
    if len(av) >= 2 and av[:2] == ["keys", "own"]:
        from . import ownkeys
        return ownkeys.main
    if len(av) >= 2 and av[0] == "invite" and av[1] in ("codes", "redeem"):
        from . import accesscodes
        return accesscodes.main
    return None


def _keys_cmd(a):
    if a.action == "rules":
        from . import overlaycmds
        return overlaycmds.cmd_keys_rules(a)
    if a.action == "own":      # lp keys --json own
        from . import ownkeys
        return ownkeys.main(["ls"] + (["--json"] if a.json else []))
    if a.action in KEYS_SUB:   # reached only with options before the action (lp keys --json status)
        from . import keyhostcmds
        return keyhostcmds.dispatch([a.action] + (["--json"] if a.json else []))
    return _lazy("keycmds", "keys_overlay")(a)


# lpc-posix-ok: hosted-workspace env file, read only when it exists (absent on laptops)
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


def _top_parser(idx):
    """The top-level parser with one empty stub per command (help lines from lp/cmdindex.py): prints the same `lp --help`."""
    p = argparse.ArgumentParser(prog=_prog(), description=DESCRIPTION)
    p.add_argument("--version", action="version", version="lp " + __version__)
    sub = p.add_subparsers(dest="cmd")
    for name, aliases, h, listed in idx.TOP:
        kw = {"aliases": aliases} if aliases else {}
        if listed:
            kw["help"] = h
        sub.add_parser(name, add_help=False, **kw)
    return p


def _parser_for(av, idx):
    """Only the parser of the command being run (all of them when the command is unknown, for argparse's own error)."""
    word = av[0] if av and not av[0].startswith("-") else None
    if idx is None or not word or os.environ.get("LP_FULL_PARSER"):
        return build_parser()
    known = {n for name, aliases, _, _ in idx.TOP for n in [name] + list(aliases)}
    if word not in known:
        return build_parser()
    p = build_parser(want={word})
    if word not in p._subparsers._group_actions[0].choices:   # stale index: build everything
        return build_parser()
    return p


def _unknown_command(word, idx):
    """`lp <typo>`: one short line with the closest commands, not argparse's usage + every command listed twice. None when known."""
    if idx is None or not word or word.startswith("-") or os.environ.get("LP_FULL_PARSER"):
        return None
    known = [n for name, aliases, _, listed in idx.TOP if listed for n in [name] + list(aliases)]
    if word in known or word in {n for name, aliases, _, _ in idx.TOP for n in [name] + list(aliases)}:
        return None
    import difflib
    first = word.split()[0] if word.split() else word
    if first != word and first in known:      # lp 'stats board' (one quoted word): the words were meant apart
        hint = "did you mean: %s %s" % (_prog(), word)
    else:
        near = difflib.get_close_matches(word, known, n=3, cutoff=0.6)
        hint = ("did you mean: %s?" % " or ".join("%s %s" % (_prog(), n) for n in near)) if near else ""
    return "lp: unknown command '%s'%s. %s --help lists the commands." % (word, (": " + hint) if hint else "", _prog())


def _prog():
    from . import util
    return util.cmd_name()      # "usage: logicpacks ..." when that is the command that works here


class _CmdNames:
    """stdout/stderr that write each command to type as cmd_name() (`logicpacks ...` where `lp` is the printer)."""
    def __init__(self, s, err):
        self._s, self._err = s, err

    def write(self, text):
        from . import util
        text = util.say_cmd(text)
        if self._err and text.startswith("lp: "):     # "lp: <error>": the name that was typed
            text = "logicpacks: " + text[4:]
        return self._s.write(text)

    def __getattr__(self, k):
        return getattr(self._s, k)


def _name_streams(av):
    from . import util
    if av[:1] in (["run"], ["keyd"], ["ssh"], ["keyhost"]) or util.cmd_name() == "lp":   # run: the command's own output, as is
        return
    if not isinstance(sys.stdout, _CmdNames):
        sys.stdout = _CmdNames(sys.stdout, False)
    if not isinstance(sys.stderr, _CmdNames):
        sys.stderr = _CmdNames(sys.stderr, True)


def _safe_err(e):
    """An error's text as printed: whatever a server or provider put in it, no terminal escapes (lp/util.py term_safe)."""
    from .util import term_safe
    return term_safe(e, lines=True)


def main(argv=None):
    from .lpc.out import fix_nul_stdin
    fix_nul_stdin()           # Windows: stdin from NUL is not a TTY (else prompts wait on a console nobody types into)
    _utf8_streams()
    _machine_env()
    av = list(sys.argv[1:] if argv is None else argv)
    if av[:1] == ["lpc"]:   # `logicpacks lpc ...` = `lpc ...`, for when the CUPS /usr/sbin/lpc shadows it (lp/lpc/clash.py)
        from .lpc.main import main as lpc_main
        return lpc_main(av[1:])
    try:
        _name_streams(av)     # before lp_first_on_path() puts lp's own shim first on PATH
    except Exception:
        pass
    if av and av[0] == "ssh":   # lp ssh (lp/sshcmd.py): its own small parser; ssh starts `lp ssh --proxy` once per connection
        from . import sshcmd
        try:
            return sshcmd.main(av[1:]) or 0
        except KeyboardInterrupt:
            return 130
    if av[:1] == ["agent"] and "--tui" in av:   # lp agent --tui (lp/tui.py): the first frame before any network module is imported
        from . import tui
        try:
            return tui.main(av[1:]) or 0
        except KeyboardInterrupt:
            return 130
    if av and av[0] == "keyhost":   # server side of the managed key host (sealer, router); not for owners
        from . import managed
        return managed.cmd_keyhost(av[1:])
    early = _early(av)
    if early:   # lp keys own ... (lp/ownkeys.py), lp invite codes|redeem ... (lp/accesscodes.py): their own small parsers
        from .util import LpError
        try:
            return early(av[2:] if av[0] == "keys" else av[1:]) or 0
        except LpError as e:
            if os.environ.get("LP_DEBUG"):
                raise
            sys.stderr.write("lp: %s\n" % _safe_err(e))
            return e.code
        except KeyboardInterrupt:
            return 130
    if len(av) >= 2 and av[0] == "keys" and av[1] in KEYS_SUB:
        # lp keys status | host | managed | cap | caps (lp/keyhostcmds.py): where keys are served from, and spend caps
        from . import keyhostcmds
        from .util import LpError
        try:
            return keyhostcmds.dispatch(av[1:]) or 0
        except LpError as e:
            if os.environ.get("LP_DEBUG"):
                raise
            sys.stderr.write("lp: %s\n" % _safe_err(e))
            return e.code
        except KeyboardInterrupt:
            return 130
    if av == ["--version"]:   # no parser at all (argparse's version action: stdout, exit 0)
        sys.stdout.write("lp %s\n" % __version__)
        sys.stdout.flush()
        raise SystemExit(0)
    idx = _index()
    if idx is not None and (not av or av in (["-h"], ["--help"])):
        top = _top_parser(idx)   # `lp --help` from the index: same text, no command module imported
        if av:
            top.parse_args(av)   # prints the help and exits 0, as before
        top.print_help()
        if not _offer_agent():
            return 2
        p = build_parser(want={"agent"})
        a = p.parse_args(["agent"])
    else:
        bad = _unknown_command(av[0], idx) if av else None
        if bad:
            sys.stderr.write(bad + "\n")
            return 2
        p = _parser_for(av, idx)
        a = p.parse_args(argv)
        if not getattr(a, "fn", None) and getattr(a, "cmd", None):     # `lp docs` alone: that command's own help, not all of lp's
            try:
                p._subparsers._group_actions[0].choices[a.cmd].print_help()
                return 2
            except (AttributeError, KeyError, IndexError):
                pass
        if not getattr(a, "fn", None):
            (_top_parser(idx) if idx is not None else p).print_help()
            if not av and _offer_agent():
                a = build_parser(want={"agent"}).parse_args(["agent"])
            else:
                return 2
    from . import notices
    if a.cmd not in ("self-update", "keyd", "run", "mcp") and not os.environ.get("LP_NO_UPDATE_CHECK"):
        try:
            notices.update()   # the line from the last check; the daily check itself runs in the background
        except Exception:
            pass
    if a.cmd not in ("keyd", "invites", "invite", "accept", "login", "device", "mcp") and not os.environ.get("LP_NO_NOTICES"):
        try:
            notices.invites()   # cached count; refreshed in the background at most once an hour
        except Exception:
            pass
    try:
        return _run(a)
    finally:
        notices.finish()


def _run(a):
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
            sys.stderr.write("lp: %s\n" % _safe_err(e))
            return e.code
        raise
