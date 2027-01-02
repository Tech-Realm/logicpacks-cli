"""Recipe 6: deploy a folder (the same as `lpc deploy`).

    python 06_deploy.py [FOLDER]                # mock mode (makes a tiny static site when FOLDER is not given)
    python 06_deploy.py FOLDER --real           # real: shows the plan, uploads nothing
    python 06_deploy.py FOLDER --real --yes     # real: deploys

target="cloudflare" puts the frontend on YOUR Cloudflare Pages with your own wrangler sign-in (`lpc connect cloudflare`);
nothing goes through LogicPacks. target=None picks LogicPacks Deploy when the API answers and you are signed in, else your
Cloudflare.
Exit codes: 0 done.
"""
import inspect
import os
import sys

REAL = "--real" in sys.argv
GO = not REAL or "--yes" in sys.argv
if not REAL:
    os.environ["LOGICPACKS_MOCK"] = "1"

import logicpacks as lpc  # noqa: E402


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        site = args[0]
    else:
        site = os.path.join("lpc-cookbook-out", "hello-site")
        os.makedirs(site, exist_ok=True)
        with open(os.path.join(site, "index.html"), "w") as f:
            f.write("<!doctype html><title>hello</title><h1>Hello from lpc</h1>\n")

    print(lpc.deploy(site, dry_run=True))                     # what would go up; uploads nothing

    if GO:
        has_target = "target" in inspect.signature(lpc.deploy.deploy).parameters
        d = lpc.deploy(site, target="cloudflare") if has_target else lpc.deploy(site)
        print(d)
        print("live at:", d.url)
        assert d.url, "no URL came back"


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
