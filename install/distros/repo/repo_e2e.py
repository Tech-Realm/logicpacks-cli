#!/usr/bin/env python3
"""End to end for the self-hosted repo kit: lpc installed over HTTP from a locally served apt and dnf repo, upgraded
after an in-place republish, and refused when the signature is bad. Docker + gpg on the machine that runs it (a Linux build box).

    python3 install/distros/repo/repo_e2e.py --json
    python3 install/distros/repo/repo_e2e.py --only apt --wheel dist/logicpacks-1.1.0-py3-none-any.whl
    python3 install/distros/repo/repo_e2e.py --build-only -o /tmp/repo-site     # keys + packages + repos, no clients

What it does (nothing is published; the keys are throwaway, made in the run's temp folder and deleted with it):
  1. keys, the way KEYS.md tells the lead to make the real one: an RSA primary that can only certify + an RSA signing
     subkey, 2-day expiry; then a separate "signing home" that holds ONLY the subkey's secret (primary offline).
     The builders get the PRIMARY fingerprint and must find the subkey. A second unrelated key plays the attacker.
  2. the wheel of this checkout (or --wheel) and a .post1 copy (apt_e2e.bump_wheel): two .debs (build_deb.py) and two
     .rpms (build_rpm.sh in a fedora container)
  3. trees in one site folder, built by build_apt_repo.py / build_yum_repo.py:
       ok-apt-<n>/, ok-rpm-<n>/   V1 only at first; V2 is added in place and re-signed when the client asks
       badsig/apt, badsig/rpm     signed, then InRelease / repomd.xml edited
       wrongkey/apt, wrongkey/rpm signed by the other key (clients hold the real one)
       badpkg/rpm                 metadata signed by the real key, the package by the other key
       keys/                      the real public key (what clients download)
  4. nginx serves the site on a private docker network; each client container runs repo_apt_in.sh / repo_dnf_in.sh
     against http://<server>/...; ok clients touch /sync/need-v2, we republish, then write /sync/v2-ready.

Exit codes: 0 every client as expected, 1 a client failed, 2 bad input / no docker / no gpg.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
DEB_DIR = os.path.join(ROOT, "install", "distros", "deb")
RPM_DIR = os.path.join(ROOT, "install", "distros", "rpm")
sys.path.insert(0, HERE)
sys.path.insert(0, DEB_DIR)
import apt_e2e  # noqa: E402  (bump_wheel, build_wheel, parse_output: reused from the deb e2e)
import build_apt_repo  # noqa: E402
import build_deb  # noqa: E402
import build_yum_repo  # noqa: E402
import repokit  # noqa: E402
from repokit import KitError  # noqa: E402

APT_IN = os.path.join(HERE, "repo_apt_in.sh")
DNF_IN = os.path.join(HERE, "repo_dnf_in.sh")
SERVER_IMAGE = "nginx:alpine"
RPM_BUILD_IMAGE = "fedora:43"
# (image, expect, source format)
APT_CLIENTS = [("debian:trixie-slim", "ok", "list"), ("ubuntu:24.04", "ok", "sources"),
               ("debian:trixie-slim", "badsig", "sources"), ("debian:trixie-slim", "wrongkey", "list")]
DNF_CLIENTS = [("fedora:43", "ok"), ("fedora:43", "badsig"), ("fedora:43", "wrongkey"), ("fedora:43", "badpkg")]
APT_STEPS = {"ok": ["os", "client-tools", "client-setup", "apt-update", "candidate-v1", "install", "dpkg-status", "dpkg-verify",
                    "lpc-version", "agent-help", "note-new", "republish", "update-v2", "upgrade", "upgrade-lpc",
                    "upgrade-data", "old-version-kept", "remove", "remove-clean"],
             "badsig": ["os", "client-tools", "client-setup", "badsig-rejected", "badsig-no-install"],
             "wrongkey": ["os", "client-tools", "client-setup", "wrongkey-rejected", "wrongkey-no-install"]}
DNF_STEPS = {"ok": ["os", "client-setup", "metadata", "install", "installed-v1", "key-imported", "rpm-verify", "lpc-version",
                    "lpc-path", "agent-help", "note-new", "republish", "upgrade", "upgrade-version", "upgrade-lpc",
                    "upgrade-data", "old-version-kept", "remove", "remove-clean"],
             "badsig": ["os", "client-setup", "badsig-rejected", "badsig-no-install"],
             "wrongkey": ["os", "client-setup", "wrongkey-rejected", "wrongkey-no-install"],
             "badpkg": ["os", "client-setup", "metadata", "badpkg-refused", "badpkg-no-install"]}


class E2EError(Exception):
    pass


# ---- throwaway keys (tests only; KEYS.md has the real procedure)

def _gpg(home, *args, input_bytes=None):
    r = subprocess.run(["gpg", "--homedir", home, "--batch", "--no-tty", "--pinentry-mode", "loopback", "--passphrase", ""]
                       + list(args), capture_output=True, input=input_bytes, timeout=300)
    if r.returncode:
        raise E2EError("gpg %s: %s" % (args[0], r.stderr.decode(errors="replace").strip()[-300:]))
    return r.stdout


def new_home(parent, name):
    home = os.path.join(parent, name)
    os.makedirs(home, mode=0o700)
    return home


def make_test_keys(parent, bits=3072):
    """-> {"sign_home", "primary_fpr", "subkey_fpr", "other_home", "other_fpr"}. The signing home has only the
    subkey's secret (gpg shows the primary as sec#), like the release signing machine."""
    if not shutil.which("gpg"):
        raise E2EError("gpg not found (the e2e signs with throwaway keys)")
    master = new_home(parent, "gpg-master")
    uid = "LogicPacks repo e2e (throwaway) <repo-e2e@invalid>"
    _gpg(master, "--quick-generate-key", uid, "rsa%d" % bits, "cert", "2d")
    primary = _primary_fpr(master)
    _gpg(master, "--quick-add-key", primary, "rsa%d" % bits, "sign", "2d")
    keys = repokit.parse_colons(_gpg(master, "--with-colons", "--with-subkey-fingerprints", "--fixed-list-mode",
                                     "--list-secret-keys").decode())
    sub = [k["fpr"] for k in keys if not k["primary"] and "s" in k["caps"]][0]
    sign_home = new_home(parent, "gpg-signing")
    _gpg(sign_home, "--import", input_bytes=_gpg(master, "--export", primary))
    _gpg(sign_home, "--import", input_bytes=_gpg(master, "--export-secret-subkeys", sub + "!"))
    _gpg(sign_home, "--import-ownertrust", input_bytes=("%s:6:\n" % primary).encode())
    other = new_home(parent, "gpg-other")
    _gpg(other, "--quick-generate-key", "Not LogicPacks (throwaway) <other@invalid>", "rsa%d" % bits, "sign", "2d")
    # badpkg: one home that holds both (metadata by the real subkey, the package by the other key)
    mixed = new_home(parent, "gpg-mixed")
    _gpg(mixed, "--import", input_bytes=_gpg(master, "--export", primary))
    _gpg(mixed, "--import", input_bytes=_gpg(master, "--export-secret-subkeys", sub + "!"))
    _gpg(mixed, "--import", input_bytes=_gpg(other, "--export-secret-keys"))
    _kill_agent(master)
    shutil.rmtree(master, ignore_errors=True)   # the primary's secret is gone: only the subkey can sign now
    return {"sign_home": sign_home, "primary_fpr": primary, "subkey_fpr": sub, "other_home": other,
            "other_fpr": _primary_fpr(other), "mixed_home": mixed}


