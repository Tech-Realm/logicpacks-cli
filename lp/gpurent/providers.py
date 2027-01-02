"""GPU rental providers behind one interface.

    p.ready()                     -> (True, "") or (False, why/how to fix)
    p.offers(gpu, disk_gb, limit) -> [Offer], cheapest first (dph = $/h all-in)
    p.rent(rec, offer, pub, opts) -> asks the provider for the box; sets rec["provider_id"] (rec is already saved)
    p.poll(rec)                   -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)         -> checks on the box once ssh answers (Vast: lp-guard must be alive)
    p.stop(rec)                   -> returns only once the provider no longer lists the box (raises otherwise)
    p.gone(rec)                   -> True when the provider no longer has it
    p.adopt(listed=None)          -> notes; puts boxes this computer rented but lost track of (a crash) back into the records

Vast: the user's own key (vault VAST_API_KEY, through keyd: the value never reaches this process).
pool: LogicPacks credits; lights up by itself when the LogicPacks API answers and the user is signed in.
runpod, lambda, tensordock, modal: the user's own key/token, through lp/gpuprov/bridge.py (the adapters live in lp/gpuprov).
"""
import re
import sys
import time

from .. import util
from ..util import LpError
from ..machine import policy, store
from . import records


class OfferTaken(LpError):
    """someone else rented that offer between the search and the rent: nothing was rented, try the next one"""


class Offer(dict):
    pass


class RentalProvider:
    name = "?"
    title = "?"

    def ready(self):
        return False, "not configured"

    def offers(self, gpu, disk_gb=30, limit=5):
        raise NotImplementedError

    def rent(self, rec, offer, pub, opts):
        raise NotImplementedError

    def poll(self, rec):
        raise NotImplementedError

    def after_ssh(self, rec, run):
        pass

    def stop(self, rec):
        raise NotImplementedError

    def gone(self, rec):
        raise NotImplementedError

    def adopt(self, listed=None):
        return []


# ------------------------------------------------------------------ Vast (own key)
VAST_IMAGES = {
    "pytorch": "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime",
    "cuda": "nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04",
    "base": "nvidia/cuda:12.4.1-base-ubuntu22.04",
}

MIN_CUDA = 12.4     # the images are CUDA 12.4 builds: a host whose driver tops out below that cannot start them

GUARD_CHECK = ("for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null | grep -q '[l]p-guard.sh' && { echo guard-ok; exit 0; }; "
               "done; echo guard-missing")


def vast_key_present():
    import os
    if os.environ.get("VAST_API_KEY"):
        return True
    try:
        from .. import vault
        return "VAST_API_KEY" in vault.Vault().meta()
    except Exception:
        return False


