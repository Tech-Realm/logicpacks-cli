"""ONE result contract for every own-key / local media adapter in lp/mediaprov (bfl, ideogram, kling, localgen, luma,
minimax, recraft, runway, stability). The adapters were written in parallel and answer in slightly different shapes
(files as paths, {path}, {bytes}, {url}; job as a string, a dict or None; kling has its own error codes). This module
turns any of them into the same result and the same error, so lpc gen, the SDK, the hub and agents read one shape.

Result (a dict; JSON-safe, never holds a key or a piece of one):
    {"ok": true, "provider": "bfl", "model": "own:bfl/flux-dev", "kind": "image", "route": "own",
     "files": [{"path": "/abs/file.png", "mime": "image/png", "bytes": 12345, "kind": "image", "url": "https://..."?}],
     "job": "<provider job id as a string, or null>", "job_detail": {...}?, "credits": 0, "elapsed_s": 1.23}
    Every file is on disk: byte answers are written out and URL-only answers (Luma, Ideogram) are downloaded WITHOUT the
    key (http only to this computer, otherwise https; capped at MAX_DOWNLOAD).

    registry.generate() then passes this through result.normalize() (lp/mediaprov/result.py), which adds w/h/duration
    per file, cost_hint, job_id and raw_ref and fixes the key set: see result.KEYS / result.FILE_KEYS.

Error: MediaError(code, message, provider=, model=, status=, job=, hint=)
    code is one of CODES. lpc_code / exit_code follow lp/lpc/out.py's exit table (EXIT_FOR), to_dict() is
    {"code", "message", "hint", "provider", "model", "status", "job"}. The message never carries the key.

    auth        the provider refused the key                        -> forbidden (13)
    quota       out of provider credit or rate-limited              -> limit (7)
    refused     the provider's safety filter held the prompt/image  -> error (1)
    bad_input   a bad model option, prompt, image or folder         -> usage (2)
    timeout     the job did not finish in time                      -> timeout (11)
    network     the provider could not be reached                   -> network (12)
    provider    the provider failed or answered something broken    -> error (1)
    no_key      no key for this provider on this computer           -> missing_dependency (9)
    no_server   the local server (ComfyUI / A1111) is not running    -> missing_dependency (9)
    not_found   no such model                                       -> not_found (6)

Stdlib only; no call to the LogicPacks API (own keys and local servers work when it is down).
"""
import ipaddress
import json
import mimetypes
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

CODES = ("auth", "quota", "refused", "bad_input", "timeout", "network", "provider", "no_key", "no_server", "not_found")

# mediaprov code -> lp/lpc/out.py exit name (and code). Kept as a copy so this module runs without lp.lpc.
EXIT_FOR = {
    "auth": ("forbidden", 13), "quota": ("limit", 7), "refused": ("error", 1), "bad_input": ("usage", 2),
    "timeout": ("timeout", 11), "network": ("network", 12), "provider": ("error", 1), "no_key": ("missing_dependency", 9),
    "no_server": ("missing_dependency", 9), "not_found": ("not_found", 6),
}

HINTS = {
    "auth": "check the {label} key (a typo, revoked, or the wrong account)",
    "quota": "add credit or wait at {label}, or pick another provider",
    "refused": "{label} held this back as unsafe: change the prompt or the input image",
    "bad_input": "see the model's options: python -m lp.mediaprov list --provider {provider}",
    "timeout": "the job may still finish at {label}; try again with a longer --timeout",
    "network": "{label} is not reachable from this computer; check the connection and try again",
    "provider": "{label} failed; try again, or pick another model",
    "no_key": "add your own key: set {keys} in the environment, or store it with `lp keys add {key0}`",
    "no_server": "start ComfyUI or Automatic1111 on this computer (or set LP_COMFYUI_URL / LP_A1111_URL)",
    "not_found": "list the models: python -m lp.mediaprov list",
}

