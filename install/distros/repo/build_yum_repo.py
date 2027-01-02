#!/usr/bin/env python3
"""Build (or update in place) the LogicPacks yum/dnf repository as a folder of static files, signed by fingerprint.

    python3 install/distros/repo/build_yum_repo.py dist-rpm/logicpacks-1.1.0-1.fc43.noarch.rpm -o site/rpm \
        --fingerprint 0123...CDEF --gnupghome ~/.gnupg --base-url https://pkg.logicpacks.io/rpm
    python3 install/distros/repo/build_yum_repo.py --sign-only -o site/rpm --fingerprint 0123...CDEF
    python3 install/distros/repo/build_yum_repo.py ... --no-sign           # local tests only (gpgcheck=0)

Steps:
  1. copies the .rpms into packages/ (what is already there stays: older versions remain installable)
  2. in a fedora container (or --tool local): rpmsign --addsign each new package with the key (unless --no-sign-rpms),
     rpm -K every package against the exported public key, then createrepo_c (gz metadata, readable by dnf 4/5, yum
     and zypper; unique file names, the 2 previous metadata sets kept so a CDN mid-update never breaks a client)
  3. signs repodata/repomd.xml on this machine: repomd.xml.asc (armored, detached; dnf repo_gpgcheck=1) and
     repomd.xml.key, checked with gpgv before it returns
  4. writes logicpacks.repo for --base-url (gpgcheck=1, repo_gpgcheck=1, gpgkey=...), RPM-GPG-KEY-logicpacks, KEY-FINGERPRINT

The container signs packages from a private copy of the gpg home, which is mounted read-only (the caller's home is
never written to). Nothing is uploaded and no
key is made. Exit codes: 0 ok, 2 bad input / missing tool / key problem, 1 internal error. --json: one JSON object.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import repokit  # noqa: E402
from repokit import KitError  # noqa: E402

DEFAULT_IMAGE = "fedora:43"
PKG_DIR = "packages"
RETAIN_OLD_MD = 2
RPM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*-[^-/]+-[^-/]+\.(noarch|x86_64|aarch64)\.rpm")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rpm_body_digest(path):
    """sha256 of an rpm without its lead and signature header: the main header + payload, which rpmsign never changes
    (the signatures cover them). So the unsigned build and the copy we signed in place give the same digest, while a
    rebuilt package with the same name does not. None when the file does not parse as an rpm."""
    try:
        with open(path, "rb") as f:
            lead = f.read(96)
            if len(lead) != 96 or lead[:4] != b"\xed\xab\xee\xdb":
                return None
            intro = f.read(16)
            if len(intro) != 16 or intro[:3] != b"\x8e\xad\xe8":
                return None
            nindex = int.from_bytes(intro[8:12], "big")
            hsize = int.from_bytes(intro[12:16], "big")
            if nindex > 100000 or hsize > (64 << 20):
                return None
            size = 16 * nindex + hsize
            f.seek(96 + 16 + size + (-size % 8))   # the signature header is padded to 8 bytes
            h = hashlib.sha256()
            n = 0
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
                n += len(chunk)
            return h.hexdigest() if n else None
    except OSError:
        return None


def same_package(existing, new):
    if sha256_file(existing) == sha256_file(new):
        return True
    a, b = rpm_body_digest(existing), rpm_body_digest(new)
    return a is not None and a == b


def add_packages(rpms, out):
    """Copy into packages/. A name that is already there must be the same package: the same bytes, or the same header
    and payload (the unsigned build of a package we signed in place: the signed copy stays). Anything else is refused,
    like the apt builder does: a published name never changes its contents (bump the release instead)."""
    d = os.path.join(out, PKG_DIR)
    os.makedirs(d, exist_ok=True)
    added, kept = [], []
    for rpm in rpms:   # check the whole batch first: a refusal leaves packages/ as it was
        dst = os.path.join(d, os.path.basename(rpm))
        if os.path.isfile(rpm) and os.path.exists(dst) and not same_package(dst, rpm):
            raise KitError("%s is already in %s/ with different contents: bump the version or release instead"
                           % (os.path.basename(rpm), PKG_DIR))
    for rpm in rpms:
        if not os.path.isfile(rpm):
            raise KitError("no such .rpm: %s" % rpm)
        base = os.path.basename(rpm)
        if not RPM_NAME.fullmatch(base):
            raise KitError("%s: want <name>-<version>-<release>.<arch>.rpm" % base)
        with open(rpm, "rb") as f:
            if f.read(4) != b"\xed\xab\xee\xdb":
                raise KitError("%s is not an rpm file" % base)
        dst = os.path.join(d, base)
        if os.path.exists(dst):
            if not same_package(dst, rpm):
                raise KitError("%s is already in %s/ with different contents: bump the version or release instead"
                               % (base, PKG_DIR))
            kept.append(PKG_DIR + "/" + base)
            continue
        shutil.copyfile(rpm, dst + ".part")
        os.replace(dst + ".part", dst)
        added.append(PKG_DIR + "/" + base)
    return added, kept


GNUPG_RO = "/gnupg-ro"          # the caller's gpg home, mounted read-only
GNUPG_WORK = "/tmp/lp-gnupg"     # a private copy inside the container (gone with it): gpg writes its agent socket,
                                 # locks and random_seed here, never into the caller's home


def container_script(sign_names, local_user, check_sigs, owner="", tool="docker"):
    """Shell run with /repo (rw), the exported public key at /repo/.lp-rpmkey.asc and, when signing in docker, the gpg
    home read-only at /gnupg-ro: it is copied (regular files only: no sockets or locks) into a folder of the container
    and gpg runs there, so nothing in the caller's ~/.gnupg is created, changed or handed to root."""
    lines = []
    if tool == "docker":
        pkgs = "createrepo_c" + (" rpm-sign gnupg2 findutils" if sign_names or check_sigs else "")
        lines.append("dnf -y -q install %s >/dev/null" % pkgs)
        if sign_names:
            lines += ["mkdir -m 700 %s" % GNUPG_WORK,
                      "(cd %s && find . -type d -exec mkdir -p -m 700 '%s/{}' ';' && "
                      "find . -type f ! -name '*.lock' ! -name '.#lk*' ! -name 'random_seed' -exec cp '{}' '%s/{}' ';')"
                      % (GNUPG_RO, GNUPG_WORK, GNUPG_WORK),
                      "chmod -R go-rwx %s" % GNUPG_WORK,
                      "export GNUPGHOME=%s" % GNUPG_WORK]
    lines.append("cd \"$REPO\"")
    for n in sign_names:
        lines.append("rpmsign --define \"_gpg_path $GNUPGHOME\" --define %s --addsign %s >/dev/null"
                     % (shquote("_gpg_name " + local_user), shquote(PKG_DIR + "/" + n)))
    if check_sigs:
        lines += ["export RPMDB=$(mktemp -d)",
                  "rpm --dbpath \"$RPMDB\" --initdb",
                  "rpm --dbpath \"$RPMDB\" --import .lp-rpmkey.asc",
                  "for p in %s/*.rpm; do out=$(rpm --dbpath \"$RPMDB\" -Kv \"$p\" 2>&1) || { echo \"$out\"; echo \"BADSIG $p\"; exit 3; }; "
                  "echo \"$out\" | grep -qi 'signature.*OK' || { echo \"$out\"; echo \"UNSIGNED $p\"; exit 3; }; "
                  "echo \"SIGOK $p\"; done" % PKG_DIR,
                  "rm -rf \"$RPMDB\""]
    lines += ["rm -f repodata/repomd.xml.asc repodata/repomd.xml.key",
              "createrepo_c --quiet --general-compress-type=gz --checksum sha256 --retain-old-md %d ." % RETAIN_OLD_MD]
    if owner:
        lines.append("chown -R %s \"$REPO\"" % owner)
    return "set -e\n" + "\n".join(lines) + "\n"


