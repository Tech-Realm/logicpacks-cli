"""Loaded by every Python child the tests start (tests/conftest.py puts this folder first on PYTHONPATH). When
LPC_NETGUARD_LOG names the log, the socket guard (lpc_netguard.py) goes on the moment the child imports `socket`, and not
before: a child that never imports socket loads nothing more than it would without the guard (import-time and
import-weight tests stay as they are). Then any other sitecustomize on the path still runs."""
import os
import sys


class _GuardSocket:
    """A one-shot meta path finder: finds `socket` as usual and wraps its loader so the guard goes on right after."""

    def __init__(self, log):
        self.log = log

    def find_spec(self, name, path=None, target=None):
        if name != "socket":
            return None
        try:
            sys.meta_path.remove(self)
        except ValueError:
            pass
        import _frozen_importlib_external as fie         # always loaded at startup (no new import)
        spec = fie.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return spec
        spec.loader = _Loader(spec.loader, self.log)
        return spec


class _Loader:
    def __init__(self, inner, log):
        self.inner, self.log = inner, log

    def create_module(self, spec):
        return self.inner.create_module(spec)

    def exec_module(self, module):
        self.inner.exec_module(module)
        try:
            import lpc_netguard
            lpc_netguard.install(self.log)
        except Exception as e:                      # never break a child over the guard; say so
            sys.stderr.write("netguard: not installed in this child (%s)\n" % e)


if os.environ.get("LPC_NETGUARD_LOG"):
    if "socket" in sys.modules:
        import lpc_netguard
        lpc_netguard.install(os.environ["LPC_NETGUARD_LOG"])
    else:
        sys.meta_path.insert(0, _GuardSocket(os.environ["LPC_NETGUARD_LOG"]))


def _chain():
    """Run the next sitecustomize on sys.path (the one this file shadows), if there is one."""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in sys.path:
        if not d or os.path.abspath(d) == here:
            continue
        p = os.path.join(d, "sitecustomize.py")
        if os.path.isfile(p):
            import importlib.util
            spec = importlib.util.spec_from_file_location("_next_sitecustomize", p)
            try:
                spec.loader.exec_module(importlib.util.module_from_spec(spec))
            except Exception:
                pass
            return


_chain()
