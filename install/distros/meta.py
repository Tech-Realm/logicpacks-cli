#!/usr/bin/env python3
"""The one metadata source for lpc's distro packages: install/distros/meta.json (+ the version in lp/__init__.py).

    python3 install/distros/meta.py show [--json]     the merged metadata (version included)
    python3 install/distros/meta.py check [--json]    exit 1 when a packaging file differs from meta.json (CI, tests)
    python3 install/distros/meta.py write [--json]    rewrite the packaging files from meta.json

What it keeps in step: the deb builder, the rpm spec + its install helper, both AUR PKGBUILDs (+ their generated local
files and .SRCINFO, through aur/update_aur.py), the Alpine APKBUILD (+ its .post-install/.post-upgrade), the Nix package (which reads meta.json itself), the snap recipe, the
Chocolatey nuspec, the Scoop manifest, the winget templates, the smoke matrix and install/install.sh. It also inlines
the one lpc name-clash check (install/distros/clash-check.sh) into every Linux/macOS install path.

Release-driven fields stay with their own tools: the AUR and Scoop pkgver/url/sha256 (update_aur.py, Scoop checkver)
point at files already on PyPI, so they are not rewritten here.
Exit codes: 0 ok, 1 check found drift, 2 bad input (meta.json disagrees with pyproject, a file lost its markers).
Standard library only, Python 3.6+.
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
META_JSON = os.path.join(HERE, "meta.json")
CLASH_SH = os.path.join(HERE, "clash-check.sh")
BLOCK_BEGIN = "# >>> lpc-clash-check"
BLOCK_END = "# <<< lpc-clash-check"
PY_BEGIN = "# >>> distro-meta (written by install/distros/meta.py from meta.json; do not edit by hand)"
PY_END = "# <<< distro-meta"


class Bad(Exception):
    pass


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def lp_version(root=ROOT):
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', _read(os.path.join(root, "lp", "__init__.py")), re.M)
    if not m:
        raise Bad("no __version__ in lp/__init__.py")
    return m.group(1)


def load(root=ROOT):
    """meta.json + version, checked against pyproject.toml and lp/deps.py (those stay the source for the wheel)."""
    with open(os.path.join(root, "install", "distros", "meta.json"), "r", encoding="utf-8") as f:
        m = json.load(f)
    m["version"] = lp_version(root)
    pp = _read(os.path.join(root, "pyproject.toml"))
    problems = []
    name = re.search(r'^name\s*=\s*"([^"]+)"', pp, re.M)
    if not name or name.group(1) != m["package"]:
        problems.append("pyproject name %r != meta package %r" % (name and name.group(1), m["package"]))
    rp = re.search(r'^requires-python\s*=\s*">=\s*([0-9.]+)"', pp, re.M)
    if not rp or rp.group(1) != m["python_min"]:
        problems.append("pyproject requires-python %r != meta python_min %r" % (rp and rp.group(1), m["python_min"]))
    cr = re.search(r'"cryptography>=([0-9.]+)"', pp)
    if not cr or cr.group(1) != m["cryptography_min"]:
        problems.append("pyproject cryptography>= %r != meta cryptography_min %r" % (cr and cr.group(1), m["cryptography_min"]))
    lic = re.search(r'^license\s*=\s*"([^"]+)"', pp, re.M)
    if not lic or lic.group(1) != m["license"]:
        problems.append("pyproject license %r != meta license %r" % (lic and lic.group(1), m["license"]))
    for key, label in (("homepage", "Homepage"), ("source", "Source"), ("issues", "Issues"), ("license", "License"), ("docs", "Docs")):
        u = re.search(r'^"?%s"?\s*=\s*"([^"]+)"' % re.escape(label), pp, re.M)
        if not u or u.group(1) != m["urls"][key]:
            problems.append("pyproject [project.urls] %s %r != meta urls.%s %r" % (label, u and u.group(1), key, m["urls"][key]))
    scripts = re.search(r"\[project\.scripts\]\n(.*?)(?:\n\[|\Z)", pp, re.S)
    got = re.findall(r'^([\w-]+)\s*=', scripts.group(1), re.M) if scripts else []
    if sorted(got) != sorted(m["commands"]):
        problems.append("pyproject console scripts %r != meta commands %r" % (got, m["commands"]))
    deps = re.search(r"^MIN\s*=\s*\((\d+),", _read(os.path.join(root, "lp", "deps.py")), re.M)
    if not deps or deps.group(1) != m["cryptography_min"]:
        problems.append("lp/deps.py MIN %r != meta cryptography_min %r" % (deps and deps.group(1), m["cryptography_min"]))
    lx = m["linux"]
    if os.path.dirname(lx["lpc_dir"]) != lx["lib_dir"]:
        problems.append("linux.lpc_dir %r must be a folder directly inside linux.lib_dir %r" % (lx["lpc_dir"], lx["lib_dir"]))
    if len(m["summary"]) > 78:
        problems.append("summary is %d chars (snap and deb allow 78)" % len(m["summary"]))
    for key, rel in m["extras"].items():
        if not os.path.isfile(os.path.join(root, rel)):
            problems.append("extras.%s: %s does not exist" % (key, rel))
    if problems:
        raise Bad("; ".join(problems))
    return m


# ------------------------------------------------------------------ renderers (shared snippets)

def clash_block(root=ROOT):
    """The lpc_clash_check function, exactly as it stands between the markers in clash-check.sh."""
    text = _read(os.path.join(root, "install", "distros", "clash-check.sh"))
    i, j = text.find(BLOCK_BEGIN), text.find(BLOCK_END)
    if i < 0 or j < 0:
        raise Bad("clash-check.sh lost its %s / %s markers" % (BLOCK_BEGIN, BLOCK_END))
    return text[i:j + len(BLOCK_END)] + "\n"


def profile_sh(m):
    d = m["linux"]["lpc_dir"]
    return (
        "# logicpacks: put LogicPacks' lpc first on PATH. Another program is called lpc too (the CUPS printer tool,\n"
        "# /usr/bin/lpc or /usr/sbin/lpc), and it may come first. From the logicpacks package (install/distros/meta.json).\n"
        "# Root shells are left alone: lpc never needs root, and `sudo lpc` keeps running the printer tool.\n"
        "if [ \"$(id -u 2>/dev/null)\" != 0 ]; then\n"
        "    case \":${PATH}:\" in\n"
        "        *\":%s:\"*) ;;\n"
        "        *) PATH=\"%s${PATH:+:$PATH}\"; export PATH ;;\n"
        "    esac\n"
        "fi\n" % (d, d))


def fish_conf(m):
    d = m["linux"]["lpc_dir"]
    return (
        "# logicpacks: put LogicPacks' lpc first on PATH (the CUPS printer tool is called lpc too). Root shells are left alone.\n"
        "# From the logicpacks package (install/distros/meta.json).\n"
        "if test (id -u) != 0; and not contains -- %s $PATH\n"
        "    set -gx PATH %s $PATH\n"
        "end\n" % (d, d))


def post_note(m, distro):
    """POSIX sh run after a system package install: says plainly when `lpc` would run another program."""
    lx = m["linux"]
    d, prof = lx["lpc_dir"], lx["profile_sh"]
    return (
        "_lcc_rc=0\n"
        "lpc_clash_check \"%s\" || _lcc_rc=$?\n"
        "if [ \"$_lcc_rc\" = 1 ]; then\n"
        "    echo \"logicpacks: note: $LPC_CLASH_FIRST is another program called lpc (usually the CUPS printer tool; printing still uses it).\" >&2\n"
        "    echo \"logicpacks: new login shells run LogicPacks' lpc first: %s puts %s first on PATH (root shells are left alone).\" >&2\n"
        "    echo \"logicpacks: in a shell that is already open, run %s/lpc or: export PATH=%s:\\$PATH\" >&2\n"
        "elif [ \"$_lcc_rc\" = 2 ]; then\n"
        "    echo \"logicpacks: lpc is in %s. Open a new login shell (%s adds it to PATH) or run: export PATH=%s:\\$PATH\" >&2\n"
        "fi\n" % (m["clash"]["user_path"][distro], prof, d, d, d, d, prof, d))


def deb_description(m):
    body = "\n".join(" " + line for line in m["description"])
    d = m["linux"]["lpc_dir"]
    return (m["summary"] + "\n" + body + "\n .\n lpc is installed in %s too; /etc/profile.d/logicpacks.sh puts that folder first\n"
            " on PATH for login shells, because the CUPS printer tool is also called lpc." % d)


def choco_version(v):
    """PEP 440 -> NuGet SemVer: 1.0.48rc1 -> 1.0.48-rc1 (chocolateyinstall.ps1 maps it back)."""
    mm = re.match(r"^(\d+\.\d+\.\d+(?:\.\d+)?)(?:(a|b|rc)(\d+)|\.dev(\d+))?$", v)
    if not mm:
        raise Bad("version %r has no Chocolatey form (want X.Y.Z or X.Y.Z.W, X.Y.ZaN/bN/rcN or X.Y.Z.devN)" % v)
    base, pre, n, dev = mm.groups()
    if pre:
        return "%s-%s%s" % (base, pre, n)
    if dev:
        return "%s-dev%s" % (base, dev)
    return base


def py_block(values):
    lines = [PY_BEGIN]
    for k, v in values:
        lines.append("%s = %r" % (k, v))
    lines.append(PY_END)
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ editors

def _sub_block(text, begin, end, new, path):
    i = text.find(begin)
    j = text.find(end, i + 1 if i >= 0 else 0)
    if i < 0 or j < 0:
        raise Bad("%s: markers %r ... %r not found" % (path, begin, end))
    line_end = text.find("\n", j)
    line_end = len(text) if line_end < 0 else line_end + 1
    return text[:i] + new + text[line_end:]


def _sub_line(text, pattern, repl, path, count=1):
    """Replace the single line matching pattern (re.M); the pattern must match exactly `count` times."""
    rx = re.compile(pattern, re.M)
    found = len(rx.findall(text))
    if found != count:
        raise Bad("%s: %r matched %d lines, want %d" % (path, pattern, found, count))
    return rx.sub(lambda _m: repl, text)


def _xml(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _yaml_single(s):
    return "'" + s.replace("'", "''") + "'"


def _yaml_double(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def edit_nuspec(text, m, path):
    u = m["urls"]
    fields = {"id": m["ids"]["chocolatey"], "version": choco_version(m["version"]), "title": m["title"],
              "authors": m["publisher"], "owners": m["publisher"], "projectUrl": u["homepage"],
              "projectSourceUrl": u["source"], "bugTrackerUrl": u["issues"], "licenseUrl": u["license"],
              "docsUrl": u["docs"], "tags": " ".join(m["tags"]), "summary": m["summary"], "releaseNotes": u["changelog"]}
    for tag, val in fields.items():
        text = _sub_tag(text, tag, val, path)
    return text


def _sub_tag(text, tag, val, path):
    rx = re.compile(r"^(\s*)<%s>[^<]*</%s>$" % (tag, tag), re.M)
    if len(rx.findall(text)) != 1:
        raise Bad("%s: <%s> must appear once on its own line" % (path, tag))
    return rx.sub(lambda mm: "%s<%s>%s</%s>" % (mm.group(1), tag, _xml(val), tag), text)


def edit_snap(text, m, path):
    u = m["urls"]
    for key, val in (("name", m["ids"]["snap"]), ("title", m["title"]), ("summary", _yaml_single(m["summary"])),
                     ("version", _yaml_single(m["version"])), ("license", m["license"]), ("website", u["homepage"]),
                     ("source-code", u["source"]), ("issues", u["issues"]), ("contact", u["issues"])):
        text = _sub_line(text, r"^%s:.*$" % re.escape(key), "%s: %s" % (key, val), path)
    desc = "description: |\n" + "".join("  %s\n" % line for line in m["description"])
    rx = re.compile(r"^description: \|\n(?:  .*\n)+", re.M)
    if len(rx.findall(text)) != 1:
        raise Bad("%s: no `description: |` block" % path)
    return rx.sub(lambda _m: desc, text)


def edit_scoop(text, m, path):
    data = json.loads(text)
    data["description"] = m["summary"] + "."
    data["homepage"] = m["urls"]["homepage"]
    data["license"] = m["license"]
    return json.dumps(data, indent=4, ensure_ascii=False) + "\n"


def edit_winget(text, m, path):
    text = _sub_line(text, r"^PackageIdentifier:.*$", "PackageIdentifier: %s" % m["ids"]["winget"], path)
    if "ManifestType: defaultLocale" not in text:
        return text
    u = m["urls"]
    for key, val in (("Publisher", m["publisher"]), ("PublisherUrl", u["homepage"]), ("PublisherSupportUrl", u["issues"]),
                     ("PackageUrl", u["homepage"]), ("License", m["license"]), ("LicenseUrl", u["license"]),
                     ("ShortDescription", _yaml_double(m["summary"])),
                     ("Description", _yaml_double(" ".join(m["description"])))):
        text = _sub_line(text, r"^%s:.*$" % key, "%s: %s" % (key, val), path)
    tags = "Tags:\n" + "".join("  - %s\n" % t for t in m["tags"][:16])
    rx = re.compile(r"^Tags:\n(?:  - .*\n)+", re.M)
    if len(rx.findall(text)) != 1:
        raise Bad("%s: no Tags list" % path)
    return rx.sub(lambda _m: tags, text)


def _spec_pct(s):
    return s.replace("%", "%%")


def edit_spec(text, m, path):
    def field(name, val):
        return "%s%s" % ((name + ":").ljust(16), val)
    text = _sub_line(text, r"^Name:.*$", field("Name", m["ids"]["rpm"]), path)
    text = _sub_line(text, r"^Summary:.*$", field("Summary", m["summary"]), path)
    text = _sub_line(text, r"^License:.*$", field("License", m["license"]), path)
    text = _sub_line(text, r"^URL:.*$", field("URL", m["urls"]["homepage"]), path)
    text = _sub_line(text, r"^BuildRequires:\s*python3 >=.*$", field("BuildRequires", "python3 >= " + m["python_min"]), path)
    text = _sub_line(text, r"^Requires:\s*python3 >=.*$", field("Requires", "python3 >= " + m["python_min"]), path)
    text = _sub_line(text, r"^Requires:\s*python3-cryptography >=.*$",
                     field("Requires", "python3-cryptography >= " + m["cryptography_min"]), path)
    rx = re.compile(r"^%description\n(?:.+\n)+", re.M)
    if len(rx.findall(text)) != 1:
        raise Bad("%s: no %%description block" % path)
    text = rx.sub(lambda _m: "%description\n" + "".join(_spec_pct(line) + "\n" for line in m["description"]), text)
    post = _spec_pct(clash_block() + post_note(m, "rpm")) + "exit 0\n"
    text = _sub_block(text, "# >>> rpm-post", "# <<< rpm-post",
                      "# >>> rpm-post (written by install/distros/meta.py: the lpc name-clash note)\n" + post + "# <<< rpm-post\n", path)
    text = re.sub(r"^(\* \w{3} \w{3} \d{2} \d{4} ).*?( - @VERSION@-@RELEASE@)$",
                  lambda mm: mm.group(1) + m["maintainer"] + mm.group(2), text, flags=re.M)
    return text


def edit_pkgbuild(text, m, path):
    text = _sub_line(text, r"^# Maintainer:.*$", "# Maintainer: " + m["maintainer"], path)
    text = _sub_line(text, r"^pkgdesc=.*$", 'pkgdesc="%s"' % m["summary"].replace('"', '\\"'), path)
    text = _sub_line(text, r"^url=.*$", 'url="%s"' % m["urls"]["homepage"], path)
    text = _sub_line(text, r"^license=.*$", "license=('%s')" % m["license"], path)
    text = _sub_line(text, r"^_lpcdir=.*$", '_lpcdir="%s"' % m["linux"]["lpc_dir"], path)
    return text


def aur_install(m):
    body = clash_block() + post_note(m, "aur")
    return ("# logicpacks.install: pacman runs post_install/post_upgrade after the package is on disk.\n"
            "# Written by install/distros/meta.py from meta.json + clash-check.sh; do not edit by hand.\n"
            + "post_install() {\n" + "".join(("    " + line if line else "") + "\n" for line in body.splitlines()) + "}\n"
            + "\npost_upgrade() {\n    post_install\n}\n")


def edit_apkbuild(text, m, path):
    lx = m["linux"]
    text = _sub_line(text, r"^# Maintainer:.*$", "# Maintainer: " + m["maintainer"], path)
    text = _sub_line(text, r"^pkgname=.*$", "pkgname=%s" % m["ids"]["apk"], path)
    text = _sub_line(text, r"^pkgdesc=.*$", 'pkgdesc="%s"' % m["summary"].replace('"', '\\"'), path)
    text = _sub_line(text, r"^url=.*$", 'url="%s"' % m["urls"]["homepage"], path)
    text = _sub_line(text, r"^license=.*$", 'license="%s"' % m["license"], path)
    text = _sub_line(text, r"^depends=.*$", 'depends="python3>=%s py3-cryptography>=%s"' % (m["python_min"], m["cryptography_min"]), path)
    text = _sub_line(text, r"^_libdir=.*$", '_libdir="%s"' % lx["lib_dir"], path)
    text = _sub_line(text, r"^_lpcdir=.*$", '_lpcdir="%s"' % lx["lpc_dir"], path)
    text = _sub_line(text, r"^_usrbinlpc=.*$", "_usrbinlpc=%d" % (1 if lx["usr_bin_lpc"]["apk"] else 0), path)
    return text


def apk_post_install(m):
    """logicpacks.post-install: apk runs it (busybox sh) after the files are on disk; same note as deb/rpm/AUR."""
    return ("#!/bin/sh\n"
            "# logicpacks.post-install: apk runs this after the package is on disk (busybox ash).\n"
            "# Written by install/distros/meta.py from meta.json + clash-check.sh; do not edit by hand.\n"
            + clash_block() + post_note(m, "apk") + "exit 0\n")


def apk_post_upgrade(m):
    return ("#!/bin/sh\n"
            "# logicpacks.post-upgrade: the same lpc name-clash note as post-install.\n"
            "# Written by install/distros/meta.py; do not edit by hand.\n"
            + clash_block() + post_note(m, "apk") + "exit 0\n")


def edit_python_block(values):
    def ed(text, m, path):
        return _sub_block(text, PY_BEGIN.split(" (")[0], PY_END, py_block(values(m)), path)
    return ed


def deb_values(m):
    lx = m["linux"]
    return [("PACKAGE", m["ids"]["deb"]),
            ("DEFAULT_MAINTAINER", m["maintainer"]),
            ("HOMEPAGE", m["urls"]["homepage"]),
            ("PYTHON_DEPENDS", "python3 (>= %s)" % m["python_min"]),
            ("SYSTEM_DEPS", {"cryptography": ("python3-cryptography", m["cryptography_min"])}),
            ("DESCRIPTION", deb_description(m)),
            ("EXTRAS", dict(m["extras"])),
            ("LPC_DIR", lx["lpc_dir"]),
            ("USR_BIN_LPC", lx["usr_bin_lpc"]["deb"]),
            ("PROFILE_SH", (lx["profile_sh"], profile_sh(m))),
            ("FISH_CONF", (lx["fish_conf"], fish_conf(m))),
            ("POSTINST_CLASH", clash_block() + post_note(m, "deb"))]


def rpm_values(m):
    lx = m["linux"]
    return [("LIBDIR", lx["lib_dir"]),
            ("COMMANDS", tuple(m["commands"])),
            ("LPC_DIR", lx["lpc_dir"]),
            ("USR_BIN_LPC", lx["usr_bin_lpc"]["rpm"]),
            ("PROFILE_SH", (lx["profile_sh"], profile_sh(m))),
            ("FISH_CONF", (lx["fish_conf"], fish_conf(m)))]


def aur_values(m):
    e = m["extras"]
    return [("PYNAME", m["package"]),
            ("PACKAGES", {"sdist": m["ids"]["aur"][0], "wheel": m["ids"]["aur"][1]}),
            ("GENERATED", {"lpc.1": e["man"], "lpc.bash": e["bash"], "_lpc": e["zsh"], "lpc.fish": e["fish"]})]


def edit_install_sh(text, m, path):
    return _sub_block(text, BLOCK_BEGIN, BLOCK_END, clash_block(), path)


def edit_smoke(text, m, path):
    return _sub_line(text, r"^CLASH_CHECK=.*$", 'CLASH_CHECK="$HERE/../%s"' % os.path.basename(m["clash"]["check"]), path)


def edit_build_rpm(text, m, path):
    dirs = sorted({os.path.dirname(m["extras"][k]) for k in ("man", "bash", "zsh", "fish")})
    return _sub_line(text, r"^EXTRA_DIRS_IN_TREE=.*$", 'EXTRA_DIRS_IN_TREE="%s"' % " ".join(dirs), path)


def _check_nix(text, m, path):
    need = ["builtins.fromJSON (builtins.readFile ../meta.json)"]
    miss = [n for n in need if n not in text]
    if miss:
        raise Bad("%s: must read meta.json (%s)" % (path, miss[0]))
    return text


def targets(m):
    """[(repo-relative path, editor(text, meta, path) -> text)]"""
    d = "install/distros/"
    t = [(d + "chocolatey/lpc.nuspec", edit_nuspec),
         ("snap/snapcraft.yaml", edit_snap),
         (d + "windows/scoop/lpc.json", edit_scoop)]
    for name in ("TechRealm.LogicPacks.installer.yaml", "TechRealm.LogicPacks.locale.en-US.yaml", "TechRealm.LogicPacks.yaml"):
        t.append((d + "windows/winget/templates/" + name, edit_winget))
    t += [(d + "rpm/logicpacks.spec", edit_spec),
          (d + "rpm/lp_rpm_install.py", edit_python_block(rpm_values)),
          (d + "rpm/build_rpm.sh", edit_build_rpm),
          (d + "deb/build_deb.py", edit_python_block(deb_values)),
          (d + "aur/update_aur.py", edit_python_block(aur_values)),
          (d + "nix/package.nix", _check_nix),
          (d + "smoke/run_smoke.sh", edit_smoke),
          ("install/install.sh", edit_install_sh)]
    for pkg in m["ids"]["aur"]:
        t.append((d + "aur/%s/PKGBUILD" % pkg, edit_pkgbuild))
    t.append((d + "alpine/APKBUILD", edit_apkbuild))
    return t


def generated_files(m):
    """Files meta.py writes whole: [(repo-relative path, text)]"""
    out = []
    for pkg in m["ids"]["aur"]:
        base = "install/distros/aur/%s/" % pkg
        out += [(base + "logicpacks.install", aur_install(m)),
                (base + "logicpacks.sh", profile_sh(m)),
                (base + "logicpacks.fish", fish_conf(m))]
    out += [("install/distros/alpine/%s.post-install" % m["ids"]["apk"], apk_post_install(m)),
            ("install/distros/alpine/%s.post-upgrade" % m["ids"]["apk"], apk_post_upgrade(m))]
    return out


def run(mode, root=ROOT):
    """Compute every file's new text; check: report what differs; write: also write it. The AUR folders are rebuilt in
    a temp copy first (PKGBUILD edits + generated files, then update_aur.py's sums + .SRCINFO), so check sees the same
    result write would make."""
    import shutil
    import tempfile
    m = load(root)
    new = {}
    for rel, editor in targets(m):
        new[rel] = editor(_read(os.path.join(root, rel)), m, rel)
    for rel, text in generated_files(m):
        new[rel] = text
    aur_rel = "install/distros/aur"
    tmp = tempfile.mkdtemp(prefix="lp-meta-aur-")
    try:
        mirror = os.path.join(tmp, "aur")
        shutil.copytree(os.path.join(root, aur_rel), mirror, ignore=shutil.ignore_patterns("__pycache__"))
        for rel, text in new.items():
            if rel.startswith(aur_rel + "/") and rel.count("/") == 4:
                with open(os.path.join(mirror, rel[len(aur_rel) + 1:]), "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
        sys.path.insert(0, os.path.join(root, aur_rel))
        try:
            import update_aur
            update_aur.run([], aur_dir=mirror, srcinfo_only=True, check=False, repo_root=root)
        finally:
            sys.path.pop(0)
        for pkg in m["ids"]["aur"]:
            for fn in sorted(os.listdir(os.path.join(mirror, pkg))):
                with open(os.path.join(mirror, pkg, fn), "r", encoding="utf-8") as f:
                    new["%s/%s/%s" % (aur_rel, pkg, fn)] = f.read()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    changed = []
    for rel, text in new.items():
        p = os.path.join(root, rel)
        old = _read(p) if os.path.isfile(p) else None
        if text != old:
            changed.append(rel)
            if mode == "write":
                with open(p, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
    return {"ok": mode == "write" or not changed, "version": m["version"], "changed": changed}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=("show", "check", "write"))
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    a = ap.parse_args(argv)
    try:
        if a.mode == "show":
            m = load()
            print(json.dumps(m, indent=2) if a.json else "\n".join("%s: %s" % (k, v) for k, v in m.items() if not k.startswith("#")))
            return 0
        r = run(a.mode)
    except (Bad, OSError, ValueError, KeyError) as e:
        if a.json:
            print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}))
        else:
            print("meta: %s" % e, file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(r))
    else:
        verb = "changed" if a.mode == "write" else "out of step with meta.json"
        print("%s: %s" % (verb, ", ".join(r["changed"]) if r["changed"] else "nothing"))
        if not r["ok"]:
            print("run: python3 install/distros/meta.py write", file=sys.stderr)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
