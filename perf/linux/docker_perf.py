"""lpc startup budgets on Linux and Windows-under-wine: run perf/linux/bench.py in docker boxes and compare with
perf/budgets-linux.json.

    python3 perf/linux/docker_perf.py --stage DIR [--slice NAME.slice]                 # on a Linux host with docker
    python3 perf/linux/docker_perf.py --stage DIR --envs wine-win64 --mode local       # wine on this computer, no docker
    python3 perf/linux/docker_perf.py --stage DIR --dry-run                            # the docker commands, runs nothing

Boxes (perf/budgets-linux.json "envs"):
  debian-py3.12   python:3.12-slim        lpc = pip's console script on /usr/local/bin/python3, lpws-linux-x64
  alpine-py3.12   python:3.12-alpine      the same on musl (lpws is static, so the same file)
  wine-win64      lpcperf-wine:2 (debian trixie + wine 10, made once by ensure_image: WINE_SETUP in a capped container)
                  lpc.exe = pip's Windows launcher (winlauncher.py) on the python.org embeddable CPython, lpws-windows-x64.exe
Each box runs with --network none (the LogicPacks API and GitHub are unreachable: "offline"), 2 CPUs, nice 19 and idle IO,
in the cgroup slice given with --slice (when the host has it), named lpcperf-<run>-<env>, removed after.

Load gate: before every box the host's 1-minute load must be below --max-load (30). Above it the box is
SKIPPED with the reason in the result (status "skipped"), not run. While a box runs, load >= --kill-load (40) stops that box
and marks it skipped. The result says which boxes were measured, skipped or failed; exit 0 = every measured box is within
budget (skips allowed), 1 = over budget, 2 = a box failed, a budgeted metric was not measured, or the setup failed,
3 = every box was skipped.

Retry once: p95 over 20 runs rests on the slowest one or two samples, so one slow start on a shared host can push a
single row over. When a box has rows over budget it is measured once more (same gate), and a row counts as over only
when it is over in both runs. A real regression shows in both; a lone outlier does not. Both runs are in the result.

Binaries come from --bins DIR (lpws-linux-x64, lpws-windows-x64.exe, SHA256SUMS) or the public release bin-v<version>
on GitHub; every file is sha256-checked against SHA256SUMS. The Windows Python is the python.org embeddable zip, sha256-pinned.
Stdlib only. Nothing here reads keys, talks to the LogicPacks API or touches anything outside --stage and its own containers.
"""
import argparse
import hashlib
import json
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BUDGETS = os.path.join(ROOT, "perf", "budgets-linux.json")
sys.path.insert(0, HERE)
import winlauncher  # noqa: E402

REPO = "Tech-Realm/logicpacks-cli"
BIN_VERSION = "0.1.0"
WINPY_VERSION = "3.12.8"
WINPY_URL = "https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip" % (WINPY_VERSION, WINPY_VERSION)
WINPY_SHA256 = "8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb"
WINE_IMAGE = "lpcperf-wine:2"
ENVS = ("debian-py3.12", "alpine-py3.12", "wine-win64")
IMAGES = {"debian-py3.12": "python:3.12-slim", "alpine-py3.12": "python:3.12-alpine", "wine-win64": WINE_IMAGE}
WINE_BASE = "debian:trixie-slim"
# trixie = wine 10: bookworm's wine 8.0 has no bcryptprimitives.dll (Rust >= 1.78 std imports ProcessPrng from it:
# lpws.exe exits 53) and its CPython start fails in init_sys_streams (invalid handle). wine64 runs lpc.exe (pip's launcher
# + the python.org embeddable CPython) and lpws.exe; Linux python3 runs bench.py. Nothing LogicPacks is baked in: the
# checkout, the Windows Python and the binaries are mounted read-only at run time.
WINE_SETUP = ("apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "
              "wine wine64 python3 ca-certificates procps >/dev/null && rm -rf /var/lib/apt/lists/*")
WINE_ENV = ("WINEDEBUG=-all", "WINEDLLOVERRIDES=winemenubuilder.exe=d")

# pip's console script for lpc (pip writes the absolute interpreter in the #! line)
LPC_SCRIPT = """#!%s
# -*- coding: utf-8 -*-
import re
import sys
from lp.lpc.main import entry
if __name__ == '__main__':
    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])
    sys.exit(entry())
"""