def _primary_fpr(home):
    keys = repokit.parse_colons(_gpg(home, "--with-colons", "--fixed-list-mode", "--list-secret-keys").decode())
    prim = [k["fpr"] for k in keys if k["primary"]]
    if len(prim) != 1:
        raise E2EError("expected one key in %s" % home)
    return prim[0]


def _kill_agent(home):
    if shutil.which("gpgconf"):
        subprocess.run(["gpgconf", "--homedir", home, "--kill", "all"], capture_output=True)


# ---- packages

def build_rpms(wheels, out, docker="docker", image=RPM_BUILD_IMAGE, log=None):
    """Both rpms in one fedora container with build_rpm.sh rpm. -> [paths] in wheel order."""
    os.makedirs(out, exist_ok=True)
    wdir = os.path.join(out, "wheels")
    os.makedirs(wdir, exist_ok=True)
    names = []
    for w in wheels:
        shutil.copyfile(w, os.path.join(wdir, os.path.basename(w)))
        names.append(os.path.basename(w))
    script = ("dnf -y -q install rpm-build python3 >/dev/null\n"
              + "".join("bash /kit/build_rpm.sh rpm --wheel /out/wheels/%s --out /out/rpms >/dev/null\n" % n for n in names)
              + "chown -R %s /out\n" % (repokit.owner_ids() or "0:0"))
    repokit.docker_run(docker, image, script, [(RPM_DIR, "/kit", "ro"), (out, "/out", "rw")],
                       name="lp-repo-e2e-rpmbuild-%d" % os.getpid(), log=log)
    rpms = sorted(os.listdir(os.path.join(out, "rpms")))
    res = []
    for w in wheels:
        rv = rpm_version(apt_e2e.wheel_version(w))
        hit = [r for r in rpms if r.startswith("logicpacks-%s-" % rv)]
        if len(hit) != 1:
            raise E2EError("no rpm for %s in %s" % (rv, rpms))
        res.append(os.path.join(out, "rpms", hit[0]))
    return res


