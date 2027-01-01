"""LogicPacks Deploy from Python: the same code paths as `lp deploy` (it runs lp's own deploy functions in this process).

    d = lpc.deploy("myapp/")                 # frontend + backend, one URL; build lines stream in the notebook
    d.url, d.preview_url, d.status
    lpc.deploy.ls(); lpc.deploy.status("myapp"); lpc.deploy.logs("myapp", follow=True)
    lpc.deploy.rollback("myapp"); lpc.deploy.stop("myapp"); lpc.deploy.start("myapp"); lpc.deploy.delete("myapp", yes=True)
    lpc.deploy.env.set("myapp", API_TOKEN=...); lpc.deploy.env.ls("myapp")   # names only, never values
    lpc.deploy.domain.add("myapp", "app.example.com"); lpc.deploy.domain.ls("myapp")
    lpc.deploy.stats("myapp")

lpc's way (local-first, `lpc deploy`): target="cloudflare" puts the frontend on YOUR Cloudflare Pages with your own wrangler sign-in
(`lp cloudflare login`); nothing goes through LogicPacks. target=None picks LogicPacks Deploy when the LogicPacks API answers and you
are signed in, else your Cloudflare.

    d = lpc.deploy("site/", target="cloudflare")      # d.url, d.target

Backends use compute credits while awake (1 credit an hour at the smallest size; sleeping is free). dry_run=True shows what would
be deployed and its size, and uploads nothing.
"""
import os
import sys
import tempfile
import time
import types

from ._base import Error, Info, Table, mocked, notebook, run_cli

__all__ = ["deploy", "ls", "status", "logs", "rollback", "stop", "start", "delete", "env", "domain", "stats", "Deploy", "Tunnel"]
SIZES = {"small": 1, "medium": 2, "large": 4}      # credits an hour while awake (lp deploy --help)


def _m():
    from . import _mock
    return _mock


class Deploy(Info):
    """One deploy: .app, .url (production or the branch's preview), .preview_url (for a branch that is not main), .status,
    .frontend, .backend (lp deploy's own result)."""

    def __repr__(self):
        return "<Deploy %s: %s %s>" % (self.get("app"), self.get("status"), self.get("url"))


def _live_log():
    if not notebook():
        return lambda line: (sys.stdout.write(line + "\n"), sys.stdout.flush())
    from IPython.display import display
    try:
        import ipywidgets as W
        out = W.Output(layout={"max_height": "260px", "overflow": "auto", "border": "1px solid #ddd"})
        display(out)

        def w(line):
            with out:
                print(line)
        return w
    except ImportError:
        return lambda line: print(line)


def _hook(fn):
    from lp import deploy as D
    old = D.OUT.get("log")
    D.OUT["log"] = fn
    return old


class Tunnel(Deploy):
    """A deploy whose backend runs here, through lp's tunnel: .url, .logs(), .stop()."""

    def logs(self):
        h = self.get("_handle")
        return h.logs() if h is not None else ""

    def stop(self):
        h = self.get("_handle")
        if h is not None:
            h.stop()
        self["status"] = "stopped"
        return self

    def __repr__(self):
        return "<Deploy %s (tunnel): %s %s>" % (self.get("app"), self.get("status"), self.get("url"))


def _tunnel(path, app, branch, port, start, install):
    if mocked():
        return _m().dep_tunnel(path, app, port)
    try:
        from lp import tunnel as T
    except ImportError:
        from ._base import NeedsLp
        raise NeedsLp("tunnel mode needs a newer lp (`lp deploy --tunnel`): pip install -U logicpacks") from None
    from ._base import lp_call
    h = lp_call(T.open, path, port=port, start=start, install=install, app=app, branch=branch)
    return Tunnel(app=getattr(h, "app", app), url=getattr(h, "url", None), status="live", _handle=h)


def _target(target, hosted_only):
    from . import _lpc
    t = (target or "auto").lower()
    if t not in ("auto", "logicpacks", "cloudflare"):
        raise Error('target is "logicpacks" (LogicPacks Deploy), "cloudflare" (your own Cloudflare) or None (pick)')
    if t != "auto":
        return t
    if hosted_only:
        return "logicpacks"
    return "logicpacks" if _lpc.credits_on("deploy") else "cloudflare"


