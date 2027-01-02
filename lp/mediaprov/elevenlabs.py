"""ElevenLabs audio (text to speech, sound effects, music) straight from this computer with your own ElevenLabs key
(never through LogicPacks). Answers are audio/mpeg files written to out_dir.

Contract (the lp/mediaprov adapter shape, with kind "audio"):
    PROVIDER   {"id": "elevenlabs", "label": "ElevenLabs", "kind": "audio", "kinds": ["audio"], "keys": [VAULT],
                "base", "env_base"}
    VAULT      ELEVENLABS_API_KEY (the environment first, then this computer's vault; read by the caller)
    MODELS     [{"id": "own:elevenlabs/<model>", "provider", "api", "model", "kind": "audio", "task": "tts" | "sfx" |
                 "music", "label", "note"}]
    ProviderError(code, message, status=None, job=None): code is one of CODES; .message never holds the key.
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=180)
        -> {"files": [{"path", "mime": "audio/mpeg", "bytes", "kind": "audio"}], "job": "<request id or None>",
            "provider": "elevenlabs", "model": "own:elevenlabs/<model>", "kind": "audio", "status": "done",
            "meta": {"task", ...}}
        opts   tts:   voice (a voice id; default DEFAULT_VOICE), stability, similarity, style, speed, language,
                      format (mp3_44100_128 ...), out_dir
               sfx:   seconds (0.5-30), influence (0-1), format, out_dir
               music: seconds (3-300), format, out_dir
    run(model, prompt, opts=None, key=None, out_dir=None, ...)
        -> the shared result (lp/mediaprov/contract.result_from) with kind "audio"; raises contract.MediaError only.
    voices(key, http=None, timeout=30) -> [{"id", "name", "category", "labels", "preview_url"}]   (read-only GET)

    http   optional callable http(method, url, headers, body, timeout) -> (status, headers, body bytes). The default is
           urllib that never follows a redirect (the key is on every request).
    Base URL: env LP_MEDIAPROV_ELEVENLABS_BASE (default https://api.elevenlabs.io/v1; https only, except loopback).

Flow: POST <base>/text-to-speech/<voice>?output_format=..., POST <base>/sound-generation, POST <base>/music; each answers
the audio bytes in one call. Errors: 401 invalid key -> auth, 401 quota_exceeded / 402 / 429 -> quota, 422 or a missing
voice -> bad_input (the voice id is named), 5xx -> provider.

contract.result_from keeps kind "audio" for files given by path (this module always writes them itself); byte or URL
answers would get an image extension there today: docs/mediaprov/AUDIO-CONTRACT.md has the proposed contract change.
"""
import collections.abc
import http.client as _httpc
import ipaddress
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from ..util import scrub_keys, term_safe

VAULT = "ELEVENLABS_API_KEY"
BASE_ENV = "LP_MEDIAPROV_ELEVENLABS_BASE"
DEFAULT_BASE = "https://api.elevenlabs.io/v1"
PROVIDER = {"id": "elevenlabs", "label": "ElevenLabs", "kind": "audio", "kinds": ["audio"], "keys": [VAULT],
            "base": DEFAULT_BASE, "env_base": BASE_ENV}
_PID = PROVIDER["id"]
CODES = ("auth", "quota", "refused", "bad_input", "timeout", "network", "provider", "no_key", "not_found")
DEFAULT_VOICE = "21m00Tcm4TlvDq8NWUAT"          # ElevenLabs' public premade voice "Rachel"
DEFAULT_FORMAT = "mp3_44100_128"
FORMAT_RE = re.compile(r"^mp3_(22050|24000|44100)_(32|64|96|128|192)$")
VOICE_RE = re.compile(r"^[A-Za-z0-9]{8,64}$")
MAX_TEXT = 5000                                 # sound effects / music prompts and any model not listed below
# Characters per request ElevenLabs takes per TTS model (checked here, before the call, for a clear local message).
MAX_TEXT_BY_MODEL = {"eleven_v3": 3000, "eleven_multilingual_v2": 10000, "eleven_flash_v2_5": 40000,
                     "eleven_turbo_v2_5": 40000}
