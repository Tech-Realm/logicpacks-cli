"""`logicpacks open <owner>/<repo>` and `logicpacks up` / `down`: run someone's repo on THIS machine, no account.

open: resolve (registry GET /v1/repos/<o>/<r>, unsigned) -> git clone -> .logicpacks/ from the repo (or the registry pack, or
a guess) -> the person's OK for running someone else's code (asked once per repo, like packs) -> keys: for each service the
app needs, use your own key (local vault, use-only, never sent to LogicPacks) or local STATEFUL mocks -> setup/start under
keyd -> health -> URL, Super Skills, and a one-time hint to share your own repo the same way.

Nothing on this path calls `lp login` or creates a registry account. Everything on this path runs locally; LogicPacks hosts nothing for it.
"""
import getpass
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import util
from .util import LpError

REF = re.compile(r"^(?:https?://)?(?:www\.)?(?:logicpacks\.io/(?:github\.com/)?|github\.com/)?([A-Za-z0-9][A-Za-z0-9-]{0,38})/"
                 r"([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?(?:[?#].*)?$")
GIT_SSH = re.compile(r"^git@github\.com:([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?$")
RESHARE_HINT = "Works on your machine now. Share your own repo the same way: logicpacks share-repo (no account)."
KEY_PROVIDERS = (("STRIPE", "stripe"), ("OPENAI", "openai"), ("RESEND", "resend"), ("SENDGRID", "sendgrid"))


def parse_ref(ref):
    s = (ref or "").strip()
    m = GIT_SSH.match(s) or REF.match(s)
    if not m:
        raise LpError("give <owner>/<repo>, a github.com URL or a logicpacks.io/<owner>/<repo> link")
    return m.group(1), m.group(2)


def clone_url(owner, repo, info=None):
    base = os.environ.get("LP_GIT_BASE")
    if base:   # tests and mirrors: <base>/<owner>/<repo>(.git)
        b = base.rstrip("/")
        for cand in ("%s/%s/%s.git" % (b, owner, repo), "%s/%s/%s" % (b, owner, repo)):
            if not cand.startswith("file://") or os.path.exists(cand[7:]):
                return cand
        return "%s/%s/%s.git" % (b, owner, repo)
    u = (info or {}).get("clone_url") or ""
    if re.match(r"^https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+(\.git)?$", u):
        return u
    return "https://github.com/%s/%s.git" % (owner, repo)


def resolve(owner, repo):
    """Registry: is there a pack for this repo? Unsigned read; any failure means 'no pack yet' (the repo may embed one)."""
    from . import client
    try:
        return client.Registry(timeout=10).get("/v1/repos/%s/%s" % (urllib.parse.quote(owner), urllib.parse.quote(repo)))
    except LpError as e:
        return {"known": False, "note": str(e)}


def _git(args, cwd=None, timeout=600):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)


def clone(url, dest):
    if os.path.isdir(os.path.join(dest, ".git")):
        _git(["-C", dest, "pull", "--ff-only", "-q"])
        return "updated"
    if os.path.exists(dest) and os.listdir(dest):
        raise LpError("%s exists and is not a clone; pick another folder with --dir" % dest)
    if not shutil.which("git"):
        raise LpError("git is needed (install git, then run this again)")
    r = _git(["clone", "-q", url, dest])
    if r.returncode:
        raise LpError("git clone %s failed: %s (private repos need access: the owner can share a link)" % (url, r.stderr.strip()[-300:]))
    return "cloned"


def default_dest(owner, repo):
    """./<repo>, unless the current folder is inside another git checkout: then ~/logicpacks/<owner>-<repo>, so an opened
    repo never lands untracked inside someone's project."""
    cwd = os.getcwd()
    r = _git(["-C", cwd, "rev-parse", "--show-toplevel"], timeout=20) if shutil.which("git") else None
    if r is not None and r.returncode == 0 and r.stdout.strip():
        base = os.environ.get("LP_OPEN_DIR") or os.path.join(os.path.expanduser("~"), "logicpacks")
        return os.path.join(base, "%s-%s" % (owner, repo))
    return os.path.join(cwd, repo)


