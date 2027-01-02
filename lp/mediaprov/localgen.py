"""Local, no-key image (and video) generation: ComfyUI and Automatic1111 / Forge running on this computer or the home network.
Nothing leaves the machine, nothing is charged, no key is needed. lpc gen uses this when one of them answers.

Contract (shared by every lp/mediaprov module):
    PROVIDER     {"id": "localgen", "label", "kinds", "keys": [], "base": {...}, "env": {...}, "local": True}. No key at all.
                 base comes from LP_COMFYUI_URL (default http://127.0.0.1:8188) and LP_A1111_URL (default http://127.0.0.1:7860).
    MODELS       static list: "local:comfyui" and "local:a1111" (each the server's first checkpoint). Nothing is probed at
                 import. models(refresh=False) -> the live list, one "local:<server>/<checkpoint>" entry per checkpoint.
    ProviderError  .code is one of auth | quota | refused | bad_input | timeout | provider; str() is plain words;
                 .exit is the CLI exit code (2 bad usage, 3 no local server answers, else 1); .job is the ComfyUI prompt id or None.
    generate(model, prompt, opts, key=None, http=None, sleep=time.sleep, timeout=600) -> {"files": [...], "job": ...}
        model    "local:comfyui/<ckpt>", "local:a1111/<ckpt>", "comfyui", "a1111", a bare checkpoint name, or None/"local"
                 (the first server that answers). A1111 checkpoints match by title, file name (with or without [hash] or
                 extension) or model_name.
        opts     size ("1024x768", "1K"...), ratio ("16:9"), seed, steps, negative (or negative_prompt), kind ("image"|"video"),
                 workflow (ComfyUI API-format dict or .json path; needed for video), seconds, out_dir (default: a new temp
                 dir), out (a file path), overwrite, poll, detect_timeout, on_progress
        key      ignored (local servers take no key)
        http     injectable transport: http(method, url, headers, body_bytes_or_None, timeout) -> (status, body_bytes)
                 (a 3-tuple (status, headers, body) is accepted too); a network failure may raise OSError or return status 0
        sleep    injectable; slept time counts toward timeout, so a fake sleep makes timeout tests instant
      Result: files = [{"kind", "mime", "path", "bytes" (size)}], job = ComfyUI prompt id or None, plus provider, model,
      server, url, width, height, seed, charged_usd 0.0.
    make(prompt, model=None, kind="image", ...) -> {"file", "bytes", "mime", "ext", "model", "server", "kind", "seed", ...}
                 the same job with keyword arguments (the CLI uses it).
    detect(http=None, timeout=0.5) -> [{"id": "comfyui"|"a1111", "url", "models": [checkpoint names]}] for the servers that
                 answer right now. Both are probed at the same time; returns within about 2*timeout, never hangs, [] when none.
    env_problems() -> [{"server", "url", "error"}] for LP_COMFYUI_URL / LP_A1111_URL values that are refused.
    check_url(url, resolve=True) -> the cleaned URL, or ProviderError: only loopback and private-network hosts are used
                 (127/8, ::1, 10/8, 172.16/12, 192.168/16, 100.64/10 Tailscale, fc00::/7, and names that resolve only to those;
                 with resolve=False, localhost and *.local, *.lan, *.home.arpa, *.ts.net, *.localhost are accepted unresolved).
                 Link-local (169.254.x, cloud metadata), broadcast, multicast and public hosts are refused: a picture prompt
                 should not go to somebody else's server by a typo in an env var. Every request connects to the address that
                 was checked (no second lookup), so a name can't be re-pointed between the check and the connection.

ComfyUI: POST /prompt with a built-in minimal txt2img workflow (checkpoint from /object_info/CheckpointLoaderSimple), polls
/history/<id>, fetches the output with /view. workflow= takes your own ComfyUI API-format workflow for video or anything
else; "{{prompt}}", "{{negative}}", "{{seed}}", "{{width}}", "{{height}}", "{{seconds}}", "{{ckpt}}" inside it are filled in.
A1111 / Forge (started with --api): POST /sdapi/v1/txt2img, base64 PNG out; picks the checkpoint per call (override_settings).

    python -m lp.mediaprov.localgen detect [--json]
    python -m lp.mediaprov.localgen gen "a red fox in snow" [-m local:comfyui/sdxl.safetensors] [-o fox.png] [--force] [--json]
Exit codes: 0 done, 1 failed (plain message), 2 bad usage, 3 no local server answers. With --json every outcome, usage
errors included, is one JSON object on stdout: {"ok": true, ...} or {"ok": false, "error", "code", "exit"}.
"""
import base64
import http.client
import ipaddress
import json
import os
import random
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

from .. import util
from ..util import term_safe

DEFAULT_COMFYUI = "http://127.0.0.1:8188"
DEFAULT_A1111 = "http://127.0.0.1:7860"
ENV = {"comfyui": "LP_COMFYUI_URL", "a1111": "LP_A1111_URL"}
LABELS = {"comfyui": "ComfyUI", "a1111": "Automatic1111 / Forge"}
PREFIX = "local:"
MAX_BYTES = 512 * 1024 * 1024          # one output file at most (a long video from a workflow fits)
NO_SERVER_EXIT = 3
LOOKUP_TIMEOUT = 2.0                   # a host name that never resolves can't hang anything
MAX_DEAD_POLLS = 5                     # ComfyUI not answering this many polls in a row: it stopped
CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")


