#!/usr/bin/env python3
"""Build (or update in place) the LogicPacks apt repository as a folder of static files, signed by fingerprint.

    python3 install/distros/repo/build_apt_repo.py dist/logicpacks_1.1.0_all.deb -o site/apt \
        --fingerprint 0123...CDEF --base-url https://pkg.logicpacks.io/apt
    python3 install/distros/repo/build_apt_repo.py --sign-only -o site/apt --fingerprint 0123...CDEF   # re-sign only
    python3 install/distros/repo/build_apt_repo.py ... --no-sign          # local tests only ([trusted=yes])

Steps:
  1. copies the .debs into pool/main/l/logicpacks/ (what is already in the pool stays: older versions remain installable)
  2. apt-ftparchive (in a debian container, or --tool local) writes dists/<suite>/main/binary-{all,amd64,arm64}/Packages
     (+ .gz, .xz) from the whole pool, and the Release file (Origin/Label/Suite/Codename/Architectures/Components/Date,
     MD5Sum + SHA256), plus Acquire-By-Hash copies so a CDN that serves a half-updated folder never breaks apt update
  3. signs Release with the key given by its full fingerprint: InRelease (clearsigned) and Release.gpg (detached),
     then checks both with gpgv against the public keyring it exports next to them
  4. writes the client files for --base-url: logicpacks.list (one-line), logicpacks.sources (deb822), and the public key
     (logicpacks-archive-keyring.gpg binary, .asc armored, KEY-FINGERPRINT)

Nothing is uploaded and no key is made. Exit codes: 0 ok, 2 bad input / missing tool / key problem, 1 internal error.
With --json: one JSON object on stdout, errors included.
"""
import argparse
import email.utils
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import repokit  # noqa: E402
from repokit import KitError  # noqa: E402

ARCHES = ["all", "amd64", "arm64"]
DEFAULT_IMAGE = "debian:trixie-slim"
INDEX_NAMES = ["Packages", "Packages.gz", "Packages.xz"]
SIGNATURE_FILES = ["InRelease", "Release.gpg"]


def deb_name_ok(path):
    return re.fullmatch(r"[a-z0-9][a-z0-9.+-]*_[A-Za-z0-9.+:~-]+_(all|amd64|arm64)\.deb", os.path.basename(path)) is not None


def add_to_pool(debs, out, component="main"):
    """Copy the .debs into pool/<component>/<l>/<pkg>/. Refuses a different file under a name that is already there
    (a published version must never change under the same name: apt caches it by name + hash)."""
    added = []
    for deb in debs:
        if not os.path.isfile(deb):
            raise KitError("no such .deb: %s" % deb)
        base = os.path.basename(deb)
        if not deb_name_ok(deb):
            raise KitError("%s: want <package>_<version>_<arch>.deb" % base)
        pkg = base.split("_")[0]
        d = os.path.join(out, "pool", component, pkg[:4] if pkg.startswith("lib") else pkg[0], pkg)
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, base)
        if os.path.exists(dst):
            if sha256_file(dst) != sha256_file(deb):
                raise KitError("%s is already in the pool with different contents: bump the version instead" % base)
        else:
            shutil.copyfile(deb, dst + ".part")
            os.replace(dst + ".part", dst)
        added.append(os.path.relpath(dst, out))
    return added


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ftparchive_script(suite, component, codename, origin, label, description, arches=ARCHES, owner=""):
    """The shell that runs apt-ftparchive over /repo (the repo folder, mounted rw). Used in the container and by
    --tool local (with /repo replaced by the real folder)."""
    opts = " ".join("-o APT::FTPArchive::Release::%s=%s" % (k, shquote(v)) for k, v in [
        ("Origin", origin), ("Label", label), ("Suite", suite), ("Codename", codename),
        ("Architectures", " ".join(a for a in arches if a != "all")), ("Components", component),
        ("Description", description)])
    lines = ["cd \"$REPO\"", "D=dists/%s" % suite, "rm -f \"$D/Release\" \"$D/InRelease\" \"$D/Release.gpg\""]
    for arch in arches:
        b = "$D/%s/binary-%s" % (component, arch)
        lines += ["mkdir -p %s" % b,
                  "apt-ftparchive --arch %s packages pool/%s > %s/Packages.new" % (arch, component, b),
                  "mv %s/Packages.new %s/Packages" % (b, b),
                  "gzip -9nc %s/Packages > %s/Packages.gz" % (b, b),
                  "xz -9ec %s/Packages > %s/Packages.xz" % (b, b),
                  "printf 'Archive: %s\\nOrigin: %s\\nLabel: %s\\nComponent: %s\\nArchitecture: %s\\n' > %s/Release"
                  % (suite, origin, label, component, arch, b)]
    lines += ["apt-ftparchive %s release \"$D\" > \"$D/Release.new\"" % opts, "mv \"$D/Release.new\" \"$D/Release\""]
    if owner:
        lines.append("chown -R %s \"$REPO\"" % owner)
    return "\n".join(lines) + "\n"


