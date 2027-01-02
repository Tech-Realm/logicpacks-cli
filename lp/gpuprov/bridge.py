"""The round-1 GPU adapters (RunPod, Lambda Cloud, TensorDock, Modal) as M5 RentalProviders (lp.gpurent.providers).

    from lp.gpuprov import bridge
    p = bridge.make("runpod")           # an lp.gpurent.providers.RentalProvider; providers.get("runpod") returns this
    bridge.NAMES                        # ("runpod", "lambda", "tensordock", "modal")
    bridge.reap(recs, check_gone=False) # local deadline stop for these providers (lpc gpu and lp machine's reaper call it)

What the bridge adds on top of each adapter (lp/gpuprov/<adapter>.py keeps the provider logic):
  * the key: env first (RUNPOD_API_KEY, LAMBDA_API_KEY, TENSORDOCK_API_KEY), else the local vault (lpc connect <name>).
    A vault key never enters this process: the adapter gets the placeholder and talks through keyd's proxy (like Vast).
    Modal keeps its own token (~/.modal.toml, modal token new); nothing is read here.
  * records: save=records.save, load, known ids and the owner id come from lp.machine.store (the ledger lpc gpu uses).
  * errors: every failure is an LpError in M5's code space (2 usage, 3 forbidden, 4 limit, 5 missing key, 12 network),
    each adapter's "no free GPU" is M5's providers.OfferTaken (so session tries the next offer), an unexpected exception is a
    plain LpError, never a traceback.
  * a rent that may have happened (RunPod RentUnknown, TensorDock MaybeRented): the provider is asked once more (adopt);
    when the box is found the rent carries on, else the error says plainly that it may bill and how to find it.
  * wording: idle_stop is False for RunPod, Lambda and TensorDock (no idle auto-stop on the box); stop_text() is what
    session shows instead of "auto-stop after N min idle".
  * deadline: reap() stops a rental of these providers once it is past its deadline, from this computer.
No real provider is called by the tests (fake servers on 127.0.0.1); stdlib only.
"""
import importlib
import os
import time
import urllib.request

from .. import util
from ..util import LpError
from ..gpurent.providers import OfferTaken, Offer, RentalProvider

# M5's LpError codes (lp/lpc/cmd_gpu.py _MAP turns them into lpc exit names)
USAGE, FORBIDDEN, LIMIT, NO_KEY, NOT_FOUND, NETWORK = 2, 3, 4, 5, 6, 12

SPECS = {
    "runpod": {"module": "runpod", "cls": "RunPodRental", "title": "RunPod (your key)", "env": ("RUNPOD_API_KEY",),
               "hosts": ["api.runpod.io"], "url": "https://www.runpod.io/console/user/settings",
               "check": "https://api.runpod.io/graphql", "idle_stop": False,
               "stop_text": "RunPod has no idle auto-stop; the pod stops itself at %(at)s (%(hours)g h)%(idle)s"},
    "lambda": {"module": "lambda_cloud", "cls": "LambdaRental", "title": "Lambda Cloud (your key)", "env": ("LAMBDA_API_KEY",),
               "hosts": ["cloud.lambda.ai"], "url": "https://cloud.lambda.ai/api-keys",
               "check": "https://cloud.lambda.ai/api/v1/instance-types", "idle_stop": False,
               "stop_text": "Lambda has no auto-stop on the box: past %(at)s (%(hours)g h) lpc stops it the next time lpc gpu "
                            "or lp machine's reaper runs on this computer, and it bills until then%(idle)s"},
    "tensordock": {"module": "tensordock", "cls": "TensorDockRental", "title": "TensorDock (your key)",
                   "env": ("TENSORDOCK_API_KEY", "TENSORDOCK_API_TOKEN"), "hosts": ["dashboard.tensordock.com"],
                   "url": "https://dashboard.tensordock.com/api", "check": "https://dashboard.tensordock.com/api/v2/hostnodes",
                   "idle_stop": False,
                   "stop_text": "TensorDock has no idle auto-stop: the VM powers itself off at %(at)s (%(hours)g h; not yet "
                                "proven to end TensorDock's bill) and lpc deletes it the next time lpc gpu runs here%(idle)s"},
    "modal": {"module": "modal_sbx", "cls": "ModalSandboxRental", "title": "Modal (your token)", "env": (), "hosts": [],
              "url": "https://modal.com/settings/tokens", "idle_stop": True, "stop_text": None},
}
NAMES = tuple(SPECS)
KEYED = tuple(n for n in NAMES if SPECS[n]["env"])


