#!/usr/bin/env python3
"""Fill the winget 1.10 manifest templates for lpc (stdlib only), and check winget/Scoop manifests.

  fill_manifests.py --version 1.0.47 --url https://.../lpc-1.0.47-windows-x64.zip --sha256 <hex>
  fill_manifests.py --version 1.0.47 --url https://... --file ./lpc-1.0.47-windows-x64.zip   (sha256 computed)
  fill_manifests.py --check <dir with the three yaml files>           (validate a filled set)
  fill_manifests.py --scoop 1.1.0 [--scoop-sha256 <wheel sha256>]    (bump scoop/lpc.json the way Scoop's autoupdate
                                                                     would: url + hash from its autoupdate block, sha
                                                                     from PyPI; refuses a wheel without lpc)
  fill_manifests.py --scoop latest [--dry-run]                       (version from the manifest's checkver)
  fill_manifests.py ... --pypi-base http://127.0.0.1:<port>          (test index / mirror instead of pypi.org)
  fill_manifests.py --scoop-status                                   (does the pinned Scoop wheel ship lpc? exit 2 if not)

Output goes to <out>/manifests/t/TechRealm/LogicPacks/<version>/ (the winget-pkgs layout), default out: ./out next to
this script. --json prints one JSON object (ok, error, errors[] always present). Exit codes: 0 ok, 1 runtime error (I/O, network), 2 bad input or invalid manifest.
The YAML here is a small subset (block mappings/lists, quoted or plain scalars, full-line comments), parsed without PyYAML.
"""
import argparse
import configparser
import datetime
import io
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATES = os.path.join(HERE, "templates")
SCOOP_MANIFEST = os.path.join(os.path.dirname(HERE), "scoop", "lpc.json")
IDENTIFIER = "TechRealm.LogicPacks"
MANIFEST_VERSION = "1.10.0"
FILES = {
    "version": IDENTIFIER + ".yaml",
    "installer": IDENTIFIER + ".installer.yaml",
    "defaultLocale": IDENTIFIER + ".locale.en-US.yaml",
}
SCHEMA_URL = "https://aka.ms/winget-manifest.{}.1.10.0.schema.json"
PLACEHOLDER = re.compile(r"\{\{[A-Z0-9_]+\}\}")


class ManifestError(ValueError):
    pass


# ---------------------------------------------------------------- tiny YAML subset

def _scalar(text, where):
    t = text.strip()
    if not t:
        return ""
    if t[0] == '"':
        m = re.match(r'"((?:[^"\\]|\\.)*)"\s*(#.*)?$', t)
        if not m:
            raise ManifestError("%s: bad double-quoted scalar" % where)
        return re.sub(r'\\(.)', lambda x: {"n": "\n", "t": "\t"}.get(x.group(1), x.group(1)), m.group(1))
    if t[0] == "'":
        m = re.match(r"'((?:[^']|'')*)'\s*(#.*)?$", t)
        if not m:
            raise ManifestError("%s: bad single-quoted scalar" % where)
        return m.group(1).replace("''", "'")
    if t[0] in "[{&*!|>%@`":
        raise ManifestError("%s: YAML feature outside the supported subset: %r" % (where, t[:20]))
    t = re.split(r"\s#", t, maxsplit=1)[0].rstrip()
    if ": " in t or t.endswith(":"):
        raise ManifestError("%s: plain scalar contains ': ' (quote it)" % where)
    return t