class SetupError(Exception):
    pass


# ---------- load ----------

def load1(path="/proc/loadavg"):
    """The 1-minute load average (the /proc file on Linux, os.getloadavg elsewhere), None when unknown."""
    try:
        with open(path) as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        pass
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


def gate(load, max_load):
    """(ok, reason). Unknown load counts as ok (nothing to gate on) and says so."""
    if load is None:
        return True, "load unknown on this host"
    if load >= max_load:
        return False, "host load %.1f is at or above the gate %g: not measured (load gate)" % (load, max_load)
    return True, "host load %.1f below the gate %g" % (load, max_load)


# ---------- budgets ----------

def load_budgets(path=BUDGETS):
    with open(path) as f:
        b = json.load(f)
    check_budgets(b)
    return b


def check_budgets(b):
    if not isinstance(b, dict) or not isinstance(b.get("envs"), dict) or not b["envs"]:
        raise ValueError("budgets: needs a non-empty 'envs' object")
    for env, spec in b["envs"].items():
        mets = spec.get("metrics") if isinstance(spec, dict) else None
        if not isinstance(mets, dict) or not mets:
            raise ValueError("budgets %s: needs 'metrics'" % env)
        for name, m in mets.items():
            if not isinstance(m, dict) or not m:
                raise ValueError("budgets %s.%s: needs p50 and/or p95" % (env, name))
            for k, v in m.items():
                if k not in ("p50", "p95"):
                    raise ValueError("budgets %s.%s: unknown stat %r" % (env, name, k))
                if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
                    raise ValueError("budgets %s.%s.%s must be a positive number" % (env, name, k))


def compare(env, metrics, budgets):
    """Rows {env, metric, stat, value, budget, status within|over|missing, ratio}."""
    rows = []
    spec = (budgets["envs"].get(env) or {}).get("metrics") or {}
    for name in sorted(spec):
        for stat in ("p50", "p95"):
            if stat not in spec[name]:
                continue
            lim = spec[name][stat]
            val = (metrics.get(name) or {}).get(stat)
            row = {"env": env, "metric": name, "stat": stat, "value": val, "budget": lim}
            if val is None:
                row["status"] = "missing"
            else:
                row["status"] = "within" if val <= lim else "over"
                row["ratio"] = round(val / lim, 3)
            rows.append(row)
    return rows


BUDGETED = ("version_ms", "doctor_json_ms", "spaces_ls_json_ms", "code_cold_ms", "code_reuse_ms", "stop_ms")
# headroom over one measured run (load < 30): Linux p50 x1.5 / p95 x1.75 rounded up to 10 ms; wine x1.6 / x2.0 to 50 ms
HEADROOM = {"linux": {"p50": 1.5, "p95": 1.75, "step": 10}, "wine": {"p50": 1.6, "p95": 2.0, "step": 50}}


def _roundup(v, step):
    return int(-(-v // step) * step)


def propose(results, headroom=HEADROOM):
    """{env: {metric: {p50, p95}}} budgets from a results.json: measured x headroom, rounded up."""
    out = {}
    for env, r in sorted(results["envs"].items()):
        if r.get("status") != "measured":
            continue
        h = headroom["wine" if env.startswith("wine") else "linux"]
        mets = r["bench"]["metrics"]
        out[env] = {m: {st: _roundup(mets[m][st] * h[st], h["step"]) for st in ("p50", "p95")}
                    for m in BUDGETED if (mets.get(m) or {}).get("n")}
    return out


# ---------- staging ----------

def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sums(text):
    out = {}
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) == 2:
            out[parts[1].lstrip("*")] = parts[0].lower()
    return out


def fetch(url, dest, opener=None):
    data = (opener or urllib.request.urlopen)(url, timeout=120).read()
    tmp = dest + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest)