def _bases():
    return {"comfyui": (os.environ.get(ENV["comfyui"]) or DEFAULT_COMFYUI).strip(),
            "a1111": (os.environ.get(ENV["a1111"]) or DEFAULT_A1111).strip()}


PROVIDER = {"id": "localgen", "label": "Local (ComfyUI / Automatic1111)", "kinds": ["image", "video"], "keys": [],
            "base": _bases(), "env": dict(ENV), "local": True, "charged_usd": 0.0}

MODELS = [
    {"id": "local:comfyui", "kind": "image", "kinds": ["image", "video"], "provider": "localgen", "server": "comfyui",
     "label": "ComfyUI on this computer (its first checkpoint; video with your own workflow)", "charged_usd": 0.0, "keys": []},
    {"id": "local:a1111", "kind": "image", "kinds": ["image"], "provider": "localgen", "server": "a1111",
     "label": "Automatic1111 / Forge on this computer (its first checkpoint)", "charged_usd": 0.0, "keys": []},
]


class ProviderError(Exception):
    """A plain-words failure; .code says what kind (see CODES); .exit is the CLI exit code."""

    def __init__(self, code, message, status=None, job=None, exit=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.job = job
        self.exit = exit if exit is not None else (2 if code == "bad_input" else 1)

    def __repr__(self):
        return "ProviderError(%r, %r)" % (self.code, str(self))


LocalGenError = ProviderError


def _bad(msg):
    return ProviderError("bad_input", msg)


def _no_server(msg):
    return ProviderError("provider", msg, exit=NO_SERVER_EXIT)


def _ts(x):
    return term_safe(x)


# ------------------------------------------------------------------ only this computer and the private network
_PRIVATE_SUFFIXES = (".local", ".lan", ".home.arpa", ".ts.net", ".localhost")
_V4_OK = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", (0x0A000000, 8), (0xAC100000, 12), (0xC0A80000, 16),
                                             (0x64400000, 10))]   # RFC 1918 private ranges; the CGNAT range (Tailscale)
_V6_OK = [ipaddress.ip_network("fc00::/7")]


def _ip_ok(ip):
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return _ip_ok(ip.ipv4_mapped)
    if ip.is_loopback:
        return True
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False                                    # link-local holds the cloud metadata address: never
    nets = _V4_OK if ip.version == 4 else _V6_OK
    return any(ip in n for n in nets)


def _refuse(host):
    return ProviderError("bad_input", "%s is not on this computer or your private network, so it is not used for local "
                         "generation. Use 127.0.0.1, a home-network address (10.x and the like), a .local or Tailscale "
                         "name (set %s or %s)." % (_ts(host), ENV["comfyui"], ENV["a1111"]))


