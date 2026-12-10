"""App packs: a pack whose pack.yaml carries an `app:` block is a runnable app, not only an agent recipe.

pack.yaml
    name: my-crm
    version: 0.1.0
    category: web-development
    summary: A CRM my team runs itself
    app:
      title: My CRM
      logo: https://example.com/logo.svg     # https URL, or the key of a catalogue app (n8n, wordpress, ...)
      image: https://example.com/shot.png    # screenshot, same rule
      alt_to: [Salesforce, HubSpot]          # what it replaces
      outcome: Keep track of customers       # or what it gets done
      role: app                              # app | frontend | backend
      run:
        launcher: wordpress                  # an app already on the Machines `apps` image (runs today), or:
        # repo: https://github.com/owner/repo
        # compose: compose.yaml              # path inside the repo
        # image: ghcr.io/owner/app:1.2       # instead of repo + compose
        # port: 3000
        # health: /healthz
      env: [DATABASE_URL]                    # NAMES only; values come from the person's vault or the machine
      keys: managed                          # the machine gets LOGICPACKS_API_KEY from the managed keys service
      prompt: Add a contact called Sara.     # what to tell the agent inside the machine (optional)
      # frontend only: the private pack whose API this app calls. The reference itself is kept private.
      backend: my-private-space/my-crm-api
      backend_env: BACKEND_URL
      # backend only: where the owner's running instance answers. Kept private; given only to launches of the front end.
      api:
        url: https://crm-api.example.com

The public part travels with the pack listing. The private part (backend reference, api url) is stored apart and is
only ever given to the owner, or resolved inside a launch of the front end. Used by `lp push` (lint) and the registry.
"""
import re

ROLES = ("app", "frontend", "backend")
LAUNCHERS = ("n8n", "wordpress", "umami", "listmonk", "excalidraw")   # on the Machines `apps` image today
KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
ENV = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
URL = re.compile(r"^https://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9._~%!$&'()*+,;=:@/?#-]*)?$")
REPO = re.compile(r"^https://(github\.com|gitlab\.com|codeberg\.org)/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+?(\.git)?/?$")
IMAGE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,120}(:[A-Za-z0-9._-]{1,60})?(@sha256:[a-f0-9]{64})?$")
RELPATH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
REF = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}/[a-z0-9][a-z0-9-]{0,62}$")
MANAGED_KEY = "LOGICPACKS_API_KEY"


def _s(v, n, what):
    if v is None:
        return None
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        raise ValueError("app.%s must be text" % what)
    v = " ".join(str(v).split())
    if len(v) > n:
        raise ValueError("app.%s is too long (%d characters at most)" % (what, n))
    return v or None


def _asset(v, what):
    v = _s(v, 300, what)
    if v is None:
        return None
    if KEY.match(v) or (URL.match(v) and ".." not in v):
        return v
    raise ValueError("app.%s must be an https URL or a catalogue key" % what)