class VastRental(RentalProvider):
    name = "vast"
    title = "Vast.ai (your key)"

    def __init__(self, api=None):
        self._api = api

    @property
    def api(self):
        if self._api is None:
            from ..machine.vastapi import Vast
            self._api = Vast()
        return self._api

    def ready(self):
        if self._api is not None or vast_key_present():
            return True, ""
        return False, "no Vast key yet: lpc connect vast   (stored in your local vault, never printed)"

    def offers(self, gpu, disk_gb=30, limit=5):
        vc = store.config()["vast"]
        found = self.api.search(gpu=gpu or "any", on_demand=True, min_reliability=vc["min_reliability"],
                                min_inet_down=vc["min_inet_down"], verified=vc["verified"], disk_gb=disk_gb,
                                exclude_countries=vc["exclude_countries"], min_cuda=MIN_CUDA, limit=limit)
        return [Offer(provider=self.name, id=o["id"], gpu=o.get("gpu_name"), dph=round(float(o.get("dph_total") or 0), 4),
                      where=(o.get("geolocation") or "").strip(), reliability=o.get("reliability2"),
                      vram_gb=round(float(o.get("gpu_ram") or 0) / 1000), disk_gb=disk_gb) for o in found]

    def rent(self, rec, offer, pub, opts):
        from ..machine.providers.vast import make_label, onstart_script
        from ..machine.vastapi import VastError
        credit = self.api.credit()
        decision = policy.check_rent(offer["dph"], opts["max_price"], opts["hours"], credit=credit)
        idle_sec = int(opts.get("idle_minutes") or 0) * 60
        rec.update({"gpu": offer["gpu"], "dph": offer["dph"], "offer_id": offer["id"], "geo": offer.get("where"),
                    "credit_at_rent": round(credit, 2), "disk_gb": offer.get("disk_gb")})
        rec["label"] = make_label(rec)
        records.save(rec)
        image = VAST_IMAGES.get(opts.get("image") or "pytorch", opts.get("image"))
        env = {"NVIDIA_DRIVER_CAPABILITIES": "all", "LP_MACHINE_ID": rec["id"]}
        try:
            iid = self.api.create(offer["id"], image, offer.get("disk_gb") or 30, rec["label"],
                                  onstart_script(rec, idle_sec, {"LP_TTY_ACTIVE": "1"}), env=env)
        except VastError as e:
            if "no_such_ask" in str(e):
                raise OfferTaken("offer %s was just taken" % offer["id"])
            raise
        rec.update({"provider_id": iid, "billing_start": util.now(), "image_ref": image})
        records.save(rec)
        store.log_event({"event": "rent", "id": rec["id"], "provider": "vast", "provider_id": iid, "gpu": rec["gpu"],
                         "dph": rec["dph"], "max_hours": opts["hours"], "deadline": rec["deadline"], "geo": rec.get("geo"),
                         "decision": decision, "image": records.IMAGE, "via": "lpc gpu"})
        self._pub = pub
        try:
            self.api.attach_ssh(iid, pub)
        except LpError:
            pass   # again once it runs

    def _instance(self, iid):
        try:
            i = self.api.instance(iid)
        except LpError:
            i = None
        if not i:   # the per-instance call sometimes answers broken JSON; the list is the fallback
            i = {int(x["id"]): x for x in self.api.instances()}.get(int(iid))
        return i

    def poll(self, rec):
        iid = rec["provider_id"]
        i = self._instance(iid)
        if not i:
            return {"state": "gone", "msg": "the provider no longer lists it", "conn": None}
        st = i.get("actual_status") or "pending"
        msg = util.term_safe(i.get("status_msg") or "").strip().splitlines()      # provider text: no escape codes on the terminal
        msg = msg[-1][:90] if msg else ""
        if st in ("exited", "offline", "stopped") and i.get("intended_status") in ("stopped", None) and rec.get("ready_at"):
            return {"state": "gone", "msg": st, "conn": None}
        if st == "running":
            ports = i.get("ports") or {}
            p22 = ports.get("22/tcp")
            if p22 and (i.get("public_ipaddr") or "").strip():
                conn = {"host": i["public_ipaddr"].strip(), "port": int(p22[0]["HostPort"]), "user": "root"}
            elif i.get("ssh_host"):
                conn = {"host": i["ssh_host"], "port": int(i["ssh_port"]), "user": "root"}
            else:
                conn = None
            if conn and not rec.get("_key_attached"):
                try:
                    self.api.attach_ssh(iid, getattr(self, "_pub", None) or _pub())
                    rec["_key_attached"] = True
                except LpError:
                    pass
            return {"state": "running" if conn else "loading", "msg": "starting ssh" if conn else (msg or "waiting for ports"),
                    "conn": conn}
        return {"state": "loading", "msg": ("%s %s" % ({"loading": "loading image", "created": "starting"}.get(st, st), msg)).strip(),
                "conn": None}

    def reattach(self, rec):
        try:
            self.api.attach_ssh(rec["provider_id"], getattr(self, "_pub", None) or _pub())
        except LpError:
            pass

    def after_ssh(self, rec, run):
        p = run(GUARD_CHECK)
        if "guard-ok" not in (p.stdout or ""):
            raise LpError("the idle auto-stop (lp-guard) is not running on Vast instance %s, so it is stopped now"
                          % rec.get("provider_id"))

    def gone(self, rec):
        return self.api.gone(rec["provider_id"])

    def stop(self, rec):
        if not rec.get("provider_id"):
            return
        from ..machine.providers.vast import VastProvider
        VastProvider(api=self.api).destroy(rec, "lpc gpu stop")

    def adopt(self, listed=None):
        """boxes with this computer's label whose record lost the box id (a crash between rent and save), or lost the record.
        listed: Vast's instance list when the caller already has it"""
        from ..machine.providers.vast import parse_label
        notes = []
        if listed is None:
            try:
                listed = self.api.instances()
            except LpError as e:
                return ["vast list failed: %s" % str(e)[:120]]
        known = {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}
        for i in listed:
            p = parse_label(i.get("label") or "")
            if not p or str(i["id"]) in known:
                continue
            mid, owner, deadline = p
            if owner != store.owner_id() or not mid.startswith("gpu-"):
                continue
            try:
                rec = store.load(mid)
                if rec.get("id") != mid:
                    raise LpError("prefix")
            except LpError:
                rec = {"id": mid, "image": records.IMAGE, "lpc": True, "provider": "vast", "created": int(i.get("start_date") or util.now()),
                       "deadline": deadline, "max_hours": round((deadline - int(i.get("start_date") or util.now())) / 3600.0, 2)}
            rec.update({"provider_id": int(i["id"]), "state": "running", "gpu": i.get("gpu_name") or rec.get("gpu"),
                        "dph": round(float(i.get("dph_total") or rec.get("dph") or 0), 4),
                        "billing_start": rec.get("billing_start") or int(i.get("start_date") or util.now()), "end_reason": None,
                        "ended": None})
            records.save(rec)
            notes.append("found %s (vast %s) that this computer rented and lost track of" % (mid, i["id"]))
        return notes


