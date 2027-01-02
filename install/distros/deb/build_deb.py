#!/usr/bin/env python3
"""Build logicpacks_<ver>_all.deb from a logicpacks wheel, in pure Python (no dpkg-deb, runs on macOS and Linux).

    python3 install/distros/deb/build_deb.py dist/logicpacks-1.0.47-py3-none-any.whl -o dist/
    python3 install/distros/deb/build_deb.py <wheel> --vendor-wheel dist/somedep-1.0-py3-none-any.whl -o dist/

What goes in the package:
  /usr/lib/logicpacks/                 the wheel's files (lp/, logicpacks/, the .dist-info) plus any vendored pure-python wheels
  /usr/bin/lpc, /usr/bin/logicpacks    small python3 wrappers that put /usr/lib/logicpacks first on sys.path and run the entry point
  /usr/lib/logicpacks/bin/lpc          the same lpc wrapper; /etc/profile.d/logicpacks.sh (a conffile) and fish's
                                       vendor_conf.d/logicpacks.fish put this folder first on PATH for non-root shells,
                                       because the CUPS printer tool /usr/sbin/lpc comes before /usr/bin on Ubuntu
  /usr/share/bash-completion/..., zsh vendor-completions, fish vendor_completions.d, /usr/share/man/man1/lpc.1.gz
                                       the generated files install/distros/meta.json names (extras), when present
Names, description, maintainer, homepage, floors and the layout come from install/distros/meta.json (the block between
the distro-meta markers below is written by install/distros/meta.py). postinst carries the one lpc name-clash check.
  /usr/share/doc/logicpacks/copyright, changelog.Debian.gz
Depends: python3 (>= 3.9), python3-cryptography (>= 41). cryptography comes from Debian/Ubuntu, never vendored (it has a
native part). The floor is the higher of lp/deps.py's MIN (41) and the wheel's own `cryptography>=` pin, so apt refuses to
install on a release whose python3-cryptography is too old (Debian 12, Ubuntu 22.04) instead of lp fetching its own copy
from PyPI at run time. The wrappers also set LP_NO_AUTO_DEPS=1, so lp never pip-installs into the home folder.
Every other Requires-Dist of the wheel must be given with --vendor-wheel (pure-python wheels only) or the build stops.

The .deb format is an ar archive with three members: debian-binary ("2.0\n"), control.tar.gz, data.tar.gz.
Output is reproducible: fixed mtimes (SOURCE_DATE_EPOCH or the wheel's build time), root:root owners, sorted members.
Nothing here signs or publishes anything.
"""
import argparse
import calendar
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import zipfile
import zlib

