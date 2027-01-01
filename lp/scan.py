"""`lp scan`: gitleaks-style secret scanner (stdlib only).

The same rule set is used by the registry to reject request bodies that look like they carry a secret value.
"""
import math
import os
import re
import subprocess
import sys

# (rule id, regex). Group 1 (if present) is the secret part, otherwise the whole match.
RULES = [
    ("private-key", r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----"),
    ("aws-access-key", r"\b((?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA)[A-Z0-9]{16})\b"),
    ("github-token", r"\b((?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,})\b"),
    ("github-pat", r"\b(github_pat_[A-Za-z0-9_]{60,})\b"),
    ("gitlab-pat", r"\b(glpat-[A-Za-z0-9_\-]{20,})\b"),
    ("anthropic-key", r"\b(sk-ant-[A-Za-z0-9_\-]{20,})"),
    ("openai-key", r"\b(sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,})"),
    ("openrouter-key", r"\b(sk-or-v1-[a-f0-9]{40,})\b"),
    ("groq-key", r"\b(gsk_[A-Za-z0-9]{40,})\b"),
    ("stripe-key", r"\b((?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,})\b"),
    ("stripe-webhook", r"\b(whsec_[A-Za-z0-9]{24,})\b"),
    ("slack-token", r"\b(xox[baprs]-[A-Za-z0-9\-]{10,})\b"),
    ("slack-webhook", r"(https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]{20,})"),
    ("discord-webhook", r"(https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]{30,})"),
    ("google-api-key", r"\b(AIza[0-9A-Za-z_\-]{35})\b"),
    ("google-oauth-secret", r"\b(GOCSPX-[A-Za-z0-9_\-]{20,})\b"),
    ("huggingface-token", r"\b(hf_[A-Za-z0-9]{30,})\b"),
    ("replicate-token", r"\b(r8_[A-Za-z0-9]{30,})\b"),
    ("resend-key", r"\b(re_[A-Za-z0-9]{8,}_[A-Za-z0-9]{16,})\b"),
    ("shopify-token", r"\b(shp(?:at|ca|pa|ss)_[a-fA-F0-9]{32})\b"),
    ("posthog-personal-key", r"\b(phx_[A-Za-z0-9]{30,})\b"),
    ("apify-token", r"\b(apify_api_[A-Za-z0-9]{30,})\b"),
    ("sendgrid-key", r"\b(SG\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,})\b"),
    ("twilio-key", r"\b(SK[0-9a-fA-F]{32})\b"),
    ("telegram-bot-token", r"\b(\d{8,10}:AA[A-Za-z0-9_\-]{33})\b"),
    ("npm-token", r"\b(npm_[A-Za-z0-9]{36})\b"),
    ("digitalocean-token", r"\b(do[pro]_v1_[a-f0-9]{64})\b"),
    ("jwt", r"\b(eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})"),
    ("url-credentials", r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s:/@'\"]+:([^\s:/@'\"]{6,})@[^\s'\"]+"),
    ("generic-assignment",
     r"""(?i)\b[A-Za-z0-9_.\-]*(?:api[_\-]?key|apikey|secret|token|passw(?:or)?d|passwd|pwd|auth[_\-]?key|access[_\-]?key|private[_\-]?key|client[_\-]?secret|bearer)[A-Za-z0-9_.\-]*["']?\s*[:=]\s*["']?([A-Za-z0-9_\-+/=.~]{16,})["']?"""),
    ("bearer-header", r"(?i)\bauthorization\s*:\s*(?:bearer|token|basic)\s+([A-Za-z0-9_\-+/=.~]{16,})"),
]
COMPILED = [(rid, re.compile(rx)) for rid, rx in RULES]

# Values that are clearly not secrets.
ALLOW_VALUE = re.compile(
    r"^(lp_sealed_[a-z0-9]+|x{4,}|X{4,}|\*{4,}|<[^>]*>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|%[A-Za-z_]+%|"
    r"(?i:your|example|changeme|placeholder|dummy|redacted|replace|fake|sample|test)[A-Za-z0-9_\-]*|"
    r"(?:sk|rk)_test_lpmock_[A-Za-z0-9]+|sk-lpmock-[A-Za-z0-9]+|re_lpmock_[A-Za-z0-9]+|whsec_lpmock_[A-Za-z0-9]+)$"   # LogicPacks local mock keys
)
ALLOW_MARK = "lp-scan: allow"
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".mypy_cache", ".pytest_cache"}
MAX_FILE = 2 * 1024 * 1024


def entropy(s):
    if not s:
        return 0.0
    counts = {}
    for c in s:
        counts[c] = counts.get(c, 0) + 1
    return -sum(n / len(s) * math.log2(n / len(s)) for n in counts.values())


