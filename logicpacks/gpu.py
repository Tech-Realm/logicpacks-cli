"""A GPU from Python and notebooks, on GPU credits (the same as `lp gpu`; see lp/gpu_session.py).

    lpc.gpu.prices()                                   # cards you can start now, credits per hour
    lpc.gpu.price("RTX 3060", minutes=5)               # the most it can cost; starts nothing
    g = lpc.gpu.launch("RTX 3060", minutes=5, max_credits=3, confirm=True)
    lpc.gpu.exec("nvidia-smi")                         # output live; returns the exit code
    lpc.gpu.put("data/"); lpc.gpu.get("out")           # up to 200 MB a call
    lpc.gpu.stop()                                     # stops the cost; files only on the GPU are deleted

In a notebook, %%gpu runs a cell on the GPU (%load_ext logicpacks.gpu).

lpc's way (local-first, the same as `lpc gpu RTX4090`): your own GPU provider account, or LogicPacks credits when the API answers.

    s = lpc.gpu.rent("RTX4090", minutes=30, max_usd=2)   # your Vast key (local vault) first; else credits (needs max_usd)
    s.run("nvidia-smi"); s.ssh(); s.cost; s.stop()      # stop() returns what it cost
    lpc.gpu.rent("RTX4090", dry_run=True)               # which account would pay and the caps; rents nothing
"""
import sys

from ._base import Error, Info, lp_call, mocked

__all__ = ["rent", "Session", "start", "launch", "price", "prices", "credits", "current", "status", "exec", "run", "python", "put", "get", "stop", "job", "jobs", "Job", "Gpu", "GpuError"]


def __getattr__(name):            # the original names (gpu.start, Gpu, GpuError, ...) stay, imported when first used
    if name in ("Gpu", "GpuError", "attach", "load_ipython_extension"):
        from lp import gpu_session
        return getattr(gpu_session, name)
    raise AttributeError(name)


def _s():
    from lp import gpu_session
    return gpu_session


def _m():
    from . import _mock
    return _mock


def prices():
    """The GPUs that can be started now, credits per hour, and your balance. Rents nothing."""
    if mocked():
        return _m().gpu_prices()
    return lp_call(_s().prices)


def credits():
    """Your GPU credits: balance, recent ledger and minutes at today's prices (as `lp gpu credits`; r4-gpu-mcp-missing-exec-doctor)."""
    if mocked():
        return Info(balance=_m().STATE.gpu_credits, ledger=[], note="mock mode")
    d = lp_call(_s()._api, "GET", "/credits")
    return Info({k: v for k, v in (d or {}).items() if k not in ("usd_equivalent", "unit")})


def price(gpu="RTX 3060", minutes=30, max_credits=None, image=None):
    """What a start would cost at most and include (credits, data limit). Rents nothing."""
    if mocked():
        return _m().gpu_price(gpu, minutes)
    return lp_call(_s().price, gpu, minutes, max_credits, image)


def launch(gpu="RTX 3060", minutes=30, max_credits=None, confirm=False, image=None, dry_run=False):
    """Start a GPU on your GPU credits and wait until it is ready. One that is already running is used again.

    It never asks for typed input: without confirm=True it only shows the price (the same as dry_run=True) and starts nothing.
    confirm=True needs max_credits, the most it may cost; if the price is higher nothing starts. The GPU stops by itself at `minutes`."""
    if dry_run or not confirm:
        p = price(gpu, minutes, max_credits, image)
        if not dry_run:
            print("Not started. To start it: lpc.gpu.launch(%r, minutes=%d, max_credits=%s, confirm=True)" % (
                gpu, minutes, (p.get("max_credits") if isinstance(p, dict) else None) or "N"))
        return p
    if max_credits is None:
        raise Error("confirm=True also needs max_credits, the most this GPU may cost. Nothing was started.")
    if mocked():
        return _m().gpu_launch(gpu, minutes, max_credits)
    return lp_call(_s().start, gpu, minutes, max_credits, True, image)


def start(gpu="RTX 3060", minutes=30, max_credits=None, confirm=False, image=None, grant=None):
    """The original gpu.start (lp 1.0.x): shows the price and asks for a typed yes in a terminal. lpc.gpu.launch never asks."""
    if mocked():
        return _m().gpu_launch(gpu, minutes, max_credits or 99)
    return lp_call(_s().start, gpu, minutes, max_credits, confirm, image, grant)


