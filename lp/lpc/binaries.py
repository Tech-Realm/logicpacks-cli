"""The native binaries lpc runs (lpws, m70, later cloudflared): resolved per OS/arch from a manifest, downloaded once,
sha256-checked, cached in ~/.logicpacks/bin/<version>/. Manifest format: lpc-manifest.md (release-window), in short:

  {"schema": 1, "version": "0.1.0",
   "files": {"lpws-darwin-arm64": {"url": "lpws-darwin-arm64", "sha256": "<64 hex>", "size": 123456}, ...}}

Keys are <name>-<os>-<arch>, os in darwin|linux|windows, arch in arm64|x64. A url may be relative to the manifest's own URL.

  LPC_BIN_DIR=/path/to/target/release   use local dev builds from that folder as they are (no manifest, no hash)
  LPC_MANIFEST_URL=<url or file path>   another manifest (tests, a staging release)
  LPC_BIN_VERSION=0.1.2                 another binaries version than the one this lpc was released with
"""
import json
import os
import sys

from . import paths

REPO = "Tech-Realm/logicpacks-cli"
BIN_VERSION = "0.1.0"          # the binaries this lpc release was tested with; the lead bumps it per release
TAG = "bin-v{version}"         # GitHub release tag on REPO holding manifest.json + the files
LATEST_TAG = "bin-latest"      # a release re-uploaded (--clobber) with every binaries release: `lpc update` reads it
NAMES = ("lpws", "m70", "cloudflared", "lpmail")


class BinError(Exception):
    pass


def os_arch():
    """('darwin'|'linux'|'windows', 'arm64'|'x64') of this computer."""
    if sys.platform.startswith("win"):
        o = "windows"
        m = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or "AMD64").lower()
    else:
        o = "darwin" if sys.platform == "darwin" else "linux"
        m = os.uname().machine.lower()
    arch = "arm64" if m in ("arm64", "aarch64", "armv8", "armv8l") else "x64" if m in ("x86_64", "amd64", "x64") else m
    return o, arch


def key(name):
    o, a = os_arch()
    return "%s-%s-%s" % (name, o, a)


def exe(name):
    return name + ".exe" if paths.IS_WIN else name


def version():
    return os.environ.get("LPC_BIN_VERSION") or _current().get("version") or BIN_VERSION


def manifest_url(ver=None):
    env = os.environ.get("LPC_MANIFEST_URL")
    if env:
        return env
    tag = LATEST_TAG if ver == "latest" else TAG.format(version=ver or version())
    return "https://github.com/%s/releases/download/%s/manifest.json" % (REPO, tag)


def _current_file():
    return os.path.join(paths.bin_root(), "current.json")


def _current():
    try:
        with open(_current_file(), "rb") as f:
            d = json.loads(f.read() or b"{}")
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_current(d):
    p = _current_file()
    tmp = p + ".%d.tmp" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, p)


def cached(name):
    """The installed path of `name` for this computer, or None, without any network (size checked, not the hash)."""
    d = os.environ.get("LPC_BIN_DIR")
    if d:
        p = os.path.join(os.path.expanduser(d), exe(name))
        return p if os.path.isfile(p) else None
    cur = _current()
    e = (cur.get("files") or {}).get(key(name))
    if not e:
        return None
    p = e.get("path") or ""
    try:
        return p if os.path.getsize(p) == e.get("size") else None
    except OSError:
        return None


def resolve(name, quiet=False):
    """The path of binary `name`: LPC_BIN_DIR, else the cache, else download + verify it now."""
    p = cached(name)
    if p:
        return p
    if os.environ.get("LPC_BIN_DIR"):
        raise BinError("LPC_BIN_DIR is set but has no %s in it (%s)" % (exe(name), os.environ["LPC_BIN_DIR"]))
    return install(name, quiet=quiet)


# ---- manifest + download (only on install: urllib, hashlib are imported here, never on the fast path) ----

def _read_url(url, timeout=30):
    if "://" not in url or url.startswith("file://"):
        p = url[7:] if url.startswith("file://") else url
        with open(p, "rb") as f:
            return f.read()
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "lpc"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _join(base, url):
    if "://" in url or os.path.isabs(url):
        return url
    if "://" in base and not base.startswith("file://"):
        import urllib.parse
        return urllib.parse.urljoin(base, url)
    b = base[7:] if base.startswith("file://") else base
    return os.path.join(os.path.dirname(b), url)


