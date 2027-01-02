"""Stability AI adapter: text-to-image on the person's OWN Stability AI key.

Contract (shared by every lp/mediaprov module, duck-typed so lp/ownmedia.py and
lpc gen / Creative Studio can load any provider the same way):

- PROVIDER: {"id", "label", "keys": [env/vault names], "base"}
- MODELS: entries shaped like deployd/m-init/m70/web/own_models.json
  ({"id": "own:<provider>/<model>", "provider", "api", "model", "kind",
  "label", "note", "ratios", "images"} plus provider fields such as "fix").
- ProviderError(Exception) with .code in
  "auth" | "quota" | "refused" | "bad_input" | "timeout" | "provider"
  and a message written for people.
- generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600)
  -> {"files": [{"bytes": b"...", "mime": "image/png"}], "job": "<id>"}
  http is (method, url, headers, body) -> (status, headers, bytes); the default
  uses stdlib urllib. The key never appears in an exception, log or result.

Models (Stable Image v2beta, multipart/form-data, synchronous):
- own:stability/sd3.5-flash        SD 3.5 Flash   (POST /v2beta/stable-image/generate/sd3, model=sd3.5-flash)
- own:stability/stable-image-core  Stable Image Core (POST /v2beta/stable-image/generate/core)
- own:stability/sd3.5-medium       SD 3.5 Medium  (sd3, model=sd3.5-medium)
- own:stability/sd3.5-large-turbo  SD 3.5 Large Turbo (sd3, model=sd3.5-large-turbo; no negative prompt)
- own:stability/sd3.5-large        SD 3.5 Large   (sd3, model=sd3.5-large)
- own:stability/stable-image-ultra Stable Image Ultra (POST /v2beta/stable-image/generate/ultra)

Key names (env or lp vault): STABILITY_API_KEY, then STABILITY_KEY.
Base URL: https://api.stability.ai (LP_MEDIAPROV_STABILITY_BASE overrides it, tests only).

opts: ratio (or aspect_ratio) one of the model's ratios, default 1:1; seed
(0..4294967294); negative_prompt (or negative); output_format png|jpeg|webp
(default png); style_preset (Core only, e.g. "photographic"); n 1..4 (one
request per image).

HTTP errors: 400 -> bad_input, 401 -> auth, 402 -> quota (out of credits),
403 -> refused when the content filter flagged it, else auth, 413 -> bad_input,
422 -> refused when moderated, else bad_input, 429 -> quota (rate limited),
5xx -> provider (retried twice). A 200 with finish-reason CONTENT_FILTERED is
refused.

Pricing is NOT included here on purpose: Stability AI bills the person's own
account at its own rates.
"""

import base64
import json
import os
import re
import socket
import sys
import time
import uuid

PROVIDER = {
    "id": "stability",
    "label": "Stability AI",
    "keys": ["STABILITY_API_KEY", "STABILITY_KEY"],
    "base": "https://api.stability.ai",
}

# The aspect_ratio values Stable Image v2beta accepts (no 4:3 / 3:4).
RATIOS = ["1:1", "16:9", "9:16", "3:2", "2:3", "4:5", "5:4", "21:9", "9:21"]


def _m(model, label, note, endpoint, fix=None, **extra):
    e = {
        "id": "own:stability/" + model,
        "provider": "stability",
        "api": "stability",
        "model": model,
        "kind": "image",
        "label": label,
        "note": note,
        "ratios": list(RATIOS),
        "images": 0,
        "endpoint": endpoint,
    }
    if fix:
        e["fix"] = fix
    e.update(extra)
    return e


# Cheapest first.
MODELS = [
    _m("sd3.5-flash", "SD 3.5 Flash", "fastest drafts", "sd3", {"model": "sd3.5-flash"}),
    _m("stable-image-core", "Stable Image Core", "fast, style presets", "core"),
    _m("sd3.5-medium", "SD 3.5 Medium", "balanced", "sd3", {"model": "sd3.5-medium"}),
    _m("sd3.5-large-turbo", "SD 3.5 Large Turbo", "large quality, fewer steps", "sd3",
       {"model": "sd3.5-large-turbo"}, negative=False),
    _m("sd3.5-large", "SD 3.5 Large", "high quality", "sd3", {"model": "sd3.5-large"}),
    _m("stable-image-ultra", "Stable Image Ultra", "best quality", "ultra"),
]

CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")
FORMATS = {"png": "image/png", "jpeg": "image/jpeg", "jpg": "image/jpeg", "webp": "image/webp"}
SEED_MAX = 4294967294
RETRIES = 2


class ProviderError(Exception):
    """A failure with a short code and words a person can act on."""

    def __init__(self, code, message, status=None, unreachable=False, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.job = job  # shared contract field (lp/mediaprov/contract.py); Stability answers synchronously
        # True when Stability AI could not be reached at all (DNS, refused, TLS), not a bad answer.
        self.unreachable = unreachable

    def __str__(self):
        return self.message


KEY_MIN = 16  # real Stability keys are "sk-" plus ~48 characters


def _key_forms(key):
    """The key as it may show up in a message: raw, and escaped the way repr()/bytes reprs print it."""
    forms = {key}
    for f in (repr(key)[1:-1], repr(key.encode("utf-8", "backslashreplace"))[2:-1]):
        forms.add(f)
    return [f for f in forms if f]


def _redact(text, key):
    s = "" if text is None else str(text)
    key = "" if key is None else str(key)
    # A very short "key" is no real key: replacing it everywhere would only mangle the words.
    if len(key) >= 8:
        for f in sorted(_key_forms(key), key=len, reverse=True):
            s = s.replace(f, "[redacted]")
        # Partial echoes (some APIs print the first/last chars of a key).
        if len(key) >= KEY_MIN:
            for f in _key_forms(key):
                s = s.replace(f[:8], "[redacted]").replace(f[-8:], "[redacted]")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{6,}", r"\1[redacted]", s)
    s = re.sub(r"\bsk-[A-Za-z0-9_\-]{6,}", "[redacted]", s)
    return s


def _base():
    return (os.environ.get("LP_MEDIAPROV_STABILITY_BASE") or PROVIDER["base"]).rstrip("/")


def _multipart(fields):
    boundary = "lpstab" + uuid.uuid4().hex
    out = []
    for name, value in fields:
        out.append(("--%s\r\n" % boundary).encode())
        out.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode())
        out.append(str(value).encode("utf-8"))
        out.append(b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode())
    return b"".join(out), "multipart/form-data; boundary=" + boundary


def _urllib_http(timeout):
    import urllib.error
    import urllib.request

    def call(method, url, headers, body):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers.items()), r.read()
        except urllib.error.HTTPError as e:
            try:
                data = e.read()
            except Exception:
                data = b""
            return e.code, dict(e.headers.items()) if e.headers else {}, data
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise TimeoutError("timed out")
            raise ConnectionError(str(e.reason))

    return call


def _check_key(key):
    """A key that is empty, too short, or has spaces/control characters inside is refused before any request:
    http.client would otherwise put the raw value into its 'Invalid header value' error."""
    if not key or not str(key).strip():
        raise ProviderError("auth", "No Stability AI key. Set STABILITY_API_KEY or add it to the lp vault.")
    key = str(key).strip()
    if len(key) < KEY_MIN or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in key):
        raise ProviderError("auth", "The Stability AI key does not look right (too short, or it has spaces, line "
                                    "breaks or other odd characters in it). Copy it again from "
                                    "platform.stability.ai/account/keys.")
    return key


def _whole(v, what, lo, hi):
    """int from an int or a numeric string; bools, fractions and junk are bad_input."""
    words = "%s must be a whole number from %d to %d." % (what, lo, hi)
    if isinstance(v, bool):
        raise ProviderError("bad_input", words)
    if isinstance(v, float):
        if v != v or v != int(v):
            raise ProviderError("bad_input", words)
        v = int(v)
    elif not isinstance(v, int):
        try:
            v = int(str(v).strip())
        except (TypeError, ValueError):
            raise ProviderError("bad_input", words)
    if v < lo or v > hi:
        raise ProviderError("bad_input", words)
    return v