# kling's own error codes -> the shared ones
_KLING = {"no_key": "no_key", "bad_model": "not_found", "bad_request": "bad_input", "auth": "auth", "no_credit": "quota",
          "rate_limit": "quota", "failed": "provider", "timeout": "timeout", "network": "network",
          "bad_response": "provider", "server": "provider"}
_REFUSAL = re.compile(r"moderat|safety|unsafe|nsfw|policy|prohibited|inappropriate", re.I)
# adapters that wrap a connection failure in their own "provider" error ("cannot reach BFL ...", "could not reach host: ...")
_UNREACHABLE = re.compile(r"\b(cannot|can't|could not|couldn't|unable to) (reach|connect)\b", re.I)


def _net_cause(exc):
    """True when the adapter error was raised while handling a connection failure (not an HTTP answer, not a disk error)."""
    seen = 0
    e = exc.__cause__ or exc.__context__
    while e is not None and seen < 5:
        if isinstance(e, urllib.error.HTTPError):
            return False
        if isinstance(e, (urllib.error.URLError, ConnectionError, socket.gaierror)):
            return True
        e, seen = e.__cause__ or e.__context__, seen + 1
    return False

MAX_DOWNLOAD = 512 * 1024 * 1024
DOWNLOAD_TIMEOUT = 300
_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif", "image/svg+xml": ".svg",
        "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov"}


# ------------------------------------------------------------------ secrets
def secrets_of(key):
    """Every secret string inside a key value (a string, a (access, secret) pair or a dict of them)."""
    if key is None:
        return []
    if isinstance(key, dict):
        vals = list(key.values())
    elif isinstance(key, (list, tuple)):
        vals = list(key)
    else:
        vals = [key]
    out = []
    for v in vals:
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
            if ":" in v:                                 # kling "access:secret"
                out.extend(p.strip() for p in v.split(":") if p.strip())
    return sorted(set(out), key=len, reverse=True)


def scrub(text, secrets):
    """text with every secret (and any 8+ char piece that starts one) cut out. Short secrets go only as whole tokens."""
    s = "" if text is None else str(text)
    for k in secrets:
        if not k:
            continue
        if len(k) >= 8:
            s = s.replace(k, "***")
            for n in range(len(k) - 1, 7, -1):            # a cut-off key at the end of a message
                if s.endswith(k[:n]):
                    s = s[:-n] + "***"
                    break
        else:
            s = re.sub(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(k), "***", s)
    return s


def scrub_obj(obj, secrets):
    """A JSON-safe copy of obj with secrets cut out of every string (bytes values are dropped)."""
    if not secrets:
        return json.loads(json.dumps(obj, default=lambda o: None))
    return json.loads(scrub(json.dumps(obj, default=lambda o: None), secrets))


# ------------------------------------------------------------------ errors
class MediaError(Exception):
    """A media call that gave no files, in the shared shape. See the module docstring for codes."""

    def __init__(self, code, message, provider=None, model=None, status=None, job=None, hint=None, label=None, keys=None,
                 keys_all=False):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code, self.message, self.provider, self.model, self.status = code, message, provider, model, status
        self.job = job
        if hint is None:
            ks = list(keys or [])
            hint = HINTS[code].format(label=label or provider or "the provider", provider=provider or "<provider>",
                                      keys=(" and " if keys_all else " or ").join(ks) or "the key", key0=(ks or ["<KEY>"])[0])
        self.hint = hint

    def __str__(self):
        return self.message

    @property
    def lpc_code(self):
        return EXIT_FOR[self.code][0]

    @property
    def exit_code(self):
        return EXIT_FOR[self.code][1]

    def to_dict(self):
        return {"code": self.code, "message": self.message, "hint": self.hint, "provider": self.provider,
                "model": self.model, "status": self.status, "job": self.job}