def rpm_version(pv):
    """build_rpm.sh's mapping: .devN -> ~devN, .postN -> ^postN, aN/bN/rcN -> ~aN."""
    v = re.sub(r"\.dev(\d+)$", r"~dev\1", pv)
    v = re.sub(r"\.post(\d+)", r"^post\1", v)
    return re.sub(r"(a|b|rc)(\d+)", r"~\1\2", v)


# ---- site

def tamper(path, old, new):
    with open(path) as f:
        text = f.read()
    changed = text.replace(old, new, 1)
    if changed == text:
        raise E2EError("could not tamper with %s (no %r)" % (path, old))
    with open(path, "w") as f:
        f.write(changed)


def build_site(site, keys, debs, rpms, server_url, n_apt_ok, n_dnf_ok, tool="docker", log=None, want_apt=True, want_dnf=True):
    """Every tree the clients need. Returns {"trees": {...}} with the build results."""
    good = dict(fingerprint=keys["primary_fpr"], gnupghome=keys["sign_home"], tool=tool, log=log)
    other = dict(fingerprint=keys["other_fpr"], gnupghome=keys["other_home"], tool=tool, log=log)
    res = {}
    key_dir = os.path.join(site, "keys")
    os.makedirs(key_dir, exist_ok=True)
    if want_apt:
        for i in range(n_apt_ok):
            t = "ok-apt-%d" % i
            res[t] = build_apt_repo.build([debs[0]], os.path.join(site, t), base_url="%s/%s" % (server_url, t), **good)
        res["badsig/apt"] = build_apt_repo.build([debs[0]], os.path.join(site, "badsig", "apt"),
                                                 base_url=server_url + "/badsig/apt", **good)
        tamper(os.path.join(site, "badsig", "apt", "dists", "stable", "InRelease"), "Label: LogicPacks\n", "Label: LogicPackz\n")
        res["wrongkey/apt"] = build_apt_repo.build([debs[0]], os.path.join(site, "wrongkey", "apt"),
                                                   base_url=server_url + "/wrongkey/apt", **other)
        shutil.copyfile(os.path.join(site, "ok-apt-0", repokit.APT_KEYRING), os.path.join(key_dir, repokit.APT_KEYRING))
    if want_dnf:
        key_url = server_url + "/keys/" + repokit.RPM_KEY
        for i in range(n_dnf_ok):
            t = "ok-rpm-%d" % i
            res[t] = build_yum_repo.build([rpms[0]], os.path.join(site, t), base_url="%s/%s" % (server_url, t), **good)
        res["badsig/rpm"] = build_yum_repo.build([rpms[0]], os.path.join(site, "badsig", "rpm"),
                                                 base_url=server_url + "/badsig/rpm", **good)
        tamper(os.path.join(site, "badsig", "rpm", "repodata", "repomd.xml"), "<revision>", "<revision>1")
        res["wrongkey/rpm"] = build_yum_repo.build([rpms[0]], os.path.join(site, "wrongkey", "rpm"), key_url=key_url,
                                                   base_url=server_url + "/wrongkey/rpm", **other)
        res["badpkg/rpm"] = build_yum_repo.build([rpms[0]], os.path.join(site, "badpkg", "rpm"), key_url=key_url,
                                                 rpm_fingerprint=keys["other_fpr"], base_url=server_url + "/badpkg/rpm",
                                                 gnupghome=keys["mixed_home"], fingerprint=keys["primary_fpr"], tool=tool, log=log,
                                                 publish_rpm_key=False)   # the other key is not vouched for
        shutil.copyfile(os.path.join(site, "ok-rpm-0", repokit.RPM_KEY), os.path.join(key_dir, repokit.RPM_KEY))
    repokit.make_readable(site)
    return res