def _pub():
    from . import keys
    return keys.ensure_key()[1]


# ------------------------------------------------------------------ LogicPacks pool (credits)
_ANSWERS = {}


def logicpacks_api_answers(timeout=2.0):
    """Detect, don't hardcode: M0's lp.lpc.api decides when it is there; else one short probe of the public GPU prices."""
    now = time.time()
    if _ANSWERS and now - _ANSWERS["t"] < 60:
        return _ANSWERS["ok"]
    ok = False
    try:
        from ..lpc import api as lpcapi      # lp.lpc.api (M0)
        fn = getattr(lpcapi, "answers", None) or getattr(lpcapi, "available", None) or getattr(lpcapi, "is_up", None)
        ok = bool(fn(timeout=timeout)) if fn else False
    except ImportError:
        try:
            from .. import deploy as D
            code, _ = D.http("GET", D.API + "/v1/gpu/prices", None, {}, timeout=timeout)
            ok = code == 200
        except Exception:
            ok = False
    except Exception:
        ok = False
    _ANSWERS.update(t=now, ok=ok)
    return ok


SSH_RE = re.compile(r"^ssh -p (\d+) (\w+)@([\w.:-]+)$")

# lpd (deployd/gpu.py) answers -> lpc's error kinds (lp/lpc/out.py EXIT) and lp/gpurent's LpError codes (lp/lpc/cmd_gpu.py _MAP)
_HTTP_KIND = {400: ("usage", 2), 401: ("not_signed_in", 3), 403: ("forbidden", 3), 404: ("not_found", 6), 402: ("limit", 4),
              429: ("limit", 4), 409: ("conflict", 8)}
POOL_MAX_MINUTES = 120        # lpd's LPD_GPU_MAX_MINUTES default; GET /v1/gpu/config says the live number
GPU_DOWN = "LogicPacks GPU is not reachable right now (the LogicPacks API is not answering)"      # never the server's body, an errno or an address (OFF-13)
API_DOWN = GPU_DOWN + ", so GPU credits are off (your own Vast key still works: lpc connect vast)"
QUICK_S = 6.0      # GET /prices and /config: give up inside lpc's 8 s offline budget (OFF-14); a launch keeps its long timeout