# The no-key words match contract.HINT["no_key"] (one error, one instruction). `lp keys add` is what stores it today:
# `lpc keys own add` has no elevenlabs provider yet (wiring item in docs/mediaprov/AUDIO-CONTRACT.md).
NO_KEY_MSG = "no ElevenLabs key: set %s in the environment, or store it with `lp keys add %s`" % (VAULT, VAULT)
MAX_AUDIO = 64 * 1024 * 1024
MIME = "audio/mpeg"


def _m(model, task, label, note):
    return {"id": "own:%s/%s" % (_PID, model), "provider": _PID, "api": _PID, "model": model, "kind": "audio",
            "kinds": ["audio"], "task": task, "label": label, "note": note}


MODELS = [
    _m("eleven_multilingual_v2", "tts", "ElevenLabs Multilingual v2", "text to speech, 29 languages, best quality"),
    _m("eleven_flash_v2_5", "tts", "ElevenLabs Flash v2.5", "text to speech, fastest and cheapest"),
    _m("eleven_turbo_v2_5", "tts", "ElevenLabs Turbo v2.5", "text to speech, fast"),
    _m("eleven_v3", "tts", "ElevenLabs v3", "text to speech, most expressive"),
    _m("sound-effects", "sfx", "ElevenLabs Sound Effects", "a sound effect from a description, 0.5-30 s"),
    _m("music_v1", "music", "ElevenLabs Music", "a song or instrumental from a prompt, 3 s - 5 min"),
]
_BY_NAME = {m["model"]: m for m in MODELS}


class ProviderError(Exception):
    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code, self.message, self.status, self.job, self.provider = code, message, status, job, _PID

    def __str__(self):
        return "%s (%s): %s" % (_PID, self.code, self.message)


def _safe(text, key):
    return term_safe(scrub_keys(text, key))[:400]


def _check_key(key):
    key = str(key or "").strip()
    if not key:
        raise ProviderError("no_key", NO_KEY_MSG)
    if any(ord(c) < 0x21 or ord(c) > 0x7e for c in key):
        raise ProviderError("auth", "the ElevenLabs key has a space, line break or other odd character in it: paste it again")
    return key


def _is_loop(host):
    host = (host or "").lower().strip("[]")
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _base():
    raw = (os.environ.get(BASE_ENV) or DEFAULT_BASE).strip().rstrip("/")
    u = urllib.parse.urlsplit(raw)
    if u.scheme not in ("https", "http") or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ProviderError("bad_input", "%s is not an API root URL (https://host[/path])" % BASE_ENV)
    if u.scheme == "http" and not _is_loop(u.hostname):
        raise ProviderError("bad_input", "%s must be https:// (http:// only for this computer)" % BASE_ENV)
    return raw


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _urllib_http(method, url, headers, body, timeout):
    """Default transport: (status, headers, body). Never follows a redirect (the key is on the request)."""
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    try:
        with _opener.open(req, timeout=timeout) as r:
            out, n = [], 0
            while True:
                b = r.read(1 << 20)
                if not b:
                    return r.status, dict(r.headers), b"".join(out)
                n += len(b)
                if n > MAX_AUDIO:
                    raise ProviderError("provider", "the answer is bigger than %d MB" % (MAX_AUDIO >> 20))
                out.append(b)
    except urllib.error.HTTPError as e:
        try:
            return e.code, dict(e.headers or {}), e.read(65536) or b""
        finally:
            e.close()


def _hget(headers, name):
    for k, v in (headers or {}).items():
        if str(k).lower() == name:
            return v
    return None


