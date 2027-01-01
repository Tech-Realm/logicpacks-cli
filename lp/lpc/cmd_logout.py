"""`lpc logout [--json]`: forget this computer's LogicPacks key (see cmd_login.py)."""
from .cmd_login import logout

PASS_GLOBALS = ("--json",)
SPEC = {
    "summary": "forget the LogicPacks sign-in on this computer (and switch its key off on the account when it can)",
    "usage": "lpc logout",
    "args": [],
    "options": [],
    "json": {"was_signed_in": "true when a key was here", "handle": "account handle or null", "key_switched_off": "true when switched off on the account"},
    "exits": ["ok", "error", "usage"],
    "prompts": None,
    "example": "lpc logout --json",
}


def run(argv):
    return logout(list(argv))