# The pool's HTTP (OFF-13, OFF-14; ported from lpc/wf-off-gpu-prices e3eb9458/4bb66f82). A GET gives up within
# CONNECT_S + READ_S = QUICK_S in total: the DNS lookup and every address's connect (+ TLS) share one CONNECT_S deadline,
# and all the reads end by the call's one total deadline (a server that sends a byte every few seconds is cut there too;
# redirects included). Only the rent and the stop wait long for the answer.
CONNECT_S = 3.0
READ_S = QUICK_S - CONNECT_S
LAUNCH_READ_S = 120.0       # the rent (POST /launch): cutting that answer short could leave a rented box nobody knows about
STOP_READ_S = 120.0         # the stop (POST /launch/<id>/stop): the server bills the box and destroys it before it answers
MAX_REDIRECTS = 3
RENT_LOST_TEXT = ("the LogicPacks API stopped answering after the rent went out, so it is not known whether a GPU started; "
                  "look for a running GPU in your LogicPacks account (and lpc gpu ls) in a minute")
STOP_DOWN_TEXT = ("the LogicPacks API is not answering, so %s could not be stopped and may still bill; "
                  "run lpc gpu stop %s again in a minute")


def pool_error(msg, kind, code):
    e = LpError(msg, code=code)
    e.lpc = kind
    return e


class ApiDown(LpError):
    """The LogicPacks API did not answer (refused, silent, 5xx, or an answer that is not ours): lpc kind api_unavailable.
    The text is a plain sentence: never the server's body, the library's error, an errno or an address (OFF-13).
    sent: the request went out before the API went quiet (the server may have acted on it). hint: lpc's hint, when the
    usual one (try again, or your own Vast key) is not the right next step."""

    def __init__(self, http=None, text=None, hint=None, sent=False):
        super().__init__(text or API_DOWN, code=12)
        self.lpc = "api_unavailable"
        self.http = http
        self.hint = hint
        self.sent = sent
        self.api_down = True


def is_api_down(e):
    return bool(getattr(e, "api_down", False)) or getattr(e, "lpc", None) == "api_unavailable"


def _server_words(d, code):
    """A 4xx answer's own short sentence (its "error" / "message" string), made safe for the terminal; never a dict or a body."""
    if isinstance(d, dict):
        for k in ("error", "message", "detail"):
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return util.term_safe(" ".join(v.split()))[:400]
    return "the LogicPacks API said no (HTTP %d)" % code


def _cert_error(e):
    """ssl's certificate error, also when urllib wraps it in URLError; None for anything else."""
    import ssl
    for x in (e, getattr(e, "reason", None), getattr(e, "__cause__", None), getattr(e, "__context__", None)):
        if isinstance(x, ssl.SSLCertVerificationError):
            return x
    return None


def _cert_fail(e):
    why = util.term_safe(str(getattr(e, "verify_message", "") or "certificate verify failed"))[:120]
    return LpError("cannot check the LogicPacks API's TLS certificate (%s): this computer's certificate store is missing or a "
                   "TLS proxy is in the way. python.org Python on a Mac: run 'Install Certificates.command'; behind a proxy: "
                   "set SSL_CERT_FILE to its CA file" % why, code=1)


def _resolve(host, port, deadline):
    """getaddrinfo within the deadline (the system lookup has no timeout of its own: it runs in a daemon thread)."""
    import socket
    import threading
    box = {}

    def look():
        try:
            box["a"] = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except OSError as e:
            box["e"] = e
    t = threading.Thread(target=look, daemon=True)
    t.start()
    t.join(max(0.0, deadline - time.monotonic()))
    if "a" not in box:
        raise socket.timeout("lookup") if "e" not in box else box["e"]
    return box["a"]