def current():
    """The GPU running on your account now (also one started elsewhere), or None."""
    if mocked():
        return _m().gpu_current()
    return lp_call(_s().current)


def _cur():
    g = current()
    if g is None:
        raise Error("no GPU is running on your account; start one with lpc.gpu.launch(...)")
    return g


def status():
    """The running GPU's state, time left and credits used; {"state": "none"} when nothing runs. One request, no cost."""
    g = current()
    if g is None:
        return Info(state="none", text="No GPU is running on your account.")
    return lp_call(g.status)


def exec(cmd, check=False):
    """A shell command in ~/work on the running GPU. Output shows live; returns the exit code."""
    return lp_call(_cur().run, cmd, check)


run = exec


def python(code, args=(), check=False):
    """Python on the GPU: a file from here, or a string of code. Output shows live; returns the exit code."""
    return lp_call(_cur().python, code, args, check)


def put(path, to=None):
    """Copy a file or folder from here into ~/work on the GPU (up to 200 MB)."""
    return lp_call(_cur().put, path, to)


def get(path, to=".", overwrite=False):
    """Copy a file or folder from ~/work on the GPU to the folder `to` here (up to 200 MB). Returns the local paths."""
    return lp_call(_cur().get, path, to, overwrite)


def stop():
    """Stop the running GPU now (no-op when none runs). Everything only on the GPU is deleted: get() it first."""
    g = current()
    if g is None:
        return Info(state="none", text="No GPU was running.")
    lp_call(g.stop)
    return Info(state="stopped", id=g.id, gpu=g.gpu)


def load_ipython_extension(ip):
    _s().load_ipython_extension(ip)


# ------------------------------------------------------------------ whole jobs (the same as `lp gpu run` / `lp gpu job`)
class Job:
    """A whole GPU job: price, start, run, results, stop (lp gpu run). It goes on in the background; .wait() follows it.

    .id, .stage ("starting", "running", ..., "done" | "failed" | "stopped"), .out (the local results folder), .status(), .wait(),
    .files(), .log(), .stop()."""
    END = ("done", "failed", "stopped")

    def __init__(self, id):
        self.id = id

    def _st(self):
        if mocked():
            return _m().job_state(self.id)
        from lp import gpurun
        return lp_call(gpurun.load, self.id)

    @property
    def stage(self):
        return self._st()["stage"]

    @property
    def out(self):
        return self._st().get("out")

    def status(self):
        st = self._st()
        return Info(id=self.id, stage=st["stage"], gpu=st.get("gpu"), credits_used=st.get("billed", 0), max_credits=st.get("max_credits"),
                    out=st.get("out"), say=st.get("say"), files=st.get("files"))

    def log(self, lines=20):
        if mocked():
            return "\n".join(_m().job_state(self.id)["log"][-lines:])
        import os
        from lp import gpurun
        try:
            with open(os.path.join(gpurun.base(self.id), "job.log"), encoding="utf-8", errors="replace") as f:
                return "\n".join([x for x in f.read().replace("\r", "\n").splitlines() if x.strip()][-lines:])
        except OSError:
            return ""

    def wait(self, timeout=1800, every=10, show=True):
        """Follow the job until it ends (or timeout seconds). Shows each new stage and the last log lines. Returns the status."""
        import time
        t0, last = time.time(), None
        while True:
            st = self._st()
            if show and st["stage"] != last:
                print("[%s] %s" % (time.strftime("%H:%M:%S"), st["stage"]))
                last = st["stage"]
            if st["stage"] in self.END:
                break
            if time.time() - t0 > timeout:
                print("still %s after %d s; the GPU stops by itself at its time limit" % (st["stage"], timeout))
                break
            time.sleep(0.05 if mocked() else every)
        if show:
            tail = self.log(8)
            if tail:
                print(tail)
        return self.status()

    def files(self):
        """The result files that are here (in .out)."""
        import os
        out = self.out
        if not out or not os.path.isdir(out):
            return []
        return sorted(os.path.join(r, f) for r, _, fs in os.walk(out) for f in fs)

    def fetch(self, *names):
        """Copy results from your file store to here (when the job used one). No names: all."""
        if mocked():
            return self.files()
        from ._base import run_cli
        run_cli(["gpu", "job", self.id, "--fetch"] + list(names))
        return self.files()

    def stop(self):
        """Stop the job and its GPU now (files saved so far stay). Does nothing when it has ended."""
        if self._st()["stage"] in self.END:
            return self.status()
        if mocked():
            return _m().job_stop(self.id)
        from ._base import run_cli
        run_cli(["gpu", "job", self.id, "--stop"])
        return self.status()

    def __repr__(self):
        return "<GPU job %s: %s>" % (self.id, self.stage)


