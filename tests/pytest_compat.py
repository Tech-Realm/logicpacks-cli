"""Run pytest-style test modules under `python -m unittest discover -s tests` (the suite CI and the x86 boxes run has no pytest).

A module written for pytest does, at the top:

    if "pytest" in sys.modules:        # run by pytest itself
        import pytest
    else:                              # python -m unittest: no pytest there
        import pytest_compat as pytest

and, at the bottom:

    load_tests = pytest.load_tests(__name__) if pytest.__name__ == "pytest_compat" else None

Covered (what our pytest-style tests use): fixture (function scope, autouse, yield), mark.parametrize (stacked, "a,b" names),
mark.skipif, skip, fail, raises (match=, .value/.type), approx (scalars), and the monkeypatch, tmp_path and capsys fixtures.
Every module-level test_* function becomes one test method per parameter set; fixtures are set up per test and torn down
in reverse order, also when the test fails or skips.
"""
import collections
import inspect
import io
import itertools
import math
import os
import pathlib
import re
import shutil
import sys
import tempfile
import unittest

__all__ = ["approx", "fail", "fixture", "load_tests", "mark", "raises", "skip"]

_NOTSET = object()


# -- raises / skip / fail / approx ------------------------------------------------------------------------------------------

class _ExcInfo:
    value = None
    type = None

    def match(self, regexp):
        assert re.search(regexp, str(self.value)), "%r does not match %r" % (str(self.value), regexp)
        return True


class _Raises:
    def __init__(self, expected, match=None):
        self.expected, self.pattern, self.info = expected, match, _ExcInfo()

    def __enter__(self):
        return self.info

    def __exit__(self, et, ev, tb):
        if et is None:
            raise AssertionError("DID NOT RAISE %r" % (self.expected,))
        if not issubclass(et, self.expected):
            return False
        self.info.value, self.info.type = ev, et
        if self.pattern is not None:
            self.info.match(self.pattern)
        return True


def raises(expected, *args, match=None, **kwargs):
    if args:                                   # raises(Exc, fn, *args, **kwargs)
        with _Raises(expected, match) as info:
            args[0](*args[1:], **kwargs)
        return info
    return _Raises(expected, match)


def skip(reason=""):
    raise unittest.SkipTest(reason)


def fail(reason="", pytrace=True):
    raise AssertionError(reason)


class approx:
    def __init__(self, expected, rel=None, abs=None):
        self.expected, self.rel, self.abs = expected, rel, abs

    def __eq__(self, other):
        rel = 1e-6 if self.rel is None else self.rel
        tol = max(rel * math.fabs(self.expected), 1e-12 if self.abs is None else self.abs)
        return math.fabs(other - self.expected) <= tol

    def __repr__(self):
        return "approx(%r)" % (self.expected,)


# -- marks and fixtures -----------------------------------------------------------------------------------------------------

class _Mark:
    def __init__(self, kind, args, kwargs):
        self.kind, self.args, self.kwargs = kind, args, kwargs

    def __call__(self, fn):
        fn.__dict__.setdefault("_pc_marks", []).insert(0, self)
        return fn


class _MarkGen:
    def parametrize(self, names, values, ids=None, **_):
        return _Mark("parametrize", (names, list(values)), {"ids": ids})

    def skipif(self, condition, reason=""):
        return _Mark("skipif", (condition,), {"reason": reason})

    def __getattr__(self, name):               # unknown marks (slow, usefixtures...) are no-ops here
        return lambda *a, **k: (a[0] if len(a) == 1 and callable(a[0]) and not k else _Mark(name, a, k))


mark = _MarkGen()


def fixture(fn=None, *, autouse=False, scope="function", name=None, **_):
    def deco(f):
        f._pc_fixture = {"autouse": autouse, "name": name or f.__name__}
        return f
    return deco(fn) if fn is not None else deco


class MonkeyPatch:
    def __init__(self):
        self._undo = []

    def setattr(self, target, name, value=_NOTSET, raising=True):
        if value is _NOTSET:                   # setattr("pkg.mod.attr", value)
            if not isinstance(target, str):
                raise TypeError("use setattr(target, name, value) or setattr('mod.attr', value)")
            value = name
            modpath, name = target.rsplit(".", 1)
            target = _resolve(modpath)
        old = getattr(target, name, _NOTSET)
        if raising and old is _NOTSET:
            raise AttributeError("%r has no attribute %r" % (target, name))
        if inspect.isclass(target):            # keep staticmethod/classmethod wrappers intact on undo
            old = target.__dict__.get(name, _NOTSET)
        self._undo.append(lambda: delattr(target, name) if old is _NOTSET else setattr(target, name, old))
        setattr(target, name, value)

    def delattr(self, target, name=_NOTSET, raising=True):
        if name is _NOTSET:
            modpath, name = target.rsplit(".", 1)
            target = _resolve(modpath)
        if not hasattr(target, name):
            if raising:
                raise AttributeError(name)
            return
        old = getattr(target, name)
        self._undo.append(lambda: setattr(target, name, old))
        delattr(target, name)

    def setitem(self, d, key, value):
        old = d.get(key, _NOTSET) if hasattr(d, "get") else (d[key] if key in d else _NOTSET)
        self._undo.append(lambda: d.pop(key, None) if old is _NOTSET else d.__setitem__(key, old))
        d[key] = value

    def delitem(self, d, key, raising=True):
        if key not in d:
            if raising:
                raise KeyError(key)
            return
        old = d[key]
        self._undo.append(lambda: d.__setitem__(key, old))
        del d[key]

    def setenv(self, name, value, prepend=None):
        value = str(value)
        if prepend and name in os.environ:
            value = value + prepend + os.environ[name]
        self.setitem(os.environ, name, value)

    def delenv(self, name, raising=True):
        self.delitem(os.environ, name, raising=raising)

    def chdir(self, path):
        old = os.getcwd()
        self._undo.append(lambda: os.chdir(old))
        os.chdir(str(path))

    def syspath_prepend(self, path):
        old = list(sys.path)
        self._undo.append(lambda: sys.path.__setitem__(slice(None), old))
        sys.path.insert(0, str(path))

    def undo(self):
        while self._undo:
            self._undo.pop()()