def _call(http, method, url, key, body=None, timeout=60, accept="application/json"):
    headers = {"xi-api-key": key, "Accept": accept, "User-Agent": "logicpacks-mediaprov"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    host = urllib.parse.urlsplit(url).hostname
    try:
        status, h, raw = http(method, url, headers, data, timeout)
    except ProviderError:
        raise
    except TimeoutError:
        err = ProviderError("timeout", "%s did not answer in %ss" % (host, timeout))
    except (urllib.error.URLError, OSError, ValueError, _httpc.HTTPException) as e:
        reason = getattr(e, "reason", None) or e
        if isinstance(e, _httpc.HTTPException):   # IncompleteRead, LineTooLong, RemoteDisconnected (no key inside)
            reason = "the connection broke mid-answer (%s)" % type(e).__name__
        if "timed out" in str(reason):
            err = ProviderError("timeout", "%s did not answer in %ss" % (host, timeout))
        else:
            err = ProviderError("network", "could not reach %s: %s" % (host, _safe(reason, key)))
    else:
        return status, h or {}, raw or b""
    raise err                                       # outside the except: no exception chain that could hold the key


_QUOTA = re.compile(r"quota|credit|insufficient|too_many|rate.?limit|system_busy|concurrent", re.I)
# Only a missing / invalid voice id blames the voice (not invalid_voice_settings or "voice_settings.stability ...").
_VOICE_TAG = ("voice_not_found", "invalid_voice_id", "voice_does_not_exist")
_VOICE_MSG = re.compile(r"voice[ _]?id\b.{0,40}\b(not found|does not exist|invalid|unknown)|"
                        r"\b(invalid|unknown) voice[ _]?id\b|voice\b.{0,40}\b(was )?not found|voice_not_found", re.I)
_REFUSED = re.compile(r"moderat|safety|unsafe|policy|prohibited|blocked|terms", re.I)


def _error(status, raw, key, job=None, voice=None):
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        d = {}
    tag, msg = "", ""
    det = d.get("detail") if isinstance(d, dict) else None
    if isinstance(det, dict):
        tag, msg = str(det.get("status") or det.get("code") or ""), str(det.get("message") or "")
    elif isinstance(det, list):                     # FastAPI validation errors
        msg = "; ".join(str(x.get("msg") or "") for x in det if isinstance(x, dict))[:300]
    elif isinstance(det, str):
        msg = det
    elif isinstance(d, dict):
        msg = str(d.get("message") or d.get("error") or "")
    text = "%s %s" % (tag, msg)
    if 300 <= status < 400:
        code, msg = "provider", "a redirect, which is not followed with your key"
    elif _QUOTA.search(tag) or status in (402, 429):
        code = "quota"
    elif status in (401, 403):
        code = "auth"
    elif voice and status in (400, 404, 422) and (tag.lower() in _VOICE_TAG or _VOICE_MSG.search(msg)):
        code, msg = "bad_input", "no voice %r on this ElevenLabs account (list them: voices()): %s" % (voice, msg)
    elif _REFUSED.search(text):
        code = "refused"
    elif status in (408, 504):
        code = "timeout"
    elif status in (400, 404, 413, 422):
        code = "bad_input"
    else:
        code = "provider"
    words = _safe(msg, key) or "HTTP %s" % status
    return ProviderError(code, "ElevenLabs said %s: %s" % (status, words), status=status, job=job)


def _opts(opts):
    if opts is None:
        return {}
    if not isinstance(opts, collections.abc.Mapping):
        raise ProviderError("bad_input", "opts must be a dict of options")
    return dict(opts)


def _num(o, name, lo, hi, cast=float):
    v = o.get(name)
    if v is None:
        return None
    try:
        if isinstance(v, bool):
            raise ValueError
        v = cast(v)
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "%s must be a number from %s to %s" % (name, lo, hi))
    if not lo <= v <= hi:
        raise ProviderError("bad_input", "%s must be from %s to %s (got %s)" % (name, lo, hi, v))
    return v


