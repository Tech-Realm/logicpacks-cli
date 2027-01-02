"""Shared parts of build_apt_repo.py and build_yum_repo.py: the signing key (by fingerprint), gpg, docker, client files.

Nothing here makes a key, uploads, or touches DNS/hosting. The key is always an existing one in a gpg home the caller
names (the release key on the lead's signing machine, or a throwaway key in a test's temp folder).
"""
import os
import re
import shutil
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))

PACKAGE = "logicpacks"
APT_KEYRING = "logicpacks-archive-keyring.gpg"          # binary public key, for signed-by (what apt wants)
APT_KEYRING_ASC = "logicpacks-archive-keyring.asc"      # the same key, armored (for people who read it)
APT_KEYRING_PATH = "/usr/share/keyrings/" + APT_KEYRING  # where clients put it
RPM_KEY = "RPM-GPG-KEY-logicpacks"                      # armored public key, the .repo file's gpgkey=
RPM_PKG_KEY = "RPM-GPG-KEY-logicpacks-packages"         # only with --rpm-fingerprint of another key: that key, also in gpgkey=
FINGERPRINT_FILE = "KEY-FINGERPRINT"                    # plain text: the primary fingerprint, for people to compare
DEFAULT_BASE_URL = "https://pkg.logicpacks.io"           # a suggestion only (see README "Where to host"); nothing is set up
ENV_FPR = "LP_REPO_SIGN_FPR"                            # the fingerprint, when not given with --fingerprint
ENV_GNUPGHOME = "LP_REPO_GNUPGHOME"                     # the gpg home, when not given with --gnupghome
ENV_DOCKER_ARGS = "LP_REPO_DOCKER_ARGS"                 # extra `docker run` args (limits, cgroup parent)
ENV_CACHE = "LP_REPO_CACHE_DIR"                         # optional: keep apt/dnf downloads of the tool containers here


class KitError(Exception):
    """Bad input or a missing tool: exit code 2."""


class SignError(KitError):
    pass


def normalize_fingerprint(text):
    """'0x1234 ABCD ...' -> '1234ABCD...'. Only full fingerprints: 40 hex (v4 keys) or 64 hex (v5/v6).
    Short and long key ids (8/16 hex) are refused: they can collide, and a repo signed by the wrong key is the one
    mistake this kit must never make quietly."""
    if not text:
        raise SignError("no signing key: pass --fingerprint FPR (the full fingerprint) or set %s" % ENV_FPR)
    fpr = re.sub(r"\s+", "", str(text)).upper()
    if fpr.startswith("0X"):
        fpr = fpr[2:]
    fpr = fpr.rstrip("!")
    if not re.fullmatch(r"[0-9A-F]+", fpr):
        raise SignError("fingerprint %r is not hex" % text)
    if len(fpr) in (8, 16):
        raise SignError("%r is a key id, not a fingerprint: pass the full 40 (or 64) hex fingerprint "
                        "(gpg --list-secret-keys --with-subkey-fingerprints)" % text)
    if len(fpr) not in (40, 64):
        raise SignError("fingerprint %r has %d hex digits, want 40 or 64" % (text, len(fpr)))
    return fpr