def job(cmd, gpu="RTX 3060", minutes=20, tools=None, up=(), expect=(), out=None, image=None, max_credits=None, confirm=False, dry_run=False):
    """A whole job on a new GPU: uploads `up` (files or folders), runs `cmd` in that folder, brings ./out back here, stops the GPU.

    tools: ready-made tools on the machine ("comfyui", "blender", "ml", "splat", or a list). expect: files the job must make in ./out.
    Without confirm=True (or with dry_run=True) it only prints the price and rents nothing. confirm=True needs max_credits.
    Returns a Job; job.wait() follows it, job.stop() ends it."""
    tools = ",".join(tools) if isinstance(tools, (list, tuple)) else tools
    argv = ["gpu", "run", "--gpu", str(gpu).replace("RTX ", ""), "--minutes", str(minutes)]
    for flag, v in (("--tools", tools), ("--image", image), ("--out", out)):
        if v:
            argv += [flag, v]
    for p in up:
        argv += ["--up", str(p)]
    for e in expect:
        argv += ["--expect", e]
    go = confirm and not dry_run
    if go:
        if max_credits is None:
            raise Error("confirm=True also needs max_credits, the most this job may cost. Nothing was started.")
        argv += ["--yes", "--max-credits", str(max_credits)]
    elif max_credits:
        argv += ["--max-credits", str(max_credits)]
    argv += ["--", cmd]
    if mocked():
        return _m().job_run(cmd, gpu, minutes, tools, up, expect, go, max_credits)
    import os
    from lp import gpurun
    from ._base import run_cli
    before = set(os.listdir(gpurun.base()))
    _, text, _ = run_cli(argv)
    if not go:
        print(text.split("\nNothing is rented yet.")[0].strip())
        print("Nothing is rented yet. To start it: confirm=True, max_credits=N.")
        return Info(text=text.split("\nNothing is rented yet.")[0].strip(), started=False)
    new = sorted(x for x in set(os.listdir(gpurun.base())) - before if x.startswith("gr_"))
    if not new:
        raise Error(text.strip()[-400:] or "the job did not start")
    print(text.strip().splitlines()[0])
    return Job(new[-1])


def jobs():
    """Your recent GPU jobs on this computer."""
    if mocked():
        return [Job(i) for i in _m().STATE.get("jobs", {})]
    import os
    from lp import gpurun
    return [Job(x) for x in sorted(os.listdir(gpurun.base()), reverse=True) if x.startswith("gr_")][:20]