def _lookup(host, timeout=LOOKUP_TIMEOUT):
    """getaddrinfo with a time limit (it runs in a helper thread). [address strings] or OSError."""
    box = {}

    def run():
        try:
            box["a"] = [a[4][0] for a in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]
        except Exception as e:          # noqa: BLE001 - handed back to the caller
            box["e"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if "a" in box:
        return box["a"]
    if "e" in box:
        raise OSError(str(box["e"]))
    raise OSError("the name lookup took longer than %g s" % timeout)


_ADDR_CACHE = {}
_ADDR_LOCK = threading.Lock()
_ADDR_TTL = 30.0


def _addrs(host):
    """The checked addresses to connect to for host (literal IP or name), or ProviderError. Cached for a short time."""
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        ip = None
    if ip is not None:
        if not _ip_ok(ip):
            raise _refuse(host)
        return [host]
    now = time.monotonic()
    with _ADDR_LOCK:
        hit = _ADDR_CACHE.get(host)
        if hit and hit[0] > now:
            return list(hit[1])
    try:
        found = _lookup(host)
    except (OSError, UnicodeError):
        raise ProviderError("bad_input", "%s can't be looked up from here, and only local or private-network hosts are used"
                            % _ts(host))
    out = []
    for a in found:
        try:
            ok = _ip_ok(ipaddress.ip_address(a.split("%")[0]))
        except ValueError:
            ok = False
        if not ok:
            raise _refuse(host)             # every address must be private: one public answer and the name is refused
        if a not in out:
            out.append(a)
    if not out:
        raise _refuse(host)
    with _ADDR_LOCK:
        _ADDR_CACHE[host] = (now + _ADDR_TTL, list(out))
    return out


def _split(url):
    raw = str(url or "").strip()
    u = urllib.parse.urlsplit(raw)
    try:
        host, _port = (u.hostname or "").lower().rstrip("."), u.port
    except ValueError:
        raise _bad("%r has a bad port" % _ts(raw))
    if u.scheme not in ("http", "https") or not host:
        raise _bad("%r is not a URL like http://127.0.0.1:8188" % _ts(raw))
    if u.username or u.password or "@" in u.netloc:
        raise _bad("no user or password inside the local server URL")
    return raw, u, host


def check_url(url, resolve=True):
    """The cleaned base URL (scheme://host:port[/path]) or ProviderError. Loopback and private-network hosts only."""
    raw, u, host = _split(url)
    if u.query or u.fragment or ".." in u.path or any(c.isspace() for c in raw):
        raise _bad("the local server URL is its root only, without ?, #, .. or spaces")
    if resolve:
        _addrs(host)
    else:
        try:
            ip = ipaddress.ip_address(host.split("%")[0])
        except ValueError:
            ip = None
        if ip is not None:
            if not _ip_ok(ip):
                raise _refuse(host)
        elif not (host == "localhost" or host.endswith(_PRIVATE_SUFFIXES)):
            raise _refuse(host)
    return urllib.parse.urlunsplit((u.scheme, u.netloc.lower(), u.path.rstrip("/"), "", ""))


def env_problems():
    """[{"server", "url", "error"}] for set LP_COMFYUI_URL / LP_A1111_URL values that are refused (public, bad shape...)."""
    out = []
    for sid, raw in _bases().items():
        if os.environ.get(ENV[sid]):
            try:
                check_url(raw)
            except ProviderError as e:
                out.append({"server": sid, "env": ENV[sid], "url": _ts(raw), "error": str(e)})
    return out


# ------------------------------------------------------------------ HTTP (stdlib; tests pass their own http=)
def _connect(addrs, port, timeout):
    last = None
    for a in addrs:
        try:
            return util.connect_tcp(a, port, timeout)         # Windows: a closed loopback port refused at once
        except OSError as e:
            last = e
    raise last or OSError("no address to connect to")


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to the addresses check_url approved, never to a second lookup of the name (no DNS rebinding)."""

    def __init__(self, host, port=None, timeout=30, addrs=()):
        super().__init__(host, port, timeout=timeout)
        self._addrs = list(addrs)

    def connect(self):
        self.sock = _connect(self._addrs, self.port, self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port=None, timeout=30, addrs=()):
        super().__init__(host, port, timeout=timeout)
        self._addrs = list(addrs)

    def connect(self):
        sock = _connect(self._addrs, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _http(method, url, headers=None, body=None, timeout=30, limit=MAX_BYTES):
    """(status, bytes). Network trouble or a refused host -> (0, b"<reason>"). No proxies, no redirects followed."""
    conn = None
    try:
        _raw, u, host = _split(url)
        addrs = _addrs(host)
        cls = _PinnedHTTPS if u.scheme == "https" else _PinnedHTTP
        conn = cls(host, u.port, timeout=timeout, addrs=addrs)
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        conn.request(method, path, body=body, headers=dict(headers or {}))
        r = conn.getresponse()
        out = r.read(limit + 1)
        if len(out) > limit:
            return 0, b"the answer is larger than %d MB" % (limit // (1024 * 1024))
        return r.status, out
    except ProviderError as e:
        return 0, str(e).encode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError) as e:
        return 0, (str(e) or e.__class__.__name__).encode("utf-8", "replace")
    finally:
        if conn is not None:
            conn.close()


http_client_errors = http.client.HTTPException     # _call's parameter named http hides the module


def _call(http, method, url, body=None, timeout=30):
    """Call the (contract-shaped) transport with a JSON body. Always (status, bytes); network trouble is status 0."""
    data = json.dumps(body).encode() if body is not None else None
    hdr = {"Accept": "*/*", "User-Agent": "lpc-localgen"}
    if data is not None:
        hdr["Content-Type"] = "application/json"
    try:
        r = http(method, url, hdr, data, timeout)
    except (OSError, http_client_errors, ValueError) as e:
        return 0, (str(e) or e.__class__.__name__).encode("utf-8", "replace")
    if isinstance(r, tuple) and len(r) == 3:
        st, raw = r[0], r[2]
    else:
        st, raw = r
    try:
        st = int(st or 0)
    except (TypeError, ValueError):
        st = 0
    return st, (raw if isinstance(raw, (bytes, bytearray)) else (raw or "").encode("utf-8", "replace"))



def _json(http, method, url, body=None, timeout=30):
    st, raw = _call(http, method, url, body, timeout)
    if st != 200:
        return st, None
    try:
        return st, json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return st, None


def _short(raw, n=300):
    t = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    t = term_safe(t).strip()
    return t[:n] + ("..." if len(t) > n else "")


# ------------------------------------------------------------------ detect
def _comfy_ckpts(info):
    """Checkpoint names from /object_info/CheckpointLoaderSimple (old [[names], {}] and new ["COMBO", {"options": [...]}])."""
    try:
        spec = info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"]
    except (KeyError, TypeError):
        return []
    if isinstance(spec, list) and spec:
        if isinstance(spec[0], list):
            return [str(x) for x in spec[0]]
        if len(spec) > 1 and isinstance(spec[1], dict) and isinstance(spec[1].get("options"), list):
            return [str(x) for x in spec[1]["options"]]
    return []


def _probe_comfy(http, base, timeout):
    st, info = _json(http, "GET", base + "/object_info/CheckpointLoaderSimple", timeout=timeout)
    if st == 200 and isinstance(info, dict) and "CheckpointLoaderSimple" in info:
        return _comfy_ckpts(info), {}
    if st == 0:     # no connection at all: nothing listens there. A second try only doubles the wait (Windows reports a
        return None  # refused loopback port only after its SYN retries, so each try runs into the whole timeout)
    st, stats = _json(http, "GET", base + "/system_stats", timeout=timeout)
    if st == 200 and isinstance(stats, dict) and "system" in stats:
        return [], {}                                   # ComfyUI answers but has no checkpoint loader info
    return None


_HASH = re.compile(r"\s*\[[0-9a-fA-F]{6,}\]\s*$")


def _probe_a1111(http, base, timeout):
    """A1111 lists titles like 'v1-5-pruned-emaonly.safetensors [6ce0161689]'. The names shown are the title without the
    [hash] (no space or brackets on a command line); aliases keep title and model_name, and the title is what is sent."""
    st, ms = _json(http, "GET", base + "/sdapi/v1/sd-models", timeout=timeout)
    if not (st == 200 and isinstance(ms, list)):
        return None
    names, aliases = [], {}
    for m in ms:
        if not isinstance(m, dict):
            continue
        title = str(m.get("title") or m.get("model_name") or "")
        if not title:
            continue
        shown = _HASH.sub("", title) or title
        if shown in aliases:
            continue
        names.append(shown)
        aliases[shown] = {"send": title, "also": [title, str(m.get("model_name") or ""), str(m.get("filename") or "")]}
    return names, aliases


_PROBES = {"comfyui": _probe_comfy, "a1111": _probe_a1111}


def _public(server):
    return {k: v for k, v in server.items() if not k.startswith("_")}


def detect(http=None, timeout=0.5):
    """The local servers that answer now: [{"id", "url", "models"}]. Parallel probes; bounded by timeout; [] when none."""
    http = http or _http
    found, threads = {}, []

    def run(sid, raw):
        try:
            base = check_url(raw)                        # a public URL in the env is never probed (env_problems() says why)
            got = _PROBES[sid](http, base, timeout)
        except Exception:                                # noqa: BLE001 - a broken server is a server that does not answer
            got = None
        if got is not None:
            found[sid] = {"id": sid, "url": base, "models": got[0], "_aliases": got[1]}

    for sid, raw in _bases().items():
        t = threading.Thread(target=run, args=(sid, raw), daemon=True)
        t.start()
        threads.append(t)
    deadline = time.monotonic() + timeout * 2 + 0.2      # each probe may do two short requests
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    return [dict(found[s]) for s in ("comfyui", "a1111") if s in found]


# ------------------------------------------------------------------ models
_MODELS = None


def _kind_of(name):
    n = name.lower()
    return "video" if any(w in n for w in ("svd", "video", "wan2", "wan_", "ltx", "hunyuan_video", "mochi", "animatediff")) else "image"


def models(refresh=False, http=None, timeout=0.5):
    """The live list: one entry per checkpoint on the servers that answer now (cached; refresh=True probes again)."""
    global _MODELS
    if _MODELS is None or refresh or http is not None:
        out = []
        for s in detect(http=http, timeout=timeout):
            for m in s["models"]:
                out.append({"id": "%s%s/%s" % (PREFIX, s["id"], m), "kind": _kind_of(m), "provider": PROVIDER["id"],
                            "server": s["id"], "url": s["url"], "model": m, "label": "%s (%s)" % (m, LABELS[s["id"]]),
                            "charged_usd": 0.0, "keys": []})
        if http is not None:
            return out
        _MODELS = out
    return _MODELS


# ------------------------------------------------------------------ sizes
_SIZES = {"512": 512, "768": 768, "1k": 1024, "1024": 1024, "2k": 2048, "4k": 4096}


def _round64(x):
    return max(64, int(round(x / 64.0)) * 64)


def dims(size=None, ratio=None, model=""):
    """(width, height). size: "WxH", "1K", "2K", "512"...; ratio "16:9". Default edge: 1024 for XL/Flux/SD3 models, else 512."""
    s = str(size or "").strip().lower()
    m = re.match(r"^(\d{2,5})\s*[x*]\s*(\d{2,5})$", s)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if not (64 <= w <= 8192 and 64 <= h <= 8192):
            raise _bad("size %s is out of range (64 to 8192 per side)" % _ts(size))
        return _round64(w), _round64(h)
    if s and s not in _SIZES:
        raise _bad("size is WxH (e.g. 1024x768) or 512 / 768 / 1K / 2K / 4K")
    n = model.lower()
    edge = _SIZES[s] if s else (1024 if any(k in n for k in ("xl", "flux", "sd3", "pony", "illustrious")) else 512)
    if not ratio:
        return edge, edge
    m = re.match(r"^(\d{1,3})\s*:\s*(\d{1,3})$", str(ratio).strip())
    if not m or not int(m.group(1)) or not int(m.group(2)):
        raise _bad("ratio is like 16:9, 1:1 or 9:16")
    a, b = int(m.group(1)), int(m.group(2))
    area = float(edge * edge)
    w = (area * a / b) ** 0.5
    return _round64(w), _round64(area / w)


# ------------------------------------------------------------------ ComfyUI
def comfy_workflow(prompt, ckpt, width, height, seed, steps=20, negative="", cfg=7.0):
    """The built-in minimal txt2img workflow (ComfyUI API format)."""
    return {
        "3": {"class_type": "KSampler", "inputs": {"seed": seed, "steps": steps, "cfg": cfg, "sampler_name": "euler",
                                                   "scheduler": "normal", "denoise": 1.0, "model": ["4", 0],
                                                   "positive": ["6", 0], "negative": ["7", 0], "latent_image": ["5", 0]}},
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["4", 1]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": negative or "", "clip": ["4", 1]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["4", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "lpc", "images": ["8", 0]}},
    }


def _fill(obj, values):
    if isinstance(obj, dict):
        return {k: _fill(v, values) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill(v, values) for v in obj]
    if isinstance(obj, str):
        whole = re.fullmatch(r"\{\{(\w+)\}\}", obj)
        if whole and whole.group(1) in values:
            return values[whole.group(1)]                # keep numbers numbers
        return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values.get(m.group(1), m.group(0))), obj)
    return obj


def _load_workflow(workflow):
    if isinstance(workflow, dict):
        wf = workflow
    else:
        path = os.path.expanduser(str(workflow))
        try:
            with open(path, encoding="utf-8") as f:
                wf = json.load(f)
        except (OSError, ValueError) as e:
            raise _bad("can't read the workflow %s: %s" % (_ts(path), _short(str(e))))
    if isinstance(wf, dict) and isinstance(wf.get("prompt"), dict):
        wf = wf["prompt"]
    if not isinstance(wf, dict) or not wf or not all(isinstance(v, dict) and "class_type" in v for v in wf.values()):
        raise _bad("the workflow must be ComfyUI's API format (Save (API) in ComfyUI), not the UI graph")
    return wf


def _comfy_outputs(entry):
    """[(filename, subfolder, type)] from a /history entry; videos and gifs first, then images. Odd shapes are skipped."""
    files = []
    outputs = entry.get("outputs")
    if not isinstance(outputs, dict):
        return []
    for node in outputs.values():
        if not isinstance(node, dict):
            continue
        for key in ("videos", "gifs", "images", "video"):
            items = node.get(key)
            if not isinstance(items, list):
                continue
            for it in items:
                if isinstance(it, dict) and it.get("filename") and it.get("type", "output") != "temp":
                    files.append((key, str(it["filename"]), str(it.get("subfolder") or ""), str(it.get("type") or "output")))
    order = {"videos": 0, "video": 0, "gifs": 1, "images": 2}
    files.sort(key=lambda f: order[f[0]])
    return [f[1:] for f in files]


def _comfy_run(http, base, wf, timeout, poll, on_progress, sleep=time.sleep):
    st, raw = _call(http, "POST", base + "/prompt", {"prompt": wf, "client_id": uuid.uuid4().hex}, 30)
    if st != 200:
        msg = _short(raw)
        try:
            d = json.loads(raw.decode("utf-8"))
            err = d.get("error") or {}
            msg = (err.get("message") if isinstance(err, dict) else str(err)) or msg
            for ne in (d.get("node_errors") or {}).values():
                for e in (ne.get("errors") or [])[:2]:
                    msg += "; %s" % (e.get("details") or e.get("message"))
        except (ValueError, AttributeError, UnicodeDecodeError, TypeError):
            pass
        if not st:
            raise ProviderError("provider", "ComfyUI at %s did not answer the job: %s" % (base, _short(msg)))
        raise ProviderError("bad_input" if 400 <= st < 500 else "provider",
                            "ComfyUI at %s refused the job (%s): %s" % (base, st, _short(msg)), status=st, exit=1)
    try:
        pid = str(json.loads(raw.decode("utf-8"))["prompt_id"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise ProviderError("provider", "ComfyUI at %s answered without a prompt_id" % base)
    start, slept, dead = time.monotonic(), 0.0, 0
    while True:
        st, hist = _json(http, "GET", base + "/history/" + urllib.parse.quote(pid, safe=""), timeout=30)
        if st == 0 or st >= 500:
            dead += 1
            if dead >= MAX_DEAD_POLLS:
                raise ProviderError("provider", "ComfyUI at %s stopped answering while it ran the job %s (%d checks in a "
                                    "row failed): it may have crashed or been closed" % (base, _ts(pid), dead), job=pid)
        else:
            dead = 0
        entry = hist.get(pid) if isinstance(hist, dict) else None
        if isinstance(entry, dict):
            status = entry.get("status")
            if not isinstance(status, dict):
                status = {}
            if status.get("status_str") == "error":
                why = ""
                msgs = status.get("messages")
                for m in msgs if isinstance(msgs, list) else []:
                    if isinstance(m, list) and len(m) > 1 and m[0] == "execution_error" and isinstance(m[1], dict):
                        why = ": " + str(m[1].get("exception_message") or "")
                raise ProviderError("provider", "ComfyUI could not finish the job%s" % _short(why), job=pid)
            outs = _comfy_outputs(entry)
            if outs and status.get("completed", True):
                name, sub, typ = outs[0]
                q = urllib.parse.urlencode({"filename": name, "subfolder": sub, "type": typ})
                st, data = _call(http, "GET", base + "/view?" + q, None, 300)
                if st != 200 or not data:
                    raise ProviderError("provider", "ComfyUI made %s but /view did not return it (%s)"
                                        % (_ts(name), st or _short(data)), job=pid)
                return data, name, pid
            if status.get("completed"):
                raise ProviderError("bad_input", "ComfyUI finished but the workflow saved no output (add a Save Image / "
                                    "Save Video node)", job=pid)
        if max(time.monotonic() - start, slept) >= timeout:
            raise ProviderError("timeout", "ComfyUI did not finish within %g s (the job %s keeps running there)"
                                % (timeout, _ts(pid)), job=pid)
        if on_progress:
            on_progress({"state": "running", "server": "comfyui", "job": pid})
        sleep(poll)
        slept += poll


# ------------------------------------------------------------------ A1111 / Forge
def _a1111_run(http, base, prompt, ckpt, width, height, seed, steps, negative, timeout):
    body = {"prompt": prompt, "negative_prompt": negative or "", "steps": steps, "width": width, "height": height,
            "seed": seed, "cfg_scale": 7, "batch_size": 1, "n_iter": 1, "send_images": True, "save_images": False}
    if ckpt:
        body["override_settings"] = {"sd_model_checkpoint": ckpt}
        body["override_settings_restore_afterwards"] = True
    st, raw = _call(http, "POST", base + "/sdapi/v1/txt2img", body, timeout)
    if st != 200:
        hint = " (start it with --api)" if st == 404 else ""
        code = "provider" if not st or st >= 500 or st == 404 else "bad_input"
        raise ProviderError(code, "Automatic1111 at %s did not make the picture (%s)%s: %s"
                            % (base, st or "no answer", hint, _short(raw)), status=st or None, exit=1)
    try:
        img = json.loads(raw.decode("utf-8"))["images"][0]
        if "," in img[:64]:
            img = img.split(",", 1)[1]                  # data:image/png;base64,...
        return base64.b64decode(img, validate=False)
    except (ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError, AttributeError):
        raise ProviderError("provider", "Automatic1111 at %s answered without a picture" % base)


# ------------------------------------------------------------------ generate
def _sniff(b, name=""):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp", "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    if b[4:8] == b"ftyp":
        return "mp4", "video/mp4"
    if b[:4] == b"\x1a\x45\xdf\xa3":
        return "webm", "video/webm"
    ext = re.sub(r"[^a-z0-9]", "", os.path.splitext(name)[1].lower())[:8]
    return (ext or "bin"), "application/octet-stream"


def _keys_for(name, extra=()):
    out = set()
    for n in [name] + [x for x in extra if x]:
        n = n.strip()
        if not n:
            continue
        for v in (n, _HASH.sub("", n)):
            base = v.replace("\\", "/").rsplit("/", 1)[-1]
            for w in (v, base):
                out.add(w.lower())
                out.add(os.path.splitext(w)[0].lower())
    out.discard("")
    return out


def _match(server, ck):
    """The checkpoint name to send for what the person typed, or None. Exact first, then file name / stem / model_name."""
    if ck in server["models"]:
        return server.get("_aliases", {}).get(ck, {}).get("send", ck)
    want = ck.strip().lower()
    for d in server["models"]:
        al = server.get("_aliases", {}).get(d, {})
        if want in _keys_for(d, al.get("also", ())):
            return al.get("send", d)
    return None


def _shown(server, real):
    """The display name (no [hash]) for the checkpoint that is sent."""
    for d, al in server.get("_aliases", {}).items():
        if al.get("send") == real:
            return d
    return real


def _resolve(model, found):
    """(server dict, checkpoint to send or None)."""
    m = str(model or "").strip()
    if m.startswith(PREFIX):
        m = m[len(PREFIX):]
    if m in ("local", "localgen"):
        m = ""
    if not found:
        raise _no_server("no local image server answers: start ComfyUI (%s) or Automatic1111 / Forge with --api (%s), "
                         "or set %s / %s" % (DEFAULT_COMFYUI, DEFAULT_A1111, ENV["comfyui"], ENV["a1111"]))
    by = {s["id"]: s for s in found}

    def first(s):
        if not s["models"]:
            return None
        return s.get("_aliases", {}).get(s["models"][0], {}).get("send", s["models"][0])

    if not m:
        return found[0], first(found[0])
    sid, _, ck = m.partition("/")
    if sid in ENV:
        if sid not in by:
            raise _no_server("%s does not answer at %s (start it, or set %s)" % (LABELS[sid], _ts(_bases()[sid]), ENV[sid]))
        s = by[sid]
        if not ck:
            return s, first(s)
        if not s["models"]:
            return s, ck
        hit = _match(s, ck)
        if hit is None:
            raise _bad("%s has no checkpoint %r (it has: %s)" % (LABELS[sid], _ts(ck), _ts(", ".join(s["models"][:8]))))
        return s, hit
    for s in found:                                       # a bare checkpoint name
        hit = _match(s, m)
        if hit is not None:
            return s, hit
    have = ["%s%s/%s" % (PREFIX, s["id"], x) for s in found for x in s["models"]][:8]
    raise _bad("no local server has the model %r (local models: %s)" % (_ts(model), _ts(", ".join(have)) or "none"))


def _check_folder(folder):
    if not os.path.isdir(folder):
        raise _bad("the folder %s does not exist: create it first or pick another -o" % _ts(folder))
    if not os.access(folder, os.W_OK):
        raise _bad("the folder %s can't be written to" % _ts(folder))


def _out_path(out, out_dir, kind, ext, overwrite):
    if out:
        p = os.path.abspath(os.path.expanduser(out))
        if os.path.isdir(p):
            raise _bad("%s is a folder: give a file name (or use out_dir)" % _ts(p))
        p = p if os.path.splitext(p)[1] else "%s.%s" % (p, ext)
        if os.path.exists(p) and not overwrite:
            raise _bad("%s already exists: pick another name, or pass --force (overwrite=True) to replace it" % _ts(p))
        return p
    folder = os.path.abspath(os.path.expanduser(out_dir)) if out_dir else os.getcwd()
    t = time.time()
    stem = "%s-%s-%03d" % (kind, time.strftime("%Y%m%d-%H%M%S", time.localtime(t)), int((t % 1) * 1000))
    p, n = os.path.join(folder, "%s.%s" % (stem, ext)), 2
    while os.path.exists(p) or os.path.exists(p + ".part"):
        p, n = os.path.join(folder, "%s-%d.%s" % (stem, n, ext)), n + 1
    return p


def _save(path, data):
    tmp = path + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise ProviderError("provider", "could not save %s: %s" % (_ts(path), _short(e.strerror or str(e))))


def make(prompt, model=None, kind="image", size=None, ratio=None, seconds=None, out=None, negative=None, seed=None,
         steps=None, workflow=None, http=None, timeout=600, poll=0.5, on_progress=None, detect_timeout=0.5,
         out_dir=None, overwrite=False, sleep=time.sleep):
    """Make one picture (or a video with a ComfyUI workflow) on a local server and save it. See the module docstring."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise _bad("a prompt is needed: what the picture shows")
    if kind not in ("image", "video"):
        raise _bad("kind is image or video")
    if kind == "video" and not workflow:
        raise _bad("local video needs your own ComfyUI video workflow: pass workflow= (API-format .json); "
                   "the built-in workflow makes pictures only")
    try:
        seed = int(seed) if seed is not None else random.randint(1, 2 ** 31 - 1)
        steps = 20 if steps is None else int(steps)
    except (TypeError, ValueError):
        raise _bad("seed and steps are whole numbers")
    if not 1 <= steps <= 150:
        raise _bad("steps is 1 to 150")
    dims(size, ratio, "")                                # a bad size or ratio is bad usage, said before any probe
    if out:                                                # say so before the job, not after it
        p = os.path.abspath(os.path.expanduser(out))
        _check_folder(os.path.dirname(p))
        if os.path.splitext(p)[1] and os.path.exists(p) and not overwrite and not os.path.isdir(p):
            raise _bad("%s already exists: pick another name, or pass --force (overwrite=True) to replace it" % _ts(p))
    elif out_dir:
        _check_folder(os.path.abspath(os.path.expanduser(out_dir)))
    else:
        _check_folder(os.getcwd())
    wf_loaded = _load_workflow(workflow) if workflow else None
    for sid, raw in _bases().items():                    # say plainly when an env URL points at a public host
        if os.environ.get(ENV[sid]):
            check_url(raw)
    http = http or _http
    found = detect(http=http, timeout=detect_timeout)
    server, ckpt = _resolve(model, found)
    if workflow and server["id"] != "comfyui":
        raise _bad("workflows run on ComfyUI only; %s does not take them" % LABELS[server["id"]])
    width, height = dims(size, ratio, ckpt or "")
    base = server["url"]
    if on_progress:
        on_progress({"state": "started", "server": server["id"], "model": ckpt})
    name, job = "", None
    if server["id"] == "comfyui":
        if wf_loaded is not None:
            wf = _fill(wf_loaded, {"prompt": prompt, "negative": negative or "", "seed": seed, "width": width,
                                   "height": height, "seconds": int(seconds or 0), "ckpt": ckpt or ""})
        else:
            if not ckpt:
                raise ProviderError("provider", "ComfyUI at %s has no checkpoint in models/checkpoints: add one "
                                    "(e.g. an SDXL .safetensors)" % base)
            wf = comfy_workflow(prompt, ckpt, width, height, seed, steps, negative or "")
        data, name, job = _comfy_run(http, base, wf, timeout, poll, on_progress, sleep=sleep)
    else:
        data = _a1111_run(http, base, prompt, ckpt, width, height, seed, steps, negative, timeout)
    if not data:
        raise ProviderError("provider", "the local server returned an empty file", job=job)
    ext, mime = _sniff(data, name)
    got_kind = "video" if mime.startswith("video/") else "image"
    path = _out_path(out, out_dir, got_kind if mime != "application/octet-stream" else kind, ext, overwrite)
    _save(path, data)
    shown = _shown(server, ckpt) if ckpt else None
    mid = "%s%s/%s" % (PREFIX, server["id"], shown) if shown else "%s%s" % (PREFIX, server["id"])
    if on_progress:
        on_progress({"state": "done", "server": server["id"], "file": path})
    return {"file": path, "bytes": len(data), "mime": mime, "ext": ext, "model": mid, "provider": PROVIDER["id"],
            "server": server["id"], "url": base, "kind": got_kind, "job": job,
            "width": width, "height": height, "seed": seed, "charged_usd": 0.0, "credits": 0}


def generate(model, prompt, opts=None, key=None, http=None, sleep=time.sleep, timeout=600):
    """The shared lp/mediaprov contract: generate(model, prompt, opts, key) -> {"files": [...], "job": ...}. key is unused."""
    o = dict(opts or {})
    if not isinstance(model, (str, type(None))):
        raise _bad("model is a string like local:comfyui/<checkpoint>")
    out_dir = o.get("out_dir")
    if not o.get("out") and not out_dir:
        out_dir = tempfile.mkdtemp(prefix="lpc-local-")
    elif out_dir:
        try:
            os.makedirs(os.path.abspath(os.path.expanduser(out_dir)), exist_ok=True)
        except OSError as e:
            raise _bad("can't create the folder %s: %s" % (_ts(out_dir), _short(e.strerror or str(e))))
    r = make(prompt, model=model, kind=o.get("kind") or "image", size=o.get("size"), ratio=o.get("ratio") or o.get("aspect_ratio"),
             seconds=o.get("seconds") or o.get("duration"), out=o.get("out"), out_dir=out_dir,
             negative=o.get("negative") or o.get("negative_prompt"), seed=o.get("seed"), steps=o.get("steps"),
             workflow=o.get("workflow"), http=http, timeout=timeout, poll=o.get("poll", 0.5),
             on_progress=o.get("on_progress"), detect_timeout=o.get("detect_timeout", 0.5),
             overwrite=bool(o.get("overwrite")), sleep=sleep)
    files = [{"kind": r["kind"], "mime": r["mime"], "path": r["file"], "bytes": r["bytes"]}]
    return {"files": files, "job": r["job"], "provider": PROVIDER["id"], "model": r["model"], "server": r["server"],
            "url": r["url"], "width": r["width"], "height": r["height"], "seed": r["seed"], "charged_usd": 0.0}


# ------------------------------------------------------------------ python -m lp.mediaprov.localgen
class _UsageError(Exception):
    pass


def main(argv=None):
    import argparse

    class Parser(argparse.ArgumentParser):
        def error(self, message):
            raise _UsageError("%s: %s" % (self.prog, message))

    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv
    p = Parser(prog="python -m lp.mediaprov.localgen", description="Local no-key image generation (ComfyUI / A1111).")
    sub = p.add_subparsers(dest="cmd")
    d = sub.add_parser("detect", help="which local servers answer, with their checkpoints")
    d.add_argument("--json", action="store_true")
    d.add_argument("--timeout", type=float, default=0.5)
    g = sub.add_parser("gen", help="make one picture")
    g.add_argument("prompt")
    g.add_argument("-m", "--model")
    g.add_argument("-o", "--out")
    g.add_argument("--size")
    g.add_argument("--ratio")
    g.add_argument("--negative")
    g.add_argument("--seed", type=int)
    g.add_argument("--steps", type=int)
    g.add_argument("--workflow")
    g.add_argument("--video", action="store_true")
    g.add_argument("--force", action="store_true", help="replace an existing -o file")
    g.add_argument("--timeout", type=float, default=600)
    g.add_argument("--json", action="store_true")

    def fail(msg, code, exitc):
        if want_json:
            print(json.dumps({"ok": False, "error": msg, "code": code, "exit": exitc}))
        else:
            print("error: %s" % term_safe(msg), file=sys.stderr)
        return exitc

    try:
        a = p.parse_args(argv)
    except _UsageError as e:
        if not want_json:
            p.print_usage(sys.stderr)
        return fail(str(e), "bad_input", 2)
    except SystemExit as e:                              # --help
        return 2 if e.code else 0
    if not a.cmd:
        if want_json:
            return fail("a command is needed: detect or gen", "bad_input", 2)
        p.print_help()
        return 2
    try:
        if a.cmd == "detect":
            found = [_public(s) for s in detect(timeout=a.timeout)]
            refused = env_problems()
            if a.json:
                out = {"ok": bool(found), "servers": found, "refused": refused}
                if not found:
                    out.update(error="no local image server answers", code="provider", exit=NO_SERVER_EXIT)
                print(json.dumps(out))
            else:
                for r in refused:
                    print("refused %s=%s: %s" % (r["env"], term_safe(r["url"]), term_safe(r["error"])), file=sys.stderr)
                if not found:
                    print("no local image server answers (ComfyUI %s, Automatic1111 %s)"
                          % tuple(term_safe(x) for x in _bases().values()))
                for s in found:
                    print(term_safe("%s  %s  %d checkpoints%s" % (LABELS[s["id"]], s["url"], len(s["models"]),
                                                                (": " + ", ".join(s["models"][:5])) if s["models"] else "")))
            return 0 if found else NO_SERVER_EXIT
        r = make(a.prompt, model=a.model, kind="video" if a.video else "image", size=a.size, ratio=a.ratio, out=a.out,
                 negative=a.negative, seed=a.seed, steps=a.steps, workflow=a.workflow, timeout=a.timeout,
                 overwrite=a.force)
        print(json.dumps(dict(r, ok=True)) if a.json else term_safe("saved %s (%s, %d bytes, free: made on %s)" % (
            r["file"], r["model"], r["bytes"], LABELS[r["server"]])))
        return 0
    except ProviderError as e:
        return fail(str(e), e.code, e.exit)
    except KeyboardInterrupt:
        return fail("stopped", "provider", 130)
    except Exception as e:                               # noqa: BLE001 - agents get JSON / a plain line, never a traceback
        return fail("unexpected problem: %s: %s" % (e.__class__.__name__, _short(str(e))), "provider", 1)


if __name__ == "__main__":
    sys.exit(main())
