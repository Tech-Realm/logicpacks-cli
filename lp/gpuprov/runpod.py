"""RunPod GPU rental with the user's own RunPod key, duck-typed to lp.gpurent.providers.RentalProvider.

    p = RunPodRental()                 # key from env RUNPOD_API_KEY; M5 passes key=<getter> (vault placeholder through keyd)
    p.ready()                          -> (True, "") or (False, how to add the key)
    p.offers("RTX4090", disk_gb=30)    -> [offer], cheapest first; offer["dph"] is $/h all-in (GPU + container disk)
    p.rent(rec, offer, pub, opts)      -> deploys an on-demand pod (ssh on exposed TCP 22, PUBLIC_KEY=pub); sets rec["provider_id"]
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)              -> starts a deadline auto-stop on the pod (it terminates itself at rec["deadline"])
    p.stop(rec)                        -> terminates; returns only once RunPod no longer lists the pod (raises otherwise)
    p.gone(rec)                        -> True when RunPod no longer has it
    p.adopt()                          -> notes; finds pods this computer rented (name lpc-<owner id>-...) that no record knows

The key goes only into the Authorization header (never a URL), and every error text is scrubbed of it before it is raised.
API base: env LP_GPUPROV_RUNPOD_BASE (tests point it at a fake server), default https://api.runpod.io (GraphQL at /graphql).
Read-only CLI for agents and checks:  python -m lp.gpuprov.runpod ready|offers [GPU] [--disk GB] [--limit N] [--offline] [--json]
Exit codes follow lp/lpc/out.py EXIT: 0 ok, 1 error, 2 usage, 7 limit (above max price), 9 missing_dependency (no RunPod key),
12 network (RunPod down or answered nonsense), 13 forbidden (RunPod refused the key). In --json mode even a usage error is one JSON object.

HANDOFF for M5 (lp/gpurent), what differs from Vast:
  * No idle auto-stop: RunPodRental.idle_stop is False. after_ssh only arms a hard deadline (rec["guard"] = "deadline"),
    so session text must not say "stops itself after N min idle" for RunPod; say "stops at <deadline>". The deadline guard
    is a sleep inside the container: if RunPod restarts the container it is lost. The deadline is also in the pod name
    (-d<unix time>), so the local deadline check in M5 must stay on for RunPod.
  * rent() never leaves a started pod without a provider_id when it can help it: if the deploy call fails in a way that is not
    "no GPU free" (timeout, HTTP 5xx), it looks the pod up by name and, when found, carries on as a normal rent. When it
    cannot tell, it raises RentUnknown (an LpError, code 12): the pod MAY bill; adopt() finds it later and revives the record
    (adopt merges into the existing record even when M5 marked it "never rented").
  * poll() never reports "gone" for a pod RunPod still has: an EXITED pod (after ready) is terminated first, and only when
    RunPod accepted that is "gone" returned; otherwise it stays "loading" with a msg telling the user to run lpc gpu stop.
  * All provider text in msg and in errors is passed through util.term_safe and scrubbed of the key.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

from ..util import LpError, scrub_keys, term_safe

DEFAULT_BASE = "https://api.runpod.io"
DISK_USD_PER_GB_MONTH = 0.10        # RunPod container disk while the pod runs
HOURS_PER_MONTH = 730.0
IMAGES = {
    "pytorch": "runpod/pytorch:2.4.0-py3.11-cuda12.4.1-devel-ubuntu22.04",
    "base": "runpod/base:0.6.2-cuda12.4.1",
}
NAME_RE = re.compile(r"^lpc-([0-9a-f]{12})-(.+?)(?:-d(\d{9,11}))?$")
TAKEN_HINTS = ("no longer any instances available", "no instances", "not enough", "not available", "out of stock",
               "could not find any pods")
KEY_HELP = ("no RunPod key yet: lpc connect runpod (stored in your local vault, never printed), "
            "or set RUNPOD_API_KEY (runpod.io > Settings > API Keys)")


# lp/lpc/out.py EXIT codes (numbers only: this module must import without lp.lpc)
EXIT_USAGE, EXIT_LIMIT, EXIT_NO_KEY, EXIT_NETWORK, EXIT_FORBIDDEN = 2, 7, 9, 12, 13


class OfferTaken(LpError):
    """RunPod has no free GPU of that type right now: nothing was rented, try the next offer"""


class RentUnknown(LpError):
    """the deploy call failed and RunPod could not be asked whether a pod started: it MAY bill (adopt finds it)"""


def norm_gpu(s):
    """'NVIDIA GeForce RTX 4090' / 'rtx 4090' / 'RTX4090' / '4090' -> 'rtx4090'; 'H100' -> 'h100'"""
    s = re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    for w in ("nvidia", "geforce", "tesla"):
        s = s.replace(w, "")
    if s.isdigit() and len(s) == 4:
        s = "rtx" + s
    return s


_ANY = ("", "any", "gpu", "cheapest")
_MEM_AFTER = re.compile(r"^\d+gb")   # 'a100' + '80gbpcie': a memory size after the model, not another model number


def _names(gtype):
    if not isinstance(gtype, dict):
        return []
    return [_unrtx(norm_gpu(x)) for x in (gtype.get("id"), gtype.get("displayName")) if x]


def gpu_matches(want, gtype, exact=False):
    """does RunPod GPU type `gtype` (dict with id/displayName) fit what the user typed? 'H100' fits every H100 variant,
    'A100' fits 'NVIDIA A100 80GB PCIe' but not 'A1000', 'any'/'cheapest'/'' fit all. exact=True: the same model only."""
    w = norm_gpu(want)
    if w in _ANY:
        return True
    w = _unrtx(w)                     # 'A6000' fits 'RTX A6000', 'rtx 4090' fits '4090'
    for n in _names(gtype):
        if n == w:
            return True
        if not exact and n.startswith(w):
            rest = n[len(w):]
            if not rest[0].isdigit() or _MEM_AFTER.match(rest):
                return True
    return False


def _unrtx(s):
    return s[3:] if s.startswith("rtx") and len(s) > 3 else s


def pick_types(want, gtypes):
    """the GPU types that fit what the user typed; when one is that exact model ('L40', '3090'), only the exact ones
    (so 'L40' is not also an L40S and '3090' not a 3090 Ti). Types without an id are skipped."""
    ok = [g for g in (gtypes or []) if isinstance(g, dict) and g.get("id")]
    exact = [g for g in ok if norm_gpu(want) not in _ANY and gpu_matches(want, g, exact=True)]
    return exact or [g for g in ok if gpu_matches(want, g)]


def gpu_ids(want, gtypes):
    """RunPod GPU type ids for what the user typed"""
    return [g["id"] for g in pick_types(want, gtypes)]


def _num(v, cast=float, default=0):
    try:
        return cast(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _env_key():
    return os.environ.get("RUNPOD_API_KEY") or None


def _owner_id():
    try:
        from ..machine import store
        return store.owner_id()
    except Exception:
        pass
    import secrets
    home = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    p = os.path.join(home, "gpuprov-owner-id")
    try:
        with open(p, encoding="ascii") as f:
            v = f.read().strip()
        if re.fullmatch(r"[0-9a-f]{12}", v):
            return v
    except OSError:
        pass
    v = secrets.token_hex(6)
    os.makedirs(home, exist_ok=True)
    with open(p, "w", encoding="ascii") as f:
        f.write(v)
    return v


def _load_rec(mid):
    """the record with exactly this id, or None"""
    try:
        from ..machine import store
        rec = store.load(mid)
        return rec if isinstance(rec, dict) and rec.get("id") == mid else None
    except Exception:
        return None


def _known_ids():
    try:
        from ..machine import store
        return {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}
    except Exception:
        return set()


Q_GPU_TYPES = "query GpuTypes { gpuTypes { id displayName memoryInGb secureCloud communityCloud securePrice communityPrice } }"
Q_DEPLOY = ("mutation Deploy($input: PodFindAndDeployOnDemandInput) { podFindAndDeployOnDemand(input: $input) "
            "{ id name desiredStatus imageName costPerHr machineId } }")
Q_POD = ("query Pod($input: PodFilter) { pod(input: $input) { id name desiredStatus costPerHr "
         "runtime { uptimeInSeconds ports { ip isIpPublic privatePort publicPort type } } } }")
Q_PODS = "query Pods { myself { pods { id name desiredStatus costPerHr gpuCount runtime { uptimeInSeconds } } } }"
Q_TERMINATE = "mutation Terminate($input: PodTerminateInput!) { podTerminate(input: $input) }"

# Started over ssh once the pod answers: the pod terminates itself at the deadline even if this computer is off.
# RunPod puts RUNPOD_POD_ID and a pod-scoped RUNPOD_API_KEY into the container (exported to /etc/rp_environment).
DEADLINE_GUARD = r"""[ -f /etc/rp_environment ] && . /etc/rp_environment
mkdir -p /root/.lpc && cat > /root/.lpc/deadline.sh <<'LPCEOF'
#!/bin/sh
[ -f /etc/rp_environment ] && . /etc/rp_environment
sleep "$1"
pid="$RUNPOD_POD_ID"
if command -v runpodctl >/dev/null 2>&1; then runpodctl remove pod "$pid" && exit 0; fi
curl -s -H "Authorization: Bearer $RUNPOD_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"query\":\"mutation{podTerminate(input:{podId:\\\"$pid\\\"})}\"}" https://api.runpod.io/graphql
LPCEOF
if [ -n "$RUNPOD_POD_ID" ] && { command -v runpodctl || { command -v curl && [ -n "$RUNPOD_API_KEY" ]; }; } >/dev/null 2>&1; then
  nohup sh /root/.lpc/deadline.sh SECS >/dev/null 2>&1 &
  echo guard-ok
