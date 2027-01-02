"""Builds the site staging copy of lpc's llms files (served at logicpacks.io/lpc/ by the site owner; nothing is deployed here):

  docs/lpc/site-staging/lpc/llms.txt       `python -m lp.lpc.cmd_agent_help --llms` (generated from lp/lpc/spec.py, the same
                                           text as the packaged lp/lpc/llms.txt) plus a "Full reference" link section
  docs/lpc/site-staging/lpc/llms-full.md   a copy of docs/lpc/llms-full.md

  python docs/lpc/build_site_llms.py           write both files
  python docs/lpc/build_site_llms.py --print   print the llms.txt it would write (tests compare it with the staged file)
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
STAGE = os.path.join(HERE, "site-staging", "lpc")
FULL = os.path.join(HERE, "llms-full.md")
SITE = "https://logicpacks.io/lpc/"

FULL_SECTION = [
    "## Full reference",
    "",
    "- [lpc full reference](%sllms-full.md): every command with its flags, JSON fields and exit codes, how lpc picks your own"
    " keys or LogicPacks credits, and recipes an agent can run as written" % SITE,
    "",
]


def agent_help_llms():
    """The generator's llms.txt, run in a clean environment so no local setting changes it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_", "PYTHON"))}
    env["PYTHONPATH"] = ROOT
    p = subprocess.run([sys.executable, "-m", "lp.lpc.cmd_agent_help", "--llms"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=120)
    if p.returncode != 0:
        sys.exit("lp.lpc.cmd_agent_help --llms failed (%d): %s" % (p.returncode, p.stderr.decode("utf-8", "replace")[-2000:]))
    return p.stdout.decode("utf-8").replace("\r\n", "\n")


def build():
    lines = agent_help_llms().split("\n")
    at = lines.index("## Optional") if "## Optional" in lines else len(lines)
    return "\n".join(lines[:at] + FULL_SECTION + lines[at:])


def main(argv):
    text = build()
    if argv == ["--print"]:
        sys.stdout.buffer.write(text.encode("utf-8"))
        return 0
    if argv:
        sys.exit("usage: python docs/lpc/build_site_llms.py [--print]")
    os.makedirs(STAGE, exist_ok=True)
    with open(FULL, encoding="utf-8") as f:
        full = f.read()
    for name, body in (("llms.txt", text), ("llms-full.md", full)):
        p = os.path.join(STAGE, name)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        print("wrote %s" % os.path.relpath(p, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