def run_dir(root):
    d = os.path.join(root, ".logicpacks", ".run")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- manifest (repo's own, registry pack, or a guess)
def materialise(root, info):
    from . import superskills
    if superskills.manifest(root):
        return "repo"
    pk = (info or {}).get("pack") or {}
    if pk.get("space") and pk.get("pack"):
        from . import client
        try:
            b = client.Registry(timeout=20).get("/v1/spaces/%s/packs/%s/bundle" % (pk["space"], pk["pack"]), params={"via": "open"})
            for f in b.get("files") or []:
                rel = f.get("path") or ""
                if ".." in rel.split("/") or rel.startswith("/") or "text" not in f:
                    continue
                dst = os.path.join(root, ".logicpacks", rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8") as fh:
                    fh.write(f["text"])
            superskills.git_exclude(root, ["/.logicpacks/"])
            if superskills.manifest(root):
                return "registry"
        except LpError:
            pass
    guess_manifest(root)
    superskills.git_exclude(root, ["/.logicpacks/"])
    return "guess"


def guess_manifest(root):
    """A first .logicpacks/pack.yaml from what the repo shows (scripts, entry files, key names in .env.example)."""
    from . import superskills, yamlish
    run, port = {}, None
    pj = util.load_json(os.path.join(root, "package.json"), None)
    if isinstance(pj, dict):
        sc = pj.get("scripts") or {}
        if "dev" in sc or "start" in sc or pj.get("main") or os.path.isfile(os.path.join(root, "server.js")):
            run["setup"] = "npm install"
            run["start"] = "npm run dev" if "dev" in sc else "npm start"
            port = 3000
    elif os.path.isfile(os.path.join(root, "manage.py")):
        run["start"] = "python3 manage.py runserver 127.0.0.1:8000"
        port = 8000
    elif os.path.isfile(os.path.join(root, "app.py")):
        run["start"] = "python3 app.py"
        port = 8000
    if port:
        run["port"] = port
        run["health_url"] = "http://127.0.0.1:%d/" % port
    svcs = []
    for n in superskills.key_names(root):
        prov = next((p for pre, p in KEY_PROVIDERS if n.startswith(pre)), None)
        if prov and not any(s["provider"] == prov for s in svcs):
            svcs.append({"name": prov, "provider": prov, "key": n, "modes": ["real", "mock"]})
    m = {"kind": "repo", "name": os.path.basename(root), "summary": "guessed by logicpacks open (edit me)", "run": run,
         "services": svcs, "demo": {"dir": "demo/"}, "guessed": True}
    os.makedirs(os.path.join(root, ".logicpacks"), exist_ok=True)
    with open(os.path.join(root, ".logicpacks", "pack.yaml"), "w", encoding="utf-8") as f:
        f.write("# guessed by logicpacks open: check run.start and services\n" + yamlish.dumps(m))
    return m


# ---------------------------------------------------------------- consent (the person, not the agent)
def ensure_allowed(ref, root, ask_now=False):
    """First run of someone else's repo needs the person's OK (macOS dialog / terminal), once per repo. Same rules as packs."""
    from . import consent
    pd = {"version": "repo", "summary": "Run %s on this computer (setup and start commands from its .logicpacks/pack.yaml)" % ref}
    if consent.allowed(ref, pd):
        return
    from . import superskills
    m = superskills.manifest(root)
    run = m.get("run") if isinstance(m.get("run"), dict) else {}
    text = "%s\n\nIt will run on this computer:\n  setup: %s\n  start: %s\nKeys it can use: %s" % (
        ref, run.get("setup") or "-", run.get("start") or "-",
        ", ".join(str(s.get("key")) for s in m.get("services") or [] if isinstance(s, dict) and s.get("key")) or "none (mocks)")
    from .appcaller import from_signed_app
    if from_signed_app():
        consent.record([(ref, "repo")], "app")
        return
    ok, how = None, "terminal"
    if ask_now:   # the person typed --allow: ask right here in their terminal when there is one (no desktop dialog)
        ok = consent._tty(text)
    if ok is None and consent.gui():
        ok, how = consent._dialog(text), "on-screen dialog at this Mac"
        ok = bool(ok)
    elif ok is None:
        ok, how = consent._tty(text), "terminal"
    if ok is None:
        raise LpError("needs_user_confirmation: running %s needs your user's OK and there is no screen or terminal to ask on. "
                      "Ask them to run this in their own terminal, then try again:  logicpacks open %s --allow\n"
                      "--- what they will be asked ---\n%s" % (ref, ref.split(":", 1)[-1], text))
    if not ok:
        raise LpError("not run: your user did not allow %s (nothing was run)" % ref)
    consent.record([(ref, "repo")], how)
    sys.stderr.write("lp: %s allowed by the person at this computer (%s)\n" % (ref, how))


# ---------------------------------------------------------------- keys: real (vault) or mock
def _has_key(name):
    from . import runner
    try:
        return bool(runner._available([name]))
    except Exception:
        return False


def _shared_by(name):
    """The owner's handle when `name` is not in this vault but shared with this person, else None."""
    try:
        from . import vault
        if name in vault.Vault().meta():
            return None
    except Exception:
        return None
    for r in (util.load_json(util.path("remote.json"), {}) or {}).values():
        if r.get("name") == name:
            return r.get("owner")
    return None


def _interactive():
    return not os.environ.get("LP_NO_INPUT") and sys.stdin is not None and sys.stdin.isatty()


def store_key(name, value, provider):
    from . import keycmds, scan, vault
    import secrets as _s
    if "lpmock" in value:
        raise LpError("that is a LogicPacks mock key; enter a real key or press Enter for mocks")
    v = vault.Vault()
    meta = v.meta()
    m = {"placeholder": (meta.get(name) or {}).get("placeholder") or "lp_sealed_" + _s.token_hex(10), "hint": scan.mask(value),
         "provider": provider, "hosts": keycmds.PROVIDER_HOSTS.get(provider, []), "packs": [], "rate": 0, "created": util.now()}
    v.put(name, value, m)
    try:
        keycmds._reload_keyd()
    except Exception:
        pass


def _hidden_line():
    """One line from the terminal without echo (a pasted key is never shown). Unlike getpass this does not flush input
    that was typed ahead."""
    try:
        import termios
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        new = termios.tcgetattr(fd)
        new[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, new)
        try:
            line = sys.stdin.readline()
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, old)
            sys.stderr.write("\n")
        return line.strip()
    except (ImportError, OSError, ValueError):
        return getpass.getpass("").strip()


def decide_keys(root, mode="ask", out=print):
    """{service name: "real" | "mock"} for every service in pack.yaml. Values typed here go to the local vault only."""
    from .mock import manage
    dec = {}
    for s in manage.services(root):
        key = str(s.get("key") or "")
        name = str(s.get("name") or s["provider"])
        modes = s.get("modes") or ["real", "mock"]
        if mode == "mock" and "mock" in modes:
            dec[name] = "mock"
            out("  %s: local stateful mock (%s not needed)" % (name, key or "no key"))
        elif key and _has_key(key):
            dec[name] = "real" if mode != "mock" else "mock"
            if dec[name] == "real":
                owner = _shared_by(key)
                if owner:
                    out("  %s: using %s shared with you by @%s (use-only; the value stays on their machine, their rules apply)"
                        % (name, key, owner))
                else:
                    out("  %s: using your %s (local vault, use-only; LogicPacks never sees it)" % (name, key))
        elif mode == "real":
            raise LpError("%s needs %s: logicpacks key add %s (or run with mocks)" % (name, key, key))
        elif _interactive() and key:
            sys.stderr.write("  %s needs %s. Paste a key to use your own (saved in your local vault, never sent to LogicPacks),\n"
                             "  or press Enter to run on local stateful mocks: " % (name, key))
            sys.stderr.flush()
            try:
                val = _hidden_line()
            except (EOFError, KeyboardInterrupt):
                val = ""
            if val.strip():
                store_key(key, val.strip(), s["provider"])
                del val
                dec[name] = "real"
                out("  %s: stored %s in your local vault" % (name, key))
            else:
                dec[name] = "mock"
                out("  %s: local mock (no key needed)" % name)
        else:
            dec[name] = "mock" if "mock" in modes else "missing"
            out("  %s needs %s: none here, so it runs on a local stateful mock (use your own later: logicpacks key add %s)"
                % (name, key or "a key", key or "NAME"))
    util.save_json(os.path.join(run_dir(root), "keys.json"), dec)
    return dec


# ---------------------------------------------------------------- up / down
def _health(url, timeout=60, pid=None):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with opener.open(url, timeout=3) as r:
                if r.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return True
        except Exception:
            pass
        if pid and not _alive(pid):
            return False
        time.sleep(0.3)
    return False


def _alive(pid):
    return util.pid_alive(pid)   # os.kill(pid, 0) would send CTRL_C on Windows


def app_state(root):
    return util.load_json(os.path.join(run_dir(root), "app.json"), {}) or {}


def down(root):
    from .mock import manage
    st = app_state(root)
    stopped = False
    if st.get("pid") and _alive(st["pid"]):
        try:
            if util.IS_WIN:   # the app was started through cmd /c: end the whole tree, not just the shell
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(st["pid"]))], capture_output=True)
            else:
                os.killpg(int(st["pid"]), signal.SIGTERM)
        except OSError:
            pass
        for _ in range(50):
            if not _alive(st["pid"]):
                break
            time.sleep(0.1)
        stopped = True
    if st.get("session"):
        try:
            from . import keyd
            keyd.control("/_lp/session", {"session": st["session"]}, method="DELETE")
        except Exception:
            pass
    mocks = manage.down(root)
    try:
        os.remove(os.path.join(run_dir(root), "app.json"))
    except OSError:
        pass
    return {"app_stopped": stopped, "mocks_stopped": mocks}