def _open_socket(host, port, deadline):
    """A connected socket within the deadline. Each address gets an equal share of what is left (at least 1 s, never
    past the deadline), so 4 silent addresses still end at CONNECT_S, not 4 x CONNECT_S."""
    import socket
    addrs = _resolve(host, port, deadline)
    last = None
    for i, (fam, typ, proto, _, sa) in enumerate(addrs):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        s = socket.socket(fam, typ, proto)
        try:
            s.settimeout(min(left, max(1.0, left / (len(addrs) - i))))
            s.connect(sa)
            return s
        except OSError as e:
            last = e
            s.close()
    raise last or socket.timeout("connect")


def _one_request(method, u, data, h, dl, state):
    """(status, Location, raw body) over a fresh connection, all within dl["connect"] (DNS + TCP + TLS) and dl["read"]
    (every read, redirects included). state["sent"]: the request went out (so the server may have acted on it)."""
    import http.client
    import socket
    import threading
    from .. import net
    port = u.port or (443 if u.scheme == "https" else 80)
    sock = _open_socket(u.hostname, port, dl["connect"])
    try:
        if u.scheme == "https":
            sock.settimeout(max(0.05, dl["connect"] - time.monotonic()))
            sock = net._ctx().wrap_socket(sock, server_hostname=u.hostname)
            c = http.client.HTTPSConnection(u.hostname, port)
        else:
            c = http.client.HTTPConnection(u.hostname, port)
        c.sock = sock                                 # already connected: http.client does not connect again
        left = dl["read"] - time.monotonic()
        if left <= 0:
            raise socket.timeout("read")
        sock.settimeout(left)                         # no single wait longer than what is left ...

        def cut():                                    # ... and the reads all together end at the deadline
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        timer = threading.Timer(left, cut)
        timer.daemon = True
        timer.start()
        try:
            state["sent"] = True                      # from here on the server may have it, even if sending fails half way
            c.request(method, (u.path or "/") + ("?" + u.query if u.query else ""), body=data, headers=h)
            r = c.getresponse()
            raw = r.read()
        finally:
            timer.cancel()
        if time.monotonic() >= dl["read"]:
            raise socket.timeout("read")
        return r.status, r.getheader("Location"), raw
    finally:
        sock.close()


def pool_http(method, url, body=None, headers=None, read_timeout=READ_S, connect_timeout=CONNECT_S):
    """(status, JSON or None) from the LogicPacks API; raises ApiDown when it does not answer.
    Connect (DNS + TCP + TLS, every address) ends within connect_timeout; the whole call within connect_timeout +
    read_timeout. Redirects on the same host (or to https) are followed, MAX_REDIRECTS at most, inside the same deadlines.
    A TLS certificate that cannot be checked is its own error (not "the API is down")."""
    import http.client
    import json
    from urllib.parse import urljoin, urlsplit
    from .. import net
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise LpError("LogicPacks API address %r is not an http(s) URL" % url, code=2)
    h = {"Accept": "application/json", "Accept-Encoding": "identity"}
    try:
        from .. import deploy as D
        h["User-Agent"] = D.UA
    except Exception:
        pass
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if net._proxied(u.scheme, u.hostname):       # a proxy is set: urllib handles it (and redirects); one timeout for both steps
        import urllib.error
        import urllib.request
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=connect_timeout + read_timeout) as r:
                return r.status, _json_or_none(r.read())
        except urllib.error.HTTPError as e:
            return e.code, _json_or_none(e.read())
        except (OSError, http.client.HTTPException, ValueError) as e:
            if _cert_error(e):
                raise _cert_fail(_cert_error(e)) from None
            raise ApiDown(sent=True) from None
    t0 = time.monotonic()
    dl = {"connect": t0 + connect_timeout, "read": t0 + connect_timeout + read_timeout}
    for _ in range(MAX_REDIRECTS + 1):
        state = {}
        try:
            status, loc, raw = _one_request(method, u, data, h, dl, state)
        except (OSError, http.client.HTTPException, ValueError) as e:
            if _cert_error(e):
                raise _cert_fail(_cert_error(e)) from None
            raise ApiDown(sent=bool(state.get("sent"))) from None
        if status in (301, 302, 303, 307, 308) and loc:
            nu = urlsplit(urljoin(u.geturl(), loc))
            if nu.scheme not in ("http", "https") or not nu.hostname or (u.scheme == "https" and nu.scheme != "https"):
                raise LpError("the LogicPacks API sent this request to an address lpc does not follow (HTTP %d)" % status, code=1)
            if status in (301, 302, 303) and method not in ("GET", "HEAD"):
                raise LpError("the LogicPacks API moved (HTTP %d) and a %s is not sent again to a new address; "
                              "check LPC_API_BASE / lpc login" % (status, method), code=1)
            if nu.hostname != u.hostname:
                h = {k: v for k, v in h.items() if k.lower() != "authorization"}   # the sign-in never goes to another host
            u = nu
            dl["connect"] = min(time.monotonic() + connect_timeout, dl["read"])   # the next hop: still inside the one read deadline
            continue
        return status, _json_or_none(raw)
    raise LpError("the LogicPacks API redirected more than %d times" % MAX_REDIRECTS, code=1)