def _key_help(name):
    s = SPECS[name]
    return ("no %s key yet: lpc connect %s (stored in your local vault, never printed), or set %s"
            % (s["title"].split(" (")[0], name, s["env"][0]))


# ------------------------------------------------------------------ keys
class VaultKey:
    """key getter for an adapter: env value, else the vault placeholder. urlopen() sends a placeholder through keyd's
    proxy (keyd puts the real key into the Authorization header on the provider's host only)."""

    def __init__(self, name):
        self.name = name
        self.env = SPECS[name]["env"]
        self.vault_name = self.env[0]
        self.via = None
        self._opener = None
        self._close = None

    def placeholder(self):
        try:
            from .. import vault
            m = vault.Vault().meta().get(self.vault_name) or {}
        except Exception:
            return None
        return m.get("placeholder") or None

    def __call__(self):
        for n in self.env:
            v = (os.environ.get(n) or "").strip()
            if v:
                self.via = "env"
                return v
        ph = self.placeholder()
        self.via = "vault" if ph else None
        return ph

    def urlopen(self, req, timeout=None):
        if self.via != "vault":
            return urllib.request.urlopen(req, timeout=timeout)
        return self.opener().open(req, timeout=timeout)

    def opener(self):
        if self._opener is None:
            import ssl
            from .. import ca, keyd
            info = keyd.ensure_running()
            sess = keyd.control("/_lp/session", {"keys": [self.vault_name], "pack": "compute/machine"})["session"]
            proxy = "http://lp:%s@127.0.0.1:%d" % (sess, info["proxy_port"])
            ctx = ssl.create_default_context(cafile=ca.ca_pem_path())
            self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}),
                                                       urllib.request.HTTPSHandler(context=ctx))

            def close():
                try:
                    keyd.control("/_lp/session", {"session": sess}, method="DELETE")
                except Exception:
                    pass
            self._close = close
        return self._opener

    def close(self):
        if self._close:
            self._close()
        self._close = self._opener = None


def key_present(name):
    """a key for this provider is in env or the vault (cheap: no network, no keyd)"""
    return bool(SPECS.get(name, {}).get("env")) and bool(VaultKey(name)())


# ------------------------------------------------------------------ records (lp.machine.store, the ledger lpc gpu uses)
def _save(rec):
    from ..gpurent import records
    rec.setdefault("image", records.IMAGE)
    rec.setdefault("lpc", True)
    records.save(rec)


def _load(mid):
    from ..machine import store
    try:
        r = store.load(mid)
    except LpError:
        return None
    return r if isinstance(r, dict) and r.get("id") == mid else None


def _owner():
    from ..machine import store
    return store.owner_id()


def _known():
    from ..machine import store
    return {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}


def _log(ev):
    try:
        from ..machine import store
        store.log_event(ev)
    except Exception:
        pass


def _policy(dph, max_price, hours):
    from ..machine import policy
    return policy.check_rent(dph, max_price, hours, credit=None)


def build_inner(name, key=None, base=None, save=None, load=None, known=None, owner=None, log=None, **kw):
    """the adapter itself, wired to lpc's records (lp.machine.store) and key store. save/load/known/owner/log are the same
    hooks under every adapter's own parameter names; tests pass fakes, kw goes to the adapter as is (sleep=, clock=, ...)."""
    s = SPECS[name]
    mod = importlib.import_module("lp.gpuprov." + s["module"])
    cls = getattr(mod, s["cls"])
    save, load, known = save or _save, load or _load, known or _known
    owner, log = owner or _owner, log or _log
    if name == "modal":
        args = dict(owner_id=owner, known_ids=known, save=save, load=load, log_event=log)
    elif name == "lambda":
        args = dict(key=key, base=base, save=save, known_ids=known, owner=owner, log=log, policy_check=_policy,
                    connect_hint="lpc connect lambda", offer_taken=OfferTaken)
    else:
        args = dict(key=key, base=base, save=save, known_ids=known, owner_id=owner, load=load)
    args.update(kw)
    return cls(**args)