# ---- docker plumbing

class Docker:
    def __init__(self, docker="docker"):
        self.bin = repokit.docker_bin(docker)
        self.tag = "lp-repo-e2e-%d" % os.getpid()
        self.network = self.tag
        self.server = self.tag + "-srv"
        self.pulled = []

    def run(self, *args, timeout=600, check=True):
        r = subprocess.run([self.bin] + list(args), capture_output=True, text=True, timeout=timeout)
        if check and r.returncode:
            raise E2EError("docker %s: %s" % (args[0], (r.stderr or r.stdout).strip()[-500:]))
        return r

    def ensure_image(self, image):
        if self.run("image", "inspect", image, check=False).returncode:
            self.run("pull", "-q", image, timeout=900)
            self.pulled.append(image)

    def start_server(self, site):
        self.run("network", "create", self.network)
        self.run("run", "-d", "--name", self.server, "--network", self.network, "--security-opt", "no-new-privileges",
                 *repokit.docker_extra_args(), "-v", "%s:/usr/share/nginx/html:ro" % os.path.abspath(site), SERVER_IMAGE)
        probe = "http://127.0.0.1/keys/" + (os.listdir(os.path.join(site, "keys")) or ["-"])[0]
        for _ in range(60):
            if self.run("exec", self.server, "wget", "-q", "-O", "/dev/null", probe, check=False).returncode == 0:
                return "http://%s" % self.server
            time.sleep(1)
        raise E2EError("nginx did not start")

    def client(self, name, image, script, env, sync=None):
        args = ["run", "-d", "--name", name, "--network", self.network, "--security-opt", "no-new-privileges",
                *repokit.docker_extra_args(), "-v", "%s:/e2e.sh:ro" % os.path.abspath(script)]
        if sync:
            args += ["-v", "%s:/sync" % os.path.abspath(sync)]
            env = dict(env, SYNC="/sync")
        for k in sorted(env):
            args += ["-e", "%s=%s" % (k, env[k])]
        self.run(*(args + [image, "sh", "/e2e.sh"]))

    def running(self, name):
        r = self.run("inspect", "-f", "{{.State.Running}}", name, check=False)
        return r.stdout.strip() == "true"

    def finish(self, name):
        rc = self.run("wait", name, check=False).stdout.strip()
        logs = self.run("logs", name, check=False)
        self.run("rm", "-f", name, check=False)
        return (int(rc) if rc.lstrip("-").isdigit() else None), logs.stdout + logs.stderr

    def cleanup(self, remove_pulled=True):
        out = self.run("ps", "-aq", "--filter", "name=" + self.tag, check=False).stdout.split()
        if out:
            self.run("rm", "-f", *out, check=False)
        self.run("network", "rm", self.network, check=False)
        if remove_pulled:
            for img in self.pulled:
                self.run("rmi", img, check=False)


def run_client(dk, kind, image, expect, env, republish=None, timeout=1500):
    """One client container; republish() is called when it asks for V2. -> result dict."""
    name = "%s-%s-%s-%s" % (dk.tag, kind, re.sub(r"[^a-z0-9]+", "-", image.lower()).strip("-"), expect)
    sync = tempfile.mkdtemp(prefix="lp-repo-e2e-sync-") if expect == "ok" else None
    t0 = time.time()
    repub = None
    try:
        dk.client(name, image, APT_IN if kind == "apt" else DNF_IN, env, sync=sync)
        while dk.running(name):
            if time.time() - t0 > timeout:
                dk.run("rm", "-f", name, check=False)
                return {"kind": kind, "image": image, "expect": expect, "ok": False, "seconds": round(time.time() - t0, 1),
                        "steps": [], "failed_step": "timeout", "tail": "timed out after %ss" % timeout}
            if sync and repub is None and os.path.exists(os.path.join(sync, "need-v2")):
                try:
                    repub = republish()
                    msg = "v2 published: %s" % repub
                except Exception as e:   # noqa: BLE001 (the client must not wait forever on a failed publish)
                    repub = "FAILED %s" % e
                    msg = repub
                with open(os.path.join(sync, "v2-ready.part"), "w") as f:
                    f.write(msg.replace("\n", " ")[:300] + "\n")
                os.chmod(os.path.join(sync, "v2-ready.part"), 0o644)
                os.replace(os.path.join(sync, "v2-ready.part"), os.path.join(sync, "v2-ready"))
            time.sleep(1)
        rc, text = dk.finish(name)
    finally:
        if sync:
            shutil.rmtree(sync, ignore_errors=True)
    p = apt_e2e.parse_output(text)
    want = (APT_STEPS if kind == "apt" else DNF_STEPS)[expect]
    names = [s["name"] for s in p["steps"] if s["ok"]]
    ok = rc == 0 and p["result"] == "ok" and all(s["ok"] for s in p["steps"]) and names == want
    if rc == 0 and p["result"] == "ok" and names != want:
        p["failed_step"] = "steps differ: %s" % names
    return {"kind": kind, "image": image, "expect": expect, "ok": ok, "exit_code": rc, "seconds": round(time.time() - t0, 1),
            "steps": p["steps"], "failed_step": p["failed_step"], "republish": repub, "tail": "" if ok else text[-3000:]}


