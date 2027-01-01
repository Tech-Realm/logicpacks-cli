#!/usr/bin/env python3
"""Scan files, folders or text for leaked secrets (lpc's no-secrets-leak audit; usable in CI over any folder).

    python3 scripts/lpc_secret_scan.py DIR_OR_FILE... [options]

Two kinds of finding:
  canary   a known secret value (a test canary, or a real key you pass by env name) or any part of it that gives it away:
           the whole value, its first 7+ characters (at least 4 of them past the format prefix: hints of 6 like "sk-abc…" are
           fine), any 12-character run from inside it, its base64, its URL-encoded form, or its hex.
  pattern  something shaped like a live provider key (sk-..., sk-ant-..., r8_..., ghp_/gho_/github_pat_..., lpk_..., AKIA...,
           AIza..., hf_..., xox[bp]-..., private key blocks). Off with --no-patterns. Placeholders (lp_sealed_..., <...>,
           xxxx, ****, "…" hints, test/example/fake/dummy markers) are not findings.

Options:
  --canary-env NAME     the value of env NAME is a canary (repeat). The value is never printed.
  --canary-file FILE    one canary per line (repeat); "NAME=value" lines name them.
  --exclude PATH        skip this file or folder (repeat). .git, node_modules, __pycache__ are always skipped.
  --no-patterns         only canaries.
  --allow REGEX         a pattern finding whose matched text matches REGEX is not a finding (repeat).
  --max-bytes N         skip files bigger than N bytes (default 20 MB).
  --json                one JSON object on stdout.
Exit codes: 0 clean, 1 findings, 2 usage. Findings name the file, line, kind and canary NAME; never the secret, never more than
its first 3 characters.

Library use (tests/lpc_e2e/test_e2e_nosecrets.py):
    from lpc_secret_scan import Canary, scan_text, scan_tree
    c = Canary("OPENAI_API_KEY", "sk-...", fixed="sk-")
    scan_text(text, [c], where="stdout of lpc doctor")  -> [Finding]
"""
import argparse
import base64
import binascii
import json
import os
import re
import sys
import urllib.parse

PREFIX_MIN = 7          # a prefix this long (or longer) of a secret is a leak; 6 is what masked hints show
RANDOM_MIN = 4          # ...and it must reach at least this many characters past the format prefix
WINDOW = 12             # any run this long from inside a secret is a leak
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}

