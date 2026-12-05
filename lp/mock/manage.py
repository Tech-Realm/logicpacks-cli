"""Mock lifecycle and wiring: config + mock keys, start/stop, reset/seed/tick, env for the app, keyd routes, lp/mocks branch."""
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

from .. import util
from ..util import LpError
from .server import mock_dir

PROVIDER_HOSTS = {"stripe": ["api.stripe.com"], "openai": ["api.openai.com"], "resend": ["api.resend.com"],
                  "sendgrid": ["api.sendgrid.com"]}
DEFAULT_BASE_ENV = {"stripe": "STRIPE_API_BASE", "openai": "OPENAI_BASE_URL", "resend": "RESEND_BASE_URL", "sendgrid": "SENDGRID_API_BASE"}
PREFIX = {"stripe": "/stripe", "openai": "/openai/v1", "resend": "/resend", "sendgrid": "/sendgrid", "generic": "/generic"}
REAL_BASE = {"stripe": ["https://api.stripe.com"], "openai": ["https://api.openai.com/v1", "https://api.openai.com"],
             "resend": ["https://api.resend.com"], "sendgrid": ["https://api.sendgrid.com"]}
LOCAL_FILES = [".logicpacks/.mock/", ".logicpacks/.env.lp", ".logicpacks/.run/"]
MOCK_KEY = re.compile(r"(?:sk|rk)_test_lpmock_[A-Za-z0-9]+|sk-lpmock-[A-Za-z0-9]+|re_lpmock_[A-Za-z0-9]+|SG\.lpmock\.[A-Za-z0-9]+|lpmock_[a-z]+_[A-Za-z0-9]+")


def _rand(n=24):
    return "".join(secrets.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") for _ in range(n))


def cfg_path(root):
    return os.path.join(mock_dir(root), "mock.json")


def load_cfg(root):
    cfg = util.load_json(cfg_path(root), {}) or {}
    changed = False
    keys = cfg.setdefault("keys", {})
    for prov, fmt in (("stripe", "sk_test_lpmock_%s"), ("openai", "sk-lpmock-%s"), ("resend", "re_lpmock_%s"),
                      ("sendgrid", "SG.lpmock.%s"), ("generic", "lpmock_generic_%s")):
        if prov not in keys:
            keys[prov] = fmt % _rand()
            changed = True
    if not cfg.get("webhook_secret"):
        cfg["webhook_secret"] = "whsec_lpmock_" + _rand()
        changed = True
    hooks = webhook_urls(root)
    if hooks != cfg.get("webhooks"):
        cfg["webhooks"] = hooks
        changed = True
    if changed:
        save_cfg(root, cfg)
    return cfg


def save_cfg(root, cfg):
    os.makedirs(mock_dir(root), exist_ok=True)
    util.write_private(cfg_path(root), json.dumps(cfg, indent=2, sort_keys=True))


def services(root):
    from .. import superskills
    out = []
    for s in superskills.manifest(root).get("services") or []:
        if isinstance(s, dict) and (s.get("provider") or s.get("name")):
            s = dict(s)
            s["provider"] = str(s.get("provider") or s.get("name")).lower()
            out.append(s)
    return out


def app_base(root):
    from .. import superskills
    run = superskills.manifest(root).get("run") or {}
    return superskills._app_url(run if isinstance(run, dict) else {})


def webhook_urls(root):
    base = app_base(root)
    return [base + str(s["webhook"]) if str(s["webhook"]).startswith("/") else str(s["webhook"])
            for s in services(root) if s["provider"] == "stripe" and s.get("webhook")]


# ---------------------------------------------------------------- process
def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def control(cfg, method, path, timeout=10):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (cfg["port"], path), method=method,
                                 data=b"" if method == "POST" else None)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def running(root):
    cfg = util.load_json(cfg_path(root), {}) or {}
    if not cfg.get("port") or not _alive(cfg.get("pid")):
        return None
    try:
        control(cfg, "GET", "/_lp/health", timeout=3)
        return cfg
    except Exception:
        return None