class Gpg:
    """gpg with an optional home folder. Never passes a passphrase: a real key's passphrase goes to its own agent and
    pinentry; test keys have none."""

    def __init__(self, gnupghome=None, gpg="gpg", gpgv="gpgv"):
        self.home = os.path.abspath(gnupghome) if gnupghome else None
        self.gpg = shutil.which(gpg) or gpg
        self.gpgv = shutil.which(gpgv) or gpgv

    def env(self):
        env = dict(os.environ)
        if self.home:
            env["GNUPGHOME"] = self.home
        return env

    def run(self, *args, check=True, input_bytes=None):
        if not shutil.which(self.gpg):
            raise SignError("gpg not found (needed to sign; install gnupg)")
        try:
            r = subprocess.run([self.gpg, "--batch", "--no-tty"] + list(args), capture_output=True, env=self.env(),
                               input=input_bytes, timeout=300)
        except subprocess.TimeoutExpired:
            raise SignError("gpg %s timed out (is it waiting for a passphrase? unlock the key in gpg-agent first)" % args[0])
        if check and r.returncode:
            raise SignError("gpg %s failed: %s" % (args[0], r.stderr.decode(errors="replace").strip()[-400:]))
        return r

    def secret_keys(self):
        """[{fpr, primary_fpr, primary, caps, validity, expires, uid}] for every secret (sub)key in the home."""
        r = self.run("--with-colons", "--with-subkey-fingerprints", "--fixed-list-mode", "--list-secret-keys", check=False)
        if r.returncode and b"No secret key" not in r.stderr and r.stdout.strip():
            raise SignError("gpg --list-secret-keys failed: %s" % r.stderr.decode(errors="replace").strip()[-300:])
        return parse_colons(r.stdout.decode(errors="replace"))

    def pick_signer(self, fingerprint, now=None):
        """The key that will sign, checked: present with its secret part, can sign, not expired or revoked.
        Returns {"fpr": signing (sub)key, "primary_fpr", "local_user": what to give gpg -u, "uid", "expires"}.
        A primary fingerprint whose primary cannot sign (the recommended cert-only primary) picks its newest usable
        signing subkey; a subkey fingerprint signs with exactly that subkey ('!')."""
        fpr = normalize_fingerprint(fingerprint)
        keys = self.secret_keys()
        match = [k for k in keys if k["fpr"] == fpr]
        if not match:
            where = self.home or "the default gpg home"
            raise SignError("no secret key with fingerprint %s in %s" % (fpr, where))
        k = match[0]
        problem = unusable(k, now)
        if k["primary"] and (problem or "s" not in k["caps"]):
            subs = [s for s in keys if s["primary_fpr"] == fpr and not s["primary"] and "s" in s["caps"]
                    and not unusable(s, now) and s["has_secret"]]
            if unusable(k, now) in ("revoked", "expired"):
                raise SignError("key %s is %s" % (fpr, unusable(k, now)))
            if not subs:
                raise SignError("key %s cannot sign and has no usable signing subkey with its secret part here" % fpr)
            s = sorted(subs, key=lambda x: x["created"])[-1]
            return {"fpr": s["fpr"], "primary_fpr": fpr, "local_user": s["fpr"] + "!", "uid": k["uid"], "expires": s["expires"]}
        if problem:
            raise SignError("key %s is %s" % (fpr, problem))
        if "s" not in k["caps"]:
            raise SignError("key %s has no signing capability" % fpr)
        primary = [p for p in keys if p["fpr"] == k["primary_fpr"]]
        return {"fpr": fpr, "primary_fpr": k["primary_fpr"], "local_user": fpr + "!",
                "uid": primary[0]["uid"] if primary else "", "expires": k["expires"]}

    def clearsign(self, signer, src, dst):
        self._rm(dst)
        self.run("--local-user", signer["local_user"], "--digest-algo", "SHA512", "--clearsign", "-o", dst, src)

    def detach_sign(self, signer, src, dst, armor=True):
        self._rm(dst)
        self.run("--local-user", signer["local_user"], "--digest-algo", "SHA512", "--detach-sign",
                 *(["--armor"] if armor else []), "-o", dst, src)

    def export_public(self, primary_fpr, armor=False):
        out = self.run("--export-options", "export-minimal", *(["--armor"] if armor else []), "--export", primary_fpr).stdout
        if not out:
            raise SignError("gpg exported nothing for %s" % primary_fpr)
        return out

    def verify(self, keyring, *files):
        """gpgv against exactly `keyring` (what apt does). Returns the signing fingerprint gpgv reports."""
        if not shutil.which(self.gpgv):
            raise SignError("gpgv not found (needed to check the signature just made)")
        tmp = tempfile.mkdtemp(prefix="lp-repo-gpgv-")
        try:
            r = subprocess.run([self.gpgv, "--homedir", tmp, "--status-fd", "1", "--keyring", os.path.abspath(keyring)] +
                               list(files), capture_output=True, timeout=120)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        status = r.stdout.decode(errors="replace")
        m = re.search(r"^\[GNUPG:\] VALIDSIG (\S+)", status, re.M)
        if r.returncode or not m:
            raise SignError("the signature on %s does not verify: %s" % (files[-1], (r.stderr.decode(errors="replace") or status).strip()[-300:]))
        return m.group(1)

    @staticmethod
    def _rm(path):
        if os.path.lexists(path):
            os.remove(path)


