"""Recipe 2: open a folder as a workspace on this computer and get its URL (the same as `lpc code .`).

    python 02_open_workspace.py [FOLDER]          # mock mode
    python 02_open_workspace.py [FOLDER] --real   # starts the real local server (127.0.0.1, nothing hosted, nothing charged)

One server per folder and kind: a second open reuses the running one (ws.reused is True) and gives a fresh one-time link.
Exit codes: 0 done, 77 lpc.open is not in this version of logicpacks yet.
"""
import os
import sys

REAL = "--real" in sys.argv
if not REAL:
    os.environ["LOGICPACKS_MOCK"] = "1"

import logicpacks as lpc  # noqa: E402


def skip(why):
    print("SKIP: " + why)
    sys.exit(77)


def main():
    if not hasattr(lpc, "open"):
        skip("lpc.open (local workspaces) is not in this version of logicpacks: it came in 1.1.0; pip install -U logicpacks")

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    folder = args[0] if args else os.path.join("lpc-cookbook-out", "project")
    os.makedirs(folder, exist_ok=True)

    ws = lpc.open(folder)                       # kind="code" (default) | "creative" | "hub"
    print("coding workspace:", ws.url)          # open it in a browser; the pairing token in it works once
    print("port", ws.port, "pid", ws.pid, "reused", ws.reused)

    again = lpc.open(folder)                    # already running: reused, new link
    print("second open reused it:", again.reused)

    studio = lpc.open(folder, kind="creative")  # Creative Studio for the same folder
    print("creative studio:", studio.url)

    # ws.open_browser() would open the link. Servers keep running after Python ends: stop them when done.
    print(ws.stop())
    print(studio.stop())


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
