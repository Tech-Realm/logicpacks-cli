"""cloudflared for `lpc share`: one pinned release from Cloudflare's GitHub releases, per OS/arch, sha256-checked before it
is ever run, cached in ~/.logicpacks/bin/cloudflared-<version>[.exe].

  LPC_CLOUDFLARED=/path/to/cloudflared   use that binary as it is (a dev copy, a package manager's; no download, no hash)

The hashes below are the ones GitHub lists for the release assets (api.github.com/repos/cloudflare/cloudflared/releases,
"digest"), copied when the version was pinned. A download whose hash differs is deleted and refused. To move to a newer
release: change VERSION and SHA256 together (the test checks every supported OS/arch has a hash).
"""
import hashlib
import os
import stat
import sys
import tarfile

VERSION = "2026.12.2"
URL = "https://github.com/cloudflare/cloudflared/releases/download/{version}/{asset}"
SHA256 = {
    "cloudflared-darwin-arm64.tgz": "9a01239dc2fbdb1af4b7ea7230db612069ae2e6a2ca4466ee70e18b04b7156e3",
    "cloudflared-darwin-amd64.tgz": "f64432dc7b116f78f70853900cc2bb2fd8bc2d9b38acd704b23dcdce2cacfa97",
    "cloudflared-linux-amd64": "758796d8fdea3c095a6899865e50a7a80b99d12d63a6e0e881ac14dcb1da51c2",
    "cloudflared-linux-arm64": "4dcab96c353485a9b7f3919c2762f2875560553469460c821a696b6f16e2d947",
    "cloudflared-linux-arm": "e175a36a85d351d0eb2078bd1f7b7b1ce65330644ab85ce30849244f4eb60010",
    "cloudflared-linux-386": "ebd67ce26bd6853563b4c1d54ab08f9a48dae125a5de07fd3274c9e1dccc85a2",
    "cloudflared-windows-amd64.exe": "6957105acaf646bd45a85f651057bde93738a7124dc41d6324f8abfe530a7264",
    "cloudflared-windows-386.exe": "017709a6d7e6bebb1e6691a0e856002a78ba1431531a31495ce85a04c69305b1",
}
IS_WIN = sys.platform.startswith("win")


class CfError(Exception):
    pass


def asset(platform=None, machine=None):
    """The release asset for this computer (or the given sys.platform / machine)."""
    platform = platform or sys.platform
    if machine is None:
        if platform.startswith("win"):
            machine = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or "AMD64"
        else:
            machine = os.uname().machine
    m = machine.lower()
    arch = ("arm64" if m in ("arm64", "aarch64", "armv8", "armv8l") else "amd64" if m in ("x86_64", "amd64", "x64")
            else "386" if m in ("i386", "i686", "x86") else "arm" if m.startswith("arm") else m)
    if platform == "darwin":
        name = "cloudflared-darwin-%s.tgz" % arch
    elif platform.startswith("win"):
        name = "cloudflared-windows-%s.exe" % ("386" if arch == "386" else "amd64")   # Windows on arm64 runs the amd64 build
    else:
        name = "cloudflared-linux-%s" % arch
    if name not in SHA256:
        raise CfError("no cloudflared build for %s/%s; install it yourself and set LPC_CLOUDFLARED=/path/to/cloudflared" % (platform, machine))
    return name


def bin_dir():
    h = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    d = os.path.join(h, "bin")
    os.makedirs(d, exist_ok=True)
    return d


def target():
    return os.path.join(bin_dir(), "cloudflared-%s%s" % (VERSION, ".exe" if IS_WIN else ""))


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _rm(p):
    try:
        os.remove(p)
    except OSError:
        pass


def _fetch(url, dest, sha256, opener=None, progress=None):
    """Download + sha256 check through lp/lpc/netfetch.py (short timeouts, resume, plain words). Raises netfetch.NetError."""
    from . import netfetch
    return netfetch.download(url, dest, sha256, opener=opener, progress=progress)


def _mb(n):
    return "%.1f MB" % (n / 1e6)


def _progress(say):
    """A slow link: one line every few seconds so a long download never looks like a hang."""
    if not say:
        return None
    return lambda have, end: say("  cloudflared: %s%s so far" % (_mb(have), " of %s" % _mb(end) if end else ""))


def ensure(say=None, opener=None):
    """Path of a verified cloudflared, downloading it once. `say` gets one line for the person when a download happens."""
    own = os.environ.get("LPC_CLOUDFLARED")
    if own:
        if not os.path.isfile(own):
            raise CfError("LPC_CLOUDFLARED=%s is not a file" % own)
        return own
    out = target()
    mark = out + ".sha256"     # the hash of the downloaded asset it came from, checked again on every use of the cache
    name = asset()
    if os.path.isfile(out) and os.path.isfile(mark):
        with open(mark, encoding="utf-8") as f:
            if f.read().strip() == "%s %s" % (SHA256[name], _sha(out)):
                return out
    if say:
        say("Getting cloudflared %s (one time, from Cloudflare's GitHub releases)..." % VERSION)
    from . import netfetch
    tmp = out + ".download"      # written only once its sha256 matches; a broken download resumes from tmp + ".part"
    _rm(tmp)
    try:
        _fetch(URL.format(version=VERSION, asset=name), tmp, SHA256[name], opener, _progress(say))
    except netfetch.NetError as e:
        _rm(tmp)
        if e.kind == "sha256":
            raise CfError("the cloudflared download does not match its published sha256 (got %s); nothing was run"
                          % str(e.got or "")[:16])
        if e.network:
            raise CfError("could not download cloudflared: %s. It comes from Cloudflare's GitHub releases; check the "
                          "connection (or a proxy), or install cloudflared yourself and set LPC_CLOUDFLARED=/path/to/it" % e)
        raise CfError("could not download cloudflared: %s" % e)
    if name.endswith(".tgz"):
        binp = out + ".x"
        _rm(binp)
        try:
            with tarfile.open(tmp, "r:gz") as t:
                m = next((x for x in t.getmembers() if x.isfile() and os.path.basename(x.name) == "cloudflared"), None)
                if m is None:
                    raise CfError("the cloudflared archive has no cloudflared in it")
                src = t.extractfile(m)
                with open(binp, "wb") as f:
                    f.write(src.read())
        finally:
            _rm(tmp)
    else:
        binp = tmp
    if not IS_WIN:
        os.chmod(binp, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    os.replace(binp, out)
    with open(mark, "w", encoding="utf-8") as f:
        f.write("%s %s" % (SHA256[name], _sha(out)))
    return out