def _json_or_none(raw):
    import json
    txt = (raw or b"").decode("utf-8", "replace").strip()
    if not txt.startswith(("{", "[")):
        return None
    try:
        return json.loads(txt)
    except ValueError:
        return None


STOP_POLLS = 24
STOP_POLL_S = 5


class PoolRental(RentalProvider):
    name = "pool"
    title = "LogicPacks credits"

    def __init__(self, call=None, signed_in=None, answers=None):
        self._call = call
        self._signed_in = signed_in
        self._answers = answers
        self.last_kind = None          # why ready() said no, as an lpc error kind (session.find_offers passes it on)
        self._max_minutes = None

    def call(self, method, path, body=None):
        if self._call:
            return self._call(method, path, body)
        c = _gpu_credentials()
        if c is not None:      # lpc's one place for LogicPacks credentials (release-window/lpc-account.md)
            url = c.api_base.rstrip("/") + "/v1/gpu" + path
            # a GET gives up within QUICK_S (connect CONNECT_S + reads READ_S); the rent (POST /launch) and the stop (POST
            # /launch/<id>/stop) wait long for the answer: cutting the rent short could leave a rented box nobody knows
            # about, and the server's stop bills and destroys the box before it answers. The connect is short for all.
            is_rent = method == "POST" and path == "/launch"
            is_stop = method == "POST" and path.startswith("/launch/") and path.endswith("/stop")
            read = READ_S if method == "GET" else STOP_READ_S if is_stop else LAUNCH_READ_S
            try:
                code, d = pool_http(method, url, body, c.headers() if path != "/prices" else {}, read_timeout=read)
            except ApiDown as e:          # no answer at all (refused, DNS, cut off, too slow): the API is down
                _ANSWERS.update(t=time.time(), ok=False)
                if is_rent and e.sent:    # it went out: nobody knows whether a GPU started
                    raise ApiDown(text=RENT_LOST_TEXT, hint="lpc gpu ls", sent=True) from None
                raise
            if code >= 300:
                kind, lcode = _HTTP_KIND.get(code, ("api_unavailable", 12) if code >= 500 else ("error", 1))
                if code >= 500 or kind == "api_unavailable":     # a 5xx body is the server's business, never shown
                    _ANSWERS.update(t=time.time(), ok=False)
                    raise ApiDown(http=code)
                e = pool_error("LogicPacks GPU: %s" % _server_words(d, code), kind, lcode)
                e.http = code
                raise e
            if not isinstance(d, dict):   # an answer that is not ours (a captive portal, a proxy's page)
                raise ApiDown(http=code)
            return d
        from .. import gpu
        return gpu.api(method, path, body, auth=(path != "/prices"))

    def ready(self):
        self.last_kind = None
        if not (self._signed_in or self._answers):
            c = _gpu_credentials()
            if c is not None:
                if c.route == "credits":
                    return True, ""
                st = c.status() if hasattr(c, "status") else None
                self.last_kind = {"signed_out": "not_signed_in", "offline": "api_unavailable", "no_credits": "limit"}.get(st)
                if c.why:
                    return False, c.why
                if not getattr(c, "signed_in", False):
                    self.last_kind = self.last_kind or "not_signed_in"
                    return False, "not signed in to LogicPacks (lpc login)"
                return False, "LogicPacks credits are not available for GPUs on this account"
        signed = self._signed_in() if self._signed_in else _lp_signed_in()
        if not signed:
            self.last_kind = "not_signed_in"
            return False, "not signed in to LogicPacks (lp login)"
        up = self._answers() if self._answers else logicpacks_api_answers()
        if not up:
            self.last_kind = "api_unavailable"
            return False, GPU_DOWN
        return True, ""

    def max_minutes(self):
        """The longest one pool launch may run (lpd's GET /v1/gpu/config max_minutes); 120 when it does not say."""
        if self._max_minutes is None:
            try:
                n = self.call("GET", "/config").get("max_minutes")
                self._max_minutes = int(n) if isinstance(n, int) and not isinstance(n, bool) and n >= 5 else POOL_MAX_MINUTES
            except Exception:
                self._max_minutes = POOL_MAX_MINUTES
        return self._max_minutes

    def offers(self, gpu, disk_gb=30, limit=5):
        from .. import money
        from ..machine.vastapi import normalize_gpu
        try:
            d = self.call("GET", "/prices")
        except LpError as e:
            if getattr(e, "lpc", None) == "api_unavailable" or str(e) == util.CUT or \
                    str(e).startswith(("cannot reach ", "cannot read the answer")):
                e.unreachable = GPU_DOWN
                e.lp_api = True
            raise
        want = normalize_gpu(gpu) if gpu and gpu not in ("any", "gpu", "cheapest") else None
        out = []
        for r in d.get("models") or []:
            if not r.get("available") or (want and r.get("gpu") != want and normalize_gpu(r.get("gpu", "")) != want):
                continue
            c = money.per_hour(r, "lowest")
            if c is None:
                continue
            out.append(Offer(provider=self.name, id=r["gpu"], gpu=r["gpu"], dph=round(c * money.CREDIT_USD, 4), where="LogicPacks pool",
                             reliability=None, vram_gb=r.get("vram_gb"), disk_gb=disk_gb))
        out.sort(key=lambda o: o["dph"])
        return out[:limit]

    def rent(self, rec, offer, pub, opts):
        from .. import gpu
        want = int(round(float(opts["hours"]) * 60))
        most = self.max_minutes()
        minutes = max(5, min(want, most))       # lpd refuses anything outside 5..max_minutes (400, nothing rented)
        if minutes < want:
            sys.stderr.write("lpc: one LogicPacks pool GPU runs at most %d min; it stops by itself then\n" % minutes)
        body = {"gpu": offer["gpu"], "minutes": minutes, "ssh_key": pub}
        rec.update({"gpu": offer["gpu"], "dph": offer["dph"]})
        records.save(rec)
        d = gpu.send_launch(body, lambda m: sys.stderr.write("lpc: %s\n" % m), call=self.call)
        if not d.get("id"):
            raise LpError("the LogicPacks API started nothing: %s" % (d.get("error") or d.get("message") or "no id"))
        now = util.now()
        rec.update({"provider_id": d["id"], "billing_start": now})
        got = d.get("minutes")
        if isinstance(got, int) and not isinstance(got, bool) and got > 0:      # what lpd agreed to (the balance can pay for less)
            if got < minutes:
                sys.stderr.write("lpc: your GPU credits pay for %d min; it stops by itself then\n" % got)
            rec.update({"deadline": min(int(rec.get("deadline") or now + got * 60), now + got * 60), "max_hours": round(got / 60.0, 3)})
        rate = d.get("dph")
        if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:     # the rate this person pays on the host it got
            rec["dph"] = float(rate)
        records.save(rec)

    def poll(self, rec):
        d = self.call("GET", "/launch/%s" % rec["provider_id"])
        st = d.get("state")
        if st in ("destroyed", "failed"):
            return {"state": "gone", "msg": d.get("end_reason") or st, "conn": None}
        m = SSH_RE.match(d.get("ssh") or "")
        if st == "running" and m:
            return {"state": "running", "msg": "starting ssh", "conn": {"host": m.group(3), "port": int(m.group(1)), "user": m.group(2)}}
        prog = d.get("progress") if isinstance(d.get("progress"), dict) else {}
        return {"state": "loading", "msg": (prog.get("text") or d.get("message") or st or "starting")[:90], "conn": None}

    def gone(self, rec):
        try:
            return self.call("GET", "/launch/%s" % rec["provider_id"]).get("state") in ("destroyed", "failed")
        except LpError as e:
            if getattr(e, "http", None) == 404:
                return True
            raise

    def stop(self, rec):
        if not rec.get("provider_id"):
            return
        def down():
            return ApiDown(text=STOP_DOWN_TEXT % (rec["id"], rec["id"]), hint="lpc gpu stop %s" % rec["id"], sent=True)
        try:
            self.call("POST", "/launch/%s/stop" % rec["provider_id"])
        except ApiDown as e:
            if not e.sent:          # it never reached the API: nothing was stopped
                raise down() from None
            # it went out and the answer did not come back: the server may be stopping it; the polls below tell
        answered = False
        for i in range(STOP_POLLS):
            try:
                if self.gone(rec):
                    return
                answered = True
            except ApiDown:         # one quiet poll is not the end of the stop: ask again
                pass
            if i < STOP_POLLS - 1:
                time.sleep(STOP_POLL_S)
        if not answered:
            raise down()
        raise LpError("%s still runs on the LogicPacks pool after stop; run lpc gpu stop %s again" % (rec["provider_id"], rec["id"]))