def shquote(s):
    return "'" + str(s).replace("'", "'\"'\"'") + "'"


def run_container(out, script, tool, image, docker, gnupghome, log=None):
    if tool == "local":
        need = ["createrepo_c"] + (["rpmsign"] if "rpmsign" in script else []) + (["rpm"] if "rpm " in script else [])
        for t in need:
            if not shutil.which(t):
                raise KitError("%s not found (--tool local needs createrepo_c and rpm-sign; or --tool docker)" % t)
        env = dict(os.environ, REPO=os.path.abspath(out))
        if gnupghome:
            env["GNUPGHOME"] = gnupghome
        r = subprocess.run(["sh", "-ec", script], capture_output=True, text=True, env=env, timeout=1800)
        text = r.stdout + r.stderr
        if log:
            log(text)
        if r.returncode:
            raise KitError("createrepo/rpmsign failed: %s" % text.strip()[-1500:])
        return text
    mounts = [(out, "/repo", "rw")]
    env = {"REPO": "/repo"}
    if gnupghome:
        if not os.path.isdir(gnupghome):
            raise KitError("gpg home %s not found" % gnupghome)
        mounts.append((gnupghome, GNUPG_RO, "ro"))
    if "rpmsign" in script:
        if not gnupghome:
            raise KitError("package signing needs the gpg home")
        script += "gpgconf --kill gpg-agent >/dev/null 2>&1 || true\n"
    return repokit.docker_run(docker, image, script, mounts, env=env, name="lp-yum-repo-%d" % os.getpid(), log=log)


