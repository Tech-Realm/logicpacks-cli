"""Shared helpers for the lpc per-command end-to-end tests (tests/lpc_e2e/).

    lpc_cmd()          the lpc under test as an argv list: LPC_UNDER_TEST (a command line, e.g. "lpc" or
                       "/path/venv/bin/lpc"), else [python, -m, lp.lpc.main]
    lpc_env(home, **)  a clean environment for it: HOME/LP_HOME in a temp folder, no provider keys or LogicPacks
                       keys from the caller, the LogicPacks API pointed at a closed 127.0.0.1 port, no downloads.
                       PYTHONPATH: LPC_E2E_PYTHONPATH, else the caller's PYTHONPATH, else this repo.
    run_lpc(argv, env, cwd, timeout)  -> CompletedProcess (text)
    make_fake_lpws(bindir)  puts tests/fakes/fake_lpws.py in bindir as `lpws` (POSIX: a sh shim; Windows: lpws.exe
                       made with pip's console-script launcher, the way pip makes foo.exe); returns its path
    skip_unless_lpc(module=None, attr=None)  skips the test when the lpc under test can't run, or when
                       lp.lpc.<module> is only a placeholder (has no <attr>)
"""
import os
import shlex
import socket
import subprocess
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# every environment name that could hand the lpc under test a real key or a real API
_SCRUB_PREFIXES = ("OPENAI_", "GEMINI_", "GOOGLE_API", "REPLICATE_", "FAL_", "ANTHROPIC_", "OPENROUTER_", "LOGICPACKS_", "LP_",
                   "LPC_", "M70_", "VAST_", "DEEPSEEK_", "MISTRAL_", "GROQ_", "XAI_")


def python():
    return os.environ.get("LPC_E2E_PYTHON") or sys.executable


FAKE_LPWS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fakes", "fake_lpws.py")


def make_fake_lpws(bindir, fake=FAKE_LPWS):
    os.makedirs(bindir, exist_ok=True)
    if not sys.platform.startswith("win"):
        p = os.path.join(bindir, "lpws")
        with open(p, "w") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, fake))
        os.chmod(p, 0o755)
        return p
    # Windows: lpc runs lpws.exe, so wrap the fake in pip's console-script launcher. That launcher runs the script as its
    # child: the pid lpc starts is the launcher's, the one the fake writes (hub.json) the child's.
    try:
        from pip._vendor.distlib.scripts import ScriptMaker
    except ImportError as e:
        raise unittest.SkipTest("the fake lpws.exe needs pip's distlib launcher (%s)" % e)
    src = os.path.join(os.path.dirname(os.path.abspath(bindir)), "fake-lpws-src")
    os.makedirs(src, exist_ok=True)
    with open(fake, "rb") as f:
        body = f.read()
    with open(os.path.join(src, "lpws.py"), "wb") as f:
        f.write(b"#!python\n" + body)
    m = ScriptMaker(src, bindir, add_launchers=True)
    m.executable = '"%s"' % sys.executable if " " in sys.executable else sys.executable
    out = m.make("lpws.py")
    if not any(o.lower().endswith("lpws.exe") for o in out):
        raise unittest.SkipTest("could not make a fake lpws.exe (got %s)" % out)
    return os.path.join(bindir, "lpws.exe")


def lpc_cmd():
    c = os.environ.get("LPC_UNDER_TEST")
    if c:
        return shlex.split(c)
    return [python(), "-m", "lp.lpc.main"]


def pythonpath():
    return os.environ.get("LPC_E2E_PYTHONPATH") or os.environ.get("PYTHONPATH") or REPO


def closed_port():
    """A 127.0.0.1 port nothing listens on (bound, then released)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def lpc_env(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(_SCRUB_PREFIXES)}
    dead = "http://127.0.0.1:%d" % closed_port()
    env.update({
        "HOME": home, "USERPROFILE": home, "LP_HOME": os.path.join(home, ".logicpacks"),
        "XDG_CONFIG_HOME": os.path.join(home, ".config"), "XDG_DATA_HOME": os.path.join(home, ".local", "share"),
        "LP_MASTER_BACKEND": "file",                 # never the login keychain
        "LPC_API_BASE": dead, "LP_REGISTRY": dead, "LP_AI_URL": dead + "/ai/v1", "LP_GATEWAY": dead,
        "LPC_NO_FETCH": "1", "LPC_NO_UPDATE_CHECK": "1", "LP_NO_UPDATE_CHECK": "1", "LP_NO_NOTICES": "1", "NO_COLOR": "1",
        "LPC_M70_ASSETS": os.path.join(home, "no-assets"),   # no assets download in tests
        "PYTHONPATH": pythonpath(), "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
    })
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    os.makedirs(env["LP_HOME"], exist_ok=True)
    env.update({k: str(v) for k, v in extra.items() if v is not None})
    return env


def run_lpc(argv, env, cwd, timeout=60):
    return subprocess.run(lpc_cmd() + list(argv), env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout)


_PROBES = {}


def _probe(module, attr):
    key = (tuple(lpc_cmd()), pythonpath(), module, attr)
    if key not in _PROBES:
        if os.environ.get("LPC_UNDER_TEST") and module:
            _PROBES[key] = None                      # an installed lpc: trust it, the test itself will say
        else:
            code = "import lp.lpc.main"
            if module:
                code += "; import lp.lpc.%s as m; assert hasattr(m, %r), 'placeholder'" % (module, attr or "run")
            r = subprocess.run([python(), "-c", code], env=dict(os.environ, PYTHONPATH=pythonpath()), capture_output=True,
                               text=True, timeout=60, cwd=os.path.expanduser("~") if os.path.isdir(os.path.expanduser("~")) else None)
            last = (r.stderr.strip().splitlines() or [""])[-1]
            _PROBES[key] = None if r.returncode == 0 else ("lp.lpc.%s in %s is not there or only a placeholder (%s)" % (
                module or "main", pythonpath(), last))
    return _PROBES[key]


def skip_unless_lpc(module=None, attr=None):
    """Decorator (test method or class): skip when the lpc under test can't run this command."""
    def deco(obj):
        if isinstance(obj, type):
            orig = obj.setUpClass

            @classmethod
            def setUpClass(cls):
                why = _probe(module, attr)
                if why:
                    raise unittest.SkipTest(why)
                orig.__func__(cls)
            obj.setUpClass = setUpClass
            return obj

        def wrapper(self, *a, **k):
            why = _probe(module, attr)
            if why:
                self.skipTest(why)
            return obj(self, *a, **k)
        wrapper.__name__, wrapper.__doc__ = obj.__name__, obj.__doc__
        return wrapper
    return deco
