#!/usr/bin/env python3
"""Offline `winget validate` for the lpc manifests (stdlib only): official 1.10.0 JSON schemas + winget's own rules.

  validate_offline.py <manifest folder>                    schema + winget rules + winget-pkgs layout + lpc rules
  validate_offline.py <folder> --zip lpc-1.1.0-windows-x64.zip   also check the zip: sha256, lpc.exe inside, python\\
  validate_offline.py <folder> --live                      also ask the InstallerUrl (read-only HEAD): live or not yet
  validate_offline.py <folder> --json                      one JSON object: ok, errors[], warnings[], checks{}, live

What it checks (the same ground `winget validate --manifest <folder>` covers, plus what winget-pkgs' pipeline wants):
  schema    every file against the official schema in ./schemas/1.10.0 (vendored, sha256 in SOURCES.json). Plain
            YAML scalars are typed the YAML 1.2 core way, so `PackageVersion: 1.10` (a float) fails like it should.
  winget    unknown or case-duplicate fields, one version + one installer + one defaultLocale file, the same
            PackageIdentifier / PackageVersion / ManifestVersion everywhere, DefaultLocale == PackageLocale,
            InstallerType and Architecture per installer, no duplicate installers, zip needs NestedInstallerType and
            NestedInstallerFiles (one file unless portable), PortableCommandAlias only for portable, relative paths
            only, ArchiveBinariesDependOnPath only for zip+portable and manifest 1.9+, https URLs, the schema header
            comment matching ManifestType/ManifestVersion, no {{PLACEHOLDER}} left.
  layout    winget-pkgs folder manifests/<first letter>/<Publisher>/<Name>/<Version>/ and file names.
  lpc       lpc-specific: the URL names this version's release zip, lpc.exe runs from PATH (ArchiveBinariesDependOnPath).
Exit codes: 0 valid, 1 runtime error (I/O, network), 2 invalid manifests.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fill_manifests as fm  # noqa: E402

SCHEMA_DIR = os.path.join(HERE, "schemas", "1.10.0")
SCHEMA_FILES = {
    "version": "manifest.version.1.10.0.json",
    "installer": "manifest.installer.1.10.0.json",
    "defaultLocale": "manifest.defaultLocale.1.10.0.json",
    "locale": "manifest.locale.1.10.0.json",
}
HEADER = "# yaml-language-server: $schema=https://aka.ms/winget-manifest.{}.{}.schema.json"
KNOWN_KEYWORDS = {"$id", "$ref", "$schema", "const", "default", "description", "enum", "format", "items", "maxItems",
                  "maxLength", "maximum", "minItems", "minLength", "minimum", "not", "oneOf", "pattern", "required",
                  "title", "type", "uniqueItems", "properties", "definitions"}


class Invalid(ValueError):
    pass


# ---------------------------------------------------------------- YAML: type plain scalars (YAML 1.2 core schema)

RE_INT = re.compile(r"^[-+]?[0-9]+$|^0o[0-7]+$|^0x[0-9a-fA-F]+$")
RE_FLOAT = re.compile(r"^[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?$|^[-+]?\.(inf|Inf|INF)$|^\.(nan|NaN|NAN)$")


def typed_scalar(text, where):
    t = text.strip()
    value = fm._scalar(text, where)
    if t[:1] in ("'", '"'):
        return value
    if value in ("null", "Null", "NULL", "~", ""):
        return None
    if value in ("true", "True", "TRUE"):
        return True
    if value in ("false", "False", "FALSE"):
        return False
    if RE_INT.match(value):
        return int(value, 0) if value.startswith(("0o", "0x")) else int(value)
    if RE_FLOAT.match(value):
        low = value.lower()
        if low.endswith(".inf"):
            return float("-inf") if low.startswith("-") else float("inf")
        if low == ".nan":
            return float("nan")
        return float(value)
    return value


def load_yaml(path):
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise Invalid("%s: not UTF-8 (%s)" % (os.path.basename(path), e))
    try:
        return text, fm.parse_yaml_subset(text, os.path.basename(path), scalar=typed_scalar)
    except fm.ManifestError as e:
        raise Invalid(str(e))


# ---------------------------------------------------------------- JSON schema (the Draft-07 keywords winget uses)

def load_schema(kind):
    with open(os.path.join(SCHEMA_DIR, SCHEMA_FILES[kind]), encoding="utf-8") as f:
        return json.load(f)


def schema_keywords(node, acc=None):
    """Every keyword the schema uses (property names excluded), to prove this validator knows them all."""
    acc = set() if acc is None else acc
    if isinstance(node, dict):
        for k, v in node.items():
            acc.add(k)
            if k in ("properties", "definitions"):
                for sub in v.values():
                    schema_keywords(sub, acc)
            else:
                schema_keywords(v, acc)
    elif isinstance(node, list):
        for x in node:
            schema_keywords(x, acc)
    return acc


def _type_ok(value, t):
    return {
        "string": isinstance(value, str),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "null": value is None,
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
    }[t]


def _date_ok(v):
    try:
        datetime.date.fromisoformat(v)
        return bool(re.match(r"^\d{4}-\d{2}-\d{2}$", v))
    except ValueError:
        return False


def schema_errors(value, schema, root, path="$"):
    """Draft-07 subset validation -> list of 'path: message'. Raises Invalid on a keyword it does not implement."""
    errs = []
    unknown = set(schema) - KNOWN_KEYWORDS
    if unknown:
        raise Invalid("schema keyword(s) not implemented: %s" % sorted(unknown))
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/definitions/"):
            raise Invalid("unsupported $ref %s" % ref)
        errs += schema_errors(value, root["definitions"][ref.split("/")[-1]], root, path)
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, t) for t in types):
            return errs + ["%s: must be %s, got %s %r" % (path, "/".join(types), type(value).__name__, value)]
    if "const" in schema and value != schema["const"]:
        errs.append("%s: must be %r" % (path, schema["const"]))
    if "enum" in schema and value is not None and value not in schema["enum"]:
        errs.append("%s: %r is not one of %s" % (path, value, schema["enum"]))
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append("%s: shorter than %d" % (path, schema["minLength"]))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append("%s: longer than %d" % (path, schema["maxLength"]))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errs.append("%s: %r does not match %s" % (path, value, schema["pattern"]))
        if schema.get("format") == "date" and not _date_ok(value):
            errs.append("%s: %r is not a date (YYYY-MM-DD)" % (path, value))
    if _type_ok(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append("%s: below %s" % (path, schema["minimum"]))
        if "maximum" in schema and value > schema["maximum"]:
            errs.append("%s: above %s" % (path, schema["maximum"]))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append("%s: fewer than %d items" % (path, schema["minItems"]))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append("%s: more than %d items" % (path, schema["maxItems"]))
        if schema.get("uniqueItems"):
            seen = [json.dumps(x, sort_keys=True) for x in value]
            if len(set(seen)) != len(seen):
                errs.append("%s: items must be unique" % path)
        if isinstance(schema.get("items"), dict):
            for i, x in enumerate(value):
                errs += schema_errors(x, schema["items"], root, "%s[%d]" % (path, i))
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                errs.append("%s: %s is required" % (path, k))
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                errs += schema_errors(value[k], sub, root, "%s.%s" % (path, k))
    if "oneOf" in schema:
        n = sum(1 for s in schema["oneOf"] if not schema_errors(value, s, root, path))
        if n != 1:
            errs.append("%s: must match exactly one oneOf branch (matched %d)" % (path, n))
    if "not" in schema and not schema_errors(value, schema["not"], root, path):
        errs.append("%s: matches a 'not' schema" % path)
    return errs


def known_fields(schema, root):
    """Property names the schema allows at this node (following $ref)."""
    while "$ref" in schema:
        schema = root["definitions"][schema["$ref"].split("/")[-1]]
    return schema.get("properties", {})


def unknown_field_errors(value, schema, root, path="$"):
    """winget's parser rejects fields the schema does not list (and, case-insensitively, duplicates)."""
    errs = []
    if "$ref" in schema:
        return unknown_field_errors(value, root["definitions"][schema["$ref"].split("/")[-1]], root, path)
    if isinstance(value, dict):
        props = schema.get("properties", {})
        lowered = {}
        for k in value:
            if k.lower() in lowered:
                errs.append("%s: duplicate field %s / %s (winget field names ignore case)" % (path, lowered[k.lower()], k))
            lowered[k.lower()] = k
            if k not in props:
                near = [p for p in props if p.lower() == k.lower()]
                errs.append("%s: unknown field %s%s" % (path, k, " (did you mean %s?)" % near[0] if near else ""))
            else:
                errs += unknown_field_errors(value[k], props[k], root, "%s.%s" % (path, k))
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, x in enumerate(value):
            errs += unknown_field_errors(x, schema["items"], root, "%s[%d]" % (path, i))
    return errs


