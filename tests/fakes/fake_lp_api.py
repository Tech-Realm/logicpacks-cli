"""A fake LogicPacks API for lpc / lp tests: one threaded stdlib HTTP server on 127.0.0.1, nothing real is called or spent.

    from tests.fakes.fake_lp_api import start_fake_api

    with start_fake_api("ok") as api:              # modes: ok | down | slow | err5xx | signed_out | rate_limited | expired
                                                   #        | no_credits | partial   (FAILURE_MODES says what each does)
        url, env = api                             # or api.url / api.env
        subprocess.run([sys.executable, "-m", "lp", "login", "--no-browser"], env=api.child_env(home=tmp))
        api.approve()                              # what clicking Allow on logicpacks.io/access/device does
        api.requests                               # every request (secrets masked), api.find("POST", "/v1/gpu/launch")
        api.set_mode("down")                       # connection refused from now on (the server is closed), "ok" brings it back
        api.set_mode("rate_limited", retry_after=7)  # 429 + Retry-After: 7 everywhere but health; rate_limit=(n, s) counts calls
        api.set_mode("slow", slow_s=8)             # the 8 s answer (lpc's own timeouts are shorter)

Paths copy what lp's real clients call (one base URL serves all of them; env() points every override at it):
  registry / access  LP_ACCESS_API, LP_REGISTRY, LPC_API_BASE
    GET  /v1/health                                      lp.lpc.api probe
    POST /v1/web/access/device/start | poll              lp/lplogin.py device flow (approve()/deny() or POST /__fake/approve)
    POST /v1/web/access/keys/revoke-self                 lp logout
    GET  /v1/lpc/account                                 lpd's answer (deployd/mlpc.py, M12): handle, plan, ai_base, credits (null when
                                                         the gateway is down), keys [] (lpd has none), share{}, ai_known; 404 with
                                                         lpc_account=False (the API before M12). account_vault_keys=True also lists
                                                         the vault keys (the registry-grant path lpc's account.py can sync)
    GET  /v1/lpc/probe                                   lpd's probe: never fails, 200 without a key (only "the API is up")
    GET  /v1/lpc/vault/keys                              account vault keys: names, placeholders, hints; never values
    POST /v1/lpc/vault/resolve, POST /v1/tickets         placeholder -> short ticket for an allowed host (never the value)
    POST /v1/relay                                       keyd-style relay: the fake swaps the placeholder for the secret upstream
    GET  /v1/account/me | /v1/account/usage              credits + usage (also under /ai/v1/account/...)
    POST|GET /v1/share/tunnels, GET|DELETE .../<id>, POST .../<id>/beat   lpd's mtunnel.py: st_<16 hex> ids, 201 on a mint,
                                                         <name>-lpc.example.test, quotas 3 live / 20 a day (429), 410 after the
                                                         end, idempotent delete, kill switch (share_on=False -> 503 share_off)
    *    /v1/gen/<path>                                  lpd's pass-through to the gateway (mlpc.py GEN list only, else 404): the key
                                                         goes on unchanged, only lpd's PASS_DOWN headers come back; 503 gateway_down
    GET|POST /v1/ledgers, GET|DELETE /v1/ledgers/<o>/<s>, GET|PUT /v1/ledgers/<o>/<s>/files   spaces/notes sync (lp/ledger.py)
    POST /v1/users, GET /v1/handles/check                 handle claim (registry/server.py): self-signed with the key being
                                                         registered; a handle held by another key -> 409 + device code;
                                                         owner check (signed as another handle, a key that signs as
                                                         another handle, another account's Bearer key -> 403 not_owner);
                                                         local / localhost / me reserved
    GET  /v1/registry-key, POST /v1/keys                  what `lp login --handle` calls after the claim (pin, key metadata)
    GET  /v1/ledgers/<o>/<s>/members, DELETE .../members/<h>   who a space is shared with (share_ledger() adds one)
  gateway           LP_AI_URL (= <url>/ai), LOGICPACKS_BASE_URL (= <url>/ai/v1)
    GET  /ai/v1/check, /ai/v1/models
    POST /ai/v1/images/generations                       a tiny PNG (b64_json, or url with response_format=url)
    POST /ai/v1/videos, GET /ai/v1/videos[/<id>[/content]]   job -> in_progress -> completed, content = tiny MP4 bytes
  deploy / GPU      LPD_API
    GET  /v1/me, /v1/credits
    GET  /v1/gpu/prices | config | credits, POST /v1/gpu/launch, GET /v1/gpu/launch[/<id>], POST /v1/gpu/launch/<id>/stop

Signed calls (X-LP-User / X-LP-Time / X-LP-Sig, lp/client.py Registry.request(auth=True), used by lp ledger and lpc spaces) are
verified like registry/server.py does: ed25519 over lp's signing payload, the time within 5 minutes, the handle known. Register
a key first: api.add_identity(handle, public) or api.new_identity() + FakeLpApi.sign_headers(...). verify_sigs=False accepts any.

Error bodies come in the two shapes the real services use, so clients must read both:
  {"error": {"message": "...", "code": "..."}}   the gateway (/ai/v1/*, and gateway answers through /v1/gen), lpc vault, auth
                                                refusals outside lpd's routes, modes, secret_in_query
  {"error": "plain text", "kind": "..."}        lpd (lpdeploy.py send_json(e.code, {"error": msg, **extra})): /v1/lpc/*, /v1/share/*,
                                                /v1/gen refusals of its own (401 invalid_token / token_required, 404, 429 with
                                                retry_after in the body, 503 gateway_down / share_off); registry style also for GPU
                                                launch 400/402/409, ledgers, device poll 403/404/410, a refused signature, unknown routes
Gateway down (api.set_gateway(False), or POST /__fake/gateway {"up": false}): /ai/v1/* answers 503, /v1/gen/* 503 gateway_down,
/v1/lpc/account gives null AI/Studio credits with ai_known false, the probe null AI fields: what lpd does when its gateway is away.
A client that reads error.code must check that error is a dict first.

Failure modes for lpc's error paths (set_mode(...), POST /__fake/mode {"mode": ..., "retry_after": N, "slow_s": S}):
  rate_limited  429 + Retry-After (api.retry_after, default 30) and retry_after in the body, on every route but /v1/health, /health,
                /status/api.json and /v1/lpc/probe. lpd/registry shape {"error": "...", "kind": "rate_limited", "retry_after": N},
                gateway shape {"error": {"message", "code": "rate_limited", "retry_after"}}. rate_limit=(n, window_s) does the same
                after n counted calls in window_s, in any mode. api.limited counts the 429s sent.
  expired       401 token_expired where a sign-in is needed: lpd {"error": "That LogicPacks key has expired.", "kind": "token_expired"},
                gateway/registry {"error": {"message": "...sign in again: lpc login", "code": "token_expired"}}, signed calls
                {"error": "signature expired ...", "kind": "token_expired"}; the probe says refused 401. Public routes still answer.
  no_credits    every balance reads 0 (and payg 0); image/video answer 402 out_of_credits, a GPU launch 402. The real balances
                come back with the next mode.
  partial       health is fine, the paths in api.outage_paths (default {"/v1/lpc/account"}) answer 503
                {"error": "...", "kind": "unavailable", "retry_after": N} + Retry-After.
  slow          every call waits slow_s (8 s for the matrix) before it is answered.

How this relates to tests/lpc_standin.py (Standin): the stand-in runs the REAL gateway code (gateway/server.py) behind a device
flow, so metering, rate limits and the real model list are tested there (lpc login/whoami/chat e2e). This fake imports no
server code and covers the whole surface lpc talks to (vault, gen jobs, GPU pool, share tunnels, ledgers) with failure modes
(down/slow/err5xx/signed_out) for lpc's degrade paths. Keep shapes in step: when the real gateway or registry changes a shape,
update this fake (tests/test_fake_lp_api.py runs the real `lpc login/whoami/gen/spaces` against it). lpd's lpc routes are held to
M12's real answers by tests/test_fake_api_parity.py against tests/fakes/lpd_contract.json (captured from deployd on lpc/api with
tests/fakes/lpd_contract.py; re-capture after an lpd change). Not copied from lpd: its exact rate limits (gen 5/s, share mints 1 per
6 s; rate_limit=(n, window_s) or the rate_limited mode give lpd-shaped 429s instead) and the Cloudflare side of a mint (the run
token here is a fake string).

Every request is recorded (api.requests). A request with a raw secret in its query string (an issued key, lpk_/sk- shaped
values, or a key, token, secret or api_key parameter) is refused with 400 secret_in_query and listed in api.violations.
Secrets it hands out are fake (lpk_fake...), and records never hold them: Authorization shows as "Bearer <key #n>".
"""
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets as _secrets
import socket
import struct
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODES = ("ok", "down", "slow", "err5xx", "signed_out", "rate_limited", "expired", "no_credits", "partial")
# The failure modes lpc must survive, one line each (tests/lpc_e2e/test_api_failure_modes.py runs the real commands against them):
FAILURE_MODES = {
    "rate_limited": "429 + Retry-After on every call but /v1/health, /status and lpd's probe (the limiter, all routes)",
    "expired": "401 token_expired on every call that needs a sign-in (the key or signature is too old); public routes answer",
    "no_credits": "every balance is 0 (account, check, probe, /v1/credits): spending answers 402 (gateway out_of_credits, GPU)",
    "partial": "health 200, but the routes in outage_paths (default /v1/lpc/account) answer 503: a partial outage",
    "slow": "every call but /__fake waits slow_s first (set_mode('slow', slow_s=8) is the 8 s answer)",
}
# paths that keep answering in rate_limited mode (a limiter in front of lpd lets health checks through)
RATE_FREE = ("/v1/health", "/health", "/ai/v1/health", "/status/api.json", "/v1/lpc/probe")
RATE_MSG = "Too many requests. Wait %d s and try again."
EXPIRED_MSG = "This LogicPacks sign-in expired; sign in again: lpc login"
LPD_EXPIRED = "That LogicPacks key has expired."
OUTAGE_MSG = "This part of the LogicPacks API is not answering right now; try again in a minute."
SHARE_DOMAIN = "example.test"          # lpd mtunnel.py: <name>-lpc.<DOMAIN>
SHARE_SUFFIX = "-lpc"
SHARE_TTL = 24 * 3600                      # a tunnel lives TTL after its last beat
SHARE_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?!-)){1,38}[a-z0-9]$")
SHARE_RESERVED = {"www", "api", "app", "admin", "root", "deploy", "status", "logicpacks", "techrealm", "mail", "ftp", "ns1", "ns2",
                  "panel", "webmail", "smtp", "imap", "pop", "mx", "autodiscover", "autoconfig", "cpanel", "whm", "cloudflare", "login",
                  "auth", "billing", "support", "help", "docs", "static", "cdn", "test", "lpc"}
