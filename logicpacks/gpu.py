"""A GPU from Python and notebooks, on GPU credits (the same as `lp gpu`; see lp/gpu_session.py).

    lpc.gpu.prices()                                   # cards you can start now, credits per hour
    lpc.gpu.price("RTX 3060", minutes=5)               # the most it can cost; starts nothing
    g = lpc.gpu.launch("RTX 3060", minutes=5, max_credits=3, confirm=True)
    lpc.gpu.exec("nvidia-smi")                         # output live; returns the exit code
    lpc.gpu.put("data/"); lpc.gpu.get("out")           # up to 200 MB a call
    lpc.gpu.stop()                                     # stops the cost; files only on the GPU are deleted

In a notebook, %%gpu runs a cell on the GPU (%load_ext logicpacks.gpu).
"""
from ._base import Error, Info, lp_call, mocked

__all__ = ["start", "launch", "price", "prices", "current", "status", "exec", "run", "python", "put", "get", "stop", "job", "jobs", "Job", "Gpu", "GpuError"]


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