def mask(value):
    """First 2-3 chars + '…' + last 3 (the only form a key value may be shown in). Below 16 characters nothing of it: 5 of 8 characters
    were shown (r2-keys-short-secret-mask)."""
    v = str(value)
    if len(v) < 16:
        return "…" + ("*" * 3)
    head = 3 if len(v) >= 16 else 2
    return v[:head] + "…" + v[-3:]


def _looks_generic_secret(val):
    if ALLOW_VALUE.match(val):
        return False
    if val.lower().startswith(("http", "lp_sealed_")):
        return False
    # Needs some mix and entropy; identifiers like SOME_ENV_VAR_NAME are not secrets.
    if re.fullmatch(r"[A-Z0-9_]+", val) or re.fullmatch(r"[a-z_.\-]+", val):
        return False
    if not re.search(r"\d", val) and entropy(val) < 3.5:
        return False
    return entropy(val) >= 3.0


def find_secrets(text):
    """Yield dicts {rule, line, col, masked} for each finding. Never returns the raw value."""
    findings = []
    lines = text.split("\n")
    for ln, line in enumerate(lines, 1):
        if ALLOW_MARK in line:
            continue
        seen = set()
        for rid, rx in COMPILED:
            for m in rx.finditer(line):
                val = m.group(1) if m.groups() and m.group(1) else m.group(0)
                if rid in ("generic-assignment", "bearer-header", "url-credentials"):
                    if not _looks_generic_secret(val):
                        continue
                elif ALLOW_VALUE.match(val):
                    continue
                span = m.span(1) if m.groups() and m.group(1) else m.span(0)
                if any(s[0] <= span[0] < s[1] for s in seen):
                    continue
                seen.add(span)
                findings.append({"rule": rid, "line": ln, "col": span[0] + 1,
                                 "masked": mask(val) if rid != "private-key" else "-----BEGIN…KEY-----"})
    return findings


def redact(text, secrets=(), repl="[hidden]", min_piece=8):
    """text with the given secrets (whole, and any run of min_piece+ of their characters) and anything the RULES match replaced
    by repl: for provider / error texts shown to a person or an agent (a provider that echoes the credential back)."""
    t = "" if text is None else str(text)
    for key in secrets or ():
        key = str(key or "").strip()
        if len(key) < min_piece:
            continue
        t = t.replace(key, repl)
        for w in range(len(key) - 1, min_piece - 1, -1):
            for i in range(0, len(key) - w + 1):
                piece = key[i:i + w]
                if piece in t:
                    t = t.replace(piece, repl)
    out, pos = [], 0
    spans = []
    for rid, rx in COMPILED:
        if rid == "private-key":
            continue
        for m in rx.finditer(t):
            val = m.group(1) if m.groups() and m.group(1) else m.group(0)
            if rid in ("generic-assignment", "bearer-header", "url-credentials"):
                if not _looks_generic_secret(val):
                    continue
            elif ALLOW_VALUE.match(val):
                continue
            spans.append(m.span(1) if m.groups() and m.group(1) else m.span(0))
    for a, b in sorted(spans):
        if a < pos:
            a = pos
        if a >= b:
            continue
        out.append(t[pos:a])
        out.append(repl)
        pos = b
    out.append(t[pos:])
    t = "".join(out)
    return _PRIVATE_BLOCK.sub("-----BEGIN PRIVATE" + " KEY----- " + repl + " -----END PRIVATE KEY-----", t)  # lp-scan: allow


_PRIVATE_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|$)", re.S)


def contains_secret(text):
    return bool(find_secrets(text))


def _is_binary(data):
    return b"\x00" in data[:8192]


def iter_files(root):
    if os.path.isfile(root):
        yield root
        return
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in files:
            yield os.path.join(d, f)


def scan_paths(paths):
    results = []
    for root in paths:
        for p in iter_files(root):
            try:
                if os.path.getsize(p) > MAX_FILE:
                    continue
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            if _is_binary(data):
                continue
            for fnd in find_secrets(data.decode("utf-8", "replace")):
                fnd["path"] = p
                results.append(fnd)
    return results


def scan_staged(repo="."):
    """Scan the staged content of a git repo (for the pre-commit hook)."""
    out = subprocess.run(["git", "-C", repo, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                         capture_output=True, check=True).stdout.decode()
    results = []
    for name in [x for x in out.split("\0") if x]:
        blob = subprocess.run(["git", "-C", repo, "show", ":" + name], capture_output=True).stdout
        if _is_binary(blob) or len(blob) > MAX_FILE:
            continue
        for fnd in find_secrets(blob.decode("utf-8", "replace")):
            fnd["path"] = name
            results.append(fnd)
    return results


def install_hook(repo="."):
    """Install lp's pre-commit (docs + lint + scan) and pre-push hooks."""
    from . import maintain
    return maintain.install_hooks(repo)[0]


def format_findings(results, out=sys.stdout):
    for r in results:
        out.write("%s:%d:%d  %s  %s\n" % (r.get("path", "-"), r["line"], r["col"], r["rule"], r["masked"]))