# lpd mlpc.py: what /v1/gen passes to the gateway (method, path regex) and which answer headers come back
GEN = (("GET", r"models"), ("GET", r"check"), ("GET", r"health"),
       ("POST", r"chat/completions"), ("POST", r"images/generations"), ("POST", r"videos"),
       ("GET", r"videos/[A-Za-z0-9_-]{1,80}"), ("GET", r"videos/[A-Za-z0-9_-]{1,80}/content"))
GEN_PASS_DOWN = ("Content-Type", "Content-Length", "Cache-Control", "Retry-After", "Content-Disposition", "X-LP-Charged-USD",
                 "X-LP-Payg-Left-USD", "X-LP-Left-Pct", "X-Request-Id")
GW_DOWN = "The AI gateway isn't answering right now. Your own keys keep working; try credits again in a minute."
LPD_BAD_KEY = "That LogicPacks key is not valid."
LPD_NO_KEY = ("no key or token sent: send it as Authorization: Bearer <key> (or sign in with: logicpacks deploy login logicpacks)")
# lpd mkeys.LPC_ALLOW: what a LogicPacks key may ask on lpd's lpc routes; anything else there is 403 not_for_keys
LPC_ALLOW = (("GET", r"lpc/(account|probe)"), ("GET", r"share/tunnels"), ("POST", r"share/tunnels"), ("GET", r"share/tunnels/st_[a-f0-9]{16}"),
             ("POST", r"share/tunnels/st_[a-f0-9]{16}/beat"), ("DELETE", r"share/tunnels/st_[a-f0-9]{16}"))
NOT_HERE = ("A LogicPacks key can't do this. It can use GPUs (launch, status, stop), your workspaces (list, start, stop) and your "
            "own apps (deploy, sites, status, logs, env, rollback, domains, delete).")
SHARE_OFF = "Share links on our domain are switched off right now. lpc gives a temporary link instead."
HANDLE = re.compile(r"^[a-z][a-z0-9_]{2,29}$")       # registry/server.py HANDLE
RESERVED_HANDLES = {"admin", "administrator", "root", "logicpacks", "logicpack", "api", "www", "support", "help",
                    "system", "team", "spaces", "space", "login", "logout", "me", "test", "status"}   # a subset of the registry's
LOCAL_HANDLES = {"local", "localhost", "me"}          # registry/server.py LOCAL_HANDLES: lpc's markers, nobody's handle
RESERVED_HANDLES |= LOCAL_HANDLES
IMAGE_PRICES = {"1K": 0.04, "2K": 0.08}         # USD per picture, by resolution
VIDEO_PRICES = {"720p": 0.05, "1080p": 0.1}     # USD per second, by resolution
SECRET_PARAM = re.compile(r"^(key|api_?key|apikey|token|access_?token|secret|password|passwd|auth|authorization|bearer|"
                          r"logicpacks_api_key|lpd_token)$", re.I)
SECRET_VALUE = re.compile(r"(lpk_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{8,}|lp_secret_[A-Za-z0-9]{6,}|ghp_[A-Za-z0-9]{10,}|eyJ[A-Za-z0-9_-]{20,})")
# env vars that would point lp/lpc somewhere else or carry a real credential: child_env() drops them
UNSET = ("LOGICPACKS_API_KEY", "LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN", "LP_MACHINE", "LP_MACHINE_AI", "LPC_API_OFF",
         "LPC_SHARE_NO_API", "M70_LOGICPACKS_API_KEY", "OPENAI_API_KEY", "VAST_API_KEY", "LP_HANDLE")
# lp.deps keeps `cryptography` for lp.pyz-style installs in ~/.logicpacks/lib/py3X: a child with a temp HOME would pip-install it
# again (a network download per test). child_env() points children at this machine's folder (read only) unless LP_DEPS_DIR is set.
DEPS_DIR = os.environ.get("LP_DEPS_DIR") or os.path.join(os.path.expanduser("~"), ".logicpacks", "lib")


def _png_1x1():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\x2e\xcc\x71")) + chunk(b"IEND", b""))


TINY_PNG = _png_1x1()
# ftyp + empty mdat: what an MP4 starts with; enough for "is this an mp4" checks and for saving to disk
TINY_MP4 = (struct.pack(">I", 24) + b"ftypisom" + struct.pack(">I", 512) + b"isomiso2"
            + struct.pack(">I", 16) + b"mdat" + b"lpc-fake")


def _hex(n=6):
    return _secrets.token_hex(n)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


CLOCK_SKEW = 300                 # registry/server.py: how far X-LP-Time may be from now


def _signing_payload(method, path, ts, body):
    """lp/client.py signing_payload(): what X-LP-Sig signs."""
    return ("%s\n%s\n%s\n%s" % (method.upper(), path, ts, hashlib.sha256(body or b"").hexdigest())).encode()


