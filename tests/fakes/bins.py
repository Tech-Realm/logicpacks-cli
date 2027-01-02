"""Fake cloudflared / wrangler / gh on PATH, plus github.com git remotes backed by local bare repos, for deploy/push/share tests.

    from tests.fakes.bins import fake_bins
    with fake_bins(tmp, "ok") as fb:            # or "signed_out", "tunnel_down", or a dict of scenario keys
        subprocess.run(["cloudflared", "--version"])         # the fake, first on PATH (POSIX shim or .cmd on Windows)
        fb.log("gh")                                          # every call: argv, cwd, which secret env vars were set
        fb.resolve("https://x.trycloudflare.com")             # the local proxy behind a fake tunnel URL
        fb.remote("lpqa-fake", "site")                        # the bare repo behind https://github.com/lpqa-fake/site

What fake_bins() changes while it is open (all restored on exit; fake processes still running, e.g. tunnels, are stopped):
  PATH                   tests/fakes/bin first
  FAKE_BINS_DIR          <tmp>/fakebins: state.json (scenario + what the fakes made) and log.jsonl
  FAKE_BINS_PYTHON       this interpreter (the shims run the fakes with it)
  XDG_CONFIG_HOME        <tmp>/fakebins/xdg (wrangler's sign-in file is written there, never in the real ~/.config)
  GIT_CONFIG_COUNT/...   url.<bare root>.insteadOf https://github.com/ and git@github.com: (git push/clone hit local bare repos)
  GIT_TERMINAL_PROMPT=0, GH_PROMPT_DISABLED=1
  HOME, USERPROFILE      <tmp>/fakebins/home (default isolate_home=True; with a fake git identity in its .gitconfig), so
                         nothing finds this machine's real sign-ins. isolate_home=False keeps the real HOME.
Windows: when pip's distlib launcher is available, fake_bins() also builds real gh.exe / cloudflared.exe / wrangler.exe in
<tmp>/fakebins/winbin (first on PATH): subprocess.run(["gh", ...]) works without a shell, arguments reach the fake exactly
(no cmd.exe mangling of & ^ % | or quotes), and killing the .exe kills the fake (the launcher's job object). Without distlib the
.cmd shims are used: they need shell=True or shutil.which, pass arguments through cmd.exe's %* (avoid & ^ % | and quotes in
arguments), and killing the cmd.exe leaves the fake to stop_all(). fb.has_exe says which one is in use.
Secrets: the fakes never write token values, even inside a longer argument (a git URL, an auth header); tests use fb.log() to
check that tokens came in the environment, not argv (secret_in_argv).
"""
import base64
import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import zipfile

BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
IS_WIN = sys.platform.startswith("win")
TOOLS = ("cloudflared", "wrangler", "gh")


