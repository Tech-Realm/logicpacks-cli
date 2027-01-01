#!/usr/bin/env python3
"""A fake `wrangler` for lpc deploy tests (LP_WRANGLER="python3 <this file>"). Talks to tests/fakeconn.py ($FAKECONN).

pages deploy DIR --project-name N --branch B   -> uploads DIR's files to the fake, prints a pages.dev URL
deploy --name N                                -> marks the Worker deployed, prints its workers.dev URL
login --help                                   -> mentions --device (cflogin's probe)
It exits 1 unless CLOUDFLARE_API_TOKEN is the fake's token (the token must come in through the environment) and
appends its argv to $FAKEWRANGLER_LOG (tests check that no token is in argv).
"""
import json
import os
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
    if os.environ.get("CLOUDFLARE_API_TOKEN") != CF_TOKEN:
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
        return 0
    if argv[0] == "deploy":
        name = opt(argv, "--name")
        post("worker_deployed", {"name": name})
        print("Uploaded %s\nDeployed %s triggers\n  https://%s.testsub.workers.dev" % (name, name, name))
        return 0
    print("fake wrangler: unknown %s" % argv)
    return 2


sys.exit(main(sys.argv[1:]))
