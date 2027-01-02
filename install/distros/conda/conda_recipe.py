#!/usr/bin/env python3
"""conda-forge recipe for lpc (install/distros/conda/recipe/meta.yaml): check it, bump it, build and test it locally.

    python3 install/distros/conda/conda_recipe.py check [--json]
        meta.yaml agrees with lp/__init__.py (version), pyproject.toml (console scripts, python/cryptography floors,
        licence) and install/distros/meta.json (summary, description, URLs). Exit 1 when it drifted.
    python3 install/distros/conda/conda_recipe.py bump [--version V] [--sha256 H | --sdist FILE] [--json]
        write version + sha256 into meta.yaml (version defaults to lp/__init__.py; sha256 from PyPI's sdist).
    python3 install/distros/conda/conda_recipe.py build [--sdist FILE] [--fetch-tool] [--tool-dir D] [--out D] [--json]
        build the recipe from a LOCAL sdist (made from this tree with `python -m build --sdist` unless --sdist is given)
        with conda-build, which also runs the recipe's test section (imports, pip check, lpc --version, logicpacks
        --version, lpc agent-help --json). conda-build comes from PATH, or with --fetch-tool from a throwaway micromamba
        env under --tool-dir (Linux/macOS, downloads micromamba + conda-forge packages).

Nothing here submits anything to conda-forge (see README.md for the staged-recipes path).
Exit codes: 0 ok, 1 drift or build/test failed, 2 bad input, 3 network (PyPI/micromamba unreachable), 4 build tool
unavailable (the message says why). Standard library only, Python 3.6+.
"""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
RECIPE = os.path.join(HERE, "recipe", "meta.yaml")
PYPI_JSON = "https://pypi.org/pypi/logicpacks/json"
MICROMAMBA = "https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-%s"
TEST_COMMANDS = ["lpc --version", "logicpacks --version", "lpc agent-help --json"]


class Fail(Exception):
    def __init__(self, msg, code=1):
        Exception.__init__(self, msg)
        self.code = code


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------ tiny Jinja + YAML subset (what meta.yaml uses)

SET_RE = re.compile(r'^\{%\s*set\s+(\w+)\s*=\s*(.+?)\s*%\}\s*$', re.M)


def jinja_vars(text, overrides=None):
    """The {% set %} lines: literal strings, or `x | default("lit")` (conda-forge's python_min pattern)."""
    out = {}
    for k, expr in SET_RE.findall(text):
        m = re.match(r'^"([^"]*)"$|^\'([^\']*)\'$', expr)
        d = re.match(r'^(\w+)\s*\|\s*default\(\s*"([^"]*)"\s*\)$', expr)
        if m:
            out[k] = m.group(1) if m.group(1) is not None else m.group(2)
        elif d:
            out[k] = (overrides or {}).get(d.group(1), d.group(2))
        else:
            raise Fail("meta.yaml: cannot read {%% set %s = %s %%}" % (k, expr), 2)
    out.setdefault("PYTHON", "python")
    out.update(overrides or {})
    return out


def render(text, overrides=None):
    v = jinja_vars(text, overrides)

    def one(m):
        expr = m.group(1).strip()
        g = re.match(r'^(\w+)(?:\[(\d+)\])?(?:\s*\|\s*(lower))?$', expr)
        if not g or g.group(1) not in v:
            raise Fail("meta.yaml: cannot render {{ %s }}" % expr, 2)
        s = v[g.group(1)]
        if g.group(2) is not None:
            s = s[int(g.group(2))]
        if g.group(3):
            s = s.lower()
        return s
    body = SET_RE.sub("", text)
    return re.sub(r"\{\{(.*?)\}\}", one, body)


