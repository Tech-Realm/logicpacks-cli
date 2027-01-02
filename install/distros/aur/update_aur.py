#!/usr/bin/env python3
"""Fill the AUR packages' pkgver + sha256sums from release files and rewrite their .SRCINFO. No network.

    python3 install/distros/aur/update_aur.py dist/logicpacks-1.0.47.tar.gz dist/logicpacks-1.0.47-py3-none-any.whl
    python3 install/distros/aur/update_aur.py --srcinfo            # only rewrite .SRCINFO (and the local-file sums)
    python3 install/distros/aur/update_aur.py --check [files...]   # exit 1 when a file would change (CI)

The sdist feeds logicpacks/ (built from source), the wheel feeds logicpacks-bin/. The version comes from the file name
and must match the metadata inside the file (PKG-INFO / METADATA). pkgrel goes back to 1 when pkgver changes, and goes
up by one when only a local file (man page / completion) changed under the same pkgver, so the AUR ships the fix.
An older version than the PKGBUILD's is refused unless --allow-downgrade is given.
Every run first copies the generated man page and completions (docs/lpc/man/lpc.1, install/distros/completions/
{lpc.bash,_lpc,lpc.fish}, made by the manpage-completions work) into both package folders when they exist in the repo,
so the hand-written fallbacks retire on their own.
--json prints one JSON object (agent-friendly). Exit codes: 0 ok, 1 --check found changes, 2 bad input.
The .SRCINFO writer follows makepkg --printsrcinfo for the fields these PKGBUILDs use (proved with makepkg in an
archlinux container); it is not a general bash interpreter."""
import argparse
import hashlib
import json
import os
import re
import sys
import tarfile
import zipfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
# PYNAME, PACKAGES (kind -> package folder) and GENERATED (package-folder file name -> generated file in the repo, copied
# in when it exists) come from install/distros/meta.json
# >>> distro-meta (written by install/distros/meta.py from meta.json; do not edit by hand)
PYNAME = 'logicpacks'
PACKAGES = {'sdist': 'logicpacks', 'wheel': 'logicpacks-bin'}
GENERATED = {'lpc.1': 'docs/lpc/man/lpc.1', 'lpc.bash': 'install/distros/completions/lpc.bash', '_lpc': 'install/distros/completions/_lpc', 'lpc.fish': 'install/distros/completions/lpc.fish'}
# <<< distro-meta
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))

# makepkg's srcinfo order (scripts/libmakepkg/srcinfo.sh): single-valued fields, then multi-valued ones
SINGLE = ("pkgdesc", "pkgver", "pkgrel", "epoch", "url", "install", "changelog")
MULTI = ("arch", "groups", "license", "checkdepends", "makedepends", "depends", "optdepends", "provides", "conflicts",
         "replaces", "noextract", "options", "backup", "source", "validpgpkeys",
         "cksums", "md5sums", "sha1sums", "sha224sums", "sha256sums", "sha384sums", "sha512sums", "b2sums")


class BadInput(Exception):
    pass


# ---------- a small PKGBUILD reader (assignments + arrays + $var / ${var} / ${var::n} expansion) ----------

def _expand(s, env):
    def sub(m):
        name, cut = m.group(1) or m.group(3), m.group(2)
        v = env.get(name, "")
        if isinstance(v, list):
            v = " ".join(v)
        if cut is not None:
            off, _, ln = cut.partition(":")
            v = v[int(off or 0):][:int(ln)] if ln else v[int(off or 0):]
        return v
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([0-9]*(?::[0-9]+)?))?\}|\$([A-Za-z_][A-Za-z0-9_]*)", sub, s)


