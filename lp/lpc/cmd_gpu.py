"""`lpc gpu` (M5): rent a GPU with your own provider key (Vast, RunPod, Lambda, TensorDock, Modal; LogicPacks credits when the account says so) and get a
terminal on it. The work is in lp/gpurent; this maps it onto lpc's conventions (lp/lpc/out.py): --json, --yes, exit codes."""
from . import out

SPEC = {
    "summary": "rent a GPU with your own provider key (or LogicPacks credits) and open a terminal on it (or sync this folder, write a "
               "note, move the workspace); stop shows the cost. Agents: --yes --json -- COMMAND runs it and stops; --yes --json alone "
               "leaves it running (ssh in the answer) until lpc gpu stop ID, the idle stop or --hours",
    "usage": "lpc gpu [GPU] [--max-price N] [--hours N] [--idle MIN | --no-idle-stop] [--image pytorch|cuda|base] [--open] "
             "[--keep] [--sync|--note|--move|--terminal] [--with-secrets PATH] [-- COMMAND...] "
             "| lpc gpu ls|stop ID|--all|ssh ID|sync ID [--push|--pull]|prices [GPU]|connect vast|runpod|lambda|tensordock",
    "args": [{"name": "GPU", "help": "card name: RTX4090, 3090, A100, H100 ... or any", "default": "any (the cheapest reliable card)"}],
    "options": [
        {"flag": "--provider vast|runpod|lambda|tensordock|modal|pool", "help": "default: the cheapest ready one (pool = LogicPacks credits)"},
        {"flag": "--max-price N", "help": "most dollars per hour (default 1.00; never above the owner's hard ceiling)"},
        {"flag": "--hours N", "help": "it stops at the latest after this long (default 4)"},
        {"flag": "--idle MIN", "help": "idle minutes before it stops (default 30; typing counts; 0 = off; RunPod, Lambda, TensorDock: only --hours)"},
        {"flag": "--no-idle-stop", "help": "no idle stop; --hours still holds"},
        {"flag": "--image NAME", "help": "pytorch (default), cuda, base, or a docker image"},
        {"flag": "--open", "help": "show the terminal in the hub's Terminal tile instead of here"},
        {"flag": "--keep", "help": "with -- COMMAND: leave the GPU running afterwards"},
        {"flag": "-- COMMAND...", "help": "run this on the GPU, print its output, then stop the GPU (--sync: in the copied folder)"},
        {"flag": "--sync|--note|--move", "help": "this folder to ~/<folder> + live sync | GPU-ACCESS.md + .lpc/gpu.json (--json/no TTY) | the workspace runs there (installs lpc on the GPU first, can take several minutes: use --hours 0.5 or more)"},
        {"flag": "--with-secrets PATH", "help": "copy this secret-looking file too; --[no-]bring-back answers the bring-back"},
    ],
    "subcommands": {"ls": "running rentals (also after a crash): id, card, $/h, cost so far, when it stops",
                    "stop": "stop ID, or --all; returns once the provider no longer lists it",
                    "ssh": "a terminal on a running rental (--ask-stop asks to stop it afterwards)",
                    "sync": "sync ID [--push|--pull]: this folder up and the changes back (both by default); a failed copy exits 1, the GPU keeps running",
                    "prices": "the cheapest offers now", "connect": "connect vast|runpod|lambda|tensordock: store your provider key in the local vault (never printed); "
                               "Modal: pip install modal, then modal token new"},
    "json": {"id": "rental id (gpu-...)", "mode": "terminal | sync | note | move",
             "note_path": "GPU-ACCESS.md written here (null for terminal)",
             "sync": "--sync: {state, last_push, last_pull, conflicts, files, bytes, kept_back [{path, reason}], kept_secret, live}",
             "move": "--move: {state, url, remote_dir, files}",
             "warning": "why the mode fell back to terminal (RunPod's proxy ssh: sync, note and move need its direct TCP ssh)", "provider": "vast | runpod | lambda | tensordock | modal | pool", "provider_id": "the provider's id", "gpu": "card",
             "price_per_hour": "dollars per hour", "state": "running | destroyed", "ssh": "ssh command (while running)",
             "stop": "the command that stops it", "cost_so_far": "dollars so far (final once destroyed)",
             "deadline": "epoch seconds when it stops at the latest (--hours; the box's guard ends it then)",
             "idle_stop_minutes": "idle stop, null = off",
             "remote_exit_code": "with -- COMMAND", "output": "with -- COMMAND (last 20000 chars)"},
    "exits": ["ok", "error", "usage", "not_signed_in", "api_unavailable", "needs_confirm", "missing_dependency", "limit", "forbidden",
              "not_found", "conflict", "network", "unsupported", "interrupted"],
    "prompts": "renting (price per hour first), \"What do you want on the GPU? [t]erminal [s]ync [n]ote [m]ove\", "
               "\"Stop the GPU?\" and \"Bring changes back?\" (both default yes; also without a terminal)",
    "destructive": True,
    "example": "lpc gpu any --yes --json -- nvidia-smi",
}

# lp/gpurent raises LpError with these codes
_MAP = {2: "usage", 3: "forbidden", 4: "limit", 5: "missing_dependency", 6: "not_found", 8: "conflict", 12: "network",
        14: "api_unavailable"}


def run(argv):
    from ..util import LpError
    from ..gpurent import cli
    try:
        return cli.dispatch(list(argv), json_out=out.json_mode(), yes=out.yes())
    except out.Fail:
        raise
    except LpError as e:
        msg = str(e)
        code = getattr(e, "lpc", None) or _MAP.get(getattr(e, "code", 1), "error")      # the pool names lpc's kind itself
        if code not in out.CODE:
            code = "error"
        if code == "error" and msg.startswith("no machine "):
            code = "not_found"
            msg = msg.replace("(lp machine ls)", "(lpc gpu ls)")     # lpc users list their rentals there
        hint = None
        if code == "missing_dependency" and "lpc connect vast" in msg:
            hint = "lpc connect vast"
        elif code == "missing_dependency":
            import re
            m = re.search(r"lpc connect (runpod|lambda|tensordock)", msg)
            hint = m.group(0) if m else ("pip install modal, then modal token new" if "modal token new" in msg else None)
        elif code == "limit" and "daily cap" in msg:
            hint = "a shorter --hours or a cheaper GPU (lpc gpu prices); only the owner raises the cap (lp machine config daily_cap_usd)"
        elif code == "limit" and "hard ceiling" in msg:
            hint = "only the owner can raise the ceiling (lp machine config)"
        elif code == "limit" and "--max-price" in msg:
            hint = "pass a higher --max-price, or a cheaper GPU (lpc gpu prices)"
        elif code == "network":
            hint = "check your network and rerun; nothing was rented"
        elif code == "not_signed_in":
            hint = "lpc login (GPU credits), or your own Vast key: lpc connect vast"
        elif code == "api_unavailable" and getattr(e, "hint", None):     # a stop or a rent the API went quiet on says what to run
            hint = e.hint
        elif code == "api_unavailable":
            hint = "try again in a minute (lpc doctor shows the API state), or use your own Vast key: lpc connect vast"
        elif code == "conflict" and "running" in msg:
            hint = "lpc gpu ls, then lpc gpu stop ID"
        raise out.Fail(code, msg, hint=hint)