# >>> distro-meta (written by install/distros/meta.py from meta.json; do not edit by hand)
PACKAGE = 'logicpacks'
DEFAULT_MAINTAINER = 'TechRealm <security@logicpacks.io>'
HOMEPAGE = 'https://logicpacks.io'
PYTHON_DEPENDS = 'python3 (>= 3.9)'
SYSTEM_DEPS = {'cryptography': ('python3-cryptography', '41')}
DESCRIPTION = 'LogicPacks lpc: local workspaces, coding agent, image and video gen in one CLI\n lpc opens a LogicPacks workspace for any folder on your own machine, like `code .`:\n multiplayer coding, Creative Studio (image and video gen), terminal, Jupyter and Python,\n GPU rent and connect, deploy and share links. `lpc login` links a LogicPacks account for\n credits; your own AI keys work without one. The logicpacks command (the LogicPacks CLI\n and Python SDK) is included.\n .\n lpc is installed in /usr/lib/logicpacks/bin too; /etc/profile.d/logicpacks.sh puts that folder first\n on PATH for login shells, because the CUPS printer tool is also called lpc.'
EXTRAS = {'man': 'docs/lpc/man/lpc.1', 'bash': 'install/distros/completions/lpc.bash', 'zsh': 'install/distros/completions/_lpc', 'fish': 'install/distros/completions/lpc.fish', 'powershell': 'install/distros/completions/lpc.ps1'}
LPC_DIR = '/usr/lib/logicpacks/bin'
USR_BIN_LPC = True
PROFILE_SH = ('/etc/profile.d/logicpacks.sh', '# logicpacks: put LogicPacks\' lpc first on PATH. Another program is called lpc too (the CUPS printer tool,\n# /usr/bin/lpc or /usr/sbin/lpc), and it may come first. From the logicpacks package (install/distros/meta.json).\n# Root shells are left alone: lpc never needs root, and `sudo lpc` keeps running the printer tool.\nif [ "$(id -u 2>/dev/null)" != 0 ]; then\n    case ":${PATH}:" in\n        *":/usr/lib/logicpacks/bin:"*) ;;\n        *) PATH="/usr/lib/logicpacks/bin${PATH:+:$PATH}"; export PATH ;;\n    esac\nfi\n')
FISH_CONF = ('/usr/share/fish/vendor_conf.d/logicpacks.fish', "# logicpacks: put LogicPacks' lpc first on PATH (the CUPS printer tool is called lpc too). Root shells are left alone.\n# From the logicpacks package (install/distros/meta.json).\nif test (id -u) != 0; and not contains -- /usr/lib/logicpacks/bin $PATH\n    set -gx PATH /usr/lib/logicpacks/bin $PATH\nend\n")
POSTINST_CLASH = '# >>> lpc-clash-check (copied from install/distros/clash-check.sh by install/distros/meta.py; edit it there)\nlpc_clash_check() {\n    # lpc_clash_check [PATHLIST]: walk PATHLIST (default $PATH) in order and find the first executable lpc.\n    # Sets LPC_CLASH_FIRST (that file, or empty) and LPC_CLASH_OTHERS (non-LogicPacks lpc files, space separated).\n    # Returns 0 when the first lpc is LogicPacks, 1 when another lpc comes first, 2 when there is no lpc at all.\n    LPC_CLASH_FIRST=""\n    LPC_CLASH_OTHERS=""\n    _lcc_rc=2\n    _lcc_seen=" "\n    _lcc_rest="${1-$PATH}:"\n    while [ -n "$_lcc_rest" ]; do\n        _lcc_d=${_lcc_rest%%:*}\n        _lcc_rest=${_lcc_rest#*:}\n        [ -n "$_lcc_d" ] || continue\n        _lcc_f="${_lcc_d%/}/lpc"\n        if [ ! -f "$_lcc_f" ] || [ ! -x "$_lcc_f" ]; then continue; fi\n        _lcc_r=$(readlink -f "$_lcc_f" 2>/dev/null) || _lcc_r=""\n        [ -n "$_lcc_r" ] || _lcc_r=$_lcc_f\n        case "$_lcc_seen" in *" $_lcc_r "*) continue ;; esac\n        _lcc_seen="$_lcc_seen$_lcc_r "\n        if grep -qiE \'logicpacks|lp[.]lpc[.]main\' "$_lcc_r" 2>/dev/null; then\n            [ -n "$LPC_CLASH_FIRST" ] || { LPC_CLASH_FIRST=$_lcc_f; _lcc_rc=0; }\n        else\n            LPC_CLASH_OTHERS="$LPC_CLASH_OTHERS${LPC_CLASH_OTHERS:+ }$_lcc_f"\n            [ -n "$LPC_CLASH_FIRST" ] || { LPC_CLASH_FIRST=$_lcc_f; _lcc_rc=1; }\n        fi\n    done\n    return $_lcc_rc\n}\n# <<< lpc-clash-check\n_lcc_rc=0\nlpc_clash_check "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" || _lcc_rc=$?\nif [ "$_lcc_rc" = 1 ]; then\n    echo "logicpacks: note: $LPC_CLASH_FIRST is another program called lpc (usually the CUPS printer tool; printing still uses it)." >&2\n    echo "logicpacks: new login shells run LogicPacks\' lpc first: /etc/profile.d/logicpacks.sh puts /usr/lib/logicpacks/bin first on PATH (root shells are left alone)." >&2\n    echo "logicpacks: in a shell that is already open, run /usr/lib/logicpacks/bin/lpc or: export PATH=/usr/lib/logicpacks/bin:\\$PATH" >&2\nelif [ "$_lcc_rc" = 2 ]; then\n    echo "logicpacks: lpc is in /usr/lib/logicpacks/bin. Open a new login shell (/etc/profile.d/logicpacks.sh adds it to PATH) or run: export PATH=/usr/lib/logicpacks/bin:\\$PATH" >&2\nfi\n'
# <<< distro-meta
LIB_DIR = "usr/lib/logicpacks"
# /usr/bin wrappers the package always ships: name -> fallback entry points (first importable one wins) when the wheel has none
WRAPPERS = {
    "logicpacks": ["lp.cli:main"],
    "lpc": ["lp.lpc.main:entry", "lp.cli:main"],
}
HERE = os.path.dirname(os.path.abspath(__file__))
DISTROS = os.path.dirname(HERE)
REPO_ROOT = os.path.dirname(os.path.dirname(DISTROS))
COPYRIGHT = """\
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: logicpacks
Source: https://github.com/Tech-Realm/logicpacks-cli

Files: *
Copyright: TechRealm
License: Apache-2.0
 On Debian systems the full text of the Apache License 2.0 is in
 /usr/share/common-licenses/Apache-2.0.
"""
POSTINST = """\
#!/bin/sh
# byte-compile the package's own files once, so the first lpc run is fast (python cannot write __pycache__ there as a user)
set -e
if [ "$1" = configure ] && command -v python3 >/dev/null 2>&1; then
    python3 -m compileall -q -j 0 /usr/lib/logicpacks >/dev/null 2>&1 || true
fi
# the lpc name-clash note (install/distros/clash-check.sh + meta.py's post_note): CUPS also has a command called lpc
if [ "$1" = configure ]; then
@CLASH@fi
exit 0
"""
PRERM = """\
#!/bin/sh
# remove the __pycache__ folders postinst made inside the package's own folder (dpkg does not know about them)
set -e
if [ -d /usr/lib/logicpacks ]; then
    find /usr/lib/logicpacks -depth -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
fi
exit 0
"""