def up(root, keys_mode="ask", wire="auto", out=print, start=True):
    """Start the project locally: mocks for skipped keys, setup once, start under keyd, wait for health."""
    from . import superskills
    from .mock import manage
    m = superskills.manifest(root)
    if not m:
        raise LpError("no .logicpacks/pack.yaml in %s (logicpacks open <owner>/<repo> makes one)" % root)
    run = m.get("run") if isinstance(m.get("run"), dict) else {}
    superskills.git_exclude(root, manage.LOCAL_FILES)
    prev = app_state(root)
    if prev.get("pid") and _alive(prev["pid"]):
        down(root)
    dec = decide_keys(root, keys_mode, out)
    svcs = manage.services(root)
    mocked = [s for s in svcs if dec.get(str(s.get("name") or s["provider"])) == "mock"]
    real_keys = [str(s["key"]) for s in svcs if dec.get(str(s.get("name") or s["provider"])) == "real" and s.get("key")]
    env = dict(os.environ)
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    mock_env, routes, cfg = {}, {}, None
    if mocked:
        cfg = manage.up(root)
        mock_env = manage.env_for(root, cfg, mocked)
        if wire == "keyd":   # no base URLs: the app keeps calling api.stripe.com and keyd routes it to the mock
            mock_env = {k: v for k, v in mock_env.items() if k not in {str(s.get("base_env") or manage.DEFAULT_BASE_ENV.get(s["provider"], "")) for s in mocked}}
        manage.write_env_lp(root, mock_env)
        if wire in ("auto", "keyd"):
            routes = manage.routes_for(cfg, mocked)
        if wire == "branch":
            r = manage.wire_branch(root, cfg, mocked)
            out("  wired on local branch lp/mocks (%d file(s)); undo: logicpacks mock unwire" % len(r["changed"]))
        out("  mocks: %s on http://127.0.0.1:%d (state: .logicpacks/.mock/state.db, outbox /_lp/mail)"
            % (", ".join(s["provider"] for s in mocked), cfg["port"]))
    env.update(mock_env)
    sess = None
    if routes or real_keys:
        from . import runner
        guard = sorted({h for hs in manage.PROVIDER_HOSTS.values() for h in hs})
        extra, note = runner.prepare_env(real_keys or [], mock=routes, mock_guard=guard)
        sess = extra.get("LP_SESSION")
        env.update(extra)
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
        if note:
            out("  " + note)
    if run.get("port"):
        env.setdefault("PORT", str(run["port"]))
    rd = run_dir(root)
    if run.get("setup") and not os.path.exists(os.path.join(rd, "setup.done")):
        out("  setup: %s" % run["setup"])
        # lpc-posix-ok: the pack's own run.setup command, run by the platform shell on purpose
        r = subprocess.run(run["setup"], shell=True, cwd=root, env=env, capture_output=True, text=True, timeout=1800)
        with open(os.path.join(rd, "setup.log"), "w", encoding="utf-8") as f:
            f.write(r.stdout + r.stderr)
        if r.returncode:
            raise LpError("setup failed (`%s`); last lines:\n%s" % (run["setup"], (r.stdout + r.stderr)[-800:]))
        with open(os.path.join(rd, "setup.done"), "w", encoding="utf-8") as f:
            f.write(str(util.now()))
    url = superskills._app_url(run)
    res = {"root": root, "url": url, "keys": dec, "mocks": cfg and "http://127.0.0.1:%d" % cfg["port"], "healthy": None}
    if not start or not run.get("start"):
        res["healthy"] = False
        res["note"] = "no run.start in pack.yaml" if not run.get("start") else "not started (--no-start)"
        return res
    busy = _port_taken(url)
    if busy:
        res["healthy"] = False
        res["port_in_use"] = busy
        res["log_tail"] = ("port %d is already in use by another program, so this copy cannot start there (and a health "
                           "check would answer from that other program). Stop it (an earlier copy: logicpacks down in its "
                           "folder) or change run.port / PORT, then: logicpacks up" % busy)
        return res
    logf = open(os.path.join(rd, "app.log"), "ab")
    kw = {"start_new_session": True} if not util.IS_WIN else {"creationflags": 0x00000200}
    # lpc-posix-ok: the pack's own run.start command, run by the platform shell on purpose
    p = subprocess.Popen(run["start"], shell=True, cwd=root, env=env, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL, **kw)
    logf.close()   # the app has its own handle; ours would keep app.log locked on Windows
    util.save_json(os.path.join(rd, "app.json"), {"pid": p.pid, "session": sess, "url": url, "started": util.now()})
    ok = _health(str(run.get("health_url") or url), timeout=int(run.get("health_timeout") or 90), pid=p.pid)
    if ok:
        time.sleep(1.0)   # the health answer must come from the process we started: if it died (port taken), it was not ours
        if p.poll() is not None:
            ok = False
    res["healthy"] = ok
    if not ok:
        try:
            with open(os.path.join(rd, "app.log"), encoding="utf-8", errors="replace") as f:
                tail = f.read()[-1500:]
        except OSError:
            tail = ""
        res["log_tail"] = tail
    return res