def parse_colons(text):
    """gpg --with-colons secret key listing -> list of (sub)keys."""
    keys, cur_primary, cur_uid_owner = [], None, None
    last = None
    for line in text.splitlines():
        f = line.split(":")
        kind = f[0]
        if kind in ("sec", "ssb"):
            last = {"primary": kind == "sec", "validity": f[1], "created": int(f[5] or 0), "expires": int(f[6] or 0),
                    "caps": f[11] if len(f) > 11 else "", "fpr": None, "primary_fpr": None, "uid": "",
                    # field 15: '#' = secret part not here (stub), '>' = on a card; anything else: the secret is here
                    "has_secret": not (len(f) > 14 and f[14] == "#")}
            keys.append(last)
            if kind == "sec":
                cur_primary = last
                cur_uid_owner = last
        elif kind == "fpr" and last is not None and last["fpr"] is None:
            last["fpr"] = f[9].upper()
            last["primary_fpr"] = cur_primary["fpr"] if cur_primary and cur_primary is not last else last["fpr"]
        elif kind == "uid" and cur_uid_owner is not None and not cur_uid_owner["uid"]:
            cur_uid_owner["uid"] = f[9]
    return [k for k in keys if k["fpr"]]


def unusable(k, now=None):
    import time
    now = time.time() if now is None else now
    if k["validity"] == "r":
        return "revoked"
    if k["validity"] == "e" or (k["expires"] and k["expires"] <= now):
        return "expired"
    if not k.get("has_secret", True):
        return "missing its secret part (a stub)"
    return None


def resolve_key_args(fingerprint, gnupghome, no_sign):
    """--fingerprint/--gnupghome/--no-sign with env fallbacks -> (fpr or None, home or None). Refuses to guess."""
    fpr = fingerprint or os.environ.get(ENV_FPR) or None
    home = gnupghome or os.environ.get(ENV_GNUPGHOME) or None
    if no_sign:
        if fingerprint:
            raise KitError("--no-sign and --fingerprint together: pick one")
        return None, home
    if not fpr:
        raise KitError("pass --fingerprint FPR (the full fingerprint of the signing key) or --no-sign "
                       "(an unsigned repo is for local tests only; clients would need [trusted=yes] / gpgcheck=0)")
    return normalize_fingerprint(fpr), home


# ---- docker

def docker_bin(docker="docker"):
    path = shutil.which(docker)
    if not path:
        raise KitError("%s not found: this step runs in a container (or pass --tool local where the tool is installed)" % docker)
    return path


def docker_extra_args():
    raw = os.environ.get(ENV_DOCKER_ARGS, "").strip()
    return raw.split() if raw else []


def docker_run(docker, image, script, mounts, name=None, env=None, timeout=1800, log=None):
    """`docker run --rm` IMAGE sh -ec SCRIPT with bind mounts [(host, container, 'ro'|'rw')]. Raises KitError on failure."""
    cmd = [docker_bin(docker), "run", "--rm", "--security-opt", "no-new-privileges"] + docker_extra_args()
    if name:
        cmd += ["--name", name]
    for host, cont, mode in list(mounts) + cache_mounts(image):
        cmd += ["-v", "%s:%s:%s" % (os.path.abspath(host), cont, mode)]
    for k in sorted(env or {}):
        cmd += ["-e", "%s=%s" % (k, env[k])]
    cmd += [image, "sh", "-ec", script]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        if name:
            subprocess.run([docker_bin(docker), "rm", "-f", name], capture_output=True)
        raise KitError("container %s timed out after %ss" % (image, timeout))
    if log:
        log(r.stdout + r.stderr)
    if r.returncode:
        raise KitError("container %s failed (exit %s): %s" % (image, r.returncode, (r.stdout + r.stderr).strip()[-1500:]))
    return r.stdout