def parse_yaml_subset(text, name="yaml", scalar=None):
    """Parse block mappings / block lists / scalars. Raises ManifestError on anything outside the subset.

    scalar(text, where) turns one scalar into a value (default _scalar: every scalar is a string); validate_offline.py
    passes one that types plain scalars the YAML 1.2 core way (true -> bool, 1.10 -> float) for schema checks."""
    _scalar_fn = scalar or _scalar
    lines = []
    for n, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ManifestError("%s:%d: tab indentation" % (name, n))
        s = raw.strip()
        if not s or s.startswith("#") or s in ("---", "..."):
            continue
        lines.append((len(raw) - len(raw.lstrip(" ")), raw.strip(), n))

    def block(i, indent):
        if lines[i][1].startswith("- ") or lines[i][1] == "-":
            return seq(i, indent)
        return mapping(i, indent)

    def mapping(i, indent):
        out = {}
        while i < len(lines):
            ind, s, n = lines[i]
            if ind < indent:
                break
            where = "%s:%d" % (name, n)
            if ind > indent:
                raise ManifestError("%s: unexpected indentation" % where)
            if s.startswith("- "):
                break
            m = re.match(r'^([A-Za-z0-9_.\-]+):(?:\s+(.*))?$', s)
            if not m:
                raise ManifestError("%s: expected 'key: value'" % where)
            key, rest = m.group(1), m.group(2) or ""
            if key in out:
                raise ManifestError("%s: duplicate key %s" % (where, key))
            i += 1
            if rest.strip() and not rest.strip().startswith("#"):
                out[key] = _scalar_fn(rest, where)
            elif i < len(lines) and (lines[i][0] > indent or (lines[i][0] == indent and lines[i][1].startswith("- "))):
                out[key], i = block(i, lines[i][0])
            else:
                out[key] = None
        return out, i

    def seq(i, indent):
        out = []
        while i < len(lines):
            ind, s, n = lines[i]
            if ind != indent or not (s.startswith("- ") or s == "-"):
                if ind > indent:
                    raise ManifestError("%s:%d: unexpected indentation" % (name, n))
                break
            body = s[2:].strip()
            where = "%s:%d" % (name, n)
            if re.match(r'^[A-Za-z0-9_.\-]+:(\s|$)', body):
                lines[i] = (indent + 2, body, n)  # the item is a mapping starting at the dash's content
                item, i = mapping(i, indent + 2)
                out.append(item)
            else:
                out.append(_scalar_fn(body, where))
                i += 1
        return out, i

    if not lines:
        return {}
    value, i = block(0, lines[0][0])
    if i != len(lines):
        raise ManifestError("%s:%d: trailing content" % (name, lines[i][2]))
    return value


# ---------------------------------------------------------------- winget 1.10 checks (the schema rules we rely on)

RE_ID = re.compile(r'^[^\.\s\\/:\*\?"<>\|\x01-\x1f]{1,32}(\.[^\.\s\\/:\*\?"<>\|\x01-\x1f]{1,32}){1,7}$')
RE_VERSION = re.compile(r'^[^\\/:\*\?"<>\|\x01-\x1f]+$')
RE_LOCALE = re.compile(r'^([a-zA-Z]{2,3}|[iI]-[a-zA-Z]+|[xX]-[a-zA-Z]{1,8})(-[a-zA-Z]{1,8})*$')
RE_MANIFEST_VERSION = re.compile(r'^(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})$')
RE_URL = re.compile(r'^([Hh][Tt][Tt][Pp][Ss]?)://.+$')
RE_SHA256 = re.compile(r'^[A-Fa-f0-9]{64}$')
RE_OSVER = re.compile(r'^(0|[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])'
                      r'(\.(0|[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])){0,3}$')
RE_NOSPACE = re.compile(r'^\S+$')
ARCHES = ("x86", "x64", "arm", "arm64", "neutral")
INSTALLER_TYPES = ("msix", "msi", "appx", "exe", "zip", "inno", "nullsoft", "wix", "burn", "pwa", "portable")
NESTED_TYPES = ("msix", "msi", "appx", "exe", "inno", "nullsoft", "wix", "burn", "portable")
INSTALL_MODES = ("interactive", "silent", "silentWithProgress")
UPGRADE = ("install", "uninstallPrevious", "deny")


def _need(errs, doc, key, where, pattern=None, lo=None, hi=None, enum=None):
    v = doc.get(key)
    if v is None or v == "":
        errs.append("%s: %s is required" % (where, key))
        return
    _opt(errs, doc, key, where, pattern, lo, hi, enum)


def _opt(errs, doc, key, where, pattern=None, lo=None, hi=None, enum=None):
    v = doc.get(key)
    if v is None:
        return
    if not isinstance(v, str):
        errs.append("%s: %s must be a string" % (where, key))
        return
    if lo is not None and len(v) < lo or hi is not None and len(v) > hi:
        errs.append("%s: %s length must be %s..%s" % (where, key, lo, hi))
    if pattern is not None and not pattern.match(v):
        errs.append("%s: %s has a bad format: %r" % (where, key, v))
    if enum is not None and v not in enum:
        errs.append("%s: %s must be one of %s" % (where, key, ", ".join(enum)))


