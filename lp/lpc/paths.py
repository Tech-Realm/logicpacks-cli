"""Where lpc keeps things: ~/.logicpacks (LP_HOME) /bin/<version>/, /run/<hash>.json, /ws/<hash>/ (server state)."""
import os
import sys

IS_WIN = sys.platform.startswith("win")


def home():
    h = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    if not os.path.isdir(h):
        os.makedirs(h, exist_ok=True)
        if not IS_WIN:
            try:
                os.chmod(h, 0o700)
            except OSError:
                pass
    return h


def sub(*parts):
    """A folder under home(), made when missing."""
    p = os.path.join(home(), *parts)
    if not os.path.isdir(p):
        os.makedirs(p, exist_ok=True)
    return p


def bin_root():
    return sub("bin")


def run_dir():
    return sub("run")


def ws_dir(h):
    """A server's state folder (auth.json with its pairings and clients lives here): this user only."""
    p = sub("ws", h)
    if not IS_WIN:
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
    return p