# ------------------------------------------------------------------ errors
def _text(e):
    return util.term_safe(str(e) or type(e).__name__)


def m5_code(name, e):
    """an adapter's LpError code -> M5's code space"""
    c = getattr(e, "code", 1) or 1
    low = str(e).lower()
    if "above your max" in low or "above --max-price" in low or type(e).__name__ == "SpendRefused":
        return LIMIT
    if name == "runpod":
        return {2: USAGE, 7: LIMIT, 9: NO_KEY, 12: NETWORK, 13: FORBIDDEN}.get(c, 1)
    if name == "tensordock":
        if c == 2 and "no tensordock key" in low:
            return NO_KEY
        return {2: USAGE, 3: FORBIDDEN, 4: NETWORK}.get(c, 1)
    if name == "lambda":
        if "no lambda cloud key" in low:
            return NO_KEY
        if getattr(e, "http", None) in (401, 403):
            return FORBIDDEN
        if "does not answer" in low or "not json" in low or (getattr(e, "http", None) or 0) >= 500:
            return NETWORK
        return {2: USAGE, 4: LIMIT}.get(c, 1)
    if name == "modal":
        if type(e).__name__ == "ModalDown" or "did not answer" in low:
            return NETWORK
        return {2: USAGE}.get(c, 1)
    return c


_NET_WHY = (("refused", "connection refused"), ("timed out", "timed out"), ("timeout", "timed out"), ("reset", "connection reset"),
            ("name or service", "name not found"), ("nodename", "name not found"), ("no route", "no route to host"),
            ("unreachable", "network unreachable"))


def _tag(e):
    """what lp/gpurent/session.find_offers and lp/lpc/cmd_gpu read besides the code: a provider that did not answer carries
    e.unreachable (a plain reason, never an errno or an address: prices/rent then exit 12 "nothing was rented" instead of a
    generic 1 with "[Errno 111]" in it), a refused key carries e.lpc = "forbidden" (exit 13)"""
    if e.code == NETWORK:
        if not getattr(e, "unreachable", None):
            low = str(e).lower()
            e.unreachable = next((why for w, why in _NET_WHY if w in low), "no answer")
        e.lpc = getattr(e, "lpc", None) or "network"
    elif e.code == FORBIDDEN:
        e.lpc = getattr(e, "lpc", None) or "forbidden"


def _m5_error(name, e, title):
    """any exception from an adapter -> an LpError in M5's space (OfferTaken stays OfferTaken: M5's class)"""
    if isinstance(e, OfferTaken):
        return e
    if getattr(e, "offer_taken", False) or type(e).__name__ == "OfferTaken":
        out = OfferTaken(_text(e))
        out.code = 1
        return out
    if isinstance(e, LpError):
        if not getattr(e, "_m5", False):
            e.code = m5_code(name, e)
            e._m5 = True
        _tag(e)
        return e
    out = LpError("%s answered something lpc did not expect (%s: %s)" % (title, type(e).__name__, _text(e)[:160]), code=1)
    out._m5 = True
    return out