def stage_bins(stage, bins=None, version=BIN_VERSION, opener=None):
    """stage/bin-linux/lpws and stage/bin-win/lpws.exe, each sha256-checked against SHA256SUMS."""
    want = {"lpws-linux-x64": os.path.join(stage, "bin-linux", "lpws"),
            "lpws-windows-x64.exe": os.path.join(stage, "bin-win", "lpws.exe")}
    dl = os.path.join(stage, "dl")
    os.makedirs(dl, exist_ok=True)
    base = "https://github.com/%s/releases/download/bin-v%s/" % (REPO, version)
    src = bins or dl
    sf = os.path.join(src, "SHA256SUMS")
    if not os.path.isfile(sf):
        if bins:
            raise SetupError("%s has no SHA256SUMS" % bins)
        fetch(base + "SHA256SUMS", sf, opener)
    with open(sf) as f:
        table = sums(f.read())
    for name, dest in want.items():
        p = os.path.join(src, name)
        if not os.path.isfile(p):
            if bins:
                raise SetupError("%s is missing in %s" % (name, bins))
            fetch(base + name, p, opener)
        if name not in table:
            raise SetupError("%s is not in SHA256SUMS" % name)
        got = sha256_file(p)
        if got != table[name]:
            raise SetupError("%s sha256 %s does not match SHA256SUMS" % (name, got[:16]))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(p, dest)
        os.chmod(dest, 0o755)
    return {n: table[n] for n in want}


def stage_lpc_script(stage, interpreter="/usr/local/bin/python3"):
    d = os.path.join(stage, "lpcbin")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "lpc")
    with open(p, "w") as f:
        f.write(LPC_SCRIPT % interpreter)
    os.chmod(p, 0o755)
    return p


def winpath(p):
    return "Z:" + p.replace("/", "\\")


def stage_winpy(stage, src_in_box, winpy_in_box, zip_path=None, opener=None):
    """stage/winpy: the embeddable CPython (sha256-pinned) with the checkout on its ._pth path (the embeddable Python
    ignores PYTHONPATH), and stage/bin-win/lpc.exe = pip's launcher pointing at that python.exe."""
    d = os.path.join(stage, "winpy")
    z = zip_path or os.path.join(stage, "dl", os.path.basename(WINPY_URL))
    if not os.path.isfile(z):
        os.makedirs(os.path.dirname(z), exist_ok=True)
        fetch(WINPY_URL, z, opener)
    got = sha256_file(z)
    if got != WINPY_SHA256:
        raise SetupError("Windows Python zip sha256 mismatch (%s)" % got[:16])
    if not os.path.isfile(os.path.join(d, "python.exe")):
        with zipfile.ZipFile(z) as zf:
            zf.extractall(d)
    tag = "python%s" % "".join(WINPY_VERSION.split(".")[:2])
    with open(os.path.join(d, tag + "._pth"), "w", newline="") as f:
        f.write("%s.zip\r\n.\r\n%s\r\nimport site\r\n" % (tag, winpath(src_in_box)))
    os.makedirs(os.path.join(stage, "bin-win"), exist_ok=True)
    exe = os.path.join(stage, "bin-win", "lpc.exe")
    winlauncher.write(exe, winpath(winpy_in_box.rstrip("/") + "/python.exe"), cache=os.path.join(stage, "dl"))
    return exe


# ---------- boxes ----------

def bench_args(env, runs, warmup, box_paths):
    """bench.py arguments inside a box."""
    b = box_paths
    common = ["--env", env, "-n", str(runs), "--warmup", str(warmup), "--pythonpath", b["src"]]
    if env == "wine-win64":
        return common + ["--wine", "__WINE__", "--lpc", b["bin_win"] + "/lpc.exe", "--bin-dir", b["bin_win"]]
    return common + ["--lpc", b["lpcbin"] + "/lpc", "--python", "/usr/local/bin/python3", "--bin-dir", b["bin_linux"]]


BOX = {"src": "/src", "bin_linux": "/lpbin", "bin_win": "/lpwin", "lpcbin": "/lpcbin", "winpy": "/opt/winpy"}


