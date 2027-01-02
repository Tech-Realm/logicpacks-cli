#!/usr/bin/env python3
"""Lay the logicpacks wheel out for a distro package (used by logicpacks.spec in %install).

  python3 lp_rpm_install.py --wheel W --root BUILDROOT [--extras DIR] [--filelist OUT]

Layout (the same one the .deb uses; README.md in this folder):
  /usr/lib/logicpacks/                          the wheel's contents (lp/, logicpacks/, *.dist-info/)
  /usr/lib/logicpacks/logicpacks-distro.json    marker: {"manager", "upgrade"} for lp self-update / the update notice
  /usr/bin/logicpacks                           small python3 wrapper made from the wheel's entry point
  /usr/lib/logicpacks/bin/lpc                   the lpc wrapper (not /usr/bin: Fedora's cups-client has /usr/bin/lpc)
  /etc/profile.d/logicpacks.sh, /usr/share/fish/vendor_conf.d/logicpacks.fish   put that folder first on PATH
  /usr/share/bash-completion/completions/<cmd>  bash completion, when present
  /usr/share/zsh/site-functions/_<cmd>          zsh completion, when present
  /usr/share/fish/vendor_completions.d/<cmd>.fish  fish completion, when present
  /usr/share/man/man1/<cmd>.1                   man page, when present (rpm gzips it)

Pure stdlib, Python 3.6+, so it runs inside any Fedora/RHEL build root and in the tests on any OS.
Exit codes: 0 ok, 2 bad input (wheel missing, entry point missing, platform wheel).
"""
import argparse
import configparser
import io
import json
import os
import shutil
import sys
import zipfile

# >>> distro-meta (written by install/distros/meta.py from meta.json; do not edit by hand)
LIBDIR = '/usr/lib/logicpacks'
COMMANDS = ('lpc', 'logicpacks')
LPC_DIR = '/usr/lib/logicpacks/bin'
USR_BIN_LPC = False
PROFILE_SH = ('/etc/profile.d/logicpacks.sh', '# logicpacks: put LogicPacks\' lpc first on PATH. Another program is called lpc too (the CUPS printer tool,\n# /usr/bin/lpc or /usr/sbin/lpc), and it may come first. From the logicpacks package (install/distros/meta.json).\n# Root shells are left alone: lpc never needs root, and `sudo lpc` keeps running the printer tool.\nif [ "$(id -u 2>/dev/null)" != 0 ]; then\n    case ":${PATH}:" in\n        *":/usr/lib/logicpacks/bin:"*) ;;\n        *) PATH="/usr/lib/logicpacks/bin${PATH:+:$PATH}"; export PATH ;;\n    esac\nfi\n')
FISH_CONF = ('/usr/share/fish/vendor_conf.d/logicpacks.fish', "# logicpacks: put LogicPacks' lpc first on PATH (the CUPS printer tool is called lpc too). Root shells are left alone.\n# From the logicpacks package (install/distros/meta.json).\nif test (id -u) != 0; and not contains -- /usr/lib/logicpacks/bin $PATH\n    set -gx PATH /usr/lib/logicpacks/bin $PATH\nend\n")
# <<< distro-meta
BINDIR = "/usr/bin"
# COMMANDS: both must be console scripts in the wheel. lpc goes to LPC_DIR (and /usr/bin only when USR_BIN_LPC), because
# Fedora's cups-client owns /usr/bin/lpc (the printer tool); PROFILE_SH / FISH_CONF put LPC_DIR first on PATH.
BASH_DIR = "/usr/share/bash-completion/completions"
ZSH_DIR = "/usr/share/zsh/site-functions"
FISH_DIR = "/usr/share/fish/vendor_completions.d"
MAN1_DIR = "/usr/share/man/man1"

WRAPPER = '''#!/usr/bin/python3 -s
# {name}: installed by the logicpacks distro package. Code lives in {libdir}.
import os
import sys
sys.dont_write_bytecode = True  # the package ships its bytecode; never leave stray .pyc files behind
LIBDIR = "{libdir}"
sys.path.insert(0, LIBDIR)
# children started as `python3 -m lp ...` (util.lp_command, gpu workers, systemd units) must find the package too,
# and must not write unowned .pyc files under LIBDIR either (rpm -V clean, rpm -e leaves nothing)
_pp = os.environ.get("PYTHONPATH", "")
if LIBDIR not in _pp.split(os.pathsep):
    os.environ["PYTHONPATH"] = LIBDIR + (os.pathsep + _pp if _pp else "")
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
from {module} import {func}
if __name__ == "__main__":
    sys.exit({func}())
'''

