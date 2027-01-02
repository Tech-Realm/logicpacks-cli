"""lpc startup budgets on one box: the commands an agent or a person runs first, timed N times (default 20).

    python3 perf/linux/bench.py --env debian-py3.12 --lpc "/work/bin/lpc" --bin-dir /lpbin -n 20 --out r.json
    python3 perf/linux/bench.py --env wine-win64 --wine wine64 --lpc /work/bin/lpc.exe --bin-dir /lpbin ...
    python3 perf/linux/bench.py --dry-run ...        # the plan as JSON, runs nothing

Runs inside a container (perf/linux/docker_perf.py starts it with --network none) or on any computer.
Metrics (wall ms from the spawn, each after --warmup unmeasured runs):
  python_floor_ms     `python -c pass` (the interpreter lpc runs on; Linux only: the floor the rest sits on)
  lpws_version_ms     `lpws version`: one exec of the native binary (under wine: wine's own start cost)
  version_ms          `lpc --version`
  doctor_json_ms      `lpc doctor --json` with the network off (the LogicPacks API does not answer)
  spaces_ls_json_ms   `lpc spaces ls --json` (local spaces, no account)
  code_cold_ms        `lpc code DIR --json --no-open` in a fresh folder: spawn until the printed URL answers HTTP 200
  code_reuse_ms       the same again while that server runs (it must say reused and keep the pid)
  stop_ms             `lpc stop DIR` after each cold/reuse pair (the port must close)
Every JSON command must exit 0 and print one JSON object with ok true. A failed step is recorded in "errors" and the
exit code is 2; the numbers that were measured are still printed.

stdout of every lpc run goes to a file, not a pipe: under wine the server that `lpc code` starts keeps the unix end of
a pipe open, so reading a pipe to EOF would wait for the server (wine_smoke.py found the same).
Isolation: HOME, LP_HOME, USERPROFILE and the project folders live in a temp folder; LPC_API_BASE points at a closed
port; LPC_NO_BROWSER=1; provider keys are dropped from the environment. Nothing here needs or uses the network.
Stdlib only. Results carry OS/arch/python only (no host names, no hardware).
"""
import argparse
import importlib.util
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCHEMA = 1
METRICS = ("python_floor_ms", "lpws_version_ms", "version_ms", "doctor_json_ms", "spaces_ls_json_ms",
           "code_cold_ms", "code_reuse_ms", "stop_ms")
DEAD_API = "http://127.0.0.1:9"       # the discard port: nothing answers, "the LogicPacks API is down"
DROP_ENV = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
            "REPLICATE_API_TOKEN", "LOGICPACKS_API_KEY", "FAL_KEY", "VAST_API_KEY", "CLOUDFLARE_API_TOKEN",
            "GITHUB_TOKEN", "GH_TOKEN", "PYTHONHOME", "LP_HOME")