def _refused_port():
    """A local port nothing listens on (connect -> ECONNREFUSED), kept for a later set_mode("ok")."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # POSIX: rebind a port in TIME_WAIT after set_mode("down") -> "ok". On Windows SO_REUSEADDR would let this bind a port another
    # process holds, so it stays off there (a closed listener's port is free again at once on Windows anyway).
    allow_reuse_address = os.name != "nt"


class FakeLpApi:
    """The fake API. Construct, then start() (or use start_fake_api). State is in memory and per instance."""

    def __init__(self, mode="ok", slow_s=2.0, err_code=500, handle="lpqa_fake", plan="access", ai_usd=5.0, studio_usd=2.0,
                 gpu_credits=30.0, compute_credits=30.0, video_polls=2, gpu_polls=2, interval=0, lpc_account=True, port=0,
                 verify_sigs=True, payg_usd=1.25, account_vault_keys=False, gateway_up=True, share_on=True, share_live_max=3,
                 share_day_max=20, lpd_tier="free", retry_after=30, outage_paths=("/v1/lpc/account",), rate_limit=None):
        if mode not in MODES:
            raise ValueError("mode must be one of %s" % ", ".join(MODES))
        self.mode, self.slow_s, self.err_code = mode, float(slow_s), int(err_code)
        self.handle, self.plan = handle, plan
        self.credits = {"ai_usd": float(ai_usd), "studio_usd": float(studio_usd), "gpu_credits": float(gpu_credits),
                        "compute_credits": float(compute_credits)}
        self.video_polls, self.gpu_polls, self.interval = int(video_polls), int(gpu_polls), interval
        self.lpc_account = lpc_account
        self.payg_usd = payg_usd                 # the gateway's payg.left_usd (lpd's probe reads it); None = no payg
        self.account_vault_keys = account_vault_keys
        self.gateway_up = gateway_up
        self.lpd_tier = lpd_tier                 # lpd's own plan word for the account, used when the gateway does not answer
        self.share_on, self.share_off_for = share_on, set()
        self.share_live_max, self.share_day_max = int(share_live_max), int(share_day_max)
        self.verify_sigs = verify_sigs
        self.retry_after = int(retry_after)       # seconds in Retry-After (and retry_after in the body) of a 429
        self.outage_paths = set(outage_paths)     # partial mode: these answer 503, the rest (and /v1/health) answer as usual
        self.rate_limit = rate_limit              # (n, window_s): the n+1st counted call inside window_s gets 429, in any mode
        self._hits = []                           # times of counted calls (rate_limit)
        self.limited = 0                          # how many 429s were sent
        self._saved_credits = None                # no_credits mode keeps the real balances here
        self._pubkeys = {}       # handle -> [public32]: who may sign X-LP-User requests (the registry's users table)
        self.requests, self.violations, self.relayed, self.usage = [], [], [], []
        self.lock = threading.RLock()
        self.port = port
        self._srv = None
        self._thread = None
        self._stop = threading.Event()
        self._keys = {}          # secret -> {"n", "handle", "id", "name", "revoked"}
        self._devices = {}       # device_code -> {...}
        self._vault = {}         # name -> {"secret", "placeholder", "provider", "hosts", "hint"}
        self._tickets = {}       # ticket -> {"name", "host", "exp"}
        self._videos, self._launches, self._tunnels, self._ledgers = {}, {}, {}, {}
        self._device_links = {}  # code -> {"handle", "pubkey"}: a claim of a handle another key holds (lp device approve CODE)
        self.registry_pub = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
        self.key_meta = []       # what POST /v1/keys received (masked metadata; never a value)
        self.add_vault_key("SHOP_API_KEY", "lp_secret_" + _hex(12), provider="custom", hosts=["api.shop.example"])
        self._credits_for(mode)

    # ------------------------------------------------------------------ life
    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.port

    @property
    def env(self):
        """Environment that points lp and lpc at this fake (lp/lplogin.py, lp/client.py, lp/credits.py, lp/deploy.py, lp/lpc/api.py)."""
        u = self.url
        return {"LP_ACCESS_API": u, "LP_REGISTRY": u, "LPC_API_BASE": u, "LPD_API": u, "LP_AI_URL": u + "/ai",
                "LOGICPACKS_BASE_URL": u + "/ai/v1", "M70_LOGICPACKS_BASE_URL": u + "/ai/v1", "LP_STATUS_URL": u + "/status/api.json",
                "LPD_CONNECT_URL": u + "/m/connect", "LP_NO_UPDATE_CHECK": "1", "LP_NO_NOTICES": "1", "LP_MASTER_BACKEND": "file"}

    def child_env(self, base=None, home=None, **extra):
        """os.environ (or base) + env, minus UNSET; home sets LP_HOME (and HOME, so nothing reads the real ~/.logicpacks)."""
        e = dict(os.environ if base is None else base)
        for k in UNSET:
            e.pop(k, None)
        e.update(self.env)
        if home:
            e.update(LP_HOME=os.path.join(home, ".logicpacks"), HOME=home, USERPROFILE=home)
            if os.path.isdir(DEPS_DIR):
                e.setdefault("LP_DEPS_DIR", DEPS_DIR)
        e.update({k: str(v) for k, v in extra.items()})
        return e

    def __iter__(self):           # url, env = api
        return iter((self.url, self.env))

    def start(self):
        if not self.port:
            self.port = _refused_port() if self.mode == "down" else 0
        if self.mode != "down":
            self._listen()
        return self

    def _listen(self):
        if self._srv is not None:
            return
        self._stop.clear()
        last = None
        for _ in range(50):
            try:
                self._srv = _Server(("127.0.0.1", self.port), _handler(self))
                break
            except OSError as e:       # a just-closed port can take a moment to free
                last = e
                time.sleep(0.05)
        if self._srv is None:
            raise last
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
                                        name="fake-lp-api")
        self._thread.start()

    def _close(self):
        srv, self._srv = self._srv, None
        self._stop.set()           # wakes slow handlers
        if srv is not None:
            srv.shutdown()
            srv.server_close()

    def stop(self):
        self._close()

    def set_mode(self, mode, slow_s=None, err_code=None, retry_after=None, outage_paths=None):
        if mode not in MODES:
            raise ValueError("mode must be one of %s" % ", ".join(MODES))
        if slow_s is not None:
            self.slow_s = float(slow_s)
        if err_code is not None:
            self.err_code = int(err_code)
        if retry_after is not None:
            self.retry_after = int(retry_after)
        if outage_paths is not None:
            self.outage_paths = set(outage_paths)
        self._credits_for(mode)
        self.mode = mode
        if mode == "down":
            self._close()
        else:
            self._listen()

    def _credits_for(self, mode):
        """no_credits zeroes every balance (and payg) and keeps the real ones aside; leaving it puts them back."""
        with self.lock:
            if mode == "no_credits" and self._saved_credits is None:
                self._saved_credits = (dict(self.credits), self.payg_usd)
                self.credits = {k: 0.0 for k in self.credits}
                self.payg_usd = None if self.payg_usd is None else 0.0
            elif mode != "no_credits" and self._saved_credits is not None:
                self.credits, self.payg_usd = self._saved_credits
                self._saved_credits = None

    def rate_hit(self, path):
        """Seconds to wait when this call is over the limit (rate_limited mode, or rate_limit=(n, window_s)), else None."""
        if path in RATE_FREE:
            return None
        if self.mode == "rate_limited":
            return self.retry_after
        if not self.rate_limit:
            return None
        n, window = self.rate_limit
        now = time.time()
        with self.lock:
            self._hits = [t for t in self._hits if now - t < window]
            if len(self._hits) >= n:
                return max(1, int(window - (now - self._hits[0]) + 0.999))
            self._hits.append(now)
        return None

    def set_gateway(self, up):
        """The AI gateway behind lpd goes away (False) or comes back (True); the rest of the API keeps answering."""
        self.gateway_up = bool(up)

    # ------------------------------------------------------------------ test helpers
    def mint_key(self, handle=None, name="fake key"):
        """A key this fake accepts, as if `lp login` had made it. Returns the (fake) secret."""
        # the real format (lpd mkeys.KEY_RE ^lpk_([a-z0-9]{16})_[A-Za-z0-9_-]{43}$): lpd sends anything else down the deploy-token path
        secret = "lpk_fake%s_%s" % (_hex(6), _secrets.token_urlsafe(32)[:43])
        with self.lock:
            self._keys[secret] = {"n": len(self._keys) + 1, "handle": handle or self.handle, "id": _hex(8), "name": name,
                                  "revoked": False}
        return secret

    def revoke(self, secret):
        with self.lock:
            if secret in self._keys:
                self._keys[secret]["revoked"] = True

    def keys(self):
        """Issued keys without secrets."""
        with self.lock:
            return [{k: v for k, v in r.items()} for r in self._keys.values()]

    def add_vault_key(self, name, value, provider="custom", hosts=()):
        ph = "lp_sealed_" + _hex(10)
        hint = (value[:2] + "\u2026" + value[-3:]) if len(value) > 6 else "\u2026"
        with self.lock:
            self._vault[name] = {"secret": value, "placeholder": ph, "provider": provider, "hosts": list(hosts), "hint": hint}
        return ph

    def placeholder(self, name):
        return self._vault[name]["placeholder"]

    def add_identity(self, handle, public):
        """Let `handle` sign requests (X-LP-User/X-LP-Time/X-LP-Sig) with the ed25519 key whose public half is `public`
        (32 raw bytes or lp's base64), like `lp login --handle` registering it with the registry."""
        if isinstance(public, str):
            public = base64.urlsafe_b64decode(public + "=" * (-len(public) % 4))
        with self.lock:
            self._pubkeys.setdefault(handle, []).append(bytes(public))

    def new_identity(self, handle=None):
        """A fresh signing key registered for handle (default self.handle). Returns (handle, secret32) for sign_headers()."""
        from lp import ed25519
        sk, pk = ed25519.generate()
        self.add_identity(handle or self.handle, pk)
        return handle or self.handle, sk

    def handles(self):
        """Handles that can sign (claimed through POST /v1/users or add_identity)."""
        with self.lock:
            return sorted(self._pubkeys)

    def approve_device_link(self, code=None):
        """What `lp device approve CODE` on the handle's first computer does: the waiting key may sign as the handle too.
        Returns the approved code (the newest pending one when code is None)."""
        with self.lock:
            code = code or (list(self._device_links)[-1] if self._device_links else None)
            d = self._device_links.pop(code, None) if code else None
            if not d:
                raise KeyError("no pending device link %s" % code)
            self._pubkeys.setdefault(d["handle"], []).append(d["pubkey"])
            return code

    def share_ledger(self, lid, handle, role="read"):
        """Share ledger lid with handle (what accepting the owner's invite does on the registry). role: read | comment | write."""
        with self.lock:
            self._ledgers[lid]["members"][handle] = role

    def unshare_ledger(self, lid, handle):
        with self.lock:
            self._ledgers[lid]["members"].pop(handle, None)

    @staticmethod
    def sign_headers(handle, sk, method, path, body=b"", ts=None):
        """The headers lp/client.py Registry.request() sends for a signed call (path includes the query string)."""
        from lp import ed25519
        ts = str(int(time.time()) if ts is None else ts)
        sig = ed25519.sign(sk, _signing_payload(method, path, ts, body))
        return {"X-LP-User": handle, "X-LP-Time": ts, "X-LP-Sig": base64.urlsafe_b64encode(sig).decode().rstrip("=")}

    def _pending(self, user_code=None):
        with self.lock:
            rows = [d for d in self._devices.values() if d["status"] == "pending" and (user_code is None or d["user_code"] == user_code)]
        return rows

    def approve(self, user_code=None, handle=None, wait=5.0):
        """Click Allow: approves the waiting code (user_code, else every waiting one). Waits up to `wait` s for a start."""
        t0 = time.time()
        while True:
            rows = self._pending(user_code)
            if rows or time.time() - t0 >= wait:
                break
            time.sleep(0.02)
        if not rows:
            raise AssertionError("no sign-in code is waiting" + (" for %s" % user_code if user_code else ""))
        with self.lock:
            for d in rows:
                d["status"], d["handle"] = "approved", handle or self.handle
        return [d["user_code"] for d in rows]

    def deny(self, user_code=None):
        with self.lock:
            for d in self._pending(user_code):
                d["status"] = "denied"

    def find(self, method=None, path=None):
        """Recorded requests matching method and path (path: exact, or a prefix ending in '*')."""
        out = []
        for r in list(self.requests):
            if method and r["method"] != method:
                continue
            if path and not (r["path"].startswith(path[:-1]) if path.endswith("*") else r["path"] == path):
                continue
            out.append(r)
        return out

    def wait_for(self, method, path, timeout=10.0, count=1):
        t0 = time.time()
        while time.time() - t0 < timeout:
            got = self.find(method, path)
            if len(got) >= count:
                return got[count - 1]
            time.sleep(0.02)
        raise AssertionError("no %s %s within %.1fs (seen: %s)" % (method, path, timeout,
                                                                  [(r["method"], r["path"]) for r in self.requests][-15:]))

    def secrets_seen_in(self, text):
        """Every fake secret (issued key, vault value, tunnel token) that appears in text: for 'never printed' asserts."""
        with self.lock:
            vals = list(self._keys) + [v["secret"] for v in self._vault.values()] + [t["token"] for t in self._tunnels.values() if t.get("token")]
        return [v for v in vals if v and v in (text or "")]

    # ------------------------------------------------------------------ request handling (called from handler threads)
    def _check_sig(self, headers, method, raw_path, raw):
        """None when the signed request verifies (registry/server.py authenticate()), else why not."""
        h, ts, sig = headers.get("X-LP-User"), headers.get("X-LP-Time") or "", headers.get("X-LP-Sig") or ""
        try:
            if abs(time.time() - int(ts)) > CLOCK_SKEW:
                return "signature time outside the allowed window"
        except ValueError:
            return "bad X-LP-Time"
        with self.lock:
            pubs = list(self._pubkeys.get(h) or [])
        if not pubs:
            return "unknown user %s (lp login, or lp join registers this device)" % h
        try:
            from lp import ed25519
            raw_sig = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
        except Exception:
            return "bad request signature"
        msg = _signing_payload(method, raw_path, ts, raw)
        for pub in pubs:
            try:
                if ed25519.verify(pub, msg, raw_sig):
                    return None
            except Exception:
                pass
        return "bad request signature"

    def _auth(self, headers, method="GET", raw_path="/", raw=b""):
        """('bearer', key row) | ('signed', handle) | ('invalid', None) | ('badsig', why) | (None, None)."""
        a = headers.get("Authorization") or ""
        if a.lower().startswith("bearer "):
            k = a[7:].strip()
            with self.lock:
                row = self._keys.get(k)
            if row and not row["revoked"]:
                return "bearer", row
            return "invalid", None
        x = (headers.get("X-API-Key") or "").strip()
        if not a.strip() and x.startswith("lpk_"):          # lpd's bearer(): a managed key in X-API-Key counts too
            with self.lock:
                row = self._keys.get(x)
            return ("bearer", row) if row and not row["revoked"] else ("invalid", None)
        if headers.get("X-LP-User") and headers.get("X-LP-Sig"):
            if self.verify_sigs:
                why = self._check_sig(headers, method, raw_path, raw)
                if why:
                    return "badsig", why
            return "signed", headers.get("X-LP-User")
        return None, None

    def _mask_headers(self, headers):
        out = {}
        for k, v in headers.items():
            if k.lower() == "authorization":
                with self.lock:
                    row = self._keys.get(v[7:].strip()) if v.lower().startswith("bearer ") else None
                v = ("Bearer <key #%d>" % row["n"]) if row else "<other>"
            elif k.lower() == "x-api-key":
                with self.lock:
                    row = self._keys.get(v.strip())
                v = ("<key #%d>" % row["n"]) if row else "<other>"
            elif k.lower() == "x-lp-sig":
                v = "<sig>"
            out[k] = v
        return out

    def _secret_in_query(self, query):
        with self.lock:
            known = set(self._keys) | {v["secret"] for v in self._vault.values()}
        for k, vals in query.items():
            for v in vals:
                if not v:
                    continue
                if v in known or SECRET_VALUE.search(v) or (SECRET_PARAM.match(k) and len(v) >= 6):
                    return k
        return None

    def share_left(self, handle, now=None):
        """(live slots left, mints left today) for handle: lpd mtunnel.left()."""
        now = now or time.time()
        day0 = now - now % 86400
        with self.lock:
            rows = [t for t in self._tunnels.values() if t["owner"] == handle]
        live = sum(1 for t in rows if t["state"] == "live")
        day = sum(1 for t in rows if t["born"] >= day0)
        return max(0, self.share_live_max - live), max(0, self.share_day_max - day)

    def charge(self, kind, usd, what):
        with self.lock:
            if self.credits[kind] + 1e-9 < usd:
                return False
            self.credits[kind] = round(self.credits[kind] - usd, 6)
            self.usage.append({"at": int(time.time()), "kind": kind, "amount": usd, "what": what})
            return True


# ---------------------------------------------------------------------- the handler
def _handler(api):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"      # keep-alive, like the real API (lp/net.py reuses connections)
        server_version = "fake-lp-api/1"

        def log_message(self, *a):
            pass

        # ---- io
        def send(self, code, obj=None, raw=None, ctype="application/json", headers=None):
            b = raw if raw is not None else json.dumps(obj if obj is not None else {}).encode()
            self._status = code
            if getattr(self, "_rec", None) is not None:
                self._rec["status"] = code        # before the bytes go out: a client that got the answer sees it recorded
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            headers = dict(headers or {})
            if getattr(self, "_gen_pass", False):        # lpd's /v1/gen: only its PASS_DOWN headers come back from the gateway
                headers = {k: v for k, v in headers.items() if k in GEN_PASS_DOWN}
            if getattr(self, "_lpd", False):             # lpd sends it on every answer (send_json, and gen's pass-through)
                headers["Access-Control-Allow-Origin"] = "*"
            for k, v in headers.items():
                self.send_header(k, str(v))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b)

        def _do(self):
            self._status = self._rec = None
            self._gen_pass = self._lpd = False
            u = urllib.parse.urlsplit(self.path)
            path, query = u.path, urllib.parse.parse_qs(u.query, keep_blank_values=True)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw.decode() or "{}") if raw else {}
            except ValueError:
                body = None
            kind, who = api._auth(self.headers, self.command, self.path, raw)
            rec = {"method": self.command, "path": path, "query": {k: v[0] if len(v) == 1 else v for k, v in query.items()},
                   "headers": api._mask_headers(dict(self.headers)), "auth": kind,
                   "body": body if isinstance(body, dict) and not path.startswith("/v1/relay") else ({"bytes": len(raw)} if raw else None),
                   "mode": api.mode, "at": time.time(), "status": None}
            self._rec = rec
            with api.lock:
                api.requests.append(rec)
            try:
                self._route(path, query, body, raw, kind, who, rec)
            except Exception as e:        # a bug in the fake must fail the test clearly, not hang it
                if self._status is None:
                    self.send(500, {"error": {"message": "fake-lp-api crashed: %r" % e, "code": "fake_crash"}})
            rec["status"] = self._status

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _do

        def _too_many(self, path, wait):
            """429 with Retry-After, in the shape of whoever answers that path (lpd, the gateway, or the registry)."""
            with api.lock:
                api.limited += 1
            msg, hd = RATE_MSG % wait, {"Retry-After": wait}
            if path.startswith("/ai/"):
                return self.send(429, {"error": {"message": msg, "code": "rate_limited", "retry_after": wait}}, headers=hd)
            return self.send(429, {"error": msg, "kind": "rate_limited", "retry_after": wait}, headers=hd)

        def _reset(self):
            """Drop the connection with a TCP RST (SO_LINGER 0), the way a server that went away mid-request looks."""
            self._status, self._was_reset, self.close_connection = "reset", True, True
            try:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass
            try:
                self.connection.close()
            except OSError:
                pass

        def finish(self):
            if getattr(self, "_was_reset", False):
                return                         # the socket is gone: nothing to flush
            super().finish()

        # ---- routing
        def _route(self, path, query, body, raw, kind, who, rec):
            if path.startswith("/__fake/"):
                return self._control(path, body or {})
            if api.mode == "slow":
                api._stop.wait(api.slow_s)
                if api.mode == "down":        # switched to down while this request slept: the open socket is reset, no answer
                    return self._reset()
            if api.mode == "err5xx":
                return self.send(api.err_code, {"error": {"message": "fake-lp-api: the server failed (%d)" % api.err_code,
                                                          "code": "fake_5xx"}})
            bad = api._secret_in_query(query)
            if bad:
                with api.lock:
                    api.violations.append({"method": self.command, "path": path, "param": bad})
                return self.send(400, {"error": {"message": "a secret was sent in the URL (%s=...); send it in a header" % bad,
                                                 "code": "secret_in_query"}})
            if body is None:
                return self.send(400, {"error": "the body is not JSON"})
            m = self.command
            if path.startswith("/ai/") and not api.gateway_up:
                return self.send(503, {"error": {"message": "fake-lp-api: the AI gateway is down", "code": "gateway_down"}})
            if path in ("/v1/health", "/health", "/ai/v1/health"):
                return self.send(200, {"ok": True, "service": "fake-lp-api"})
            if path == "/status/api.json":
                return self.send(200, {"status": "ok", "components": []})
            wait = api.rate_hit(path)
            if wait is not None:
                return self._too_many(path, wait)
            if api.mode == "partial" and path in api.outage_paths:
                return self.send(503, {"error": OUTAGE_MSG, "kind": "unavailable", "retry_after": api.retry_after},
                                 headers={"Retry-After": api.retry_after})
            if path.startswith("/v1/web/access/device/"):
                return self._device(path, body)
            # public GPU routes: no key needed (lp/gpu.py api(..., auth=False))
            if path in ("/v1/gpu/prices", "/v1/gpu/config") and m == "GET":
                return self._gpu(path, m, body, None)
            if path == "/v1/users" and m == "POST":
                return self._claim(body, raw, kind, who)
            if path == "/v1/handles/check" and m == "GET":
                h = str((query.get("handle") or [""])[0]).lower()
                with api.lock:
                    free = bool(HANDLE.match(h)) and h not in RESERVED_HANDLES and h not in api._pubkeys
                return self.send(200, {"handle": h, "available": free})
            if path == "/v1/registry-key" and m == "GET":
                return self.send(200, {"pub": api.registry_pub})
            # lpd's lpc routes (deployd/mlpc.py, mtunnel.py, M12): lpd's own auth answers and error shape
            lpd = path.startswith(("/v1/lpc/", "/v1/gen/", "/v1/share/tunnels/")) or path in ("/v1/gen", "/v1/share/tunnels")
            if lpd and not path.startswith("/v1/lpc/vault/"):
                self._lpd = True
            if path == "/v1/lpc/probe" and m == "GET":
                return self.send(200, self._probe(kind, who))
            if path == "/v1/gen" or path.startswith("/v1/gen/"):
                return self._gen(path[len("/v1/gen/"):], m, body, query, kind, who)
            if path.startswith("/v1/lpc/") and not path.startswith("/v1/lpc/vault/") or path == "/v1/share/tunnels" or \
                    path.startswith("/v1/share/tunnels/"):
                if api.mode == "signed_out":
                    return self.send(401, {"error": "That key is switched off.", "kind": "invalid_token"})
                if api.mode == "expired" and kind in ("bearer", "invalid"):
                    return self.send(401, {"error": LPD_EXPIRED, "kind": "token_expired"})
                if kind == "invalid":
                    return self.send(401, {"error": LPD_BAD_KEY, "kind": "invalid_token"})
                if kind != "bearer":                   # lpd takes no X-LP-User signatures: only a key or a deploy token
                    return self.send(401, {"error": LPD_NO_KEY})
                if not any(m == mm and re.match("^(?:%s)\\Z" % r, path[len("/v1/"):]) for mm, r in LPC_ALLOW):
                    return self.send(403, {"error": NOT_HERE, "kind": "not_for_keys"})
                if path == "/v1/lpc/account":
                    if m != "GET" or not api.lpc_account:
                        return self.send(404, {"error": "not found"})
                    return self.send(200, self._account(who["handle"]))
                return self._share(path, m, body, who["handle"])
            # everything below needs an account
            refused = self._refusal(kind, who)
            if refused:
                return refused
            handle = who["handle"] if kind == "bearer" else who
            if path == "/v1/web/access/keys/revoke-self" and m == "POST":
                if kind != "bearer":
                    return self.send(401, {"error": "a key is needed"})
                api.revoke(self.headers["Authorization"][7:].strip())
                return self.send(200, {"ok": True})
            if path.startswith("/v1/lpc/vault/") or path in ("/v1/tickets", "/v1/relay"):
                return self._vault(path, m, body, handle)
            if path in ("/v1/me",) and m == "GET":
                return self.send(200, {"handle": handle, "tier": "free", "credits": api.credits["compute_credits"], "apps": []})
            if path == "/v1/credits" and m == "GET":
                return self.send(200, {"credits": api.credits["compute_credits"], "tier": "free"})
            if path in ("/v1/account/me", "/ai/v1/account/me") and m == "GET":
                return self.send(200, {"handle": handle, "plan": api.plan, "balance_usd": api.credits["ai_usd"],
                                       "credits": dict(api.credits)})
            if path in ("/v1/account/usage", "/ai/v1/account/usage") and m == "GET":
                return self._usage(query)
            if path.startswith("/ai/v1/"):
                return self._gateway(path[len("/ai/v1"):], m, body, query, handle)
            if path.startswith("/v1/gpu/"):
                return self._gpu(path, m, body, handle)
            if path.startswith("/v1/ledgers"):
                return self._ledgers(path, m, body, query, handle)
            if path == "/v1/keys" and m == "POST":
                if kind != "signed":
                    return self.send(401, {"error": "sign the request (lp login --handle)"})
                with api.lock:
                    api.key_meta.append({k: body.get(k) for k in ("name", "hint", "provider", "placeholder")})
                return self.send(200, {"ok": True, "name": body.get("name")})
            return self.send(404, {"error": "fake-lp-api has no %s %s" % (m, path)})

        # ---- fake-only controls (for tests that drive a child process)
        def _control(self, path, body):
            if path == "/__fake/approve":
                try:
                    codes = api.approve(body.get("user_code"), body.get("handle"), wait=float(body.get("wait", 0)))
                except AssertionError as e:
                    return self.send(404, {"error": str(e)})
                return self.send(200, {"ok": True, "approved": codes})
            if path == "/__fake/deny":
                api.deny(body.get("user_code"))
                return self.send(200, {"ok": True})
            if path == "/__fake/mode":
                mode = body.get("mode")
                if mode not in MODES or mode == "down":     # down closes this very server: do that from the test process
                    return self.send(400, {"error": "mode: " + " | ".join(m for m in MODES if m != "down")})
                api.set_mode(mode, body.get("slow_s"), body.get("err_code"), body.get("retry_after"), body.get("outage_paths"))
                return self.send(200, {"ok": True, "mode": mode})
            if path == "/__fake/gateway":
                api.set_gateway(body.get("up", True))
                return self.send(200, {"ok": True, "gateway_up": api.gateway_up})
            if path == "/__fake/requests":
                return self.send(200, {"requests": [dict(r) for r in api.requests if not r["path"].startswith("/__fake/")]})
            return self.send(404, {"error": "no such control"})

        # ---- device flow (lp/lplogin.py)
        def _device(self, path, body):
            if path.endswith("/start") and self.command == "POST":
                dc, uc = "lpdc_" + _hex(12), "%s-%s" % (_hex(2).upper(), _hex(2).upper())
                with api.lock:
                    api._devices[dc] = {"device_code": dc, "user_code": uc, "client": body.get("client"), "status": "pending",
                                        "until": time.time() + 600, "handle": None}
                return self.send(200, {"device_code": dc, "user_code": uc, "interval": api.interval, "expires_in": 600,
                                       "verify_url": api.url + "/access/device/?code=" + uc, "client": body.get("client")})
            if path.endswith("/poll") and self.command == "POST":
                with api.lock:
                    d = api._devices.get(body.get("device_code") or "")
                if not d:
                    return self.send(404, {"error": "unknown sign-in code"})
                if time.time() > d["until"]:
                    return self.send(410, {"error": "the sign-in code expired"})
                if d["status"] == "pending":
                    return self.send(200, {"status": "pending"})
                if d["status"] == "denied":
                    return self.send(403, {"error": "the sign-in was denied in the browser"})
                if d["status"] == "used":
                    return self.send(410, {"error": "this sign-in code was already used"})
                name = "lp login: %s" % (d.get("client") or "computer")
                secret = api.mint_key(d["handle"], name=name)
                row = api._keys[secret]
                d["status"] = "used"
                return self.send(200, {"status": "approved", "handle": d["handle"], "secret": secret,
                                       "key": {"id": row["id"], "name": name, "services": ["compute", "models"],
                                               "hint": secret[:8] + "..." + secret[-4:]}})
            return self.send(404, {"error": "no such device route"})

        # ---- account
        def _claim(self, body, raw, kind=None, who=None):
            """registry/server.py POST /v1/users: {handle, pubkey}, signed with that same key (X-LP-Time / X-LP-Sig).
            Owner check as the registry's users_owner_check: X-LP-User, when sent, is the handle asked for (or the key's own device
            id); an account key (Authorization: Bearer) must be @handle's own; a key that already signs as another handle makes no new
            handle unless that account key came with it. Joining a taken handle stays 409 + a device code."""
            h, pub = str(body.get("handle") or "").lower(), str(body.get("pubkey") or "")
            if not HANDLE.match(h):
                return self.send(400, {"error": "handle must be 3-30 chars: a-z first, then a-z 0-9 _"})
            if h in RESERVED_HANDLES:
                return self.send(400, {"error": "handle %s is reserved" % h})
            try:
                pk = base64.urlsafe_b64decode(pub + "=" * (-len(pub) % 4))
                if len(pk) != 32:
                    raise ValueError
            except ValueError:
                return self.send(400, {"error": "pubkey must be a base64url ed25519 public key"})
            ts, sig = self.headers.get("X-LP-Time") or "", self.headers.get("X-LP-Sig") or ""
            ok = False
            try:
                from lp import ed25519
                ok = abs(time.time() - int(ts)) <= CLOCK_SKEW and ed25519.verify(
                    pk, _signing_payload("POST", self.path, ts, raw), base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)))
            except Exception:
                ok = False
            if not ok:
                return self.send(401, {"error": "registration must be signed with the key being registered"})
            signer = self.headers.get("X-LP-User") or ""
            dev = "~" + base64.b32encode(hashlib.sha256(pk).digest()).decode().lower()[:10]
            if signer and signer not in (h, dev):
                return self.send(403, {"error": "this request is signed as @%s, so it cannot register @%s. A handle is registered only "
                                                "by a request signed as that handle; to change your handle use lp handle rename "
                                                "(POST /v1/users/%s/rename)." % (signer.lstrip("~"), h, signer), "kind": "not_owner"})
            proven = False
            if self.headers.get("Authorization"):
                if kind != "bearer":
                    return self.send(401, {"error": "This computer's LogicPacks key is not valid any more. Run `lpc login` again.",
                                           "kind": "relogin"})
                if who.get("machine"):
                    return self.send(403, {"error": "A workspace's or an app's key can't manage your keys.", "kind": "launcher_only"})
                if who["handle"] != h:
                    return self.send(403, {"error": "the LogicPacks key sent belongs to @%s, not @%s: a key registers only its own "
                                                    "account's handle. Claim @%s, or sign in to @%s's account first (lpc login)."
                                                    % (who["handle"], h, who["handle"], h), "kind": "not_owner"})
                proven = True
            with api.lock:
                others = sorted(x for x, ks in api._pubkeys.items() if x != h and pk in ks)
                if others and not api._pubkeys.get(h) and not proven:
                    return self.send(403, {"error": "this computer's key already signs as @%s, so it does not make a new handle @%s. To "
                                                    "change your handle: lp handle rename (POST /v1/users/%s/rename keeps your spaces, "
                                                    "packs and keys); to use @%s's account, sign in to it (lpc login) and claim with "
                                                    "its key." % (others[0], h, others[0], h), "kind": "not_owner", "signs_as": others[0]})
                held = api._pubkeys.get(h)
                if held and pk not in held:
                    code = "%04d-%04d" % (_secrets.randbelow(10000), _secrets.randbelow(10000))
                    api._device_links[code] = {"handle": h, "pubkey": pk}
                    return self.send(409, {"error": "handle %s is taken. If it is yours, run on your signed-in machine: "
                                                    "lp device approve %s" % (h, code)})
                if not held:
                    api._pubkeys[h] = [pk]
            return self.send(200, {"handle": h, "registered": True, "claimed_device": None})

        def _account(self, handle):
            """lpd mlpc.account(): AI/Studio numbers come from the gateway (null, not 0, when it does not answer), GPU/compute from
            lpd's own books. keys is [] on lpd (vault keys live with the registry's grants); account_vault_keys=True lists them.
            ai_base: lpd answers LPD_PUBLIC_AI_BASE; the fake's own gateway here, so nothing real is ever called."""
            keys = [{"name": n, "placeholder": v["placeholder"], "provider": v["provider"], "hint": v["hint"], "owner": handle,
                     "grant": "g_" + n.lower()[:8], "hosts": v["hosts"], "host_url": api.url, "status": "active"}
                    for n, v in sorted(api._vault.items())] if api.account_vault_keys else []
            g = api.gateway_up
            with api.lock:
                cr = dict(api.credits)
            a, d = api.share_left(handle)
            return {"handle": handle, "plan": api.plan if g else api.lpd_tier, "ai_base": api.url + "/ai/v1",
                    "credits": {"ai_usd": cr["ai_usd"] if g else None, "studio_usd": round(cr["studio_usd"], 2) if g else None,
                                "gpu_credits": float(cr["gpu_credits"]), "compute_credits": float(cr["compute_credits"])},
                    "keys": keys,
                    "share": {"live_left": min(a, d), "mints_left_today": d,
                              "on": bool(api.share_on) and handle not in api.share_off_for},
                    "ai_known": g}

        def _probe(self, kind, who):
            """lpd mlpc.probe(): never fails; without a key only that the API is up; a refused key says so in refused/why."""
            out = {"ok": True, "api": "lpd", "time": int(time.time()), "signed_in": False, "handle": None, "ai_ready": None,
                   "ai_credits_usd": None, "payg_left_usd": None, "gpu_credits": None, "share_tunnels_left": None}
            if kind in (None, "signed", "badsig"):         # no bearer token: lpd does not read signatures
                return out
            if api.mode in ("signed_out", "expired") or kind != "bearer":
                why = {"signed_out": "That key is switched off.", "expired": LPD_EXPIRED}.get(api.mode, LPD_BAD_KEY)
                out.update(refused=401, why=why)
                return out
            handle = who["handle"]
            out.update(signed_in=True, handle=handle)
            if api.gateway_up:
                out.update(ai_ready=True, ai_credits_usd=api.credits["ai_usd"],
                           payg_left_usd=None if api.payg_usd is None else float(api.payg_usd))
            out["gpu_credits"] = float(api.credits["gpu_credits"])
            a, d = api.share_left(handle)
            out["share_tunnels_left"] = min(a, d)
            return out

        def _gen(self, sub, m, body, query, kind, who):
            """lpd mlpc.gen(): the listed gateway paths only; the key goes on unchanged and the gateway answers (and bills)."""
            if not any(m == mm and re.match("^(?:%s)\\Z" % r, sub) for mm, r in GEN):
                return self.send(404, {"error": "not found"})
            if sub != "health" and kind in (None, "signed", "badsig"):
                return self.send(401, {"error": "send your LogicPacks key: Authorization: Bearer lpk_...", "kind": "token_required"})
            if not api.gateway_up:
                return self.send(503, {"error": GW_DOWN, "kind": "gateway_down", "retry_after": 30})
            self._gen_pass = True
            if sub == "health":
                return self.send(200, {"ok": True, "service": "fake-lp-api gateway"})
            refused = self._refusal(kind, who)                   # the gateway's own refusal, passed through as it is
            if refused:
                return refused
            return self._gateway("/" + sub, m, body, query, who["handle"])

        def _refusal(self, kind, who):
            """The gateway / registry refusal for a request without a usable sign-in (sent), else None."""
            if api.mode == "signed_out":
                return self.send(401, {"error": {"message": "This computer was signed out of LogicPacks; sign in again: lpc login",
                                                 "code": "signed_out"}, "kind": "signed_out"}) or True
            if api.mode == "expired" and kind in ("bearer", "signed", "badsig", "invalid"):
                if kind in ("signed", "badsig"):                       # the registry's plain shape for a refused signature
                    return self.send(401, {"error": "signature expired: sign in again (lpc login)", "kind": "token_expired"}) or True
                return self.send(401, {"error": {"message": EXPIRED_MSG, "code": "token_expired"}, "kind": "token_expired"}) or True
            if kind == "badsig":
                return self.send(401, {"error": who}) or True          # the registry's own shape for a refused signature
            if kind == "invalid":
                return self.send(401, {"error": {"message": "this LogicPacks key is not valid (revoked, expired or mistyped)",
                                                 "code": "invalid_key"}, "kind": "invalid_key"}) or True
            if kind is None:
                return self.send(401, {"error": {"message": "sign in first: lpc login", "code": "not_signed_in"},
                                       "kind": "not_signed_in"}) or True
            return None

        def _usage(self, query):
            days = int((query.get("days") or ["30"])[0] or 30)
            since = time.time() - days * 86400
            rows = {}
            for u in api.usage:
                if u["at"] < since:
                    continue
                day = time.strftime("%Y-%m-%d", time.gmtime(u["at"]))
                r = rows.setdefault((day, u["kind"]), {"day": day, "kind": u["kind"], "amount": 0.0, "requests": 0})
                r["amount"] = round(r["amount"] + u["amount"], 6)
                r["requests"] += 1
            out = sorted(rows.values(), key=lambda r: (r["day"], r["kind"]))
            return self.send(200, {"rows": out, "total_usd": round(sum(r["amount"] for r in out if r["kind"] in ("ai_usd", "studio_usd")), 6),
                                   "days": days})

        # ---- vault (names only; values never leave except to the "upstream" of a relay)
        def _vault(self, path, m, body, handle):
            if path == "/v1/lpc/vault/keys" and m == "GET":
                return self.send(200, {"keys": [{"name": n, "placeholder": v["placeholder"], "provider": v["provider"], "hint": v["hint"],
                                                 "hosts": v["hosts"], "status": "active"} for n, v in sorted(api._vault.items())]})
            if path in ("/v1/lpc/vault/resolve", "/v1/tickets") and m == "POST":
                ph, name = body.get("placeholder"), body.get("key")
                host = (body.get("host") or "").lower()
                row = None
                for n, v in api._vault.items():
                    if (ph and v["placeholder"] == ph) or (name and n == name):
                        row, name = v, n
                if not row:
                    return self.send(404, {"error": {"message": "no such key in this account's vault", "code": "unknown_key"}})
                if row["hosts"] and host not in row["hosts"]:
                    return self.send(403, {"error": {"message": "%s may only be sent to %s" % (name, ", ".join(row["hosts"])),
                                                     "code": "host_not_allowed"}})
                t, exp = "lpt_" + _hex(16), int(time.time()) + 600
                with api.lock:
                    api._tickets[t] = {"name": name, "host": host, "exp": exp}
                return self.send(200, {"ok": True, "name": name, "placeholder": row["placeholder"], "ticket": t,
                                       "claims": {"exp": exp, "key": name, "host": host, "owner": handle}, "host_url": api.url})
            if path == "/v1/relay" and m == "POST":
                with api.lock:
                    t = api._tickets.get(body.get("ticket") or "")
                if not t or t["exp"] < time.time():
                    return self.send(403, {"error": {"message": "ticket not valid", "code": "bad_ticket"}})
                url = body.get("url") or ""
                if t["host"] and urllib.parse.urlsplit(url).hostname != t["host"]:
                    return self.send(403, {"error": {"message": "the ticket is for another host", "code": "host_not_allowed"}})
                row = api._vault[t["name"]]
                hdrs = [[k, str(v).replace(row["placeholder"], row["secret"])] for k, v in body.get("headers") or []]
                swapped = any(row["secret"] in v for _, v in hdrs)
                with api.lock:
                    api.relayed.append({"method": body.get("method"), "url": url, "headers": hdrs, "key": t["name"]})
                return self.send(200, {"status": 200, "upstream": "fake", "substituted": swapped, "key": t["name"]})
            return self.send(404, {"error": "no such vault route"})

        # ---- AI gateway (lp/aiapi.py, lp/studio.py)
        def _gateway(self, sub, m, body, query, handle):
            if sub == "/check" and m == "GET":
                return self.send(200, {"ok": True, "valid": True, "account": handle, "plan": api.plan,
                                       "balance_usd": api.credits["ai_usd"], "studio_usd": api.credits["studio_usd"],
                                       "payg": {"left_usd": api.payg_usd},
                                       "buckets": {"creative": {"left_credits": round(api.credits["studio_usd"] * 100)}},
                                       "media": {"on": True}},
                                 headers={"X-LP-Balance-USD": api.credits["ai_usd"]})
            if sub == "/models" and m == "GET":
                # the real gateway's shape (gateway/providers.py models() + server.py models_out()): media price_usd is keyed by
                # resolution, unit "image" | "second", default_resolution is one of those keys (lp/studio.py estimate() needs that)
                return self.send(200, {"object": "list", "data": [
                    {"id": "fake-chat-1", "label": "Default", "provider": "deepseek", "kind": "chat", "unit": "1M tokens",
                     "price_usd": {"in": 0.1, "out": 0.4}},
                    {"id": "fake-image-1", "label": "Fake Image", "provider": "fakeprov", "kind": "image", "unit": "image",
                     "price_usd": dict(IMAGE_PRICES), "default_resolution": "1K"},
                    {"id": "fake-video-1", "label": "Fake Video", "provider": "fakeprov", "kind": "video", "unit": "second",
                     "price_usd": dict(VIDEO_PRICES), "default_resolution": "720p"}]})
            if sub == "/images/generations" and m == "POST":
                if not (body.get("prompt") or "").strip():
                    return self.send(400, {"error": {"message": "a prompt is needed", "code": "bad_request"}})
                res = body.get("resolution") or "1K"
                if res not in IMAGE_PRICES:
                    return self.send(400, {"error": {"message": "%s takes resolution %s" % (body.get("model") or "fake-image-1",
                                                                                          " / ".join(sorted(IMAGE_PRICES))),
                                                     "code": "bad_resolution"}})
                cost = round(IMAGE_PRICES[res] * int(body.get("n") or 1), 6)
                if not api.charge("studio_usd", cost, "image"):
                    return self.send(402, {"error": {"message": "not enough Studio credits", "code": "out_of_credits"}})
                fid = "img_" + _hex(8)
                with api.lock:
                    api._videos.setdefault("_files", {})[fid] = TINY_PNG
                item = ({"url": api.url + "/ai/v1/files/" + fid} if body.get("response_format") == "url"
                        else {"b64_json": base64.b64encode(TINY_PNG).decode()})
                item["revised_prompt"] = body.get("prompt")
                return self.send(200, {"created": int(time.time()), "model": body.get("model") or "fake-image-1", "data": [item]},
                                 headers={"X-LP-Charged-USD": cost, "X-LP-Balance-USD": api.credits["studio_usd"]})
            mf = re.match(r"^/files/([A-Za-z0-9_]+)$", sub)
            if mf and m == "GET":
                b = api._videos.get("_files", {}).get(mf.group(1))
                return self.send(200, raw=b, ctype="image/png") if b else self.send(404, {"error": "no such file"})
            if sub == "/videos" and m == "POST":
                if not (body.get("prompt") or "").strip():
                    return self.send(400, {"error": {"message": "a prompt is needed", "code": "bad_request"}})
                secs = int(body.get("seconds") or 5)
                res = body.get("resolution") or "720p"
                if res not in VIDEO_PRICES:
                    return self.send(400, {"error": {"message": "%s takes resolution %s" % (body.get("model") or "fake-video-1",
                                                                                          " / ".join(sorted(VIDEO_PRICES))),
                                                     "code": "bad_resolution"}})
                cost = round(VIDEO_PRICES[res] * secs, 6)
                if not api.charge("studio_usd", cost, "video"):
                    return self.send(402, {"error": {"message": "not enough Studio credits", "code": "out_of_credits"}})
                vid = "vid_" + _hex(8)
                job = {"id": vid, "status": "queued", "model": body.get("model") or "fake-video-1", "seconds": secs,
                       "created_at": int(time.time()), "polls": 0, "owner": handle}
                with api.lock:
                    api._videos[vid] = job
                return self.send(200, self._job(job), headers={"X-LP-Charged-USD": cost})
            if sub == "/videos" and m == "GET":
                lim = int((query.get("limit") or ["20"])[0] or 20)
                jobs = [self._job(j) for k, j in api._videos.items() if k != "_files"][-lim:]
                return self.send(200, {"object": "list", "data": jobs})
            mv = re.match(r"^/videos/([A-Za-z0-9_.:-]+)(/content)?$", sub)
            if mv and m == "GET":
                job = api._videos.get(mv.group(1))
                if not job or mv.group(1) == "_files":
                    return self.send(404, {"error": {"message": "no such video", "code": "not_found"}})
                if mv.group(2):
                    if job["status"] != "completed":
                        return self.send(409, {"error": {"message": "the video is not ready yet", "code": "not_ready"}})
                    return self.send(200, raw=TINY_MP4, ctype="video/mp4")
                with api.lock:
                    job["polls"] += 1
                    job["status"] = "completed" if job["polls"] > api.video_polls else "in_progress"
                return self.send(200, self._job(job))
            return self.send(404, {"error": "fake gateway has no %s %s" % (m, sub)})

        def _job(self, j):
            out = {k: j[k] for k in ("id", "status", "model", "seconds", "created_at")}
            if j["status"] == "in_progress":
                out["progress"] = min(95, int(100 * j["polls"] / (api.video_polls + 1)))
            if j["status"] == "completed":
                out.update(progress=100, content_url=api.url + "/ai/v1/videos/%s/content" % j["id"])
            return out

        # ---- GPU pool (lp/gpu.py, lp/gpurent PoolRental)
        PRICES = [{"gpu": "RTX 4090", "available": True, "lowest_credits_h": 40.0, "median_credits_h": 50.0, "vram_gb": 24},
                  {"gpu": "RTX 3060", "available": True, "lowest_credits_h": 12.0, "median_credits_h": 15.0, "vram_gb": 12},
                  {"gpu": "H100 SXM", "available": False, "lowest_credits_h": 250.0, "median_credits_h": 300.0, "vram_gb": 80}]

        def _gpu(self, path, m, body, handle):
            sub = path[len("/v1/gpu"):]
            if sub == "/prices" and m == "GET":
                return self.send(200, {"models": self.PRICES, "unit": "credits"})
            if sub == "/config" and m == "GET":
                return self.send(200, {"previews": False, "min_minutes": 5, "max_minutes": 120})
            if sub == "/credits" and m == "GET":
                return self.send(200, {"credits": api.credits["gpu_credits"]})
            if sub == "/launch" and m == "GET":
                return self.send(200, {"launches": [self._launch(l) for l in api._launches.values() if l["owner"] == handle]})
            if sub == "/launch" and m == "POST":
                row = next((p for p in self.PRICES if p["gpu"] == body.get("gpu")), None)
                if not row:
                    return self.send(400, {"error": "unknown GPU %r" % body.get("gpu")})
                if not row["available"]:
                    return self.send(409, {"error": "no %s free right now" % row["gpu"]})
                try:
                    minutes = int(body.get("minutes"))
                except (TypeError, ValueError):
                    minutes = 0
                if not 1 <= minutes <= 120:
                    return self.send(400, {"error": "minutes must be 1-120"})
                if not str(body.get("ssh_key") or "").startswith(("ssh-", "ecdsa-")):
                    return self.send(400, {"error": "an ssh public key is needed"})
                cost = round(row["lowest_credits_h"] * minutes / 60.0, 4)
                if not api.charge("gpu_credits", cost, "gpu " + row["gpu"]):
                    return self.send(402, {"error": "not enough GPU credits (%.2f needed)" % cost})
                lid = "gl_" + _hex(8)
                with api.lock:
                    api._launches[lid] = {"id": lid, "gpu": row["gpu"], "minutes": minutes, "state": "starting", "polls": 0,
                                          "owner": handle, "credits": cost, "end_reason": None}
                return self.send(200, self._launch(api._launches[lid]))
            ml = re.match(r"^/launch/([A-Za-z0-9_-]+)(/stop)?$", sub)
            if ml:
                lid = ml.group(1)
                l = api._launches.get(lid)
                if not l or l["owner"] != handle:
                    return self.send(404, {"error": "no such launch"})
                if ml.group(2) and m == "POST":
                    with api.lock:
                        if l["state"] not in ("destroyed", "failed"):
                            l["state"], l["end_reason"] = "stopping", "stopped by you"
                    return self.send(200, {"ok": True, "id": lid, "state": l["state"]})
                if m == "GET":
                    with api.lock:
                        l["polls"] += 1
                        if l["state"] == "stopping":
                            l["state"] = "destroyed"
                        elif l["state"] == "starting" and l["polls"] > api.gpu_polls:
                            l["state"] = "running"
                    return self.send(200, self._launch(l))
            return self.send(404, {"error": "fake GPU has no %s %s" % (m, sub)})

        def _launch(self, l):
            out = {"id": l["id"], "gpu": l["gpu"], "minutes": l["minutes"], "state": l["state"], "credits": l["credits"]}
            if l["state"] == "starting":
                out["progress"] = {"text": "fake: starting the GPU (%d)" % l["polls"]}
            if l["state"] == "running":
                out["ssh"] = "ssh -p 2222 root@127.0.0.1"
            if l["end_reason"] and l["state"] in ("destroyed", "stopping"):
                out["end_reason"] = l["end_reason"]
            return out

        # ---- share named tunnels: lpd mtunnel.py (M12), used by lp/lpc/share.py
        def _share_view(self, t, token=False):
            host = t["name"] + SHARE_SUFFIX + "." + SHARE_DOMAIN
            out = {"id": t["id"], "name": t["name"], "hostname": host, "url": "https://" + host, "label": t["label"], "state": t["state"],
                   "born": t["born"], "last_beat": t["last_beat"], "expires_at": (t["last_beat"] or t["born"] or 0) + SHARE_TTL}
            if token:
                out["token"] = t["token"]
            return out

        def _share(self, path, m, body, handle):
            rest = path[len("/v1/share/tunnels"):].strip("/")
            p = rest.split("/") if rest else []
            if p == [] and m == "POST":
                return self._share_mint(body, handle)
            if p == [] and m == "GET":
                with api.lock:
                    rows = sorted((t for t in api._tunnels.values() if t["owner"] == handle and t["state"] == "live"),
                                  key=lambda t: t["born"])
                a, d = api.share_left(handle)
                return self.send(200, {"tunnels": [self._share_view(t) for t in rows], "live_left": a, "mints_left_today": d,
                                       "live_max": api.share_live_max, "day_max": api.share_day_max,
                                       "domain": SHARE_SUFFIX + "." + SHARE_DOMAIN})
            if len(p) in (1, 2) and (len(p) == 1 or p[1] == "beat"):
                with api.lock:
                    t = api._tunnels.get(p[0]) if re.match(r"^st_[a-f0-9]{16}$", p[0]) else None
                if not t or t["owner"] != handle:
                    return self.send(404, {"error": "No such share link.", "kind": "not_found"})
                if len(p) == 2 and m == "POST":
                    if t["state"] != "live":
                        return self.send(410, {"error": "This share link has ended; start the share again.", "kind": "ended"})
                    now = time.time()
                    with api.lock:
                        t["last_beat"], t["beats"] = now, t["beats"] + 1
                    return self.send(200, {"ok": True, "id": t["id"], "expires_at": now + SHARE_TTL})
                if len(p) == 1 and m == "DELETE":
                    with api.lock:
                        if t["state"] == "live":
                            t["state"], t["ended"] = "deleted", time.time()
                    return self.send(200, {"ok": True, "id": t["id"], "deleted": True})
                if len(p) == 1 and m == "GET":
                    return self.send(200, self._share_view(t))
            return self.send(404, {"error": "not found"})

        def _share_mint(self, body, handle):
            if not api.share_on or handle in api.share_off_for:
                return self.send(503, {"error": SHARE_OFF, "kind": "share_off"})
            if not isinstance(body, dict):
                return self.send(400, {"error": "send a JSON object"})
            label = re.sub(r"[\x00-\x1f\x7f<>]", "", str(body.get("label") or ""))[:60].strip() or None
            chosen = body.get("name") is not None
            if chosen:
                name = str(body.get("name")).strip().lower()
                if not SHARE_NAME.match(name):
                    return self.send(400, {"error": "A share name is 3-40 letters a-z, digits and single dashes, not starting or "
                                                    "ending with a dash.", "kind": "bad_name"})
            else:
                base = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]+", "-", (label or handle or "share").lower()).strip("-"))[:20].strip("-")
                base = base if len(base) >= 2 else "share"
                name = "%s-%s" % (base, _hex(3))
            now = time.time()
            a, d = api.share_left(handle, now)
            if a <= 0:
                return self.send(429, {"error": "You have %d share links open, the most at once. Stop one (lpc share --stop) or wait "
                                                "until one ends." % api.share_live_max, "kind": "share_live_max", "retry_after": 300,
                                       "live_max": api.share_live_max})
            if d <= 0:
                return self.send(429, {"error": "You made %d share links today, the most a day. More tomorrow (UTC); lpc gives a "
                                                "temporary link meanwhile." % api.share_day_max, "kind": "share_day_max",
                                       "retry_after": int(now - now % 86400 + 86400 - now) + 1, "day_max": api.share_day_max})
            with api.lock:
                taken = name in SHARE_RESERVED or any(t["name"] == name and t["state"] == "live" for t in api._tunnels.values())
                if taken and not chosen:
                    name, taken = "%s-%s" % (name.rsplit("-", 1)[0], _hex(3)), False
                if taken:
                    return self.send(409, {"error": "%s%s.%s is taken; pick another name." % (name, SHARE_SUFFIX, SHARE_DOMAIN),
                                           "kind": "name_taken"})
                t = {"id": "st_" + _hex(8), "name": name, "label": label, "owner": handle, "state": "live", "born": now,
                     "last_beat": now, "ended": None, "beats": 0, "token": "fake-tunnel-run-" + _hex(24)}
                api._tunnels[t["id"]] = t
            return self.send(201, self._share_view(t, token=True))

        # ---- spaces / notes sync (lp/ledger.py, lp/lpc/spaces.py)
        def _ledger_info(self, lg, handle):
            role = "owner" if lg["owner"] == handle else lg["members"].get(handle) or ("read" if lg["visibility"] == "public" else None)
            return role, {"id": lg["id"], "title": lg["title"], "role": role, "visibility": lg["visibility"],
                          "notes": sum(1 for f in lg["files"].values() if not f["deleted"])}

        def _ledgers(self, path, m, body, query, handle):
            if path == "/v1/ledgers" and m == "GET":
                out = {"own": [], "shared": [], "public": []}
                for lg in api._ledgers.values():
                    role, info = self._ledger_info(lg, handle)
                    if role == "owner":
                        out["own"].append(info)
                    elif role:
                        out["shared" if handle in lg["members"] else "public"].append(info)
                return self.send(200, out)
            if path == "/v1/ledgers" and m == "POST":
                slug = str(body.get("slug") or "")
                if not re.match(r"^[a-z0-9][a-z0-9-]{0,40}$", slug):
                    return self.send(400, {"error": "slug: lowercase letters, digits and -"})
                owner = body.get("owner") or handle
                if owner != handle:
                    return self.send(403, {"error": "you can only make ledgers on your own account"})
                lid = "%s/%s" % (owner, slug)
                with api.lock:
                    if lid in api._ledgers:
                        return self.send(409, {"error": "ledger %s exists" % lid})
                    api._ledgers[lid] = {"id": lid, "owner": owner, "title": body.get("title") or lid, "members": {},
                                         "visibility": body.get("visibility") or "private", "files": {}, "seq": 0}
                return self.send(200, self._ledger_info(api._ledgers[lid], handle)[1])
            mm = re.match(r"^/v1/ledgers/([a-z0-9_-]+)/([a-z0-9-]+)/members(?:/([a-z0-9_]+))?$", path)
            if mm:
                lg = api._ledgers.get("%s/%s" % (mm.group(1), mm.group(2)))
                role = self._ledger_info(lg, handle)[0] if lg else None
                if not lg or not role:
                    return self.send(404, {"error": "no ledger %s/%s (or not shared with you)" % (mm.group(1), mm.group(2))})
                if m == "GET" and not mm.group(3):
                    return self.send(200, {"members": [{"handle": k, "role": v} for k, v in sorted(lg["members"].items())]})
                if m == "DELETE" and mm.group(3):
                    if role != "owner" and mm.group(3) != handle:
                        return self.send(403, {"error": "only the owner removes members (you can leave yourself)"})
                    with api.lock:
                        lg["members"].pop(mm.group(3), None)
                    return self.send(200, {"ok": True})
                return self.send(405, {"error": "method"})
            ml = re.match(r"^/v1/ledgers/([a-z0-9_-]+)/([a-z0-9-]+)(/files)?$", path)
            if not ml:
                return self.send(404, {"error": "no such ledger route"})
            lid = "%s/%s" % (ml.group(1), ml.group(2))
            lg = api._ledgers.get(lid)
            role = self._ledger_info(lg, handle)[0] if lg else None
            if not lg or not role:
                return self.send(404, {"error": "no ledger %s (or not shared with you)" % lid})
            if not ml.group(3):
                if m == "GET":
                    return self.send(200, self._ledger_info(lg, handle)[1])
                if m == "DELETE":
                    if role != "owner":
                        return self.send(403, {"error": "only the owner deletes a ledger"})
                    with api.lock:
                        api._ledgers.pop(lid, None)
                    return self.send(200, {"ok": True})
                return self.send(405, {"error": "method"})
            if m == "GET":
                since = int((query.get("since") or ["0"])[0] or 0)
                files = [dict(f) for f in lg["files"].values() if f["seq"] > since]
                files.sort(key=lambda f: f["seq"])
                return self.send(200, {"seq": lg["seq"], "role": role, "files": files})
            if m == "PUT":
                if role not in ("owner", "write", "comment"):
                    return self.send(403, {"error": "read-only access"})
                written, conflicts = [], []
                with api.lock:
                    for f in body.get("files") or []:
                        p, cur = f.get("path") or "", lg["files"].get(f.get("path") or "")
                        if not p or ".." in p.split("/") or p.startswith("/"):
                            conflicts.append({"path": p, "why": "bad path"})
                            continue
                        if role == "comment" and not p.startswith("comments/"):
                            conflicts.append({"path": p, "why": "comment access"})
                            continue
                        if cur and not cur["deleted"] and f.get("base") != cur["sha"]:
                            conflicts.append({"path": p, "sha": cur["sha"]})
                            continue
                        lg["seq"] += 1
                        s = _sha(f.get("text") or "")
                        lg["files"][p] = {"path": p, "text": f.get("text") or "", "sha": s, "seq": lg["seq"], "deleted": False}
                        written.append({"path": p, "sha": s})
                    for d in body.get("delete") or []:
                        p, cur = d.get("path") or "", lg["files"].get(d.get("path") or "")
                        if not cur or cur["deleted"]:
                            continue
                        if d.get("base") != cur["sha"]:
                            conflicts.append({"path": p, "sha": cur["sha"]})
                            continue
                        lg["seq"] += 1
                        lg["files"][p] = {"path": p, "text": "", "sha": None, "seq": lg["seq"], "deleted": True}
                        written.append({"path": p, "deleted": True})
                return self.send(200, {"seq": lg["seq"], "written": written, "conflicts": conflicts})
            return self.send(405, {"error": "method"})

    return H