def docker_argv(env, run_id, stage, src, runs, warmup, cpus="2", memory="2g", slice_name=None, image=None):
    """The docker run command for one box (as a list). Paths are the docker host's (Linux), so posixpath."""
    name = "lpcperf-%s-%s" % (run_id, env.replace(".", ""))
    j = posixpath.join
    # --init: a real init reaps the servers lpc stop ends (without it they stay zombies and `lpc stop` waits its full timeout)
    argv = ["nice", "-n", "19", "ionice", "-c3", "docker", "run", "--rm", "--init", "--name", name, "--label", "lpcperf=1",
            "--network", "none", "--cpus", cpus, "--memory", memory, "--pids-limit", "2048",
            "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:exec,size=1g",
            "-e", "PYTHONPYCACHEPREFIX=/tmp/pyc",
            "-v", "%s:%s:ro" % (src, BOX["src"])]
    if slice_name:
        argv[7:7] = ["--cgroup-parent=%s" % slice_name]
    if env == "wine-win64":
        argv += ["-v", "%s:%s:ro" % (j(stage, "bin-win"), BOX["bin_win"]),
                 "-v", "%s:%s:ro" % (j(stage, "winpy"), BOX["winpy"]),
                 "-e", "WINEPREFIX=/tmp/wp", "-e", "HOME=/tmp/h"]
    else:
        argv += ["-v", "%s:%s:ro" % (j(stage, "bin-linux"), BOX["bin_linux"]),
                 "-v", "%s:%s:ro" % (j(stage, "lpcbin"), BOX["lpcbin"])]
    bench = ["python3", BOX["src"] + "/perf/linux/bench.py"] + bench_args(env, runs, warmup, BOX)
    if env == "wine-win64":
        # first boot of the prefix is not measured; one wineserver stays up for the run (a Windows kernel is always up)
        script = ('W=$(command -v wine64 || command -v wine); mkdir -p /tmp/h; "$W" wineboot -i >/dev/null 2>&1 || true; '
                  'wineserver -p 900 >/dev/null 2>&1 || true; exec %s') % " ".join(shlex.quote(x) for x in bench).replace("__WINE__", '"$W"')
    else:
        script = "exec %s" % " ".join(shlex.quote(x) for x in bench)
    # nice 19 for everything in the box (wineboot and wineserver included), on top of the 2-CPU cap
    argv += [image or IMAGES[env], "nice", "-n", "19", "sh", "-c", script]
    return name, argv


def has_slice(name):
    """The cgroup slice exists, or docker uses the systemd cgroup driver (it then makes the slice on first use)."""
    if not name:
        return False
    if os.path.isdir("/sys/fs/cgroup/%s" % name) or os.path.isdir("/sys/fs/cgroup/systemd/%s" % name):
        return True
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.CgroupDriver}}"], capture_output=True, timeout=30)
        return r.stdout.decode().strip() == "systemd"
    except (OSError, subprocess.TimeoutExpired):
        return False


def wine_build_argv(name, slice_name=None, cpus="2", memory="2g"):
    """The wine image is made in a plain container, not with `docker build`: buildkit runs inside dockerd, where neither
    nice nor a CPU cap reaches it. This container has the same caps as a box (2 CPUs, the slice, nice 19 inside)."""
    argv = ["nice", "-n", "19", "ionice", "-c3", "docker", "run", "--name", name, "--label", "lpcperf=1",
            "--cpus", cpus, "--memory", memory, "--pids-limit", "2048"]
    if slice_name:
        argv.append("--cgroup-parent=%s" % slice_name)
    return argv + [WINE_BASE, "nice", "-n", "19", "sh", "-c", WINE_SETUP]


def ensure_image(env, dry=False, slice_name=None, kill_load=40.0, timeout=1800, run=subprocess.run):
    """The box image: pulled (python:3.12-*), or for wine made once with WINE_SETUP in a capped container and committed.
    The load watch covers the setup container like a box."""
    img = IMAGES[env]
    if run(["docker", "image", "inspect", img], capture_output=True).returncode == 0 or dry:
        return img
    if env != "wine-win64":
        cmd = ["nice", "-n", "19", "ionice", "-c3", "docker", "pull", "-q", img]
        r = run(cmd, capture_output=True, timeout=timeout)
        if r.returncode != 0:
            raise SetupError("docker pull %s failed: %s" % (img, r.stderr.decode("utf-8", "replace")[-400:]))
        return img
    name = "lpcperf-build-%s" % time.strftime("%m%d%H%M%S")
    watch = LoadWatch(name, kill_load)
    watch.start()
    try:
        r = run(wine_build_argv(name, slice_name), capture_output=True, timeout=timeout)
        if watch.killed_at is not None:
            raise SetupError("host load reached %.1f while making %s: stopped" % (watch.killed_at, img))
        if r.returncode != 0:
            raise SetupError("making %s failed: %s" % (img, r.stderr.decode("utf-8", "replace")[-400:]))
        ch = []
        for e in WINE_ENV:
            ch += ["--change", "ENV %s" % e]
        r = run(["docker", "commit"] + ch + [name, img], capture_output=True, timeout=600)
        if r.returncode != 0:
            raise SetupError("docker commit %s failed: %s" % (img, r.stderr.decode("utf-8", "replace")[-400:]))
    except subprocess.TimeoutExpired:
        raise SetupError("making %s timed out after %ss" % (img, timeout))
    finally:
        watch.stop()
        run(["docker", "rm", "-f", name], capture_output=True)      # the setup container this run named, nothing else
    return img