def _resolve(dotted):
    parts = dotted.split(".")
    for i in range(len(parts), 0, -1):
        try:
            obj = __import__(".".join(parts[:i]), fromlist=["_"])
        except ImportError:
            continue
        for p in parts[i:]:
            obj = getattr(obj, p)
        return obj
    raise ImportError(dotted)


_Captured = collections.namedtuple("CaptureResult", "out err")


class _CapSys:
    def __init__(self):
        self._old = (sys.stdout, sys.stderr)
        sys.stdout, sys.stderr = io.StringIO(), io.StringIO()

    def readouterr(self):
        out, err = sys.stdout.getvalue(), sys.stderr.getvalue()
        sys.stdout.seek(0), sys.stdout.truncate(), sys.stderr.seek(0), sys.stderr.truncate()
        return _Captured(out, err)

    def close(self):
        sys.stdout, sys.stderr = self._old


def _builtin_monkeypatch():
    mp = MonkeyPatch()
    yield mp
    mp.undo()


def _builtin_tmp_path():
    d = tempfile.mkdtemp(prefix="pc-")
    yield pathlib.Path(d)
    shutil.rmtree(d, ignore_errors=True)


def _builtin_capsys():
    c = _CapSys()
    yield c
    c.close()


_BUILTINS = {"monkeypatch": _builtin_monkeypatch, "tmp_path": _builtin_tmp_path, "capsys": _builtin_capsys}


# -- collection -------------------------------------------------------------------------------------------------------------

def _params(fn):
    """[(suffix, {name: value})] for every parameter combination of fn (one entry with no params)."""
    sets = []
    for m in fn.__dict__.get("_pc_marks", []):
        if m.kind != "parametrize":
            continue
        names, values = m.args
        names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)
        ids = m.kwargs.get("ids")
        one = []
        for i, v in enumerate(values):
            vals = (v,) if len(names) == 1 else tuple(v)
            label = ids[i] if isinstance(ids, (list, tuple)) else (ids(v) if callable(ids) else str(i))
            one.append((str(label), dict(zip(names, vals))))
        sets.append(one)
    out = []
    for combo in itertools.product(*sets):
        kw = {}
        for _, d in combo:
            kw.update(d)
        out.append(("[%s]" % "-".join(s for s, _ in combo) if combo else "", kw))
    return out


def _skip_reason(fn):
    for m in fn.__dict__.get("_pc_marks", []):
        if m.kind == "skipif" and m.args[0]:
            return m.kwargs.get("reason") or "skipif"
    return None


def _run(fn, given, fixtures, autouse):
    done, cache, gens = set(), {}, []

    def get(name, stack=()):
        if name in given:
            return given[name]
        if name in cache:
            return cache[name]
        if name in stack:
            raise RuntimeError("fixture loop: %s" % " -> ".join(stack + (name,)))
        f = fixtures.get(name) or _BUILTINS.get(name)
        if f is None:
            raise RuntimeError("no fixture named %r for %s" % (name, fn.__name__))
        args = {p: get(p, stack + (name,)) for p in inspect.signature(f).parameters}
        r = f(**args)
        if inspect.isgenerator(r):
            gens.append(r)
            r = next(r)
        cache[name] = r
        return r

    try:
        for a in autouse:
            get(a)
        fn(**{p: get(p) for p in inspect.signature(fn).parameters})
    finally:
        err = None
        for g in reversed(gens):
            try:
                next(g)
            except StopIteration:
                pass
            except Exception as e:   # keep tearing down the rest; report the first teardown error
                err = err or e
        if err is not None and sys.exc_info()[0] is None:
            raise err


def load_tests(module_name):
    """A unittest load_tests hook that turns the module's pytest-style test functions into one TestCase."""
    def hook(loader, tests, pattern):
        mod = sys.modules[module_name]
        fixtures, autouse, funcs = {}, [], []
        for k, v in vars(mod).items():
            if not inspect.isfunction(v):
                continue
            fx = getattr(v, "_pc_fixture", None)
            if fx:
                fixtures[fx["name"]] = v
                if fx["autouse"]:
                    autouse.append(fx["name"])
            elif k.startswith("test") and v.__module__ == module_name:
                funcs.append(v)
        attrs = {}
        for fn in funcs:
            reason = _skip_reason(fn)
            for suffix, given in _params(fn):
                def method(self, fn=fn, given=given, reason=reason):
                    if reason:
                        raise unittest.SkipTest(reason)
                    _run(fn, given, fixtures, autouse)
                method.__doc__ = fn.__doc__
                attrs[fn.__name__ + suffix] = method
        case = type("PytestStyle_" + module_name.rsplit(".", 1)[-1], (unittest.TestCase,), attrs)
        case.__module__ = module_name
        suite = unittest.TestSuite(tests)    # any real unittest.TestCase classes in the module stay
        suite.addTests(loader.loadTestsFromTestCase(case))
        return suite
    return hook