@contextlib.contextmanager
def start_fake_api(mode="ok", **kw):
    """with start_fake_api("ok") as api: url, env = api   (api is a FakeLpApi; it is stopped on exit)."""
    api = FakeLpApi(mode=mode, **kw).start()
    try:
        yield api
    finally:
        api.stop()


@contextlib.contextmanager
def pointed_at(api, home=None):
    """In-process: set api.env (+ LP_HOME) in os.environ, drop UNSET, and patch the import-time constants of lp modules that
    are already imported (lp.lplogin.API, lp.deploy.API). Everything is put back on exit."""
    import sys
    keep = {k: os.environ.get(k) for k in set(api.env) | set(UNSET) | {"LP_HOME"}}
    patched = []
    try:
        for k in UNSET:
            os.environ.pop(k, None)
        os.environ.update(api.env)
        if home:
            os.environ["LP_HOME"] = home
        for mod, attr in (("lp.lplogin", "API"), ("lp.deploy", "API")):
            m = sys.modules.get(mod)
            if m is not None and hasattr(m, attr):
                patched.append((m, attr, getattr(m, attr)))
                setattr(m, attr, api.url)
        try:
            from lp import net
            net.close_all()
        except Exception:
            pass
        yield api
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        done = {(m.__name__, attr) for m, attr, _ in patched}
        for m, attr, v in patched:
            setattr(m, attr, v)
        # imported while pointed here: put the constant back to what the (restored) environment says
        for mod, var, default in (("lp.lplogin", "LP_ACCESS_API", "https://api.logicpacks.io"),
                                  ("lp.deploy", "LPD_API", "https://deploy.logicpacks.io")):
            m = sys.modules.get(mod)
            if m is not None and (mod, "API") not in done:
                m.API = os.environ.get(var) or default
