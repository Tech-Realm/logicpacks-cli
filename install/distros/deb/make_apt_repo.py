#!/usr/bin/env python3
"""Lay out a flat-pool apt repository from one or more .deb files (pure Python, no dpkg-scanpackages / apt-ftparchive).

    python3 install/distros/deb/make_apt_repo.py dist/logicpacks_1.0.47_all.deb -o build/apt

Result (served as static files, e.g. https://apt.logicpacks.io/ later):
  pool/main/l/logicpacks/logicpacks_1.0.47_all.deb
  dists/stable/main/binary-all/Packages, Packages.gz     (+ binary-amd64, binary-arm64: older apt only reads per-arch lists)
  dists/stable/Release                                     (MD5Sum + SHA256 of every index)

Signing is NOT done here and no key ever lives in the repo. The lead signs the finished Release on a machine that holds the
key (see README.md):  gpg --local-user <KEYID> --clearsign -o InRelease Release && gpg --local-user <KEYID> -abs -o Release.gpg Release
Until then a client can only use it with [trusted=yes] (tests, local mirrors).
"""
import argparse
import email.utils
import gzip
import hashlib
import io
import json
import lzma
import os
import shutil
import subprocess
import sys
import tarfile
import time
import zlib

ARCHES = ["all", "amd64", "arm64"]


class RepoError(Exception):
    pass


def read_ar(data):
    """ar archive bytes -> [(name, bytes)]."""
    if not data.startswith(b"!<arch>\n"):
        raise RepoError("not an ar archive")
    pos, out = 8, []
    while pos < len(data):
        hdr = data[pos:pos + 60]
        if len(hdr) < 60 or hdr[58:60] != b"`\n":
            raise RepoError("bad ar header at %d" % pos)
        try:
            name = hdr[0:16].decode("ascii").rstrip().rstrip("/")
            size = int(hdr[48:58].decode("ascii").strip())
        except (UnicodeDecodeError, ValueError):
            raise RepoError("bad ar header at %d (name or size is not readable)" % pos)
        if size < 0:
            raise RepoError("bad ar member size at %d" % pos)
        pos += 60
        if pos + size > len(data):
            raise RepoError("ar member %r is cut short (truncated file)" % name)
        out.append((name, data[pos:pos + size]))
        pos += size + (size % 2)
    return out


def unzstd(data):
    """zstd frame -> bytes: Python 3.14's compression.zstd, else the zstd command, else a plain error."""
    try:
        from compression import zstd          # Python 3.14+
    except ImportError:
        zstd = None
    if zstd is not None:
        try:
            return zstd.decompress(data)
        except zstd.ZstdError as e:
            raise RepoError("control.tar.zst is not readable (%s)" % e)
    tool = shutil.which("zstd")
    if not tool:
        raise RepoError("control.tar.zst needs Python 3.14+ or the zstd command (apt install zstd / brew install zstd)")
    r = subprocess.run([tool, "-dc", "-q"], input=data, capture_output=True)
    if r.returncode != 0:
        raise RepoError("zstd could not read control.tar.zst: %s" % r.stderr.decode("utf-8", "replace").strip())
    return r.stdout


def deb_control(path):
    """The control file text of a .deb (control.tar.gz, .xz, .zst or plain .tar)."""
    with open(path, "rb") as f:
        try:
            members = dict(read_ar(f.read()))
        except RepoError as e:
            raise RepoError("%s: %s" % (path, e))
    if members.get("debian-binary", b"").strip() != b"2.0":
        raise RepoError("%s: not a Debian 2.0 package" % path)
    for name in ("control.tar.gz", "control.tar.xz", "control.tar.zst", "control.tar"):
        if name not in members:
            continue
        raw = members[name]
        try:
            if name.endswith(".zst"):
                raw = unzstd(raw)
            with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
                for m in tf.getmembers():
                    if m.name in ("./control", "control") and m.isfile():
                        return tf.extractfile(m).read().decode("utf-8")
        except (tarfile.TarError, zlib.error, lzma.LZMAError, gzip.BadGzipFile, EOFError, UnicodeDecodeError) as e:
            raise RepoError("%s: %s is not readable (%s)" % (path, name, e))
        raise RepoError("%s: %s has no control file" % (path, name))
    raise RepoError("%s: no control.tar member" % path)


def parse_control(text):
    """Debian control paragraph -> ordered [(field, value)] (continuation lines kept)."""
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[:1] in (" ", "\t") and out:
            out[-1] = (out[-1][0], out[-1][1] + "\n" + line)
            continue
        k, _, v = line.partition(":")
        out.append((k.strip(), v.strip()))
    return out


