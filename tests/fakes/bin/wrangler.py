#!/usr/bin/env python3
"""A fake `wrangler` (Cloudflare's CLI) for tests, put first on PATH by tests/fakes/bins.py fake_bins().

  wrangler --version                                   4.54.0
  wrangler login --help                                mentions --device (lp/cflogin.py probes for it)
  wrangler login [--device]                            device mode prints the verify link and "enter the code:\\n  CODE" exactly
                                                       where lp/cflogin.py's URL_RE / CODE_RE look; then signs in (state file +
                                                       a wrangler config under $XDG_CONFIG_HOME when that is inside the fake dir)
  wrangler logout
  wrangler whoami [--json]                             {"loggedIn", "authType", "email", "accounts": [{id, name}]}
  wrangler auth token --json                           {"type": "oauth", "token": ...} (a fake token)
  wrangler pages deploy DIR --project-name N [--branch B]   "Deployment complete! Take a peek over at https://<id>.N.pages.dev"
  wrangler pages project create N | list [--json] | delete N
  wrangler deploy [--name N] [script]                  Workers: "https://N.<sub>.workers.dev" (name/main from wrangler.toml|json)
  wrangler delete [--name N]
Signed in = state.json["wrangler"]["logged_in"] (from the scenario, changed by login/logout) or CLOUDFLARE_API_TOKEN in the
environment (when the scenario sets cf_api_token, only that value works). Scenario keys: cf_email, cf_accounts,
workers_subdomain, wrangler_login_delay, wrangler_login_denied, cf_api_token.
"""
import hashlib
import json
import os
import random
import re
import sys
import time
import uuid

import _fakecommon as C

VERSION = "4.54.0"
FULL = []
VALUE_FLAGS = ("--project-name", "--branch", "--commit-hash", "--commit-message", "--name", "--config", "-c", "--env", "-e",
               "--production-branch", "--compatibility-date", "--main", "--account-id", "--scopes")
FAKE_OAUTH = "fake-cf-oauth-token-for-tests-only"
NOT_LOGGED_IN = ("\u2718 [ERROR] In a non-interactive environment, it's necessary to set a CLOUDFLARE_API_TOKEN environment variable "
                 "for wrangler to work. Please go to https://developers.cloudflare.com/fundamentals/api/get-started/create-token/ "
                 "for instructions on how to create an api token, and assign its value to CLOUDFLARE_API_TOKEN.")


def ws():
    return C.load().get("wrangler", {})


def api_token_ok():
    t = os.environ.get("CLOUDFLARE_API_TOKEN")
    want = C.scen("cf_api_token")
    return bool(t) and (want is None or t == want)


def logged_in():
    return api_token_ok() or bool(ws().get("logged_in"))


def accounts():
    return C.scen("cf_accounts") or [{"id": "0123456789abcdef0123456789abcdef", "name": "QA Fake Account"}]


def banner():
    C.say(" \u26c5\ufe0f wrangler %s\n%s" % (VERSION, "\u2500" * 19))