def find(model):
    name = str(model or "").strip()
    if name.startswith("own:"):
        name = name[4:]
    if name.startswith(_PID + "/"):
        name = name[len(_PID) + 1:]
    m = _BY_NAME.get(name)
    if m is None:
        raise ProviderError("not_found", "no ElevenLabs model %r (one of %s)" % (
            term_safe(str(model))[:64], ", ".join(sorted(_BY_NAME))))
    return m


def _request(m, prompt, o):
    fmt = str(o.get("format") or DEFAULT_FORMAT)
    if not FORMAT_RE.match(fmt):
        raise ProviderError("bad_input", "format must be an mp3 format like %s" % DEFAULT_FORMAT)
    q = "?" + urllib.parse.urlencode({"output_format": fmt})
    meta = {"task": m["task"], "format": fmt}
    if m["task"] == "tts":
        voice = str(o.get("voice") or o.get("voice_id") or DEFAULT_VOICE)
        if not VOICE_RE.match(voice):
            raise ProviderError("bad_input", "voice must be an ElevenLabs voice id (letters and digits; list: voices())")
        body = {"text": prompt, "model_id": m["model"]}
        vs = {}
        for name, api in (("stability", "stability"), ("similarity", "similarity_boost"), ("style", "style")):
            v = _num(o, name, 0, 1)
            if v is not None:
                vs[api] = v
        sp = _num(o, "speed", 0.7, 1.2)
        if sp is not None:
            vs["speed"] = sp
        if vs:
            body["voice_settings"] = vs
        lang = o.get("language")
        if lang:
            if not re.match(r"^[a-z]{2,3}$", str(lang)):
                raise ProviderError("bad_input", "language must be a 2-3 letter ISO code like en")
            body["language_code"] = str(lang)
        meta["voice"] = voice
        return "/text-to-speech/%s%s" % (voice, q), body, meta, voice
    if m["task"] == "sfx":
        body = {"text": prompt}
        s = _num(o, "seconds", 0.5, 30)
        if s is not None:
            body["duration_seconds"] = s
            meta["seconds"] = s
        inf = _num(o, "influence", 0, 1)
        if inf is not None:
            body["prompt_influence"] = inf
        return "/sound-generation%s" % q, body, meta, None
    body = {"prompt": prompt, "model_id": m["model"]}
    s = _num(o, "seconds", 3, 300)
    if s is not None:
        body["music_length_ms"] = int(s * 1000)
        meta["seconds"] = s
    return "/music%s" % q, body, meta, None


def _looks_audio(data, ctype):
    if ctype.startswith("audio/"):
        return True
    return data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)


