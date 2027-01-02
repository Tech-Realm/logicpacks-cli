"""Just enough of pytest for pytest-style test modules to run under `python -m unittest discover -s tests`.

The suite (CI, scripts/export-oss.sh, the lead's full run) is plain unittest and pytest is not installed there. A module
written pytest-style imports this as `pytest` and ends with `Tests = pytest.as_testcase(globals())`: every module-level
test_* function becomes a method of one unittest.TestCase (and leaves the module namespace, so a real pytest run
collects the TestCase only, never a test twice). Supported: @fixture (plain or generator, resolved by parameter
name, per test), the built-in fixtures tmp_path, monkeypatch and capsys, raises(), skip(), mark.skipif(). Stdlib only.
"""
import contextlib
import inspect
import io
import os
import pathlib
import shutil
import sys
import tempfile
import types
import unittest

_FIXTURES = "__lite_fixture__"
_SKIP = "__lite_skip__"


def fixture(fn=None, **_kw):
    def wrap(f):
        setattr(f, _FIXTURES, True)
        return f
    return wrap(fn) if fn is not None else wrap


def skip(reason=""):
    raise unittest.SkipTest(reason)


class _Mark:
    @staticmethod
    def skipif(cond, reason=""):
        def wrap(f):
            setattr(f, _SKIP, getattr(f, _SKIP, []) + [(bool(cond), reason)])
            return f
        return wrap


mark = _Mark()


class _ExcInfo:
    value = type = None


@contextlib.contextmanager
def raises(exc):
    info = _ExcInfo()
    try:
        yield info
    except exc as e:  # noqa: B902 - exc is whatever the test names
        info.value, info.type = e, type(e)
        return
    raise AssertionError("DID NOT RAISE %r" % (exc,))


class MonkeyPatch:
    _MISSING = object()

    def __init__(self):
        self._attrs, self._env = [], []

    def setattr(self, obj, name, value):
        self._attrs.append((obj, name, getattr(obj, name, self._MISSING)))
        setattr(obj, name, value)

    def setenv(self, name, value):
        self._env.append((name, os.environ.get(name)))
        os.environ[name] = str(value)

    def delenv(self, name, raising=True):
        if name not in os.environ:
            if raising:
                raise KeyError(name)
            return
        self._env.append((name, os.environ.get(name)))
        del os.environ[name]

    def undo(self):
        for obj, name, old in reversed(self._attrs):
            if old is self._MISSING:
                delattr(obj, name)
            else:
                setattr(obj, name, old)
        for name, old in reversed(self._env):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        self._attrs, self._env = [], []


class CaptureFixture:
    def __init__(self):
        self._old = (sys.stdout, sys.stderr)
        self._out, self._err = io.StringIO(), io.StringIO()
        sys.stdout, sys.stderr = self._out, self._err

    def readouterr(self):
        r = types.SimpleNamespace(out=self._out.getvalue(), err=self._err.getvalue())
        for s in (self._out, self._err):
            s.seek(0)
            s.truncate()
        return r

    def close(self):
        sys.stdout, sys.stderr = self._old


def _run(fn, module_fixtures):
    made, teardowns = {}, []

    def get(name):
        if name in made:
            return made[name]
        if name == "tmp_path":
            d = tempfile.mkdtemp(prefix="lite-")
            teardowns.append(lambda: shutil.rmtree(d, ignore_errors=True))
            v = pathlib.Path(d)
        elif name == "monkeypatch":
            v = MonkeyPatch()
            teardowns.append(v.undo)
        elif name == "capsys":
            v = CaptureFixture()
            teardowns.append(v.close)
        elif name in module_fixtures:
            f = module_fixtures[name]
            v = f(*[get(p) for p in inspect.signature(f).parameters])
            if inspect.isgenerator(v):
                gen = v
                v = next(gen)
                teardowns.append(lambda g=gen: next(g, None))
        else:
            raise TypeError("unknown fixture %r for %s" % (name, fn.__name__))
        made[name] = v
        return v

    try:
        fn(*[get(p) for p in inspect.signature(fn).parameters])
    finally:
        for t in reversed(teardowns):
            t()


def as_testcase(ns, name="Tests"):
    """A unittest.TestCase holding every test_* function of module namespace `ns` (removed from `ns`)."""
    fixtures = {k: v for k, v in ns.items() if callable(v) and getattr(v, _FIXTURES, False)}
    tests = {k: v for k, v in list(ns.items()) if k.startswith("test_") and inspect.isfunction(v)}

    def method(fn):
        def m(self):
            for cond, reason in getattr(fn, _SKIP, []):
                if cond:
                    raise unittest.SkipTest(reason)
            _run(fn, fixtures)
        m.__name__, m.__doc__ = fn.__name__, fn.__doc__
        return m

    for k in tests:
        del ns[k]
    body = {k: method(v) for k, v in tests.items()}
    body["__module__"] = ns.get("__name__", __name__)
    return type(name, (unittest.TestCase,), body)
