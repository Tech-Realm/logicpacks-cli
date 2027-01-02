#!/usr/bin/env python3
"""End to end: the logicpacks .deb from a local apt repo, installed for real in clean Debian/Ubuntu containers.

    python3 install/distros/deb/apt_e2e.py --wheel dist/logicpacks-1.0.47-py3-none-any.whl --json
    python3 install/distros/deb/apt_e2e.py --image ubuntu:24.04=ok --image ubuntu:22.04=refuse
    python3 install/distros/deb/apt_e2e.py --build-only -o build/apt-e2e      # repo only, no docker

What it does:
  1. builds the wheel of this checkout (or takes --wheel), and a second copy of it with the version bumped to <ver>.post1
  2. build_deb.py -> two .debs; make_apt_repo.py -> one local repo holding both
  3. signs the repo's Release with a throwaway gpg key made for this run (InRelease, Release.gpg, public keyring), the way
     the README tells the release lead to; the clients use it with signed-by, not [trusted=yes]. --no-sign skips it.
  4. per image: `docker run --rm` a fresh container with the repo mounted read-only and apt_e2e_in.sh, which installs the
     package with apt-get, runs lpc / logicpacks for real as a plain user (offline: the LogicPacks API may not answer),
     upgrades to the .post1 build, removes and purges it. Images marked `refuse` (python3-cryptography < 41: Debian 12,
     Ubuntu 22.04) must make apt refuse the package. `badsig` runs against a copy of the repo whose InRelease was changed
     after signing: apt must reject the repo (proves signed-by is enforced, not just accepted).

Nothing is published or signed with a real key. Needs docker (and gpg for signing) on the machine that runs it; the
containers need network access to their distro mirrors (python3, python3-cryptography).
Exit codes: 0 every image as expected, 1 an image failed, 2 bad input (no wheel, no docker, no gpg).
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
IN_SCRIPT = os.path.join(HERE, "apt_e2e_in.sh")
sys.path.insert(0, HERE)
import build_deb  # noqa: E402
import make_apt_repo  # noqa: E402

# image -> what apt must do. badsig: the same repo with its InRelease changed after signing: apt must reject it.
# image -> what apt must do. ok: python3-cryptography >= 41 (Debian 13, Ubuntu 24.04+). refuse: older (Debian 12 38.0.4,
# Ubuntu 22.04 3.4.8), apt must stop on the unmet Depends instead of installing a broken lpc.
DEFAULT_IMAGES = [
    ("debian:trixie-slim", "ok"),
    ("ubuntu:24.04", "ok"),
    ("debian:bookworm-slim", "refuse"),
    ("ubuntu:22.04", "refuse"),
    ("debian:trixie-slim", "badsig"),
]
KEYRING = "logicpacks-archive-keyring.gpg"


class E2EError(Exception):
    pass


def lp_version(root=ROOT):
    with open(os.path.join(root, "lp", "__init__.py")) as f:
        return re.search(r'__version__\s*=\s*"([^"]+)"', f.read()).group(1)


def build_wheel(out, root=ROOT):
    """A fresh wheel of this checkout: uv build, else python -m build, else pip wheel. Returns its path."""
    want = os.path.join(out, "logicpacks-%s-py3-none-any.whl" % lp_version(root))
    tries = []
    if shutil.which("uv"):
        tries.append([shutil.which("uv"), "build", "--wheel", "-q", "-o", out, root])
    tries.append([sys.executable, "-m", "build", "--wheel", "--outdir", out, root])
    tries.append([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", out, root])
    os.makedirs(out, exist_ok=True)
    errors = []
    for cmd in tries:
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=out, timeout=900)
        if r.returncode == 0 and os.path.isfile(want):
            return want
        errors.append("%s: rc %s %s" % (" ".join(cmd[:3]), r.returncode, (r.stderr or "").strip()[-200:]))
    raise E2EError("could not build the wheel:\n  " + "\n  ".join(errors))


def _record_line(name, data):
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return "%s,sha256=%s,%d" % (name, digest, len(data))


def bump_wheel(src, out_dir, new_version):
    """A copy of the logicpacks wheel `src` whose version is `new_version`: METADATA, the .dist-info folder name,
    lp/__init__.py's __version__ (what `lpc --version` prints) and a fresh RECORD. Returns the new wheel's path."""
    with zipfile.ZipFile(src) as zin:
        names = zin.namelist()
        infos = sorted({n.split("/")[0] for n in names if n.split("/")[0].endswith(".dist-info")})
        if len(infos) != 1:
            raise E2EError("%s: expected one .dist-info folder" % src)
        old_info = infos[0]
        name, old_version = old_info[: -len(".dist-info")].rsplit("-", 1)
        new_info = "%s-%s.dist-info" % (name, new_version)
        files = []
        for zi in zin.infolist():
            n = zi.filename
            if n.endswith("/") or n == old_info + "/RECORD":
                continue
            data = zin.read(zi)
            if n == old_info + "/METADATA":
                data, count = re.subn(rb"(?m)^Version: .*$", b"Version: " + new_version.encode(), data, count=1)
                if not count:
                    raise E2EError("%s: METADATA has no Version line" % src)
            elif n == "lp/__init__.py":
                data, count = re.subn(rb'__version__\s*=\s*"[^"]*"', b'__version__ = "' + new_version.encode() + b'"', data, count=1)
                if not count:
                    raise E2EError("%s: lp/__init__.py has no __version__" % src)
            if n.startswith(old_info + "/"):
                n = new_info + n[len(old_info):]
            files.append((n, data, zi.external_attr, zi.date_time))
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "%s-%s-py3-none-any.whl" % (name, new_version))
    record = "\n".join([_record_line(n, d) for n, d, _, _ in files] + [new_info + "/RECORD,,"]) + "\n"
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for n, data, attr, dt in files + [(new_info + "/RECORD", record.encode(), 0o644 << 16, files[0][3])]:
            zi = zipfile.ZipInfo(n, date_time=dt)
            zi.external_attr = attr
            zi.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(zi, data)
    return dst


def sign_repo(repo, gpg="gpg", suite="stable"):
    """Sign dists/<suite>/Release with a throwaway key made for this run (never a real one): InRelease, Release.gpg and
    <repo>/logicpacks-archive-keyring.gpg (public key, binary). The key's home folder is deleted afterwards."""
    if not shutil.which(gpg):
        raise E2EError("gpg not found (needed to sign the test repo; --no-sign skips signing)")
    home = tempfile.mkdtemp(prefix="lp-apt-e2e-gpg-")
    env = dict(os.environ, GNUPGHOME=home)
    dist = os.path.join(repo, "dists", suite)

    def g(*args):
        r = subprocess.run([gpg, "--batch", "--yes", "--pinentry-mode", "loopback", "--passphrase", ""] + list(args),
                           capture_output=True, env=env, timeout=120)
        if r.returncode:
            raise E2EError("gpg %s failed: %s" % (args[0], r.stderr.decode(errors="replace").strip()[-300:]))
        return r.stdout

    try:
        g("--quick-generate-key", "LogicPacks apt e2e (throwaway) <apt-e2e@invalid>", "ed25519", "sign", "1d")
        g("--clearsign", "-o", os.path.join(dist, "InRelease"), os.path.join(dist, "Release"))
        g("--detach-sign", "--armor", "-o", os.path.join(dist, "Release.gpg"), os.path.join(dist, "Release"))
        key = g("--export")
        if not key:
            raise E2EError("gpg exported no public key")
        with open(os.path.join(repo, KEYRING), "wb") as f:
            f.write(key)
    finally:
        subprocess.run(["gpgconf", "--homedir", home, "--kill", "all"], capture_output=True, env=env) if shutil.which("gpgconf") else None
        shutil.rmtree(home, ignore_errors=True)
    return os.path.join(repo, KEYRING)