class LoadWatch(threading.Thread):
    """Stops the named container when the host load reaches kill_load."""

    def __init__(self, name, kill_load, every=5.0, reader=load1):
        super().__init__(daemon=True)
        self.name, self.kill_load, self.every, self.reader = name, kill_load, every, reader
        self.killed_at = None
        self._halt = threading.Event()

    def run(self):
        while not self._halt.wait(self.every):
            ld = self.reader()
            if ld is not None and ld >= self.kill_load:
                self.killed_at = ld
                subprocess.run(["docker", "kill", self.name], capture_output=True)
                return

    def stop(self):
        self._halt.set()


def run_box(env, argv, name, kill_load, timeout):
    watch = LoadWatch(name, kill_load)
    watch.start()
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True)
        return {"status": "failed", "reason": "timed out after %ss" % timeout}
    finally:
        watch.stop()
    if watch.killed_at is not None:
        return {"status": "skipped", "reason": "host load reached %.1f (>= %g) while measuring: box stopped" % (watch.killed_at, kill_load)}
    return parse_bench(r.returncode, r.stdout, r.stderr)


def parse_bench(rc, stdout, stderr):
    try:
        res = json.loads(stdout.decode("utf-8", "replace"))
    except ValueError:
        return {"status": "failed", "reason": "bench printed no JSON (exit %s): %s" % (rc, stderr.decode("utf-8", "replace")[-500:])}
    st = "measured" if rc == 0 and res.get("ok") else "failed"
    out = {"status": st, "bench": res}
    if st == "failed":
        out["reason"] = "; ".join("%s: %s" % (e.get("step"), e.get("error")) for e in res.get("errors", []))[:1500] or "exit %s" % rc
    return out


def run_local(env, stage, runs, warmup, timeout):
    """wine-win64 (or a Linux env) on this computer without docker: the same bench.py, host wine / host python."""
    bench = [sys.executable, os.path.join(ROOT, "perf", "linux", "bench.py"), "--env", env + "-local", "-n", str(runs),
             "--warmup", str(warmup), "--pythonpath", ROOT]
    if env == "wine-win64":
        w = shutil.which("wine64") or shutil.which("wine")
        if not w:
            return {"status": "skipped", "reason": "wine is not installed here"}
        bench += ["--wine", w, "--lpc", os.path.join(stage, "bin-win", "lpc.exe"), "--bin-dir", os.path.join(stage, "bin-win")]
        env_vars = dict(os.environ, WINEPREFIX=os.path.join(stage, "wineprefix"), WINEDEBUG="-all",
                        WINEDLLOVERRIDES="winemenubuilder.exe=d", MVK_CONFIG_LOG_LEVEL="0")
        subprocess.run([w, "wineboot", "-i"], env=env_vars, capture_output=True, timeout=600)
        subprocess.run(["wineserver", "-p", "900"], env=env_vars, capture_output=True)
    else:
        bench += ["--bin-dir", os.path.join(stage, "bin-linux")]
        env_vars = dict(os.environ)
    try:
        r = subprocess.run(["nice", "-n", "19"] + bench, env=env_vars, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "failed", "reason": "timed out after %ss" % timeout}
    finally:
        if env == "wine-win64":
            subprocess.run(["wineserver", "-k"], env=env_vars, capture_output=True)
    return parse_bench(r.returncode, r.stdout, r.stderr)


# ---------- report ----------

METRIC_ORDER = ("version_ms", "doctor_json_ms", "spaces_ls_json_ms", "code_cold_ms", "code_reuse_ms", "stop_ms",
                "lpws_version_ms", "python_floor_ms")