def _sniff(data):
    """mime from the first bytes for PNG/JPEG/WEBP, else None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _hget(headers, name):
    for k, v in (headers or {}).items():
        if str(k).lower() == name:
            return v
    return None


def _provider_words(body):
    """Stability error bodies: {"id", "name", "errors": [...]}. Returns (name, words, id)."""
    try:
        j = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        txt = (body or b"").decode("utf-8", "replace").strip()
        return "", txt[:300], ""
    if not isinstance(j, dict):
        return "", str(j)[:300], ""
    errs = j.get("errors") or j.get("message") or j.get("error") or ""
    if isinstance(errs, list):
        errs = "; ".join(str(x) for x in errs)
    return str(j.get("name") or ""), str(errs)[:300], str(j.get("id") or "")


def _error_for(status, body, key):
    name, words, _ = _provider_words(body)
    words = _redact(words, key)
    said = (" Stability AI said: " + words) if words else ""
    moderated = "moderation" in name.lower() or "moderat" in words.lower() or "flagged" in words.lower()
    if status == 401:
        return ProviderError("auth", "Stability AI did not accept the key. Check STABILITY_API_KEY (platform.stability.ai/account/keys)." + said, status)
    if status == 402:
        return ProviderError("quota", "Your Stability AI account is out of credits. Add credits at platform.stability.ai/account/credits." + said, status)
    if status == 403:
        if moderated:
            return ProviderError("refused", "Stability AI's content filter refused this prompt. Try different words." + said, status)
        return ProviderError("auth", "Stability AI refused this key for that model." + said, status)
    if status == 422:
        if moderated:
            return ProviderError("refused", "Stability AI's content filter refused this prompt. Try different words." + said, status)
        return ProviderError("bad_input", "Stability AI rejected the request." + said, status)
    if status in (400, 413):
        return ProviderError("bad_input", "Stability AI rejected the request." + said, status)
    if status == 429:
        return ProviderError("quota", "Stability AI is rate limiting this key. Wait a minute and try again." + said, status)
    if status >= 500:
        return ProviderError("provider", "Stability AI had a problem on its side (HTTP %d). Try again later." % status + said, status)
    return ProviderError("provider", "Stability AI answered HTTP %d." % status + said, status)


def _form(model, prompt, opts):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError("bad_input", "Write a prompt first.")
    if len(prompt) > 10000:
        raise ProviderError("bad_input", "The prompt is too long for Stability AI (10000 characters max).")
    ratio = opts.get("ratio") or opts.get("aspect_ratio") or "1:1"
    if ratio not in model.get("ratios", RATIOS):
        raise ProviderError("bad_input", "%s does not do aspect ratio %s. Pick one of: %s." % (
            model.get("label", model.get("model")), ratio, ", ".join(model.get("ratios", RATIOS))))
    fmt = str(opts.get("output_format") or "png").lower()
    if fmt not in FORMATS:
        raise ProviderError("bad_input", "Output format must be png, jpeg or webp.")
    if fmt == "jpg":
        fmt = "jpeg"
    fields = [("prompt", prompt.strip()), ("aspect_ratio", ratio), ("output_format", fmt)]
    for k, v in (model.get("fix") or {}).items():
        fields.append((k, v))
    seed = opts.get("seed")
    if seed is not None and seed != "":
        fields.append(("seed", _whole(seed, "Seed", 0, SEED_MAX)))
    neg = opts.get("negative_prompt") or opts.get("negative")
    if neg:
        if model.get("negative") is False:
            raise ProviderError("bad_input", "%s does not take a negative prompt." % model.get("label"))
        fields.append(("negative_prompt", str(neg)))
    style = opts.get("style_preset")
    if style:
        if model.get("endpoint") != "core":
            raise ProviderError("bad_input", "Style presets work only with Stable Image Core.")
        fields.append(("style_preset", str(style)))
    return fields, FORMATS[fmt]


def _one(url, fields, mime, key, http, sleep, deadline):
    body, ctype = _multipart(fields)
    headers = {
        "Authorization": "Bearer " + key,
        "Accept": "image/*",
        "Content-Type": ctype,
        "User-Agent": "logicpacks-lpc",
        "stability-client-id": "logicpacks-lpc",
    }
    attempt = 0
    while True:
        if time.monotonic() >= deadline:
            raise ProviderError("timeout", "Stability AI took too long to answer. Try again.")
        try:
            status, rh, data = http("POST", url, headers, body)
        except (TimeoutError, socket.timeout):
            raise ProviderError("timeout", "Stability AI took too long to answer. Try again.")
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError("provider", "Could not reach Stability AI: %s" % _redact(e, key), unreachable=True)
        if status >= 500 and attempt < RETRIES and time.monotonic() + 2 * (attempt + 1) < deadline:
            attempt += 1
            sleep(2 * attempt)
            continue
        break
    if status != 200:
        raise _error_for(status, data or b"", key)
    data = data or b""
    ct = str(_hget(rh, "content-type") or "").lower()
    finish = str(_hget(rh, "finish-reason") or "")
    job = str(_hget(rh, "x-request-id") or _hget(rh, "request-id") or "")
    is_json = ct.split(";")[0].strip().endswith("json")
    if is_json:
        try:
            j = json.loads(data.decode("utf-8"))
            finish = str(j.get("finish_reason") or finish)
            data = base64.b64decode(j.get("image") or "")
        except Exception:
            raise ProviderError("provider", "Stability AI sent an answer that could not be read.", status)
    if finish.upper() == "CONTENT_FILTERED":
        raise ProviderError("refused", "Stability AI's content filter blocked this image. Try different words.")
    if not data:
        raise ProviderError("provider", "Stability AI sent no image back.", status)
    sniffed = _sniff(data)
    if ct.startswith("image/"):
        mime = ct.split(";")[0].strip()
    elif sniffed:
        mime = sniffed
    elif not is_json:
        # A captive portal, proxy or wrong base URL answering 200 with a web page: never save that as an image.
        raise ProviderError("provider", "The answer was not an image (Content-Type %s). A proxy, captive portal or "
                                        "wrong address may be in the way." % (_redact(ct, key)[:60] or "missing"),
                            status)
    else:
        raise ProviderError("provider", "Stability AI's answer held no PNG, JPEG or WEBP image.", status)
    return {"bytes": data, "mime": mime}, job


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600):
    """Make image(s) with one Stability AI model. See the module docstring."""
    opts = dict(opts or {})
    if not isinstance(model, dict) or model.get("provider") != "stability":
        raise ProviderError("bad_input", "That model is not a Stability AI model.")
    endpoint = model.get("endpoint")
    if endpoint not in ("core", "ultra", "sd3"):
        known = {m["model"]: m for m in MODELS}
        if model.get("model") in known:
            model = dict(known[model["model"]], **{k: v for k, v in model.items() if k != "endpoint"})
            endpoint = model["endpoint"]
        else:
            raise ProviderError("bad_input", "Unknown Stability AI model: %s." % model.get("model"))
    if model.get("kind", "image") != "image":
        raise ProviderError("bad_input", "Stability AI models here make images only.")
    key = _check_key(key)
    n = opts.get("n")
    n = 1 if n is None or n == "" else _whole(n, "n", 1, 4)
    fields, mime = _form(model, prompt, opts)
    http = http or _urllib_http(timeout)
    url = "%s/v2beta/stable-image/generate/%s" % (_base(), endpoint)
    deadline = time.monotonic() + float(timeout)
    files, jobs = [], []
    for _ in range(n):
        f, job = _one(url, fields, mime, key, http, sleep, deadline)
        files.append(f)
        if job:
            jobs.append(job)
    job = ",".join(jobs) if jobs else "stability-" + uuid.uuid4().hex[:12]
    return {"files": files, "job": _redact(job, key)}


def find_model(name):
    """own:stability/<m>, stability/<m> or <m> -> MODELS entry, or None."""
    n = str(name or "")
    for pre in ("own:stability/", "stability/"):
        if n.startswith(pre):
            n = n[len(pre):]
    for m in MODELS:
        if m["model"] == n or m["id"] == name:
            return m
    return None


def key_from_env(env=None):
    env = os.environ if env is None else env
    for k in PROVIDER["keys"]:
        if env.get(k, "").strip():
            return env[k].strip()
    return ""


# The CLI below follows lpc's conventions (lp/lpc/out.py): its exit table and its error shape
#   {"ok": false, "error": {"code", "message", "hint"}, "exit_code", "command", "provider_code"}.
# A copy of the codes used here, so this module still runs alone (stdlib only, no lp.lpc import needed).
_LPC_EXIT = {"error": 1, "usage": 2, "limit": 7, "missing_dependency": 9, "timeout": 11, "network": 12,
             "forbidden": 13}
try:  # the source of truth when lp.lpc is there; the numbers above must match it (a test checks)
    from lp.lpc import out as _lpc_out
    _LPC_EXIT = {k: _lpc_out.CODE[k] for k in _LPC_EXIT}
except Exception:  # pragma: no cover - standalone copy
    _lpc_out = None

COMMAND = "mediaprov.stability"


def lpc_code(e):
    """ProviderError -> lpc error name (lp/lpc/out.py EXIT)."""
    if e.code == "bad_input":
        return "usage"
    if e.code == "auth":
        return "forbidden"
    if e.code == "quota":
        return "limit"
    if e.code == "timeout":
        return "timeout"
    if e.code == "provider" and (e.unreachable or (e.status or 0) >= 500):
        return "network"
    return "error"  # refused by the content filter, or an answer that could not be used


class _Fail(Exception):
    def __init__(self, code, message, hint=None, provider_code=None):
        super().__init__(message)
        self.code, self.message, self.hint, self.provider_code = code, message, hint, provider_code


_HINTS = {
    "usage": "python -m lp.mediaprov.stability --help",
    "forbidden": "check the key at platform.stability.ai/account/keys",
    "missing_dependency": "set STABILITY_API_KEY (or add it to the lp vault)",
    "limit": "add credits or wait a minute, then try again",
    "timeout": "try again, or raise --timeout",
    "network": "check the connection; Stability AI may be down",
}


def _out_paths(out, n):
    if n == 1:
        return [out]
    stem, ext = os.path.splitext(out)
    return ["%s-%d%s" % (stem, i + 1, ext) for i in range(n)]


def _check_out(path):
    """Fail before the (paid) request when the image could not be saved."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    if os.path.isdir(path):
        raise _Fail("usage", "--out %s is a folder; give a file name." % path)
    if not os.path.isdir(d):
        raise _Fail("usage", "The folder for --out does not exist: %s" % d, hint="create it first or pick another path")
    if not os.access(d, os.W_OK) or (os.path.exists(path) and not os.access(path, os.W_OK)):
        raise _Fail("usage", "Cannot write --out %s (no permission)." % path, hint="pick a path you can write")