# ------------------------------------------------------------------ the provider
class Bridged(RentalProvider):
    """An adapter from lp/gpuprov behind M5's RentalProvider methods (see the module docstring)."""

    def __init__(self, name, inner=None, key=None, save=None, load=None, log=None):
        self._save, self._load, self._log = save or _save, load or _load, log or _log
        self.name = name
        self.spec = SPECS[name]
        self.title = self.spec["title"]
        self.idle_stop = bool(self.spec["idle_stop"])
        self._key = key if key is not None else (VaultKey(name) if self.spec["env"] else None)
        if inner is None:
            inner = build_inner(name, key=self._key, save=self._save, load=self._load, log=self._log)
        if self._key is not None and hasattr(self._key, "urlopen") and hasattr(type(inner), "urlopen"):
            inner.urlopen = self._key.urlopen
        self.inner = inner

    def __repr__(self):
        return "<bridged %s>" % self.name

    def _call(self, fn, *a):
        try:
            return fn(*a)
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            err = _m5_error(self.name, e, self.title)
            if err is e:
                raise
            raise err from e

    # -------------------------------------------------------- RentalProvider
    def ready(self):
        try:
            ok, why = self.inner.ready()
        except Exception as e:
            return False, "%s: %s" % (self.title, _text(e)[:200])
        if ok:
            return True, ""
        if self.spec["env"] and not self._has_key():
            return False, _key_help(self.name)
        why = util.term_safe(why or "not configured")
        if self.name == "modal" and "modal token new" in why:
            why += " (log in to Modal once; the token stays in Modal's own config and lpc never reads it)"
        return False, why

    def _has_key(self):
        try:
            return bool(self._key and self._key())
        except Exception:
            return False

    def offers(self, gpu, disk_gb=30, limit=5):
        rows = self._call(self.inner.offers, gpu, disk_gb, limit)
        out = []
        for o in rows or []:
            if not isinstance(o, dict) or not o.get("id") or not isinstance(o.get("dph"), (int, float)) or o["dph"] <= 0:
                continue
            o = Offer(o)
            o["provider"] = self.name
            out.append(o)
        out.sort(key=lambda o: o["dph"])
        return out[:limit] if limit else out

    def rent(self, rec, offer, pub, opts):
        try:
            self.inner.rent(rec, offer, pub, opts)
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            if type(e).__name__ not in ("RentUnknown", "MaybeRented"):
                err = _m5_error(self.name, e, self.title)
                if err is e:
                    raise
                raise err from e
            found = self._find_after_unknown(rec)
            if not found:
                raise LpError("%s did not confirm the rental and lpc cannot find the box yet: it MAY bill. "
                              "Run lpc gpu ls in a minute (it finds it), then lpc gpu stop <id>. (%s)"
                              % (self.title, _text(e)[:240]), code=NETWORK) from e
            rec.update(found)
        if not rec.get("provider_id"):
            raise LpError("%s started nothing (no box id came back): nothing was rented" % self.title)
        rec["provider"] = self.name
        rec.setdefault("billing_start", util.now())
        self._save(rec)
        store_log = {"event": "rent", "id": rec["id"], "provider": self.name, "provider_id": rec["provider_id"],
                     "gpu": rec.get("gpu"), "dph": rec.get("dph"), "deadline": rec.get("deadline"), "via": "lpc gpu"}
        if self.name in ("runpod", "tensordock"):     # Lambda and Modal write their own rent event
            self._log(store_log)

    def _find_after_unknown(self, rec):
        try:
            self.inner.adopt()
        except Exception:
            return None
        r = self._load(rec["id"])
        if r and r.get("provider_id"):
            return {k: r[k] for k in ("provider_id", "billing_start", "dph", "label", "gpu") if r.get(k) is not None}
        return None

    def poll(self, rec):
        st = self._call(self.inner.poll, rec)
        if not isinstance(st, dict) or st.get("state") not in ("loading", "running", "gone"):
            return {"state": "loading", "msg": "%s answered an unknown state" % self.name, "conn": None}
        st.setdefault("msg", "")
        st["msg"] = util.term_safe(str(st.get("msg") or ""))[:120]
        if st["state"] == "running" and not st.get("conn"):
            st["state"] = "loading"
        return st

    def after_ssh(self, rec, run):
        self._call(self.inner.after_ssh, rec, run)

    def stop(self, rec):
        if not rec.get("provider_id"):
            return
        self._call(self.inner.stop, rec)

    def gone(self, rec):
        if not rec.get("provider_id"):
            return True
        return bool(self._call(self.inner.gone, rec))

    def adopt(self):
        try:
            notes = self.inner.adopt()
        except Exception as e:
            return ["%s adopt failed: %s" % (self.name, _text(e)[:160])]
        return [util.term_safe(str(n)) for n in (notes or [])]

    # -------------------------------------------------------- wording for session
    def stop_text(self, idle_minutes, at, hours):
        """replaces session's "auto-stop after N min idle ..." when the box has no idle auto-stop"""
        t = self.spec.get("stop_text")
        if not t:
            return None
        idle = ("; --idle %d is not available here" % idle_minutes) if idle_minutes else ""
        return t % {"at": at, "hours": hours, "idle": idle}