def clean(app):
    """(public, private) for a valid `app:` block; raises ValueError with a line a person can act on."""
    if not isinstance(app, dict):
        raise ValueError("app must be a mapping (title, run, ...)")
    unknown = set(app) - {"title", "logo", "image", "alt_to", "outcome", "role", "run", "env", "keys", "prompt",
                          "backend", "backend_env", "api"}
    if unknown:
        raise ValueError("app: unknown field %s" % sorted(unknown)[0])
    pub = {}
    for k, n in (("title", 60), ("outcome", 120), ("prompt", 600)):
        v = _s(app.get(k), n, k)
        if v:
            pub[k] = v
    for k in ("logo", "image"):
        v = _asset(app.get(k), k)
        if v:
            pub[k] = v
    alt = app.get("alt_to") or []
    if isinstance(alt, str):
        alt = [alt]
    if not isinstance(alt, list) or len(alt) > 6:
        raise ValueError("app.alt_to is a list of up to 6 product names")
    alt = [_s(x, 40, "alt_to") for x in alt]
    if any(not x for x in alt):
        raise ValueError("app.alt_to is a list of product names")
    if alt:
        pub["alt_to"] = alt
    role = app.get("role") or "app"
    if role not in ROLES:
        raise ValueError("app.role: app | frontend | backend")
    pub["role"] = role

    run = app.get("run")
    if not isinstance(run, dict) or not run:
        raise ValueError("app.run says how it starts: launcher: <app>, or repo + compose + port, or image + port")
    if set(run) - {"launcher", "repo", "compose", "image", "port", "health"}:
        raise ValueError("app.run: unknown field %s" % sorted(set(run) - {"launcher", "repo", "compose", "image", "port", "health"})[0])
    out = {}
    if run.get("launcher"):
        if len(run) > 1:
            raise ValueError("app.run.launcher stands alone (the launcher knows the port)")
        if not KEY.match(str(run["launcher"])):
            raise ValueError("app.run.launcher is the key of a LogicPacks app (%s)" % ", ".join(LAUNCHERS))
        out["launcher"] = str(run["launcher"])
    else:
        if bool(run.get("repo")) == bool(run.get("image")):
            raise ValueError("app.run needs one of: launcher, repo (+ compose), image")
        if run.get("repo"):
            if not REPO.match(str(run["repo"])):
                raise ValueError("app.run.repo must be an https GitHub, GitLab or Codeberg repo URL (no credentials in it)")
            out["repo"] = str(run["repo"])
            comp = str(run.get("compose") or "compose.yaml")
            if not RELPATH.match(comp) or ".." in comp.split("/"):
                raise ValueError("app.run.compose is a path inside the repo")
            out["compose"] = comp
        else:
            if run.get("compose"):
                raise ValueError("app.run.compose goes with repo, not image")
            if not IMAGE.match(str(run["image"])):
                raise ValueError("app.run.image must be a container image reference")
            out["image"] = str(run["image"])
        try:
            port = int(run.get("port"))
        except (TypeError, ValueError):
            port = 0
        if not 1 <= port <= 65535:
            raise ValueError("app.run.port is the port the app listens on (1-65535)")
        out["port"] = port
        h = _s(run.get("health"), 120, "run.health")
        if h:
            if not h.startswith("/") or " " in h:
                raise ValueError("app.run.health is a path such as /healthz")
            out["health"] = h
    pub["run"] = out

    env = app.get("env") or []
    if not isinstance(env, list) or len(env) > 24 or not all(isinstance(e, str) and ENV.match(e) for e in env):
        raise ValueError("app.env is a list of up to 24 env NAMES (never values)")
    keys = app.get("keys")
    if keys not in (None, False, "", "none", "managed", True):
        raise ValueError("app.keys: managed | none")
    managed = keys in ("managed", True) or MANAGED_KEY in env
    env = sorted(set(env) | ({MANAGED_KEY} if managed else set()))
    if env:
        pub["env"] = env
    pub["keys"] = "managed" if managed else "none"

    priv = {}
    if app.get("backend") is not None:
        if role != "frontend":
            raise ValueError("app.backend is for role: frontend")
        if not REF.match(str(app["backend"])):
            raise ValueError("app.backend is <space>/<pack> of your private backend pack")
        priv["backend"] = str(app["backend"])
        be = str(app.get("backend_env") or "BACKEND_URL")
        if not ENV.match(be):
            raise ValueError("app.backend_env is an env NAME")
        priv["backend_env"] = be
        pub["has_backend"] = True
    elif app.get("backend_env") is not None:
        raise ValueError("app.backend_env needs app.backend")
    if app.get("api") is not None:
        if role != "backend":
            raise ValueError("app.api is for role: backend")
        api = app["api"]
        if not isinstance(api, dict) or set(api) - {"url"}:
            raise ValueError("app.api: {url: https://...}")
        if not URL.match(str(api.get("url") or "")):
            raise ValueError("app.api.url must be an https URL")
        priv["api_url"] = str(api["url"]).rstrip("/")
    return pub, priv


def runs_today(pub):
    return ((pub or {}).get("run") or {}).get("launcher") in LAUNCHERS
