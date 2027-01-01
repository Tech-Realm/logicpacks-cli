"""`lp run -- <cmd>`: launch a command with sealed placeholders in env and the keyd proxy + local CA."""
import os
import subprocess
import sys

from . import util
from .util import LpError

CA_VARS_BUNDLE = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO", "AWS_CA_BUNDLE", "DENO_CERT")


def _available(names=None):
    """Map env NAME -> placeholder for own keys and active received grants."""
    from . import vault
    out = {}
    try:
        from . import keycmds
        keycmds.refresh_remote()
    except Exception:
        pass
    remote = util.load_json(util.path("remote.json"), {}) or {}
    for ph, r in remote.items():
        out.setdefault(r["name"], ph)
    for n, m in vault.Vault().meta().items():
        out[n] = m["placeholder"]  # own key wins over a shared one with the same name
    if names:
        return {n: out[n] for n in names if n in out}
    return out


SHIM = """# written by lp run: make Python honour SSL_CERT_FILE even on builds that ignore it (Apple's LibreSSL Python)
import os as _os
_f = _os.environ.get("SSL_CERT_FILE")
if _f and _os.environ.get("LP_SESSION"):
    try:
        import ssl as _ssl
        _orig = _ssl.SSLContext.load_default_certs

        def _load_default_certs(self, purpose=_ssl.Purpose.SERVER_AUTH):
            _orig(self, purpose)
            try:
                self.load_verify_locations(cafile=_f)
            except Exception:
                pass
        _ssl.SSLContext.load_default_certs = _load_default_certs
    except Exception:
        pass
"""


def shim_dir():
    d = util.path("pyshim", "")
    p = os.path.join(d, "sitecustomize.py")
    try:
        with open(p, encoding="utf-8") as f:
            same = f.read() == SHIM
    except OSError:
        same = False
    if not same:
        with open(p, "w", encoding="utf-8") as f:
            f.write(SHIM)
    return d


def prepare_env(names=None, pack=None, space=None, mocks=None, mock=None, mock_guard=None):
    """Return (env additions, note). Starts keyd if needed and opens a proxy session for these keys. `mocks` ({host pattern:
    base URL}, lp run --mock) and `mock` ({host: port}, lp up / lp open) route those hosts to a local mock; `mock_guard` hosts
    are intercepted so a mock key never leaves."""
    from . import ca, keyd
    info = keyd.ensure_running()
    phs = _available(names)
    missing = [n for n in (names or []) if n not in phs and n != "-none-"]
    body = {"keys": sorted(phs) or (["-none-"] if names else []), "pack": pack, "space": space, "mocks": mocks or {}}
    if mock or mock_guard:
        body.update(mock=mock or {}, mock_guard=sorted(mock_guard or []))
    sess = keyd.control("/_lp/session", body)["session"]
    proxy = "http://lp:%s@127.0.0.1:%d" % (sess, info["proxy_port"])
    env = dict(phs)
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        env[k] = proxy
    env["NO_PROXY"] = env["no_proxy"] = ""
    bundle = ca.bundle_path()
    for k in CA_VARS_BUNDLE:
        env[k] = bundle
    env["NODE_EXTRA_CA_CERTS"] = ca.ca_pem_path()
    env["NODE_USE_ENV_PROXY"] = "1"
    pp = os.environ.get("PYTHONPATH")
    env["PYTHONPATH"] = shim_dir() + (os.pathsep + pp if pp else "")
    env["LP_SESSION"] = sess
    note = ("missing keys: %s (lp keys --json)" % ", ".join(missing)) if missing else None
    return env, note


def missing_reason(name):
    """Why a key named with --keys is not usable here: revoked / expired by its owner, or never added."""
    try:
        from . import client
        if client.have_identity():
            got = [r for r in client.Registry(timeout=10).get("/v1/me/keys", auth=True).get("received", [])
                   if r.get("name") == name]
            from .keycmds import grant_state
            if got and not any(grant_state(r) == "active" for r in got):
                r = got[0]
                if grant_state(r) == "revoked":       # one past its --ttl is 'expired', not revoked
                    return "access to %s was revoked by its owner @%s" % (name, r.get("owner"))
                return "your access to %s from @%s has expired" % (name, r.get("owner"))
    except Exception:
        pass
    return "no key %s on this machine and none shared with you (lp key add %s, or ask its owner for a key link)" % (name, name)


def _steps(pdir):
    """A workflow's step packs (space/pack, version): allowed together with the workflow."""
    from . import yamlish
    wf = os.path.join(pdir, "workflow.yaml")
    if not os.path.isfile(wf):
        return []
    out = []
    for st in (yamlish.load_file(wf) or {}).get("steps") or []:
        u = str(st.get("use") or "")
        if "@" in u:
            r, v = u.split("@", 1)
            out.append((r, v))
    return out