# lp/selfupdate.py reads this marker so `logicpacks self-update` and the update notice name the package manager
MARKER = "logicpacks-distro.json"
MANAGER = "rpm"
UPGRADE = "sudo dnf upgrade logicpacks"


class Bad(Exception):
    pass


def _rooted(root, path):
    return os.path.join(root, path.lstrip("/"))


def wheel_meta(wheel):
    """(dist-info dir name, {script: 'module:func'}, wheel tags) from a wheel file."""
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        infos = sorted({n.split("/", 1)[0] for n in names if n.split("/", 1)[0].endswith(".dist-info")})
        if len(infos) != 1:
            raise Bad("wheel has %d .dist-info folders, want 1" % len(infos))
        info = infos[0]
        tags = []
        if info + "/WHEEL" in names:
            for line in z.read(info + "/WHEEL").decode("utf-8").splitlines():
                if line.startswith("Tag:"):
                    tags.append(line.split(":", 1)[1].strip())
        scripts = {}
        if info + "/entry_points.txt" in names:
            cp = configparser.ConfigParser(delimiters=("=",))
            cp.optionxform = str
            cp.read_file(io.StringIO(z.read(info + "/entry_points.txt").decode("utf-8")))
            if cp.has_section("console_scripts"):
                scripts = {k: v.strip() for k, v in cp.items("console_scripts")}
    return info, scripts, tags


def check_noarch(tags):
    bad = [t for t in tags if not t.endswith("-none-any")]
    if bad:
        raise Bad("wheel is platform specific (%s): a noarch package needs a py3-none-any wheel" % ", ".join(bad))


def unpack(wheel, dest):
    """Unzip the wheel into dest; fold <name>.data/purelib|platlib into dest (no scripts/headers/data dirs)."""
    with zipfile.ZipFile(wheel) as z:
        for member in z.infolist():
            name = member.filename
            if name.endswith("/"):
                continue
            parts = name.split("/")
            if ".." in parts or name.startswith("/"):
                raise Bad("unsafe path in wheel: %s" % name)
            if parts[0].endswith(".data"):
                if len(parts) > 2 and parts[1] in ("purelib", "platlib"):
                    parts = parts[2:]
                elif len(parts) > 2 and parts[1] == "scripts":
                    continue  # we write our own wrappers
                else:
                    raise Bad("wheel data dir not supported in this package: %s" % name)
            if parts[-1].endswith((".pyc", ".pyo")) or "__pycache__" in parts:
                continue
            out = os.path.join(dest, *parts)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with z.open(member) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)
            mode = (member.external_attr >> 16) & 0o777
            os.chmod(out, 0o755 if mode & 0o111 else 0o644)


def write_wrappers(scripts, root, libdir, bindir):
    missing = [c for c in COMMANDS if c not in scripts]
    if missing:
        raise Bad("wheel has no console script for: %s (pyproject [project.scripts])" % ", ".join(missing))
    out = []
    for name in COMMANDS:
        target = scripts[name].split("[", 1)[0].strip()
        if ":" not in target:
            raise Bad("entry point %s=%s is not module:func" % (name, target))
        module, func = (s.strip() for s in target.split(":", 1))
        if "." in func:
            raise Bad("entry point %s=%s: nested attributes are not supported" % (name, target))
        dirs = [bindir]
        if name == "lpc":
            # LPC_DIR relative to the libdir actually used (the spec passes the default; tests pass a temp one)
            lpcdir = os.path.join(libdir, os.path.relpath(LPC_DIR, LIBDIR))
            dirs = [lpcdir] + ([bindir] if USR_BIN_LPC else [])
        for d in dirs:
            path = _rooted(root, os.path.join(d, name))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(WRAPPER.format(name=name, libdir=libdir, module=module, func=func))
            os.chmod(path, 0o755)
            out.append(os.path.join(d, name))
    return out