def _words(text, env):
    """Split shell words: '...' literal, "..." expanded, bare expanded. Stops at an unquoted ')' or '#' comment."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        w = ""
        while i < n and not text[i].isspace():
            c = text[i]
            if c == "'":
                j = text.index("'", i + 1)
                w += text[i + 1:j]
                i = j + 1
            elif c == '"':
                j = i + 1
                while text[j] != '"':
                    j += 2 if text[j] == "\\" else 1
                w += _expand(text[i + 1:j].replace('\\"', '"'), env)
                i = j + 1
            else:
                j = i
                while j < n and not text[j].isspace() and text[j] not in "'\"":
                    j += 1
                w += _expand(text[i:j], env)
                i = j
        out.append(w)
    return out


def parse_pkgbuild(text):
    """Variables of a PKGBUILD in order: {name: str | [str]}. Function bodies are skipped."""
    env, lines, i = {}, text.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        i += 1
        if not s or s.startswith("#"):
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*\(\)\s*\{?", s):      # a function: skip to the closing } at column 0
            while i < len(lines) and lines[i - 1].rstrip() != "}":
                i += 1
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", s)
        if not m:
            raise BadInput("PKGBUILD line not understood: %r" % line)
        name, rest = m.group(1), m.group(2)
        if rest.startswith("("):
            body = rest[1:]
            while not _array_closed(body):
                if i >= len(lines):
                    raise BadInput("unclosed array: %s" % name)
                body += "\n" + lines[i]
                i += 1
            env[name] = _words(body[:body.rstrip().rfind(")")], env)
        else:
            w = _words(rest, env)
            env[name] = w[0] if w else ""
    return env


def _array_closed(body):
    q = None
    for ch in body:
        if q:
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
        elif ch == ")":
            return True
    return False


def srcinfo(env):
    """The .SRCINFO text makepkg --printsrcinfo writes for a single-package PKGBUILD."""
    out = ["pkgbase = %s" % env["pkgname"]]
    for k in SINGLE:
        if env.get(k):
            out.append("\t%s = %s" % (k, env[k]))
    for k in MULTI:
        for v in env.get(k) or []:
            out.append("\t%s = %s" % (k, v))
    out += ["", "pkgname = %s" % env["pkgname"], ""]
    return "\n".join(out)


# ---------- release files ----------

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _meta_field(text, field):
    m = re.search(r"^%s:\s*(.+?)\s*$" % field, text, re.M)
    return m.group(1) if m else None


def inspect(path):
    """(kind, version) of a logicpacks sdist or wheel, checked against the metadata inside the file."""
    base = os.path.basename(path)
    m = re.match(r"^logicpacks-([0-9][0-9A-Za-z.+!]*)\.tar\.gz$", base)
    if m:
        kind, version = "sdist", m.group(1)
        try:
            with tarfile.open(path, "r:gz") as t:
                f = t.extractfile("%s-%s/PKG-INFO" % (PYNAME, version))
                meta = f.read().decode("utf-8", "replace") if f else ""
        except (tarfile.TarError, KeyError, OSError, EOFError, zlib.error) as e:   # truncated gz -> EOFError
            raise BadInput("%s: not a readable sdist (%s)" % (base, e))
    else:
        m = re.match(r"^logicpacks-([0-9][0-9A-Za-z.+!]*)-py3-none-any\.whl$", base)
        if not m:
            raise BadInput("%s: expected logicpacks-<ver>.tar.gz or logicpacks-<ver>-py3-none-any.whl" % base)
        kind, version = "wheel", m.group(1)
        try:
            with zipfile.ZipFile(path) as z:
                meta = z.read("%s-%s.dist-info/METADATA" % (PYNAME, version)).decode("utf-8", "replace")
        except (zipfile.BadZipFile, KeyError, OSError, EOFError, zlib.error, NotImplementedError) as e:
            raise BadInput("%s: not a readable wheel (%s)" % (base, e))
    if (_meta_field(meta, "Name") or "").lower() != PYNAME or _meta_field(meta, "Version") != version:
        raise BadInput("%s: metadata says %s %s" % (base, _meta_field(meta, "Name"), _meta_field(meta, "Version")))
    if not re.match(r"^[0-9][0-9A-Za-z.+]*$", version) or "-" in version:
        raise BadInput("%s: version %r is not a valid pkgver" % (base, version))
    return kind, version


def vercmp(a, b):
    """pacman's vercmp for pkgver strings (rpmvercmp): -1, 0 or 1. 1.0.47rc1 < 1.0.47 < 1.0.47.1."""
    if a == b:
        return 0
    one, two = a, b
    while one and two:
        one, two = re.sub(r"^[^0-9A-Za-z]+", "", one), re.sub(r"^[^0-9A-Za-z]+", "", two)
        if not one or not two:
            break
        isnum = one[0].isdigit()
        pat = r"^[0-9]+" if isnum else r"^[A-Za-z]+"
        s1, s2 = re.match(pat, one), re.match(pat, two)
        if not s2:                       # numeric segment beats alpha
            return 1 if isnum else -1
        x, y = s1.group(0), s2.group(0)
        one, two = one[len(x):], two[len(y):]
        if isnum:
            x, y = int(x), int(y)
        if x != y:
            return 1 if x > y else -1
    if not one and not two:
        return 0
    # whichever still has characters left wins, unless what is left starts with a letter (1.0rc1 < 1.0)
    if (not one and not two[:1].isalpha()) or one[:1].isalpha():
        return -1
    return 1