def check_manifest(m):
    """Raise BinError unless `m` follows the schema (lpc-manifest.md)."""
    if not isinstance(m, dict) or not isinstance(m.get("files"), dict) or not m.get("version"):
        raise BinError("bad manifest: needs version and files")
    v = str(m["version"])
    if not v.replace(".", "").replace("-", "").replace("_", "").isalnum() or ".." in v or "/" in v or "\\" in v:
        raise BinError("bad manifest version %r" % v)
    for k, e in m["files"].items():
        if not isinstance(e, dict) or not e.get("url") or not isinstance(e.get("size"), int):
            raise BinError("bad manifest entry %s" % k)
        s = str(e.get("sha256") or "")
        if len(s) != 64 or any(c not in "0123456789abcdef" for c in s.lower()):
            raise BinError("bad manifest entry %s: sha256 must be 64 hex characters" % k)


def fetch_manifest(ver=None):
    url = manifest_url(ver)
    try:
        m = json.loads(_read_url(url, timeout=15))
    except BinError:
        raise
    except Exception as e:
        raise BinError("cannot read the binaries manifest %s: %s" % (url, e))
    check_manifest(m)
    return m, url


def download_verified(url, dest, sha256, size, quiet=True):
    """Download `url` to `dest` (atomic), refusing it unless size and sha256 match. Returns dest."""
    import hashlib
    d = os.path.dirname(dest)
    os.makedirs(d, exist_ok=True)
    tmp = dest + ".%d.part" % os.getpid()
    h = hashlib.sha256()
    n = 0
    try:
        if "://" not in url or url.startswith("file://"):
            src = open(url[7:] if url.startswith("file://") else url, "rb")
        else:
            import urllib.request
            src = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "lpc"}), timeout=60)
        with src, open(tmp, "wb") as out:
            while True:
                b = src.read(1 << 16)
                if not b:
                    break
                n += len(b)
                if n > size:
                    raise BinError("refused %s: larger than the manifest says (%d bytes)" % (os.path.basename(dest), size))
                h.update(b)
                out.write(b)
        if n != size:
            raise BinError("refused %s: %d bytes, the manifest says %d" % (os.path.basename(dest), n, size))
        if h.hexdigest() != sha256.lower():
            raise BinError("refused %s: sha256 does not match the manifest (download tampered or broken); nothing installed"
                           % os.path.basename(dest))
        if not paths.IS_WIN:
            os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
    except BinError:
        raise
    except Exception as e:
        raise BinError("cannot download %s: %s" % (url, e))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return dest


def install(name, ver=None, quiet=False, manifest=None):
    """Download + verify `name` for this computer from the manifest of `ver`; record it in current.json."""
    m, murl = manifest or fetch_manifest(ver)
    k = key(name)
    e = m["files"].get(k)
    if not e:
        raise BinError("no %s build for %s in binaries %s" % (name, k.split("-", 1)[1], m["version"]))
    dest = os.path.join(paths.bin_root(), str(m["version"]), exe(name))
    if not quiet:
        sys.stderr.write("lpc: getting %s %s (%d KB)...\n" % (name, m["version"], e["size"] // 1024))
    download_verified(_join(murl, e["url"]), dest, e["sha256"], e["size"])
    cur = _current()
    if cur.get("version") != str(m["version"]):
        cur = {"version": str(m["version"]), "files": {}}
    cur["manifest"] = murl
    cur.setdefault("files", {})[k] = {"path": dest, "sha256": e["sha256"].lower(), "size": e["size"]}
    _save_current(cur)
    return dest


def verify_cached(name):
    """Re-hash the cached `name` against what was recorded at install: (ok, detail)."""
    import hashlib
    if os.environ.get("LPC_BIN_DIR"):
        p = cached(name)
        return (bool(p), p or "missing in LPC_BIN_DIR")
    e = (_current().get("files") or {}).get(key(name))
    if not e:
        return False, "not installed"
    try:
        with open(e["path"], "rb") as f:
            ok = hashlib.sha256(f.read()).hexdigest() == e["sha256"]
    except OSError:
        return False, "missing (%s)" % e.get("path")
    return ok, e["path"] if ok else "sha256 changed since install: run lpc update"


def update(names=None, ver="latest", quiet=False):
    """Install the binaries of `ver` (default the latest release) that this computer already uses, or `names`."""
    m = fetch_manifest(ver)
    have = [n for n in NAMES if (_current().get("files") or {}).get(key(n))]
    todo = names or have or ["lpws"]
    out = []
    for n in todo:
        if key(n) in m[0]["files"]:
            out.append((n, install(n, quiet=quiet, manifest=m)))
    return m[0]["version"], out