def shquote(s):
    return "'" + str(s).replace("'", "'\"'\"'") + "'"


def run_ftparchive(out, tool, image, docker, script, log=None):
    if tool == "local":
        for t in ("apt-ftparchive", "gzip", "xz"):
            if not shutil.which(t):
                raise KitError("%s not found (--tool local needs apt-utils, gzip, xz; or use --tool docker)" % t)
        r = subprocess.run(["sh", "-ec", script], capture_output=True, text=True, env=dict(os.environ, REPO=os.path.abspath(out)),
                           timeout=1800)
        if log:
            log(r.stdout + r.stderr)
        if r.returncode:
            raise KitError("apt-ftparchive failed: %s" % (r.stdout + r.stderr).strip()[-1500:])
        return
    setup = ("export DEBIAN_FRONTEND=noninteractive\n"
             "command -v apt-ftparchive >/dev/null || { apt-get update -qq >/dev/null && "
             "apt-get install -y -qq --no-install-recommends apt-utils xz-utils >/dev/null; }\n")
    repokit.docker_run(docker, image, setup + script, [(out, "/repo", "rw")], env={"REPO": "/repo"},
                       name="lp-apt-repo-%d" % os.getpid(), log=log)


RELEASE_EXTRA = ("Valid-Until", "Acquire-By-Hash", "Signed-By")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9.-]*")               # suite, codename, component: also used in paths and the shell
TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+()-]*")      # origin, label, description: go into Release and printf


def check_names(suite, codename, component, origin, label, description):
    for what, v, rx in (("--suite", suite, NAME_RE), ("--codename", codename, NAME_RE), ("--component", component, NAME_RE),
                        ("origin", origin, TEXT_RE), ("label", label, TEXT_RE), ("description", description, TEXT_RE)):
        if v is not None and (not isinstance(v, str) or not rx.fullmatch(v) or len(v) > 200):
            raise KitError("bad %s %r (letters, digits and . - only%s)" % (what, v, "" if rx is NAME_RE else ", spaces, _ + ( )"))


def set_release_fields(text, fields, drop=()):
    """Release text with `fields` (ordered [(key, value)]) set just before MD5Sum:, replacing any earlier value of the same
    keys, and the keys in `drop` removed. Idempotent, so --sign-only can rewrite a Release that already has them."""
    head, sep, rest = text.partition("\nMD5Sum:")
    if not sep:
        raise KitError("Release without MD5Sum (is the pool empty?)")
    gone = set(drop) | {k for k, _ in fields}
    kept = [ln for ln in head.split("\n") if ln.split(":", 1)[0] not in gone]
    return "\n".join(kept).rstrip("\n") + "".join("\n%s: %s" % kv for kv in fields) + "\nMD5Sum:" + rest


def release_field(text, key):
    head = text.partition("\nMD5Sum:")[0]
    for ln in head.split("\n"):
        if ln.startswith(key + ":"):
            return ln.split(":", 1)[1].strip()
    return None


def valid_until_line(valid_days, now=None):
    return email.utils.formatdate((now if now is not None else time.time()) + valid_days * 86400, usegmt=True)


def finish_release(out, suite, signed_by=None, valid_days=None, by_hash=True, now=None):
    """Adds what apt-ftparchive does not write to dists/<suite>/Release: Acquire-By-Hash (+ the by-hash copies),
    Signed-By (the fingerprint clients must see on it; apt >= 2.3 enforces it), Valid-Until. Before signing."""
    path = os.path.join(out, "dists", suite, "Release")
    with open(path) as f:
        text = f.read()
    fields = []
    if valid_days:
        fields.append(("Valid-Until", valid_until_line(valid_days, now)))
    if by_hash:
        fields.append(("Acquire-By-Hash", "yes"))
    if signed_by:
        fields.append(("Signed-By", signed_by))
    text = set_release_fields(text, fields, drop=RELEASE_EXTRA)
    repokit.write(path, text)
    hashes = []
    if by_hash:
        hashes = write_by_hash(out, suite, text)
    return hashes


