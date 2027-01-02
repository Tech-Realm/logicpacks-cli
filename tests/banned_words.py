"""Words public text must never carry (internal hosts, suppliers, internal services, the banned domain).

The list is private: tests/private/banned_words.txt, which the public export leaves out. Without it (the public tree)
patterns() is [] and found() finds nothing, so those checks are skipped there and run in the private tree.
"""
import os
import re

_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "private", "banned_words.txt")
PRIVATE = os.path.isfile(_FILE)
_CACHE = []


def patterns():
    """The compiled banned-word patterns (case-insensitive), or [] when the private list is not here."""
    if not PRIVATE:
        return []
    if not _CACHE:
        with open(_FILE, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    _CACHE.append(re.compile(ln, re.I))
    return list(_CACHE)


def found(text):
    """The banned patterns that occur in text (their regex source), [] when none or no private list."""
    return [p.pattern for p in patterns() if p.search(text or "")]