def postinst():
    return POSTINST.replace("@CLASH@", "".join(("    " + line if line else "") + "\n" for line in POSTINST_CLASH.splitlines()))


class BuildError(Exception):
    pass


def _vtuple(text):
    return tuple(int(x) for x in re.findall(r"\d+", text)[:3])


def system_depends(wheels):
    """Depends entries for the Requires-Dist that Debian provides: the package with the higher of our floor and the
    wheel's own lower bound (>=, ~=, ==). Every SYSTEM_DEPS entry is listed even if no wheel names it (lp imports it)."""
    floors = {name: floor for name, (_, floor) in SYSTEM_DEPS.items()}
    for w in wheels:
        for name, spec in w.requirements():
            if name not in SYSTEM_DEPS:
                continue
            for op, ver in re.findall(r"(>=|~=|==|>)\s*([0-9][0-9.]*)", spec):
                if _vtuple(ver) > _vtuple(floors[name]):
                    floors[name] = ver.rstrip(".")
    return ["%s (>= %s)" % (SYSTEM_DEPS[n][0], floors[n]) for n in sorted(SYSTEM_DEPS)]


def changelog(version, maintainer, mtime):
    """usr/share/doc/<pkg>/changelog.Debian.gz (Debian policy 12.7); gzip -9n so the bytes are reproducible."""
    import email.utils
    text = "%s (%s) stable; urgency=medium\n\n  * Upstream release %s, built from the PyPI wheel.\n    Changes: https://logicpacks.io\n\n -- %s  %s\n" % (
        PACKAGE, version, version, maintainer, email.utils.formatdate(mtime, usegmt=False).replace("-0000", "+0000"))
    return gzip.compress(text.encode(), compresslevel=9, mtime=0)