def refresh_release(out, suite, signed_by=None, signed_by_field=True, valid_days=None, now=None):
    """--sign-only: the indexes stay, but the fields that belong to the signature are brought up to date before signing:
    Signed-By names the new signer's primary (or goes, with --no-signed-by-field), Valid-Until moves with --valid-days
    (and Date with it, so Date < Valid-Until holds). Without --valid-days an existing Valid-Until is kept as it is, and a
    date already passed is refused (re-signing would not make the repo usable again)."""
    path = os.path.join(out, "dists", suite, "Release")
    if not os.path.isfile(path):
        raise KitError("%s has no dists/%s/Release (build the repo first)" % (out, suite))
    with open(path) as f:
        text = f.read()
    now = time.time() if now is None else now
    fields, drop = [], []
    if "\nMD5Sum:" not in text:
        raise KitError("dists/%s/Release has no MD5Sum (rebuild the repo)" % suite)
    if valid_days:
        head, _, rest = text.partition("\nMD5Sum:")
        head = "\n".join("Date: " + email.utils.formatdate(now, usegmt=True) if ln.startswith("Date:") else ln
                         for ln in head.split("\n"))
        text = head + "\nMD5Sum:" + rest
        fields.append(("Valid-Until", valid_until_line(valid_days, now)))
    else:
        old = release_field(text, "Valid-Until")
        if old:
            try:
                passed = email.utils.parsedate_to_datetime(old).timestamp() <= now
            except (TypeError, ValueError):
                raise KitError("Release has an unreadable Valid-Until %r: re-sign with --valid-days N" % old)
            if passed:
                raise KitError("Release is Valid-Until %s, already passed: re-sign with --valid-days N" % old)
    if signed_by and signed_by_field:
        fields.append(("Signed-By", signed_by))
    else:
        drop.append("Signed-By")
    text = set_release_fields(text, fields, drop=drop)
    repokit.write(path, text)
    return text


def write_by_hash(out, suite, release_text):
    """dists/<suite>/<comp>/binary-<arch>/by-hash/SHA256/<hash> for every index the Release lists. Old hashes stay
    (clients that fetched the previous Release can still get its indexes); prune_by_hash drops the old ones later."""
    d = os.path.join(out, "dists", suite)
    made = []
    in_sha = False
    for line in release_text.splitlines():
        if line.startswith("SHA256:"):
            in_sha = True
            continue
        if in_sha and not line.startswith(" "):
            in_sha = False
        if not in_sha:
            continue
        digest, _size, rel = line.split()
        if os.path.basename(rel) not in INDEX_NAMES:
            continue
        src = os.path.join(d, rel)
        bh = os.path.join(os.path.dirname(src), "by-hash", "SHA256")
        os.makedirs(bh, exist_ok=True)
        dst = os.path.join(bh, digest)
        if not os.path.exists(dst):
            shutil.copyfile(src, dst)
        made.append(os.path.relpath(dst, out))
    return made


def prune_by_hash(out, suite, keep, max_age_days=2, now=None):
    """Drop by-hash copies that the current Release does not list and that are older than max_age_days."""
    now = time.time() if now is None else now
    gone = []
    for dpath, _dirs, files in os.walk(os.path.join(out, "dists", suite)):
        if not dpath.endswith(os.path.join("by-hash", "SHA256")):
            continue
        for fn in files:
            p = os.path.join(dpath, fn)
            if os.path.relpath(p, out) in keep:
                continue
            if now - os.path.getmtime(p) > max_age_days * 86400:
                os.remove(p)
                gone.append(os.path.relpath(p, out))
    return gone