def up(root, port=0, wait=15):
    from .. import superskills
    from ..keyd import lp_command, _pkg_env
    superskills.git_exclude(root, LOCAL_FILES)
    cfg = running(root)
    if cfg:
        return cfg
    cfg = load_cfg(root)
    cfg.pop("pid", None)
    cfg.pop("port", None)
    save_cfg(root, cfg)
    os.makedirs(mock_dir(root), exist_ok=True)
    out = open(os.path.join(mock_dir(root), "server.out"), "ab")
    kw = {"start_new_session": True} if not util.IS_WIN else {"creationflags": 0x00000008 | 0x00000200}
    env = _pkg_env()
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    subprocess.Popen(lp_command() + ["mock", "serve", "--path", root, "--port", str(port or 0)], stdout=out, stderr=out,
                     stdin=subprocess.DEVNULL, env=env, **kw)
    t0 = time.time()
    while time.time() - t0 < wait:
        cfg = running(root)
        if cfg:
            return cfg
        time.sleep(0.15)
    raise LpError("the mock server did not start (see %s)" % os.path.join(mock_dir(root), "server.out"))


def down(root):
    cfg = util.load_json(cfg_path(root), {}) or {}
    pid = cfg.get("pid")
    if pid and _alive(pid):
        try:
            os.kill(int(pid), 15)
        except OSError:
            pass
        for _ in range(40):
            if not _alive(pid):
                break
            time.sleep(0.05)
    cfg.pop("pid", None)
    if os.path.exists(cfg_path(root)):
        save_cfg(root, cfg)
    return bool(pid)


def store(root):
    from .store import Store
    return Store(os.path.join(mock_dir(root), "state.db"))


def reset(root, app_seed=True):
    """Mocks back to their seed (live server or the sqlite file) and, with app_seed, the app's own DB (run.seed)."""
    cfg = running(root)
    if cfg:
        n = control(cfg, "POST", "/_lp/reset")["seeded"]
    else:
        from .server import MockServer
        ms = MockServer(root, load_cfg(root), 0)
        n = ms.reset()
        ms.httpd.server_close()
    seeded_app = None
    if app_seed:
        seeded_app = run_app_seed(root)
    return {"mock_objects": n, "app_seed": seeded_app}