# ---------------------------------------------------------------- wheel reading

def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_metadata(text):
    """RFC 822-ish METADATA / WHEEL file -> {field: [values]} (headers only, the body after the blank line is dropped)."""
    out = {}
    key = None
    for line in text.splitlines():
        if not line.strip():
            break
        if line[:1] in (" ", "\t") and key:
            out[key][-1] += "\n" + line.strip()
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        out.setdefault(key, []).append(val.strip())
    return out


def parse_entry_points(text):
    """entry_points.txt -> {name: "module:attr"} of the [console_scripts] section."""
    out = {}
    section = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section == "console_scripts" and "=" in line:
            name, _, ref = line.partition("=")
            out[name.strip()] = ref.split("[")[0].strip()
    return out


class Wheel:
    def __init__(self, path):
        self.path = path
        if not path.endswith(".whl") or not os.path.isfile(path):
            raise BuildError("not a wheel file: %s" % path)
        self.zf = zipfile.ZipFile(path)
        names = self.zf.namelist()
        infos = sorted({n.split("/")[0] for n in names if n.split("/")[0].endswith(".dist-info")})
        if len(infos) != 1:
            raise BuildError("%s: expected one .dist-info folder, found %d" % (path, len(infos)))
        self.dist_info = infos[0]
        self.data_dir = self.dist_info[: -len(".dist-info")] + ".data"
        self.meta = parse_metadata(self._read(self.dist_info + "/METADATA"))
        self.wheel_meta = parse_metadata(self._read(self.dist_info + "/WHEEL"))
        ep = self.dist_info + "/entry_points.txt"
        self.entry_points = parse_entry_points(self._read(ep)) if ep in names else {}
        self.name = self.meta.get("Name", [""])[0]
        self.version = self.meta.get("Version", [""])[0]
        if not self.name or not self.version:
            raise BuildError("%s: METADATA has no Name/Version" % path)
        pure = self.wheel_meta.get("Root-Is-Purelib", ["false"])[0].lower() == "true"
        tags = self.wheel_meta.get("Tag", [])
        if not pure or not tags or not all(t.endswith("-none-any") for t in tags):
            raise BuildError("%s: only pure-python wheels (py3-none-any) can go in an Architecture: all package" % path)

    def _read(self, name):
        try:
            return self.zf.read(name).decode("utf-8")
        except KeyError:
            raise BuildError("%s: missing %s" % (self.path, name))

    def requirements(self):
        """Hard requirements: Requires-Dist lines without an `extra ==` marker -> [(normalised name, specifier text)]."""
        out = []
        for line in self.meta.get("Requires-Dist", []):
            req, _, marker = line.partition(";")
            if "extra" in marker:
                continue
            m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*\(?([^)]*)\)?", req)
            if m:
                out.append((_norm(m.group(1)), m.group(2).strip()))
        return out

    def requires(self):
        return [n for n, _ in self.requirements()]

    def close(self):
        self.zf.close()

    def files(self):
        """(path inside /usr/lib/logicpacks, bytes, executable) for every file the wheel installs into site-packages."""
        for info in self.zf.infolist():
            n = info.filename
            if n.endswith("/"):
                continue
            if n.startswith(self.data_dir + "/"):
                rest = n[len(self.data_dir) + 1:]
                kind, _, sub = rest.partition("/")
                if kind in ("purelib", "platlib") and sub:
                    n = sub
                else:
                    continue        # scripts/headers/data: we write our own /usr/bin wrappers; nothing else is used by lp
            if "__pycache__/" in n or n.endswith((".pyc", ".pyo")):
                continue
            parts = n.split("/")
            if any(p in ("", ".", "..") for p in parts) or n.startswith("/"):
                raise BuildError("%s: unsafe path in wheel: %r" % (self.path, n))
            mode = (info.external_attr >> 16) & 0o777
            yield n, self.zf.read(info), bool(mode & 0o111)