else
  echo guard-missing
fi"""


class RunPodRental:
    name = "runpod"
    title = "RunPod (your key)"
    idle_stop = False                 # only a hard deadline (rec["guard"] == "deadline"); see HANDOFF above
    urlopen = None                    # lp.gpuprov.bridge sets keyd's proxy opener for a vault key (placeholder)

    def __init__(self, key=None, base=None, owner_id=None, known_ids=None, save=None, load=None, timeout=20.0,
                 stop_tries=24, stop_interval=5.0, clock=time.time, sleep=time.sleep):
        """key: getter returning the key or None (default env RUNPOD_API_KEY); owner_id: getter for this computer's ledger id;
        known_ids: getter for provider ids the records already know; save(rec): persists a record (M5 passes records.save);
        load(mid): the record with that id or None (default lp.machine.store)."""
        self._key = key or _env_key
        self._base = base
        self._owner = owner_id or _owner_id
        self._known = known_ids or _known_ids
        self._save = save or (lambda rec: None)
        self._load = load or _load_rec
        self.timeout = timeout
        self.stop_tries = stop_tries
        self.stop_interval = stop_interval
        self._clock = clock
        self._sleep = sleep
        self.adopted = []

    # ------------------------------------------------------------ http
    @property
    def base(self):
        return (self._base or os.environ.get("LP_GPUPROV_RUNPOD_BASE") or DEFAULT_BASE).rstrip("/")

    def _scrub(self, text, key):
        """provider text made safe to print: no key (whole, pieces or masked), no escape/control characters"""
        s = term_safe(text)
        if key:
            s = s.replace(key, "***")
        return scrub_keys(s, key)[:300]

    def gql(self, query, variables=None):
        key = self._key()
        if not key:
            raise LpError(KEY_HELP, code=EXIT_NO_KEY)
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        req = urllib.request.Request(self.base + "/graphql", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                                              "User-Agent": "lpc-gpuprov"})
        try:
            with (self.urlopen or urllib.request.urlopen)(req, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            if e.code in (401, 403):
                raise LpError("RunPod refused the key (HTTP %d): check it at runpod.io > Settings > API Keys, then lpc connect runpod"
                              % e.code, code=EXIT_FORBIDDEN)
            raise LpError("RunPod answered HTTP %d: %s" % (e.code, self._scrub(detail, key)), code=EXIT_NETWORK)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise LpError("RunPod does not answer (%s)" % self._scrub(getattr(e, "reason", e), key), code=EXIT_NETWORK)
        try:
            d = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise LpError("RunPod answered something that is not JSON", code=EXIT_NETWORK)
        if not isinstance(d, dict):
            raise LpError("RunPod answered JSON of an unexpected shape", code=EXIT_NETWORK)
        errs = d.get("errors")
        if errs:
            if not isinstance(errs, list):
                errs = [errs]                 # a string would otherwise be joined one character at a time
            msg = "; ".join(str(x.get("message", x)) if isinstance(x, dict) else str(x) for x in errs)
            raise LpError("RunPod: %s" % self._scrub(msg, key), code=EXIT_NETWORK)
        data = d.get("data")
        return data if isinstance(data, dict) else {}

    def _list(self, data, *path):
        """data[path...] as a list of dicts ([] for anything else)"""
        for k in path:
            data = data.get(k) if isinstance(data, dict) else None
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    # ------------------------------------------------------------ interface
    def ready(self):
        try:
            k = self._key()
        except Exception:
            k = None
        if not k:
            return False, KEY_HELP
        return True, ""

    def verify(self):
        """asks RunPod whether the key works: (True, "") or (False, why); raises LpError when RunPod does not answer"""
        ok, why = self.ready()
        if not ok:
            return ok, why
        try:
            self.gql("query Me { myself { id } }")
        except LpError as e:
            if e.code == EXIT_FORBIDDEN:
                return False, str(e)
            raise
        return True, ""

    def gpu_types(self):
        return self._list(self.gql(Q_GPU_TYPES), "gpuTypes")

    def offers(self, gpu, disk_gb=30, limit=5):
        disk_gb = int(disk_gb or 30)
        disk_dph = disk_gb * DISK_USD_PER_GB_MONTH / HOURS_PER_MONTH
        out = []
        for g in pick_types(gpu, self.gpu_types()):
            for cloud, avail, price in (("SECURE", g.get("secureCloud"), g.get("securePrice")),
                                        ("COMMUNITY", g.get("communityCloud"), g.get("communityPrice"))):
                price = _num(price or 0, float, 0.0)
                if not avail or price <= 0:
                    continue
                out.append({"provider": self.name, "id": "%s@%s" % (g["id"], cloud), "gpu": term_safe(g.get("displayName") or g["id"]),
                            "gpus": 1, "dph": round(price + disk_dph, 4), "region": "%s cloud" % cloud.lower(),
                            "where": "RunPod %s cloud" % cloud.lower(), "disk_gb": disk_gb, "vram_gb": _num(g.get("memoryInGb"), int, None),
                            "gpu_type_id": g["id"], "cloud": cloud, "reliability": None})
        out.sort(key=lambda o: (o["dph"], str(o["id"])))
        return out[:max(0, int(limit))] if limit else out

    def pod_name(self, rec):
        name = "lpc-%s-%s" % (self._owner(), rec["id"])
        if rec.get("deadline"):
            name += "-d%d" % int(rec["deadline"])
        return name

    def rent(self, rec, offer, pub, opts):
        opts = opts or {}
        maxp = opts.get("max_price")
        if maxp is not None and float(offer["dph"]) > float(maxp):
            raise LpError("%s costs $%.3f/h, above your max of $%.3f/h: nothing was rented" % (offer["gpu"], offer["dph"], float(maxp)),
                          code=EXIT_LIMIT)
        gtype, _, cloud = str(offer["id"]).partition("@")
        gtype = offer.get("gpu_type_id") or gtype
        cloud = offer.get("cloud") or cloud or "ALL"
        image = IMAGES.get(opts.get("image") or "pytorch", opts.get("image"))
        rec.update({"gpu": offer["gpu"], "dph": offer["dph"], "offer_id": offer["id"], "geo": offer.get("where"),
                    "disk_gb": offer.get("disk_gb"), "provider": self.name})
        rec["label"] = self.pod_name(rec)
        self._save(rec)
        inp = {"cloudType": cloud, "gpuCount": int(offer.get("gpus") or 1), "gpuTypeId": gtype, "name": rec["label"],
               "imageName": image, "containerDiskInGb": int(offer.get("disk_gb") or 30), "volumeInGb": 0,
               "ports": "22/tcp", "startSsh": True, "supportPublicIp": True,
               "env": [{"key": "PUBLIC_KEY", "value": pub}, {"key": "LP_MACHINE_ID", "value": rec["id"]}]}
        try:
            pod = self.gql(Q_DEPLOY, {"input": inp}).get("podFindAndDeployOnDemand")
        except LpError as e:
            if any(h in str(e).lower() for h in TAKEN_HINTS):
                raise OfferTaken("no %s free on RunPod %s cloud right now: nothing was rented" % (offer["gpu"], cloud.lower()))
            if e.code in (EXIT_FORBIDDEN, EXIT_NO_KEY):
                raise
            pod = self._find_by_name(rec["label"], e)    # timeout / 5xx: RunPod may have started it anyway
        if not isinstance(pod, dict) or not pod.get("id"):
            raise OfferTaken("RunPod started nothing for %s: nothing was rented" % offer["gpu"])
        rec.update({"provider_id": str(pod["id"]), "billing_start": int(self._clock()), "image_ref": image})
        if _num(pod.get("costPerHr"), float, 0) > 0:
            rec["gpu_dph"] = round(float(pod["costPerHr"]), 4)     # RunPod's GPU price; rec["dph"] stays all-in
        self._save(rec)

    def _find_by_name(self, label, err):
        """after a failed deploy call: the pod RunPod started under `label` anyway, or re-raise / RentUnknown"""
        try:
            pods = self._list(self.gql(Q_PODS), "myself", "pods")
        except LpError as e2:
            raise RentUnknown("RunPod did not confirm the rental (%s) and cannot be asked whether it started (%s). "
                              "It MAY bill: run lpc gpu ls in a minute (it finds and adopts it), then lpc gpu stop it"
                              % (str(err)[:120], str(e2)[:80]), code=EXIT_NETWORK)
        for p in pods:
            if p.get("name") == label and p.get("id") and p.get("desiredStatus") != "TERMINATED":
                return p
        raise err

    def _pod(self, pid):
        try:
            return self.gql(Q_POD, {"input": {"podId": pid}}).get("pod")
        except LpError as e:
            if "not found" in str(e).lower():
                return None
            raise

    def poll(self, rec):
        pod = self._pod(rec["provider_id"])
        if not isinstance(pod, dict) or pod.get("desiredStatus") == "TERMINATED":
            return {"state": "gone", "msg": "RunPod no longer lists it", "conn": None}
        st = term_safe(pod.get("desiredStatus") or "CREATED")[:40]
        if st == "EXITED":
            if not rec.get("ready_at"):
                return {"state": "loading", "msg": "container exited, RunPod restarts it", "conn": None}
            # the pod still exists (and bills its disk): only report "gone" once RunPod has taken the terminate
            try:
                self.gql(Q_TERMINATE, {"input": {"podId": rec["provider_id"]}})
            except LpError as e:
                return {"state": "loading", "conn": None,
                        "msg": "container exited and could not be terminated (%s): run lpc gpu stop %s" % (str(e)[:80], rec.get("id"))}
            return {"state": "gone", "msg": "container exited; terminated it so it stops billing", "conn": None}
        rt = pod.get("runtime")
        if st != "RUNNING" or not isinstance(rt, dict):
            return {"state": "loading", "msg": "starting the container" if st == "RUNNING" else st.lower(), "conn": None}
        for p in self._list(rt, "ports"):
            port = _num(p.get("publicPort"), int, 0)
            host = term_safe(p.get("ip") or "").strip()
            if _num(p.get("privatePort"), int, 0) == 22 and p.get("isIpPublic") and host and 0 < port < 65536 \
                    and re.fullmatch(r"[A-Za-z0-9.:\-]+", host):
                return {"state": "running", "msg": "starting ssh", "conn": {"host": host, "port": port, "user": "root"}}
        return {"state": "loading", "msg": "waiting for the public ssh port", "conn": None}

    def after_ssh(self, rec, run):
        if not rec.get("deadline"):
            return
        secs = max(60, int(rec["deadline"]) - int(self._clock()))
        p = run(DEADLINE_GUARD.replace("SECS", str(secs)))
        if "guard-ok" not in (getattr(p, "stdout", None) or ""):
            raise LpError("the deadline auto-stop could not start on RunPod pod %s, so it is stopped now" % rec.get("provider_id"))
        rec["guard"] = "deadline"

    def gone(self, rec):
        pod = self._pod(rec["provider_id"])
        return not isinstance(pod, dict) or pod.get("desiredStatus") == "TERMINATED"

    def stop(self, rec):
        pid = rec.get("provider_id")
        if not pid:
            return
        try:
            self.gql(Q_TERMINATE, {"input": {"podId": pid}})
        except LpError as e:
            try:
                gone = self.gone(rec)
            except LpError:
                gone = False
            if not gone:
                raise LpError("RunPod did not stop pod %s (%s); run lpc gpu stop %s again" % (pid, e, rec.get("id", pid)),
                              code=e.code or 1)
            return
        for i in range(max(1, int(self.stop_tries))):
            try:
                if self.gone(rec):
                    return
            except LpError:
                pass                          # RunPod blinked: ask again; the loop ends in the 'still runs' advice
            if i + 1 < self.stop_tries:
                self._sleep(self.stop_interval)
        raise LpError("pod %s still runs on RunPod after stop; run lpc gpu stop %s again" % (pid, rec.get("id", pid)))

    def adopt(self):
        """pods named lpc-<this computer's owner id>-<record id> that no record knows (a crash between rent and save)"""
        notes = []
        try:
            pods = self._list(self.gql(Q_PODS), "myself", "pods")
        except LpError as e:
            return ["runpod list failed: %s" % str(e)[:120]]
        known = {str(x) for x in self._known()}
        me = self._owner()
        now = int(self._clock())
        for pod in pods:
            m = NAME_RE.match(str(pod.get("name") or ""))
            if not m or m.group(1) != me or not pod.get("id") or str(pod.get("id")) in known \
                    or pod.get("desiredStatus") == "TERMINATED":
                continue
            mid = m.group(2)
            if not re.fullmatch(r"gpu-[A-Za-z0-9_\-]{1,64}", mid):
                continue                      # like Vast: only lpc gpu records, and nothing that is not a safe record id
            deadline = int(m.group(3)) if m.group(3) else None
            up = _num((pod.get("runtime") if isinstance(pod.get("runtime"), dict) else {}).get("uptimeInSeconds"), int, 0)
            started = now - up if up > 0 else now           # uptime gives the real start, so the cost is not under-counted
            rec = self._load(mid)
            if not isinstance(rec, dict) or rec.get("id") != mid:
                rec = {"id": mid, "lpc": True, "provider": self.name, "created": started, "deadline": deadline,
                       "max_hours": round((deadline - started) / 3600.0, 2) if deadline else None}
            dph = _num(pod.get("costPerHr"), float, 0.0)
            rec.update({"provider": self.name, "provider_id": str(pod["id"]), "state": "running",
                        "label": term_safe(pod.get("name"))[:120], "dph": round(dph, 4) if dph > 0 else rec.get("dph") or 0,
                        "billing_start": rec.get("billing_start") or started, "end_reason": None, "ended": None})
            if deadline and not rec.get("deadline"):
                rec["deadline"] = deadline
            self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (runpod %s) that this computer rented and lost track of" % (mid, term_safe(pod["id"])[:40]))
        return notes