def default_gnupghome(home):
    """The folder gpg uses: --gnupghome, else $GNUPGHOME, else ~/.gnupg (needed to mount it into the container)."""
    if home:
        return os.path.abspath(home)
    if os.environ.get("GNUPGHOME"):
        return os.path.abspath(os.environ["GNUPGHOME"])
    return os.path.join(os.path.expanduser("~"), ".gnupg")


def repomd_info(out):
    """{"revision", "types": {type: href}} from repodata/repomd.xml."""
    p = os.path.join(out, "repodata", "repomd.xml")
    if not os.path.isfile(p):
        return {}
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    root = ET.parse(p).getroot()
    rev = root.find("r:revision", ns)
    types = {}
    for d in root.findall("r:data", ns):
        loc = d.find("r:location", ns)
        types[d.get("type")] = loc.get("href") if loc is not None else None
    return {"revision": rev.text if rev is not None else None, "types": types}


def sign_metadata(out, gpg, signer):
    md = os.path.join(out, "repodata", "repomd.xml")
    if not os.path.isfile(md):
        raise KitError("%s has no repodata/repomd.xml (build the repo first)" % out)
    asc = md + ".asc"
    gpg.detach_sign(signer, md, asc, armor=True)
    pub_armor = gpg.export_public(signer["primary_fpr"], armor=True)
    repokit.write(md + ".key", pub_armor)
    repokit.write(os.path.join(out, repokit.RPM_KEY), pub_armor)
    repokit.write(os.path.join(out, repokit.FINGERPRINT_FILE), signer["primary_fpr"] + "\n")
    tmp = tempfile.mkdtemp(prefix="lp-yum-keyring-")
    try:
        kr = os.path.join(tmp, "k.gpg")
        with open(kr, "wb") as f:
            f.write(gpg.export_public(signer["primary_fpr"]))
        got = gpg.verify(kr, asc, md)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if got != signer["fpr"]:
        raise KitError("repomd.xml signed by %s, expected %s" % (got, signer["fpr"]))
    return got