def job_id(job):
    """The provider job id as a string (or None) from whatever the adapter gave (a string, a dict, None)."""
    if job is None or job == "":
        return None
    if isinstance(job, dict):
        for k in ("id", "task_id", "job", "generation_id"):
            v = job.get(k)
            if isinstance(v, (str, int)) and str(v):
                return str(v)
        return None
    return str(job)


def error_from(exc, provider, model=None, secrets=(), label=None, keys=None):
    """Any exception an adapter raised -> MediaError (shared code, scrubbed words, job kept)."""
    if isinstance(exc, MediaError):
        return exc
    code = getattr(exc, "code", None)
    if provider == "kling" and isinstance(code, str):
        code = _KLING.get(code, "provider")
    msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    status = getattr(exc, "status", None)
    job = getattr(exc, "job", None)
    if isinstance(code, str) and code in CODES:
        if getattr(exc, "unreachable", False):                            # stability: never reached the host
            code = "network"
        elif provider == "localgen" and getattr(exc, "exit", None) == 3:   # localgen: no local server answered
            code = "no_server"
        elif code == "auth" and re.search(r"\bno\b.*\bkey\b|needs? (a|both|an)\b.*key|\bkey\b.*\bmissing", msg, re.I) \
                and not status:
            code = "no_key"                                                # refused before any call: there is no key
    elif isinstance(exc, (socket.timeout, TimeoutError)):
        code, msg = "timeout", "%s did not answer in time" % (label or provider)
    elif isinstance(exc, (urllib.error.URLError, ConnectionError, OSError)):
        code, msg = "network", "%s could not be reached (%s)" % (label or provider, type(exc).__name__)
    elif not isinstance(code, str) or code not in CODES:
        if code is None:                                                   # a bug, not a provider answer: no raw text
            msg = "%s adapter failed unexpectedly (%s)" % (label or provider, type(exc).__name__)
        code = "provider"
    if isinstance(status, str) and status.isdigit():
        status = int(status)
    if not isinstance(status, int):
        status = None
    if code == "provider" and status is None and (_UNREACHABLE.search(msg or "") or _net_cause(exc)):
        code = "network"                          # the adapter never got an HTTP answer (refused, DNS, reset ...)
    if code == "provider" and _REFUSAL.search(msg or "") and provider != "localgen":
        code = "refused"
    jid = job_id(job)
    return MediaError(code, scrub(msg, secrets), provider=provider, model=model, status=status,
                      job=scrub(jid, secrets) if jid else None, label=label, keys=keys)


