"""Find every LPC_* / LP_* environment variable the Python code under lp/ reads, and write docs/lpc/env.md from it.

    python docs/lpc/tools/scan_env.py            print the variables found (name, files), one per line
    python docs/lpc/tools/scan_env.py --write    regenerate docs/lpc/env.md (meanings from env_meanings.py next to this file)
    python docs/lpc/tools/scan_env.py --check    exit 1 when env.md is not what --write would produce (tests/test_docs_lpc_generated.py)

A "read" is found with the ast module, not grep:
  os.environ.get("X"), os.getenv("X"), os.environ["X"] (load), "X" in os.environ, os.environ.pop("X"), os.environ.setdefault("X", ...)
  f("X") where f is a helper whose body reads os.environ with its first parameter (out._on, paths._flag, ...)
  a name built from a literal prefix, os.environ.get("LP_OWN_BASE_%s" % p) -> LP_OWN_BASE_<...>
  a loop over literal names: for e in ("LP_A", "LP_B"): os.environ.get(e)   (also in comprehensions)
Names the code only sets for a child (env["LP_PACK"] = ...) are not reads and are not listed.
Standard library only; no import of lp (so it runs without lp's dependencies).
"""
import argparse
import ast
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
PKG = os.path.join(ROOT, "lp")
OUT = os.path.join(ROOT, "docs", "lpc", "env.md")
NAME_RE = re.compile(r"^(LPC|LP)_[A-Z0-9_]*[A-Z0-9]$")
PREFIX_RE = re.compile(r"^((?:LPC|LP)_[A-Z0-9_]*)")
READ_METHODS = ("get", "pop", "setdefault")


def _is_environ(node):
    """os.environ or a bare `environ` (from os import environ)."""
    if isinstance(node, ast.Attribute) and node.attr == "environ":
        return True
    return isinstance(node, ast.Name) and node.id == "environ"


def _is_getenv(func):
    return (isinstance(func, ast.Attribute) and func.attr == "getenv") or (isinstance(func, ast.Name) and func.id == "getenv")


def _env_key_node(node):
    """The key expression when `node` reads the environment, else None."""
    if isinstance(node, ast.Call):
        f = node.func
        if node.args and ((isinstance(f, ast.Attribute) and f.attr in READ_METHODS and _is_environ(f.value)) or _is_getenv(f)):
            return node.args[0]
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and _is_environ(node.value):
        s = node.slice
        return s.value if isinstance(s, ast.Index) else s        # ast.Index: Python < 3.9
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) \
            and _is_environ(node.comparators[0]):
        return node.left
    return None


def _names(key):
    """Variable names (or NAME_<...> for built names) a key expression stands for."""
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return [key.value] if NAME_RE.match(key.value) else []
    if isinstance(key, ast.BinOp) and isinstance(key.left, ast.Constant) and isinstance(key.left.value, str):
        m = PREFIX_RE.match(key.left.value)
        return [m.group(1).rstrip("%") + "<...>"] if m and len(m.group(1)) > 3 else []
    if isinstance(key, ast.JoinedStr) and key.values and isinstance(key.values[0], ast.Constant):
        m = PREFIX_RE.match(str(key.values[0].value))
        return [m.group(1) + "<...>"] if m and len(m.group(1)) > 3 else []
    return []


def _files(pkg):
    for d, subs, fs in os.walk(pkg):
        subs[:] = sorted(s for s in subs if s != "__pycache__")
        for f in sorted(fs):
            if f.endswith(".py"):
                yield os.path.join(d, f)


def _parse(path):
    with open(path, "rb") as fh:
        return ast.parse(fh.read(), filename=path)


def _helpers(trees):
    """Names of functions whose body reads the environment with their first parameter."""
    found = set()
    for tree in trees.values():
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not fn.args.args:
                continue
            first = fn.args.args[0].arg
            for node in ast.walk(fn):
                k = _env_key_node(node)
                if isinstance(k, ast.Name) and k.id == first:
                    found.add(fn.name)
                    break
    return found