def main(argv=None):
    """python -m lp.mediaprov.stability --prompt ... [--model ...] [--n 1..4] --out file.png [--json]

    A direct entry for this one adapter (tests and scripts); people and agents normally use `lpc gen image`.
    Output and exit codes follow lpc (lp/lpc/out.py): 0 ok, 1 error (content filter refused it, or an unusable
    answer, or the file could not be saved), 2 usage, 7 limit (credits / rate limit), 9 missing_dependency (no key),
    11 timeout, 12 network (Stability AI unreachable or failing), 13 forbidden (key refused).
    --json (or LPC_JSON=1): stdout is exactly one JSON object, also for argument errors.
    """
    import argparse

    argv = list(sys.argv[1:] if argv is None else argv)
    env_json = (os.environ.get("LPC_JSON") or "").strip().lower() not in ("", "0", "false", "no", "off")
    json_mode = env_json or "--json" in argv

    class _Parser(argparse.ArgumentParser):
        def error(self, message):
            raise _Fail("usage", message)

    ap = _Parser(prog="python -m lp.mediaprov.stability",
                 description="Make an image with your own Stability AI key (STABILITY_API_KEY).")
    ap.add_argument("--model", default="stable-image-core")
    ap.add_argument("--prompt", default="")
    ap.add_argument("--ratio", default="1:1")
    ap.add_argument("--seed", default=None)
    ap.add_argument("--negative", default="")
    ap.add_argument("--format", default="png")
    ap.add_argument("--style", default="")
    ap.add_argument("--n", default="1", help="images to make, 1..4 (file-1.png, file-2.png, ...)")
    ap.add_argument("--out", default="")
    ap.add_argument("--timeout", default="600")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--list", action="store_true", help="list models and exit")

    def emit(obj, text):
        if json_mode:
            sys.stdout.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(text + "\n")
        sys.stdout.flush()

    key = ""
    try:
        try:
            a = ap.parse_args(argv)
        except SystemExit as e:  # --help
            return int(e.code or 0)
        if a.list:
            emit({"ok": True, "provider": PROVIDER, "models": MODELS},
                 "\n".join("%s  %s" % (m["id"], m["label"]) for m in MODELS))
            return 0
        key = key_from_env()
        m = find_model(a.model)
        if not m:
            raise _Fail("usage", "Unknown Stability AI model %s." % a.model,
                        hint="python -m lp.mediaprov.stability --list")
        if not a.out:
            raise _Fail("usage", "Give --out <file> for the image.")
        try:
            timeout = float(a.timeout)
            if not timeout > 0:
                raise ValueError
        except ValueError:
            raise _Fail("usage", "--timeout must be a number of seconds above 0.")
        n = _whole(a.n, "--n", 1, 4)
        if not key:
            raise _Fail("missing_dependency", "No Stability AI key on this computer.", provider_code="auth")
        paths = _out_paths(a.out, n)
        for p in paths:
            _check_out(p)
        opts = {"ratio": a.ratio, "output_format": a.format, "n": n}
        if a.seed is not None:
            opts["seed"] = a.seed
        if a.negative:
            opts["negative_prompt"] = a.negative
        if a.style:
            opts["style_preset"] = a.style
        r = generate(m, a.prompt, opts, key, timeout=timeout)
        saved = []
        for p, f in zip(paths, r["files"]):
            try:
                with open(p, "wb") as fh:
                    fh.write(f["bytes"])
            except OSError as e:
                raise _Fail("error", "The image was made but could not be saved to %s: %s" % (
                    p, e.strerror or e.__class__.__name__), hint="free some space or pick another --out",
                    provider_code=None)
            saved.append({"out": p, "mime": f["mime"], "bytes": len(f["bytes"])})
        emit({"ok": True, "out": saved[0]["out"], "mime": saved[0]["mime"], "files": saved, "job": r["job"],
              "model": m["id"]},
             "\n".join("saved %s (%s)" % (s["out"], s["mime"]) for s in saved))
        return 0
    except ProviderError as e:
        f = _Fail(lpc_code(e), e.message, provider_code=e.code)
    except _Fail as e:
        f = e
    except KeyboardInterrupt:
        f = _Fail("error", "stopped")
        f.exit_code = 130
    msg = _redact(f.message, key)
    hint = f.hint or _HINTS.get(f.code)
    code = getattr(f, "exit_code", None) or _LPC_EXIT.get(f.code, 1)
    err = {"code": f.code, "message": msg}
    if hint:
        err["hint"] = hint
    obj = {"ok": False, "error": err, "exit_code": code, "command": COMMAND}
    if f.provider_code:
        obj["provider_code"] = f.provider_code
    if json_mode:
        emit(obj, "")
    else:
        sys.stderr.write("error (%s): %s%s\n" % (f.code, msg, ("\n  hint: " + hint) if hint else ""))
    return code


if __name__ == "__main__":
    sys.exit(main())