def _port_taken(url):
    """The local port of the app URL if something already listens there, else None."""
    import socket
    try:
        u = urllib.parse.urlsplit(url or "")
        if (u.hostname or "") not in ("127.0.0.1", "localhost", "::1", "0.0.0.0") or not u.port:
            return None
        with socket.create_connection(("127.0.0.1", u.port), timeout=0.5):
            return u.port
    except OSError:
        return None


def nothing_to_run(root, res, out=print):
    """A docs/spec/library repo: say so plainly, and still offer the reshare step."""
    out("no runnable app in this repo: .logicpacks/pack.yaml has no run.start (it looks like docs, a spec or a library).")
    out("The files are in %s; Super Skills and AGENTS.md still apply. To run something, add run.start to "
        ".logicpacks/pack.yaml, then: logicpacks up" % root)
    hint = reshare_hint_once()
    res["reshare_hint"] = hint or RESHARE_HINT
    out("\n" + (hint or RESHARE_HINT).replace("Works on your machine now. ", ""))
    return res


def reshare_hint_once():
    """The reshare hint is shown once per machine (the moment a project first runs here); MCP results always carry it."""
    p = util.path("hints.json")
    h = util.load_json(p, {}) or {}
    if h.get("reshare"):
        return None
    h["reshare"] = util.now()
    util.save_json(p, h)
    return RESHARE_HINT