def tamper_copy(repo, dest, suite="stable"):
    """A copy of the signed repo whose InRelease text was changed after signing (the signature no longer matches)."""
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.copytree(repo, dest)
    path = os.path.join(dest, "dists", suite, "InRelease")
    with open(path, newline="") as f:
        text = f.read()
    changed = text.replace("Label: LogicPacks\n", "Label: LogicPackz\n", 1)
    if changed == text:
        raise E2EError("could not tamper with InRelease (no Label line)")
    with open(path, "w", newline="") as f:
        f.write(changed)
    return dest


def make_readable(root):
    """apt reads file: repos as the _apt user: folders 755, files 644."""
    for d, dirs, files in os.walk(root):
        os.chmod(d, 0o755)
        for fn in files:
            os.chmod(os.path.join(d, fn), 0o644)


def prepare(wheel, work, sign=True, gpg="gpg"):
    """Two debs (wheel version and .post1) and a local repo with both. Returns a dict describing them."""
    pv1 = wheel_version(wheel)
    pv2 = pv1 + ".post1" if ".post" not in pv1 else re.sub(r"\.post(\d+)", lambda m: ".post%d" % (int(m.group(1)) + 1), pv1)
    wheel2 = bump_wheel(wheel, os.path.join(work, "wheel2"), pv2)
    debs_dir = os.path.join(work, "debs")
    deb1 = build_deb.build(wheel, debs_dir)
    deb2 = build_deb.build(wheel2, debs_dir)
    repo = os.path.join(work, "repo")
    if os.path.isdir(repo):
        shutil.rmtree(repo)
    make_apt_repo.make_repo([deb1, deb2], repo)
    signed = False
    if sign:
        sign_repo(repo, gpg)
        signed = True
    bad = None
    if signed:
        bad = tamper_copy(repo, os.path.join(work, "repo-badsig"))
    make_readable(repo)
    if bad:
        make_readable(bad)
    return {"repo_badsig": bad, "wheel": wheel, "pv1": pv1, "pv2": pv2, "v1": build_deb.deb_version(pv1), "v2": build_deb.deb_version(pv2),
            "debs": [deb1, deb2], "repo": repo, "signed": signed,
            "deb_files": [{"file": os.path.basename(d), "sha256": _sha256(d)} for d in (deb1, deb2)]}