def _scalar(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        return s[1:-1].replace("''", "'") if s[0] == "'" else s[1:-1]
    if re.match(r"^-?\d+$", s):
        return int(s)
    return s


def yaml_subset(text):
    """Parse the YAML subset conda recipes use here: nested mappings, lists of scalars, `|` block scalars, # comments."""
    lines = [l.rstrip("\n") for l in text.splitlines()]
    root = {}
    stack = [(-1, root)]  # (indent, container)
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        ind = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        while stack and ind <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if line.startswith("- "):
            if not isinstance(parent, list):
                raise Fail("meta.yaml: list item outside a list: %r" % raw, 2)
            parent.append(_scalar(line[2:]))
            continue
        m = re.match(r"^([\w.-]+):(?:\s+(.*))?$", line)
        if not m or not isinstance(parent, dict):
            raise Fail("meta.yaml: cannot parse line %r" % raw, 2)
        key, val = m.group(1), (m.group(2) or "").strip()
        if val == "|":
            block = []
            bind = None
            while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip(" ")) > ind):
                if lines[i].strip():
                    bind = bind if bind is not None else len(lines[i]) - len(lines[i].lstrip(" "))
                    block.append(lines[i][bind:])
                else:
                    block.append("")
                i += 1
            parent[key] = "\n".join(block).rstrip("\n") + "\n"
        elif val:
            parent[key] = _scalar(val)
        else:
            nxt = next((l for l in lines[i:] if l.strip() and not l.lstrip().startswith("#")), "")
            child = [] if nxt.strip().startswith("- ") else {}
            parent[key] = child
            stack.append((ind, child))
    return root


def load_recipe(path=RECIPE, overrides=None):
    text = _read(path)
    return text, jinja_vars(text, overrides), yaml_subset(render(text, overrides))


# ------------------------------------------------------------------ check

def lp_version(root=ROOT):
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', _read(os.path.join(root, "lp", "__init__.py")), re.M)
    if not m:
        raise Fail("no __version__ in lp/__init__.py", 2)
    return m.group(1)


def pyproject_facts(root=ROOT):
    pp = _read(os.path.join(root, "pyproject.toml"))
    scripts = re.search(r"\[project\.scripts\]\n(.*?)(?:\n\[|\Z)", pp, re.S)
    return {
        "name": re.search(r'^name\s*=\s*"([^"]+)"', pp, re.M).group(1),
        "python_min": re.search(r'^requires-python\s*=\s*">=\s*([0-9.]+)"', pp, re.M).group(1),
        "deps": re.findall(r'"([^"]+)"', re.search(r"^dependencies\s*=\s*\[(.*?)\]", pp, re.M | re.S).group(1)),
        "license": re.search(r'^license\s*=\s*"([^"]+)"', pp, re.M).group(1),
        "license_files": re.findall(r'"([^"]+)"', re.search(r"^license-files\s*=\s*\[(.*?)\]", pp, re.M).group(1)),
        "scripts": dict((k, v) for k, v in re.findall(r'^([\w-]+)\s*=\s*"([^"]+)"', scripts.group(1), re.M)),
    }


def _pep508_to_conda(dep):
    m = re.match(r"^([A-Za-z0-9_.-]+)\s*(.*)$", dep.strip())
    return (m.group(1).lower() + (" " + m.group(2).replace(" ", "") if m.group(2) else "")).strip()


def _release(v):
    m = re.match(r"^(\d+(?:\.\d+)*)$", str(v))
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _not_ahead(recipe_v, lp_v):
    """True when the recipe's (final) version is lp's or an earlier release of the same major version."""
    a, b = _release(recipe_v), _release(lp_v)
    if a is None or b is None:
        return recipe_v == lp_v
    return a[0] == b[0] and a <= b


