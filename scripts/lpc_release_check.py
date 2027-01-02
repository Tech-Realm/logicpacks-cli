#!/usr/bin/env python3
"""Read-only release readiness check: what the one-line lpc install gives on each OS today.

    python3 scripts/lpc_release_check.py                 # human summary, one block per platform
    python3 scripts/lpc_release_check.py --json          # one JSON object on stdout (agents, CI)
    python3 scripts/lpc_release_check.py --platform windows-x64 --platform macos-arm64

It follows the same chain a user's one-line install follows, with plain GET requests only (nothing is installed,
uploaded or changed anywhere):

  1. the installer the site serves today: https://logicpacks.io/install.sh (macOS, Linux) and install.ps1 (Windows).
     Is it the lpc installer, which logicpacks version does it pin, is it the same file as this checkout's install/?
  2. uv: the pinned uv build for each target exists on GitHub and its published SHA-256 matches the installer's pin.
  3. PyPI: the pinned logicpacks version is published, allows Python 3.12 (the installer's Python), and its wheel has
     the `lpc` console script. The wheel's own lp/lpc/binaries.py says which native binaries version lpc fetches.
  4. native binaries: the GitHub release bin-v<version> on Tech-Realm/logicpacks-cli has a manifest.json with
     lpws (lpc ., lpc code) and m70 (lpc creative) for each OS/arch, and the files answer with the manifest's size.
     Each file is downloaded and its SHA-256 compared with the manifest, as lpc does (--sizes-only: size only).
     fetch: the installer's "download the native parts now" command exists in the pinned wheel (a warning if not:
     lpc fetches them on first run). A live installer whose text differs from this checkout but has the same pins is
     fine (the site can carry an installer fix made after the branch, e.g. 1.1.0's lpc/fetch-fix).
  5. extras (do not change a platform's verdict): the LogicPacks API (sign-in and credits; lpc works without it on own
     keys and says so), the Homebrew formula (version, sha256 vs PyPI's sdist, the command its caveat names),
     bin-latest (lpc update), GitHub release v<pin> (Latest, SHA256SUMS vs PyPI), /lpc/llms.txt vs the wheel's llms.txt,
     the /download page's SHA-256 list vs the real files, the Creative Studio assets (lp/lpc/media_bin.py pin) and
     cloudflared per platform (lp/lpc/cloudflared.py pins vs the GitHub API's published digests).

Every check carries its evidence in --json (url, http, expected_sha256, found_sha256; binaries: one row per file);
the human output prints it for checks that are not ok (--evidence: for all).

Verdicts per platform: ready (everything the one-liner needs is there), partial (lpc installs but something it needs
is missing, e.g. no workspace server for that OS), broken (the one-liner fails), unknown (a needed service did not
answer: the check could not tell).

Exit codes (lpc's table): 0 every platform checked is ready, 1 at least one is not, 2 bad arguments,
12 nothing needed could be reached (no network?).

Endpoints can point elsewhere (tests, a staging mirror): --site, --pypi, --github, --uv-base, --raw, --api,
--github-api, or the same names as LPC_RC_SITE, LPC_RC_PYPI, LPC_RC_GITHUB, LPC_RC_UV_BASE, LPC_RC_RAW, LPC_RC_API,
LPC_RC_GITHUB_API.
Standard library only; runs on any Python 3.8+.
"""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = "lpc-release-check"
INSTALL_PYTHON = "3.12"          # the Python both installers ask uv for (LPC_PYTHON default)
REQUIRED_BINS = ("lpws", "m70")  # lpws: lpc . / lpc code; m70: lpc creative. cloudflared/lpmail are optional.
OPTIONAL_BINS = ("cloudflared", "lpmail")
WHEEL_MAX = 60 * 1024 * 1024
BIN_MAX = 64 * 1024 * 1024
# wheel files the checker reads: the commands lpc understands, the pinned assets/cloudflared, the packaged llms.txt
WHEEL_SOURCES = ("lp/lpc/cmd_doctor.py", "lp/lpc/cmd_update.py", "lp/lpc/main.py", "lp/lpc/media_bin.py",
                 "lp/lpc/cloudflared.py", "lp/lpc/llms.txt")

# name, manifest os, manifest arch, installer, uv target, uv archive
PLATFORMS = (
    ("macos-arm64", "darwin", "arm64", "sh", "aarch64-apple-darwin", "tar.gz"),
    ("macos-x64", "darwin", "x64", "sh", "x86_64-apple-darwin", "tar.gz"),
    ("linux-x64", "linux", "x64", "sh", "x86_64-unknown-linux-musl", "tar.gz"),
    ("linux-arm64", "linux", "arm64", "sh", "aarch64-unknown-linux-musl", "tar.gz"),
    ("windows-x64", "windows", "x64", "ps1", "x86_64-pc-windows-msvc", "zip"),
    ("windows-arm64", "windows", "arm64", "ps1", "aarch64-pc-windows-msvc", "zip"),
)
PLATFORM_NAMES = tuple(p[0] for p in PLATFORMS)
ONE_LINER = {"sh": "curl -fsSL {site}/install.sh | sh", "ps1": "irm {site}/install.ps1 | iex"}

DEFAULTS = {
    "site": "https://logicpacks.io",
    "pypi": "https://pypi.org",
    "github": "https://github.com",
    "uv_base": "https://github.com/astral-sh/uv/releases/download",
    "raw": "https://raw.githubusercontent.com",
    "api": "https://api.logicpacks.io",
    "github_api": "https://api.github.com",
}
BIN_REPO_DEFAULT = "Tech-Realm/logicpacks-cli"
TAP = "Tech-Realm/homebrew-tap"

OK, WARN, FAIL, UNKNOWN = "ok", "warn", "fail", "unknown"


# ------------------------------------------------------------------ http (GET only)

class Net(Exception):
    """The service did not answer (DNS, refused, timeout, TLS): the check cannot tell."""