# (kind, regex). Each regex matches the whole token; placeholders are filtered out after.
PATTERNS = [
    ("anthropic", r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    ("openai", r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}"),
    ("replicate", r"r8_[A-Za-z0-9]{20,}"),
    ("github", r"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    ("logicpacks", r"lpk_[A-Za-z0-9_\-]{16,}"),
    ("aws", r"(?:AKIA|ASIA)[0-9A-Z]{16}"),
    ("google", r"AIza[0-9A-Za-z_\-]{35}"),
    ("huggingface", r"hf_[A-Za-z0-9]{30,}"),
    ("slack", r"xox[abposr]-[A-Za-z0-9\-]{10,}"),
    ("private-key", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
]
_PAT = [(k, re.compile(r"(?<![A-Za-z0-9_\-])" + p)) for k, p in PATTERNS]
_PLACEHOLDER = re.compile(r"(?i)(x{4,}|\*{3,}|…|\.\.\.|<[^>]*>|\$\{|test|example|fake|dummy|sample|placeholder|redact|your[_-]?key|changeme|wrong|0123456789)")


# Public format prefixes of provider keys (longest first). The prefix of a key is not secret: docs and code say "sk-ant-api03-...".
KNOWN_PREFIXES = sorted((
    "sk-ant-api03-", "sk-ant-admin01-", "sk-ant-oat01-", "sk-ant-", "sk-proj-", "sk-svcacct-", "sk-admin-", "sk-or-v1-", "sk-",
    "sk_live_", "sk_test_", "rk_live_", "rk_test_", "pk_live_", "pk_test_", "whsec_",
    "r8_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-", "lpk_", "lp_", "hf_", "xoxb-", "xoxp-", "xoxa-",
    "xapp-", "AKIA", "ASIA", "AIza", "npm_", "pypi-", "dop_v1_", "shpat_", "SG.", "svc_",
), key=len, reverse=True)


def guess_fixed(value):
    """The public format prefix of a key value ("" if none is known), so it is not counted as secret."""
    for p in KNOWN_PREFIXES:
        if value.startswith(p) and len(value) >= len(p) + 12:
            return p
    return ""


class Canary:
    """A secret value to look for. `fixed` is its format prefix ("sk-", "r8_"), not counted as secret for the prefix probe;
    None (the default) works it out from KNOWN_PREFIXES."""

    def __init__(self, name, value, fixed=None):
        if not value or len(value) < 12:
            raise ValueError("canary %s is too short to scan for (need 12+ characters)" % name)
        if fixed is None:
            fixed = guess_fixed(value)
        self.name, self.value, self.fixed = name, value, fixed if value.startswith(fixed) else ""
        n = max(PREFIX_MIN, len(self.fixed) + RANDOM_MIN)
        self.probes = [("whole", value)]
        if n < len(value):
            self.probes.append(("prefix>=%d" % n, value[:n]))
        body = value[len(self.fixed):]
        for i in range(0, max(0, len(body) - WINDOW) + 1):
            self.probes.append(("run%d" % WINDOW, body[i:i + WINDOW]))
        raw = value.encode()
        self.probes.append(("urlencoded", urllib.parse.quote(value, safe="")))
        self.probes.append(("hex", binascii.hexlify(raw).decode()))
        # base64 of the secret inside a longer blob depends on its offset mod 3: probe the stable middle of each alignment
        for k in range(3):
            for label, fn in (("base64", base64.b64encode), ("base64url", base64.urlsafe_b64encode)):
                enc = fn(b"\0" * k + raw).decode()
                self.probes.append((label, enc[4:-4]))
        uniq = {}
        for how, probe in self.probes:
            if probe and probe not in uniq:
                uniq[probe] = how
        self.probes = [(how, probe) for probe, how in uniq.items()]

    def hint(self):
        return self.value[:3] + "…(%d chars)" % len(self.value)

    def __repr__(self):
        return "Canary(%s, %s)" % (self.name, self.hint())


class Finding(dict):
    """{where, line, kind, name, how}: never the secret itself."""

    def __str__(self):
        loc = self["where"] + (":%d" % self["line"] if self.get("line") else "")
        return "%s: %s %s (%s)" % (loc, self["kind"], self["name"], self["how"])


def _line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def scan_text(text, canaries=(), where="text", patterns=False, allow=()):
    """Findings in one string (or bytes)."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    found, seen = [], set()
    for c in canaries:
        for how, probe in c.probes:
            if not probe:
                continue
            pos = text.find(probe)
            if pos < 0:
                continue
            key = (c.name, _line_of(text, pos))
            if key in seen:
                continue
            seen.add(key)
            found.append(Finding(where=where, line=key[1], kind="canary", name=c.name, how=how))
    if patterns:
        allow_re = [re.compile(a) for a in allow]
        for kind, rx in _PAT:
            for m in rx.finditer(text):
                tok = m.group(0)
                if _PLACEHOLDER.search(tok) or any(a.search(tok) for a in allow_re):
                    continue
                if kind != "private-key" and len(set(tok[4:])) < 6:      # sk-aaaaaaaa..., not a key
                    continue
                found.append(Finding(where=where, line=_line_of(text, m.start()), kind="pattern", name=kind,
                                     how="looks like a %s key starting %s…" % (kind, tok[:3])))
    return found


def iter_files(root, exclude=()):
    ex = {os.path.realpath(e) for e in exclude}
    root = os.path.realpath(root)
    if os.path.isfile(root):
        if root not in ex:
            yield root
        return
    for d, dirs, files in os.walk(root):
        if os.path.realpath(d) in ex:
            dirs[:] = []
            continue
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and os.path.realpath(os.path.join(d, x)) not in ex)
        for f in sorted(files):
            p = os.path.join(d, f)
            if os.path.realpath(p) in ex or os.path.islink(p):
                continue
            yield p


def scan_tree(root, canaries=(), exclude=(), patterns=False, allow=(), max_bytes=20 * 1024 * 1024):
    """(findings, files scanned) for every regular file under root (or root itself if it is a file)."""
    found, n = [], 0
    for p in iter_files(root, exclude):
        try:
            if os.path.getsize(p) > max_bytes:
                continue
            with open(p, "rb") as f:
                data = f.read()
        except OSError:
            continue
        n += 1
        found += scan_text(data, canaries, where=p, patterns=patterns, allow=allow)
    return found, n


# Ways to list every process's command line, tried in order until one shows the caller's own pid (so a ps that fails, prints
# nothing or prints truncated lines is never mistaken for coverage).
PS_METHODS_POSIX = (
    ("ps-bsd", ["ps", "-axww", "-o", "pid=,command="]),       # macOS / BSD
    ("ps-procps", ["ps", "-eww", "-o", "pid=,args="]),        # Linux procps
    ("ps-busybox", ["ps", "-o", "pid,args"]),                 # busybox (alpine): header line, no -e/-ww
    ("proc", None),                                           # /proc/<pid>/cmdline
)
PS_METHODS_WIN = (
    ("powershell-cim", ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId) $($_.CommandLine)\" }"]),
    ("wmic", ["wmic", "process", "get", "ProcessId,CommandLine", "/format:csv"]),
)


def parse_ps(text):
    """[(pid, command line)] from `ps`-style "PID COMMAND..." lines (header and junk lines skipped)."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if "," in line and not line.split(" ", 1)[0].isdigit():        # wmic csv: Node,CommandLine,ProcessId
            parts = line.rsplit(",", 1)
            if len(parts) == 2 and parts[1].strip().isdigit():
                out.append((int(parts[1]), parts[0].split(",", 1)[-1]))
            continue
        head, _, rest = line.partition(" ")
        if head.isdigit():
            out.append((int(head), rest.strip()))
    return out


def read_proc(proc_root="/proc"):
    """[(pid, command line)] from /proc/<pid>/cmdline."""
    out = []
    try:
        names = os.listdir(proc_root)
    except OSError:
        return out
    for d in names:
        if not d.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, d, "cmdline"), "rb") as f:
                raw = f.read()
        except OSError:
            continue
        out.append((int(d), raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()))
    return out


def process_argvs(method=None, proc_root="/proc", timeout=10):
    """(method name, [(pid, command line)]) for every process, using the first method that lists our own pid; (None, [])
    if none does. Pass a method name from a previous call to skip the probing."""
    methods = PS_METHODS_WIN if os.name == "nt" else PS_METHODS_POSIX
    me = os.getpid()
    for name, cmd in methods:
        if method and name != method:
            continue
        if cmd is None:
            rows = read_proc(proc_root)
        else:
            try:
                import subprocess
                r = subprocess.run(cmd, capture_output=True, timeout=timeout)
                rows = parse_ps(r.stdout.decode("utf-8", "replace")) if r.returncode == 0 else []
            except Exception:
                rows = []
        if any(pid == me and cmdl for pid, cmdl in rows):
            return name, rows
    return None, []


def canaries_from(env_names=(), files=()):
    out = []
    for n in env_names:
        v = os.environ.get(n)
        if not v:
            raise SystemExit("lpc_secret_scan: env %s is empty" % n)
        out.append(Canary(n, v, fixed=guess_fixed(v)))
    for path in files:
        with open(path, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$", line)
                name, val = (m.group(1), m.group(2)) if m else ("%s:%d" % (os.path.basename(path), i), line)
                out.append(Canary(name, val, fixed=guess_fixed(val)))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="lpc_secret_scan", description="Scan folders/files for leaked secrets (never prints them).")
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--canary-env", action="append", default=[])
    ap.add_argument("--canary-file", action="append", default=[])
    ap.add_argument("--exclude", action="append", default=[])
    ap.add_argument("--allow", action="append", default=[])
    ap.add_argument("--no-patterns", action="store_true")
    ap.add_argument("--max-bytes", type=int, default=20 * 1024 * 1024)
    ap.add_argument("--json", action="store_true")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        cans = canaries_from(a.canary_env, a.canary_file)
        for r in a.allow:
            re.compile(r)
    except (OSError, ValueError, re.error, SystemExit) as e:
        sys.stderr.write("lpc_secret_scan: %s\n" % e)
        return 2
    if not cans and a.no_patterns:
        sys.stderr.write("lpc_secret_scan: nothing to look for (no canaries and --no-patterns)\n")
        return 2
    found, files = [], 0
    for p in a.paths:
        if not os.path.exists(p):
            sys.stderr.write("lpc_secret_scan: no such path %s\n" % p)
            return 2
        f, n = scan_tree(p, cans, a.exclude, patterns=not a.no_patterns, allow=a.allow, max_bytes=a.max_bytes)
        found += f
        files += n
    if a.json:
        print(json.dumps({"ok": not found, "files": files, "canaries": len(cans), "findings": found}))
    else:
        for f in found:
            print(str(f))
        sys.stderr.write("lpc_secret_scan: %d file(s), %d canar%s, %d finding(s)\n" % (files, len(cans), "y" if len(cans) == 1 else "ies", len(found)))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