def problems(root=ROOT, path=RECIPE):
    """Every way meta.yaml disagrees with the repo; [] when in step."""
    text, v, r = load_recipe(path)
    with open(os.path.join(root, "install", "distros", "meta.json"), "r", encoding="utf-8") as f:
        meta = json.load(f)
    pp = pyproject_facts(root)
    out = []

    def want(label, got, exp):
        if got != exp:
            out.append("%s: %r != %r" % (label, got, exp))

    want("package.name", r.get("package", {}).get("name"), pp["name"])
    want("package.name vs meta.json package", r.get("package", {}).get("name"), meta["package"])
    # The recipe points at a RELEASED sdist on PyPI, so it trails lp/__init__.py between a version bump and the PyPI upload
    # (bump it after each release). It may lag, never lead, and stays on lp's major version.
    rv, lv = str(r.get("package", {}).get("version")), lp_version(root)
    if not _not_ahead(rv, lv):
        out.append("package.version vs lp/__init__.py: %r is ahead of %r or on another major version" % (rv, lv))
    src = r.get("source", {})
    want("source.url", src.get("url"), "https://pypi.org/packages/source/l/logicpacks/logicpacks-%s.tar.gz" % rv)
    if not re.match(r"^[0-9a-f]{64}$", str(src.get("sha256", ""))):
        out.append("source.sha256 is not 64 hex chars")
    b = r.get("build", {})
    want("build.noarch", b.get("noarch"), "python")
    if "--no-deps" not in str(b.get("script", "")) or "--no-build-isolation" not in str(b.get("script", "")):
        out.append("build.script must be pip install . --no-deps --no-build-isolation")
    eps = dict(e.replace(" ", "").split("=", 1) for e in b.get("entry_points", []))
    want("build.entry_points vs pyproject [project.scripts]", eps, pp["scripts"])
    want("entry point names vs meta.json commands", sorted(eps), sorted(meta["commands"]))
    want("python_min default vs pyproject requires-python", v.get("python_min"), pp["python_min"])
    want("python_min default vs meta.json python_min", v.get("python_min"), meta["python_min"])
    req = r.get("requirements", {})
    host = req.get("host", [])
    want("requirements.host python", [h for h in host if h.split()[0] == "python"], ["python %s" % v.get("python_min")])
    bs = re.search(r'requires\s*=\s*\["setuptools>=([0-9.]+)"\]', _read(os.path.join(root, "pyproject.toml")))
    want("requirements.host setuptools vs [build-system]", [h for h in host if h.split()[0] == "setuptools"],
         ["setuptools >=%s" % (bs.group(1) if bs else "?")])
    if "pip" not in host:
        out.append("requirements.host needs pip")
    run = req.get("run", [])
    want("requirements.run", sorted(run), sorted(["python >=%s" % pp["python_min"]] + [_pep508_to_conda(d) for d in pp["deps"]]))
    want("cryptography floor vs meta.json cryptography_min", [x for x in run if x.startswith("cryptography")],
         ["cryptography >=%s" % meta["cryptography_min"]])
    t = r.get("test", {})
    cmds = t.get("commands", [])
    for c in TEST_COMMANDS + ["pip check"]:
        if c not in cmds:
            out.append("test.commands lacks %r" % c)
    for imp in ("lp", "lp.lpc.main", "logicpacks"):
        if imp not in t.get("imports", []):
            out.append("test.imports lacks %r" % imp)
    want("test.requires python", [x for x in t.get("requires", []) if x.split()[0] == "python"], ["python %s" % v.get("python_min")])
    a = r.get("about", {})
    want("about.home", a.get("home"), meta["urls"]["homepage"])
    want("about.dev_url", a.get("dev_url"), meta["urls"]["source"])
    want("about.doc_url", a.get("doc_url"), meta["urls"]["docs"])
    want("about.license vs pyproject", a.get("license"), pp["license"])
    want("about.license vs meta.json", a.get("license"), meta["license"])
    # the PyPI sdist is built from this tree (license files under oss/); the public export moves them to the root and
    # rewrites pyproject, not the recipe, which must keep matching the sdist: compare without that oss/ prefix
    def _nooss(paths):
        return [x[4:] if isinstance(x, str) and x.startswith("oss/") else x for x in (paths or [])]
    want("about.license_file vs pyproject license-files", _nooss(a.get("license_file")), _nooss(pp["license_files"]))
    want("about.summary vs meta.json", a.get("summary"), meta["summary"])
    want("about.description vs meta.json", a.get("description"), "\n".join(meta["description"]) + "\n")
    if not r.get("extra", {}).get("recipe-maintainers"):
        out.append("extra.recipe-maintainers is empty (conda-forge needs at least one GitHub handle)")
    for lf in pp["license_files"]:
        if not os.path.isfile(os.path.join(root, lf)):
            out.append("license file %s is missing from the tree" % lf)
    return out


# ------------------------------------------------------------------ bump

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pypi_sdist_sha256(version, url=PYPI_JSON):
    try:
        with urllib.request.urlopen(url.replace("/json", "/%s/json" % version), timeout=20) as resp:
            d = json.load(resp)
    except Exception as e:  # noqa: BLE001 - any network/HTTP failure is "PyPI did not answer"
        raise Fail("PyPI did not answer for logicpacks %s (%s); pass --sha256 or --sdist" % (version, e), 3)
    for u in d.get("urls", []):
        if u.get("packagetype") == "sdist":
            return u["digests"]["sha256"]
    raise Fail("PyPI has no sdist for logicpacks %s; pass --sha256 or --sdist" % version, 3)