def _gpu_credentials():
    """lp.lpc.account.credentials("gpu", prefer="credits") when lpc's account module is there (M14a), else None"""
    try:
        from ..lpc import account
    except ImportError:
        return None
    try:
        return account.credentials("gpu", prefer="credits")
    except Exception:
        return None


def _lp_signed_in():
    try:
        from .. import gpu
        return bool(gpu._signed_in())
    except Exception:
        return False


# ------------------------------------------------------------------ registry
# RunPod, Lambda Cloud, TensorDock and Modal are the lp/gpuprov adapters behind this interface (lp/gpuprov/bridge.py).
ORDER = ("vast", "runpod", "lambda", "tensordock", "modal", "pool")
NAMES = ORDER
_MADE = {}


def get(name):
    name = {"logicpacks": "pool", "lp": "pool", "credits": "pool", "lambdalabs": "lambda", "lambda_cloud": "lambda"}.get(name, name)
    if name not in _MADE:
        cls = {"vast": VastRental, "pool": PoolRental}.get(name)
        if cls:
            _MADE[name] = cls()
        elif name in ORDER:
            from ..gpuprov import bridge
            _MADE[name] = bridge.make(name)
        else:
            raise LpError("unknown GPU provider %r (%s)" % (name, ", ".join(ORDER)), code=2)
    return _MADE[name]


def set_provider(name, p):
    """tests: put a provider with a fake API in place"""
    _MADE[name] = p


def reset():
    _MADE.clear()
    _ANSWERS.clear()


def ready_ones():
    """[(provider, "")] ready to rent, and [(name, why)] for the others"""
    ok, notes = [], []
    for n in ORDER:
        p = get(n)
        r, why = p.ready()
        (ok if r else notes).append((p, why) if r else (p.name, why))
        if not r and getattr(p, "last_kind", None):
            LAST_KINDS[p.name] = p.last_kind
        else:
            LAST_KINDS.pop(p.name, None)
    return ok, notes


LAST_KINDS = {}     # provider name -> why its last ready() said no, as an lpc kind (the pool: not_signed_in, api_unavailable, limit)