def _write_new(out_dir, stem, data):
    """Write data to <stem>.mp3 (or <stem>-N.mp3) created exclusively: two runs at once never overwrite each other."""
    for i in range(1, 10000):
        p = os.path.join(out_dir, "%s.mp3" % stem if i == 1 else "%s-%d.mp3" % (stem, i))
        try:
            f = open(p, "xb")
        except FileExistsError:
            continue
        with f:
            f.write(data)
        return p
    raise ProviderError("bad_input", "no free file name for %s in %s" % (stem, out_dir))


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=180):
    """One ElevenLabs call -> the adapter answer (files written to opts["out_dir"] or a temp folder)."""
    m = find(model)
    key = _check_key(key)
    o = _opts(opts)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError("bad_input", "a prompt (the text to speak or the sound to make) is needed")
    limit = MAX_TEXT_BY_MODEL.get(m["model"], MAX_TEXT)
    if len(prompt) > limit:
        raise ProviderError("bad_input", "the text is %d characters; %s takes at most %d per request: split it" % (
            len(prompt), m["model"], limit))
    path, body, meta, voice = _request(m, prompt, o)
    url = _base() + path
    status, h, raw = _call(http or _urllib_http, "POST", url, key, body, timeout=timeout, accept=MIME)
    job = _hget(h, "request-id") or _hget(h, "x-request-id")
    job = (re.sub(r"[^A-Za-z0-9_.:-]", "", term_safe(job))[:64] or None) if job else None
    # the file name never takes ':' (an NTFS alternate data stream) or anything but these characters
    stem_id = re.sub(r"[^A-Za-z0-9_.-]", "", job or "").strip(".")[:64] or time.strftime("%Y%m%d-%H%M%S")
    if status != 200:
        raise _error(status, raw, key, job=job, voice=voice)
    ctype = str(_hget(h, "content-type") or "").split(";")[0].strip().lower()
    if not raw or not _looks_audio(raw, ctype):
        raise ProviderError("provider", "ElevenLabs answered without audio (%s)" % (_safe(ctype, key) or "no type"),
                            status=status, job=job)
    out_dir = os.path.abspath(os.path.expanduser(str(o.get("out_dir") or tempfile.mkdtemp(prefix="lpc-audio-"))))
    try:
        os.makedirs(out_dir, exist_ok=True)
        fp = _write_new(out_dir, "elevenlabs-%s-%s" % (m["task"], stem_id), raw)
    except OSError as e:
        raise ProviderError("bad_input", "cannot write the audio to %s: %s" % (out_dir, e.strerror or e), job=job)
    return {"files": [{"path": fp, "mime": MIME, "bytes": len(raw), "kind": "audio"}], "job": job,
            "provider": _PID, "model": m["id"], "kind": "audio", "status": "done", "meta": meta}


def run(model, prompt, opts=None, key=None, out_dir=None, http=None, sleep=time.sleep, timeout=180):
    """generate() in the shared contract shape: contract.result_from(...) with kind "audio", or contract.MediaError."""
    from . import contract
    started = time.monotonic()
    if key is None:
        key = os.environ.get(VAULT) or None
    secrets = contract.secrets_of(key)
    try:
        o = _opts(opts)
        if out_dir is not None:
            o["out_dir"] = out_dir
        mid = find(model)["id"]
    except ProviderError as e:
        raise contract.error_from(e, _PID, str(model), secrets, label=PROVIDER["label"], keys=[VAULT]) from None
    try:
        raw = generate(mid, prompt, o, key, http=http, sleep=sleep, timeout=timeout)
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        raise contract.error_from(e, _PID, mid, secrets, label=PROVIDER["label"], keys=[VAULT]) from None
    out = contract.result_from(raw, _PID, mid, "audio", o.get("out_dir") or os.path.dirname(raw["files"][0]["path"]),
                               secrets, started=started, label=PROVIDER["label"], keys=[VAULT])
    out["meta"] = contract.scrub_obj(raw.get("meta") or {}, secrets)
    return out


def voices(key, http=None, timeout=30):
    """The voices on this account (read-only GET /voices): [{"id", "name", "category", "labels", "preview_url"}]."""
    key = _check_key(key)
    status, _h, raw = _call(http or _urllib_http, "GET", _base() + "/voices", key, timeout=timeout)
    if status != 200:
        raise _error(status, raw, key)
    try:
        d = json.loads(raw)
        items = d["voices"]
        assert isinstance(items, list)
    except (ValueError, KeyError, TypeError, AssertionError):
        raise ProviderError("provider", "ElevenLabs answered the voice list in an unknown shape", status=status) from None
    out = []
    for v in items:
        if not isinstance(v, dict) or not isinstance(v.get("voice_id"), str):
            continue
        labels = v.get("labels") if isinstance(v.get("labels"), dict) else {}
        out.append({"id": _safe(v["voice_id"], key)[:64], "name": _safe(v.get("name") or "", key)[:80],
                    "category": _safe(v.get("category") or "", key)[:32],
                    "labels": {_safe(a, key)[:32]: _safe(b, key)[:64] for a, b in labels.items()},
                    "preview_url": v.get("preview_url") if isinstance(v.get("preview_url"), str)
                    and v["preview_url"].startswith("https://") else None})
    return out