def markdown(result):
    envs = result["envs"]
    out = ["| box | metric | p50 ms | p95 ms | budget p50 / p95 | status |", "|---|---|---:|---:|---|---|"]
    for env in ENVS:
        e = envs.get(env)
        if not e:
            continue
        if e["status"] != "measured" and not (e.get("bench") or {}).get("metrics"):
            out.append("| %s | (all) | | | | %s: %s |" % (env, e["status"], e.get("reason", "")))
            continue
        mets = e["bench"]["metrics"]
        rows = {(r["metric"], r["stat"]): r for r in e.get("budget", [])}
        for m in METRIC_ORDER:
            s = mets.get(m)
            if not s or not s.get("n"):
                continue
            b50, b95 = rows.get((m, "p50")), rows.get((m, "p95"))
            lim = "%s / %s" % (b50["budget"] if b50 else "-", b95["budget"] if b95 else "-")
            sts = [r["status"] for r in (b50, b95) if r]
            st = ("OVER" if "over" in sts else "MISSING" if "missing" in sts else
                  "within on retry" if "within-retry" in sts else "within" if sts else "reference")
            out.append("| %s | %s | %.1f | %.1f | %s | %s |" % (env, m, s["p50"], s["p95"], lim, st))
    return "\n".join(out)


# ---------- main ----------

def parse_args(argv):
    ap = argparse.ArgumentParser(prog="perf/linux/docker_perf.py")
    ap.add_argument("--stage", required=True, help="a folder this run owns (binaries, Windows Python, results)")
    ap.add_argument("--src", default=ROOT, help="the checkout to measure (default: this one)")
    ap.add_argument("--envs", default=",".join(ENVS))
    ap.add_argument("--mode", choices=("docker", "local"), default="docker")
    ap.add_argument("--bins", default=None, help="folder with lpws-linux-x64, lpws-windows-x64.exe and SHA256SUMS")
    ap.add_argument("--bin-version", default=BIN_VERSION)
    ap.add_argument("--winpy-zip", default=None, help="a local copy of the embeddable Python zip (sha256-checked)")
    ap.add_argument("-n", "--runs", type=int, default=20)
    ap.add_argument("--warmup", type=int, default=2)
    ap.add_argument("--max-load", type=float, default=30.0)
    ap.add_argument("--kill-load", type=float, default=40.0)
    ap.add_argument("--timeout", type=float, default=1800.0, help="seconds per box")
    ap.add_argument("--budgets", default=BUDGETS)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--out", default=None, help="results JSON (default STAGE/results.json)")
    ap.add_argument("--md", default=None, help="results table (default STAGE/results.md)")
    ap.add_argument("--slice", default=None, help="run the boxes in this cgroup slice when the host has it (docker --cgroup-parent)")
    ap.add_argument("--no-retry", action="store_true", help="count a row over budget without measuring the box once more")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    a.envs = [e.strip() for e in a.envs.split(",") if e.strip()]
    bad = [e for e in a.envs if e not in ENVS]
    if bad:
        ap.error("unknown env %s (known: %s)" % (",".join(bad), ",".join(ENVS)))
    a.stage = os.path.abspath(a.stage)
    a.src = os.path.abspath(a.src)
    a.run_id = a.run_id or time.strftime("%m%d%H%M%S")
    return a