class Http:
    def __init__(self, timeout):
        self.timeout = timeout

    def get(self, url, limit=None, headers=None):
        """(status, body bytes, response headers). HTTP errors return their status; no answer raises Net."""
        h = {"User-Agent": UA}
        h.update(headers or {})
        req = urllib.request.Request(url, headers=h, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read(limit + 1 if limit else -1)
                if limit and len(body) > limit:
                    raise Net("%s is larger than %d bytes" % (url, limit))
                return r.status, body, dict(r.headers)
        except urllib.error.HTTPError as e:
            h = dict(e.headers or {})
            e.close()
            return e.code, b"", h
        except Net:
            raise
        except Exception as e:  # URLError, socket.timeout, ssl, ConnectionReset ...
            raise Net("%s: %s" % (url, getattr(e, "reason", None) or e))

    def location(self, url):
        """(status, Location header or None) without following redirects."""
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="GET")
        try:
            with urllib.request.build_opener(NoRedirect).open(req, timeout=self.timeout) as r:
                return r.status, r.headers.get("Location")
        except urllib.error.HTTPError as e:
            loc = (e.headers or {}).get("Location")
            e.close()
            return e.code, loc
        except Exception as e:
            raise Net("%s: %s" % (url, getattr(e, "reason", None) or e))

    def size(self, url):
        """(status, total size or None) of a file, reading at most one byte (Range: bytes=0-0)."""
        h = {"User-Agent": UA, "Range": "bytes=0-0"}
        req = urllib.request.Request(url, headers=h, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                cr = r.headers.get("Content-Range") or ""
                m = re.search(r"/(\d+)\s*$", cr)
                if r.status == 206 and m:
                    return r.status, int(m.group(1))
                cl = r.headers.get("Content-Length")
                return r.status, int(cl) if cl and cl.isdigit() else None
        except urllib.error.HTTPError as e:
            e.close()
            return e.code, None
        except Exception as e:
            raise Net("%s: %s" % (url, getattr(e, "reason", None) or e))


def check(name, status, detail, **extra):
    d = {"name": name, "status": status, "detail": detail}
    d.update({k: v for k, v in extra.items() if v is not None})
    return d


def sha256(b):
    return hashlib.sha256(b).hexdigest()


# ------------------------------------------------------------------ installer parsing

SH_PIN = re.compile(r'^LPC_VERSION_PIN="([^"]+)"', re.M)
SH_UV = re.compile(r'^UV_VERSION="([^"]+)"', re.M)
SH_SUM = re.compile(r'^\s*([a-z0-9_]+-[a-z0-9_-]+)\)\s*echo\s+([0-9a-f]{64})\s*;;', re.M)
PS_PIN = re.compile(r"^\$LpcVersionPin\s*=\s*'([^']+)'", re.M)
PS_UV = re.compile(r"^\$UvVersion\s*=\s*'([^']+)'", re.M)
PS_SUM = re.compile(r"^\s*'([a-z0-9_]+-[a-z0-9_-]+)'\s*=\s*'([0-9a-f]{64})'", re.M)


def parse_installer(kind, text):
    """{'pin', 'uv', 'sums': {target: sha}} or None when this is not the lpc installer (no pin line)."""
    pin_re, uv_re, sum_re = (SH_PIN, SH_UV, SH_SUM) if kind == "sh" else (PS_PIN, PS_UV, PS_SUM)
    pin = pin_re.search(text)
    if not pin:
        return None
    uv = uv_re.search(text)
    return {"pin": pin.group(1), "uv": uv.group(1) if uv else None, "sums": dict(sum_re.findall(text))}


def read_local(kind):
    p = os.path.join(ROOT, "install", "install." + kind)
    try:
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return None


BIN_VERSION_RE = re.compile(r'^BIN_VERSION\s*=\s*"([^"]+)"', re.M)
BIN_REPO_RE = re.compile(r'^REPO\s*=\s*"([^"]+)"', re.M)


def parse_binaries_py(text):
    v = BIN_VERSION_RE.search(text)
    r = BIN_REPO_RE.search(text)
    return (v.group(1) if v else None), (r.group(1) if r else None)


def parse_fetch(text):
    """The lpc command the installer runs to download the native parts (its step 4), ignoring comments:
    'doctor --fetch', 'update --version' (update --version <pin from lpc --version>), 'update', or None."""
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    if re.search(r"\bdoctor\s+--fetch\b", code):
        return "doctor --fetch"
    if re.search(r"\bupdate\s+--version\b", code):
        return "update --version"
    if re.search(r"\$\{?LPC\}?\"?\s+update\b|\$Lpc\s+update\b|\blpc\s+update\b", code):
        return "update"
    return None


def wheel_caps(files):
    """What the wheel's lpc understands, read from its sources (dict name -> text): the commands an installer or the
    brew caveat may tell people to run."""
    doctor, update, main_ = files.get("lp/lpc/cmd_doctor.py", ""), files.get("lp/lpc/cmd_update.py", ""), files.get("lp/lpc/main.py", "")
    return {
        "doctor --fetch": '"--fetch"' in doctor,
        "update --version": '"--version"' in update and "(binaries" in main_,
        "update": bool(update),
    }


def parse_pinned(text, name):
    """A module-level dict literal like ASSETS = {...} or SHA256 = {...} from a wheel source, or None."""
    import ast
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                # ASSETS has 32 * 1024 * 1024 in it: keep the plain string keys
                if isinstance(node.value, ast.Dict):
                    out = {}
                    for k, v in zip(node.value.keys, node.value.values):
                        if isinstance(k, ast.Constant) and isinstance(v, ast.Constant):
                            out[k.value] = v.value
                    return out
                return None
    return None


DOWNLOAD_ROW = re.compile(r">([A-Za-z0-9._-]+)</a></span><code[^>]*>\s*([0-9a-f]{64})\s*</code>")


def parse_download_page(html):
    """{file name: sha256} from the site's /download page (the checksums table)."""
    return dict(DOWNLOAD_ROW.findall(html))


# cloudflared release asset lpc uses per platform (lp/lpc/cloudflared.py asset(): Windows on arm64 runs the amd64 build)
CLOUDFLARED_ASSET = {
    "macos-arm64": "cloudflared-darwin-arm64.tgz", "macos-x64": "cloudflared-darwin-amd64.tgz",
    "linux-x64": "cloudflared-linux-amd64", "linux-arm64": "cloudflared-linux-arm64",
    "windows-x64": "cloudflared-windows-amd64.exe", "windows-arm64": "cloudflared-windows-amd64.exe",
}


# ------------------------------------------------------------------ the checker

class Checker:
    def __init__(self, ep, timeout=15.0, wheel=True, verify_files=True, sizes_only=False):
        self.ep = {k: v.rstrip("/") for k, v in ep.items()}
        self.http = Http(timeout)
        self.wheel = wheel
        self.verify_files = verify_files
        self.sizes_only = sizes_only
        self.notes = []

    # 1. installers -------------------------------------------------------
    def installer(self, kind):
        url = "%s/install.%s" % (self.ep["site"], kind)
        local = read_local(kind)
        lp = parse_installer(kind, local.decode("utf-8", "replace")) if local else None
        info = {"kind": kind, "url": url, "repo": lp, "live": None, "source": None}
        try:
            st, body, _h = self.http.get(url, limit=2 * 1024 * 1024)
        except Net as e:
            info["source"] = "repo" if lp else None
            info["check"] = check("installer", UNKNOWN, "the site did not answer (%s); using this checkout's pins" % e, url=url)
            return info
        if st != 200:
            info["source"] = "repo" if lp else None
            info["check"] = check("installer", FAIL, "the site answers HTTP %d for install.%s: the one-liner fails" % (st, kind), url=url)
            return info
        text = body.decode("utf-8", "replace")
        live = parse_installer(kind, text)
        if not live:
            info["source"] = "repo" if lp else None
            old = "lp.pyz" in text
            info["legacy"] = old
            info["check"] = check("installer", FAIL, "the site serves %s, not the lpc installer (no version pin line): "
                                  "the one-liner does not install lpc" % ("the older lp installer (lp.pyz)" if old else "another script"),
                                  url=url, sha256=sha256(body), legacy=old)
            return info
        info["live"], info["source"] = live, "live"
        info["sha256"] = sha256(body)
        info["fetch"] = parse_fetch(text)
        same = local is not None and sha256(local) == sha256(body)
        # What matters to a user is what the live file pins (logicpacks, uv, uv sums) and whether its commands exist
        # in the pinned wheel (the "fetch" check). A text-only difference from this checkout is not a problem: the
        # site may carry an installer fix made after the branch was cut (1.1.0: lpc/fetch-fix 350f0799).
        if same:
            detail = "lpc installer, pins logicpacks %s, uv %s; same file as install/install.%s here" % (live["pin"], live["uv"], kind)
            st_ = OK
        elif lp:
            diffs = [k for k in ("pin", "uv", "sums") if lp.get(k) != live.get(k)]
            if diffs:
                detail = "lpc installer, pins logicpacks %s, uv %s; its pins differ from install/install.%s here (repo: %s)" % (
                    live["pin"], live["uv"], kind, ", ".join("%s %s" % (k, lp[k] if k != "sums" else "other uv sums") for k in diffs))
                st_ = WARN
            else:
                detail = "lpc installer, pins logicpacks %s, uv %s; same pins as install/install.%s here (text differs)" % (
                    live["pin"], live["uv"], kind)
                st_ = OK
        else:
            detail = "lpc installer, pins logicpacks %s, uv %s" % (live["pin"], live["uv"])
            st_ = OK
        info["check"] = check("installer", st_, detail, url=url, http=st, found_sha256=sha256(body),
                              expected_sha256=sha256(local) if local is not None else None, same_as_repo=same)
        return info

    # 2. uv ------------------------------------------------------------------
    def uv(self, inst, target, ext):
        pins = inst.get("live") or inst.get("repo")
        if not pins or not pins.get("uv"):
            return check("uv", UNKNOWN, "no uv pin known for %s (installer unreadable)" % target)
        want = (pins.get("sums") or {}).get(target)
        asset = "uv-%s.%s" % (target, ext)
        url = "%s/%s/%s" % (self.ep["uv_base"], pins["uv"], asset)
        if not want:
            return check("uv", FAIL, "the installer has no uv SHA-256 for %s: it stops unless uv is already installed" % target, url=url)
        try:
            st, body, _h = self.http.get(url + ".sha256", limit=4096)
        except Net as e:
            return check("uv", UNKNOWN, "GitHub did not answer for uv %s (%s)" % (pins["uv"], e), url=url)
        if st != 200:
            return check("uv", FAIL, "uv %s has no %s on GitHub (HTTP %d): the installer stops unless uv is already installed"
                         % (pins["uv"], asset, st), url=url)
        got = (body.decode("ascii", "replace").split() or [""])[0].lower()
        if got != want:
            return check("uv", FAIL, "uv %s %s: published SHA-256 %s... but the installer pins %s...: the installer refuses it"
                         % (pins["uv"], asset, got[:12], want[:12]), url=url + ".sha256", http=st, expected_sha256=want, found_sha256=got)
        return check("uv", OK, "uv %s %s, SHA-256 matches the pin" % (pins["uv"], asset), url=url + ".sha256", http=st,
                     expected_sha256=want, found_sha256=got)

    # 3. PyPI ----------------------------------------------------------------
    def pypi(self, pin):
        """{'check': ..., 'bin_version', 'bin_repo', 'bin_source', 'latest'} for logicpacks==pin."""
        res = {"pin": pin, "bin_version": None, "bin_repo": None, "bin_source": None, "latest": None,
               "caps": None, "sources": {}, "wheel_sha256": None, "sdist_sha256": None, "wheel_name": None, "sdist_name": None}
        base = self.ep["pypi"]
        try:
            st, body, _h = self.http.get("%s/pypi/logicpacks/json" % base, limit=20 * 1024 * 1024)
            if st == 200:
                res["latest"] = (json.loads(body).get("info") or {}).get("version")
            st, body, _h = self.http.get("%s/pypi/logicpacks/%s/json" % (base, pin), limit=20 * 1024 * 1024)
        except (Net, ValueError) as e:
            res["check"] = check("pypi", UNKNOWN, "PyPI did not answer (%s)" % e)
            return res
        if st == 404:
            res["check"] = check("pypi", FAIL, "logicpacks %s is not on PyPI (latest there: %s): `uv tool install logicpacks==%s` fails"
                                 % (pin, res["latest"] or "none", pin))
            return res
        if st != 200:
            res["check"] = check("pypi", UNKNOWN, "PyPI answered HTTP %d for logicpacks %s" % (st, pin))
            return res
        try:
            d = json.loads(body)
        except ValueError:
            res["check"] = check("pypi", UNKNOWN, "PyPI sent unreadable JSON for logicpacks %s" % pin)
            return res
        info = d.get("info") or {}
        files = d.get("urls") or []
        live_files = [f for f in files if not f.get("yanked")]
        if not live_files:
            res["check"] = check("pypi", FAIL, "logicpacks %s is on PyPI but has no (unyanked) files" % pin)
            return res
        rp = info.get("requires_python") or ""
        if rp and not python_allowed(rp, INSTALL_PYTHON):
            res["check"] = check("pypi", FAIL, "logicpacks %s requires Python %s but the installer uses %s" % (pin, rp, INSTALL_PYTHON))
            return res
        sd = next((f for f in live_files if f.get("packagetype") == "sdist"), None)
        if sd:
            res["sdist_sha256"], res["sdist_name"] = (sd.get("digests") or {}).get("sha256"), sd.get("filename")
        wheels = [f for f in live_files if f.get("packagetype") == "bdist_wheel" and f.get("filename", "").endswith("-py3-none-any.whl")]
        if wheels:
            res["wheel_sha256"], res["wheel_name"] = (wheels[0].get("digests") or {}).get("sha256"), wheels[0].get("filename")
        if not wheels:
            res["check"] = check("pypi", WARN, "logicpacks %s has no py3-none-any wheel (uv builds the sdist: slower, needs a compiler for deps)" % pin)
            return res
        if not self.wheel:
            res["check"] = check("pypi", OK, "logicpacks %s is on PyPI with a wheel (wheel contents not checked: --no-wheel)" % pin)
            return res
        w = wheels[0]
        if (w.get("size") or 0) > WHEEL_MAX:
            res["check"] = check("pypi", WARN, "logicpacks %s wheel is %d bytes: not downloaded" % (pin, w["size"]))
            return res
        try:
            st, wb, _h = self.http.get(w["url"], limit=WHEEL_MAX)
        except Net as e:
            res["check"] = check("pypi", UNKNOWN, "could not download the logicpacks %s wheel (%s)" % (pin, e), url=w.get("url"))
            return res
        if st != 200:
            res["check"] = check("pypi", UNKNOWN, "the logicpacks %s wheel answers HTTP %d" % (pin, st), url=w.get("url"))
            return res
        want = (w.get("digests") or {}).get("sha256")
        got = sha256(wb)
        ev = dict(url=w.get("url"), http=st, expected_sha256=want, found_sha256=got)
        if want and got != want:
            res["check"] = check("pypi", FAIL, "the logicpacks %s wheel does not match PyPI's SHA-256" % pin, **ev)
            return res
        try:
            z = zipfile.ZipFile(io.BytesIO(wb))
            names = z.namelist()
            ep_name = next((n for n in names if n.endswith(".dist-info/entry_points.txt")), None)
            eps = z.read(ep_name).decode("utf-8", "replace") if ep_name else ""
            bp = z.read("lp/lpc/binaries.py").decode("utf-8", "replace") if "lp/lpc/binaries.py" in names else ""
            for n in WHEEL_SOURCES:
                if n in names:
                    res["sources"][n] = z.read(n) if n.endswith(".txt") else z.read(n).decode("utf-8", "replace")
        except (zipfile.BadZipFile, KeyError, OSError) as e:
            res["check"] = check("pypi", FAIL, "the logicpacks %s wheel is unreadable (%s)" % (pin, e), url=w.get("url"))
            return res
        if not re.search(r"^\s*lpc\s*=", eps, re.M):
            res["check"] = check("pypi", FAIL, "logicpacks %s is on PyPI but its wheel has no `lpc` command (console_scripts): "
                                 "the install ends without lpc" % pin, url=w.get("url"))
            return res
        bv, br = parse_binaries_py(bp)
        res["bin_version"], res["bin_repo"], res["bin_source"] = bv, br, ("wheel" if bv else None)
        res["caps"] = wheel_caps({k: v for k, v in res["sources"].items() if isinstance(v, str)})
        res["check"] = check("pypi", OK, "logicpacks %s on PyPI, wheel has `lpc`%s" % (
            pin, (", native binaries v%s" % bv) if bv else " (no lp/lpc/binaries.py in it)"), **ev)
        return res

    # 4. native binaries -----------------------------------------------------
    def manifest(self, repo, tag):
        url = "%s/%s/releases/download/%s/manifest.json" % (self.ep["github"], repo, tag)
        res = {"url": url, "tag": tag, "files": None}
        try:
            st, body, _h = self.http.get(url, limit=2 * 1024 * 1024)
        except Net as e:
            res["check"] = check("binaries", UNKNOWN, "GitHub did not answer for %s (%s)" % (tag, e), url=url)
            return res
        res["http"] = st
        if st != 200:
            res["check"] = check("binaries", FAIL, "no release %s with a manifest.json on %s (HTTP %d)" % (tag, repo, st), url=url)
            return res
        try:
            m = json.loads(body)
            if not isinstance(m, dict) or not isinstance(m.get("files"), dict):
                raise ValueError("no files")
        except ValueError as e:
            res["check"] = check("binaries", FAIL, "the %s manifest.json is not valid (%s): lpc refuses it" % (tag, e), url=url)
            return res
        res["files"], res["version"] = m["files"], m.get("version")
        res["check"] = check("binaries", OK, "%s manifest lists %d files" % (tag, len(m["files"])), url=url)
        return res

    def file_size(self, man_url, entry):
        """(status, detail, evidence) for one manifest file: the whole file is downloaded and its SHA-256 compared with
        the manifest, as lpc does before it runs it (--sizes-only: a one-byte range GET, size only)."""
        u = str(entry.get("url") or "")
        full = u if "://" in u else man_url.rsplit("/", 1)[0] + "/" + u
        want = str(entry.get("sha256") or "")
        ev = {"url": full, "expected_sha256": want, "expected_size": entry.get("size")}
        try:
            if self.sizes_only:
                st, size = self.http.size(full)
                got = None
            else:
                st, body, _h = self.http.get(full, limit=BIN_MAX)
                size, got = (len(body), sha256(body)) if st == 200 else (None, None)
        except Net as e:
            return UNKNOWN, "did not answer (%s)" % e, ev
        ev.update(http=st, found_size=size, found_sha256=got)
        if st not in (200, 206):
            return FAIL, "HTTP %d" % st, ev
        if size is not None and entry.get("size") is not None and size != entry.get("size"):
            return FAIL, "size %d, manifest says %s (lpc refuses it)" % (size, entry.get("size")), ev
        if got is not None and got != want:
            return FAIL, "SHA-256 %s..., manifest says %s... (lpc refuses it)" % (got[:12], want[:12]), ev
        return OK, "%s bytes%s" % (size if size is not None else "?", ", SHA-256 matches" if got else ""), ev

    def binaries_for(self, man, o, a, sizes):
        if man.get("files") is None:
            c = dict(man["check"])
            return c
        files = man["files"]
        missing, bad, have, evidence = [], [], [], []
        for n in REQUIRED_BINS:
            k = "%s-%s-%s" % (n, o, a)
            e = files.get(k)
            if not isinstance(e, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(e.get("sha256") or "")):
                missing.append(n)
                continue
            st, d, ev = sizes.get(k, (OK, "not fetched", None))
            if ev:
                evidence.append(dict(ev, file=k, status=st))
            if st != OK:
                bad.append("%s %s" % (n, d))
            else:
                have.append(n)
        opt = [n for n in OPTIONAL_BINS if ("%s-%s-%s" % (n, o, a)) in files]
        tag = man["tag"]
        ev = evidence or None
        if missing:
            what = {"lpws": "lpc . / lpc code (workspace server)", "m70": "lpc creative (Creative Studio)"}
            other = [x for x in ("x64", "arm64") if x != a and all(("%s-%s-%s" % (n, o, x)) in files for n in missing)]
            hint = ""
            if o == "windows" and a == "arm64" and other:
                # Windows 11 on Arm runs x64 programs under emulation; lpc's own cloudflared.py already uses the amd64
                # build there, but binaries.py asks for windows-arm64 and has no fallback
                hint = " (the %s builds exist and Windows on Arm can run them under emulation, but lpc asks for %s-%s)" % (other[0], o, a)
            return check("binaries", FAIL, "%s has no %s for %s-%s: %s cannot start%s" % (
                tag, " or ".join(missing), o, a, "; ".join(what[n] for n in missing), hint), url=man["url"], missing=missing,
                http=man.get("http"), files=ev)
        if bad:
            st = UNKNOWN if all("did not answer" in b for b in bad) else FAIL
            return check("binaries", st, "%s files for %s-%s: %s" % (tag, o, a, "; ".join(bad)), url=man["url"], files=ev)
        return check("binaries", OK, "%s has %s for %s-%s%s%s" % (tag, ", ".join(have), o, a,
                     (" (+ %s)" % ", ".join(opt)) if opt else "",
                     ", SHA-256 of each matches the manifest" if ev and all(e.get("found_sha256") for e in ev) else ""),
                     url=man["url"], files=ev)

    # 5. extras --------------------------------------------------------------
    def brew(self, pin, py=None):
        """The tap's formula: which logicpacks sdist, its sha256 against PyPI's, and that its caveat names a command the
        pinned lpc has."""
        py = py or {}
        url = "%s/%s/HEAD/Formula/lpc.rb" % (self.ep["raw"], TAP)
        try:
            st, body, _h = self.http.get(url, limit=256 * 1024)
        except Net as e:
            return check("brew", UNKNOWN, "GitHub did not answer (%s)" % e, url=url)
        if st != 200:
            return check("brew", WARN, "no Formula/lpc.rb in %s (HTTP %d): `brew install` is not an option yet" % (TAP, st), url=url, http=st)
        text = body.decode("utf-8", "replace")
        m = re.search(r"logicpacks-([0-9][0-9A-Za-z.+-]*?)\.tar\.gz", text)
        v = m.group(1) if m else None
        hm = re.search(r'^\s*sha256\s+"([0-9a-f]{64})"', text, re.M)
        got = hm.group(1) if hm else None
        want = py.get("sdist_sha256") if v == pin else None
        ev = dict(url=url, http=st, version=v, expected_sha256=want, found_sha256=got)
        if v and pin and v != pin:
            return check("brew", WARN, "the tap's lpc formula is logicpacks %s, the installer pins %s" % (v, pin), **ev)
        if want and got and want != got:
            return check("brew", WARN, "the tap's formula sha256 %s... is not PyPI's logicpacks %s sdist %s...: brew refuses the download"
                         % (got[:12], v, want[:12]), **ev)
        caps = py.get("caps") or {}
        cav = text[text.find("def caveats"):] if "def caveats" in text else ""
        told = parse_fetch(cav) if cav else None
        if told and caps and not caps.get(told):
            return check("brew", WARN, "the formula's caveat tells people to run `lpc %s`, which logicpacks %s does not have" % (told, v), **ev)
        return check("brew", OK, "the tap has lpc (logicpacks %s)%s%s" % (
            v or "?", ", sha256 matches PyPI's sdist" if want and got == want else "",
            (", caveat's `lpc %s` exists" % told) if told and caps else ""), **ev)

    def fetch_step(self, inst, py):
        """Does the installer's "download the native parts now" command (step 4) exist in the pinned lpc? If not, the
        installer prints a warning and lpc fetches the parts on first run instead: a warning, never a verdict change."""
        told = inst.get("fetch")
        caps = (py or {}).get("caps")
        if not inst.get("live") or caps is None:
            return None
        if told is None:
            return check("fetch", WARN, "the installer does not download the native parts during the install; lpc fetches them on first run")
        if caps.get(told):
            return check("fetch", OK, "the installer's `lpc %s` exists in logicpacks %s: native parts download during the install" % (told, py["pin"]))
        return check("fetch", WARN, "the installer runs `lpc %s`, which logicpacks %s does not have: it warns, and lpc fetches the "
                     "native parts on first run instead" % (told, py["pin"]))

    def llms(self, py):
        """{site}/lpc/llms.txt is the llms.txt the pinned wheel ships (lp/lpc/llms.txt)."""
        url = self.ep["site"] + "/lpc/llms.txt"
        want_b = ((py or {}).get("sources") or {}).get("lp/lpc/llms.txt")
        want = sha256(want_b) if isinstance(want_b, bytes) else None
        try:
            st, body, _h = self.http.get(url, limit=1024 * 1024)
        except Net as e:
            return check("llms.txt", UNKNOWN, "the site did not answer (%s)" % e, url=url)
        got = sha256(body) if st == 200 else None
        ev = dict(url=url, http=st, expected_sha256=want, found_sha256=got)
        if st != 200:
            return check("llms.txt", WARN, "the site answers HTTP %d for /lpc/llms.txt: agents cannot read lpc's guide there" % st, **ev)
        if want and got != want:
            return check("llms.txt", WARN, "/lpc/llms.txt differs from the llms.txt in logicpacks %s" % py["pin"], **ev)
        return check("llms.txt", OK, "/lpc/llms.txt is served%s" % (
            (" and is the same file logicpacks %s ships" % py["pin"]) if want else ""), **ev)

    def gh_release(self, pin, py):
        """GitHub release v<pin> on the CLI repo is the latest and its SHA256SUMS list PyPI's wheel and sdist."""
        py = py or {}
        base = "%s/%s/releases" % (self.ep["github"], BIN_REPO_DEFAULT)
        try:
            st, loc = self.http.location(base + "/latest")
            st2, body, _h = self.http.get("%s/download/v%s/SHA256SUMS" % (base, pin), limit=64 * 1024)
        except Net as e:
            return check("github", UNKNOWN, "GitHub did not answer (%s)" % e, url=base)
        latest = (re.search(r"/tag/([^/?#]+)$", loc or "") or [None, None])[1]
        sums = {}
        for line in body.decode("utf-8", "replace").splitlines() if st2 == 200 else []:
            parts = line.split()
            if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
                sums[parts[1].lstrip("*")] = parts[0]
        url = "%s/download/v%s/SHA256SUMS" % (base, pin)
        bad = []
        for kind in ("wheel", "sdist"):
            name, want = py.get(kind + "_name"), py.get(kind + "_sha256")
            if name and want and sums.get(name) and sums[name] != want:
                bad.append("%s %s... (PyPI %s...)" % (name, sums[name][:12], want[:12]))
        ev = dict(url=url, http=st2, latest=latest, sums=sums or None)
        if st2 != 200:
            return check("github", WARN, "no GitHub release v%s with SHA256SUMS on %s (HTTP %d)" % (pin, BIN_REPO_DEFAULT, st2), **ev)
        if bad:
            return check("github", WARN, "GitHub release v%s SHA256SUMS differ from PyPI: %s" % (pin, "; ".join(bad)), **ev)
        if latest and latest != "v%s" % pin:
            return check("github", WARN, "GitHub release v%s exists but Latest is %s" % (pin, latest), **ev)
        return check("github", OK, "GitHub release v%s is Latest; SHA256SUMS match PyPI's wheel and sdist" % pin
                     if py.get("wheel_sha256") else "GitHub release v%s is Latest" % pin, **ev)

    def download_page(self, inst, py, mans):
        """Each SHA-256 the site's /download page lists is the one the real file has (installers, PyPI, manifest)."""
        url = self.ep["site"] + "/download"
        try:
            st, body, _h = self.http.get(url, limit=4 * 1024 * 1024)
        except Net as e:
            return check("download", UNKNOWN, "the site did not answer (%s)" % e, url=url)
        if st != 200:
            return check("download", WARN, "the site answers HTTP %d for /download" % st, url=url, http=st)
        listed = parse_download_page(body.decode("utf-8", "replace"))
        real = {}
        for kind, i in inst.items():
            if i.get("sha256"):
                real["install." + kind] = i["sha256"]
        for r in (py or {}).values():
            for kind in ("wheel", "sdist"):
                if r.get(kind + "_name") and r.get(kind + "_sha256"):
                    real[r[kind + "_name"]] = r[kind + "_sha256"]
        for man in mans.values():
            for k, e in (man.get("files") or {}).items():
                if isinstance(e, dict):
                    real[k] = e.get("sha256")
                    real[str(e.get("url") or "")] = e.get("sha256")
        diff = {n: {"listed": v, "real": real[n]} for n, v in listed.items() if n in real and real[n] != v}
        unknown = sorted(n for n in listed if n not in real)
        ev = dict(url=url, http=st, listed=len(listed), mismatched=diff or None, not_checked=unknown or None)
        if not listed:
            return check("download", WARN, "the /download page lists no SHA-256 values (page changed?)", **ev)
        if diff:
            return check("download", WARN, "/download lists a wrong SHA-256 for %s" % ", ".join(sorted(diff)), **ev)
        return check("download", OK, "/download lists %d SHA-256 values, each matches the real file%s" % (
            len(listed) - len(unknown), (" (%d not checked: %s)" % (len(unknown), ", ".join(unknown))) if unknown else ""), **ev)

    def _gh(self, u):
        return self.ep["github"] + u[len("https://github.com"):] if u.startswith("https://github.com/") else u

    def assets(self, py):
        """The Creative Studio assets lpc fetches (lp/lpc/media_bin.py ASSETS): the file and its SHA-256."""
        a = parse_pinned(((py or {}).get("sources") or {}).get("lp/lpc/media_bin.py", ""), "ASSETS") or {}
        if not a.get("url"):
            return None
        url = self._gh(a["url"])
        try:
            st, body, _h = self.http.get(url, limit=a.get("max_bytes") or BIN_MAX)
        except Net as e:
            return check("m70-assets", UNKNOWN, "GitHub did not answer (%s)" % e, url=url)
        got = sha256(body) if st == 200 else None
        ev = dict(url=url, http=st, expected_sha256=a.get("sha256"), found_sha256=got)
        if st != 200:
            return check("m70-assets", WARN, "%s answers HTTP %d: Creative Studio runs without its examples" % (a.get("name"), st), **ev)
        if a.get("sha256") and got != a["sha256"]:
            return check("m70-assets", WARN, "%s SHA-256 %s... is not the pinned %s...: lpc refuses it" % (a.get("name"), got[:12], a["sha256"][:12]), **ev)
        return check("m70-assets", OK, "%s (%d bytes), SHA-256 matches the pin" % (a.get("name"), len(body)), **ev)

    def cloudflared(self, py, plats):
        """cloudflared (lpc share) per platform: the pinned release's assets and their published digests (GitHub API)."""
        src = ((py or {}).get("sources") or {}).get("lp/lpc/cloudflared.py", "")
        ver = (re.search(r'^VERSION\s*=\s*"([^"]+)"', src, re.M) or [None, None])[1]
        pins = parse_pinned(src, "SHA256") or {}
        if not ver or not pins:
            return None
        url = "%s/repos/cloudflare/cloudflared/releases/tags/%s" % (self.ep["github_api"], ver)
        try:
            st, body, _h = self.http.get(url, limit=4 * 1024 * 1024, headers={"Accept": "application/vnd.github+json"})
        except Net as e:
            return check("cloudflared", UNKNOWN, "the GitHub API did not answer (%s)" % e, url=url)
        if st != 200:
            return check("cloudflared", UNKNOWN if st in (403, 429) else WARN,
                         "the GitHub API answers HTTP %d for cloudflared %s%s" % (st, ver, " (rate limit)" if st in (403, 429) else ""), url=url, http=st)
        try:
            assets = {x.get("name"): x for x in (json.loads(body).get("assets") or [])}
        except (ValueError, AttributeError):
            return check("cloudflared", UNKNOWN, "the GitHub API sent unreadable JSON", url=url)
        rows, bad = [], []
        for p in plats:
            name = CLOUDFLARED_ASSET.get(p[0])
            x = assets.get(name) or {}
            got = str(x.get("digest") or "").replace("sha256:", "") or None
            want = pins.get(name)
            rows.append({"platform": p[0], "asset": name, "expected_sha256": want, "found_sha256": got})
            if not x or not want or (got and got != want):
                bad.append("%s %s" % (p[0], "missing" if not x or not want else "digest differs"))
        ev = dict(url=url, http=st, version=ver, files=rows)
        if bad:
            return check("cloudflared", WARN, "cloudflared %s: %s (lpc share cannot fetch it there)" % (ver, "; ".join(bad)), **ev)
        return check("cloudflared", OK, "cloudflared %s for every platform checked%s" % (
            ver, ", published digests match the pins" if all(r["found_sha256"] for r in rows) else ""), **ev)

    def api(self):
        url = self.ep["api"] + "/v1/health"
        t = time.time()
        try:
            st, body, _h = self.http.get(url, limit=4096)
        except Net as e:
            return check("api", WARN, "the LogicPacks API is not answering (%s). The install still works; sign-in (lpc login), "
                         "credits and vault keys need it, own keys and local models work without it" % e, url=url, up=False)
        ok = st == 200
        if ok:
            try:
                b = json.loads(body or b"{}")
                ok = not (isinstance(b, dict) and b.get("ok") is False)
            except ValueError:
                pass
        ms = int((time.time() - t) * 1000)
        if ok:
            return check("api", OK, "the LogicPacks API answers (%d ms): lpc login and credits can work" % ms, url=url, http=st, up=True)
        return check("api", WARN, "the LogicPacks API answers HTTP %d (not healthy). The install still works; sign-in and "
                     "credits need it" % st, url=url, http=st, up=False)

    def latest_bins(self, repo, pinned):
        man = self.manifest(repo, "bin-latest")
        c = dict(man["check"])
        c["name"] = "bin-latest"
        if man.get("files") is not None:
            v = man.get("version")
            if pinned and v and v != pinned:
                c.update(status=WARN, detail="bin-latest (lpc update) is v%s, the installed lpc pins v%s" % (v, pinned))
            else:
                c["detail"] = "bin-latest (lpc update) is v%s" % (v or "?")
        elif c["status"] == FAIL:
            c.update(status=WARN, detail=c["detail"] + " (`lpc update` cannot find newer binaries)")
        return c

    # run -------------------------------------------------------------------
    def run(self, platforms):
        t0 = time.time()
        plats = [p for p in PLATFORMS if p[0] in platforms]
        kinds = sorted({p[3] for p in plats})
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=12)
        inst = dict(zip(kinds, pool.map(self.installer, kinds)))
        pins = sorted({(i.get("live") or i.get("repo") or {}).get("pin") for i in inst.values()} - {None})
        api_f = pool.submit(self.api)
        uv_f = {p[0]: pool.submit(self.uv, inst[p[3]], p[4], p[5]) for p in plats}
        py = dict(zip(pins, pool.map(self.pypi, pins)))

        local_bp = ""
        try:
            with open(os.path.join(ROOT, "lp", "lpc", "binaries.py"), encoding="utf-8") as f:
                local_bp = f.read()
        except OSError:
            pass
        lbv, lrepo = parse_binaries_py(local_bp)
        # which binaries version each pin fetches: the wheel's own binaries.py, else this checkout's
        binv = {}
        for pin, r in py.items():
            if r.get("bin_version"):
                binv[pin] = (r["bin_version"], r.get("bin_repo") or lrepo or BIN_REPO_DEFAULT, "wheel")
            elif lbv:
                binv[pin] = (lbv, lrepo or BIN_REPO_DEFAULT, "repo")
        mans = {}
        for key in sorted(set(binv.values())):
            v, repo, _src = key
            if (v, repo) not in mans:
                mans[(v, repo)] = pool.submit(self.manifest, repo, "bin-v%s" % v)
        mans = {k: f.result() for k, f in mans.items()}
        # sizes of the required files per platform (one-byte range GETs)
        size_f = {}
        if self.verify_files:
            for (v, repo), man in mans.items():
                for p in plats:
                    for n in REQUIRED_BINS:
                        k = "%s-%s-%s" % (n, p[1], p[2])
                        e = (man.get("files") or {}).get(k)
                        if isinstance(e, dict) and (v, repo, k) not in size_f:
                            size_f[(v, repo, k)] = pool.submit(self.file_size, man["url"], e)
        sizes = {}
        for (v, repo, k), f in size_f.items():
            sizes.setdefault((v, repo), {})[k] = f.result()

        first_pin = pins[0] if pins else None
        brew_pin = (inst.get("sh", {}).get("live") or inst.get("sh", {}).get("repo") or {}).get("pin") or first_pin
        main_py = py.get(brew_pin) or (py[first_pin] if first_pin in py else {})
        brew_f = pool.submit(self.brew, brew_pin, main_py)
        more_f = []
        if brew_pin:
            more_f.append(pool.submit(self.gh_release, brew_pin, main_py))
            more_f.append(pool.submit(self.llms, main_py))
            more_f.append(pool.submit(self.download_page, inst, py, mans))
            more_f.append(pool.submit(self.assets, main_py))
            more_f.append(pool.submit(self.cloudflared, main_py, plats))
        lb = None
        if binv:
            v, repo, _s = next(iter(binv.values()))
            lb = pool.submit(self.latest_bins, repo, v)

        out_plats = []
        for name, o, a, kind, target, ext in plats:
            i = inst[kind]
            pin = (i.get("live") or i.get("repo") or {}).get("pin")
            checks = [i["check"], uv_f[name].result()]
            if pin:
                checks.append(py[pin]["check"])
                fc = self.fetch_step(i, py[pin])
                if fc:
                    checks.append(fc)
            else:
                checks.append(check("pypi", UNKNOWN, "no logicpacks pin known (installer unreadable)"))
            b = binv.get(pin)
            if b:
                man = mans[(b[0], b[1])]
                bc = self.binaries_for(man, o, a, sizes.get((b[0], b[1]), {}))
                if b[2] == "repo":
                    bc = dict(bc, detail=bc["detail"] + " (binaries version taken from this checkout, not the published wheel)")
                checks.append(bc)
            else:
                checks.append(check("binaries", UNKNOWN, "which binaries version lpc fetches is unknown"))
            out_plats.append(self._verdict(name, kind, pin, i, checks))
        extras = [api_f.result(), brew_f.result()]
        if lb:
            extras.append(lb.result())
        extras += [c for c in (f.result() for f in more_f) if c]
        pool.shutdown(wait=True)

        needed = [c for p in out_plats for c in p["checks"]]
        reachable = any(c["status"] != UNKNOWN for c in needed)
        ready = bool(out_plats) and all(p["verdict"] == "ready" for p in out_plats)
        exit_code = 0 if ready else (1 if reachable else 12)
        return {
            "ok": ready,
            "exit_code": exit_code,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "seconds": round(time.time() - t0, 2),
            "read_only": True,
            "repo": {"root": ROOT, "pins": {k: (v.get("repo") or {}).get("pin") for k, v in inst.items()}, "bin_version": lbv},
            "endpoints": self.ep,
            "summary": {v: sum(1 for p in out_plats if p["verdict"] == v) for v in ("ready", "partial", "broken", "unknown")},
            "platforms": out_plats,
            "extras": extras,
            "api_up": bool(extras[0].get("up")),
        }

    def _verdict(self, name, kind, pin, inst, checks):
        by = {c["name"]: c for c in checks}
        one = ONE_LINER[kind].format(site=self.ep["site"])
        if any(c["status"] == FAIL for c in (by["installer"], by["pypi"])):
            v = "broken"
            why = by["installer"] if by["installer"]["status"] == FAIL else by["pypi"]
            if by["installer"]["status"] == FAIL and inst.get("legacy"):
                gives = "the older lp CLI (`lp` / `logicpacks` from lp.pyz), no `lpc` command"
            else:
                gives = "no lpc: " + why["detail"]
        elif by["uv"]["status"] == FAIL:
            v = "partial"
            gives = "lpc only where uv is already installed; on a clean machine: " + by["uv"]["detail"]
        elif by["binaries"]["status"] == FAIL:
            v = "partial"
            gives = "the lpc command (login, gen, spaces, doctor) but not the local workspace: " + by["binaries"]["detail"]
        elif any(c["status"] == UNKNOWN for c in checks):
            v = "unknown"
            gives = "could not tell: " + "; ".join(c["detail"] for c in checks if c["status"] == UNKNOWN)
        else:
            v = "ready"
            gives = "lpc %s with its workspace server and Creative Studio" % pin
        return {"platform": name, "verdict": v, "one_liner": one, "pin": pin, "installer_source": inst.get("source"),
                "gives": gives, "checks": checks}