def _cloudflare(path, app, branch, quiet):
    from . import _lpc
    root = os.path.abspath(path)
    f = _lpc.impl("deploy", "deploy")
    if f:
        d = f(root, app=app, target="cloudflare")
        return Deploy(dict(d, status=d.get("status") or "live", target=d.get("target") or "cloudflare"))
    from ._adapters import ship_deploy
    r = ship_deploy(root, app, branch)                   # M6's lpc deploy (lp/ship.py: Pages and Workers) when it is in this package
    if r is not None:
        return Deploy(app=r.get("project") or r.get("worker") or app, branch=branch, url=r.get("url"), status="live", target="cloudflare",
                      kind=r.get("kind"), verified=r.get("verified"), domain_url=r.get("domain_url"))
    from lp import deploy as D
    fe, be = D.detect(root)
    if be:
        raise _lpc.not_yet("deploy", "A backend on your own Cloudflare (Workers)")
    if not fe:
        raise Error("nothing to deploy found in %s: a frontend (Vite / static / Next static export) goes on your Cloudflare Pages" % path)
    if mocked():
        return _m().dep_cloudflare(root, app, branch, quiet)
    argv = ["deploy", "--json", "--path", root, "--cloudflare", "--frontend-only"]
    for flag, v in (("--app", app), ("--branch", branch)):
        if v:
            argv += [flag, v]
    old = _hook(None if quiet else _live_log())
    try:
        _, _, objs = run_cli(argv)
    finally:
        _hook(old)
    r = next((o for o in reversed(objs) if isinstance(o, dict) and o.get("app") and "frontend" in o), None)
    if not r:
        raise Error("lp deploy --cloudflare gave no result")
    f = r.get("frontend") or {}
    return Deploy(app=r["app"], branch=r.get("branch"), url=f.get("url"), preview_url=None if r.get("production") else f.get("url"),
                  production=r.get("production"), status="live", frontend=f or None, backend=None, target="cloudflare")


def deploy(path=".", app=None, branch=None, frontend_only=False, backend_only=False, env=None, size=None, always_on=None, start=None,
           dry_run=False, quiet=False, tunnel=False, port=None, install=False, target=None):
    """Deploy the app in `path` (frontend, backend or both; detected like `lp deploy`). Returns a Deploy.

    env: {"KEY": "value"} set on the backend before it starts (values never printed). size: "small" | "medium" | "large".
    always_on: True never sleeps (uses credits all the time). branch: main/master is production; others get a preview URL.
    dry_run: only detect and show the plan with its credits per hour; nothing is uploaded.
    tunnel=True: the frontend is hosted as usual and the backend keeps running here (port= a server already running, or start=
    a command lp starts; install=True keeps it as a background service). Returns a Deploy with .logs() and .stop().
    target: "logicpacks", "cloudflare" (your own Cloudflare Pages, your wrangler sign-in) or None: LogicPacks when its API answers and
    you are signed in, else your Cloudflare."""
    t = "logicpacks" if dry_run else _target(target, bool(tunnel or backend_only or env or size or always_on is not None or start))
    if t == "cloudflare":
        return _cloudflare(path, app, branch, quiet)
    if tunnel and not dry_run:
        return _tunnel(path, app, branch, port, start, install)
    if dry_run:
        return plan(path, size, always_on)
    if mocked():
        return _m().dep_deploy(path, app, branch, quiet)
    argv = ["deploy", "--json", "--path", os.path.abspath(path)]
    for flag, v in (("--app", app), ("--branch", branch), ("--size", size), ("--start", start)):
        if v:
            argv += [flag, v]
    if frontend_only:
        argv.append("--frontend-only")
    if backend_only:
        argv.append("--backend-only")
    if always_on is not None:
        argv.append("--always-on" if always_on else "--sleep-when-idle")
    envfile = None
    if env:
        fd, envfile = tempfile.mkstemp(prefix="lpc-env-", suffix=".env")
        with os.fdopen(fd, "w") as f:
            for k, v in env.items():
                if "\n" in str(v):
                    raise Error("env value of %s has a line break; use lpc.deploy.env.set after the deploy" % k)
                f.write("%s=%s\n" % (k, v))
        argv += ["--env-file", envfile]
    old = _hook(None if quiet else _live_log())
    try:
        _, _, objs = run_cli(argv)
    finally:
        _hook(old)
        if envfile:
            os.remove(envfile)
    r = next((o for o in reversed(objs) if isinstance(o, dict) and o.get("app") and ("frontend" in o or "backend" in o)), None)
    if not r:
        raise Error("lp deploy gave no result")
    f, b = r.get("frontend") or {}, r.get("backend") or {}
    url = f.get("url") or b.get("url")
    return Deploy(app=r["app"], branch=r.get("branch"), url=url, preview_url=None if r.get("production") else url,
                  production=r.get("production"), status="live", frontend=f or None, backend=b or None)


def plan(path=".", size=None, always_on=None):
    """What `deploy(path)` would send, and its size and credits per hour while awake. Uploads nothing."""
    from lp import deploy as D
    root = os.path.abspath(path)
    fe, be = D.detect(root)
    s = size or "small"
    return Info(app=D.app_name(root, types.SimpleNamespace(app=None), D.load_conf(root)), frontend=fe["dir"] if fe else None,
                backend=be["dir"] if be else None, size=s if be else None,
                credits_per_hour_awake=SIZES[s] if be else 0, always_on=bool(always_on),
                note="sleeping is free" if be and not always_on else ("a static site uses no compute credits" if not be else "always on: uses credits all the time"))