def _strlist(errs, doc, key, where, maxitems, lo, hi, pattern=None, enum=None):
    v = doc.get(key)
    if v is None:
        return
    if not isinstance(v, list) or not v or len(v) > maxitems:
        errs.append("%s: %s must be a list of 1..%d items" % (where, key, maxitems))
        return
    if len(set(v)) != len(v):
        errs.append("%s: %s items must be unique" % (where, key))
    for x in v:
        _opt(errs, {key: x}, key, where, pattern, lo, hi, enum)


def _common(errs, doc, where, mtype):
    _need(errs, doc, "PackageIdentifier", where, RE_ID, hi=128)
    _need(errs, doc, "PackageVersion", where, RE_VERSION, hi=128)
    if doc.get("ManifestType") != mtype:
        errs.append("%s: ManifestType must be %s" % (where, mtype))
    _need(errs, doc, "ManifestVersion", where, RE_MANIFEST_VERSION)


def check_version(doc, where="version"):
    errs = []
    _common(errs, doc, where, "version")
    _need(errs, doc, "DefaultLocale", where, RE_LOCALE, hi=20)
    return errs


def check_installer(doc, where="installer"):
    errs = []
    _common(errs, doc, where, "installer")
    _opt(errs, doc, "InstallerType", where, enum=INSTALLER_TYPES)
    _opt(errs, doc, "NestedInstallerType", where, enum=NESTED_TYPES)
    _opt(errs, doc, "MinimumOSVersion", where, RE_OSVER)
    _opt(errs, doc, "UpgradeBehavior", where, enum=UPGRADE)
    _opt(errs, doc, "ArchiveBinariesDependOnPath", where, enum=("true", "false"))
    rd = doc.get("ReleaseDate")
    if rd is not None:
        try:
            datetime.date.fromisoformat(rd)
        except (TypeError, ValueError):
            errs.append("%s: ReleaseDate must be YYYY-MM-DD" % where)
    _strlist(errs, doc, "Commands", where, 16, 1, 40)
    _strlist(errs, doc, "InstallModes", where, 3, 1, 40, enum=INSTALL_MODES)
    items = doc.get("Installers")
    if not isinstance(items, list) or not 1 <= len(items) <= 1024:
        errs.append("%s: Installers must be a list of 1..1024 entries" % where)
        items = []
    seen = set()
    for k, it in enumerate(items):
        w = "%s: Installers[%d]" % (where, k)
        if not isinstance(it, dict):
            errs.append(w + " must be a mapping")
            continue
        _need(errs, it, "Architecture", w, enum=ARCHES)
        _need(errs, it, "InstallerUrl", w, RE_URL, hi=2048)
        _need(errs, it, "InstallerSha256", w, RE_SHA256)
        itype = it.get("InstallerType", doc.get("InstallerType"))
        if itype not in INSTALLER_TYPES:
            errs.append(w + ": InstallerType missing (root or entry) or invalid")
        nested = it.get("NestedInstallerType", doc.get("NestedInstallerType"))
        files = it.get("NestedInstallerFiles", doc.get("NestedInstallerFiles"))
        if itype == "zip":
            if nested not in NESTED_TYPES:
                errs.append(w + ": zip needs NestedInstallerType")
            if not isinstance(files, list) or not files:
                errs.append(w + ": zip needs NestedInstallerFiles")
            else:
                for f in files:
                    if not isinstance(f, dict):
                        errs.append(w + ": NestedInstallerFiles entries must be mappings")
                        continue
                    _need(errs, f, "RelativeFilePath", w, lo=1, hi=512)
                    _opt(errs, f, "PortableCommandAlias", w, lo=1, hi=40)
        key = (it.get("Architecture"), itype)
        if key in seen:
            errs.append(w + ": duplicate Architecture/InstallerType")
        seen.add(key)
    return errs