# ------------------------------------------------------------------ lpc: rent (own provider account first, credits when the API answers)
class Session:
    """A rented GPU: .id, .gpu, .provider ("vast (your account)" or "logicpacks credits"), .usd_per_hour; .run(cmd), .ssh(), .cost, .stop()."""

    def __init__(self, id, gpu, provider, usd_per_hour=None, minutes=None, max_usd=None, _impl=None, _rec=None, _gpu=None):
        self.id, self.gpu, self.provider, self.usd_per_hour = id, gpu, provider, usd_per_hour
        self.minutes, self.max_usd = minutes, max_usd
        self._impl, self._rec, self._gpu, self.stopped, self._final = _impl, _rec, _gpu, False, None

    def __repr__(self):
        rate = (" at $%.3f/h" % self.usd_per_hour) if self.usd_per_hour else ""
        return "<GPU %s %s on %s%s, %s, cost so far %s>" % (self.id, self.gpu, self.provider, rate, "stopped" if self.stopped else "running",
                                                          self._cost_text())

    def _cost_text(self):
        c = self.cost
        return ("$%.3f" % c) if isinstance(c, float) else str(c)

    @property
    def cost(self):
        """What it cost so far: dollars on your own account, credits on LogicPacks credits."""
        if self._final is not None:
            return self._final
        if self._impl is not None:
            return float(self._impl.cost_usd())
        if self._gpu is not None:
            try:
                st = self._gpu.status()
                return "%s credits" % st.get("credits_used")
            except Exception:       # noqa: BLE001 - a status that fails is not a cost
                return "unknown (lpc.gpu.status())"
        from lp.machine import store
        return round(float(store.cost_of(store.load(self.id))), 4)

    def run(self, cmd, check=False):
        """A shell command on the GPU; output shows live. Returns the exit code (check=True raises on non-zero)."""
        if self._impl is not None:
            rc = self._impl.run(cmd)
        elif self._gpu is not None:
            return lp_call(self._gpu.run, cmd, check)
        else:
            from lp.machine import core
            rc = lp_call(core.exec_, self.id, cmd)
        if check and rc:
            raise Error("exit code %s: %s" % (rc, cmd[:200]))
        return rc

    exec = run

    def ssh_argv(self):
        if self._impl is not None:
            return list(self._impl.ssh_argv())
        if self._gpu is not None:
            raise Error("ssh to a GPU on LogicPacks credits: `lp gpu status %s` prints its ssh line" % self.id)
        from lp.machine import providers
        return list(providers.get(self._rec["provider"]).ssh_argv(self._rec))

    @property
    def ssh_command(self):
        import shlex
        return " ".join(shlex.quote(a) for a in self.ssh_argv())

    def ssh(self):
        """A terminal on the GPU. In a terminal it opens ssh here (exit to come back); in a notebook it shows the ssh line to paste."""
        from ._base import notebook
        if notebook() or not sys.stdin.isatty():
            print(self.ssh_command)
            return self.ssh_command
        import subprocess
        return subprocess.call(self.ssh_argv())

    def stop(self):
        """Stop it now: the cost stops, files only on the GPU are gone. Returns Info(id, state, cost)."""
        if not self.stopped:
            if self._impl is not None:
                r = self._impl.stop() or {}
                self._final = r.get("cost_usd") if isinstance(r, dict) and r.get("cost_usd") is not None else self.cost
            elif self._gpu is not None:
                lp_call(self._gpu.stop)
                self._final = self.cost
            else:
                from lp.machine import core, store
                lp_call(core.down, self.id, "lpc.gpu.rent stop")
                self._final = round(float(store.cost_of(store.load(self.id))), 4)
            self.stopped = True
        return Info(id=self.id, gpu=self.gpu, state="stopped", provider=self.provider, cost=self._final)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()


def _own_vast():
    try:
        from lp.machine import core
        return core._vast_configured()
    except Exception:
        return False


def _route(provider):
    from . import _lpc
    p = (provider or "auto").lower()
    if p in ("vast", "own"):
        return "own"
    if p in ("credits", "logicpacks"):
        return "credits"
    if p != "auto":
        raise Error("provider is \"auto\", \"vast\" (your own account) or \"credits\" (LogicPacks credits)")
    if mocked():
        from . import _mock
        return _mock.STATE.get("gpu_route") or ("credits" if _lpc.api_up() else "own")
    r, _ = _lpc.route("gpu")                  # the account contract (lp.lpc.account), when it is here
    if r == "own":
        return "own"
    if r == "credits":
        return "credits"
    if r == "none":
        return None
    if _own_vast():
        return "own"
    if _lpc.credits_on("gpu"):
        return "credits"
    return None


NO_ACCOUNT = ("No GPU account here. Bring your own (stays on this computer): `logicpacks key add VAST_API_KEY --provider vast --hosts "
              "console.vast.ai` and `logicpacks machine config allow_rent true`; or sign in (`lpc.login()`) to use LogicPacks credits when "
              "the LogicPacks API answers. Nothing was rented.")


