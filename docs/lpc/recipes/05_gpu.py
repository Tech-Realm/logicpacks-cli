"""Recipe 5: rent a GPU, run a command on it, stop it (the same as `lpc gpu RTX4090`).

    python 05_gpu.py                   # mock mode: nothing is rented, nothing is charged
    python 05_gpu.py --real            # real: which account would pay and the caps, rents nothing
    python 05_gpu.py --real --yes      # real: rents it (capped), runs nvidia-smi, stops it

Who pays: your own GPU provider account (a Vast key in this computer's vault) first, else LogicPacks credits when you
are signed in and the API answers. Every rent has a cap (max_usd) and stops by itself after `minutes`.
Exit codes: 0 done.
"""
import os
import sys

REAL = "--real" in sys.argv
GO = not REAL or "--yes" in sys.argv
if not REAL:
    os.environ["LOGICPACKS_MOCK"] = "1"

import logicpacks as lpc  # noqa: E402


def main():
    if hasattr(lpc.gpu, "rent"):
        plan = lpc.gpu.rent("RTX4090", minutes=10, max_usd=1, dry_run=True)      # rents nothing
        print(plan)
        if GO:
            # `with` stops the GPU even if a command fails.
            with lpc.gpu.rent("RTX4090", minutes=10, max_usd=1) as s:
                print(s)
                rc = s.run("nvidia-smi")                                       # output shows live; returns the exit code
                print("exit code", rc, "cost so far", s.cost)
                print("ssh:", s.ssh_argv())                                    # connect from your own terminal
            print("stopped:", s.stopped)
    else:
        # Older SDK: GPU credits only.
        print(lpc.gpu.price("RTX 3060", minutes=10))                          # the most it can cost; starts nothing
        if GO:
            g = lpc.gpu.launch("RTX 3060", minutes=10, max_credits=3, confirm=True)
            try:
                print("exit code", lpc.gpu.exec("nvidia-smi"))
            finally:
                lpc.gpu.stop()
            print(lpc.gpu.status())


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