def sign(out, suite, gpg, signer):
    d = os.path.join(out, "dists", suite)
    release = os.path.join(d, "Release")
    if not os.path.isfile(release):
        raise KitError("%s has no dists/%s/Release (build the repo first)" % (out, suite))
    with open(release) as f:
        field = release_field(f.read(), "Signed-By")
    if field and not signed_by_matches(field, signer):
        raise KitError("Release says Signed-By: %s but the signer is %s (primary %s): clients would refuse it"
                       % (field, signer["fpr"], signer["primary_fpr"]))
    gpg.clearsign(signer, release, os.path.join(d, "InRelease"))
    gpg.detach_sign(signer, release, os.path.join(d, "Release.gpg"), armor=True)
    write_keys(out, gpg, signer)
    keyring = os.path.join(out, repokit.APT_KEYRING)
    got1 = gpg.verify(keyring, os.path.join(d, "InRelease"))
    got2 = gpg.verify(keyring, os.path.join(d, "Release.gpg"), release)
    if got1 != signer["fpr"] or got2 != signer["fpr"]:
        raise KitError("signed by %s / %s, expected %s" % (got1, got2, signer["fpr"]))
    return got1


def signed_by_matches(field, signer):
    """Release's Signed-By is a comma-separated list of fingerprints (a trailing ! pins a subkey)."""
    for part in field.split(","):
        try:
            f = repokit.normalize_fingerprint(part.strip())
        except KitError:
            continue
        if f in (signer["primary_fpr"], signer["fpr"]):
            return True
    return False


def write_keys(out, gpg, signer):
    repokit.write(os.path.join(out, repokit.APT_KEYRING), gpg.export_public(signer["primary_fpr"]))
    repokit.write(os.path.join(out, repokit.APT_KEYRING_ASC), gpg.export_public(signer["primary_fpr"], armor=True))
    repokit.write(os.path.join(out, repokit.FINGERPRINT_FILE), signer["primary_fpr"] + "\n")


def write_client_files(out, base_url, suite, component, signed):
    if signed:
        repokit.write(os.path.join(out, "logicpacks.list"), repokit.apt_list_line(base_url, suite, component))
        repokit.write(os.path.join(out, "logicpacks.sources"), repokit.apt_sources(base_url, suite, component))
    else:
        repokit.write(os.path.join(out, "logicpacks.list"),
                      "deb [trusted=yes] %s %s %s\n" % (base_url.rstrip("/"), suite, component))
        for stale in ("logicpacks.sources",):
            p = os.path.join(out, stale)
            if os.path.exists(p):
                os.remove(p)
    return ["logicpacks.list"] + (["logicpacks.sources"] if signed else [])


def packages_in(out, suite, component="main"):
    """[(package, version, arch)] from binary-all/Packages (what apt will see)."""
    p = os.path.join(out, "dists", suite, component, "binary-all", "Packages")
    res, cur = [], {}
    if not os.path.isfile(p):
        return res
    with open(p) as f:
        for line in f.read().splitlines() + [""]:
            if not line.strip():
                if cur:
                    res.append((cur.get("Package"), cur.get("Version"), cur.get("Architecture")))
                cur = {}
            elif not line.startswith(" ") and ":" in line:
                k, v = line.split(":", 1)
                cur[k] = v.strip()
    return res