def main(argv=None):
    ap = argparse.ArgumentParser(description="lpc from a locally served, signed apt + dnf repo (docker, throwaway keys).")
    ap.add_argument("--wheel", help="logicpacks wheel (default: build one from this checkout)")
    ap.add_argument("--only", choices=["apt", "dnf"], help="just one side")
    ap.add_argument("-o", "--out", help="work folder (default: temp, deleted unless --keep)")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--build-only", action="store_true", help="keys, packages and trees; no server, no clients")
    ap.add_argument("--docker", default="docker")
    ap.add_argument("--timeout", type=int, default=1500, help="seconds per client")
    ap.add_argument("--keep-images", action="store_true", help="do not remove images this run pulled")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    say = (lambda m: None) if a.json else (lambda m: print(m, flush=True))
    own_tmp = not a.out
    work = a.out or tempfile.mkdtemp(prefix="lp-repo-e2e-")
    dk = None
    results, summary = [], {}
    want_apt, want_dnf = a.only in (None, "apt"), a.only in (None, "dnf")
    keys = None
    try:
        dk = Docker(a.docker)
        if subprocess.run([dk.bin, "info"], capture_output=True, timeout=60).returncode:
            raise E2EError("docker info failed: is the daemon running?")
        os.makedirs(work, exist_ok=True)
        os.environ.setdefault(repokit.ENV_CACHE, os.path.join(work, "cache"))   # tool containers share their downloads
        keys = make_test_keys(work)
        say("throwaway key %s (signing subkey %s, primary secret removed); attacker key %s"
            % (keys["primary_fpr"], keys["subkey_fpr"], keys["other_fpr"]))
        wheel = os.path.abspath(a.wheel) if a.wheel else apt_e2e.build_wheel(os.path.join(work, "wheel"))
        if not os.path.isfile(wheel):
            raise E2EError("no such wheel: %s" % wheel)
        pv1 = apt_e2e.wheel_version(wheel)
        pv2 = pv1 + ".post1" if ".post" not in pv1 else re.sub(r"\.post(\d+)", lambda m: ".post%d" % (int(m.group(1)) + 1), pv1)
        wheel2 = apt_e2e.bump_wheel(wheel, os.path.join(work, "wheel2"), pv2)
        debs, rpms = [], []
        if want_apt:
            debs = [build_deb.build(wheel, os.path.join(work, "debs")), build_deb.build(wheel2, os.path.join(work, "debs"))]
        for img in ([RPM_BUILD_IMAGE] if want_dnf else []) + ([build_apt_repo.DEFAULT_IMAGE] if want_apt else []):
            dk.ensure_image(img)
        if want_dnf:
            rpms = build_rpms([wheel, wheel2], os.path.join(work, "rpmbuild"), a.docker)
        say("packages: %s" % ", ".join(os.path.basename(p) for p in debs + rpms))
        site = os.path.join(work, "site")
        server_url = "http://%s" % dk.server
        apt_clients = APT_CLIENTS if want_apt else []
        dnf_clients = DNF_CLIENTS if want_dnf else []
        n_apt_ok = sum(1 for c in apt_clients if c[1] == "ok")
        n_dnf_ok = sum(1 for c in dnf_clients if c[1] == "ok")
        trees = build_site(site, keys, debs, rpms, server_url, n_apt_ok, n_dnf_ok, want_apt=want_apt, want_dnf=want_dnf)
        summary["trees"] = {t: {"packages": r["packages"], "signing_key": r["signing_key"],
                                "primary_fingerprint": r["primary_fingerprint"]} for t, r in trees.items()}
        for t, r in trees.items():
            exp = keys["other_fpr"] if t.startswith("wrongkey") else keys["subkey_fpr"]
            if r["signing_key"] != exp:
                raise E2EError("%s signed by %s, want %s" % (t, r["signing_key"], exp))
        say("site %s: %s" % (site, ", ".join(sorted(trees))))
        if a.build_only:
            summary.update({"ok": True, "exit_code": 0, "work": work, "results": []})
            if a.json:
                print(json.dumps(summary))
            return 0
        for img in [SERVER_IMAGE] + sorted({c[0] for c in apt_clients + dnf_clients}):
            dk.ensure_image(img)
        dk.start_server(site)
        good = dict(fingerprint=keys["primary_fpr"], gnupghome=keys["sign_home"], tool="docker")
        i = 0
        for image, expect, fmt in apt_clients:
            tree = "ok-apt-%d" % i if expect == "ok" else "%s/apt" % expect
            if expect == "ok":
                i += 1
            env = {"EXPECT": expect, "KEY_URL": "%s/keys/%s" % (server_url, repokit.APT_KEYRING),
                   "SRC_URL": "%s/%s/logicpacks.%s" % (server_url, tree, fmt), "SRC_KIND": fmt,
                   "V1": build_deb.deb_version(pv1), "V2": build_deb.deb_version(pv2), "PV1": pv1, "PV2": pv2}
            repub = (lambda t=tree: _republish_apt(site, t, debs[1], server_url, good))
            say("apt %s (%s, %s) ..." % (image, expect, fmt))
            r = run_client(dk, "apt", image, expect, env, republish=repub, timeout=a.timeout)
            results.append(r)
            say("  %s in %ss%s" % ("PASS" if r["ok"] else "FAIL", r["seconds"], "" if r["ok"] else ": " + str(r["failed_step"])))
            if not r["ok"]:
                say(r["tail"])
        i = 0
        for image, expect in dnf_clients:
            tree = "ok-rpm-%d" % i if expect == "ok" else "%s/rpm" % expect
            if expect == "ok":
                i += 1
            env = {"EXPECT": expect, "REPO_URL": "%s/%s/logicpacks.repo" % (server_url, tree),
                   "RV1": rpm_version(pv1), "RV2": rpm_version(pv2), "PV1": pv1, "PV2": pv2}
            repub = (lambda t=tree: _republish_rpm(site, t, rpms[1], server_url, good))
            say("dnf %s (%s) ..." % (image, expect))
            r = run_client(dk, "dnf", image, expect, env, republish=repub, timeout=a.timeout)
            results.append(r)
            say("  %s in %ss%s" % ("PASS" if r["ok"] else "FAIL", r["seconds"], "" if r["ok"] else ": " + str(r["failed_step"])))
            if not r["ok"]:
                say(r["tail"])
    except (E2EError, KitError, build_deb.BuildError) as e:
        if a.json:
            print(json.dumps({"ok": False, "error": str(e), "exit_code": 2}))
        else:
            print("repo_e2e: %s" % e, file=sys.stderr)
        return 2
    finally:
        if dk:
            dk.cleanup(remove_pulled=not a.keep_images)
        if keys:
            for h in ("sign_home", "other_home", "mixed_home"):
                _kill_agent(keys[h])
        if own_tmp and not a.keep:
            shutil.rmtree(work, ignore_errors=True)
    ok = bool(results) and all(r["ok"] for r in results)
    summary.update({"ok": ok, "exit_code": 0 if ok else 1, "versions": [pv1, pv2], "work": work if not own_tmp or a.keep else None,
                    "results": [{k: v for k, v in r.items() if k != "tail" or v} for r in results]})
    if a.json:
        print(json.dumps(summary))
    else:
        say("%d/%d clients as expected" % (sum(r["ok"] for r in results), len(results)))
    return 0 if ok else 1


def _republish_apt(site, tree, deb2, server_url, good):
    r = build_apt_repo.build([deb2], os.path.join(site, tree), base_url="%s/%s" % (server_url, tree), **good)
    return ",".join(p["version"] for p in r["packages"])


def _republish_rpm(site, tree, rpm2, server_url, good):
    r = build_yum_repo.build([rpm2], os.path.join(site, tree), base_url="%s/%s" % (server_url, tree), **good)
    return ",".join(r["packages"])


if __name__ == "__main__":
    sys.exit(main())