# ---------------------------------------------------------------- helpers

_PEP440 = re.compile(r"""
    v?
    (?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?:[-_.]?(?P<pre_l>alpha|beta|preview|pre|rc|c|a|b)[-_.]?(?P<pre_n>[0-9]+)?)?
    (?:-(?P<post_n1>[0-9]+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?)?
    (?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
""", re.VERBOSE)
_PRE = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "rc": "rc", "c": "rc", "pre": "rc", "preview": "rc"}


def deb_version(v):
    """PEP 440 version -> a Debian version that dpkg sorts in the same order as PEP 440.

    1.0.48.dev3 -> 1.0.48~~dev3   (before every pre-release: '~~' sorts before '~a')
    1.0.48a1    -> 1.0.48~a1      1.0.48a1.dev2 -> 1.0.48~a1~dev2   1.0.48a1.post1 -> 1.0.48~a1+post1
    1.0.48rc1   -> 1.0.48~rc1     (c, pre, preview are spellings of rc)
    1.0.48      -> 1.0.48
    1.0.48+abc  -> 1.0.48+local.abc   (after the release, before .post: 'local' < 'post')
    1.0.48.post1.dev2 -> 1.0.48+post1~dev2    1.0.48.post1 -> 1.0.48+post1     2!1.0 -> 2:1.0
    """
    m = _PEP440.fullmatch(v.strip().lower())
    if not m:
        raise BuildError("cannot turn version %r into a Debian version (not a PEP 440 version)" % v)
    out = m.group("release")
    if m.group("epoch"):
        out = "%d:%s" % (int(m.group("epoch")), out)
    pre = m.group("pre_l")
    post = m.group("post_n1") or (m.group("post_n2") or "0" if m.group("post_l") else None)
    dev = (m.group("dev_n") or "0") if m.group("dev_l") else None
    if pre:
        out += "~%s%d" % (_PRE[pre], int(m.group("pre_n") or 0))
    elif dev is not None and post is None:
        out += "~"                      # a bare .devN sorts before any pre-release of the same release
    if post is not None:
        out += "+post%d" % int(post)
    if dev is not None:
        out += "~dev%d" % int(dev)
    if m.group("local"):
        out += "+local." + re.sub(r"[-_.]", ".", m.group("local"))
    return out