def _load_common():
    """tests/fakes/bin/_fakecommon.py (the fakes' state lock and process identity), without touching sys.path."""
    spec = importlib.util.spec_from_file_location("_fakebins_common", os.path.join(BIN, "_fakecommon.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


C = _load_common()

BASE = {
    # wrangler
    "wrangler_logged_in": True, "cf_email": "qa@fake.test",
    "cf_accounts": [{"id": "0123456789abcdef0123456789abcdef", "name": "QA Fake Account"}],
    "workers_subdomain": "qa-fake", "wrangler_login_delay": 0, "wrangler_login_denied": False, "cf_api_token": None,
    # gh
    "gh_logged_in": True, "gh_user": "lpqa-fake", "gh_token": "gho_fakeTokenForTestsOnly0000000000000", "gh_orgs": ["lpqa-org"],  # fake test value; lp-scan: allow
    "gh_users": [], "gh_scopes": ["gist", "read:org", "repo", "workflow"], "gh_repos": {},
    # cloudflared
    "cloudflared_cert": True, "quick_tunnel_fail": False, "tunnel_register_delay": 0,
}
SCENARIOS = {
    "ok": {},
    "signed_out": {"wrangler_logged_in": False, "gh_logged_in": False, "cloudflared_cert": False},
    "tunnel_down": {"quick_tunnel_fail": True},
    "no_workers_subdomain": {"workers_subdomain": None},
}


def scenario_dict(scenario):
    s = dict(BASE)
    if isinstance(scenario, dict):
        s.update(scenario)
    else:
        if scenario not in SCENARIOS:
            raise KeyError("unknown fake_bins scenario %r (have %s)" % (scenario, ", ".join(SCENARIOS)))
        s.update(SCENARIOS[scenario])
    return s


def make_token(tunnel_id, account="0123456789abcdef0123456789abcdef"):
    """A run token in Cloudflare's shape (base64 JSON {a, t, s}); the fake cloudflared reads the tunnel id from it."""
    raw = json.dumps({"a": account, "t": tunnel_id, "s": base64.b64encode(("secret-" + tunnel_id).encode()).decode()})
    return base64.b64encode(raw.encode()).decode()


class FakeBins:
    def __init__(self, root, scenario):
        self.root = root
        self.bin = BIN
        self.scenario = scenario
        self.remotes = os.path.join(root, "remotes", "github.com")

    # --- reading what happened
    def state(self):
        return C.load(self.root)     # retries while a fake replaces state.json (Windows)

    def log(self, tool=None, event=None):
        """Every fake call so far (dicts: tool, argv, cwd, pid, secret_env, secret_in_argv, event, ...), optionally filtered."""
        out = []
        try:
            with open(os.path.join(self.root, "log.jsonl"), encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        r = json.loads(line)
                        if (tool is None or r["tool"] == tool) and (event is None or r.get("event") == event):
                            out.append(r)
        except OSError:
            pass
        return out

    def calls(self, tool):
        return [r["argv"] for r in self.log(tool)]

    def tunnels(self):
        """Named tunnels made by `cloudflared tunnel create`, by name (with routes, deleted flag)."""
        return {t["name"]: t for t in self.state().get("cloudflared", {}).get("tunnels", {}).values()}

    def resolve(self, url, wait=10):
        """The local proxy URL (same path/query) behind a public tunnel URL (quick or routed named host). Waits for it."""
        u = urllib.parse.urlparse(url if "://" in url else "https://" + url)
        t0 = time.time()
        while True:
            live = self.state().get("cloudflared", {}).get("live", {}).get(u.hostname or "")
            if live and live.get("proxy"):
                return live["proxy"] + (u.path or "") + ("?" + u.query if u.query else "")
            if time.time() - t0 > wait:
                raise LookupError("no live fake tunnel for %s" % url)
            time.sleep(0.05)

    def set(self, **kw):
        """Change scenario keys while the test runs (e.g. sign gh out mid-test). Under the fakes' state lock."""
        self._update(lambda st: st.setdefault("scenario", {}).update(kw))

    def _update(self, fn):
        """Read-modify-write state.json under the same lock the running fakes use (so a tunnel starting or stopping
        at the same moment never loses its live/pids entries)."""
        return C.update(fn, self.root)

    # --- git remotes
    def remote(self, owner, name):
        """Path of the bare repo behind https://github.com/<owner>/<name> (it may not exist yet)."""
        return os.path.join(self.remotes, owner, name + ".git")

    def create_remote(self, owner, name, private=False, description=None, license=None, branch="main"):
        """A GitHub repo that already exists (bare repo + the fake gh's metadata)."""
        p = self.remote(owner, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if not os.path.isdir(p):
            subprocess.run(["git", "init", "--bare", "-q", "-b", branch, p], check=True, capture_output=True)
        meta = {"full_name": "%s/%s" % (owner, name), "private": private, "description": description, "default_branch": branch,
                "license": license, "forks_count": 0, "parent": None, "id": 4242}
        self._update(lambda st: st.setdefault("gh", {}).setdefault("repos", {}).__setitem__("%s/%s" % (owner, name), meta))
        return p

    def remote_log(self, owner, name, ref="HEAD"):
        """Commit subjects on a ref of the fake GitHub repo, newest first ([] when it has none)."""
        p = subprocess.run(["git", "--git-dir", self.remote(owner, name), "log", "--format=%s", ref], capture_output=True, text=True)
        return p.stdout.split("\n")[:-1] if p.returncode == 0 else []

    def remote_files(self, owner, name, ref="HEAD"):
        p = subprocess.run(["git", "--git-dir", self.remote(owner, name), "ls-tree", "-r", "--name-only", ref], capture_output=True, text=True)
        return p.stdout.split() if p.returncode == 0 else []

    def stop_all(self, wait=5):
        """Stop fake processes that are still running (tunnels). Only pids the fakes recorded for themselves, and only while
        that pid still names the same process (start time recorded by the fake): a fake killed with SIGKILL leaves its pid
        behind, the OS may reuse it, and that unrelated process is never signalled. Dead pids are dropped, not waited on."""
        st = self.state()
        procs = st.get("procs", {})
        mine, dead = [], []
        for pid in sorted(set(st.get("pids", []))):
            rec = procs.get(str(pid)) or {}
            ident = rec.get("ident")
            if ident and C.alive(pid) and C.proc_ident(pid) == ident:
                mine.append(pid)
            else:
                dead.append(pid)
        if dead:
            self.forget(dead)
        for pid in mine:
            try:
                if IS_WIN:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
                else:
                    os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        t0 = time.time()
        while mine and time.time() - t0 < wait:
            gone = [p for p in mine if p not in self.state().get("pids", []) or not C.alive(p)
                    or C.proc_ident(p) != (procs.get(str(p)) or {}).get("ident")]
            mine = [p for p in mine if p not in gone]
            if mine:
                time.sleep(0.05)
        # anything that died without cleaning up (taskkill /F, SIGKILL during shutdown) leaves the state as well
        left = [p for p in self.state().get("pids", []) if not C.alive(p)]
        if left:
            self.forget(left)

    def forget(self, pids):
        """Drop dead fake pids (and their live tunnel entries) from the state."""
        pids = set(pids)

        def rm(st):
            st["pids"] = [p for p in st.get("pids", []) if p not in pids]
            for p in pids:
                st.get("procs", {}).pop(str(p), None)
            live = st.get("cloudflared", {}).get("live", {})
            for h in [h for h, v in live.items() if v.get("pid") in pids]:
                del live[h]
        self._update(rm)

    @property
    def has_exe(self):
        """True when real .exe launchers (Windows) are first on PATH instead of the .cmd shims."""
        return bool(self.winbin) and all(os.path.isfile(os.path.join(self.winbin, t + ".exe")) for t in TOOLS)

    winbin = None


def _distlib_launcher():
    """The bytes of distlib's console launcher (t64.exe / t64-arm.exe), from pip's vendored copy or distlib; None if absent."""
    import platform
    import struct
    names = ["t64-arm.exe"] if platform.machine().lower() in ("arm64", "aarch64") else []
    names += ["t64.exe"] if struct.calcsize("P") == 8 else ["t32.exe"]
    for modname in ("pip._vendor.distlib", "distlib"):
        try:
            spec = importlib.util.find_spec(modname)
        except (ImportError, ValueError):
            spec = None
        if not spec or not spec.submodule_search_locations:
            continue
        for d in spec.submodule_search_locations:
            for n in names:
                p = os.path.join(d, n)
                if os.path.isfile(p):
                    with open(p, "rb") as f:
                        return f.read()
    return None


def build_exe_launchers(dest, python=None, launcher=None):
    """Write <dest>/<tool>.exe for each fake: distlib's launcher + '#!"<python>"' + a zip whose __main__.py runs
    tests/fakes/bin/<tool>.py with the real argv (the same layout pip uses for console scripts). Returns dest, or None when no
    launcher is available. Runs on any OS (only Windows uses the result)."""
    launcher = launcher if launcher is not None else _distlib_launcher()
    if not launcher:
        return None
    python = python or sys.executable
    os.makedirs(dest, exist_ok=True)
    for t in TOOLS:
        script = os.path.join(BIN, t + ".py")
        main = ("import runpy, sys\nexe = sys.argv[0]\nsys.argv[0] = %r\nsys.path.insert(0, %r)\nimport _fakecommon\n"
                "_fakecommon.adopt_launcher(exe)\nrunpy.run_path(sys.argv[0], run_name='__main__')\n" % (script, BIN))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("__main__.py", main)
        shebang = ('#!"%s"\r\n' % python if " " in python else "#!%s\r\n" % python).encode("utf-8")
        with open(os.path.join(dest, t + ".exe"), "wb") as f:
            f.write(launcher + shebang + buf.getvalue())
    return dest


GIT_IDENTITY = "[user]\n\tname = LP QA Fake\n\temail = qa@fake.test\n[init]\n\tdefaultBranch = main\n"


def write_wrangler_config(xdg):
    p = os.path.join(xdg, ".wrangler", "config", "default.toml")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    exp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 3600))
    with open(p, "w", encoding="utf-8") as f:
        f.write('oauth_token = "fake-cf-oauth-token-for-tests-only"\nexpiration_time = "%s"\nrefresh_token = "fake-refresh"\n'
                'scopes = [ "account:read" ]\n' % exp)
    return p


def git_env(remotes_root):
    """Env vars that point github.com git URLs at local bare repos (git >= 2.31 GIT_CONFIG_COUNT; existing entries are kept)."""
    base = "file:///" + remotes_root.replace(os.sep, "/").lstrip("/") + "/"
    n = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    e = {}
    for pfx in ("https://github.com/", "git@github.com:", "ssh://git@github.com/"):
        e["GIT_CONFIG_KEY_%d" % n] = "url.%s.insteadOf" % base
        e["GIT_CONFIG_VALUE_%d" % n] = pfx
        n += 1
    e["GIT_CONFIG_COUNT"] = str(n)
    return e


@contextlib.contextmanager
def fake_bins(tmp, scenario="ok", isolate_home=True):
    """Put the fake cloudflared/wrangler/gh first on PATH (state under <tmp>/fakebins) and yield a FakeBins reader.
    isolate_home (default True) also points HOME/USERPROFILE at <tmp>/fakebins/home, so nothing finds this machine's real
    sign-ins (~/.wrangler, ~/Library/Preferences/.wrangler, ~/.config/gh, ~/.cloudflared); its .gitconfig carries a fake
    identity so git commit still works. isolate_home=False keeps the real HOME: the real sign-ins on this machine are then
    visible to the code under test, so it is refused for scenarios that sign tools out."""
    root = os.path.join(os.path.abspath(str(tmp)), "fakebins")
    os.makedirs(os.path.join(root, "xdg"), exist_ok=True)
    os.makedirs(os.path.join(root, "remotes", "github.com"), exist_ok=True)
    sc = scenario_dict(scenario)
    signed_out = not (sc["wrangler_logged_in"] and sc["gh_logged_in"] and sc["cloudflared_cert"])
    if signed_out and not isolate_home:
        raise ValueError("fake_bins: a signed-out scenario needs isolate_home=True (the real HOME has this machine's sign-ins)")
    fb = FakeBins(root, sc)
    C._save({"scenario": sc, "wrangler": {"logged_in": bool(sc["wrangler_logged_in"])},
               "gh": {"logged_in": bool(sc["gh_logged_in"]), "repos": {}}, "cloudflared": {"tunnels": {}, "live": {}, "dns": {}},
               "pids": [], "procs": {}}, root)
    path = BIN + os.pathsep + os.environ.get("PATH", "")
    if IS_WIN:
        fb.winbin = build_exe_launchers(os.path.join(root, "winbin"))
        if fb.winbin:
            path = fb.winbin + os.pathsep + path
    env = {"PATH": path, "FAKE_BINS_DIR": root, "FAKE_BINS_PYTHON": sys.executable,
           "XDG_CONFIG_HOME": os.path.join(root, "xdg"), "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    env.update(git_env(fb.remotes))
    if isolate_home:
        h = os.path.join(root, "home")
        os.makedirs(h, exist_ok=True)
        with open(os.path.join(h, ".gitconfig"), "w", encoding="utf-8") as f:
            f.write(GIT_IDENTITY)
        env.update(HOME=h, USERPROFILE=h)
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        for full, meta in (sc.get("gh_repos") or {}).items():
            o, n = full.split("/", 1)
            fb.create_remote(o, n, **{k: v for k, v in meta.items() if k in ("private", "description", "license", "branch")})
        if sc["wrangler_logged_in"]:   # wrangler's own sign-in file, like a real signed-in machine (inside the fake dir)
            write_wrangler_config(os.path.join(root, "xdg"))
        yield fb
    finally:
        fb.stop_all()
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