# ------------------------------------------------------------ read-only CLI (agent-friendly; never rents)
def main(argv=None):
    import argparse
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv

    class Parser(argparse.ArgumentParser):
        def error(self, message):     # usage errors: exit 2, and one JSON object in --json mode
            if want_json:
                print(json.dumps({"provider": "runpod", "error": term_safe(message), "code": EXIT_USAGE}))
                sys.exit(EXIT_USAGE)
            super().error(message)

    ap = Parser(prog="python -m lp.gpuprov.runpod", description="RunPod offers with your own key (read-only, never rents)")
    ap.add_argument("cmd", choices=["ready", "offers"])
    ap.add_argument("gpu", nargs="?", default="any")
    ap.add_argument("--disk", type=int, default=30)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--offline", action="store_true", help="ready: only check a key is set, do not ask RunPod")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    p = RunPodRental()
    try:
        if a.cmd == "ready":
            ok, why = p.ready() if a.offline else p.verify()
            code = 0 if ok else (EXIT_NO_KEY if why == KEY_HELP else EXIT_FORBIDDEN)
            if a.json:
                print(json.dumps({"provider": p.name, "ready": ok, "why": why, "checked": not a.offline, "code": code}))
            else:
                print("RunPod: ready" if ok else "RunPod: %s" % why)
            return code
        rows = p.offers(a.gpu, disk_gb=a.disk, limit=a.limit)
        if a.json:
            print(json.dumps({"provider": p.name, "gpu": a.gpu, "offers": rows}))
        else:
            if not rows:
                print("no RunPod offers for %s" % term_safe(a.gpu))
            for o in rows:
                print("%-34s $%.3f/h  %s  %s GB disk" % (term_safe(o["id"]), o["dph"], o["region"], o["disk_gb"]))
        return 0
    except LpError as e:
        if a.json:
            print(json.dumps({"provider": p.name, "error": str(e), "code": e.code}))
        else:
            sys.stderr.write("lpc: %s\n" % e)
        return e.code or 1


if __name__ == "__main__":
    sys.exit(main())