def wrapper_script(name, refs):
    """A /usr/bin/<name> python3 wrapper. It finds the lib folder next to its own real location (../lib/logicpacks),
    so the same file works installed and in an unpacked test tree. refs: entry points to try, the first importable wins
    (the last one is used as is, so a real import error inside it is shown, not hidden)."""
    for ref in refs:
        mod, _, attr = ref.partition(":")
        if not re.match(r"^[A-Za-z_][\w.]*$", mod) or not re.match(r"^[A-Za-z_][\w.]*$", attr or "main"):
            raise BuildError("bad entry point %r for %s" % (ref, name))
    return """#!/usr/bin/python3
# {name}: LogicPacks wrapper from the logicpacks Debian package. Runs the code in /usr/lib/logicpacks.
import importlib
import importlib.util
import os
import sys

# cryptography comes from python3-cryptography (Depends): never let lp pip-install its own copy into ~/.logicpacks
os.environ.setdefault("LP_NO_AUTO_DEPS", "1")
_here = os.path.dirname(os.path.realpath(__file__))
# /usr/bin/<name> -> /usr/lib/logicpacks; /usr/lib/logicpacks/bin/<name> (lpc, see LPC_DIR) -> its parent
_lib = os.path.dirname(_here) if os.path.basename(os.path.dirname(_here)) == "logicpacks" else os.path.join(os.path.dirname(_here), "lib", "logicpacks")
sys.path.insert(0, _lib)
_REFS = {refs!r}


def _have(mod):
    try:
        return importlib.util.find_spec(mod) is not None
    except ImportError:
        return False


def _entry():
    for i, ref in enumerate(_REFS):
        mod, _, attr = ref.partition(":")
        if i < len(_REFS) - 1 and not _have(mod):
            continue
        obj = importlib.import_module(mod)
        for part in (attr or "main").split("."):
            obj = getattr(obj, part)
        return obj


if __name__ == "__main__":
    sys.argv[0] = {name!r}
    sys.exit(_entry()())
""".format(name=name, refs=list(refs))


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def meta_extras(repo_root=REPO_ROOT):
    """The generated man page + bash/zsh/fish completions named in meta.json's extras -> [(deb path, bytes, mode)].
    Missing files are skipped (a wheel-only checkout)."""
    dest = {"bash": "usr/share/bash-completion/completions/lpc", "zsh": "usr/share/zsh/vendor-completions/_lpc",
            "fish": "usr/share/fish/vendor_completions.d/lpc.fish"}
    out = []
    for kind, rel in sorted(EXTRAS.items()):
        src = os.path.join(repo_root, rel)
        if not os.path.isfile(src):
            continue
        if kind in dest:
            out.append((dest[kind], _read(src), 0o644))
        elif kind == "man":
            m = re.match(r"^[\w.-]+\.([1-9])$", os.path.basename(rel))
            if m:
                out.append(("usr/share/man/man%s/%s.gz" % (m.group(1), os.path.basename(rel)),
                            gzip.compress(_read(src), compresslevel=9, mtime=0), 0o644))
    return out


def find_extras(root=None):
    """Completions and man pages -> [(deb path, bytes, mode)]. root=None: the files meta.json names (the default);
    a folder: its completions/ and man/ subfolders (kept for builds from an unpacked extras folder)."""
    if root is None:
        return meta_extras()
    out = []
    comp = os.path.join(root, "completions")
    if os.path.isdir(comp):
        for fn in sorted(os.listdir(comp)):
            src = os.path.join(comp, fn)
            if not os.path.isfile(src) or fn.startswith("."):
                continue
            data = _read(src)
            if fn.endswith(".bash"):
                out.append(("usr/share/bash-completion/completions/" + fn[: -len(".bash")], data, 0o644))
            elif fn.endswith(".zsh"):
                out.append(("usr/share/zsh/vendor-completions/_" + fn[: -len(".zsh")], data, 0o644))
            elif fn.startswith("_"):
                out.append(("usr/share/zsh/vendor-completions/" + fn, data, 0o644))
            elif fn.endswith(".fish"):
                out.append(("usr/share/fish/vendor_completions.d/" + fn, data, 0o644))
    man = os.path.join(root, "man")
    if os.path.isdir(man):
        for fn in sorted(os.listdir(man)):
            src = os.path.join(man, fn)
            m = re.match(r"^[\w.-]+\.([1-9])(\.gz)?$", fn)
            if not m or not os.path.isfile(src):
                continue
            data = _read(src)
            if not m.group(2):
                data = gzip.compress(data, compresslevel=9, mtime=0)
                fn += ".gz"
            out.append(("usr/share/man/man%s/%s" % (m.group(1), fn), data, 0o644))
    return out


def _tar_gz(entries, mtime):
    """entries: [(path, bytes|None, mode)] (None = directory) -> gzip'd GNU tar, members as ./path, parents added, sorted."""
    files = {}
    dirs = set()
    for path, data, mode in entries:
        path = path.strip("/")
        if data is None:
            dirs.add(path)
            continue
        if path in files:
            raise BuildError("two files for the same path: " + path)
        files[path] = (data, mode)
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tf:
        def add(name, data, mode, isdir):
            ti = tarfile.TarInfo(name)
            ti.mtime = mtime
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mode = mode
            if isdir:
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
            else:
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        add("./", None, 0o755, True)
        for d in sorted(dirs):
            add("./" + d + "/", None, 0o755, True)
        for p in sorted(files):
            data, mode = files[p]
            add("./" + p, data, mode, False)
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=9, mtime=mtime, filename="") as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


