"""`lpc gpu` (M5): rent a GPU with your own provider key (Vast now; LogicPacks credits when the account says so) and get a
terminal on it. The work is in lp/gpurent; this maps it onto lpc's conventions (lp/lpc/out.py): --json, --yes, exit codes."""
from . import out

SPEC = {
    "summary": "rent a GPU with your own provider key (or LogicPacks credits) and open a terminal on it; on exit it asks to "
               "stop it (stop is the default) and shows the cost. Agents: --yes --json -- COMMAND runs it and stops; --yes --json alone "
               "leaves it running (ssh in the answer) until lpc gpu stop ID, the idle stop or --hours",
    "usage": "lpc gpu [GPU] [--max-price N] [--hours N] [--idle MIN | --no-idle-stop] [--image pytorch|cuda|base] [--open] "
             "[--keep] [-- COMMAND...] | lpc gpu ls|stop ID|--all|ssh ID|prices [GPU]|connect vast",
    "args": [{"name": "GPU", "help": "card name: RTX4090, 3090, A100, H100 ... or any", "default": "any (the cheapest reliable card)"}],
    "options": [
        {"flag": "--provider vast|pool", "help": "default: the cheapest ready one (pool = LogicPacks credits)"},
        {"flag": "--max-price N", "help": "most dollars per hour (default 1.00; never above the owner's hard ceiling)"},
        {"flag": "--hours N", "help": "it stops at the latest after this long (default 4)"},
        {"flag": "--idle MIN", "help": "stop after this many idle minutes on the box (default 30; typing counts; 0 = off)"},
        {"flag": "--no-idle-stop", "help": "no idle stop; --hours still holds"},
        {"flag": "--image NAME", "help": "pytorch (default), cuda, base, or a docker image"},
        {"flag": "--open", "help": "show the terminal in the hub's Terminal tile instead of here"},
        {"flag": "--keep", "help": "with -- COMMAND: leave the GPU running afterwards"},
        {"flag": "-- COMMAND...", "help": "run this on the GPU, print its output, then stop the GPU"},
    ],
    "subcommands": {"ls": "running rentals (also after a crash): id, card, $/h, cost so far, when it stops",
                    "stop": "stop ID, or --all; returns once the provider no longer lists it",
                    "ssh": "a terminal on a running rental (--ask-stop asks to stop it afterwards)",
                    "prices": "the cheapest offers now", "connect": "connect vast: store your Vast key in the local vault (never printed)"},
    "json": {"id": "rental id (gpu-...)", "provider": "vast | pool", "provider_id": "the provider's id", "gpu": "card",
             "price_per_hour": "dollars per hour", "state": "running | destroyed", "ssh": "ssh command (while running)",
             "stop": "the command that stops it", "cost_so_far": "dollars so far (final once destroyed)",
             "deadline": "epoch seconds when it stops at the latest", "idle_stop_minutes": "idle stop, null = off",
             "remote_exit_code": "with -- COMMAND", "output": "with -- COMMAND (last 20000 chars)"},
    "exits": ["ok", "error", "usage", "needs_confirm", "missing_dependency", "limit", "forbidden", "not_found", "network",
              "unsupported", "interrupted"],
    "prompts": "renting (costs money: shows the price per hour first) and, when the terminal ends, \"Stop the GPU? (cost so far $x)\" "
               "(stop is the default; without a terminal it stops)",
    "destructive": True,
    "example": "lpc gpu any --yes --json -- nvidia-smi",
}

# lp/gpurent raises LpError with these codes
_MAP = {2: "usage", 3: "forbidden", 4: "limit", 5: "missing_dependency", 6: "not_found", 12: "network"}


def run(argv):
    from ..util import LpError
    from ..gpurent import cli
    try:
        return cli.dispatch(list(argv), json_out=out.json_mode(), yes=out.yes())
    except out.Fail:
        raise
    except LpError as e:
        msg = str(e)
        code = _MAP.get(getattr(e, "code", 1), "error")
        if code == "error" and msg.startswith("no machine "):
            code = "not_found"
        hint = None
        if code == "missing_dependency" and "lpc connect vast" in msg:
            hint = "lpc connect vast"
        elif code == "limit" and "--max-price" in msg:
            hint = "pass a higher --max-price, or a cheaper GPU (lpc gpu prices)"
        raise out.Fail(code, msg, hint=hint)