# ---------- rewrite ----------

def _set_scalar(text, name, value):
    new, n = re.subn(r"^%s=.*$" % name, "%s=%s" % (name, value), text, count=1, flags=re.M)
    if n != 1:
        raise BadInput("PKGBUILD has no %s=" % name)
    return new


def _set_sums(text, sums):
    pad = " " * len("sha256sums=(")
    body = ("\n" + pad).join("'%s'" % s for s in sums)
    new, n = re.subn(r"^sha256sums=\([^)]*\)", "sha256sums=(%s)" % body, text, count=1, flags=re.M)
    if n != 1:
        raise BadInput("PKGBUILD has no sha256sums=(...)")
    return new


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def update_package(pkgdir, release=None, local_override=None, allow_downgrade=False):
    """New (PKGBUILD, .SRCINFO) text for one package folder. release = (path, version) of its sdist/wheel, or None.
    local_override = {local source name: bytes} for files about to be replaced (so --check sums the new content)."""
    local_override = local_override or {}
    pb_path = os.path.join(pkgdir, "PKGBUILD")
    with open(pb_path) as f:
        text = f.read()
    env = parse_pkgbuild(text)
    old_sums = dict(zip(env["source"], env["sha256sums"]))
    new_version = False
    if release:
        path, version = release
        if env["pkgver"] != version:
            if vercmp(version, env["pkgver"]) < 0 and not allow_downgrade:
                raise BadInput("%s: %s is older than pkgver %s (pass --allow-downgrade if that is meant)"
                               % (os.path.basename(path), version, env["pkgver"]))
            text = _set_scalar(text, "pkgver", version)
            text = _set_scalar(text, "pkgrel", "1")
            new_version = True
        env = parse_pkgbuild(text)
    sums = list(env["sha256sums"])
    if len(sums) != len(env["source"]):
        raise BadInput("%s: %d sources but %d sha256sums" % (pb_path, len(env["source"]), len(sums)))
    for i, src in enumerate(env["source"]):
        if "://" in src:
            if release:
                want = os.path.basename(src.split("::")[0])
                if want != os.path.basename(release[0]):
                    raise BadInput("%s wants %s, got %s" % (env["pkgname"], want, os.path.basename(release[0])))
                sums[i] = sha256(release[0])
        else:
            local = os.path.join(pkgdir, src)
            if src in local_override:
                sums[i] = _sha256_bytes(local_override[src])
            elif not os.path.isfile(local):
                raise BadInput("%s: local source %s is missing" % (env["pkgname"], src))
            else:
                sums[i] = sha256(local)
    local_changed = any("://" not in src and old_sums.get(src) != s for src, s in zip(env["source"], sums))
    if local_changed and not new_version:
        # same pkgver, new man page / completion: the AUR only ships it under a new pkgrel
        if not re.match(r"^[0-9]+$", env["pkgrel"]):
            raise BadInput("%s: pkgrel %r is not a whole number, bump it by hand" % (env["pkgname"], env["pkgrel"]))
        text = _set_scalar(text, "pkgrel", str(int(env["pkgrel"]) + 1))
    text = _set_sums(text, sums)
    return text, srcinfo(parse_pkgbuild(text))