def build(debs, out, fingerprint=None, gnupghome=None, no_sign=False, sign_only=False, base_url=None, suite="stable",
          codename=None, component="main", origin="LogicPacks", label="LogicPacks",
          description="LogicPacks lpc packages", tool="auto", image=DEFAULT_IMAGE, docker="docker", valid_days=None,
          signed_by_field=True, by_hash=True, log=None):
    check_names(suite, codename, component, origin, label, description)
    if valid_days is not None and (not isinstance(valid_days, int) or valid_days < 1 or valid_days > 3650):
        raise KitError("--valid-days must be 1..3650, got %r" % (valid_days,))
    fpr, home = repokit.resolve_key_args(fingerprint, gnupghome, no_sign)
    gpg = repokit.Gpg(home)
    signer = gpg.pick_signer(fpr) if fpr else None   # check the key BEFORE spending time on indexes
    if tool == "auto":
        tool = "local" if shutil.which("apt-ftparchive") else "docker"
    os.makedirs(out, exist_ok=True)
    added, by_hash_files = [], []
    if sign_only:
        if debs:
            raise KitError("--sign-only takes no .deb files")
        if not signer:
            raise KitError("--sign-only needs --fingerprint")
        refresh_release(out, suite, signed_by=signer["primary_fpr"], signed_by_field=signed_by_field, valid_days=valid_days)
    else:
        if not debs and not os.path.isdir(os.path.join(out, "pool")):
            raise KitError("no .deb given and %s has no pool/ yet" % out)
        added = add_to_pool(debs, out, component)
        script = ftparchive_script(suite, component, codename or suite, origin, label, description,
                                   owner=repokit.owner_ids() if tool == "docker" else "")
        run_ftparchive(out, tool, image, docker, script, log=log)
        by_hash_files = finish_release(out, suite, signed_by=signer["primary_fpr"] if (signer and signed_by_field) else None,
                                       valid_days=valid_days, by_hash=by_hash)
        prune_by_hash(out, suite, set(by_hash_files))
    signed_with = None
    if signer:
        signed_with = sign(out, suite, gpg, signer)
    else:
        d = os.path.join(out, "dists", suite)
        for fn in SIGNATURE_FILES:   # never leave an old signature over new, unsigned indexes
            if os.path.exists(os.path.join(d, fn)):
                os.remove(os.path.join(d, fn))
    client = write_client_files(out, base_url or repokit.DEFAULT_BASE_URL + "/apt", suite, component, bool(signer))
    repokit.make_readable(out)
    return {"ok": True, "repo": os.path.abspath(out), "suite": suite, "component": component, "tool": tool,
            "added": added, "packages": [{"package": p, "version": v, "arch": a} for p, v, a in packages_in(out, suite, component)],
            "signed": bool(signer), "signing_key": signed_with, "primary_fingerprint": signer["primary_fpr"] if signer else None,
            "client_files": client, "by_hash": len(by_hash_files), "base_url": base_url}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build/update the LogicPacks apt repo (static files), signed by fingerprint.")
    ap.add_argument("debs", nargs="*", help=".deb files to add (the pool keeps what it already has)")
    ap.add_argument("-o", "--out", required=True, help="repo folder (the apt/ part of the static site)")
    ap.add_argument("--fingerprint", help="full fingerprint of the signing key or its signing subkey (or $%s)" % repokit.ENV_FPR)
    ap.add_argument("--gnupghome", help="gpg home that holds the key (or $%s; default: gpg's own)" % repokit.ENV_GNUPGHOME)
    ap.add_argument("--no-sign", action="store_true", help="unsigned (local tests only)")
    ap.add_argument("--sign-only", action="store_true", help="only (re)sign the existing Release and rewrite the key files")
    ap.add_argument("--base-url", help="URL the apt/ folder is served at, for the client files (default %s/apt)" % repokit.DEFAULT_BASE_URL)
    ap.add_argument("--suite", default="stable")
    ap.add_argument("--codename", help="default: the suite")
    ap.add_argument("--component", default="main")
    ap.add_argument("--valid-days", type=int, help="write Valid-Until (clients refuse the repo after it: re-sign before)")
    ap.add_argument("--no-signed-by-field", action="store_true", help="leave the Signed-By field out of Release")
    ap.add_argument("--no-by-hash", action="store_true", help="no Acquire-By-Hash copies")
    ap.add_argument("--tool", choices=["auto", "docker", "local"], default="auto",
                    help="where apt-ftparchive runs (auto: local when installed, else docker)")
    ap.add_argument("--image", default=DEFAULT_IMAGE, help="container image for --tool docker (default %s)" % DEFAULT_IMAGE)
    ap.add_argument("--docker", default="docker")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        res = build(a.debs, a.out, a.fingerprint, a.gnupghome, a.no_sign, a.sign_only, a.base_url, a.suite, a.codename,
                    a.component, tool=a.tool, image=a.image, docker=a.docker, valid_days=a.valid_days,
                    signed_by_field=not a.no_signed_by_field, by_hash=not a.no_by_hash)
    except KitError as e:
        return _fail(a, str(e), 2)
    except Exception as e:   # OSError (unwritable -o, full disk), gpg surprises: still one JSON object, exit 1
        if os.environ.get("LP_REPO_DEBUG"):
            raise
        return _fail(a, "internal error: %s: %s" % (type(e).__name__, e), 1)
    if a.json:
        print(json.dumps(res))
    else:
        print("apt repo %s: %s" % (res["repo"], ", ".join("%s %s" % (p["package"], p["version"]) for p in res["packages"]) or "empty"))
        print("signed by %s (primary %s)" % (res["signing_key"], res["primary_fingerprint"]) if res["signed"]
              else "UNSIGNED: clients need [trusted=yes] (tests only)")
    return 0


def _fail(a, msg, code):
    if a.json:
        print(json.dumps({"ok": False, "error": msg, "exit_code": code}))
    else:
        print("build_apt_repo: " + msg, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
