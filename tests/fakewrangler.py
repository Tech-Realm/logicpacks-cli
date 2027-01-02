#!/usr/bin/env python3
"""A fake `wrangler` for lpc deploy tests (LP_WRANGLER="python3 <this file>"). Talks to tests/fakeconn.py ($FAKECONN).

pages deploy DIR --project-name N --branch B   -> uploads DIR's files to the fake, prints a pages.dev URL
deploy [--name N] [--config F]                 -> reads wrangler.toml (or F) in the cwd like the real one: fails when `main` is
                                                  missing, sends main's source to the fake, prints the workers.dev URL
                                                  (FAKEWRANGLER_FAIL=net|auth makes it fail like wrangler does offline / with a bad token)
versions upload [SCRIPT] --name N [--preview-alias A] [--config F]
                                               -> a Worker version that is NOT deployed: prints "Worker Version ID", "Version
                                                  Preview URL" and "Version Preview Alias URL" like wrangler 3.78+
                                                  (FAKEWRANGLER_PREVIEW=off: Preview URLs turned off, no URL lines printed;
                                                  FAKEWRANGLER_NEW_WORKER=refuse: a Worker never deployed is refused with
                                                  code 10007 like the Cloudflare API; FAKEWRANGLER_VERSION_ID=0: no ID line)
pages deploy ... --branch B (not main)          -> also prints "Deployment alias URL" (FAKEWRANGLER_PAGES_ALIAS=0: an older wrangler)
login --help                                   -> mentions --device (cflogin's probe)
It exits 1 unless CLOUDFLARE_API_TOKEN is the fake's token (the token must come in through the environment) and
appends its argv to $FAKEWRANGLER_LOG (tests check that no token is in argv).
"""
import json
import os
import re
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if hasattr(sys.stdout, "reconfigure"):   # wrangler (node) writes UTF-8; a Windows console code page cannot encode its sparkles
    sys.stdout.reconfigure(encoding="utf-8")
from fakeconn import CF_TOKEN  # noqa: E402


def post(what, d):
    req = urllib.request.Request(os.environ["FAKECONN"] + "/__fake/" + what, data=json.dumps(d).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def opt(argv, k, default=None):
    return argv[argv.index(k) + 1] if k in argv else default


def main(argv):
    if os.environ.get("FAKEWRANGLER_LOG"):
        with open(os.environ["FAKEWRANGLER_LOG"], "a") as f:
            f.write(json.dumps(argv) + "\n")
    if argv[:2] == ["login", "--help"]:
        print("wrangler login [--device]")
        return 0
    if os.environ.get("CLOUDFLARE_API_TOKEN") != CF_TOKEN or os.environ.get("FAKEWRANGLER_FAIL") == "auth":
        print("X [ERROR] Authentication error [code: 10000]")
        return 1
    if argv[:2] == ["pages", "deploy"]:
        d = argv[2]
        files = {}
        for base, _, fs in os.walk(d):
            for f in fs:
                p = os.path.join(base, f)
                files[os.path.relpath(p, d).replace(os.sep, "/")] = open(p, encoding="utf-8", errors="replace").read()
        r = post("pages_deployed", {"project": opt(argv, "--project-name"), "branch": opt(argv, "--branch", "main"), "files": files})
        print("Uploaded %d files\n\u2728 Deployment complete! Take a peek over at %s" % (len(files), r["url"]))
        if r.get("alias_url") and os.environ.get("FAKEWRANGLER_PAGES_ALIAS") != "0":   # wrangler >= 3.x prints the branch alias
            print("\u2728 Deployment alias URL: %s" % r["alias_url"])
        return 0
    if argv[:2] == ["versions", "upload"]:
        if os.environ.get("FAKEWRANGLER_FAIL") == "net":
            print("X [ERROR] A request to the Cloudflare API failed.\n  TypeError: fetch failed (ENOTFOUND api.cloudflare.com)")
            return 1
        rest = argv[2:]
        script = rest[0] if rest and not rest[0].startswith("-") else None
        name, main = opt(argv, "--name"), script
        cfg = opt(argv, "--config") or ("wrangler.toml" if not script and os.path.isfile("wrangler.toml") else None)
        if cfg and os.path.isfile(cfg):
            txt = open(cfg, encoding="utf-8").read()
            if cfg.endswith(".toml"):
                top = txt.split("\n[", 1)[0]
                g = lambda k: (re.search(r'^\s*%s\s*=\s*["\']([^"\']+)' % k, top, re.M) or [None, None])[1]
                name, main = name or g("name"), g("main")
            else:
                d = json.loads(re.sub(r"(?m)^\s*//.*$", "", txt))
                name, main = name or d.get("name"), d.get("main")
        if not main or not os.path.isfile(main):
            print("X [ERROR] Missing entry-point to Worker script or to assets directory")
            return 1
        if script and not opt(argv, "--compatibility-date"):
            print("X [ERROR] A compatibility_date is required when publishing.")
            return 1
        alias = opt(argv, "--preview-alias")
        previews = os.environ.get("FAKEWRANGLER_PREVIEW") != "off"   # off: the Worker has Preview URLs turned off
        r = post("worker_version", {"name": name, "alias": alias, "main": open(main, encoding="utf-8").read(), "previews": previews,
                                    "must_exist": os.environ.get("FAKEWRANGLER_NEW_WORKER") == "refuse"})
        if r.get("missing"):
            print("X [ERROR] A request to the Cloudflare API (/accounts/acc/workers/scripts/%s/versions) failed.\n"
                  "  This Worker does not exist on your account. [code: 10007]" % name)
            return 1
        print("Total Upload: 0.19 KiB / gzip: 0.16 KiB\nWorker Startup Time: 1 ms\nUploaded %s (0.42 sec)" % name)
        if os.environ.get("FAKEWRANGLER_VERSION_ID") != "0":
            print("Worker Version ID: %s" % r["id"])
        if previews:
            print("Version Preview URL: %s" % r["version_url"])
            if r.get("alias_url"):
                print("Version Preview Alias URL: %s" % r["alias_url"])
        return 0
    if argv[0] == "deploy":
        if os.environ.get("FAKEWRANGLER_FAIL") == "net":
            print("X [ERROR] A request to the Cloudflare API failed.\n  TypeError: fetch failed (ENOTFOUND api.cloudflare.com)")
            return 1
        name, main = opt(argv, "--name"), None
        cfg = opt(argv, "--config") or ("wrangler.toml" if os.path.isfile("wrangler.toml") else None)
        if cfg and os.path.isfile(cfg):
            txt = open(cfg, encoding="utf-8").read()
            if cfg.endswith(".toml"):
                top = txt.split("\n[", 1)[0]
                g = lambda k: (re.search(r'^\s*%s\s*=\s*["\']([^"\']+)' % k, top, re.M) or [None, None])[1]
                name, main = name or g("name"), g("main")
            else:
                d = json.loads(re.sub(r"(?m)^\s*//.*$", "", txt))
                name, main = name or d.get("name"), d.get("main")
            if main and not os.path.isfile(main):
                print("X [ERROR] The entry-point file at \"%s\" was not found." % main)
                return 1
        src = open(main, encoding="utf-8").read() if main else ""
        post("worker_deployed", {"name": name, "main": src})
        print("Uploaded %s\nDeployed %s triggers\n  https://%s.testsub.workers.dev" % (name, name, name))
        return 0
    print("fake wrangler: unknown %s" % argv)
    return 2


sys.exit(main(sys.argv[1:]))