def set_fields(text, version, sha):
    for k, val in (("version", version), ("sha256", sha)):
        text, n = re.subn(r'^(\{%%\s*set\s+%s\s*=\s*)"[^"]*"' % k, lambda m: m.group(1) + '"%s"' % val, text, flags=re.M)
        if n != 1:
            raise Fail("meta.yaml: expected one {%% set %s = ... %%} line" % k, 2)
    if version != jinja_vars(text).get("version"):
        raise Fail("meta.yaml: version did not take", 2)
    return text


def bump(version=None, sha=None, sdist=None, path=RECIPE):
    version = version or lp_version()
    if sha and not re.match(r"^[0-9a-f]{64}$", sha):
        raise Fail("--sha256 must be 64 lowercase hex chars", 2)
    if sdist:
        if not os.path.isfile(sdist):
            raise Fail("--sdist %s does not exist" % sdist, 2)
        sha = sha256_file(sdist)
    sha = sha or pypi_sdist_sha256(version)
    old = _read(path)
    new = set_fields(old, version, sha)
    # a new version starts at build number 0
    if jinja_vars(old).get("version") != version:
        new = re.sub(r"^(\s+number:\s*)\d+", r"\g<1>0", new, count=1, flags=re.M)
    with open(path, "w", encoding="utf-8") as f:
        f.write(new)
    return {"version": version, "sha256": sha, "changed": new != old}


# ------------------------------------------------------------------ build