def cache_mounts(image):
    """With $LP_REPO_CACHE_DIR set: the package manager caches of the tool container, one folder per image, so repeated
    builds do not download the distro metadata again. Only for the builders' own tool containers, never for clients."""
    root = os.environ.get(ENV_CACHE, "").strip()
    if not root:
        return []
    d = os.path.join(os.path.abspath(root), re.sub(r"[^A-Za-z0-9.-]+", "_", image))
    pairs = [("apt-lists", "/var/lib/apt/lists"), ("apt-archives", "/var/cache/apt/archives")] if not image.startswith(("fedora", "registry.fedoraproject")) \
        else [("libdnf5", "/var/cache/libdnf5"), ("dnf", "/var/cache/dnf")]
    out = []
    for sub, cont in pairs:
        os.makedirs(os.path.join(d, sub), exist_ok=True)
        out.append((os.path.join(d, sub), cont, "rw"))
    return out


def owner_ids():
    """uid:gid of the caller, so files a root container writes are handed back (no root-owned files in the repo)."""
    try:
        return "%d:%d" % (os.getuid(), os.getgid())
    except AttributeError:   # Windows: docker desktop maps owners itself
        return ""


# ---- client files (what a user downloads or pastes)

def apt_list_line(base_url, suite="stable", component="main", keyring=APT_KEYRING_PATH):
    return "deb [signed-by=%s] %s %s %s\n" % (keyring, base_url.rstrip("/"), suite, component)


def apt_sources(base_url, suite="stable", component="main", keyring=APT_KEYRING_PATH):
    """deb822 .sources (apt >= 1.1; the default format on Debian 13 and Ubuntu 24.04)."""
    return ("Types: deb\nURIs: %s\nSuites: %s\nComponents: %s\nSigned-By: %s\n"
            % (base_url.rstrip("/"), suite, component, keyring))


def yum_repo_file(base_url, key_url=None, repo_id=PACKAGE, pkg_gpgcheck=True, extra_key_urls=()):
    """/etc/yum.repos.d/logicpacks.repo. repo_gpgcheck=1 checks repomd.xml.asc (the metadata), gpgcheck=1 checks each
    package's own signature; both with the same key. skip_if_unavailable=False: Fedora's dnf5 otherwise reports a bad
    repomd.xml signature, skips the repo and exits 0 (seen in the e2e), so a broken or attacked repo would go unnoticed."""
    base = base_url.rstrip("/")
    keys = " ".join([key_url or base + "/" + RPM_KEY] + list(extra_key_urls))   # dnf and yum take several, space-separated
    return ("[%s]\nname=LogicPacks\nbaseurl=%s\nenabled=1\ngpgcheck=%d\nrepo_gpgcheck=1\ngpgkey=%s\n"
            "metadata_expire=6h\nskip_if_unavailable=False\n" % (repo_id, base, 1 if pkg_gpgcheck else 0, keys))


def write(path, data):
    mode = "wb" if isinstance(data, bytes) else "w"
    tmp = path + ".tmp"
    with open(tmp, mode) as f:
        f.write(data)
    os.replace(tmp, path)


def make_readable(root):
    """Static hosts and apt's _apt user read everything: folders 755, files 644."""
    for d, _dirs, files in os.walk(root):
        os.chmod(d, 0o755)
        for fn in files:
            os.chmod(os.path.join(d, fn), 0o644)