def main(argv=None):
    a = parse_args(sys.argv[1:] if argv is None else argv)
    budgets = load_budgets(a.budgets)
    os.makedirs(a.stage, exist_ok=True)
    result = {"schema": 1, "tool": "perf/linux/docker_perf.py", "mode": a.mode, "run_id": a.run_id, "runs": a.runs,
              "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "max_load": a.max_load, "envs": {}}
    ld = load1()
    ok, why = gate(ld, a.max_load)
    result["load_start"] = ld
    if not ok:
        for env in a.envs:
            result["envs"][env] = {"status": "skipped", "reason": why}
        return finish(result, a, 3)
    try:
        if a.dry_run:
            plan = []
            for env in a.envs:
                name, argv_ = docker_argv(env, a.run_id, a.stage, a.src, a.runs, a.warmup, slice_name=a.slice if has_slice(a.slice) else None)
                plan.append({"env": env, "name": name, "argv": argv_})
            result["plan"] = plan
            return finish(result, a, 0)
        result["binaries"] = stage_bins(a.stage, a.bins, a.bin_version)
        if a.mode == "docker":
            stage_lpc_script(a.stage)
        if "wine-win64" in a.envs:
            src_box = BOX["src"] if a.mode == "docker" else a.src
            py_box = BOX["winpy"] if a.mode == "docker" else os.path.join(a.stage, "winpy")
            stage_winpy(a.stage, src_box, py_box, a.winpy_zip)
    except (SetupError, OSError, winlauncher.LauncherError) as e:
        result["error"] = "setup: %s" % e
        return finish(result, a, 2)
    slice_name = a.slice if has_slice(a.slice) else None
    for env in a.envs:
        ld = load1()
        ok, why = gate(ld, a.max_load)
        if not ok:
            result["envs"][env] = {"status": "skipped", "reason": why, "load": ld}
            continue
        if a.mode == "docker":
            try:
                ensure_image(env, slice_name=slice_name, kill_load=a.kill_load)
            except SetupError as e:
                result["envs"][env] = {"status": "failed", "reason": str(e)}
                continue
        r = measure(env, a, a.run_id, slice_name, budgets)
        r["load_before"] = ld
        if r.get("over") and not a.no_retry:
            ld2 = load1()
            ok2, why2 = gate(ld2, a.max_load)
            if not ok2:
                r["retry"] = {"status": "skipped", "reason": why2}
            else:
                r2 = measure(env, a, a.run_id + "r", slice_name, budgets)
                r2["load_before"] = ld2
                confirm(r, r2)
        result["envs"][env] = r
    sts = [e["status"] for e in result["envs"].values()]
    if "failed" in sts or any(e.get("missing") for e in result["envs"].values()):
        rc = 2
    elif all(s == "skipped" for s in sts):
        rc = 3
    elif any(e.get("over") for e in result["envs"].values()):
        rc = 1
    else:
        rc = 0
    return finish(result, a, rc)


def measure(env, a, run_id, slice_name, budgets):
    """One box, measured and compared: the box result with "budget", "over" and "missing"."""
    if a.mode == "docker":
        name, argv_ = docker_argv(env, run_id, a.stage, a.src, a.runs, a.warmup, slice_name=slice_name)
        r = run_box(env, argv_, name, a.kill_load, a.timeout)
    else:
        r = run_local(env, a.stage, a.runs, a.warmup, a.timeout)
    r["load_after"] = load1()
    if r.get("bench"):
        if env == "wine-win64":
            # bench.py reports the Linux python it runs on; lpc itself runs on the Windows embeddable CPython
            (r["bench"].get("machine") or {})["lpc_python"] = "%s (windows embeddable)" % WINPY_VERSION
        r["budget"] = compare(env, r["bench"].get("metrics") or {}, budgets)
        r["over"] = ["%s %s" % (x["metric"], x["stat"]) for x in r["budget"] if x["status"] == "over"]
        r["missing"] = ["%s %s" % (x["metric"], x["stat"]) for x in r["budget"] if x["status"] == "missing"]
        if r["missing"] and r["status"] == "measured":
            r["reason"] = "budgeted metrics not measured: %s" % ", ".join(r["missing"])
    return r


def confirm(r, r2):
    """Retry-once rule: r's over rows stay over only when r2 (the same box measured again) is over on them too.
    r2 failed or skipped: nothing is confirmed away (the rows stay over)."""
    first = list(r["over"])
    again = set(r2.get("over") or []) if r2.get("status") == "measured" else set(first)
    r["over_first_run"] = first
    r["over"] = [x for x in first if x in again]
    keep = {x.split()[0] for x in first}
    mets = ((r2.get("bench") or {}).get("metrics") or {})
    r["retry"] = {"status": r2.get("status"), "reason": r2.get("reason"), "load_before": r2.get("load_before"),
                  "over": sorted(r2.get("over") or []),
                  "metrics": {m: {k: v for k, v in mets[m].items() if k != "samples"} for m in sorted(keep) if m in mets}}
    for row in r.get("budget", []):
        if row["status"] == "over" and "%s %s" % (row["metric"], row["stat"]) not in r["over"]:
            row["status"] = "within-retry"      # over in the first run only: within when measured again


def finish(result, a, rc):
    result["exit_code"] = rc
    out = a.out or os.path.join(a.stage, "results.json")
    md = a.md or os.path.join(a.stage, "results.md")
    with open(out, "w") as f:
        json.dump(result, f, indent=2)
        f.write("\n")
    if result["envs"] and not a.dry_run:
        with open(md, "w") as f:
            f.write(markdown(result) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "plan"} if not a.dry_run else result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())
