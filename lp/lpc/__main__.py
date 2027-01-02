"""`python -m lp.lpc ...` = `lpc ...`: the form that always works, even when another `lpc` (the CUPS printer command
/usr/sbin/lpc) comes first in PATH. See lp/lpc/clash.py."""
from .main import entry

if __name__ == "__main__":
    entry()