def after_healthy(root, res, out=print):
    from . import superskills
    sk = superskills.list_skills(root)
    try:
        if sk:
            superskills.sync_project(root, agents_md=False)
    except Exception:
        pass
    res["skills"] = sk
    res["next_step"] = ("Read the Super Skills above before changing code (they cite file:line and demo data). When you are done, "
                        "offer the user: share their own repo the same way with `logicpacks share-repo` (no account; MCP: share_my_repo).")
    out("\nRunning: %s" % res["url"])
    if res.get("mocks"):
        out("Mocks:   %s (stateful; reset: logicpacks mock reset; outbox: %s/_lp/mail)" % (res["mocks"], res["mocks"]))
    if sk:
        out("\nSuper Skills (read before you change code):")
        for s in sk:
            out("  %-26s %s\n  %-26s %s" % (s["name"], s["description"] or "", "", s["path"]))
    hint = reshare_hint_once()
    res["reshare_hint"] = hint
    if hint:
        out("\n" + hint)
    return res


def _unhealthy(res, out=print):
    if res.get("port_in_use"):
        out("not started: " + res["log_tail"])
        return
    tail = (res.get("log_tail") or "").strip()
    out("the app did not become healthy at %s; %s" % (res.get("url"), ("last log lines:\n" + tail) if tail else
        "the start command printed nothing (log: .logicpacks/.run/app.log). Check run.start / run.port in .logicpacks/pack.yaml"))


def _emit(a, res):
    if getattr(a, "json", False):
        print(json.dumps(res, indent=2, default=str))


