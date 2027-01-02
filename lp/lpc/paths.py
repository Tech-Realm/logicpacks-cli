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


def hub_dir():
    """Where `lpws hub` keeps its state (hub.json, url, recents, sessions): LP_HOME/hub, the same rule as hub.rs hub_dir
    (an empty LP_HOME counts as unset). Not made here: lpws hub makes it when it starts."""
    return os.path.join(home(), "hub")


def ws_dir(h):
    """A server's state folder (auth.json with its pairings and clients lives here): this user only."""
    p = sub("ws", h)
    if not IS_WIN:
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
    return p


def hub_dirs():
    """Where `lpws hub` (one per user) keeps hub.json and its children's state, as lpws's hub_dir() works it out:
    LP_HOME/hub when LP_HOME is set (and not empty), else $HOME/.logicpacks/hub (USERPROFILE on Windows). Only that one:
    with LP_HOME set, the HOME profile's hub and its children belong to another profile and lpc must not touch them
    (`LP_HOME=/tmp/x lpc stop --all` stopped the real hub's Creative Studio and Jupyter before). A list for the callers."""
    if os.environ.get("LP_HOME"):
        return [os.path.join(os.environ["LP_HOME"], "hub")]
    user = os.environ.get("HOME") or os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return [os.path.join(user, ".logicpacks", "hub")]
