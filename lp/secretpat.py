"""Shapes of live secrets, importable from lp: ONE source of truth built on lp.scan's rules (`lp scan`, the registry's guard).

- PATTERNS / COMPILED: every key-shaped rule of lp.scan.RULES (provider tokens, private key blocks, JWTs ...), under a short
  kind name ("github-token" -> "github"), plus EXTRA: the few shapes lp.scan does not have. scripts/lpc_secret_scan.py (the CI /
  audit scanner) uses these.
- first_kind() / find() also run lp.scan's context rules (url-credentials, generic-assignment like AWS_SECRET_ACCESS_KEY=...,
  bearer-header) through lp.scan.find_secrets, so filesel (what may leave for a rented GPU) sees everything `lp scan` sees.

Add a shape to lp.scan.RULES and both pick it up. Stdlib only. Nothing here ever returns or logs a matched value.
"""
import re

from lp import scan as _scan

# lp.scan rules that need their value checked in context (entropy etc.): run through lp.scan.find_secrets, not as shapes
CONTEXT_RULES = ("url-credentials", "generic-assignment", "bearer-header")
# shapes lp.scan lacks
EXTRA = [
    ("logicpacks", r"lpk_[A-Za-z0-9_\-]{16,}"),
]


def _kind(rid):
    for suf in ("-token", "-pat", "-key"):
        if rid.endswith(suf) and rid != "private-key":
            return rid[: -len(suf)]
    return rid


PATTERNS = [(_kind(rid), rx) for rid, rx in _scan.RULES if rid not in CONTEXT_RULES] + EXTRA
_LEAD = r"(?<![A-Za-z0-9_\-])"
COMPILED = [(k, re.compile(_LEAD + p)) for k, p in PATTERNS]
PLACEHOLDER = re.compile(r"(?i)(x{4,}|\*{3,}|…|\.\.\.|<[^>]*>|\$\{|test|example|fake|dummy|sample|placeholder|redact|your[_-]?key|changeme|wrong|0123456789)")
# One pass that finds every shape candidate; the per-kind regexes only run where it hits (most files have none).
_ANY = re.compile(_LEAD + "(?:" + "|".join("(?:%s)" % re.sub(r"\((?!\?)", "(?:", p) for _, p in PATTERNS) + ")")
_CONTEXT = [re.compile(rx) for rid, rx in _scan.RULES if rid in CONTEXT_RULES]


def is_real(kind, tok, allow=()):
    """True if tok (a whole-token match of `kind`) looks like a live key, not a placeholder or a run of one letter."""
    if PLACEHOLDER.search(tok) or any(a.search(tok) for a in allow):
        return False
    if kind != "private-key" and len(set(tok[4:])) < 6:      # sk-aaaaaaaa..., not a key
        return False
    return True


def _text(text):
    if isinstance(text, (bytes, bytearray)):
        return bytes(text).decode("utf-8", "replace")
    return text


def is_binary(data):
    """A NUL in the first 8 KB (lp.scan's test)."""
    if isinstance(data, str):
        return "\0" in data[:8192]
    return b"\0" in bytes(data[:8192])


def find(text, allow=()):
    """[(kind, start)] for every live-looking key SHAPE in text (str or bytes). Never the key itself."""
    text = _text(text)
    if not _ANY.search(text):
        return []
    out = []
    for kind, rx in COMPILED:
        for m in rx.finditer(text):
            if is_real(kind, m.group(0), allow):
                out.append((kind, m.start()))
    return out


def context_kind(text):
    """The lp.scan context rule (url-credentials, generic-assignment, bearer-header) that fires in text, or None."""
    text = _text(text)
    if not any(rx.search(text) for rx in _CONTEXT):
        return None
    for f in _scan.find_secrets(text):
        if f["rule"] in CONTEXT_RULES:
            return f["rule"]
    return None


def first_kind(text, allow=(), context=True):
    """The kind of the first live-looking secret in text, or None: the shapes, then (text only, not binary) lp.scan's context
    rules. Stops at the first hit."""
    raw = text
    text = _text(text)
    if _ANY.search(text):
        for kind, rx in COMPILED:
            for m in rx.finditer(text):
                if is_real(kind, m.group(0), allow):
                    return kind
    if context and not is_binary(raw):
        return context_kind(text)
    return None
