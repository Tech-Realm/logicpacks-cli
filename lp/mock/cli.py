"""`logicpacks mock ...` commands."""
import json
import os
import sys

from .. import util
from ..util import LpError


def _root(a):
    from .. import superskills
    return superskills.find_root(getattr(a, "path", ".") or ".")


def _out(a, obj, text):
    if getattr(a, "json", False):
        print(json.dumps(obj, indent=2, default=str))
    else:
        print(text)


def cmd_mock(a):
    from . import manage
    root = _root(a)
    c = a.mock_cmd
    if c == "serve":
        from . import server
        server.serve(root, a.port or 0)
        return 0
    if c == "up":
        cfg = manage.up(root, a.port or 0)
        mocked = [s for s in manage.services(root) if s["provider"] in ("stripe", "openai", "resend", "sendgrid", "generic")]
        env = manage.env_for(root, cfg, mocked)
        manage.write_env_lp(root, env)
        _out(a, {"url": "http://127.0.0.1:%d" % cfg["port"], "env_lp": manage.env_lp_path(root), "services": [s["provider"] for s in mocked]},
             "mocks up on http://127.0.0.1:%d (%s); mock keys + base URLs in .logicpacks/.env.lp; outbox /_lp/mail"
             % (cfg["port"], ", ".join(s["provider"] for s in mocked) or "generic"))
        return 0
    if c == "down":
        manage.down(root)
        print("mocks stopped (state kept in .logicpacks/.mock/state.db)")
        return 0
    if c == "reset":
        r = manage.reset(root, app_seed=not a.mocks_only)
        _out(a, r, "mocks reset to the seed (%d objects)%s" % (r["mock_objects"], (" and app data re-seeded (`%s`)" % r["app_seed"]) if r["app_seed"] else ""))
        return 0
    if c == "seed":
        cfg = manage.running(root)
        n = manage.control(cfg, "POST", "/_lp/seed")["seeded"] if cfg else 0
        app = manage.run_app_seed(root) if not a.mocks_only else None
        _out(a, {"mock_objects": n, "app_seed": app}, "seeded %d mock objects%s" % (n, (" and ran `%s`" % app) if app else ""))
        return 0
    if c == "tick":
        cfg = manage.running(root)
        if not cfg:
            raise LpError("mocks are not running (logicpacks mock up)")
        r = manage.control(cfg, "POST", "/_lp/tick")
        _out(a, r, "advanced %d object(s) (pending refunds settle, due subscriptions renew)" % r["advanced"])
        return 0
    if c == "state":
        cfg = manage.running(root)
        if cfg:
            st = manage.control(cfg, "GET", "/_lp/state" + ("?full=1" if a.full else ""))
            st["running"] = True
        else:
            s = manage.store(root)
            st = {"running": False, "counts": s.counts()}
            if a.full:
                st["objects"] = s.dump()
        if a.json or a.full:
            print(json.dumps(st, indent=2))
        else:
            print("mocks %s" % ("running on http://127.0.0.1:%d" % cfg["port"] if cfg else "stopped"))
            for ns, kinds in sorted(st.get("counts", {}).items()):
                print("  %-8s %s" % (ns, ", ".join("%s %d" % kv for kv in sorted(kinds.items()))))
        return 0
    if c == "logs":
        s = manage.store(root)
        rows = s.logs(a.n)
        if a.json:
            print(json.dumps(rows, indent=2))
        else:
            import time
            for r in rows:
                print("%s %s %s %s %s %dms" % (time.strftime("%H:%M:%S", time.localtime(r["ts"])), r["method"], r["ns"], r["path"], r["status"], r["ms"]))
        return 0
    if c == "wire":
        cfg = manage.up(root)
        mocked = manage.services(root)
        r = manage.wire_branch(root, cfg, mocked)
        _out(a, r, "on local branch lp/mocks (hosts rewritten in %d file(s)); undo: logicpacks mock unwire" % len(r["changed"]))
        return 0
    if c == "unwire":
        r = manage.unwire(root, force=a.force)
        _out(a, r, "unwired: %s" % ("; ".join(x for x in (".env.lp removed" if r["env_lp"] else "", r["branch"] or "") if x) or "nothing to undo"))
        return 0
    raise LpError("usage: logicpacks mock up|down|reset|seed|state|logs|tick|wire|unwire")


def cmd_mock_any(a):
    """One `mock` command for both mock servers: `mock serve` without --path is the repo mock server (lp/mockserver.py,
    used by lp-mock.sh and `lp run --mock`); everything else is the per-project mocks below."""
    if a.mock_cmd == "serve" and not a.path:
        from .. import mockserver
        a.action, a.port = "serve", a.port or 4010
        return mockserver.cmd_mock(a)
    a.path = a.path or "."
    a.port = a.port or 0
    return cmd_mock(a)


def add_parsers(sub):
    if "mock" in sub.choices:
        return
    x = sub.add_parser("mock", help="local STATEFUL mocks (Stripe, OpenAI, email, generic REST): up | down | reset | seed | state | "
                                    "logs | tick | wire | unwire")
    x.add_argument("mock_cmd", choices=["up", "down", "reset", "seed", "state", "logs", "tick", "wire", "unwire", "serve"])
    x.add_argument("--path", default=".", help="project folder (default: here)")
    x.add_argument("--port", type=int, default=0)
    x.add_argument("--full", action="store_true", help="state: every object")
    x.add_argument("--mocks-only", action="store_true", help="reset/seed: leave the app's own DB alone")
    x.add_argument("--force", action="store_true")
    x.add_argument("-n", type=int, default=50)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_mock)