def build(rpms, out, fingerprint=None, gnupghome=None, no_sign=False, sign_only=False, sign_rpms=True, rpm_fingerprint=None,
          base_url=None, key_url=None, tool="auto", image=DEFAULT_IMAGE, docker="docker", log=None, publish_rpm_key=True):
    """publish_rpm_key=False (tests only: the badpkg case) leaves the --rpm-fingerprint key out of the published key
    files, so clients see packages signed by a key the repo does not vouch for."""
    fpr, home = repokit.resolve_key_args(fingerprint, gnupghome, no_sign)
    gpg = repokit.Gpg(home)
    signer = gpg.pick_signer(fpr) if fpr else None
    rpm_signer = None
    if signer and sign_rpms:
        rpm_signer = gpg.pick_signer(rpm_fingerprint) if rpm_fingerprint else signer
    elif rpm_fingerprint:
        raise KitError("--rpm-fingerprint needs a signed repo and package signing")
    if tool == "auto":
        tool = "local" if shutil.which("createrepo_c") else "docker"
    os.makedirs(out, exist_ok=True)
    added, kept, sig_lines = [], [], []
    if sign_only:
        if rpms:
            raise KitError("--sign-only takes no .rpm files")
        if not signer:
            raise KitError("--sign-only needs --fingerprint")
    else:
        if not rpms and not os.path.isdir(os.path.join(out, PKG_DIR)):
            raise KitError("no .rpm given and %s has no %s/ yet" % (out, PKG_DIR))
        added, kept = add_packages(rpms, out)
        keyfile = os.path.join(out, ".lp-rpmkey.asc")
        try:
            if rpm_signer:
                repokit.write(keyfile, gpg.export_public(rpm_signer["primary_fpr"], armor=True))
            script = container_script([os.path.basename(p) for p in added] if rpm_signer else [],
                                      rpm_signer["local_user"] if rpm_signer else "", bool(rpm_signer),
                                      owner=repokit.owner_ids() if tool == "docker" else "", tool=tool)
            text = run_container(out, script, tool, image, docker, default_gnupghome(home) if rpm_signer else None, log=log)
            sig_lines = [ln.split(" ", 1)[1] for ln in text.splitlines() if ln.startswith("SIGOK ")]
        except KitError as e:
            for p in added:   # a failed run leaves no half-signed new package in the pool
                fp = os.path.join(out, p)
                if os.path.exists(fp):
                    os.remove(fp)
            if "BADSIG" in str(e) or "UNSIGNED" in str(e):
                raise KitError("package signature check failed (every package must be signed by %s): %s"
                               % (rpm_signer["primary_fpr"], str(e)[-600:]))
            raise
        finally:
            if os.path.exists(keyfile):
                os.remove(keyfile)
    signed_with = sign_metadata(out, gpg, signer) if signer else None
    if not signer:
        for fn in ("repomd.xml.asc", "repomd.xml.key"):
            p = os.path.join(out, "repodata", fn)
            if os.path.exists(p):
                os.remove(p)
    base = base_url or repokit.DEFAULT_BASE_URL + "/rpm"
    pkg_key = os.path.join(out, repokit.RPM_PKG_KEY)
    extra_keys = []
    if sign_only and signer and os.path.exists(pkg_key):
        extra_keys = [base.rstrip("/") + "/" + repokit.RPM_PKG_KEY]   # packages are untouched: their key stays published
    elif rpm_signer and publish_rpm_key and rpm_signer["primary_fpr"] != signer["primary_fpr"]:
        # packages signed by another key (rotation): clients with gpgcheck=1 need that key too, or every package fails
        repokit.write(pkg_key, gpg.export_public(rpm_signer["primary_fpr"], armor=True))
        extra_keys = [base.rstrip("/") + "/" + repokit.RPM_PKG_KEY]
    elif os.path.exists(pkg_key):
        os.remove(pkg_key)
    if signer:
        repo_text = repokit.yum_repo_file(base, key_url, pkg_gpgcheck=bool(rpm_signer),
                                          extra_key_urls=extra_keys)
    else:
        repo_text = "[logicpacks]\nname=LogicPacks (UNSIGNED: tests only)\nbaseurl=%s\nenabled=1\ngpgcheck=0\nrepo_gpgcheck=0\n" % base.rstrip("/")
    repokit.write(os.path.join(out, "logicpacks.repo"), repo_text)
    repokit.make_readable(out)
    info = repomd_info(out)
    return {"ok": True, "repo": os.path.abspath(out), "tool": tool, "added": added, "already_there": kept,
            "packages": sorted(fn for fn in os.listdir(os.path.join(out, PKG_DIR)) if fn.endswith(".rpm"))
            if os.path.isdir(os.path.join(out, PKG_DIR)) else [],
            "signed": bool(signer), "signing_key": signed_with, "primary_fingerprint": signer["primary_fpr"] if signer else None,
            "rpms_signed_by": rpm_signer["fpr"] if rpm_signer else None, "extra_key_files": [u.rsplit("/", 1)[1] for u in extra_keys], "rpm_signatures_ok": sig_lines,
            "repomd_revision": info.get("revision"), "client_files": ["logicpacks.repo"], "base_url": base_url}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build/update the LogicPacks yum/dnf repo (static files), signed by fingerprint.")
    ap.add_argument("rpms", nargs="*", help=".rpm files to add (packages/ keeps what it already has)")
    ap.add_argument("-o", "--out", required=True, help="repo folder (the rpm/ part of the static site)")
    ap.add_argument("--fingerprint", help="full fingerprint of the signing key or its signing subkey (or $%s)" % repokit.ENV_FPR)
    ap.add_argument("--gnupghome", help="gpg home that holds the key (or $%s; default: gpg's own)" % repokit.ENV_GNUPGHOME)
    ap.add_argument("--no-sign", action="store_true", help="unsigned (local tests only)")
    ap.add_argument("--sign-only", action="store_true", help="only (re)sign repodata/repomd.xml and rewrite the key files")
    ap.add_argument("--no-sign-rpms", action="store_true", help="sign the metadata only (the .repo file then says gpgcheck=0)")
    ap.add_argument("--rpm-fingerprint", help="sign packages with this key instead (key rotation): it is published too, as %s, and listed in "
                         "logicpacks.repo's gpgkey=" % repokit.RPM_PKG_KEY)
    ap.add_argument("--base-url", help="URL the rpm/ folder is served at (default %s/rpm)" % repokit.DEFAULT_BASE_URL)
    ap.add_argument("--key-url", help="gpgkey= URL in logicpacks.repo (default <base-url>/%s)" % repokit.RPM_KEY)
    ap.add_argument("--tool", choices=["auto", "docker", "local"], default="auto",
                    help="where createrepo_c/rpmsign run (auto: local when installed, else docker)")
    ap.add_argument("--image", default=DEFAULT_IMAGE)
    ap.add_argument("--docker", default="docker")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        res = build(a.rpms, a.out, a.fingerprint, a.gnupghome, a.no_sign, a.sign_only, not a.no_sign_rpms,
                    a.rpm_fingerprint, a.base_url, a.key_url, a.tool, a.image, a.docker)
    except KitError as e:
        return _fail(a, str(e), 2)
    except Exception as e:   # OSError (unwritable -o, full disk), a broken repomd.xml, gpg surprises: still JSON, exit 1
        if os.environ.get("LP_REPO_DEBUG"):
            raise
        return _fail(a, "internal error: %s: %s" % (type(e).__name__, e), 1)
    if a.json:
        print(json.dumps(res))
    else:
        print("yum repo %s: %s" % (res["repo"], ", ".join(res["packages"]) or "empty"))
        print("metadata signed by %s, packages by %s" % (res["signing_key"], res["rpms_signed_by"] or "nobody (gpgcheck=0)")
              if res["signed"] else "UNSIGNED: gpgcheck=0 (tests only)")
    return 0


def _fail(a, msg, code):
    if a.json:
        print(json.dumps({"ok": False, "error": msg, "exit_code": code}))
    else:
        print("build_yum_repo: " + msg, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