# ---------------------------------------------------------------- winget semantic rules

def _mv(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


def _rel_ok(p):
    parts = p.replace("\\", "/").split("/")
    return not (p.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", p) or any(x in ("", ".", "..") for x in parts))


def installer_rules(doc, fname):
    """winget's ManifestValidation rules for one installer manifest (root values are inherited by every installer)."""
    errs = []
    inherit = ("InstallerType", "NestedInstallerType", "NestedInstallerFiles", "Scope", "InstallerLocale",
               "ArchiveBinariesDependOnPath", "Channel")
    installers = doc.get("Installers") or []
    keys = set()
    for i, inst in enumerate(installers):
        if not isinstance(inst, dict):
            continue
        eff = {k: doc.get(k) for k in inherit}
        eff.update({k: v for k, v in inst.items() if v is not None})
        where = "%s: Installers[%d]" % (fname, i)
        itype, ntype = eff.get("InstallerType"), eff.get("NestedInstallerType")
        if not itype:
            errs.append("%s: InstallerType is required (root or installer level)" % where)
        if not inst.get("Architecture"):
            errs.append("%s: Architecture is required" % where)
        key = (itype, inst.get("Architecture"), eff.get("Scope"), eff.get("InstallerLocale"), eff.get("Channel"))
        if key in keys:
            errs.append("%s: duplicate installer entry (type, architecture, scope, locale, channel) %s" % (where, key))
        keys.add(key)
        url = str(inst.get("InstallerUrl") or "")
        if not url.lower().startswith("https://"):
            errs.append("%s: InstallerUrl must be https" % where)
        sha = str(inst.get("InstallerSha256") or "")
        if not re.match(r"^[A-Fa-f0-9]{64}$", sha):
            errs.append("%s: InstallerSha256 must be 64 hex characters" % where)
        files = eff.get("NestedInstallerFiles") or []
        if itype == "zip":
            if not ntype:
                errs.append("%s: zip needs NestedInstallerType" % where)
            if not files:
                errs.append("%s: zip needs NestedInstallerFiles" % where)
            if ntype and ntype != "portable" and len(files) > 1:
                errs.append("%s: only a portable NestedInstallerType may list more than one nested file" % where)
        elif ntype or files:
            errs.append("%s: NestedInstallerType/NestedInstallerFiles are only for zip installers" % where)
        aliases = []
        for f in files:
            if not isinstance(f, dict):
                continue
            rp = str(f.get("RelativeFilePath") or "")
            if not _rel_ok(rp):
                errs.append("%s: RelativeFilePath must stay inside the archive: %r" % (where, rp))
            if f.get("PortableCommandAlias") is not None:
                if ntype != "portable":
                    errs.append("%s: PortableCommandAlias only applies to portable nested installers" % where)
                aliases.append(str(f["PortableCommandAlias"]).lower())
        if len(set(aliases)) != len(aliases):
            errs.append("%s: PortableCommandAlias values must be unique" % where)
        if eff.get("ArchiveBinariesDependOnPath") is not None:
            if not (itype == "zip" and ntype == "portable"):
                errs.append("%s: ArchiveBinariesDependOnPath only applies to zip + portable" % where)
            if _mv(doc.get("ManifestVersion")) < (1, 9, 0):
                errs.append("%s: ArchiveBinariesDependOnPath needs ManifestVersion 1.9.0 or newer" % where)
    return errs


def classify(folder):
    """{kind: [(fname, text, doc)]} for every .yaml in the folder, by ManifestType."""
    out = {}
    names = sorted(os.listdir(folder))
    for n in names:
        p = os.path.join(folder, n)
        if os.path.isdir(p):
            raise Invalid("%s: a manifest folder must not contain sub-folders (%s)" % (folder, n))
        if not n.endswith(".yaml"):
            raise Invalid("%s: only .yaml files belong in a manifest folder (%s)" % (folder, n))
        text, doc = load_yaml(p)
        if not isinstance(doc, dict):
            raise Invalid("%s: top level must be a mapping" % n)
        out.setdefault(str(doc.get("ManifestType")), []).append((n, text, doc))
    return out


def validate_folder(folder, package_rules=True):
    """-> (errors, warnings, checks). Raises Invalid for an unreadable set."""
    errs, warns = [], []
    checks = {"schema": "pass", "winget": "pass", "layout": "pass", "lpc": "pass" if package_rules else "skipped"}
    sets = classify(folder)
    for t in sets:
        if t not in SCHEMA_FILES:
            errs.append("ManifestType %r is not version/installer/defaultLocale/locale (multi-file 1.10.0 only)" % t)
    for t in ("version", "installer", "defaultLocale"):
        if len(sets.get(t, [])) != 1:
            errs.append("need exactly one %s manifest, found %d" % (t, len(sets.get(t, []))))
    if errs:
        checks["winget"] = "fail"
        return errs, warns, checks
    schema_errs, rule_errs, layout_errs, lpc_errs = [], [], [], []
    all_docs = [(t, n, text, doc) for t, items in sets.items() if t in SCHEMA_FILES for (n, text, doc) in items]
    for t, n, text, doc in all_docs:
        schema = load_schema(t)
        schema_errs += ["%s: %s" % (n, e) for e in schema_errors(doc, schema, schema)]
        rule_errs += ["%s: %s" % (n, e) for e in unknown_field_errors(doc, schema, schema)]
        first = text.lstrip("\ufeff").splitlines()[0] if text.strip() else ""
        want = HEADER.format(t, doc.get("ManifestVersion"))
        if first != want:
            rule_errs.append("%s: first line must be %r" % (n, want))
        if fm.PLACEHOLDER.search(text.replace(first, "", 1)):
            rule_errs.append("%s: unfilled placeholder %s" % (n, fm.PLACEHOLDER.search(text).group(0)))
    for field in ("PackageIdentifier", "PackageVersion", "ManifestVersion"):
        vals = {str(d.get(field)) for _, _, _, d in all_docs}
        if len(vals) != 1:
            rule_errs.append("%s differs between files: %s" % (field, sorted(vals)))
    ver = sets["version"][0][2]
    dl = sets["defaultLocale"][0][2]
    if ver.get("DefaultLocale") != dl.get("PackageLocale"):
        rule_errs.append("version DefaultLocale %r != defaultLocale PackageLocale %r"
                         % (ver.get("DefaultLocale"), dl.get("PackageLocale")))
    locs = [d.get("PackageLocale") for _, _, d in sets.get("locale", [])]
    if len(set(locs)) != len(locs) or dl.get("PackageLocale") in locs:
        rule_errs.append("each locale manifest needs its own PackageLocale, different from the default locale")
    inst_name, _, inst = sets["installer"][0]
    rule_errs += installer_rules(inst, inst_name)

    # winget-pkgs layout
    ident, version = str(ver.get("PackageIdentifier")), str(ver.get("PackageVersion"))
    want_names = {ident + ".yaml": "version", ident + ".installer.yaml": "installer",
                  "%s.locale.%s.yaml" % (ident, dl.get("PackageLocale")): "defaultLocale"}
    for _, _, d in sets.get("locale", []):
        want_names["%s.locale.%s.yaml" % (ident, d.get("PackageLocale"))] = "locale"
    for t, n, _, _ in all_docs:
        if want_names.get(n) != t:
            layout_errs.append("%s: a %s manifest must be named %s" % (
                n, t, [k for k, v in want_names.items() if v == t][0]))
    parts = os.path.abspath(folder).replace("\\", "/").split("/")
    tail = [ident[0].lower()] + ident.split(".") + [version]
    if parts[-len(tail):] != tail or (len(parts) > len(tail) and parts[-len(tail) - 1] != "manifests"):
        layout_errs.append("folder must end in manifests/%s (winget-pkgs layout), is %s"
                           % ("/".join(tail), "/".join(parts[-len(tail) - 1:])))

    # lpc package rules
    if package_rules:
        for i, x in enumerate(inst.get("Installers") or []):
            url = str(x.get("InstallerUrl", ""))
            arch = x.get("Architecture")
            want_url = ("https://github.com/Tech-Realm/logicpacks-cli/releases/download/v%s/lpc-%s-windows-%s.zip"
                        % (version, version, arch))
            if url != want_url:
                lpc_errs.append("%s: Installers[%d].InstallerUrl must be %s" % (inst_name, i, want_url))
            sha = str(x.get("InstallerSha256", ""))
            if sha != sha.upper():
                warns.append("%s: Installers[%d].InstallerSha256 is not upper case (winget-pkgs convention)" % (inst_name, i))
        if inst.get("ArchiveBinariesDependOnPath") is not True:
            lpc_errs.append("%s: ArchiveBinariesDependOnPath must be true (lpc.exe finds python\\ next to itself)"
                            % inst_name)
        aliases = [f.get("PortableCommandAlias") for f in inst.get("NestedInstallerFiles") or [] if isinstance(f, dict)]
        if "lpc" not in aliases or "lpc" not in (inst.get("Commands") or []):
            lpc_errs.append("%s: the portable alias and Commands must name lpc" % inst_name)
    for name, lst in (("schema", schema_errs), ("winget", rule_errs), ("layout", layout_errs), ("lpc", lpc_errs)):
        if lst:
            checks[name] = "fail"
        errs += lst
    return errs, warns, checks


# ---------------------------------------------------------------- the zip and the live URL

def installers(folder):
    sets = classify(folder)
    found = sets.get("installer") or []
    if len(found) != 1:
        raise Invalid("%s: need exactly one installer manifest, found %d" % (folder, len(found)))
    return found[0][2]


def check_zip(folder, zpath):
    """The zip matches the manifest: sha256, nested exe present and a PE file, python\\python.exe next to it."""
    errs = []
    inst = installers(folder)
    h = hashlib.sha256()
    with open(zpath, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    sha = h.hexdigest()
    want = {str(x.get("InstallerSha256", "")).lower() for x in inst.get("Installers") or []}
    if sha not in want:
        errs.append("zip sha256 %s is not the manifest's InstallerSha256 %s" % (sha.upper(), sorted(w.upper() for w in want)))
    try:
        with zipfile.ZipFile(zpath) as z:
            names = set(z.namelist())
            for f in inst.get("NestedInstallerFiles") or []:
                rp = str(f.get("RelativeFilePath", "")).replace("\\", "/")
                if rp not in names:
                    errs.append("zip has no %s (NestedInstallerFiles)" % rp)
                    continue
                if z.read(rp)[:2] != b"MZ":
                    errs.append("%s in the zip is not a Windows executable" % rp)
                base = rp.rsplit("/", 1)[0] + "/" if "/" in rp else ""
                if inst.get("ArchiveBinariesDependOnPath") and base + "python/python.exe" not in names:
                    errs.append("zip has no %spython/python.exe beside %s" % (base, rp))
    except zipfile.BadZipFile as e:
        errs.append("not a zip: %s" % e)
    return sha, errs


def live_status(url, timeout=20):
    """Read-only HEAD of the InstallerUrl -> {'state': live|not-uploaded|unreachable, ...}."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "lpc-winget-check"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return {"url": url, "state": "live", "status": r.status, "bytes": int(r.headers.get("Content-Length") or 0)}
    except urllib.error.HTTPError as e:
        e.close()
        state = "not-uploaded" if e.code == 404 else "unreachable"
        return {"url": url, "state": state, "status": e.code}
    except (urllib.error.URLError, OSError) as e:
        return {"url": url, "state": "unreachable", "status": None, "error": str(getattr(e, "reason", e))}


def live_sha256(url, timeout=60):
    """Read-only GET of the InstallerUrl -> (sha256 hex upper, bytes). Raises OSError / HTTPError on failure."""
    req = urllib.request.Request(url, headers={"User-Agent": "lpc-winget-check"})
    h, n = hashlib.sha256(), 0
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest().upper(), n


def main(argv=None):
    ap = argparse.ArgumentParser(description="Offline winget validate for the lpc manifests (official 1.10.0 schemas).")
    ap.add_argument("folder", help="folder with the manifests (manifests/t/TechRealm/LogicPacks/<version>)")
    ap.add_argument("--zip", help="the zip the manifest points at: check sha256 and contents")
    ap.add_argument("--live", action="store_true", help="HEAD the InstallerUrl (read-only) and report live / not yet")
    ap.add_argument("--require-live", action="store_true", help="with --live: download the InstallerUrl and exit 2 unless it answers 200 "
                    "and its sha256 is the manifest's InstallerSha256")
    ap.add_argument("--no-package-rules", action="store_true", help="skip the lpc-specific rules (generic winget check)")
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    a = ap.parse_args(argv)
    res = {"folder": os.path.abspath(a.folder), "errors": [], "warnings": [], "checks": {}, "live": None, "zip": None}
    code = 0
    try:
        errs, warns, checks = validate_folder(a.folder, package_rules=not a.no_package_rules)
        res.update(errors=errs, warnings=warns, checks=checks)
        if (a.zip or a.live) and checks.get("winget") == "fail" and any(e.startswith("need exactly one") for e in errs):
            # no single installer manifest to compare against: validate_folder already reported that
            if a.zip:
                res["checks"]["zip"] = "skipped"
            a.zip = a.live = None
        if a.zip:
            sha, zerrs = check_zip(a.folder, a.zip)
            res["zip"] = {"path": os.path.abspath(a.zip), "sha256": sha.upper(), "ok": not zerrs}
            res["checks"]["zip"] = "fail" if zerrs else "pass"
            res["errors"] += zerrs
        if a.live:
            items = installers(a.folder).get("Installers") or []
            res["live"] = [live_status(str(x.get("InstallerUrl"))) for x in items]
            if a.require_live and any(x["state"] != "live" for x in res["live"]):
                res["errors"].append("InstallerUrl not live yet: %s" % ", ".join(
                    "%s (%s)" % (x["url"], x["state"]) for x in res["live"] if x["state"] != "live"))
            elif a.require_live:
                for x, st in zip(items, res["live"]):
                    want = str(x.get("InstallerSha256", "")).upper()
                    try:
                        got, n = live_sha256(st["url"])
                    except (urllib.error.URLError, OSError) as e:
                        res["errors"].append("could not download %s to check its sha256: %s"
                                             % (st["url"], getattr(e, "reason", e)))
                        continue
                    st.update(sha256=got, downloaded_bytes=n, sha256_ok=got == want)
                    if got != want:
                        res["errors"].append("live %s has sha256 %s (%d bytes), the manifest says %s"
                                             % (st["url"], got, n, want))
        code = 2 if res["errors"] else 0
    except Invalid as e:
        res["errors"].append(str(e))
        code = 2
    except OSError as e:
        res["errors"].append("%s: %s" % (type(e).__name__, e))
        code = 1
    res["ok"] = code == 0
    res["error"] = "; ".join(res["errors"]) or None
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        for w in res["warnings"]:
            print("warning: " + w)
        for e in res["errors"]:
            print("error: " + e, file=sys.stderr)
        for x in res["live"] or []:
            print("live: %s -> %s" % (x["url"], x["state"]))
        if code == 0:
            print("Manifest validation succeeded: %s (%s)" % (res["folder"], ", ".join(
                "%s %s" % kv for kv in sorted(res["checks"].items()))))
    return code


if __name__ == "__main__":
    sys.exit(main())