def cmd_run(a):
    argv = list(a.argv or [])
    if argv and argv[0] == "--":
        argv = argv[1:]
    names = [x.strip() for x in (a.keys or "").split(",") if x.strip()] or None
    route = None
    cwd = None
    pack_id = None
    if a.pack:
        from . import packs, routes as routemod, yamlish
        pdir = packs.resolve_pack(a.pack)
        pack_id = packs.pack_id(pdir)   # keyd checks --packs scopes on this one id, however the pack was named
        pd = yamlish.load_file(os.path.join(pdir, "pack.yaml")) or {}
        from . import consent
        consent.ensure(pack_id, pdir, pd, also=_steps(pdir), keys=names)   # by id: a bare name or path asks too
        route, sts = routemod.pick(pd, a.route)
        if sts and not route:
            raise LpError("no route ready for %s: %s" % (a.pack, routemod.describe(pd, route, sts)))
        if names is None:
            names = route["needs"]["env"] if route else (((pd.get("needs") or {}).get("env")) or [])
        if not argv and route and route.get("run"):
            argv = ["sh", "-c", route["run"]] if not util.IS_WIN else ["cmd", "/c", route["run"]]
            cwd = pdir
        if route:
            sys.stderr.write("lp: route %s (%s)\n" % (route["id"], route["cost"] or "-"))
    if not argv:
        raise LpError("usage: lp run [--pack P] [--route R] -- <command> [args]")
    env = dict(os.environ)
    for kv in getattr(a, "with_", None) or []:
        if "=" not in kv:
            raise LpError("--with expects NAME=value")
        k, v = kv.split("=", 1)
        env["LP_IN_" + k.strip().upper()] = v
    if route:
        env["LP_ROUTE"] = route["id"]
    if a.pack:
        from . import prefs
        env.update(prefs.run_env())   # LP_USER_PREFS (file) + LP_USER_TECH_LEVEL, for packs that adapt their output
    sess = None
    mocks = {}
    for kv in (getattr(a, "mock", None) or []) + [x for x in os.environ.get("LP_MOCK_ROUTES", "").split(",") if x.strip()]:
        if "=" not in kv:
            raise LpError("--mock expects HOST=http://127.0.0.1:PORT/prefix")
        h, u = kv.split("=", 1)
        mocks[h.strip()] = u.strip()
    if a.inject:
        from . import vault
        v = vault.Vault()
        vals = v.all_values()
        use = names or sorted(vals)
        for n in use:
            if n in vals:
                env[n] = vals[n]
        util.log("INJECT (fallback, real values in env) keys=%s cmd=%s pack=%s" % (",".join(n for n in use if n in vals),
                                                                                    os.path.basename(argv[0]), a.pack or "-"))
        sys.stderr.write("lp: WARNING --inject puts real key values in the child's environment (logged in keyd.log)\n")
    elif names is not None and not names and not a.keys and not mocks:
        pass  # the pack needs no keys: run it directly, no keyd or proxy involved
    else:
        if a.keys and names:
            gone = [n for n in names if n != "-none-" and n not in _available(names)]   # -none-: the pack has only mock keys
            if gone:
                raise LpError("; ".join(missing_reason(n) for n in gone) + ". Nothing was run (the app would call the "
                              "provider without a key). Run on mocks instead: logicpacks up --keys mock")
        extra, note = prepare_env(names if names or not mocks else ["-none-"], pack=pack_id, space=a.space, mocks=mocks)
        sess = extra.get("LP_SESSION")
        env.update(extra)
        if note:
            sys.stderr.write("lp: %s\n" % note)
    if util.IS_WIN and not os.path.splitext(argv[0])[1]:
        import shutil   # `npm`, `npx`, `yarn` are .cmd files: CreateProcess alone only tries .exe
        found = shutil.which(argv[0], path=env.get("PATH"))
        if found:
            argv = [found] + argv[1:]
    try:
        try:
            return subprocess.call(argv, env=env, cwd=cwd)
        except FileNotFoundError:          # a typo after --: the shell's answer, not a traceback
            sys.stderr.write("lp: command not found: %s\n" % argv[0])
            return 127
        except PermissionError:
            sys.stderr.write("lp: permission denied: %s (not executable)\n" % argv[0])
            return 126
    finally:
        if sess:
            try:
                from . import keyd
                keyd.control("/_lp/session", {"session": sess}, method="DELETE")
            except Exception:
                pass
