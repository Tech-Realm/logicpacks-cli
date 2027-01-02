"""Recipe 7: push a folder to GitHub (the same as `lpc push`).

    python 07_push.py                               # mock mode: nothing is committed or pushed
    python 07_push.py FOLDER --repo me/site --real  # real: commits and pushes with YOUR gh/git sign-in

push never sends anything to LogicPacks: it runs your git and gh. A folder that is not a git repo becomes one (branch main),
a missing repo is made (private unless private=False). Files that look like secrets (.env, private keys) stop the push
unless they are in .gitignore.
Exit codes: 0 done, 77 lpc.push is not in this version of logicpacks yet.
"""
import os
import sys

REAL = "--real" in sys.argv
if not REAL:
    os.environ["LOGICPACKS_MOCK"] = "1"

import logicpacks as lpc  # noqa: E402


def main():
    if not hasattr(lpc, "push"):
        print("SKIP: lpc.push is not in this version of logicpacks: it came in 1.1.0; pip install -U logicpacks")
        sys.exit(77)

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    repo = sys.argv[sys.argv.index("--repo") + 1] if "--repo" in sys.argv else "me/hello-site"
    args = [a for a in args if a != repo]
    folder = args[0] if args else os.path.join("lpc-cookbook-out", "hello-site")
    os.makedirs(folder, exist_ok=True)
    if not os.listdir(folder):
        with open(os.path.join(folder, "README.md"), "w") as f:
            f.write("# hello-site\n")

    r = lpc.push(folder, repo=repo, private=True, message="first version")
    print(r)
    print("repo:", r.url, "made now:", r.created)


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