_spec = importlib.util.spec_from_file_location("lpc_measure", os.path.join(ROOT, "perf", "lpc", "measure.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)
percentile, summarize, redact, url_from_line, wait_200, port_closed = (
    M.percentile, M.summarize, M.redact, M.url_from_line, M.wait_200, M.port_closed)


class StepError(Exception):
    pass


def winpath(p):
    """A unix path as wine sees it (Z: is the unix root). Absolute unix paths are kept as they are, also when this
    runs on Windows (os.path.abspath would put the current drive in front)."""
    if not p.startswith("/"):
        p = os.path.abspath(p).replace("\\", "/")
    return "Z:" + p.replace("/", "\\")


def machine(wine=None):
    m = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(m, m)
    rel = ".".join(platform.release().split(".")[:2])          # kernel major.minor only: no vendor/build suffix
    info = {"os": platform.system().lower(), "os_release": rel, "arch": arch,
            "python": platform.python_version(), "distro": distro()}
    if wine:
        # under wine lpc runs on a Windows python; this one only runs the harness
        info["harness_python"] = info.pop("python")
        info["wine"] = wine_version(wine)
    return info


def distro():
    """ID and VERSION_ID from /etc/os-release (debian 12, alpine 3.21), or None."""
    try:
        with open("/etc/os-release") as f:
            kv = dict(ln.rstrip("\n").split("=", 1) for ln in f if "=" in ln)
    except OSError:
        return None
    return ("%s %s" % (kv.get("ID", "").strip('"'), kv.get("VERSION_ID", "").strip('"'))).strip() or None


def wine_version(wine):
    try:
        r = subprocess.run([wine, "--version"], capture_output=True, timeout=30)
        return r.stdout.decode("utf-8", "replace").strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


class Box:
    """Runs the lpc under test with the isolated env; every run's stdout/stderr go to files under work/."""

    def __init__(self, a, work):
        self.a, self.work = a, work
        self.wine = a.wine
        self.lpc = shlex.split(a.lpc)
        self.home = os.path.join(work, "home")
        os.makedirs(self.home, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k not in DROP_ENV and not k.startswith("LPC_")}
        conv = winpath if self.wine else (lambda p: p)
        env.update(HOME=conv(self.home), LP_HOME=conv(os.path.join(work, "lp-home")), LPC_NO_BROWSER="1",
                   LPC_API_BASE=DEAD_API, LP_REGISTRY=DEAD_API, LP_AI_URL=DEAD_API + "/ai", LPC_API_TIMEOUT="2")
        if a.bin_dir:
            env["LPC_BIN_DIR"] = conv(a.bin_dir)
        if a.pythonpath:
            env["PYTHONPATH"] = a.pythonpath + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        if self.wine:
            env.update(USERPROFILE=conv(self.home), WINEDEBUG="-all", WINEDLLOVERRIDES="winemenubuilder.exe=d")
        self.env = env
        self.n_out = 0

    def argv(self, args, exe=None):
        base = [exe] if exe else list(self.lpc)
        return ([self.wine] if self.wine else []) + base + list(args)

    def _files(self):
        self.n_out += 1
        return (os.path.join(self.work, ".o%d" % (self.n_out % 4)), os.path.join(self.work, ".e%d" % (self.n_out % 4)))

    def run(self, args, exe=None, want_json=False):
        """(ms, stdout text). StepError on a non-zero exit, a timeout, or (want_json) not one ok:true JSON object."""
        cmd = self.argv(args, exe)
        o, e = self._files()
        with open(o, "wb") as fo, open(e, "wb") as fe:
            try:
                rc, ms = run_timed(cmd, self.a.timeout, env=self.env, cwd=self.work, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe)
            except subprocess.TimeoutExpired:
                raise StepError("%s timed out after %ss" % (show(cmd), self.a.timeout))
            except OSError as ex:
                raise StepError("cannot run %s: %s" % (show(cmd), ex))
        out = read(o)
        if rc != 0:
            raise StepError("%s exited %d: %s" % (show(cmd), rc, tail(read(e) or out)))
        if want_json:
            obj = one_json(out)
            if obj is None or obj.get("ok") is not True:
                raise StepError("%s: want one JSON object with ok true, got: %s" % (show(cmd), tail(out)))
        return ms, out

    def open_until_200(self, folder):
        """`lpc code FOLDER --json --no-open`: ms until the printed URL answers 200; the JSON fields lpc printed."""
        cmd = self.argv(["code", winpath(folder) if self.wine else folder, "--json", "--no-open"])
        o, e = self._files()
        with open(o, "wb") as fo, open(e, "wb") as fe:
            t0 = time.perf_counter()
            try:
                p = subprocess.Popen(cmd, env=self.env, cwd=self.work, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe)
            except OSError as ex:
                raise StepError("cannot run %s: %s" % (show(cmd), ex))
            try:
                url, info = None, {}
                while url is None:
                    for ln in read(o).splitlines():
                        url, info = url_from_line(ln.strip())
                        if url:
                            break
                    if url:
                        break
                    if p.poll() is not None:
                        for ln in read(o).splitlines():          # the last lines may have landed with the exit
                            url, info = url_from_line(ln.strip())
                            if url:
                                break
                        if not url:
                            raise StepError("%s printed no URL (exit %s): %s" % (show(cmd), p.returncode, tail(read(e) or read(o))))
                        break
                    if time.perf_counter() - t0 > self.a.timeout:
                        raise StepError("%s printed no URL in %ss" % (show(cmd), self.a.timeout))
                    time.sleep(0.002)
                try:
                    ready = wait_200(url, t0, self.a.timeout)
                except M.StepError as ex:
                    raise StepError(str(ex))
                p.wait(timeout=self.a.timeout)
            except BaseException:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                raise
        if p.returncode != 0:
            raise StepError("%s exited %d: %s" % (show(cmd), p.returncode, tail(read(e))))
        return ready, info, redact(url)


def run_timed(cmd, timeout, **kw):
    """(returncode, wall ms) of cmd. The timeout is a timer that kills the child, NOT subprocess's wait(timeout): that
    one polls with sleeps of up to 50 ms on Python <= 3.12 (no pidfd), which put every sample on a 50 ms grid
    (measured in a Debian box: python -c pass 64 ms instead of 33). A plain wait() returns the moment the child exits."""
    t0 = time.perf_counter()
    p = subprocess.Popen(cmd, **kw)
    fired = []
    timer = threading.Timer(timeout, lambda: (fired.append(1), p.kill()))
    timer.daemon = True
    timer.start()
    try:
        rc = p.wait()
        ms = (time.perf_counter() - t0) * 1000.0
    finally:
        timer.cancel()
    if fired:
        raise subprocess.TimeoutExpired(cmd, timeout)
    return rc, ms


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def one_json(text):
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) != 1:
        return None
    try:
        obj = json.loads(lines[0])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def show(cmd):
    return " ".join(cmd)


def tail(t, n=500):
    t = redact_tokens(t)
    return t.strip()[-n:]


def redact_tokens(t):
    import re
    t = re.sub(r"(token=)[A-Za-z0-9_\-]+", r"\1<redacted>", t)
    return re.sub(r"#[A-Za-z0-9_\-]{16,}", "#<redacted>", t)


def plan(a):
    lpws = lpws_path(a.bin_dir, bool(a.wine))
    steps = []
    if a.python and not a.wine:
        steps.append({"name": "python_floor_ms", "cmd": [a.python, "-c", "pass"]})
    steps.append({"name": "lpws_version_ms", "cmd": ([a.wine] if a.wine else []) + [lpws, "version"] if lpws else None,
                  "skip": None if lpws else "no lpws in --bin-dir"})
    steps += [{"name": "version_ms", "cmd": ["--version"]},
              {"name": "doctor_json_ms", "cmd": ["doctor", "--json"]},
              {"name": "spaces_ls_json_ms", "cmd": ["spaces", "ls", "--json"]}]
    srv = None if lpws else "no lpws in --bin-dir: code cold/reuse not measured"
    if a.no_server:
        srv = "--no-server"
    steps += [{"name": "code_cold_ms", "cmd": ["code", "<fresh folder>", "--json", "--no-open"], "skip": srv},
              {"name": "code_reuse_ms", "cmd": ["code", "<same folder>", "--json", "--no-open"], "skip": srv},
              {"name": "stop_ms", "cmd": ["stop", "<folder>"], "skip": srv}]
    return {"env": a.env, "lpc": shlex.split(a.lpc), "wine": a.wine, "lpws": lpws, "runs": a.runs, "warmup": a.warmup,
            "steps": steps}


def lpws_path(bin_dir, wine):
    if not bin_dir:
        return None
    p = os.path.join(bin_dir, "lpws.exe" if wine or os.name == "nt" else "lpws")
    return p if os.path.isfile(p) else None


def execute(a, pl, work):
    box = Box(a, work)
    samples, errors, notes = {}, [], {}
    by = {s["name"]: s for s in pl["steps"]}

    def timed(name, fn):
        try:
            for i in range(a.warmup + a.runs):
                ms = fn()
                if i >= a.warmup:
                    samples.setdefault(name, []).append(ms)
        except StepError as ex:
            errors.append({"step": name, "error": str(ex)})

    if "python_floor_ms" in by:
        s = by["python_floor_ms"]
        timed("python_floor_ms", lambda: box.run(s["cmd"][1:], exe=s["cmd"][0])[0])
    if by["lpws_version_ms"]["cmd"]:
        timed("lpws_version_ms", lambda: box.run(["version"], exe=pl["lpws"])[0])
    timed("version_ms", lambda: box.run(["--version"])[0])
    timed("doctor_json_ms", lambda: box.run(["doctor", "--json"], want_json=True)[0])
    timed("spaces_ls_json_ms", lambda: box.run(["spaces", "ls", "--json"], want_json=True)[0])
    if not by["code_cold_ms"]["skip"]:
        started = []
        try:
            for i in range(a.warmup + a.runs):
                keep = i >= a.warmup
                folder = os.path.join(work, "proj-%d" % i)
                os.makedirs(folder)
                started.append(folder)
                cold, ci, url = box.open_until_200(folder)
                if ci.get("reused"):
                    raise StepError("a fresh folder was reported as reused")
                reuse, ri, _u = box.open_until_200(folder)
                if ri.get("reused") is not True or (ci.get("pid") and ri.get("pid") and ri["pid"] != ci["pid"]):
                    raise StepError("the second open did not reuse the server (reused %r, pid %s, was %s)" % (ri.get("reused"), ri.get("pid"), ci.get("pid")))
                stop, _o = box.run(["stop", winpath(folder) if a.wine else folder])
                started.remove(folder)
                port = ci.get("port") or M._port_of(url)
                if port and not port_closed(port, limit_s=10.0 if a.wine else 3.0):
                    raise StepError("port %s still open after lpc stop" % port)
                if keep:
                    samples.setdefault("code_cold_ms", []).append(cold)
                    samples.setdefault("code_reuse_ms", []).append(reuse)
                    samples.setdefault("stop_ms", []).append(stop)
                    if ci.get("ms") is not None:
                        samples.setdefault("code_cold_inproc_ms", []).append(float(ci["ms"]))
                notes["url_example"] = url
        except StepError as ex:
            errors.append({"step": "code", "error": str(ex)})
        finally:
            for folder in started:
                try:
                    box.run(["stop", winpath(folder) if a.wine else folder])
                except StepError:
                    try:
                        box.run(["stop", "--all"])
                    except StepError as ex:
                        errors.append({"step": "cleanup", "error": str(ex)})
    metrics = {k: summarize(v) for k, v in sorted(samples.items())}
    return metrics, errors, notes


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="perf/linux/bench.py", description=__doc__.split("\n")[0])
    ap.add_argument("--env", default="local", help="a label for this box (debian-py3.12, alpine-py3.12, wine-win64)")
    ap.add_argument("--lpc", default=None, help="the lpc command line (default: <this python> -m lp.lpc.main)")
    ap.add_argument("--python", default=None, help="the python lpc runs on, for python_floor_ms (default: this one)")
    ap.add_argument("--pythonpath", default=None, help="put this checkout on PYTHONPATH (default: this checkout when --lpc is not given)")
    ap.add_argument("--bin-dir", default=None, help="folder with lpws (lpws.exe under wine)")
    ap.add_argument("--wine", default=None, help="run lpc and lpws under this wine (wine64 / wine)")
    ap.add_argument("-n", "--runs", type=int, default=20)
    ap.add_argument("--warmup", type=int, default=2)
    ap.add_argument("--timeout", type=float, default=90.0, help="seconds per command")
    ap.add_argument("--no-server", action="store_true", help="skip code cold/reuse/stop")
    ap.add_argument("--out", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep", action="store_true", help="keep the temp folder")
    a = ap.parse_args(argv)
    if a.runs < 1 or a.warmup < 0:
        ap.error("-n must be >= 1 and --warmup >= 0")
    if a.lpc is None:
        a.lpc = "%s -m lp.lpc.main" % shlex.quote(sys.executable)
        a.pythonpath = a.pythonpath or ROOT
    if a.python is None and not a.wine:
        a.python = sys.executable
    return a


def main(argv=None):
    a = parse_args(sys.argv[1:] if argv is None else argv)
    pl = plan(a)
    res = {"schema": SCHEMA, "tool": "perf/linux/bench.py", "env": a.env,
           "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "machine": machine(a.wine),
           "runs": a.runs, "warmup": a.warmup}
    if a.dry_run:
        res["plan"] = pl
        emit(res, a.out)
        return 0
    if a.wine and not shutil.which(a.wine):
        res.update(ok=False, errors=[{"step": "setup", "error": "%s is not installed" % a.wine}], metrics={})
        emit(res, a.out)
        return 2
    work = tempfile.mkdtemp(prefix="lpc-bench-")
    try:
        metrics, errors, notes = execute(a, pl, work)
    finally:
        if not a.keep:
            shutil.rmtree(work, ignore_errors=True)     # the temp folder this run made, nothing else
    res.update(ok=not errors, metrics=metrics, errors=errors, skipped={s["name"]: s["skip"] for s in pl["steps"] if s.get("skip")},
               **notes)
    emit(res, a.out)
    return 0 if not errors else 2


def emit(res, path):
    text = json.dumps(res, indent=2)
    if path:
        with open(path, "w") as f:
            f.write(text + "\n")
    print(text)


if __name__ == "__main__":
    sys.exit(main())