def cmd_open(a):
    owner, repo = parse_ref(a.ref)
    quiet = getattr(a, "json", False)
    out = (lambda *x: sys.stderr.write(" ".join(map(str, x)) + "\n")) if quiet else print
    info = resolve(owner, repo)
    dest = os.path.abspath(os.path.expanduser(a.dir or default_dest(owner, repo)))
    url = clone_url(owner, repo, info)
    how = clone(url, dest)
    out("%s %s/%s into %s" % (how, owner, repo, dest))
    src = materialise(dest, info)
    if src == "guess":
        out("  no .logicpacks/ in the repo: guessed run commands and services (.logicpacks/pack.yaml, local only)")
    ref = "repo:%s/%s" % (owner.lower(), repo.lower())
    util.save_json(os.path.join(run_dir(dest), "opened.json"), {"ref": ref, "from": url.split("@")[-1], "at": util.now(), "manifest": src})
    from . import superskills
    rep = superskills.validate(dest) if superskills.list_names(dest) else None
    if rep and not rep["ok"]:
        out("  note: some Super Skill refs are stale here (logicpacks skills validate); they still list the right files")
    res = {"repo": "%s/%s" % (owner, repo), "root": dest, "manifest": src}
    if a.no_start:
        res.update(up(dest, a.keys, a.wire, out, start=False))
        _emit(a, res)
        return 0
    ensure_allowed(ref, dest, ask_now=a.allow)
    out("keys:")
    res.update(up(dest, a.keys, a.wire, out))
    if not res["healthy"]:
        if res.get("note") == "no run.start in pack.yaml":
            nothing_to_run(dest, res, out)
            _emit(a, res)
            return 0
        _unhealthy(res, out)
        _emit(a, res)
        return 1
    after_healthy(dest, res, out)
    _emit(a, res)
    return 0


def cmd_up(a):
    from . import superskills
    root = superskills.find_root(a.path)
    quiet = getattr(a, "json", False)
    out = (lambda *x: sys.stderr.write(" ".join(map(str, x)) + "\n")) if quiet else print
    op = util.load_json(os.path.join(root, ".logicpacks", ".run", "opened.json"), None)
    if op and op.get("ref"):
        ensure_allowed(op["ref"], root)
    res = up(root, a.keys, a.wire, out)
    if not res["healthy"]:
        if res.get("note") == "no run.start in pack.yaml":
            nothing_to_run(root, res, out)
            _emit(a, res)
            return 0
        _unhealthy(res, out)
        _emit(a, res)
        return 1
    after_healthy(root, res, out)
    _emit(a, res)
    return 0


def cmd_down(a):
    from . import superskills
    root = superskills.find_root(a.path)
    r = down(root)
    parts = [x for x, on in (("the app", r["app_stopped"]), ("the mocks", r["mocks_stopped"])) if on]
    print(("stopped " + " and ".join(parts) + " (mock state is kept)") if parts else "nothing running")
    return 0


def add_parsers(sub):
    if "open" not in sub.choices:
        x = sub.add_parser("open", help="run <owner>/<repo> (or a logicpacks.io / github.com link) on this machine: clone, keys or "
                                        "local stateful mocks, start, Super Skills. No account.")
        x.add_argument("ref")
        x.add_argument("--dir", help="where to clone (default: ./<repo>; inside another git checkout: ~/logicpacks/<owner>-<repo>)")
        x.add_argument("--keys", default="ask", choices=["ask", "mock", "real"], help="ask (default) | mock everything | real keys only")
        x.add_argument("--wire", default="auto", choices=["auto", "keyd", "env", "branch"],
                       help="how the app reaches the mocks: auto (keyd routing + base URLs in .env.lp), keyd, env, branch (local lp/mocks)")
        x.add_argument("--no-start", action="store_true", help="clone and prepare only (runs nothing)")
        x.add_argument("--allow", action="store_true", help="the person allows running this repo (asked on screen or terminal)")
        x.add_argument("--json", action="store_true")
        x.set_defaults(fn=cmd_open)
    if "up" not in sub.choices:
        x = sub.add_parser("up", help="start this project locally (keys or local stateful mocks), wait for health")
        x.add_argument("path", nargs="?", default=".")
        x.add_argument("--keys", default="ask", choices=["ask", "mock", "real"])
        x.add_argument("--wire", default="auto", choices=["auto", "keyd", "env", "branch"])
        x.add_argument("--json", action="store_true")
        x.set_defaults(fn=cmd_up)
    if "down" not in sub.choices:
        x = sub.add_parser("down", help="stop this project's app and mocks (mock state is kept)")
        x.add_argument("path", nargs="?", default=".")
        x.set_defaults(fn=cmd_down)
