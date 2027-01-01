"""`lpc whoami [--json] [--cached]`: who this computer is on LogicPacks, plan, credits, key names (see cmd_login.py).
Exit 0 signed in, 3 not signed in (the summary is still printed / in the JSON)."""
from .cmd_login import whoami

PASS_GLOBALS = ("--json",)
SPEC = {
    "summary": "who this computer is on LogicPacks: handle, plan, AI / Studio / GPU credits, the account's key names, the API state",
    "usage": "lpc whoami [--cached]",
    "args": [],
    "options": [{"flag": "--cached", "help": "no network: what lpc knew last"}],
    "json": {"signed_in": "bool", "handle": "account handle or null", "plan": "plan or null",
             "credits": "{ai_usd, studio_usd, gpu_credits, compute_credits} or null", "account_keys": "[names]", "own_keys": "[vault names]",
             "api": "true | false | null (not checked)", "api_base": "the LogicPacks API"},
    "exits": ["ok", "error", "usage", "not_signed_in"],
    "prompts": None,
    "example": "lpc whoami --json",
}


def run(argv):
    return whoami(list(argv))