def ar_archive(members, mtime):
    """members: [(name, bytes)] -> a common-format ar archive as dpkg reads it."""
    out = [b"!<arch>\n"]
    for name, data in members:
        if len(name) > 16:
            raise BuildError("ar member name too long: " + name)
        hdr = "%-16s%-12d%-6d%-6d%-8s%-10d`\n" % (name, mtime, 0, 0, "100644", len(data))
        assert len(hdr) == 60
        out.append(hdr.encode("ascii"))
        out.append(data)
        if len(data) % 2:
            out.append(b"\n")
    return b"".join(out)


def control_text(fields):
    order = ["Package", "Version", "Architecture", "Maintainer", "Installed-Size", "Depends", "Section", "Priority", "Homepage", "Description"]
    lines = []
    for k in order:
        if fields.get(k):
            lines.append("%s: %s" % (k, fields[k]))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- build

def build(wheel_path, out_dir, vendor_wheels=(), maintainer=DEFAULT_MAINTAINER, extras_root=None, mtime=None, log=None):
    """Build the .deb, return its path."""
    log = log or (lambda *a: None)
    opened = []
    try:
        return _build(wheel_path, out_dir, vendor_wheels, maintainer, extras_root, mtime, log, opened)
    finally:
        for w in opened:
            w.close()