def rent(gpu="RTX4090", minutes=60, max_usd=None, provider="auto", image=None, dry_run=False, max_credits=None):
    """Rent a GPU and return a Session (.run, .ssh, .cost, .stop). Like `lpc gpu RTX4090`.

    provider "auto": your own Vast account when its key is in this computer's vault, else LogicPacks credits when the API answers.
    minutes: it stops by itself after this. max_usd: the most it may cost (own account: caps the price per hour; credits: required,
    the same as max_credits). image: "pytorch" (default), "cuda" or "comfyui". dry_run=True: which account and caps; rents nothing."""
    from . import _lpc
    from lp import money
    f = _lpc.impl("gpu", "rent")
    if f and not dry_run:
        o = f(gpu, minutes=minutes, max_usd=max_usd, provider=None if provider == "auto" else provider)
        return Session(getattr(o, "id", None), getattr(o, "gpu", gpu), getattr(o, "provider", "?"), getattr(o, "dph", None), minutes, max_usd, _impl=o)
    route = _route(provider)
    if route is None:
        why = _lpc.route("gpu")[1]
        raise Error(("%s " % why if why else "") + NO_ACCOUNT)
    if route == "credits" and max_credits is None and max_usd is not None:
        max_credits = max(1, int(round(float(max_usd) / money.CREDIT_USD)))
    if mocked():
        return _m().gpu_rent(gpu, minutes, max_usd, route, dry_run, max_credits)
    if route == "credits":
        name = _credit_name(gpu)
        if dry_run or max_credits is None:
            p = price(name, minutes, max_credits, image)
            if not dry_run:
                raise Error("On LogicPacks credits rent() needs max_usd (or max_credits), the most it may cost: %s. Nothing was rented." % (
                    p.get("text") if isinstance(p, dict) else p))
            return Info(p, provider="logicpacks credits")
        g = launch(name, minutes, max_credits, confirm=True, image=image)
        return Session(g.id, g.gpu, "logicpacks credits", None, minutes, max_usd, _gpu=g)
    return _rent_own(gpu, minutes, max_usd, image, dry_run)


def _credit_name(gpu):
    from lp.machine.vastapi import normalize_gpu
    return normalize_gpu(gpu)


def _rent_own(gpu, minutes, max_usd, image, dry_run):
    from lp import gpu as G
    from lp.machine import core, policy, store
    from lp.machine.vastapi import normalize_gpu
    hours = max(1, int(minutes)) / 60.0
    info = G.IMAGES.get(image or "pytorch")
    if not info or not info["recipe"]:
        raise Error("image is pytorch, cuda or comfyui on your own account")
    cfg = store.config()
    mp = float(cfg["max_price_usd_h"])
    if max_usd:
        mp = min(mp, float(max_usd) / hours)
        if mp <= 0.01:
            raise Error("$%s for %d minutes leaves no GPU above $0.01/h. Nothing was rented." % (max_usd, minutes))
    try:
        mp, hours = policy.limits(mp, hours, cfg)
    except Exception as e:      # noqa: BLE001 - SpendRefused and friends: their sentence
        raise Error(str(e)) from None
    name = normalize_gpu(gpu)
    plan = Info(gpu=name, provider="vast (your account)", minutes=int(minutes), max_usd_per_hour=round(mp, 3),
                worst_case_usd=round(mp * hours, 3), daily_cap_usd=float(cfg["daily_cap_usd"]), allowed=bool(cfg.get("allow_rent")))
    if dry_run:
        return plan
    if not cfg.get("allow_rent"):
        raise Error("Renting on your own Vast account is opt-in: run `logicpacks machine config allow_rent true` once. Nothing was rented.")
    from ._adapters import gpu_rent
    o = lp_call(gpu_rent, gpu, minutes, mp, image)        # M5's lpc gpu (lp/gpurent) when it is in this package
    if o is not None:
        return Session(o.id, o.gpu or name, o.provider, o.dph, int(minutes), max_usd, _impl=o)
    rec = lp_call(core.up, info["recipe"], gpu=name, max_price=mp, max_hours=hours, provider="vast", quiet=True, allow_rent=True,
                  vast_image=info["image"] if info["recipe"] == "gpu" else None)
    return Session(rec["id"], rec.get("gpu") or name, "vast (your account)", rec.get("dph"), int(minutes), max_usd, _rec=rec)