def config_file():
    """wrangler's own sign-in file, only ever inside the fake dir (never the real ~/.config/.wrangler)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if not xdg or not os.path.realpath(xdg).startswith(os.path.realpath(C.fake_dir())):
        return None
    return os.path.join(xdg, ".wrangler", "config", "default.toml")


def set_login(on):
    C.update(lambda st: st.setdefault("wrangler", {}).__setitem__("logged_in", on))
    p = config_file()
    if not p:
        return
    if on:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        exp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 3600))
        with open(p, "w", encoding="utf-8") as f:
            f.write('oauth_token = "%s"\nexpiration_time = "%s"\nrefresh_token = "fake-refresh"\nscopes = [ "account:read" ]\n'
                    % (FAKE_OAUTH, exp))
    elif os.path.isfile(p):
        os.remove(p)


def fail(msg, code=1):
    C.say(msg, err=True)
    return code


def need_login():
    if logged_in():
        return None
    C.log("wrangler", FULL, event="not_logged_in")
    return fail(NOT_LOGGED_IN)


def read_config(cwd):
    """(name, main) from wrangler.toml / wrangler.json(c) in cwd."""
    for f in ("wrangler.toml", "wrangler.json", "wrangler.jsonc"):
        p = os.path.join(cwd, f)
        if not os.path.isfile(p):
            continue
        txt = open(p, encoding="utf-8").read()
        if f.endswith(".toml"):
            top = re.split(r"^\s*\[", txt, maxsplit=1, flags=re.M)[0]
            g = lambda k: (re.search(r'^\s*%s\s*=\s*["\']([^"\']+)' % k, top, re.M) or [None, None])[1]
            return g("name"), g("main")
        d = json.loads(re.sub(r"(?m)^\s*//.*$", "", txt))
        return d.get("name"), d.get("main")
    return None, None


def login(argv):
    if "--help" in argv or "-h" in argv:
        C.say("wrangler login\n\n\U0001f513 Login to Cloudflare\n\nOPTIONS\n      --scopes-list  List all the available OAuth scopes "
              "with descriptions\n      --scopes       Pick the set of applicable OAuth scopes when logging in  [array]\n"
              "      --device       Sign in with a device code (no browser callback on this machine)  [boolean]")
        return 0
    banner()
    if "--device" in argv:
        code = "%04X-%04X" % (random.getrandbits(16), random.getrandbits(16))
        C.say("Attempting to login via OAuth (device)...\nOpen this link in your browser: "
              "https://dash.cloudflare.com/oauth2/device/verify?user_code=%s\nand enter the code:\n  %s" % (code, code))
        C.update(lambda st: st.setdefault("wrangler", {}).__setitem__("device_code", code))
    else:
        C.say("Attempting to login via OAuth...\nOpening a link in your default browser: https://dash.cloudflare.com/oauth2/auth?"
              "response_type=code&client_id=54d11594-84e4-41aa-b438-e81b8fa78ee7&state=fake")
    time.sleep(float(C.scen("wrangler_login_delay", 0) or 0))
    if C.scen("wrangler_login_denied"):
        return fail("\u2718 [ERROR] Error: Consent denied. You must grant consent to Wrangler in order to login.\n"
                    "If you don't want to do this consider passing an API token via the `CLOUDFLARE_API_TOKEN` environment variable")
    set_login(True)
    C.say("Successfully logged in.")
    return 0


def whoami(argv):
    tok = api_token_ok()
    li = logged_in()
    d = {"loggedIn": li}
    if li:
        d.update(authType="User API Token" if tok else "OAuth Token", email=C.scen("cf_email", "qa@fake.test"), accounts=accounts())
    if "--json" in argv:
        C.say(json.dumps(d, indent=2))
        return 0
    banner()
    C.say("Getting User settings...")
    if not li:
        C.say("You are not authenticated. Please run `wrangler login`.")
        return 0
    C.say("\U0001f44b You are logged in with an %s, associated with the email %s." % (d["authType"], d["email"]))
    C.say("\u250c" + "\u2500" * 40 + "\u2510")
    C.say("\u2502 Account Name \u2502 Account ID \u2502")
    for a in d["accounts"]:
        C.say("\u2502 %s \u2502 %s \u2502" % (a["name"], a["id"]))
    C.say("\u2514" + "\u2500" * 40 + "\u2518")
    return 0


def pages(argv):
    pos = C.positional(argv, VALUE_FLAGS)
    sub = pos[1] if len(pos) > 1 else None
    if sub in ("deploy", "publish"):
        r = need_login()
        if r is not None:
            return r
        d = pos[2] if len(pos) > 2 else None
        name = C.opt(argv, "--project-name")
        if not d or not os.path.isdir(d):
            return fail("\u2718 [ERROR] The directory specified %r does not exist." % d)
        if not name:
            return fail("\u2718 [ERROR] Must specify a project name.")
        branch = C.opt(argv, "--branch") or "main"
        files = {}
        for base, _, fs in os.walk(d):
            for f in fs:
                p = os.path.join(base, f)
                with open(p, "rb") as fh:
                    files[os.path.relpath(p, d).replace(os.sep, "/")] = hashlib.sha256(fh.read()).hexdigest()
        dep = "%08x" % random.getrandbits(32)
        url = "https://%s.%s.pages.dev" % (dep, name)

        def rec(st):
            w = st.setdefault("wrangler", {})
            prj = w.setdefault("projects", {}).setdefault(name, {"name": name, "production_branch": "main", "subdomain": "%s.pages.dev" % name})
            w.setdefault("pages", []).append({"project": name, "branch": branch, "id": dep, "url": url, "files": files, "dir": os.path.abspath(d)})
            return prj["production_branch"]
        prod = C.update(rec)
        C.log("wrangler", FULL, event="pages_deploy", project=name, branch=branch, url=url, files=sorted(files))
        C.say("\u2728 Success! Uploaded %d files (0 already uploaded) (0.42 sec)\n\n\U0001f30e Deploying...\n"
              "\u2728 Deployment complete! Take a peek over at %s" % (len(files), url))
        if branch != prod:
            C.say("\u2728 Deployment alias URL: https://%s.%s.pages.dev" % (re.sub(r"[^a-z0-9-]", "-", branch.lower())[:28].strip("-"), name))
        return 0
    if sub == "project":
        r = need_login()
        if r is not None:
            return r
        act = pos[2] if len(pos) > 2 else None
        if act == "create":
            name = pos[3] if len(pos) > 3 else None
            pb = C.opt(argv, "--production-branch") or "main"

            def mk(st):
                ps = st.setdefault("wrangler", {}).setdefault("projects", {})
                if name in ps:
                    return False
                ps[name] = {"name": name, "production_branch": pb, "subdomain": "%s.pages.dev" % name}
                return True
            ok = C.update(mk)
            C.log("wrangler", FULL, event="pages_project_create", project=name, created=ok)
            if not ok:
                return fail("\u2718 [ERROR] A request to the Cloudflare API (/accounts/x/pages/projects) failed.\n"
                            "  A project with this name already exists. Choose a different project name. [code: 8000002]")
            C.say("\u2728 Successfully created the '%s' project. It will be available at https://%s.pages.dev/ once you create "
                  "your first deployment." % (name, name))
            return 0
        if act == "list":
            ps = list(ws().get("projects", {}).values())
            C.log("wrangler", FULL, event="pages_project_list")
            if "--json" in argv:
                C.say(json.dumps([{"Project Name": p["name"], "Project Domains": p["subdomain"], "Git Provider": "No"} for p in ps]))
            else:
                for p in ps:
                    C.say("\u2502 %s \u2502 %s \u2502 No \u2502" % (p["name"], p["subdomain"]))
            return 0
        if act == "delete":
            name = pos[3] if len(pos) > 3 else None
            C.update(lambda st: st.setdefault("wrangler", {}).setdefault("projects", {}).pop(name, None))
            C.log("wrangler", FULL, event="pages_project_delete", project=name)
            C.say("Successfully deleted %s" % name)
            return 0
    C.log("wrangler", FULL, event="unknown")
    return fail("fake wrangler: unknown pages command %s" % pos, 2)


def deploy(argv):
    r = need_login()
    if r is not None:
        return r
    cfg_name, cfg_main = read_config(os.getcwd())
    pos = C.positional(argv, VALUE_FLAGS)
    name = C.opt(argv, "--name") or cfg_name
    main = (pos[1] if len(pos) > 1 else None) or cfg_main
    if not main:
        return fail("\u2718 [ERROR] Missing entry-point to Worker script or to assets directory")
    if not name:
        return fail("\u2718 [ERROR] You need to provide a name of your worker. Either pass it as a cli arg with `--name <name>` "
                    "or in your config file as `name = \"<name>\"`")
    sub = C.scen("workers_subdomain", "qa-fake")
    if not sub:
        return fail("\u2718 [ERROR] You need to register a workers.dev subdomain before publishing to workers.dev")
    vid = str(uuid.uuid4())
    url = "https://%s.%s.workers.dev" % (name, sub)
    C.update(lambda st: st.setdefault("wrangler", {}).setdefault("workers", {}).__setitem__(name, {"name": name, "main": main,
                                                                                                "url": url, "version": vid}))
    C.log("wrangler", FULL, event="worker_deploy", name=name, url=url)
    banner()
    C.say("Total Upload: 0.19 KiB / gzip: 0.16 KiB\nUploaded %s (1.02 sec)\nDeployed %s triggers (0.31 sec)\n  %s\n"
          "Current Version ID: %s" % (name, name, url, vid))
    return 0


def delete(argv):
    r = need_login()
    if r is not None:
        return r
    name = C.opt(argv, "--name") or read_config(os.getcwd())[0]
    had = C.update(lambda st: st.setdefault("wrangler", {}).setdefault("workers", {}).pop(name, None))
    C.log("wrangler", FULL, event="worker_delete", name=name, existed=bool(had))
    if not had:
        return fail("\u2718 [ERROR] This Worker does not exist on your account. [code: 10007]")
    C.say("Successfully deleted %s" % name)
    return 0


def main(argv):
    FULL[:] = argv
    C.utf8_stdio()
    cmd = argv[0] if argv else "--help"
    if cmd in ("--version", "-v", "version"):
        C.log("wrangler", argv, event="version")
        C.say(VERSION)
        return 0
    if cmd == "login":
        C.log("wrangler", argv, event="login_help" if "--help" in argv else "login")
        return login(argv[1:])
    if cmd == "logout":
        C.log("wrangler", argv, event="logout")
        set_login(False)
        banner()
        C.say("Successfully logged out.")
        return 0
    if cmd == "whoami":
        C.log("wrangler", argv, event="whoami")
        return whoami(argv[1:])
    if argv[:2] == ["auth", "token"]:
        C.log("wrangler", argv, event="auth_token")
        if api_token_ok():
            d = {"type": "api_token", "token": os.environ["CLOUDFLARE_API_TOKEN"]}
        elif ws().get("logged_in"):
            d = {"type": "oauth", "token": FAKE_OAUTH}
        else:
            return fail("\u2718 [ERROR] Not logged in. Please run `wrangler login`.")
        C.say(json.dumps(d) if "--json" in argv else d["token"])
        return 0
    if cmd == "pages":
        return pages(argv)
    if cmd == "deploy":
        return deploy(argv)
    if cmd == "delete":
        return delete(argv)
    C.log("wrangler", argv, event="unknown")
    return fail("fake wrangler: unknown command %s" % argv, 2)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