def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def wheel_version(path):
    w = build_deb.Wheel(path)
    try:
        return w.version
    finally:
        w.close()


def parse_output(text):
    """apt_e2e_in.sh's stdout -> {"steps": [{name, ok, detail}], "result": "ok"|"fail"|None, "failed_step": str|None}."""
    steps, result, failed = [], None, None
    for line in text.splitlines():
        m = re.match(r"^STEP (\S+) (ok|fail)(?: (.*))?$", line)
        if m:
            steps.append({"name": m.group(1), "ok": m.group(2) == "ok", "detail": (m.group(3) or "").strip()})
            continue
        m = re.match(r"^E2E_RESULT (ok|fail)(?: (\S+))?", line)
        if m:
            result, failed = m.group(1), m.group(2)
    return {"steps": steps, "result": result, "failed_step": failed}


def docker_cmd(docker, name, image, repo, script, env):
    cmd = [docker, "run", "--rm", "--name", name, "-v", "%s:/repo:ro" % os.path.abspath(repo),
           "-v", "%s:/e2e.sh:ro" % os.path.abspath(script)]
    for k in sorted(env):
        cmd += ["-e", "%s=%s" % (k, env[k])]
    return cmd + [image, "sh", "/e2e.sh"]


def run_image(docker, image, expect, prep, script=IN_SCRIPT, timeout=900, pull=True):
    name = "lp-deb-apt-e2e-%d-%s-%s" % (os.getpid(), re.sub(r"[^a-z0-9]+", "-", image.lower()).strip("-"), expect)
    repo = prep["repo_badsig"] if expect == "badsig" else prep["repo"]
    if expect == "badsig" and not repo:
        return {"image": image, "expect": expect, "ok": False, "exit_code": None, "seconds": 0, "steps": [],
                "failed_step": "badsig-rejected", "tail": "badsig needs a signed repo (drop --no-sign)"}
    env = {"EXPECT": expect, "V1": prep["v1"], "V2": prep["v2"], "PV1": prep["pv1"], "PV2": prep["pv2"],
           "SIGNED": "1" if prep["signed"] else "0"}
    t0 = time.time()
    if pull:
        subprocess.run([docker, "pull", "-q", image], capture_output=True, timeout=timeout)
    try:
        r = subprocess.run(docker_cmd(docker, name, image, repo, script, env), capture_output=True, text=True, timeout=timeout)
        text, rc = r.stdout + r.stderr, r.returncode
    except subprocess.TimeoutExpired as e:
        subprocess.run([docker, "rm", "-f", name], capture_output=True)
        text, rc = ((e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")), None
        text += "\n(timed out after %ds)" % timeout
    p = parse_output(text)
    ok = rc == 0 and p["result"] == "ok" and all(s["ok"] for s in p["steps"])
    return {"image": image, "expect": expect, "ok": ok, "exit_code": rc, "seconds": round(time.time() - t0, 1),
            "steps": p["steps"], "failed_step": p["failed_step"], "tail": "" if ok else text[-3000:]}


def parse_image_arg(text):
    image, sep, expect = text.rpartition("=")
    if not sep:
        image, expect = text, "ok"
    if expect not in ("ok", "refuse", "badsig") or not image:
        raise E2EError("--image wants IMAGE=ok, IMAGE=refuse or IMAGE=badsig, got %r" % text)
    return image, expect


def main(argv=None):
    ap = argparse.ArgumentParser(description="logicpacks .deb + local apt repo, installed for real in clean Debian/Ubuntu containers.")
    ap.add_argument("--wheel", help="logicpacks wheel to package (default: build one from this checkout)")
    ap.add_argument("-o", "--out", help="work folder (default: a temp folder, deleted at the end unless --keep)")
    ap.add_argument("--image", action="append", default=[], metavar="IMAGE=ok|refuse|badsig",
                    help="image to test and what apt must do (repeatable; default: %s)" % ", ".join("%s=%s" % x for x in DEFAULT_IMAGES))
    ap.add_argument("--docker", default="docker", help="docker command (default: docker)")
    ap.add_argument("--no-sign", action="store_true", help="leave the repo unsigned; clients use [trusted=yes]")
    ap.add_argument("--no-pull", action="store_true", help="use the local images as they are")
    ap.add_argument("--build-only", action="store_true", help="build the debs and the repo, run no containers")
    ap.add_argument("--timeout", type=int, default=900, help="seconds per image (default: 900)")
    ap.add_argument("--keep", action="store_true", help="keep the temp work folder")
    ap.add_argument("--json", action="store_true", help="one JSON object on stdout")
    a = ap.parse_args(argv)

    def say(msg):
        if not a.json:
            print(msg, flush=True)

    def fail(msg, code):
        if a.json:
            print(json.dumps({"ok": False, "error": msg, "exit_code": code}))
        else:
            print("apt_e2e: " + msg, file=sys.stderr)
        return code

    own_tmp = not a.out
    work = a.out or tempfile.mkdtemp(prefix="lp-apt-e2e-")
    try:
        images = [parse_image_arg(x) for x in a.image] or [x for x in DEFAULT_IMAGES if not (a.no_sign and x[1] == "badsig")]
        if not a.build_only:
            if not shutil.which(a.docker):
                raise E2EError("%s not found: the containers need docker (--build-only makes just the repo)" % a.docker)
            if subprocess.run([a.docker, "info"], capture_output=True, timeout=60).returncode:
                raise E2EError("%s info failed: is the docker daemon running and can you use it?" % a.docker)
        os.makedirs(work, exist_ok=True)
        wheel = a.wheel or build_wheel(os.path.join(work, "wheel"))
        if not os.path.isfile(wheel):
            raise E2EError("no such wheel: %s" % wheel)
        prep = prepare(os.path.abspath(wheel), work, sign=not a.no_sign)
        say("repo %s (%s -> %s, %s)" % (prep["repo"], prep["v1"], prep["v2"], "signed with a throwaway key" if prep["signed"] else "unsigned"))
        results = []
        if not a.build_only:
            for image, expect in images:
                say("%s (%s) ..." % (image, expect))
                r = run_image(a.docker, image, expect, prep, timeout=a.timeout, pull=not a.no_pull)
                results.append(r)
                say("  %s in %ss: %s" % ("PASS" if r["ok"] else "FAIL", r["seconds"],
                                         ", ".join(s["name"] for s in r["steps"] if s["ok"]) if r["ok"] else r["failed_step"]))
                if not r["ok"]:
                    say(r["tail"])
    except E2EError as e:
        return fail(str(e), 2)
    except (build_deb.BuildError, make_apt_repo.RepoError) as e:
        return fail(str(e), 2)
    finally:
        if own_tmp and not a.keep:
            shutil.rmtree(work, ignore_errors=True)
    ok = all(r["ok"] for r in results)
    summary = {"ok": ok, "exit_code": 0 if ok else 1, "wheel": prep["wheel"], "versions": [prep["v1"], prep["v2"]],
               "debs": prep["deb_files"],
               "signed": prep["signed"], "work": work if (a.keep or not own_tmp) else None,
               "results": [{k: v for k, v in r.items() if k != "tail" or v} for r in results]}
    if a.json:
        print(json.dumps(summary))
    else:
        say("%d/%d images as expected" % (sum(r["ok"] for r in results), len(results)))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