def _hashes(data):
    return {"MD5sum": hashlib.md5(data).hexdigest(), "SHA1": hashlib.sha1(data).hexdigest(), "SHA256": hashlib.sha256(data).hexdigest()}


def make_repo(debs, out, suite="stable", component="main", origin="LogicPacks", label="LogicPacks", arches=None, now=None):
    """Copy the debs into out/pool and write the indexes. Returns {"packages": [...], "release": path}."""
    arches = list(arches or ARCHES)
    if not debs:
        raise RepoError("no .deb files given")
    entries = []
    for deb in sorted(debs):
        fields = parse_control(deb_control(deb))
        f = dict(fields)
        for need in ("Package", "Version", "Architecture"):
            if not f.get(need):
                raise RepoError("%s: control has no %s" % (deb, need))
        pkg = f["Package"]
        prefix = pkg[:4] if pkg.startswith("lib") else pkg[:1]
        rel = "pool/%s/%s/%s/%s" % (component, prefix, pkg, os.path.basename(deb))
        dest = os.path.join(out, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.abspath(deb) != os.path.abspath(dest):
            shutil.copyfile(deb, dest)
        with open(dest, "rb") as fh:
            data = fh.read()
        para = [(k, v) for k, v in fields if k != "Description"]
        para += [("Filename", rel), ("Size", str(len(data)))] + list(_hashes(data).items())
        para += [(k, v) for k, v in fields if k == "Description"]
        entries.append((f["Architecture"], "\n".join("%s: %s" % kv for kv in para) + "\n"))

    dist = os.path.join(out, "dists", suite)
    index_files = []
    for arch in arches:
        paras = [p for a, p in entries if a == "all" or a == arch]
        body = "\n".join(paras).encode()
        rel_dir = "%s/binary-%s" % (component, arch)
        os.makedirs(os.path.join(dist, rel_dir), exist_ok=True)
        with open(os.path.join(dist, rel_dir, "Packages"), "wb") as fh:
            fh.write(body)
        gz = gzip.compress(body, compresslevel=9, mtime=0)
        with open(os.path.join(dist, rel_dir, "Packages.gz"), "wb") as fh:
            fh.write(gz)
        rel_txt = "Archive: %s\nComponent: %s\nOrigin: %s\nLabel: %s\nArchitecture: %s\n" % (suite, component, origin, label, arch)
        with open(os.path.join(dist, rel_dir, "Release"), "w", newline="\n") as fh:   # LF on Windows too: hashed as bytes
            fh.write(rel_txt)
        index_files += [(rel_dir + "/Packages", body), (rel_dir + "/Packages.gz", gz), (rel_dir + "/Release", rel_txt.encode())]

    now = time.time() if now is None else now
    lines = [
        "Origin: " + origin,
        "Label: " + label,
        "Suite: " + suite,
        "Codename: " + suite,
        "Date: " + email.utils.formatdate(now, usegmt=True),
        "Architectures: " + " ".join(a for a in arches if a != "all") + (" all" if "all" in arches else ""),
        "Components: " + component,
        "Description: LogicPacks lpc packages",
    ]
    for field, algo in (("MD5Sum", hashlib.md5), ("SHA256", hashlib.sha256)):
        lines.append(field + ":")
        for rel, data in index_files:
            lines.append(" %s %8d %s" % (algo(data).hexdigest(), len(data), rel))
    release = os.path.join(dist, "Release")
    with open(release, "w", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    return {"packages": [p for _, p in entries], "release": release, "root": out}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Write an apt repo layout (pool/, dists/<suite>/) for .deb files. Unsigned: signing is left to the release lead.")
    ap.add_argument("debs", nargs="+", help=".deb files")
    ap.add_argument("-o", "--out", required=True, help="repo root folder to write")
    ap.add_argument("--suite", default="stable")
    ap.add_argument("--component", default="main")
    ap.add_argument("--arch", action="append", help="architectures to index (default: all amd64 arm64)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    def fail(msg, code):
        if a.json:
            print(json.dumps({"ok": False, "error": msg, "exit_code": code}))
        else:
            print("make_apt_repo: " + msg, file=sys.stderr)
        return code

    try:
        r = make_repo(a.debs, a.out, a.suite, a.component, arches=a.arch)
    except RepoError as e:
        return fail(str(e), 2)
    except OSError as e:
        return fail("%s: %s" % (e.filename or a.out, e.strerror or e), 2)
    except Exception as e:      # an unexpected bug: still one JSON object and a non-zero exit for agents
        return fail("internal error: %s: %s" % (type(e).__name__, e), 1)
    if a.json:
        print(json.dumps({"ok": True, "root": r["root"], "release": r["release"], "packages": len(r["packages"]), "signed": False}))
    else:
        print("apt repo written to %s (unsigned; see README.md to sign Release)" % r["root"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