# ------------------------------------------------------------------ files
def _is_loopback(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https" and \
                not _is_loopback(urllib.parse.urlsplit(newurl).hostname):
            raise urllib.error.URLError("refused a redirect to a non-https address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsOnlyRedirect)


def _check_url(url):
    p = urllib.parse.urlsplit(str(url or ""))
    if p.scheme == "https" and p.hostname:
        return
    if p.scheme == "http" and _is_loopback(p.hostname):
        return
    raise ValueError("not an https link")


def download(url, path, timeout=DOWNLOAD_TIMEOUT, cap=MAX_DOWNLOAD):
    """GET url (no key, no cookies) into path; returns (bytes written, content type). Raises OSError/ValueError."""
    _check_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "logicpacks-lpc"})
    tmp = path + ".part"
    n = 0
    try:
        with _OPENER.open(req, timeout=timeout) as r, open(tmp, "wb") as f:
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                n += len(chunk)
                if n > cap:
                    raise ValueError("the result is bigger than %d MB" % (cap // (1024 * 1024)))
                f.write(chunk)
        if n == 0:
            raise ValueError("the result was empty")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return n, ctype


def _safe_part(s, n=16):
    return "".join(c for c in str(s or "") if c.isalnum() or c in "-_")[:n]


def _free_name(out_dir, stem, ext):
    p = os.path.join(out_dir, stem + ext)
    i = 2
    while os.path.exists(p):
        p = os.path.join(out_dir, "%s-%d%s" % (stem, i, ext))
        i += 1
    return p


def _ext_of(mime, url=None, kind="image"):
    if mime in _EXT:
        return _EXT[mime]
    if url:
        e = os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower()
        if e and len(e) <= 6 and e[1:].isalnum():
            return e
    return ".mp4" if kind == "video" else ".png"


def _mime_of(path, fallback=None):
    m = mimetypes.guess_type(path)[0]
    return m or fallback or "application/octet-stream"


def _sniff(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    if data.lstrip()[:4] in (b"<svg", b"<?xm"):
        return "image/svg+xml"
    return None


def result_from(raw, provider, model, kind, out_dir, secrets=(), started=None, label=None, keys=None, fetch=None):
    """An adapter's answer -> the shared result. Writes byte answers and downloads URL-only answers into out_dir."""
    if not isinstance(raw, dict) or not isinstance(raw.get("files"), list):
        raise MediaError("provider", "%s answered without a file list" % (label or provider), provider=provider,
                         model=model, label=label, keys=keys)
    fetch = fetch or download
    jid = job_id(raw.get("job"))
    stem0 = "%s-%s" % (provider, _safe_part(jid, 12) or time.strftime("%Y%m%d-%H%M%S"))
    files, urls = [], []
    for n, item in enumerate(raw["files"]):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            continue
        url = item.get("url") if isinstance(item.get("url"), str) else None
        fkind = item.get("kind") if item.get("kind") in ("image", "video") else kind
        path = item.get("path") or item.get("file")
        data = item.get("bytes")
        mime = item.get("mime") if isinstance(item.get("mime"), str) else None
        try:
            if isinstance(path, str) and path:
                path = os.path.abspath(path)
                size = os.path.getsize(path)
            elif isinstance(data, (bytes, bytearray)):
                mime = mime or _sniff(bytes(data)) or ("video/mp4" if fkind == "video" else "image/png")
                os.makedirs(out_dir, exist_ok=True)
                path = _free_name(out_dir, "%s-%d" % (stem0, n), _ext_of(mime, url, fkind))
                with open(path, "wb") as f:
                    f.write(bytes(data))
                size = len(data)
            elif url:
                os.makedirs(out_dir, exist_ok=True)
                path = _free_name(out_dir, "%s-%d" % (stem0, n), _ext_of(mime, url, fkind))
                size, ctype = fetch(url, path)
                if not mime or mime == "application/octet-stream":
                    mime = ctype or None
            else:
                continue
        except ValueError as e:
            raise MediaError("provider", "could not save the %s result%s: %s" % (
                label or provider, " (job %s)" % jid if jid else "", scrub(e, secrets)), provider=provider, model=model,
                job=jid, label=label, keys=keys)
        except OSError as e:
            raise MediaError("network" if isinstance(e, urllib.error.URLError) else "bad_input",
                             "could not save the %s result%s: %s" % (label or provider, " (job %s)" % jid if jid else "",
                                                                     scrub(getattr(e, "strerror", None) or e, secrets)),
                             provider=provider, model=model, job=jid, label=label, keys=keys)
        mime = mime or _mime_of(path, "video/mp4" if fkind == "video" else "image/png")
        if mime.startswith("video/"):
            fkind = "video"
        elif mime.startswith("image/"):
            fkind = "image"
        f = {"path": path, "mime": mime, "bytes": int(size), "kind": fkind}
        if url:
            f["url"] = url
            urls.append(url)
        files.append(f)
    if not files:
        raise MediaError("provider", "%s finished but gave no file%s" % (label or provider, " (job %s)" % jid if jid else ""),
                         provider=provider, model=model, job=jid, label=label, keys=keys)
    out = {"ok": True, "provider": provider, "model": model, "kind": kind, "route": "own", "files": files, "job": jid,
           "credits": 0}
    if isinstance(raw.get("job"), dict):
        out["job_detail"] = raw["job"]
    if started is not None:
        out["elapsed_s"] = round(time.monotonic() - started, 3)
    return scrub_obj(out, secrets)