def verify_key(name, value):
    """asks the provider whether this key works (for lpc connect): returns None, or raises LpError (3 refused, 12 down)"""
    probe = build_inner(name, key=lambda: value, save=lambda rec: None)
    try:
        if name == "runpod":
            ok, why = probe.verify()
            if not ok:
                raise LpError(why, code=13)
        elif name == "lambda":
            probe._data("GET", "/instance-types", dict)
        elif name == "tensordock":
            probe.hostnodes()
        else:
            raise LpError("%s has no key to check" % name, code=2)
    except Exception as e:
        err = _m5_error(name, e, SPECS[name]["title"])
        if err is e:
            raise
        raise err from e


def make(name, inner=None, key=None, **hooks):
    """hooks: save=, load=, log= (default lp.machine.store, the records lpc gpu uses)"""
    if name not in SPECS:
        raise LpError("unknown GPU provider %r (%s)" % (name, ", ".join(NAMES)), code=USAGE)
    return Bridged(name, inner=inner, key=key, **hooks)


# ------------------------------------------------------------------ deadline (no box guard on these providers)
DEADLINE_SLACK = 120


def reap(recs=None, check_gone=False, get=None):
    """Stop rentals of these providers that are past their deadline (this computer keeps the deadline for boxes that have
    no guard of their own). check_gone: also ask the provider whether each live rental still exists and mark the ended ones.
    Returns notes. Never raises."""
    from ..gpurent import providers, records
    get = get or providers.get
    if recs is None:
        recs = [r for r in records.live() if r.get("provider") in SPECS]
    notes = []
    now = util.now()
    for r in recs:
        if r.get("provider") not in SPECS or r.get("state") == "destroyed":
            continue
        try:
            p = get(r["provider"])
            if not r.get("provider_id"):
                if r.get("state") == "creating" and now - int(r.get("created") or now) > 1800:
                    records.mark_ended(r, "never rented (no box id after 30 min)")
                    notes.append("%s was never rented" % r["id"])
                continue
            if r.get("deadline") and now > int(r["deadline"]) + DEADLINE_SLACK:
                p.stop(r)
                records.mark_ended(r, "past its deadline (max %s h): stopped by lpc" % r.get("max_hours"))
                notes.append("stopped %s (%s %s): past its deadline" % (r["id"], r["provider"], r["provider_id"]))
                continue
            if check_gone and p.gone(r):
                records.mark_ended(r, "ended by %s or its own deadline stop" % r["provider"])
                notes.append("%s has ended on its own (deadline or the provider)" % r["id"])
        except Exception as e:
            notes.append("COULD NOT check/stop %s (%s): %s" % (r.get("id"), r.get("provider"), _text(e)[:160]))
    return notes


def main(argv=None):
    """python -m lp.gpuprov.bridge [--json]: which bridged providers are ready here (read-only, no network)"""
    import json
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    rows = []
    for n in NAMES:
        t0 = time.time()
        ok, why = make(n).ready()
        rows.append({"provider": n, "ready": ok, "why": why, "ms": round((time.time() - t0) * 1000, 1)})
    if "--json" in argv:
        print(json.dumps({"providers": rows}))
    else:
        for r in rows:
            print("%-11s %s" % (r["provider"], "ready" if r["ready"] else r["why"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