class _Callable(types.ModuleType):
    def __call__(self, *a, **kw):
        return deploy(*a, **kw)


sys.modules[__name__].__class__ = _Callable


def ls():
    """All your apps: URL, state, size, last deploy, app slots used."""
    if mocked():
        return _m().dep_ls()
    from lp import deploy as D
    from ._base import lp_call
    d = lp_call(D.list_apps)
    t = Table(Info(a) for a in d.get("apps") or [])
    t.slots = {k: v for k, v in d.items() if k != "apps"}
    return t


def _one(cmd, app, extra=(), branch=None):
    argv = ["deploy", cmd, "--json", "--app", app] + list(extra)
    if branch:
        argv += ["--branch", branch]
    _, text, objs = run_cli(argv)
    return Info(objs[-1]) if objs else Info(text=text)


def status(app, branch=None):
    """Frontend and backend deployments of an app, with URLs and state."""
    if mocked():
        return _m().dep_status(app)
    return _one("status", app, branch=branch)


def logs(app, branch=None, tail=200, follow=False, every=3, timeout=600):
    """The backend's logs (last `tail` lines). follow=True keeps showing new lines until timeout seconds or Ctrl-C/interrupt."""
    if mocked():
        return _m().dep_logs(app)
    d = _one("logs", app, ["--tail", str(tail)], branch)
    text = d.get("logs") or ""
    if not follow:
        return text
    seen = set(text.splitlines())
    print(text, end="")
    t0 = time.time()
    try:
        while time.time() - t0 < timeout:
            time.sleep(every)
            new = [ln for ln in (_one("logs", app, ["--tail", str(tail)], branch).get("logs") or "").splitlines() if ln not in seen]
            for ln in new:
                print(ln)
                seen.add(ln)
    except KeyboardInterrupt:
        pass
    return text


def rollback(app, to=None, branch=None):
    """Back to the previous release (or release number `to`) of the backend and the site."""
    if mocked():
        return _m().dep_rollback(app)
    return _one("rollback", app, ["--to", str(to)] if to else [], branch)


def stop(app, branch=None):
    """Stop the backend now (kill switch)."""
    if mocked():
        return Info(app=app, state="stopped")
    return _one("stop", app, branch=branch)


def start(app, branch=None):
    """Start a stopped backend."""
    if mocked():
        return Info(app=app, state="live")
    return _one("start", app, branch=branch)


def delete(app, yes=False, branch=None):
    """Delete a whole app (or only one preview with branch=). Needs yes=True: deleting cannot be undone."""
    if not yes:
        raise Error("delete needs yes=True: the app's deployments, env and data go away. Nothing was deleted.")
    if mocked():
        return _m().dep_delete(app)
    return _one("delete", app, ["--yes"], branch)


def always_on(app, included=True):
    """Make `app` the plan's included always-on app (`lp deploy always-on APP --included`; the same as lpc.billing.always_on)."""
    from . import billing
    return billing.always_on(app, included)


def stats(app=None, days=7):
    """Backend calls per day, status codes, latency, top paths, awake minutes, credits."""
    if mocked():
        return Info(app=app, calls=3, p50_ms=12, credits=0.1)
    argv = ["deploy", "stats", "--json"] + ([app] if app else []) + (["--month"] if days >= 30 else [])
    _, text, objs = run_cli(argv)
    return Info(objs[-1]) if objs else Info(text=text)


class _Env:
    """Runtime env vars on an app's backend. ls() shows names only; values never come back."""

    def set(self, app, restart=True, branch=None, **values):
        if mocked():
            return _m().dep_env(app, set_=values)
        pairs = ["%s=%s" % (k, v) for k, v in values.items()]
        return _one("env", app, ["set"] + pairs + ([] if restart else ["--no-restart"]), branch)

    def unset(self, app, *keys, restart=True, branch=None):
        if mocked():
            return _m().dep_env(app, unset=keys)
        return _one("env", app, ["unset"] + list(keys) + ([] if restart else ["--no-restart"]), branch)

    def ls(self, app, branch=None):
        if mocked():
            return _m().dep_env(app)
        d = _one("env", app, ["ls"], branch)
        return Table(Info(name=k, value="••••••") for k in d.get("keys") or [])


class _Domain:
    """Your own domain on an app (in your Cloudflare: `lp cloudflare login` once)."""

    def add(self, app, hostname, backend=False):
        if mocked():
            return Info(app=app, hostname=hostname, status="pending")
        return _one("domain", app, ["add", hostname] + (["--backend"] if backend else []))

    def rm(self, app, hostname):
        if mocked():
            return Info(app=app, removed=hostname)
        return _one("domain", app, ["rm", hostname])

    def ls(self, app):
        if mocked():
            return Table()
        return _one("domain", app, ["ls"])


env = _Env()
domain = _Domain()
