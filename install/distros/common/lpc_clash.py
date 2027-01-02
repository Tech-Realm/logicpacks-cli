#!/usr/bin/env python3
"""lpc name-clash check (CUPS /usr/sbin/lpc vs LogicPacks lpc), Python form. The logic lives in lp/lpc/clash.py (shipped
in the wheel, also called by `lpc doctor`); this wrapper runs it from an installed package or from a source tree.
The POSIX twin for package postinst scripts (no Python needed) is lpc_clash_check.sh next to this file.

  lpc_clash.py [--json] [--strict] [--path PATH] [--root-path PATH] [--no-run]
Exit 0 always (postinst use); 14 (name_clash) with --strict when there is a clash; 2 on a bad flag.
"""
import os
import sys


def _load():
    try:
        from lp.lpc import clash
        return clash
    except ImportError:
        pass
    src = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
    if os.path.isfile(os.path.join(src, "lp", "lpc", "clash.py")):
        sys.path.insert(0, src)
        from lp.lpc import clash
        return clash
    sys.stderr.write("lpc_clash: LogicPacks (lp.lpc) is not installed here; use lpc_clash_check.sh\n")
    return None


if __name__ == "__main__":
    mod = _load()
    sys.exit(mod.main() if mod else 0)