def _build(wheel_path, out_dir, vendor_wheels, maintainer, extras_root, mtime, log, opened):
    main = Wheel(wheel_path)
    opened.append(main)
    if _norm(main.name) != PACKAGE:
        raise BuildError("%s is a %r wheel, expected %r" % (wheel_path, main.name, PACKAGE))
    vendors = []
    for p in vendor_wheels:
        vendors.append(Wheel(p))
        opened.append(vendors[-1])
    given = {_norm(w.name) for w in vendors}
    missing = []
    for w in [main] + vendors:
        for dep in w.requires():
            if dep in SYSTEM_DEPS or dep in given:
                continue
            missing.append("%s (needed by %s)" % (dep, w.name))
    if missing:
        raise BuildError("these dependencies are not in the system Depends and were not given with --vendor-wheel: " + ", ".join(sorted(set(missing))))
    if mtime is None:
        sde = os.environ.get("SOURCE_DATE_EPOCH")
        if sde and sde.isdigit():
            mtime = int(sde)
        else:
            dt = main.zf.getinfo(main.dist_info + "/METADATA").date_time
            mtime = calendar.timegm(dt + (0, 0, 0))     # zip times carry no zone: read as UTC so every builder gets the same bytes
    version = deb_version(main.version)

    data_entries = []
    seen = {}
    for w in [main] + vendors:
        for rel, data, exe in w.files():
            if rel in seen:
                raise BuildError("%s and %s both install %s" % (seen[rel], w.name, rel))
            seen[rel] = w.name
            data_entries.append((LIB_DIR + "/" + rel, data, 0o755 if exe else 0o644))
    eps = dict(main.entry_points)
    for name, fallbacks in WRAPPERS.items():
        refs = [eps[name]] if name in eps else list(fallbacks)
        script = wrapper_script(name, refs).encode()
        if name == "lpc":
            # lpc also lives in LPC_DIR, which /etc/profile.d/logicpacks.sh puts first on PATH: the CUPS printer tool is
            # /usr/sbin/lpc here and /etc/environment puts /usr/sbin before /usr/bin (meta.json linux/clash)
            data_entries.append((LPC_DIR.strip("/") + "/lpc", script, 0o755))
            if not USR_BIN_LPC:
                continue
        data_entries.append(("usr/bin/" + name, script, 0o755))
    for path, text in (PROFILE_SH, FISH_CONF):
        data_entries.append((path.strip("/"), text.encode(), 0o644))
    data_entries += find_extras(extras_root)
    data_entries.append(("usr/share/doc/%s/copyright" % PACKAGE, COPYRIGHT.encode(), 0o644))
    data_entries.append(("usr/share/doc/%s/changelog.Debian.gz" % PACKAGE, changelog(version, maintainer, mtime), 0o644))

    installed_kib = sum((len(d) + 1023) // 1024 for _, d, _ in data_entries) + 4
    fields = {
        "Package": PACKAGE,
        "Version": version,
        "Architecture": "all",
        "Maintainer": maintainer,
        "Installed-Size": str(installed_kib),
        "Depends": ", ".join([PYTHON_DEPENDS] + system_depends([main] + vendors)),
        "Section": "devel",
        "Priority": "optional",
        "Homepage": HOMEPAGE,
        "Description": DESCRIPTION,
    }
    md5sums = "".join("%s  %s\n" % (hashlib.md5(d).hexdigest(), p) for p, d, _ in sorted(data_entries))
    control_entries = [
        ("control", control_text(fields).encode(), 0o644),
        ("md5sums", md5sums.encode(), 0o644),
        ("conffiles", ("/" + PROFILE_SH[0].strip("/") + "\n").encode(), 0o644),
        ("postinst", postinst().encode(), 0o755),
        ("prerm", PRERM.encode(), 0o755),
    ]
    deb = ar_archive([
        ("debian-binary", b"2.0\n"),
        ("control.tar.gz", _tar_gz(control_entries, mtime)),
        ("data.tar.gz", _tar_gz(data_entries, mtime)),
    ], mtime)
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, "%s_%s_all.deb" % (PACKAGE, version.split(":", 1)[-1]))     # file names carry no epoch
    tmp = out + ".part"
    with open(tmp, "wb") as f:
        f.write(deb)
    os.replace(tmp, out)
    log("built %s (%d files, %d KiB installed)" % (out, len(data_entries), installed_kib))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build logicpacks_<ver>_all.deb from a logicpacks wheel (pure Python, no dpkg needed).")
    ap.add_argument("wheel", help="the logicpacks-<ver>-py3-none-any.whl to package")
    ap.add_argument("-o", "--out", default=".", help="output folder (default: current folder)")
    ap.add_argument("--vendor-wheel", action="append", default=[], metavar="WHL", help="extra pure-python dependency wheel to put in /usr/lib/logicpacks (repeatable)")
    ap.add_argument("--maintainer", default=DEFAULT_MAINTAINER, help="Maintainer field (default: %(default)s)")
    ap.add_argument("--extras-root", default=None, help="folder holding completions/ and man/ (default: the files install/distros/meta.json names)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    a = ap.parse_args(argv)

    def fail(msg, code):
        if a.json:
            print(json.dumps({"ok": False, "error": msg, "exit_code": code}))
        else:
            print("build_deb: " + msg, file=sys.stderr)
        return code

    try:
        out = build(a.wheel, a.out, a.vendor_wheel, a.maintainer, a.extras_root, log=(None if a.json else print))
        size, sha = os.path.getsize(out), hashlib.sha256(_read(out)).hexdigest()
    except BuildError as e:
        return fail(str(e), 2)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, UnicodeDecodeError) as e:
        return fail("%s: not a readable wheel (%s: %s)" % (a.wheel, type(e).__name__, e), 2)
    except OSError as e:
        return fail("%s: %s" % (e.filename or a.out, e.strerror or e), 2)
    except Exception as e:      # an unexpected bug: still one JSON object and a non-zero exit for agents
        return fail("internal error: %s: %s" % (type(e).__name__, e), 1)
    if a.json:
        print(json.dumps({"ok": True, "deb": out, "size": size, "sha256": sha}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