def write_path_snippets(root):
    """/etc/profile.d/logicpacks.sh and fish's vendor_conf.d file: LPC_DIR first on PATH for non-root shells."""
    out = []
    for dest, text in (PROFILE_SH, FISH_CONF):
        path = _rooted(root, dest)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o644)
        out.append(dest)
    return out


def write_marker(root, libdir, manager, upgrade):
    path = os.path.join(_rooted(root, libdir), MARKER)
    with open(path, "w") as f:
        json.dump({"manager": manager, "upgrade": upgrade}, f)
        f.write("\n")
    os.chmod(path, 0o644)


def classify_extra(fname):
    """Where an extras file goes, or None. Names: lpc.bash / lpc.bash-completion / lpc (in bash/), _lpc, lpc.zsh, lpc.fish, lpc.1."""
    base = os.path.basename(fname)
    parent = os.path.basename(os.path.dirname(fname))
    for cmd in COMMANDS:
        if base in (cmd + ".bash", cmd + ".bash-completion", cmd + ".bash_completion") or (parent == "bash" and base == cmd):
            return os.path.join(BASH_DIR, cmd)
        if base in ("_" + cmd, cmd + ".zsh"):
            return os.path.join(ZSH_DIR, "_" + cmd)
        if base == cmd + ".fish":
            return os.path.join(FISH_DIR, cmd + ".fish")
        if base == cmd + ".1" or (base.startswith(cmd + "-") and base.endswith(".1")):
            return os.path.join(MAN1_DIR, base)
    return None


def install_extras(extras, root):
    out = []
    if not extras or not os.path.isdir(extras):
        return out
    for dirpath, dirnames, filenames in os.walk(extras):
        dirnames.sort()
        for fn in sorted(filenames):
            src = os.path.join(dirpath, fn)
            dest = classify_extra(src)
            if not dest or dest in out:
                continue
            path = _rooted(root, dest)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            shutil.copyfile(src, path)
            os.chmod(path, 0o644)
            out.append(dest)
    return out


def filelist_lines(libdir, wrappers, extras, snippets=()):
    # a wrapper inside libdir (lpc in LPC_DIR) is already owned by the libdir line
    lines = [libdir] + [w for w in wrappers if not w.startswith(libdir.rstrip("/") + "/")]
    for p in snippets:
        lines.append("%config(noreplace) " + p if p.startswith("/etc/") else p)
    for p in sorted(extras):
        lines.append(p + "*" if p.startswith(MAN1_DIR + "/") else p)  # rpm compresses man pages
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wheel", required=True)
    ap.add_argument("--root", required=True, help="build root (%%{buildroot}); '/' for a direct install")
    ap.add_argument("--libdir", default=LIBDIR)
    ap.add_argument("--bindir", default=BINDIR)
    ap.add_argument("--extras", default="", help="folder with completions / man pages (optional)")
    ap.add_argument("--filelist", default="", help="write an rpm %%files list here")
    ap.add_argument("--no-path-snippets", action="store_true",
                    help="skip /etc/profile.d/logicpacks.sh and the fish conf (a test or private install with --root /)")
    ap.add_argument("--manager", default=MANAGER, help="package manager named in the update hint (default rpm)")
    ap.add_argument("--upgrade", default=UPGRADE, help="update command the CLI tells users (default: %s)" % UPGRADE)
    a = ap.parse_args(argv)
    try:
        if not os.path.isfile(a.wheel):
            raise Bad("no wheel at %s" % a.wheel)
        info, scripts, tags = wheel_meta(a.wheel)
        check_noarch(tags)
        dest = _rooted(a.root, a.libdir)
        os.makedirs(dest, exist_ok=True)
        unpack(a.wheel, dest)
        write_marker(a.root, a.libdir, a.manager, a.upgrade)
        wrappers = write_wrappers(scripts, a.root, a.libdir, a.bindir)
        extras = install_extras(a.extras, a.root)
        snippets = [] if a.no_path_snippets else write_path_snippets(a.root)
    except Bad as e:
        sys.stderr.write("lp_rpm_install: %s\n" % e)
        return 2
    lines = filelist_lines(a.libdir, wrappers, extras, snippets)
    if a.filelist:
        with open(a.filelist, "w") as f:
            f.write("\n".join(lines) + "\n")
    print("installed %s: %s" % (info, ", ".join(lines)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