def build_sdist(out_dir, root=ROOT):
    try:
        import build  # noqa: F401
    except ImportError:
        raise Fail("cannot make the local sdist: the Python package 'build' is not installed (pip install build)", 4)
    p = subprocess.run([sys.executable, "-m", "build", "--sdist", "--outdir", out_dir, root],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    tars = sorted(f for f in os.listdir(out_dir) if f.endswith(".tar.gz"))
    if p.returncode != 0 or not tars:
        raise Fail("python -m build --sdist failed:\n" + p.stdout[-3000:], 1)
    return os.path.join(out_dir, tars[-1])


def local_recipe(sdist, dest_dir, path=RECIPE):
    """A copy of meta.yaml whose source is the local sdist (file:// URL + its sha256) and whose version is the sdist's (the
    recipe may still name the last PyPI release); everything else unchanged."""
    text = _read(path)
    m = re.match(r"^logicpacks-(.+)\.tar\.gz$", os.path.basename(sdist))
    text = set_fields(text, m.group(1) if m else jinja_vars(text)["version"], sha256_file(sdist))
    url = "file://" + os.path.abspath(sdist).replace(os.sep, "/")
    text, n = re.subn(r"^(\s+url:\s*).*$", lambda m: m.group(1) + url, text, count=1, flags=re.M)
    if n != 1:
        raise Fail("meta.yaml: no source url line", 2)
    os.makedirs(dest_dir, exist_ok=True)
    with open(os.path.join(dest_dir, "meta.yaml"), "w", encoding="utf-8") as f:
        f.write(text)
    return dest_dir


def _mm_platform():
    sysname = platform.system().lower()
    mach = platform.machine().lower()
    arch = {"x86_64": "64", "amd64": "64", "aarch64": "aarch64", "arm64": "arm64", "ppc64le": "ppc64le"}.get(mach)
    if sysname == "linux" and arch:
        return "linux-" + arch
    if sysname == "darwin" and arch in ("64", "arm64"):
        return "osx-" + arch
    return None


def find_conda_build(fetch=False, tool_dir=None, log=print):
    """Path to a conda-build executable: PATH first; with fetch, a micromamba env under tool_dir."""
    exe = shutil.which("conda-build")
    if exe:
        return exe, "PATH"
    if not fetch:
        raise Fail("conda-build is not on PATH (and --fetch-tool was not given): cannot build the recipe here", 4)
    plat = _mm_platform()
    if not plat:
        raise Fail("no micromamba build for %s/%s: cannot fetch conda-build" % (platform.system(), platform.machine()), 4)
    tool_dir = os.path.abspath(tool_dir or os.path.join(tempfile.gettempdir(), "lpc-conda-tool"))
    os.makedirs(tool_dir, exist_ok=True)
    mm = os.path.join(tool_dir, "micromamba")
    if not os.path.isfile(mm):
        log("fetching micromamba (%s)" % plat)
        try:
            urllib.request.urlretrieve(MICROMAMBA % plat, mm + ".part")
        except Exception as e:  # noqa: BLE001
            raise Fail("could not download micromamba (%s): cannot fetch conda-build" % e, 3)
        os.chmod(mm + ".part", 0o755)
        os.replace(mm + ".part", mm)
    prefix = os.path.join(tool_dir, "env")
    cb = os.path.join(prefix, "bin", "conda-build")
    if not os.path.isfile(cb):
        log("creating a conda-build env from conda-forge (a few minutes)")
        env = dict(os.environ, MAMBA_ROOT_PREFIX=os.path.join(tool_dir, "root"))
        p = subprocess.run([mm, "create", "-y", "-q", "-p", prefix, "-c", "conda-forge", "--override-channels",
                            "conda-build", "python=3.12"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        if p.returncode != 0 or not os.path.isfile(cb):
            raise Fail("micromamba could not install conda-build:\n" + p.stdout[-3000:], 4)
    return cb, "micromamba env " + prefix


def build(sdist=None, fetch=False, tool_dir=None, out=None, log=print):
    work = tempfile.mkdtemp(prefix="lpc-conda-")
    if not sdist:
        log("making the local sdist with python -m build --sdist")
        sdist = build_sdist(os.path.join(work, "dist"))
    elif not os.path.isfile(sdist):
        raise Fail("--sdist %s does not exist" % sdist, 2)
    cb, where = find_conda_build(fetch, tool_dir, log)
    rdir = local_recipe(sdist, os.path.join(work, "recipe"))
    out = os.path.abspath(out or os.path.join(work, "out"))
    os.makedirs(out, exist_ok=True)
    env = dict(os.environ, CONDA_PKGS_DIRS=os.path.join(work, "pkgs"))
    env.pop("PYTHONPATH", None)
    cmd = [cb, rdir, "-c", "conda-forge", "--override-channels", "--no-anaconda-upload", "--output-folder", out,
           "--croot", os.path.join(work, "croot")]
    log("running: conda-build (%s) on %s" % (where, os.path.basename(sdist)))
    p = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    pkgs = []
    for dp, _, fs in os.walk(out):
        pkgs += [os.path.join(dp, f) for f in fs if f.startswith("logicpacks-") and (f.endswith(".conda") or f.endswith(".tar.bz2"))]
    ran = [c for c in TEST_COMMANDS if ("+ " + c) in p.stdout or c in p.stdout]
    res = {"ok": p.returncode == 0 and bool(pkgs), "rc": p.returncode, "tool": where, "sdist": sdist, "packages": pkgs,
           "tests_seen": ran, "tests_passed": "TEST END" in p.stdout or "All tests passed" in p.stdout, "work": work,
           "log_tail": p.stdout[-4000:]}
    if not res["ok"]:
        raise Fail("conda-build failed (rc %d):\n%s" % (p.returncode, p.stdout[-6000:]), 1)
    return res


# ------------------------------------------------------------------ cli

def main(argv=None):
    ap = argparse.ArgumentParser(prog="conda_recipe.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("check")
    c.add_argument("--json", action="store_true")
    b = sub.add_parser("bump")
    b.add_argument("--version")
    g = b.add_mutually_exclusive_group()
    g.add_argument("--sha256")
    g.add_argument("--sdist")
    b.add_argument("--json", action="store_true")
    d = sub.add_parser("build")
    d.add_argument("--sdist")
    d.add_argument("--fetch-tool", action="store_true")
    d.add_argument("--tool-dir")
    d.add_argument("--out")
    d.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help(sys.stderr)
        return 2
    log = (lambda s: sys.stderr.write(s + "\n")) if a.json else print
    try:
        if a.cmd == "check":
            p = problems()
            res = {"ok": not p, "problems": p}
            if not a.json:
                print("meta.yaml in step" if not p else "meta.yaml drifted:\n  " + "\n  ".join(p))
            rc = 0 if not p else 1
        elif a.cmd == "bump":
            res = dict(bump(a.version, a.sha256, a.sdist), ok=True)
            if not a.json:
                print("meta.yaml: %s sha256 %s (%s)" % (res["version"], res["sha256"], "changed" if res["changed"] else "unchanged"))
            rc = 0
        else:
            res = build(a.sdist, a.fetch_tool, a.tool_dir, a.out, log)
            if not a.json:
                print("built and tested: " + ", ".join(res["packages"]))
            rc = 0
    except Fail as e:
        res, rc = {"ok": False, "error": str(e), "exit": e.code}, e.code
        if not a.json:
            sys.stderr.write("conda_recipe.py: %s\n" % e)
    if a.json:
        print(json.dumps(res))
    return rc


if __name__ == "__main__":
    sys.exit(main())