def python_allowed(spec, py):
    """Does a Requires-Python spec like '>=3.9,<4' allow version `py` ('3.12')? Unknown operators count as allowed."""
    def t(v):
        return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)

    def cmp(a, b):
        n = max(len(a), len(b))
        a, b = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))
        return (a > b) - (a < b)
    pv = t(py)
    for part in spec.split(","):
        part = part.strip()
        m = re.match(r"(~=|==|!=|<=|>=|<|>)\s*([0-9][0-9.*]*)", part)
        if not m:
            continue
        op, v = m.groups()
        if "*" in v:
            pre = t(v.replace("*", ""))
            match = pv[:len(pre)] == pre
            if (op == "==" and not match) or (op == "!=" and match):
                return False
            continue
        c = cmp(pv, t(v))
        ok = {"==": c == 0, "!=": c != 0, "<=": c <= 0, ">=": c >= 0, "<": c < 0, ">": c > 0,
              "~=": c >= 0 and pv[:max(1, len(t(v)) - 1)] == t(v)[:max(1, len(t(v)) - 1)]}[op]
        if not ok:
            return False
    return True


# ------------------------------------------------------------------ output

MARK = {OK: "ok  ", WARN: "warn", FAIL: "FAIL", UNKNOWN: "??  "}


def evidence_lines(c):
    """URL, HTTP status and expected vs found SHA-256 of a check (and of each file it fetched)."""
    out = []
    rows = [c] + [f for f in (c.get("files") or []) if isinstance(f, dict)]
    for x in rows:
        if not x.get("url") and not x.get("expected_sha256") and not x.get("found_sha256"):
            continue
        bits = [x.get("url") or x.get("asset") or x.get("platform") or ""]
        if x.get("http") is not None:
            bits.append("HTTP %s" % x["http"])
        if x.get("expected_sha256") or x.get("found_sha256"):
            bits.append("expected %s found %s" % (x.get("expected_sha256") or "-", x.get("found_sha256") or "-"))
        out.append(" ".join(b for b in bits if b))
    return out