def check_locale(doc, where="defaultLocale"):
    errs = []
    _common(errs, doc, where, "defaultLocale")
    _need(errs, doc, "PackageLocale", where, RE_LOCALE, hi=20)
    _need(errs, doc, "Publisher", where, lo=2, hi=256)
    _need(errs, doc, "PackageName", where, lo=2, hi=256)
    _need(errs, doc, "License", where, lo=3, hi=512)
    _need(errs, doc, "ShortDescription", where, lo=3, hi=256)
    _opt(errs, doc, "Description", where, lo=3, hi=10000)
    _opt(errs, doc, "Moniker", where, RE_NOSPACE, 1, 40)
    for k in ("PublisherUrl", "PublisherSupportUrl", "PackageUrl", "LicenseUrl"):
        _opt(errs, doc, k, where, RE_URL, hi=2048)
    _strlist(errs, doc, "Tags", where, 16, 1, 40, RE_NOSPACE)
    return errs


CHECKS = {"version": check_version, "installer": check_installer, "defaultLocale": check_locale}


def load_set(folder):
    """Read and parse the three manifests of a folder -> {kind: (text, doc)}."""
    out = {}
    for kind, fname in FILES.items():
        path = os.path.join(folder, fname)
        if not os.path.isfile(path):
            raise ManifestError("missing %s" % path)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        out[kind] = (text, parse_yaml_subset(text, fname))
    return out


def validate_set(folder, allow_placeholders=False):
    """All errors for a folder of winget manifests ([] = valid). Placeholders are errors unless allowed."""
    errs = []
    docs = load_set(folder)
    ident = set()
    ver = set()
    for kind, (text, doc) in docs.items():
        fname = FILES[kind]
        first = text.splitlines()[0] if text else ""
        if first != "# yaml-language-server: $schema=" + SCHEMA_URL.format(kind):
            errs.append("%s: first line must be the 1.10.0 %s schema comment" % (fname, kind))
        if not isinstance(doc, dict):
            errs.append("%s: top level must be a mapping" % fname)
            continue
        if doc.get("ManifestVersion") != MANIFEST_VERSION:
            errs.append("%s: ManifestVersion must be %s" % (fname, MANIFEST_VERSION))
        if allow_placeholders:
            doc = json.loads(PLACEHOLDER.sub(lambda m: _SAMPLE[m.group(0)], json.dumps(doc)))
        elif PLACEHOLDER.search(json.dumps(doc)):
            errs.append("%s: unfilled placeholder %s" % (fname, PLACEHOLDER.search(json.dumps(doc)).group(0)))
        errs += CHECKS[kind](doc, fname)
        ident.add(doc.get("PackageIdentifier"))
        ver.add(doc.get("PackageVersion"))
    if ident != {IDENTIFIER}:
        errs.append("PackageIdentifier must be %s in every file (found %s)" % (IDENTIFIER, sorted(map(str, ident))))
    if len(ver) != 1:
        errs.append("PackageVersion differs between files: %s" % sorted(map(str, ver)))
    loc = docs["defaultLocale"][1]
    if isinstance(loc, dict) and docs["version"][1].get("DefaultLocale") != loc.get("PackageLocale"):
        errs.append("DefaultLocale does not match the defaultLocale manifest's PackageLocale")
    return errs


_SAMPLE = {"{{VERSION}}": "1.0.0", "{{URL}}": "https://example.invalid/lpc.zip", "{{SHA256}}": "0" * 64,
           "{{EXE}}": "lpc.exe", "{{ARCH}}": "x64", "{{RELEASE_DATE}}": "2026-01-01"}


# ---------------------------------------------------------------- fill

