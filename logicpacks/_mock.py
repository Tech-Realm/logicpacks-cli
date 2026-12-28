"""Mock mode stand-ins for GPU, workspace and deploy (AI is lp/aimock.py). Nothing leaves this computer; nothing is charged.
Every answer says "mock" so a mock result is never taken for a real one."""
import math
import os
import shutil
import time

from ._base import Error, Info, Table


class _State(dict):
    __getattr__ = dict.get

    def __setattr__(self, k, v):
        self[k] = v


STATE = _State()


def reset():
    STATE.clear()
    STATE.update(gpu_credits=60, gpu=None, apps={}, files={}, gpu_ended=[])


if not STATE:
    reset()

CARDS = [("RTX 3060", 12, 6.0), ("RTX 3090", 24, 14.0), ("RTX 4090", 24, 25.0), ("L40S", 48, 45.0)]


class _Prices(Table):
    columns = ["gpu", "vram_gb", "credits_per_hour"]


def gpu_prices():
    t = _Prices(Info(gpu=g, vram_gb=v, credits_per_hour=c) for g, v, c in CARDS)
    t.note = "You have %d credits. (mock)" % STATE.gpu_credits
    return t


def gpu_price(gpu, minutes):
    c = next((c for g, _, c in CARDS if g.lower() == str(gpu).lower()), 10.0)
    most = max(1, int(-(-c * minutes // 60)))
    return Info(gpu=gpu, minutes=minutes, credits_per_hour=c, max_credits=most, limit_gb=20, balance=STATE.gpu_credits,
                text="%s for %d min: at most %d credits (mock)" % (gpu, minutes, most))


class MockGpu:
    def __init__(self, gpu, minutes, max_credits):
        self.id, self.gpu, self.minutes, self.max = "gl_mock%06d" % int(time.time() % 1e6), gpu, minutes, max_credits
        self.t0, self.over, self.work = time.time(), False, {}

    def __repr__(self):
        return "<%s (mock), %s>" % (self.gpu, "ended" if self.over else "running")

    def status(self, job=False):
        return Info(id=self.id, gpu=self.gpu, state="ended" if self.over else "running", credits_used=1, max_credits=self.max,
                    text="%s: %s, 1 credit used (mock)" % (self.gpu, "ended" if self.over else "running"))

    def run(self, cmd, check=False):
        if "nvidia-smi" in cmd:
            print("NVIDIA %s (mock) | 12288MiB | CUDA 12.4" % self.gpu)
        elif "python" in cmd and "torch" in cmd:
            print("cuda True (mock)")
        else:
            print("(mock) ran: %s" % cmd[:200])
        for tok in cmd.split():
            if tok.startswith("out") or tok.endswith((".txt", ".png", ".json", ".pt", ".safetensors")):
                self.work.setdefault(tok.split(">")[-1].strip(), b"mock output\n")
        return 0

    def python(self, code, args=(), check=False):
        print("(mock) python ran %d chars" % len(code))
        return 0

    def put(self, path, to=None):
        self.work[os.path.basename(path.rstrip("/"))] = b"uploaded (mock)\n"
        return [path]

    def get(self, path, to=".", overwrite=False):
        os.makedirs(to, exist_ok=True)
        p = os.path.join(to, os.path.basename(path.rstrip("/")) or "out")
        if os.path.isdir(p):
            shutil.rmtree(p)
        if path.rstrip("/").endswith(("out", "frames", "checkpoints", "renders", "output")) or "." not in os.path.basename(path):
            os.makedirs(p, exist_ok=True)
            with open(os.path.join(p, "result.txt"), "wb") as f:
                f.write(b"mock result\n")
        else:
            with open(p, "wb") as f:
                f.write(self.work.get(os.path.basename(path), b"mock result\n"))
        return [p]

    def stop(self):
        if not self.over:
            self.over = True
            STATE.gpu_credits -= 1
            STATE.gpu_ended.append(self.id)
            STATE.gpu = None
            print("Stopped. 1 credit used. (mock)")

    def cost(self):
        return Info(credits_used=1, max_credits=self.max)


def gpu_launch(gpu, minutes, max_credits):
    p = gpu_price(gpu, minutes)
    if p["max_credits"] > max_credits:
        raise Error("This GPU could cost more than %d credits. Nothing was started. (mock)" % max_credits)
    if STATE.gpu is None:
        print(p["text"])
        print("Starting ... ready. (mock)")
        STATE.gpu = MockGpu(gpu, minutes, max_credits)
    return STATE.gpu


def gpu_current():
    return STATE.gpu


# ------------------------------------------------------------------ workspace
def ws_ls():
    t = Table([Info(name="work", image="python", size="small", state="running", snapshots=[])])
    t.credits = {"balance": 120}
    return t


def ws_exec(cmd):
    from .workspace import Result
    if cmd.strip().startswith("echo "):
        return Result(cmd.strip()[5:].strip("'\"") + "\n", "", 0)
    return Result("(mock) %s\n" % cmd, "", 0)


def ws_cp(src, dst):
    return Info(copied=src, to=dst, note="mock")


# ------------------------------------------------------------------ deploy
def dep_deploy(path, app, branch, quiet=False):
    from lp import deploy as D
    root = os.path.abspath(path)
    fe, be = D.detect(root)
    if not fe and not be:
        raise Error("nothing to deploy found in %s (mock)" % path)
    name = app or D.app_name(root)
    a = STATE.apps.setdefault(name, {"releases": 0, "env": {}, "logs": []})
    a["releases"] += 1
    url = "https://%s-you.mock.logicpacks.invalid" % name
    for ln in ("Deploying %s: %s" % (name, " + ".join(x for x in ("frontend" if fe else "", "backend" if be else "") if x)),
               "  backend: building", "  backend: live"):
        if not quiet:
            print(ln)
        a["logs"].append(ln)
    from .deploy import Deploy
    return Deploy(app=name, branch=branch or "main", url=url, preview_url=None, production=True, status="live",
                  frontend={"url": url} if fe else None, backend={"url": url, "release": a["releases"]} if be else None)


def dep_ls():
    return Table(Info(app=k, url="https://%s-you.mock.logicpacks.invalid" % k, state="live", release=v["releases"]) for k, v in STATE.apps.items())


def _app(app):
    if app not in STATE.apps:
        raise Error("no app called %s (mock)" % app)
    return STATE.apps[app]


def dep_status(app):
    a = _app(app)
    return Info(app=app, backend={"deployments": [{"branch": "main", "state": "live", "release": a["releases"]}]})


def dep_logs(app):
    return "\n".join(_app(app)["logs"] + ["GET /api/hello 200 (mock)"]) + "\n"


def dep_rollback(app):
    a = _app(app)
    a["releases"] = max(1, a["releases"] - 1)
    return Info(app=app, backend={"release": a["releases"], "state": "live"})


def dep_delete(app):
    _app(app)
    del STATE.apps[app]
    return Info(app=app, deleted=True)


def dep_env(app, set_=None, unset=()):
    a = _app(app)
    a["env"].update(set_ or {})
    for k in unset:
        a["env"].pop(k, None)
    return Table(Info(name=k, value="••••••") for k in sorted(a["env"]))


# ------------------------------------------------------------------ whole GPU jobs
def job_run(cmd, gpu, minutes, tools, up, expect, go, max_credits):
    p = gpu_price(gpu, minutes)
    text = "%s for up to %d minutes: about %d GPU credits, at most %d. You have %d. (mock)" % (gpu, minutes, p["max_credits"], p["max_credits"],
                                                                                                STATE.gpu_credits)
    if not go:
        print(text)
        print("Nothing is rented yet. To start it: confirm=True, max_credits=N.")
        return Info(text=text, started=False)
    if p["max_credits"] > max_credits:
        raise Error("This job could cost more than %d credits. Nothing was started. (mock)" % max_credits)
    print(text)
    jid = "gr_%08x" % (len(STATE.setdefault("jobs", {})) + 0xa0)
    out = os.path.abspath(os.path.join("gpu-out", jid))
    os.makedirs(out, exist_ok=True)
    for e in expect or ["result.txt"]:
        f = os.path.join(out, e.replace("*", "0001"))
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "wb") as fh:
            fh.write(_fake(f))
    STATE.jobs[jid] = {"stage": "running", "gpu": gpu, "billed": 0, "max_credits": max_credits, "out": out, "polls": 0,
                       "log": ["(mock) uploaded %d item(s)" % len(up), "(mock) tools: %s" % (tools or "-"), "(mock) ran: %s" % cmd[:120]]}
    print("%s started in the background. (mock)" % jid)
    from .gpu import Job
    return Job(jid)


def _fake(path):
    from lp import aimock
    if path.endswith(".png"):
        return aimock.png(64, 64, 3)
    if path.endswith(".mp4"):
        return aimock.MP4
    if path.endswith(".json"):
        return b'{"mock": true, "loss": 1.23}\n'
    return b"mock result\n"


def job_state(jid):
    j = STATE.get("jobs", {}).get(jid)
    if not j:
        raise Error("no GPU job %s here (mock)" % jid)
    j["polls"] += 1
    if j["stage"] == "running" and j["polls"] > 2:
        j.update(stage="done", billed=1, say="Finished. (mock)")
        j["log"].append("(mock) done")
    return j


def job_stop(jid):
    j = STATE.jobs[jid]
    if j["stage"] not in ("done", "failed", "stopped"):
        j.update(stage="stopped", say="Stopped. (mock)")
    return Info(id=jid, stage=j["stage"])


class _MockTunnelHandle:
    def __init__(self, name, port):
        self.app, self.port, self.lines = name, port, ["(mock) tunnel connected for %s -> 127.0.0.1:%s" % (name, port)]

    def logs(self):
        return "\n".join(self.lines + ["(mock) GET /api/hello 200"])

    def stop(self):
        self.lines.append("(mock) tunnel stopped")


def dep_tunnel(path, app, port):
    from lp import deploy as D
    name = app or D.app_name(os.path.abspath(path))
    STATE.apps.setdefault(name, {"releases": 1, "env": {}, "logs": ["(mock) frontend uploaded"]})
    from .deploy import Tunnel
    print("Frontend uploaded; the backend stays here on port %s. (mock)" % port)
    return Tunnel(app=name, url="https://%s-you.mock.logicpacks.invalid" % name, status="live", _handle=_MockTunnelHandle(name, port))


# ------------------------------------------------------------------ plan (lp.plan's shapes)
def _plan():
    return STATE.setdefault("plan", {"units": {"coding": 40, "gpu": 0, "compute": 0}, "per": {"coding": 1, "gpu": 2.5, "compute": 0.5},
                                     "always_on": None})


def bill_summary():
    p = _plan()
    return Info(account={"handle": "mock-user", "tier": "free (mock)"}, ai={"balance_credits": 42.0},
                pools=[{"name": k, "left": v * p["per"][k]} for k, v in p["units"].items()],
                topup_url="https://logicpacks.io/access/?credits=1", note="mock mode")


def plan_status():
    p = _plan()
    parts = [{"key": k, "name": k, "left": u * p["per"][k], "units": u, "up_to": "about %d units (mock)" % u} for k, u in p["units"].items()]
    return Info(account={"handle": "mock-user", "tier": "free (mock)"}, hours={"used": 37, "of": 200}, build_minutes={"used": 12, "of": 300},
                balance={"left_pct": 80, "parts": parts}, deploy_credits={"balance": 30},
                apps={"used": len(STATE.apps), "of": 3, "always_on_included": p["always_on"]}, note="mock mode")


def plan_move(to, amount, units, dry_run):
    p = _plan()
    key = "gpu" if to == "gpu" else "compute"
    if units is None:
        if not amount or amount <= 0:
            raise Error("how much? e.g. move(to=\"gpu\", amount=30) (minutes)")
        native = amount * 50 / 60.0 if key == "gpu" else float(amount)
        units = int(math.ceil(native / p["per"][key] - 1e-9))
    if units <= 0 or units > p["units"]["coding"]:
        raise Error("only %d units are left to move (this needs %d) (mock)" % (p["units"]["coding"], units))
    split = dict(p["units"], coding=p["units"]["coding"] - units, **{key: p["units"][key] + units})
    out = Info(to=key, units=units, split=split, gets="about %d units of %s (mock)" % (units, key))
    if not dry_run:
        p["units"] = split
        out["done"] = True
    return out


def plan_always_on(app):
    p = _plan()
    if app not in STATE.apps:
        raise Error("no app named %s (lp deploy ls)" % app)
    was = p["always_on"]
    p["always_on"] = app
    steps = (["%s now sleeps when idle" % was] if was and was != app else []) + ["%s is always-on (included in your plan)" % app]
    return Info(app=app, was=was, steps=steps)


def redeem(code):
    if not 4 <= len(str(code)) <= 64:
        raise Error("lp invite redeem <code>")
    _plan()["units"]["coding"] += 10
    return Info(ok=True, code=code, redeemed={"units": 10}, note="mock mode")


# ------------------------------------------------------------------ zones / share
Z_PRESETS = {"developer": {"terminal": "full", "deploy": "preview"}, "sandboxed": {"terminal": "sandboxed", "deploy": "preview"},
             "contributor": {"terminal": "none", "deploy": "none"}, "yolo": {"terminal": "full", "deploy": "production", "keys": "all"}}


def _shares():
    return STATE.setdefault("shares", {})


def z_share(who, preset, role, yes):
    role = (role or ("developer" if preset else "viewer")).lower()
    if preset == "yolo" and not yes:
        raise Error("yolo gives everything, your own shell too (pass yes=True to give that)")
    sid = "inv_%04d" % (len(_shares()) + 1)
    _shares()[sid] = {"id": sid, "who": who, "role": role, "preset": preset if role == "developer" else None,
                      "zones": dict(Z_PRESETS.get(preset or "", {}))}
    return Info(invite=dict(_shares()[sid], link="https://logicpacks.io/m/join/%s (mock)" % sid), shares=list(_shares().values()))


def z_unshare(invite):
    _shares().pop(invite, None)
    return Info(shares=list(_shares().values()))


def z_ls():
    return Info(shares=list(_shares().values()), note="mock mode")


def z_set(invite, preset, zones, yes):
    if invite not in _shares():
        raise Error("no invite %s (mock)" % invite)
    if preset == "yolo" and not yes:
        raise Error("yolo gives everything, your own shell too (pass yes=True to give that)")
    x = _shares()[invite]
    if preset:
        x.update(preset=preset, zones=dict(Z_PRESETS.get(preset, {})))
    if zones:
        x["zones"].update(zones)
        x["preset"] = "custom"
    return Info(x)
