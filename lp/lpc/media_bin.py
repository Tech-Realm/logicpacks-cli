"""What Creative Studio needs on this computer, found or fetched: the m70 binary, its read-only assets (examples + the default
pack, ~6 MB, fetched once and sha256-checked) and, optionally, ffmpeg (only to trim long reference clips).

    m70()        path of the m70 binary, or raises LpError with what to do
    assets()     path of the assets folder, or None (Creative Studio works without: no examples, no default pack)
    ffmpeg()     path of an ffmpeg (PATH, then ~/.logicpacks/bin), or None. Optional.

Where binaries come from is the lpc installer's job (~/.logicpacks/bin, from GitHub Releases); here they are only looked for.
LPC_M70, LPC_M70_ASSETS and M70_FFMPEG override.
"""
import hashlib
import io
import os
import shutil
import sys
import tarfile
import urllib.request

from ..util import LpError

# The assets as they ship next to the hosted m70 (/opt/lpd/m-init/m70/assets, 17 Dec), packed reproducibly. The release lead
# uploads this file to the logicpacks-cli release; until then lpc runs without them.
ASSETS = {
    "name": "m70-assets-20261217",
    "url": "https://github.com/Tech-Realm/logicpacks-cli/releases/download/m70-assets-20261217/m70-assets-20261217.tar.gz",
    "sha256": "e7476f4460fee5c8744f362ca88d8c1a6c81a212ec7644f3497041b974a5be13",
    "max_bytes": 32 * 1024 * 1024,
}


def _exe(name):
    return name + (".exe" if os.name == "nt" else "")


def bin_dir():
    from .. import util
    return util.path("bin")


def _which(name):
    return shutil.which(_exe(name)) or shutil.which(name)


def m70():
    p = os.environ.get("LPC_M70")
    if p:
        if os.path.isfile(p):
            return p
        raise LpError("LPC_M70 points at %s, which is not there" % p)
    try:
        from . import binaries          # lpc's binaries manifest: cached, else downloaded + sha256-checked now
    except ImportError:
        binaries = None
    if binaries is not None:
        try:
            c = binaries.cached("m70")
            if c:
                return c
        except Exception:
            pass
    for c in (os.path.join(bin_dir(), _exe("m70")), _which("m70")):
        if c and os.path.isfile(c):
            return c
    if binaries is not None and not os.environ.get("LPC_NO_FETCH"):
        try:
            return binaries.resolve("m70", quiet=True)
        except Exception:
            pass
    raise LpError("Creative Studio (m70) is not installed on this computer yet: run lpc update")


def _safe_members(tf, dest):
    root = os.path.realpath(dest)
    for m in tf.getmembers():
        if not (m.isfile() or m.isdir()):
            continue                         # no links, devices or fifos from an archive
        target = os.path.realpath(os.path.join(root, m.name))
        if not (target == root or target.startswith(root + os.sep)):
            continue
        yield m


def assets(fetch=True, opener=None):
    """The assets folder (has samples/samples.json), fetched once into ~/.logicpacks/m70-assets/<name>; None when not there and not
    fetchable (offline, or not uploaded yet). Never raises."""
    p = os.environ.get("LPC_M70_ASSETS")
    if p:
        return p if os.path.isdir(p) else None
    from .. import util
    dest = util.path("m70-assets", ASSETS["name"])
    if os.path.isfile(os.path.join(dest, "samples", "samples.json")):
        return dest
    if not fetch or "%" in ASSETS["sha256"]:
        return None
    try:
        req = urllib.request.Request(ASSETS["url"], headers={"User-Agent": "lpc"})
        with (opener or urllib.request.urlopen)(req, timeout=60) as r:
            raw = r.read(ASSETS["max_bytes"] + 1)
        if len(raw) > ASSETS["max_bytes"] or hashlib.sha256(raw).hexdigest() != ASSETS["sha256"]:
            return None
        tmp = dest + ".part"
        if os.path.isdir(tmp) and tmp.endswith(ASSETS["name"] + ".part"):
            shutil.rmtree(tmp, ignore_errors=True)       # our own half-done unpack from an earlier try
        os.makedirs(tmp, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            for m in _safe_members(tf, tmp):
                tf.extract(m, tmp)
        if not os.path.isfile(os.path.join(tmp, "samples", "samples.json")):
            return None
        os.replace(tmp, dest)
        return dest
    except Exception:
        return None


def ffmpeg():
    p = os.environ.get("M70_FFMPEG")
    if p:
        return p if os.path.isfile(p) else None
    for c in (_which("ffmpeg"), os.path.join(bin_dir(), _exe("ffmpeg"))):
        if c and os.path.isfile(c):
            return c
    return None


def platform_tag():
    import platform
    m = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(m, m)
    osn = "windows" if os.name == "nt" else "macos" if sys.platform == "darwin" else "linux"
    return "%s-%s" % (osn, arch)