def generated_extras(repo_root):
    """{package-folder file name: bytes} for the generated man page / completions present in the repo."""
    out = {}
    if not repo_root:
        return out
    for name, rel in GENERATED.items():
        p = os.path.join(repo_root, rel)
        if os.path.isfile(p):
            with open(p, "rb") as f:
                out[name] = f.read()
    return out


def run(files, aur_dir=HERE, srcinfo_only=False, check=False, repo_root=REPO_ROOT, allow_downgrade=False):
    """Apply (or with check=True only compare). Returns a report dict."""
    releases = {}
    for p in files:
        if not os.path.isfile(p):
            raise BadInput("%s: no such file" % p)
        kind, version = inspect(p)
        if kind in releases:
            raise BadInput("two %s files given" % kind)
        releases[kind] = (p, version)
    if not files and not srcinfo_only:
        raise BadInput("give the sdist and/or wheel, or --srcinfo")
    gen = generated_extras(repo_root)
    report = {"ok": True, "changed": [], "packages": {}, "generated_extras": sorted(gen)}
    for kind, pkg in PACKAGES.items():
        if files and kind not in releases:
            continue
        pkgdir = os.path.join(aur_dir, pkg)
        override = {}
        for name, data in sorted(gen.items()):
            path = os.path.join(pkgdir, name)
            old = None
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    old = f.read()
            if old != data:
                override[name] = data
        pb, si = update_package(pkgdir, releases.get(kind), override, allow_downgrade)
        env = parse_pkgbuild(pb)
        report["packages"][pkg] = {"pkgver": env["pkgver"], "pkgrel": env["pkgrel"], "sha256": env["sha256sums"][0]}
        writes = [(name, data) for name, data in sorted(override.items())]
        writes += [(name, new.encode()) for name, new in (("PKGBUILD", pb), (".SRCINFO", si))]
        for name, new in writes:
            path = os.path.join(pkgdir, name)
            old = None
            if os.path.exists(path):
                with open(path, "rb") as f:
                    old = f.read()
            if old != new:
                report["changed"].append(pkg + "/" + name)     # POSIX relative path on every OS
                if not check:
                    with open(path, "wb") as f:
                        f.write(new)
    if check and report["changed"]:
        report["ok"] = False
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="*", help="logicpacks-<ver>.tar.gz and/or logicpacks-<ver>-py3-none-any.whl")
    ap.add_argument("--aur-dir", default=HERE, help="folder holding logicpacks/ and logicpacks-bin/ (default: this one)")
    ap.add_argument("--srcinfo", action="store_true", help="no release files: refresh local sums + .SRCINFO only")
    ap.add_argument("--check", action="store_true", help="change nothing; exit 1 when a file would change")
    ap.add_argument("--allow-downgrade", action="store_true", help="accept a release older than the current pkgver")
    ap.add_argument("--repo-root", default=REPO_ROOT,
                    help="repo holding the generated man page / completions (default: this checkout)")
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    a = ap.parse_args(argv)
    try:
        r = run(a.files, a.aur_dir, srcinfo_only=a.srcinfo, check=a.check, repo_root=a.repo_root,
                allow_downgrade=a.allow_downgrade)
    except BadInput as e:
        if a.json:
            print(json.dumps({"ok": False, "error": str(e)}, sort_keys=True))
        else:
            print("update_aur: %s" % e, file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(r, sort_keys=True))
    else:
        for pkg, v in sorted(r["packages"].items()):
            print("%s %s-%s sha256 %s" % (pkg, v["pkgver"], v["pkgrel"], v["sha256"]))
        verb = "would change" if a.check else "changed"
        print("%s: %s" % (verb, ", ".join(r["changed"]) if r["changed"] else "nothing"))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