def _loop_reads(tree):
    """Names read through a loop variable that runs over a literal tuple/list of names."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor)):
            gens, body = [node], node.body
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            gens, body = node.generators, [node]
        else:
            continue
        for g in gens:
            if not isinstance(g.iter, (ast.Tuple, ast.List)):
                continue
            targets = {n.id for n in ast.walk(g.target) if isinstance(n, ast.Name)}
            consts = [c.value for c in ast.walk(g.iter) if isinstance(c, ast.Constant) and isinstance(c.value, str)
                      and NAME_RE.match(c.value)]
            if not targets or not consts:
                continue
            uses = any(isinstance(_env_key_node(n), ast.Name) and _env_key_node(n).id in targets
                       for b in body for n in ast.walk(b))
            if uses:
                found += consts
    return found


def scan(pkg=PKG, root=None):
    """{name: sorted list of repo-relative files that read it} for every .py under pkg (default: this repo's lp/)."""
    root = os.path.dirname(os.path.abspath(pkg)) if root is None else root
    trees = {p: _parse(p) for p in _files(pkg)}
    helpers = _helpers(trees)
    out = {}
    for path, tree in trees.items():
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        for node in ast.walk(tree):
            key = _env_key_node(node)
            names = _names(key) if key is not None else []
            if not names and isinstance(node, ast.Call) and node.args:
                f = node.func
                fname = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                if fname in helpers:
                    names = _names(node.args[0])
            for n in names:
                out.setdefault(n, set()).add(rel)
        for n in _loop_reads(tree):
            out.setdefault(n, set()).add(rel)
    return {n: sorted(fs) for n, fs in sorted(out.items())}


def _module():
    sys.path.insert(0, HERE)
    try:
        import env_meanings
    finally:
        sys.path.pop(0)
    return env_meanings


def _meanings():
    return _module().MEANINGS


def _other():
    """{name: (file, meaning)}: names outside LPC_* / LP_* that lpc reads or hands to lpmail (env_meanings.OTHER)."""
    return getattr(_module(), "OTHER", {})


def _where(files):
    short = [f[len("lp/"):] if f.startswith("lp/") else f for f in files]
    return ", ".join("`%s`" % s for s in short[:4]) + (" +%d" % (len(short) - 4) if len(short) > 4 else "")


def render(found=None, meanings=None, other=None):
    found = scan() if found is None else found
    meanings = _meanings() if meanings is None else meanings
    other = _other() if other is None else other
    missing = sorted(n for n in found if not (meanings.get(n) or "").strip())
    if missing:
        raise SystemExit("env_meanings.py has no meaning for: " + ", ".join(missing))
    lpc = [n for n, fs in found.items() if n.startswith("LPC_") or any(f.startswith("lp/lpc/") for f in fs)]
    lp = [n for n in found if n not in lpc]
    lines = [
        "# lpc environment variables",
        "",
        "<!-- Generated by docs/lpc/tools/scan_env.py from the code under lp/. Do not edit by hand: change",
        "     docs/lpc/tools/env_meanings.py and run `python docs/lpc/tools/scan_env.py --write`.",
        "     tests/test_docs_lpc_generated.py fails when this page and the code drift apart. -->",
        "",
        "Every `LPC_*` and `LP_*` variable that lpc (`lp/lpc/`) and the `lp` CLI it builds on (`lp/`) read, then the few",
        "other names lpc uses: `LOGICPACKS_API_KEY` and `LPMAIL_*` ([Other names](#other-names)).",
        "A switch is turned on with `1` (unset = off).",
        "None of them is needed for normal use: they are for agents, CI, tests and pointing lpc somewhere else.",
        "A name ending in `<...>` is built at run time (the part in brackets is a provider or a name).",
        "",
        "Provider keys (`OPENAI_API_KEY`, `VAST_API_KEY`, ...) are on [keys.md](keys.md). Exit codes are on",
        "[exit-codes.md](exit-codes.md).",
        "",
        "## lpc (every LPC_* variable, and LP_* variables read under lp/lpc)",
        "",
        "%d variables." % len(lpc),
        "",
        "| Variable | Meaning | Read in |",
        "|---|---|---|",
    ]
    lines += ["| `%s` | %s | %s |" % (n, meanings[n].strip(), _where(found[n])) for n in lpc]
    lines += ["", "## Read by the lp CLI and library (lp/, outside lp/lpc)", "",
              "lpc reuses these modules (vault, keys, packs, GPU, deploy), so the same variables apply when lpc runs them.",
              "%d variables." % len(lp), "",
              "| Variable | Meaning | Read in |", "|---|---|---|"]
    lines += ["| `%s` | %s | %s |" % (n, meanings[n].strip(), _where(found[n])) for n in lp]
    lines += ["", "## Other names", "",
              "`LPMAIL_*` variables are read by the `lpmail` binary behind `lpc mail` ([mail.md](mail.md)); lpc passes every",
              "`LPMAIL_*` variable you set on to it.", "",
              "| Variable | Meaning | Read in |", "|---|---|---|"]
    lines += ["| `%s` | %s | `%s` |" % (n, m.strip(), f) for n, (f, m) in sorted(other.items())]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--write", action="store_true")
    g.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    if a.write:
        with open(OUT, "w", encoding="utf-8", newline="\n") as f:
            f.write(render())
        print("wrote", os.path.relpath(OUT, ROOT))
        return 0
    if a.check:
        try:
            with open(OUT, encoding="utf-8") as f:
                cur = f.read()
        except OSError:
            cur = ""
        if cur != render():
            print("docs/lpc/env.md is out of date: run python docs/lpc/tools/scan_env.py --write", file=sys.stderr)
            return 1
        return 0
    for n, fs in scan().items():
        print(n, " ".join(fs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