def _clean(label, value, pattern=None):
    if value is None or value == "" or any(c in value for c in '"\\\n\r'):
        raise ManifestError("%s is empty or has quotes, backslashes or newlines" % label)
    if pattern is not None and not pattern.match(value):
        raise ManifestError("%s has a bad format: %r" % (label, value))
    return value


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fill(version, url, sha256, out=None, exe="lpc.exe", arch="x64", release_date=None, templates=TEMPLATES):
    """Write filled manifests; return the output folder. Raises ManifestError on bad input or an invalid result."""
    if not re.match(r"^\d+(\.\d+){1,3}([.-]?[A-Za-z0-9]+)*$", version or ""):
        raise ManifestError("version must look like 1.0.47: %r" % version)
    if not (url or "").startswith("https://"):
        raise ManifestError("url must be https://: %r" % url)
    if arch not in ARCHES:
        raise ManifestError("arch must be one of %s" % ", ".join(ARCHES))
    parts = exe.replace("\\", "/").split("/")
    if (not exe.lower().endswith(".exe") or exe.startswith(("/", "\\")) or any(c in exe for c in '"\n\r:')
            or any(p in ("", ".", "..") for p in parts)):
        raise ManifestError("exe must be a relative path to a .exe inside the zip (no .., no absolute path): %r" % exe)
    release_date = release_date or datetime.date.today().isoformat()
    values = {
        "{{VERSION}}": _clean("version", version, RE_VERSION),
        "{{URL}}": _clean("url", url, RE_URL),
        "{{SHA256}}": _clean("sha256", (sha256 or "").upper(), RE_SHA256),
        "{{EXE}}": exe.replace("\\", "/").replace("/", "\\\\"),  # YAML double-quoted: \\ is one backslash
        "{{ARCH}}": arch,
        "{{RELEASE_DATE}}": _clean("release date", release_date, re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    }
    out = out or os.path.join(HERE, "out")
    dest = os.path.join(out, "manifests", IDENTIFIER[0].lower(), *IDENTIFIER.split("."), version)
    os.makedirs(dest, exist_ok=True)
    for fname in FILES.values():
        with open(os.path.join(templates, fname), encoding="utf-8") as f:
            text = f.read()
        lines = [ln for ln in text.splitlines() if not ln.startswith("# Template:")]
        text = PLACEHOLDER.sub(lambda m: values[m.group(0)], "\n".join(lines) + "\n")
        with open(os.path.join(dest, fname), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    errs = validate_set(dest)
    if errs:
        raise ManifestError("filled manifests are invalid: " + "; ".join(errs))
    return dest


# ---------------------------------------------------------------- scoop

def validate_scoop(path=SCOOP_MANIFEST):
    errs = []
    try:
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
    except ValueError as e:
        return ["%s: not JSON: %s" % (path, e)]
    for k in ("version", "description", "homepage", "license", "url", "hash", "bin", "installer", "checkver", "autoupdate"):
        if not m.get(k):
            errs.append("scoop: %s is required" % k)
    v = m.get("version", "")
    if "$version" in json.dumps({k: m.get(k) for k in ("version", "url", "hash")}):
        errs.append("scoop: version/url/hash must be concrete (no $version)")
    if not RE_SHA256.match(str(m.get("hash", ""))):
        errs.append("scoop: hash must be a sha256 hex")
    url = str(m.get("url", ""))
    if not url.startswith("https://") or ("logicpacks-%s-py3-none-any.whl" % v) not in url.split("#/")[-1]:
        errs.append("scoop: url must be https and name the logicpacks-<version> wheel")
    script = (m.get("installer") or {}).get("script")
    if not isinstance(script, list) or not all(isinstance(x, str) for x in script):
        errs.append("scoop: installer.script must be a list of lines")
        script = []
    body = "\n".join(script)
    for needle in ("tool install", "pip install --user", "lpc", "logicpacks", "$dir", "$version"):
        if needle not in body:
            errs.append("scoop: installer.script lacks %r" % needle)
    un = "\n".join((m.get("uninstaller") or {}).get("script") or [])
    if "$cmd -ne 'uninstall'" not in un:
        errs.append("scoop: uninstaller must only remove the package on uninstall (not on update)")
    if sorted(m.get("bin") or []) != ["logicpacks.cmd", "lpc.cmd"]:
        errs.append("scoop: bin must be lpc.cmd and logicpacks.cmd")
    cv = m.get("checkver") or {}
    if "pypi.org/pypi/logicpacks/json" not in str(cv.get("url")) or cv.get("jsonpath") != "$.info.version":
        errs.append("scoop: checkver must read PyPI's JSON $.info.version")
    au = m.get("autoupdate") or {}
    if "$version" not in str(au.get("url")) or "$version" not in str((au.get("hash") or {}).get("url")):
        errs.append("scoop: autoupdate url and hash.url must use $version")
    if not str((au.get("hash") or {}).get("jsonpath", "")).startswith("$.urls"):
        errs.append("scoop: autoupdate hash must come from PyPI's urls[].digests.sha256")
    elif str(au.get("url")).replace("$version", v) != url:
        errs.append("scoop: url must be what autoupdate writes for this version (autoupdate.url with $version=%s)" % v)
    return errs


PYPI_BASE = "https://pypi.org"
FILES_BASE = "https://files.pythonhosted.org"
_REAL = ("https://pypi.org", "https://files.pythonhosted.org")


def set_pypi_base(base):
    """Point PyPI JSON and wheel downloads at a mirror (https) or a local test index (http on 127.0.0.1/localhost)."""
    global PYPI_BASE, FILES_BASE
    base = (base or "").rstrip("/")
    if not (base.startswith("https://") or re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$", base)):
        raise ManifestError("--pypi-base must be https:// (or http://127.0.0.1:<port> for tests): %r" % base)
    PYPI_BASE = FILES_BASE = base


def _rebase(url):
    """The manifest names pypi.org / files.pythonhosted.org; fetch from the configured bases instead."""
    if url.startswith(_REAL[0] + "/"):
        return PYPI_BASE + url[len(_REAL[0]):]
    if url.startswith(_REAL[1] + "/"):
        return FILES_BASE + url[len(_REAL[1]):]
    return url


_JP_STEP = re.compile(r"""\.(?P<key>[A-Za-z_][A-Za-z0-9_]*)|\[\?\(@\.(?P<fk>[A-Za-z_][A-Za-z0-9_]*)\s*==\s*'(?P<fv>[^']*)'\)\]"""
                      r"""|\[(?P<idx>\d+)\]""")


def jsonpath(doc, path):
    """The JSONPath subset Scoop manifests here use: $.a.b, $.a[0], $.a[?(@.k == 'v')].b -> list of matches."""
    if not path.startswith("$"):
        raise ManifestError("jsonpath must start with $: %r" % path)
    nodes, pos = [doc], 1
    while pos < len(path):
        m = _JP_STEP.match(path, pos)
        if not m:
            raise ManifestError("jsonpath outside the supported subset at %r: %r" % (path[pos:], path))
        pos = m.end()
        nxt = []
        for n in nodes:
            if m.group("key") is not None:
                if isinstance(n, dict) and m.group("key") in n:
                    nxt.append(n[m.group("key")])
            elif m.group("idx") is not None:
                if isinstance(n, list) and int(m.group("idx")) < len(n):
                    nxt.append(n[int(m.group("idx"))])
            else:
                items = n if isinstance(n, list) else list(n.values()) if isinstance(n, dict) else []
                nxt += [x for x in items if isinstance(x, dict) and str(x.get(m.group("fk"))) == m.group("fv")]
        nodes = nxt
    return nodes


def _load_json_url(url, timeout, what):
    try:
        return json.loads(_fetch(_rebase(url), timeout))
    except ManifestError:
        raise ManifestError("%s: %s answered 404" % (what, url))
    except ValueError as e:
        raise ManifestError("%s: %s is not JSON (%s)" % (what, url, e))


def scoop_checkver(path=None, timeout=20):
    """What Scoop's checkver sees: the newest version, read with the manifest's own checkver url + jsonpath."""
    with open(path or SCOOP_MANIFEST, encoding="utf-8") as f:
        cv = json.load(f).get("checkver") or {}
    found = jsonpath(_load_json_url(cv.get("url", ""), timeout, "checkver"), cv.get("jsonpath", "$"))
    if not found or not isinstance(found[0], str):
        raise ManifestError("checkver found no version at %s" % cv.get("jsonpath"))
    return _clean("checkver version", found[0], RE_VERSION)


def scoop_autoupdate(version, path=None, timeout=20):
    """What Scoop's autoupdate writes for <version>, using the manifest's own autoupdate block -> (url, sha256)."""
    _clean("version", version, RE_VERSION)
    with open(path or SCOOP_MANIFEST, encoding="utf-8") as f:
        au = json.load(f).get("autoupdate") or {}
    url = str(au.get("url", "")).replace("$version", version)
    h = au.get("hash") or {}
    hurl = str(h.get("url", "")).replace("$version", version)
    if not url.startswith("https://") or not hurl.startswith("https://"):
        raise ManifestError("autoupdate url and hash.url must be https")
    try:
        doc = _load_json_url(hurl, timeout, "autoupdate hash")
    except ManifestError as e:
        if "404" in str(e):
            raise ManifestError("logicpacks %s is not on PyPI (autoupdate hash url %s answered 404)" % (version, hurl))
        raise
    found = [x for x in jsonpath(doc, str(h.get("jsonpath", "$"))) if isinstance(x, str) and RE_SHA256.match(x.lower())]
    if not found:
        raise ManifestError("autoupdate: no sha256 at %s in %s" % (h.get("jsonpath"), hurl))
    if len(set(found)) > 1:
        raise ManifestError("autoupdate: %s matches %d different hashes; Scoop would take the first" % (hurl, len(found)))
    return url, found[0].lower()


def _fetch(url, timeout):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 404:
            raise ManifestError("not found (404): %s" % url)
        raise


def pypi_wheel_sha256(version, timeout=20):
    _clean("version", version, RE_VERSION)
    try:
        d = json.loads(_fetch(PYPI_BASE + "/pypi/logicpacks/%s/json" % version, timeout))
    except ManifestError:
        raise ManifestError("logicpacks %s is not on PyPI" % version)
    try:
        for u in d.get("urls", []):
            if u.get("packagetype") == "bdist_wheel" and u.get("filename") == "logicpacks-%s-py3-none-any.whl" % version:
                sha = u["digests"]["sha256"]
                _clean("PyPI sha256", sha, RE_SHA256)
                return sha.lower()
    except (AttributeError, KeyError, TypeError) as e:
        raise ManifestError("PyPI answered with unexpected JSON for logicpacks %s (%s)" % (version, e))
    raise ManifestError("PyPI has no py3-none-any wheel for logicpacks %s" % version)


def wheel_console_scripts(data):
    """Console script names declared by a wheel (bytes)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ManifestError("downloaded wheel is not a zip")
    eps = [n for n in z.namelist() if n.count("/") == 1 and n.endswith(".dist-info/entry_points.txt")]
    if not eps:
        return []
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read_string(z.read(eps[0]).decode("utf-8"))
    return sorted(cp["console_scripts"]) if cp.has_section("console_scripts") else []


def wheel_status(version, sha256, timeout=120, url=None):
    """Download logicpacks <version>'s wheel (url: the manifest's), check its sha256, and list its console scripts."""
    whl = "logicpacks-%s-py3-none-any.whl" % version
    url = (url or "https://files.pythonhosted.org/packages/py3/l/logicpacks/" + whl).split("#/")[0]
    data = _fetch(_rebase(url), timeout)
    got = hashlib.sha256(data).hexdigest()
    if got != sha256.lower():
        raise ManifestError("%s sha256 is %s, expected %s" % (whl, got, sha256.lower()))
    scripts = wheel_console_scripts(data)
    return {"version": version, "sha256": got, "console_scripts": scripts,
            "has_lpc": "lpc" in scripts, "has_logicpacks": "logicpacks" in scripts}


def bump_scoop(version, sha256, path=SCOOP_MANIFEST):
    _clean("scoop version", version, RE_VERSION)
    _clean("scoop sha256", sha256, RE_SHA256)
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    whl = "logicpacks-%s-py3-none-any.whl" % version
    m["version"] = version
    m["url"] = "https://files.pythonhosted.org/packages/py3/l/logicpacks/%s#/%s" % (whl, whl)
    m["hash"] = sha256.lower()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(m, indent=4, ensure_ascii=False) + "\n")
        errs = validate_scoop(tmp)
        if errs:
            raise ManifestError("; ".join(errs))
        os.replace(tmp, path)  # only a valid manifest replaces the old one
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


# ---------------------------------------------------------------- cli

class _Parser(argparse.ArgumentParser):
    json_out = False

    def error(self, message):
        if self.json_out:
            print(json.dumps({"ok": False, "error": message, "errors": [message]}, indent=2))
            sys.exit(2)
        super().error(message)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    ap = _Parser(description="Fill/check lpc's winget manifests and bump the Scoop manifest.")
    ap.add_argument("--version", help="package version, e.g. 1.0.47")
    ap.add_argument("--url", help="https URL of the Windows zip")
    ap.add_argument("--sha256", help="sha256 of the zip (hex)")
    ap.add_argument("--file", help="local copy of the zip: compute --sha256 from it")
    ap.add_argument("--exe", default="lpc.exe", help="path of lpc.exe inside the zip (default lpc.exe)")
    ap.add_argument("--arch", default="x64", choices=ARCHES)
    ap.add_argument("--release-date", help="YYYY-MM-DD (default today)")
    ap.add_argument("--out", help="output root (default ./out next to this script)")
    ap.add_argument("--check", metavar="DIR", help="validate a folder of filled manifests and exit")
    ap.add_argument("--scoop", metavar="VERSION", help="bump scoop/lpc.json to this logicpacks version ('latest': "
                    "what the manifest's checkver finds); url and sha256 come from the manifest's own autoupdate block")
    ap.add_argument("--scoop-sha256", help="wheel sha256 for --scoop (default: autoupdate's hash from PyPI)")
    ap.add_argument("--scoop-manifest", metavar="PATH", help="Scoop manifest to read/bump (default scoop/lpc.json)")
    ap.add_argument("--dry-run", action="store_true", help="with --scoop: resolve and check, but do not write")
    ap.add_argument("--pypi-base", metavar="URL",
                    help="PyPI mirror for JSON and wheels (https; http://127.0.0.1:<port> for tests)")
    ap.add_argument("--skip-lpc-check", action="store_true",
                    help="with --scoop: do not download the wheel to check it ships the lpc command")
    ap.add_argument("--scoop-status", action="store_true",
                    help="download the pinned Scoop wheel and report its commands (exit 2 if lpc is missing)")
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    ap.json_out = "--json" in argv
    a = ap.parse_args(argv)

    def done(code, **kw):
        kw["ok"] = code == 0
        kw.setdefault("errors", [kw["error"]] if kw.get("error") else [])
        kw.setdefault("error", "; ".join(kw["errors"]) if kw["errors"] else None)
        if a.json:
            print(json.dumps(kw, indent=2))
        elif code == 0:
            print(kw.get("path", "ok"))
        else:
            print("error: " + "\n  ".join(kw.get("errors") or [kw.get("error", "failed")]), file=sys.stderr)
        return code

    scoop_path = a.scoop_manifest or SCOOP_MANIFEST
    try:
        if a.pypi_base:
            set_pypi_base(a.pypi_base)
        if a.check:
            errs = validate_set(a.check)
            return done(2 if errs else 0, path=a.check, errors=errs)
        if a.scoop_status:
            with open(scoop_path, encoding="utf-8") as f:
                m = json.load(f)
            st = wheel_status(m["version"], m["hash"], url=m["url"])
            if not st["has_lpc"]:
                return done(2, path=scoop_path, error="the pinned wheel (logicpacks %s) has no lpc command: "
                            "run --scoop <a version that ships lpc> before sharing the manifest" % m["version"], **st)
            return done(0, path=scoop_path, **st)
        if a.scoop:
            ver = scoop_checkver(scoop_path) if a.scoop == "latest" else a.scoop
            _clean("scoop version", ver, RE_VERSION)
            url = None
            if a.scoop_sha256:
                sha = a.scoop_sha256.lower()
            else:
                url, sha = scoop_autoupdate(ver, scoop_path)
            _clean("scoop sha256", sha, RE_SHA256)
            st = {}
            if not a.skip_lpc_check:
                st = wheel_status(ver, sha, url=url)
                if not st["has_lpc"]:
                    return done(2, error="logicpacks %s's wheel has no lpc command; not bumping (--skip-lpc-check to force)"
                                % ver, **st)
            info = dict(st, version=ver, sha256=sha, dry_run=a.dry_run)
            if url:
                info["url"] = url
            if a.dry_run:
                return done(0, path=scoop_path, **info)
            return done(0, path=bump_scoop(ver, sha, scoop_path), **info)
        if not (a.version and a.url and (a.sha256 or a.file)):
            return done(2, error="need --version, --url and --sha256 (or --file), or --check DIR, or --scoop VERSION")
        sha = a.sha256
        if a.file:
            got = sha256_file(a.file)
            if sha and sha.lower() != got:
                return done(2, error="--sha256 does not match --file (%s)" % got)
            sha = got
        dest = fill(a.version, a.url, sha, a.out, a.exe, a.arch, a.release_date)
        return done(0, path=dest, version=a.version, sha256=sha.upper(), files=sorted(FILES.values()))
    except ManifestError as e:
        return done(2, error=str(e))
    except (OSError, ValueError, KeyError) as e:
        return done(1, error="%s: %s" % (type(e).__name__, e))


if __name__ == "__main__":
    sys.exit(main())