def main(argv=None):
    """python -m lp.mediaprov.elevenlabs gen <model> <prompt> [--voice ID] [--seconds N] [--format F] [--stability X]
           [--similarity X] [--style X] [--speed X] [--language xx] [--influence X] [--out DIR] [--json]
       python -m lp.mediaprov.elevenlabs voices [--json]
       python -m lp.mediaprov.elevenlabs models [--json]
    The key comes from ELEVENLABS_API_KEY (or this computer's vault). Exit codes follow lp/lpc/out.py (contract.EXIT_FOR).
    --json answers are always one object: {"ok": true, "provider", ...} or {"ok": false, "error": {code, message, ...}},
    also for a usage mistake (exit 2)."""
    import argparse
    import sys
    from . import contract
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv

    class _Usage(Exception):
        pass

    class _AP(argparse.ArgumentParser):
        def error(self, message):
            if want_json:
                raise _Usage(message)
            super().error(message)

    ap = _AP(prog="python -m lp.mediaprov.elevenlabs", description="ElevenLabs audio, own key")
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=_AP)
    g = sub.add_parser("gen")
    g.add_argument("model")
    g.add_argument("prompt")
    g.add_argument("--voice", help="tts: a voice id (see `voices`)")
    g.add_argument("--seconds", type=float, help="sfx 0.5-30, music 3-300")
    g.add_argument("--format", help="mp3 format like %s" % DEFAULT_FORMAT)
    for name, hlp in (("stability", "tts 0-1"), ("similarity", "tts 0-1"), ("style", "tts 0-1"),
                      ("speed", "tts 0.7-1.2"), ("influence", "sfx prompt influence 0-1")):
        g.add_argument("--" + name, type=float, help=hlp)
    g.add_argument("--language", help="tts: 2-3 letter ISO code like en")
    g.add_argument("--out")
    g.add_argument("--timeout", type=float, default=180)
    g.add_argument("--json", action="store_true")
    for name in ("voices", "models"):
        sub.add_parser(name).add_argument("--json", action="store_true")
    try:
        a = ap.parse_args(argv)
    except _Usage as e:
        print(json.dumps({"ok": False, "error": {"code": "usage", "message": term_safe(str(e))[:400],
                                                 "hint": "python -m lp.mediaprov.elevenlabs --help", "provider": _PID,
                                                 "model": None, "status": None, "job": None}}))
        return 2
    if a.cmd == "models":
        if a.json:
            print(json.dumps({"ok": True, "provider": _PID, "models": MODELS}))
        else:
            for m in MODELS:
                print("%-36s %-6s %s" % (m["id"], m["task"], m["note"]))
        return 0
    key = os.environ.get(VAULT) or None
    if key is None:
        try:
            from .registry import _vault_get
            key = _vault_get(VAULT)
        except Exception:
            key = None
    secrets = contract.secrets_of(key)
    try:
        if a.cmd == "voices":
            try:
                res = voices(key)
            except ProviderError as e:
                raise contract.error_from(e, _PID, None, secrets, label=PROVIDER["label"], keys=[VAULT]) from None
            if a.json:
                print(json.dumps({"ok": True, "provider": _PID, "voices": res}))
            else:
                for v in res:
                    print("%-24s %-20s %s" % (v["id"], v["name"], v["category"]))
            return 0
        opts = {k: getattr(a, k) for k in ("voice", "seconds", "format", "stability", "similarity", "style", "speed",
                                             "language", "influence") if getattr(a, k) is not None}
        res = run(a.model, a.prompt, opts, key=key, out_dir=a.out, timeout=a.timeout)
    except contract.MediaError as e:
        if a.json:
            print(json.dumps({"ok": False, "error": e.to_dict()}))
        else:
            sys.stderr.write("error: %s\nhint: %s\n" % (e.message, e.hint))
        return e.exit_code
    if a.json:
        print(json.dumps(res))
    else:
        for f in res["files"]:
            print(f["path"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