def human(r, evidence=False):
    lines = ["lpc release check (read-only, %s, %.1f s)" % (r["checked_at"], r["seconds"]), ""]
    for p in r["platforms"]:
        lines.append("%-14s %-8s %s" % (p["platform"], p["verdict"].upper(), p["one_liner"]))
        lines.append("               gives: %s" % p["gives"])
        for c in p["checks"]:
            lines.append("               [%s] %-9s %s" % (MARK[c["status"]], c["name"], c["detail"]))
            if c["status"] != OK or evidence:
                lines.extend("                      " + e for e in evidence_lines(c))
        lines.append("")
    lines.append("extras (do not change the verdicts):")
    for c in r["extras"]:
        lines.append("  [%s] %-10s %s" % (MARK[c["status"]], c["name"], c["detail"]))
        if c["status"] != OK or evidence:
            lines.extend("               " + e for e in evidence_lines(c))
    s = r["summary"]
    lines.append("")
    lines.append("summary: %d ready, %d partial, %d broken, %d unknown" % (s["ready"], s["partial"], s["broken"], s["unknown"]))
    if r["exit_code"] == 12:
        lines.append("Nothing needed could be reached: no network, or every service is down. Nothing was decided.")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="lpc_release_check.py", description="Read-only check of what the one-line lpc install gives on each OS today.")
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    ap.add_argument("--platform", action="append", choices=PLATFORM_NAMES, help="only this platform (repeatable)")
    ap.add_argument("--timeout", type=float, default=15.0, help="seconds per request (default 15)")
    ap.add_argument("--no-wheel", action="store_true", help="do not download the wheel (skips the lpc entry point check)")
    ap.add_argument("--no-files", action="store_true", help="do not probe the native binary files, only the manifest")
    ap.add_argument("--evidence", action="store_true", help="human output: print URL, HTTP status and expected vs found SHA-256 for every check (always shown for non-ok ones)")
    ap.add_argument("--sizes-only", action="store_true", help="probe the native binary files by size (one-byte range GET) instead of downloading them for the SHA-256")
    for k in DEFAULTS:
        ap.add_argument("--" + k.replace("_", "-"), dest=k, help="endpoint (default %s; env LPC_RC_%s)" % (DEFAULTS[k], k.upper()))
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if a.timeout <= 0:
        print("--timeout must be above 0", file=sys.stderr)
        return 2
    ep = {k: getattr(a, k) or os.environ.get("LPC_RC_" + k.upper()) or DEFAULTS[k] for k in DEFAULTS}
    r = Checker(ep, timeout=a.timeout, wheel=not a.no_wheel, verify_files=not a.no_files, sizes_only=a.sizes_only).run(a.platform or PLATFORM_NAMES)
    if a.json:
        sys.stdout.write(json.dumps(r, indent=1) + "\n")
    else:
        print(human(r, evidence=a.evidence))
    return r["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