def run_app_seed(root):
    from .. import superskills
    run = superskills.manifest(root).get("run") or {}
    cmd = run.get("seed") if isinstance(run, dict) else None
    if not cmd:
        return None
    env = dict(os.environ)
    env.update(read_env_lp(root))
    r = subprocess.run(cmd, shell=True, cwd=root, env=env, capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise LpError("app seed `%s` failed: %s" % (cmd, (r.stderr or r.stdout)[-500:]))
    return cmd


# ---------------------------------------------------------------- wiring
def env_for(root, cfg, mocked):
    """Env for the app: mock keys for each mocked service, base URLs, webhook secret. Mock values only, never real keys."""
    env = {}
    base = "http://127.0.0.1:%d" % cfg["port"]
    for s in mocked:
        prov = s["provider"]
        if s.get("key"):
            env[str(s["key"])] = cfg["keys"].get(prov) or cfg["keys"]["generic"]
        be = s.get("base_env") or DEFAULT_BASE_ENV.get(prov)
        if be:
            env[str(be)] = base + PREFIX.get(prov, "/generic")
        if prov == "stripe":
            env[str(s.get("webhook_secret_env") or "STRIPE_WEBHOOK_SECRET")] = cfg["webhook_secret"]
    env["LOGICPACKS_MOCK_URL"] = base
    return env


def routes_for(cfg, mocked, root=None):
    """keyd mock routing: {host: port} for every mocked provider (and mocks.yaml hosts)."""
    r = {}
    for s in mocked:
        for h in PROVIDER_HOSTS.get(s["provider"], []) + [str(x) for x in s.get("hosts") or []]:
            r[h] = cfg["port"]
    return r


def env_lp_path(root):
    return os.path.join(root, ".logicpacks", ".env.lp")


def write_env_lp(root, env):
    lines = ["# written by logicpacks (local mocks; mock keys only, never real ones). Delete with: logicpacks mock unwire"]
    lines += ["%s=%s" % (k, v) for k, v in sorted(env.items())]
    os.makedirs(os.path.dirname(env_lp_path(root)), exist_ok=True)
    util.write_private(env_lp_path(root), "\n".join(lines) + "\n")


def read_env_lp(root):
    out = {}
    try:
        with open(env_lp_path(root), encoding="utf-8") as f:
            for ln in f:
                if "=" in ln and not ln.startswith("#"):
                    k, v = ln.rstrip("\n").split("=", 1)
                    out[k.strip()] = v
    except OSError:
        pass
    return out


def _git(root, *a, check=True):
    r = subprocess.run(["git", "-C", root] + list(a), capture_output=True, text=True, timeout=60)
    if check and r.returncode:
        raise LpError("git %s: %s" % (" ".join(a), (r.stderr or r.stdout).strip()[-300:]))
    return r.stdout.strip()


def wire_path(root):
    return os.path.join(mock_dir(root), "wire.json")


def wire_branch(root, cfg, mocked):
    """Last resort for apps that hard-code API hosts and ignore proxies: a LOCAL branch lp/mocks with the hosts rewritten to
    the mock. Never on the user's branch; `logicpacks mock unwire` switches back and deletes it."""
    from .. import superskills
    if _git(root, "status", "--porcelain", "--untracked-files=no"):
        raise LpError("commit or stash your changes first: lp/mocks is created from a clean tree")
    before = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if before == "lp/mocks":
        return {"branch": "lp/mocks", "changed": []}
    _git(root, "checkout", "-q", "-B", "lp/mocks")
    base = "http://127.0.0.1:%d" % cfg["port"]
    changed = []
    for p, _ in superskills.iter_code(root):
        t = superskills._read(p)
        if t is None:
            continue
        n = t
        for s in mocked:
            for real in REAL_BASE.get(s["provider"], []):
                n = n.replace(real, base + PREFIX[s["provider"]])
        if n != t:
            with open(p, "w", encoding="utf-8") as f:
                f.write(n)
            changed.append(os.path.relpath(p, root))
    if changed:
        _git(root, "add", "--", *changed)
        _git(root, "-c", "user.name=logicpacks", "-c", "user.email=mock@logicpacks.local", "commit", "-q", "--no-verify", "-m",
             "logicpacks: point API hosts at the local mock (local branch, do not push)")
    util.save_json(wire_path(root), {"branch_before": before, "created": int(time.time()), "changed": changed})
    return {"branch": "lp/mocks", "from": before, "changed": changed}


def unwire(root, force=False):
    out = {"env_lp": False, "branch": None}
    if os.path.exists(env_lp_path(root)):
        os.remove(env_lp_path(root))
        out["env_lp"] = True
    w = util.load_json(wire_path(root), None)
    try:
        exists = bool(_git(root, "branch", "--list", "lp/mocks", check=False))
    except Exception:
        exists = False
    if w or exists:
        cur = _git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        back = (w or {}).get("branch_before") or "main"
        if cur == "lp/mocks":
            if _git(root, "status", "--porcelain", "--untracked-files=no", check=False) and not force:
                raise LpError("lp/mocks has uncommitted changes; commit them on your branch or use --force")
            _git(root, "checkout", "-q", "-f" if force else "-q", back)
        if exists:
            _git(root, "branch", "-D", "lp/mocks")
        out["branch"] = "removed lp/mocks (back on %s)" % back
        if os.path.exists(wire_path(root)):
            os.remove(wire_path(root))
    return out
