"""lpc speed: startup, imports, `lpc code .` cold / reuse ready time and `lpc stop`, on this computer.

    python3 perf/lpc/measure.py                      # 10 runs each, JSON on stdout, a table on stderr
    python3 perf/lpc/measure.py -n 3 --out r.json    # fewer runs, JSON into a file too
    python3 perf/lpc/measure.py --dry-run            # what would run (as JSON), runs nothing
    python3 perf/lpc/measure.py --strict             # exit 1 when a number is over its target in perf/lpc/budget.json

What it measures (each after --warmup unmeasured runs):
  1. version_ms     wall time of `lpc --version` (python start + lpc imports + exit); also python_floor_ms (`python -c pass`)
                    and import_ms (`python -c "import lp.lpc.main"`) when lpc is the python package;
  2. help_ms        wall time of `lpc --help`, and a `python -X importtime` profile of it: the top 20 imports by own time and
                    by cumulative time (median of --importtime-runs runs);
  3. cold_ready_ms  `lpc code DIR --json --no-open` in a fresh folder with no server: from the spawn until the printed URL
                    answers HTTP 200 (also cold_exit_ms: until the command exits, and cold_inproc_ms: lpc's own "ms");
  4. reuse_ready_ms the same command again while that server runs (--reuse-per-cold times per cold start), plus an
                    importtime profile of that reuse open (imports_code_reuse);
  5. stop_ms        `lpc stop DIR`, and whether the port really closed.
  6. first_ready_ms (--first-run N) `lpc code DIR` with a fresh copy of the binaries and an empty bytecode cache each time
                    (first run after an install; the OS page cache stays warm: dropping it needs root);
  7. hub_cold_ready_ms / hub_reuse_ready_ms / hub_stop_ms (--hub N) `lpc DIR --json --no-open` (the LogicPacks page) cold,
                    reused, and `lpc stop --all`, with HOME and LP_HOME in the temp folder;
  8. page_weight    (--page-weight) first-load bytes of the code page (and the hub page with --hub): "/" and what it names,
                    gzip on the wire vs no Accept-Encoding, font files, gzip sent unasked, missing Vary.
Results: p50 / p95 / min / max / mean per metric, machine info (OS, OS release, CPU arch, python: nothing else), and the
comparison with perf/lpc/budget.json. The budgets there are TARGETS (status "target"): over a target is reported, and only
fails the run with --strict.

Which lpc: --lpc CMD, else env LPC_UNDER_TEST, else `python -m lp.lpc.main` from this checkout. LPC_UNDER_TEST / --lpc is
either a checkout folder (runs `python -m lp.lpc.main` with PYTHONPATH=that folder) or a command line (shlex-split), e.g.
  LPC_UNDER_TEST=/path/to/lpc-core python3 perf/lpc/measure.py
  LPC_UNDER_TEST="$HOME/.local/bin/lpc" python3 perf/lpc/measure.py   # (not bare `lpc` on a Mac: /usr/sbin/lpc is the printer tool)
Which lpws: --bin-dir DIR or env LPC_BIN_DIR (a real build), else the fake lpws (tests/fixtures/lpc/fake_lpws.py of the lpc
under test, or of this checkout): then the cold/reuse numbers are lpc's own path with a python stand-in server, and the
result says so ("lpws": "fake").

Isolation: a throwaway LP_HOME (lpc's registry, logs, state), LPC_NO_BROWSER=1 and LPC_API_BASE on a closed local port (the
LogicPacks API counts as down, so nothing goes over the network). Another checkout is measured read-only: its bytecode
goes to PYTHONPYCACHEPREFIX in the temp folder (the warm-up run fills it). Every server it starts is stopped at the end. URLs are
recorded without their pair token. --keep-home keeps the temp folder for a look.

Exit codes: 0 measured (targets may be over), 1 --strict and a target is over, 2 a step failed (bad or missing command, no
URL, no 200 within --timeout). JSON goes to stdout in every case (on a setup failure: {"ok": false, "error": ...}).
Stdlib only, runs on Linux, macOS and Windows (the fake lpws needs sh, so without a real build Windows skips steps 3-5).
"""
import argparse
import gzip
import http.client
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BUDGET = os.path.join(HERE, "budget.json")
IS_WIN = sys.platform.startswith("win")
SCHEMA = 1


class StepError(Exception):
    pass


# ---------- numbers ----------

def percentile(xs, q):
    """Linear-interpolated percentile (q in 0..100) of xs, like numpy's default; None for no data."""
    xs = sorted(xs)
    if not xs:
        return None
    if len(xs) == 1:
        return float(xs[0])
    k = (len(xs) - 1) * q / 100.0
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return float(xs[lo] + (xs[hi] - xs[lo]) * (k - lo))


def summarize(xs):
    xs = [float(x) for x in xs if x is not None]
    if not xs:
        return {"n": 0}
    r = lambda v: round(v, 2)
    return {"n": len(xs), "p50": r(percentile(xs, 50)), "p95": r(percentile(xs, 95)), "min": r(min(xs)),
            "max": r(max(xs)), "mean": r(statistics.fmean(xs)), "samples": [r(x) for x in xs]}


def machine():
    """OS and CPU arch only: no hostname, no hardware model, no memory or core counts (results may end up public)."""
    m = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(m, m)
    return {"os": platform.system().lower(), "os_release": platform.release(), "arch": arch,
            "python": platform.python_version()}


# ---------- budgets ----------

def load_budget(path=BUDGET):
    with open(path) as f:
        b = json.load(f)
    check_budget(b)
    return b


def check_budget(b):
    """Raise ValueError when the budget file is malformed."""
    if not isinstance(b, dict) or not isinstance(b.get("metrics"), dict):
        raise ValueError("budget: needs a 'metrics' object")
    for name, spec in b["metrics"].items():
        if not isinstance(spec, dict):
            raise ValueError("budget %s: not an object" % name)
        if spec.get("stat", "p50") not in ("p50", "p95", "min", "max", "mean"):
            raise ValueError("budget %s: unknown stat %r" % (name, spec.get("stat")))
        ms = spec.get("ms")
        if not isinstance(ms, dict) or not ms:
            raise ValueError("budget %s: needs 'ms' {os|'any': number}" % name)
        for k, v in ms.items():
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
                raise ValueError("budget %s: ms[%s] must be a positive number" % (name, k))


def target_for(spec, os_name):
    """The ms target of one budget entry on this OS: its own OS key first, then 'any'; None when it has neither."""
    ms = spec.get("ms") or {}
    if os_name in ms:
        return ms[os_name]
    return ms.get("any")


def compare(metrics, budget, os_name):
    """One row per budget metric: status within | over | no_budget (no target for this OS) | missing (not measured)."""
    rows = []
    for name, spec in sorted(budget["metrics"].items()):
        stat = spec.get("stat", "p50")
        target = target_for(spec, os_name)
        value = (metrics.get(name) or {}).get(stat)
        row = {"metric": name, "stat": stat, "value": value, "target_ms": target, "kind": spec.get("kind", "target")}
        if target is None:
            row["status"] = "no_budget"
        elif value is None:
            row["status"] = "missing"
        else:
            row["status"] = "within" if value < target else "over"
            row["ratio"] = round(value / target, 3)
        rows.append(row)
    return rows


def over_targets(rows):
    return [r for r in rows if r["status"] == "over"]


# ---------- importtime ----------

_IT = re.compile(r"^import time:\s*(\d+)\s*\|\s*(\d+)\s*\|(\s*)(\S.*?)\s*$")


def parse_importtime(text):
    """{module: (self_us, cumulative_us)} from `python -X importtime` stderr (first occurrence of each module)."""
    mods = {}
    for ln in text.splitlines():
        m = _IT.match(ln)
        if m and m.group(4) not in mods:
            mods[m.group(4).strip()] = (int(m.group(1)), int(m.group(2)))
    return mods


def import_report(runs, top=20):
    """Median self/cumulative per module over several parsed runs, the top `top` of each, totals."""
    names = set()
    for r in runs:
        names |= set(r)
    med = {}
    for n in names:
        s = [r[n][0] for r in runs if n in r]
        c = [r[n][1] for r in runs if n in r]
        med[n] = (statistics.median(s), statistics.median(c))
    total = sum(s for s, _c in med.values())
    lp = sum(s for n, (s, _c) in med.items() if n == "lp" or n.startswith("lp."))

    def rows(idx):
        best = sorted(med.items(), key=lambda kv: (-kv[1][idx], kv[0]))[:top]
        return [{"module": n, "self_ms": round(s / 1000.0, 2), "cumulative_ms": round(c / 1000.0, 2)} for n, (s, c) in best]
    return {"runs": len(runs), "modules": len(med), "total_self_ms": round(total / 1000.0, 2),
            "lp_self_ms": round(lp / 1000.0, 2), "top_self": rows(0), "top_cumulative": rows(1)}


# ---------- the lpc under test ----------

def _is_python(path):
    b = os.path.basename(path).lower()
    return b.startswith("python") or b in ("py", "py.exe", "pypy3", "pypy")


def resolve_lpc(spec, python):
    """(argv prefix, pythonpath root or None, label). spec: a checkout folder, a command line, or None (this checkout)."""
    if not spec:
        return [python, "-m", "lp.lpc.main"], ROOT, "checkout:%s" % ROOT
    if os.path.isdir(spec):
        root = os.path.abspath(spec)
        if not os.path.isfile(os.path.join(root, "lp", "lpc", "main.py")):
            raise StepError("%s has no lp/lpc/main.py" % root)
        return [python, "-m", "lp.lpc.main"], root, "checkout:%s" % root
    argv = shlex.split(spec, posix=not IS_WIN)
    if not argv:
        raise StepError("empty lpc command")
    if argv[0].endswith(".py") and os.path.isfile(argv[0]):
        argv = [python] + argv
    else:
        if argv[0] == "lpc" and sys.platform == "darwin" and shutil.which("lpc") == "/usr/sbin/lpc":
            raise StepError("`lpc` here is /usr/sbin/lpc (the macOS printer tool): give the full path of LogicPacks' lpc")
        if not shutil.which(argv[0]):
            raise StepError("lpc command not found or not executable: %s" % argv[0])
    return argv, None, "command:%s" % " ".join(argv)


def importtime_argv(lpc):
    """`lpc` argv with -X importtime, or None when lpc is not a python program we can profile."""
    if _is_python(lpc[0]):
        return [lpc[0], "-X", "importtime"] + lpc[1:]
    path = lpc[0] if os.path.isfile(lpc[0]) else shutil.which(lpc[0])
    if path:
        try:
            with open(path, "rb") as f:
                first = f.readline(200).decode("utf-8", "replace")
        except OSError:
            return None
        if first.startswith("#!") and "python" in first:
            interp = shlex.split(first[2:].strip())
            return interp + ["-X", "importtime", path] + lpc[1:]
    return None


def python_of(lpc):
    """The python that runs lpc (for import_ms / python_floor_ms), or None."""
    it = importtime_argv(lpc)
    return it[0] if it else None


def find_fake_lpws(root):
    for r in (root, ROOT):
        if r:
            p = os.path.join(r, "tests", "fixtures", "lpc", "fake_lpws.py")
            if os.path.isfile(p):
                return p
    return None


def make_fake_bindir(dest, fake, python):
    """A bin folder whose lpws is the fake: `pair` in sh (an exec costs what a native lpws costs), `serve` in python."""
    os.makedirs(dest, exist_ok=True)
    p = os.path.join(dest, "lpws")
    with open(p, "w") as f:
        f.write('#!/bin/sh\nif [ "$1" = pair ]; then\n  st="$3"; mkdir -p "$st"\n'
                '  t=$(od -An -N24 -tx1 /dev/urandom | tr -d " \\n"); echo "$t" >> "$st/pairs"; echo "$t"; exit 0\nfi\n'
                'exec %s %s "$@"\n' % (shlex.quote(python), shlex.quote(fake)))
    os.chmod(p, 0o755)
    return dest


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------- running ----------

class Runner:
    def __init__(self, lpc, env, cwd, timeout=60):
        self.lpc, self.env, self.cwd, self.timeout = lpc, env, cwd, timeout

    def run(self, args, argv=None):
        """(CompletedProcess, wall ms)."""
        cmd = (argv or self.lpc) + list(args)
        t0 = time.perf_counter()
        r = run_cmd(cmd, cwd=self.cwd, env=self.env, timeout=self.timeout)
        ms = (time.perf_counter() - t0) * 1000.0
        if r.returncode != 0:
            raise StepError("%s exited %d: %s" % (" ".join(cmd), r.returncode, _tail(r.stderr or r.stdout)))
        return r, ms

    def open_until_200(self, folder, track=None, limit_s=None, args=None, key=None):
        """Spawn `lpc code FOLDER --json --no-open` (or lpc ARGS); time to the first HTTP 200 on the printed URL and to the exit.

        track: a list of [key, pid] servers that cleanup() must stop with `lpc stop KEY` (key: FOLDER by default, "--all"
        for the hub). The key goes in before the spawn (and its pid as soon as lpc prints it), so a server is stopped even
        when this step fails after lpc started it. limit_s: how long to wait for the 200 (default: the runner's --timeout)."""
        limit_s = self.timeout if limit_s is None else limit_s
        cmd = self.lpc + (list(args) if args else ["code", folder, "--json", "--no-open"])
        key = folder if key is None else key
        entry = None
        if track is not None:
            entry = next((e for e in track if e[0] == key), None)
            if entry is None:
                entry = [key, None]
                track.append(entry)
        t0 = time.perf_counter()
        try:
            p = subprocess.Popen(cmd, cwd=self.cwd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            raise StepError("cannot run %s: %s" % (" ".join(cmd), e))
        url, info, lines = None, {}, []
        try:
            for raw in iter(p.stdout.readline, b""):
                ln = raw.decode("utf-8", "replace").strip()
                lines.append(ln)
                url, info = url_from_line(ln)
                if url:
                    break
            if entry is not None and info.get("pid") and not entry[1]:
                entry[1] = info.get("pid")
            if not url:
                p.wait(timeout=self.timeout)
                raise StepError("%s printed no URL (exit %s): %s" % (" ".join(cmd), p.returncode,
                                                                   _tail(p.stderr.read() or "\n".join(lines).encode())))
            ready = wait_200(url, t0, limit_s)
            rest, err = p.communicate(timeout=self.timeout)
            exit_ms = (time.perf_counter() - t0) * 1000.0
        except BaseException:
            if p.poll() is None:
                p.kill()
                p.wait()
            raise
        if not info:
            for ln in rest.decode("utf-8", "replace").splitlines():
                _u, info2 = url_from_line(ln.strip())
                info = info or info2
        if p.returncode != 0:
            raise StepError("%s exited %d: %s" % (" ".join(cmd), p.returncode, _tail(err)))
        return {"ready_ms": ready, "exit_ms": exit_ms, "inproc_ms": info.get("ms"), "reused": info.get("reused"),
                "pid": info.get("pid"), "port": info.get("port") or _port_of(url), "url": redact(url)}

    def with_env(self, **kv):
        """The same runner with some environment changed."""
        env = dict(self.env)
        env.update(kv)
        return Runner(self.lpc, env, self.cwd, self.timeout)


def url_from_line(ln):
    """(url, json fields) from one stdout line: a JSON object with "url", else the first http(s) URL in it."""
    if ln.startswith("{"):
        try:
            d = json.loads(ln)
        except ValueError:
            d = None
        if isinstance(d, dict) and isinstance(d.get("url"), str):
            return d["url"], d
    m = re.search(r"https?://[^\s\"'<>]+", ln)
    return (m.group(0), {}) if m else (None, {})


def redact(url):
    """The URL without its fragment or query (that is where pair tokens live)."""
    return re.split(r"[#?]", url, maxsplit=1)[0] if url else url


def _port_of(url):
    m = re.match(r"https?://[^/:]+:(\d+)", url or "")
    return int(m.group(1)) if m else None


_NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def wait_200(url, t0, limit_s):
    """ms from t0 until GET url answers 200 (the fragment is never sent); StepError after limit_s."""
    target = redact(url)
    last = None
    while True:
        try:
            with _NOPROXY.open(target, timeout=1.0) as r:
                if r.status == 200:
                    return (time.perf_counter() - t0) * 1000.0
                last = "HTTP %d" % r.status
        except urllib.error.HTTPError as e:
            last = "HTTP %d" % e.code
        except (urllib.error.URLError, OSError) as e:
            last = str(e)
        if time.perf_counter() - t0 > limit_s:
            raise StepError("%s never answered 200 in %.0fs (last: %s)" % (target, limit_s, last))
        time.sleep(0.002)


def port_closed(port, limit_s=3.0):
    t0 = time.time()
    while time.time() - t0 < limit_s:
        s = socket.socket()
        s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", int(port)))
        except OSError:
            return True
        finally:
            s.close()
        time.sleep(0.02)
    return False


def run_cmd(cmd, cwd, env, timeout):
    """subprocess.run with captured output; a command that cannot be started (missing, not executable) is a StepError.
    Raises subprocess.TimeoutExpired at `timeout` seconds, also when the command exited but a child it left behind still
    holds stdout/stderr open (subprocess.run did the same)."""
    # The exit is seen by a plain wait() and the timeout is a timer that kills the child, not subprocess.run(timeout=):
    # on Python <= 3.12 (no pidfd) that waits by polling with sleeps of up to 50 ms, which put every timed sample on a
    # 50 ms grid (perf/linux found it). The pipes are read by two threads that are joined against the same deadline,
    # so a grandchild that keeps a pipe open cannot hold this call past the timeout.
    deadline = time.monotonic() + timeout
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise StepError("cannot run %s: %s" % (" ".join(cmd), e))
    bufs = {}

    def pump(name, f):
        try:
            bufs[name] = f.read()
        except (OSError, ValueError):
            bufs[name] = b""
        finally:
            f.close()

    readers = [threading.Thread(target=pump, args=(n, f), daemon=True) for n, f in (("out", p.stdout), ("err", p.stderr))]
    for t in readers:
        t.start()
    fired = []

    def kill():
        fired.append(1)
        try:
            p.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, kill)
    timer.daemon = True
    timer.start()
    try:
        p.wait()
    finally:
        timer.cancel()
    for t in readers:
        t.join(max(0.0, deadline - time.monotonic()))
    out, err = bufs.get("out", b""), bufs.get("err", b"")
    if fired or any(t.is_alive() for t in readers):
        # the reader threads are daemons: one blocked on a pipe a grandchild holds ends with that child or this process
        raise subprocess.TimeoutExpired(cmd, timeout, out, err)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def _tail(b, n=600):
    t = b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)
    t = re.sub(r"(token=)[A-Za-z0-9_\-]+", r"\1<redacted>", t)
    return t.strip()[-n:]


# ---------- page weight ----------

ASSET_RE = re.compile(r'<(?:script|link|img)\b[^>]*?\b(?:src|href)\s*=\s*["\']([^"\'#][^"\']*)["\']', re.I)
CSS_URL_RE = re.compile(r'url\(\s*["\']?([^"\')]+)["\']?\s*\)', re.I)
FONT_EXT = (".woff2", ".woff", ".ttf", ".otf", ".eot")


def http_fetch(host, port, path, accept_encoding, timeout=5.0):
    """(status, raw body as sent on the wire, lower-case headers). accept_encoding None: no Accept-Encoding header."""
    c = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        c.request("GET", path, headers={} if accept_encoding is None else {"Accept-Encoding": accept_encoding})
        r = c.getresponse()
        body = r.read()
        return r.status, body, {k.lower(): v for k, v in r.getheaders()}
    finally:
        c.close()


def _plain(body, headers):
    if headers.get("content-encoding", "").strip().lower() in ("gzip", "x-gzip"):
        try:
            return gzip.decompress(body)
        except (OSError, EOFError):
            return body
    return body


def _same_origin(ref, base_path):
    """The path of REF when it is on the page's own origin, else None (other hosts, data:, javascript:, mailto:)."""
    ref = ref.strip()
    u = urllib.parse.urlsplit(ref)
    if u.scheme or u.netloc or ref.startswith("//"):
        return None
    return urllib.parse.urljoin(base_path, u.path) + ("?" + u.query if u.query else "")


def page_weight(url, fetch=http_fetch):
    """What a browser downloads on the first load of the page at URL's origin: "/" and the scripts, stylesheets, images
    and fonts it names (fonts also from url(...) in its stylesheets). Each file fetched twice: with Accept-Encoding: gzip
    (the wire bytes a browser gets) and with none (what curl or a probe gets). The pair token is never sent: only "/"
    and the assets, which lpws serves without a sign-in."""
    u = urllib.parse.urlsplit(url)
    host, port = u.hostname or "127.0.0.1", u.port or 80
    files, seen, queue, fonts, errors = [], set(), ["/"], [], []
    while queue:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        try:
            st, gz_body, gz_h = fetch(host, port, path, "gzip")
            st2, id_body, id_h = fetch(host, port, path, None)
        except (OSError, http.client.HTTPException) as e:
            errors.append("%s: %s" % (path, e))
            continue
        if st != 200 or st2 != 200:
            errors.append("%s: HTTP %s / %s" % (path, st, st2))
            continue
        plain = _plain(gz_body, gz_h)
        ctype = gz_h.get("content-type", "").split(";")[0].strip().lower()
        is_font = path.split("?")[0].lower().endswith(FONT_EXT) or ctype.startswith("font/")
        files.append({"path": path, "type": ctype, "wire_gzip": len(gz_body), "wire_no_accept": len(id_body),
                      "plain": len(plain), "encoding_gzip": gz_h.get("content-encoding"),
                      "encoding_no_accept": id_h.get("content-encoding"),
                      "vary_accept_encoding": "accept-encoding" in gz_h.get("vary", "").lower()})
        if is_font:
            fonts.append(path)
        text = plain.decode("utf-8", "replace")
        refs = []
        if ctype == "text/html" or path == "/":
            refs += ASSET_RE.findall(text)
        if ctype in ("text/html", "text/css") or path == "/":
            refs += [r for r in CSS_URL_RE.findall(text) if r.split("?")[0].lower().endswith(FONT_EXT) or ctype == "text/css"]
        for r in refs:
            p = _same_origin(r, path)
            if p and p not in seen:
                queue.append(p)
    tot = lambda k: sum(f[k] for f in files)
    return {"files": files, "wire_gzip_bytes": tot("wire_gzip"), "wire_no_accept_bytes": tot("wire_no_accept"),
            "plain_bytes": tot("plain"), "fonts": fonts, "font_count": len(fonts),
            "gzip_without_asking": sorted(f["path"] for f in files if f["encoding_no_accept"]),
            "missing_vary": sorted(f["path"] for f in files if f["encoding_gzip"] and not f["vary_accept_encoding"]),
            "errors": errors}


# ---------- the plan ----------

def build_plan(args):
    py = args.python
    lpc, root, label = resolve_lpc(args.lpc or os.environ.get("LPC_UNDER_TEST"), py)
    bindir = args.bin_dir or os.environ.get("LPC_BIN_DIR")
    fake = None if bindir else find_fake_lpws(root)
    lpc_py = python_of(lpc)
    steps = []
    if lpc_py:
        steps.append({"name": "python_floor_ms", "runs": args.iterations, "cmd": [lpc_py, "-c", "pass"]})
        if root:
            steps.append({"name": "import_ms", "runs": args.iterations, "cmd": [lpc_py, "-c", "import lp.lpc.main"]})
    steps.append({"name": "version_ms", "runs": args.iterations, "cmd": lpc + ["--version"]})
    steps.append({"name": "help_ms", "runs": args.iterations, "cmd": lpc + ["--help"]})
    it = importtime_argv(lpc)
    steps.append({"name": "importtime", "runs": args.importtime_runs, "cmd": (it + ["--help"]) if it else None,
                  "skip": None if it else "lpc is not a python program here: no import profile"})
    srv_skip = None
    if not bindir and not fake:
        srv_skip = "no lpws: set LPC_BIN_DIR / --bin-dir (no fake_lpws.py found either)"
    elif not bindir and IS_WIN:
        srv_skip = "the fake lpws needs sh: give a real build with --bin-dir on Windows"
    if args.no_server:
        srv_skip = "--no-server"
    for name, cmd, runs in (("cold_ready_ms", ["code", "<fresh folder>", "--json", "--no-open"], args.cold),
                            ("reuse_ready_ms", ["code", "<same folder>", "--json", "--no-open"], args.cold * args.reuse_per_cold),
                            ("stop_ms", ["stop", "<folder>"], args.cold)):
        steps.append({"name": name, "runs": runs, "cmd": lpc + cmd, "skip": srv_skip})
    steps.append({"name": "first_ready_ms", "runs": args.first_run, "cmd": lpc + ["code", "<fresh folder>", "--json", "--no-open"],
                  "skip": ("--first-run 0" if not args.first_run else srv_skip),   # the person's own 0 is the reason first
                  "what": "fresh copy of the binaries and an empty bytecode cache each time"})
    for name, cmd, runs in (("hub_cold_ready_ms", ["<fresh folder>", "--json", "--no-open"], args.hub),
                            ("hub_reuse_ready_ms", ["<same folder>", "--json", "--no-open"], args.hub * args.reuse_per_cold),
                            ("hub_stop_ms", ["stop", "--all"], args.hub)):
        steps.append({"name": name, "runs": runs, "cmd": lpc + cmd, "skip": ("--hub 0" if not args.hub else srv_skip)})
    steps.append({"name": "page_weight", "runs": 1, "cmd": None,
                  "skip": ("no --page-weight" if not args.page_weight else srv_skip)})
    return {"lpc": label, "lpc_argv": lpc, "pythonpath": root, "lpws": ("real:%s" % bindir) if bindir else ("fake" if fake else None),
            "bin_dir": bindir, "fake_lpws": fake, "warmup": args.warmup, "steps": steps}


def execute(plan, args, home):
    env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k not in ("LOGICPACKS_API_KEY", "LP_HOME")}
    env.update(LP_HOME=os.path.join(home, "lp-home"), LPC_NO_BROWSER="1",
               LPC_API_BASE="http://127.0.0.1:%d" % closed_port())       # the LogicPacks API is down: no network
    if plan["pythonpath"] and os.path.realpath(plan["pythonpath"]) != os.path.realpath(ROOT):
        env["PYTHONPYCACHEPREFIX"] = os.path.join(home, "pycache")     # read-only on someone else's checkout
    if plan["pythonpath"]:
        env["PYTHONPATH"] = plan["pythonpath"] + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    bindir = plan["bin_dir"]
    if not bindir and plan["fake_lpws"] and not IS_WIN:
        bindir = make_fake_bindir(os.path.join(home, "bin"), plan["fake_lpws"], args.python)
    if bindir:
        env["LPC_BIN_DIR"] = bindir
    cwd = plan["pythonpath"] or os.getcwd()
    run = Runner(plan["lpc_argv"], env, cwd, timeout=args.timeout)
    samples, errors, imports, started = {}, [], None, []
    weights = {}

    def timed(name, cmd, runs):
        for i in range(args.warmup + runs):
            _r, ms = run.run([], argv=cmd)
            if i >= args.warmup:
                samples.setdefault(name, []).append(ms)

    by = {s["name"]: s for s in plan["steps"]}
    for name in ("python_floor_ms", "import_ms", "version_ms", "help_ms"):
        s = by.get(name)
        if s:
            try:
                timed(name, s["cmd"], s["runs"])
            except (StepError, subprocess.TimeoutExpired) as e:
                errors.append({"step": name, "error": str(e)})
    s = by["importtime"]
    it_argv = s["cmd"][:-1] if s["cmd"] else None
    imports_code = None
    if s["cmd"]:
        try:
            imports = profile_imports(s["cmd"], cwd, env, args)
        except (StepError, subprocess.TimeoutExpired) as e:
            errors.append({"step": "importtime", "error": str(e)})
    if not by["cold_ready_ms"]["skip"]:
        t_srv = time.perf_counter()
        try:
            for i in range(args.warmup + args.cold):
                keep = i >= args.warmup
                folder = os.path.join(home, "proj-%d" % i)
                os.makedirs(folder)
                c = run.open_until_200(folder, track=started)
                if c["reused"]:
                    raise StepError("a fresh folder was reported as reused")
                if keep:
                    for k in ("ready", "exit", "inproc"):
                        samples.setdefault("cold_%s_ms" % k, []).append(c["%s_ms" % k])
                if keep and "code" not in weights and not by["page_weight"]["skip"]:
                    weights["code"] = page_weight(c["url"])
                if keep and imports_code is None and s["cmd"]:
                    imports_code = profile_imports(it_argv + ["code", folder, "--json", "--no-open"], cwd, env, args)
                for _ in range(args.reuse_per_cold):
                    u = run.open_until_200(folder, track=started)
                    if u["reused"] is False or (c["pid"] and u["pid"] and u["pid"] != c["pid"]):
                        raise StepError("the second open started a new server (pid %s, was %s)" % (u["pid"], c["pid"]))
                    if keep:
                        for k in ("ready", "exit", "inproc"):
                            samples.setdefault("reuse_%s_ms" % k, []).append(u["%s_ms" % k])
                _r, ms = run.run(["stop", folder])
                started[:] = [e for e in started if e[0] != folder]
                closed = port_closed(c["port"]) if c["port"] else None
                if closed is False:
                    raise StepError("port %s still open after lpc stop" % c["port"])
                if keep:
                    samples.setdefault("stop_ms", []).append(ms)
        except (StepError, subprocess.TimeoutExpired) as e:
            errors.append({"step": "server", "error": str(e), "secs": round(time.perf_counter() - t_srv, 1)})
        finally:
            cleanup(run, started, errors)
    if not by["first_ready_ms"]["skip"]:
        first_run(run, bindir, home, args, samples, errors)
    if not by["hub_cold_ready_ms"]["skip"]:
        hub_runs(run, home, args, samples, errors, weights if not by["page_weight"]["skip"] else None)
    metrics = {k: summarize(v) for k, v in sorted(samples.items())}
    return metrics, imports, imports_code, errors, weights


def first_run(run, bindir, home, args, samples, errors):
    """`lpc code DIR` the way a first run after an install sees it: each time a fresh copy of the binaries (new files:
    macOS checks a binary's signature again on its first exec) and an empty PYTHONPYCACHEPREFIX (no bytecode at all, not
    even the standard library's: an upper bound, an install leaves the stdlib compiled). The page cache stays warm:
    dropping it needs root (`purge`), so this is not a cold boot."""
    started = []
    try:
        for i in range(args.first_run):
            env = {"PYTHONPYCACHEPREFIX": os.path.join(home, "pyc-first-%d" % i)}
            fresh = None
            if bindir:
                fresh = os.path.join(home, "bin-first-%d" % i)
                shutil.copytree(bindir, fresh, symlinks=True)
                env["LPC_BIN_DIR"] = fresh
            r1 = run.with_env(**env)
            folder = os.path.join(home, "first-%d" % i)
            os.makedirs(folder)
            c = r1.open_until_200(folder, track=started)
            if c["reused"]:
                raise StepError("a fresh folder was reported as reused")
            for k in ("ready", "exit", "inproc"):
                samples.setdefault("first_%s_ms" % k, []).append(c["%s_ms" % k])
            r1.run(["stop", folder])
            started[:] = [e for e in started if e[0] != folder]
            if c["port"] and port_closed(c["port"]) is False:
                raise StepError("port %s still open after lpc stop" % c["port"])
            for d in (fresh, env["PYTHONPYCACHEPREFIX"]):
                if d:
                    shutil.rmtree(d, ignore_errors=True)      # made above, inside this run's temp folder
    except (StepError, subprocess.TimeoutExpired, OSError) as e:
        errors.append({"step": "first_run", "error": str(e)})
    finally:
        cleanup(run, started, errors)


def hub_runs(run, home, args, samples, errors, weights):
    """`lpc DIR --json --no-open` (the LogicPacks page, lpws hub): cold (no hub running, first open of a fresh folder,
    which includes lpc's folder setup), reuse (the hub runs), and `lpc stop --all`. The hub keeps its state per user,
    so it runs with HOME in this run's temp folder and LP_HOME=$HOME/.logicpacks: lpc looks for hub.json under
    $HOME/.logicpacks/hub while lpws hub writes it under $LP_HOME/hub, so both must be the same folder."""
    hub_home = os.path.join(home, "hub-home")
    os.makedirs(hub_home)
    hr = run.with_env(HOME=hub_home, USERPROFILE=hub_home, LP_HOME=os.path.join(hub_home, ".logicpacks"))
    started = []
    try:
        for i in range(args.warmup + args.hub):
            keep = i >= args.warmup
            folder = os.path.join(home, "hub-proj-%d" % i)
            os.makedirs(folder)
            argv = [folder, "--json", "--no-open"]
            c = hr.open_until_200(folder, track=started, args=argv, key="--all")
            if c["reused"]:
                raise StepError("a hub was already running before the cold open")
            if keep:
                for k in ("ready", "exit", "inproc"):
                    samples.setdefault("hub_cold_%s_ms" % k, []).append(c["%s_ms" % k])
                if weights is not None and "hub" not in weights:
                    weights["hub"] = page_weight(c["url"])
            for _ in range(args.reuse_per_cold):
                u = hr.open_until_200(folder, track=started, args=argv, key="--all")
                if u["reused"] is False:
                    raise StepError("the second open started a new hub")
                if keep:
                    for k in ("ready", "exit", "inproc"):
                        samples.setdefault("hub_reuse_%s_ms" % k, []).append(u["%s_ms" % k])
            _r, ms = hr.run(["stop", "--all"])
            started[:] = []
            if c["port"] and port_closed(c["port"]) is False:
                raise StepError("hub port %s still open after lpc stop --all" % c["port"])
            if c["pid"] and pid_alive(c["pid"]):
                time.sleep(0.3)
                if pid_alive(c["pid"]):
                    raise StepError("hub pid %s still alive after lpc stop --all" % c["pid"])
            if keep:
                samples.setdefault("hub_stop_ms", []).append(ms)
    except (StepError, subprocess.TimeoutExpired, OSError) as e:
        errors.append({"step": "hub", "error": str(e)})
    finally:
        cleanup(hr, started, errors)


def cleanup(run, started, errors):
    """Never leave a server behind: `lpc stop DIR`, else `lpc stop --all` (only this run's temp LP_HOME), else end the
    pid that lpc reported for that folder."""
    for folder, pid in started:
        for args in (["stop", folder], ["stop", "--all"]):
            try:
                run.run(args)
                break
            except (StepError, subprocess.TimeoutExpired) as e:
                errors.append({"step": "cleanup", "error": str(e)})
        if pid and pid_alive(pid):
            time.sleep(0.3)
            if pid_alive(pid):
                try:
                    _kill(pid)
                    errors.append({"step": "cleanup", "error": "killed pid %s (lpc stop left it running)" % pid})
                except OSError:
                    pass


def pid_alive(pid):
    if IS_WIN:
        return _win_pid_alive(pid)
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _win_pid_alive(pid):
    """Windows: OpenProcess + GetExitCodeProcess (259 = STILL_ACTIVE)."""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))         # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
        finally:
            k32.CloseHandle(h)
    except (OSError, ValueError, AttributeError):
        return False


def _kill(pid):
    """End pid: SIGKILL on POSIX, TerminateProcess on Windows (os.kill with SIGTERM does that there)."""
    os.kill(int(pid), signal.SIGTERM if IS_WIN else signal.SIGKILL)


def profile_imports(cmd, cwd, env, args):
    """import_report over --importtime-runs runs of cmd under -X importtime (after one warm-up run)."""
    runs = []
    for i in range(1 + args.importtime_runs):
        r = run_cmd(cmd, cwd=cwd, env=env, timeout=args.timeout)
        if r.returncode != 0:
            raise StepError("importtime run exited %d: %s" % (r.returncode, _tail(r.stderr)))
        if i:                          # the first run warms the bytecode cache
            runs.append(parse_importtime(r.stderr.decode("utf-8", "replace")))
    return import_report(runs, top=args.top)


def human_table(res):
    out = ["lpc speed on %s/%s (python %s), lpc %s, lpws %s" % (res["machine"]["os"], res["machine"]["arch"],
                                                             res["machine"]["python"], res["lpc"], res["lpws"])]
    targets = {r["metric"]: r for r in res.get("budget", [])}
    for name, m in res["metrics"].items():
        if not m.get("n"):
            continue
        t = targets.get(name)
        tt = ""
        if t and t["target_ms"] is not None:
            tt = "  target %s < %g ms: %s" % (t["stat"], t["target_ms"], t["status"].upper() if t["status"] == "over" else t["status"])
        out.append("  %-18s p50 %8.1f  p95 %8.1f  (n=%d)%s" % (name, m["p50"], m["p95"], m["n"], tt))
    imp = res.get("imports")
    if imp:
        out.append("  imports for --help: %.1f ms own time in %d modules (lp.*: %.1f ms). Top by own time:"
                   % (imp["total_self_ms"], imp["modules"], imp["lp_self_ms"]))
        for r in imp["top_self"][:10]:
            out.append("    %7.2f ms  %s (cumulative %.2f)" % (r["self_ms"], r["module"], r["cumulative_ms"]))
    imp = res.get("imports_code_reuse")
    if imp:
        out.append("  imports for `lpc code DIR` (reuse): %.1f ms own time in %d modules (lp.*: %.1f ms). Top by own time:"
                   % (imp["total_self_ms"], imp["modules"], imp["lp_self_ms"]))
        for r in imp["top_self"][:10]:
            out.append("    %7.2f ms  %s (cumulative %.2f)" % (r["self_ms"], r["module"], r["cumulative_ms"]))
    for kind, w in sorted((res.get("page_weight") or {}).items()):
        out.append("  %s page first load: %d B gzip on the wire (%d files, %d B unpacked), %d B with no Accept-Encoding, %d fonts"
                   % (kind, w["wire_gzip_bytes"], len(w["files"]), w["plain_bytes"], w["wire_no_accept_bytes"], w["font_count"]))
        if w["gzip_without_asking"]:
            out.append("    gzip sent without Accept-Encoding: %s" % ", ".join(w["gzip_without_asking"]))
        if w["missing_vary"]:
            out.append("    gzip without Vary: Accept-Encoding: %s" % ", ".join(w["missing_vary"]))
    for e in res["errors"]:
        out.append("  ERROR %s: %s" % (e["step"], e["error"]))
    return "\n".join(out)


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="perf/lpc/measure.py", description="lpc startup and ready-time measurements")
    ap.add_argument("-n", "--iterations", type=int, default=10, help="runs of --version / --help / imports (default 10)")
    ap.add_argument("--cold", type=int, default=None, help="cold starts (default: --iterations)")
    ap.add_argument("--reuse-per-cold", type=int, default=3, help="reuse opens after each cold start (default 3)")
    ap.add_argument("--warmup", type=int, default=1, help="unmeasured runs first (default 1)")
    ap.add_argument("--importtime-runs", type=int, default=3)
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--lpc", help="the lpc under test (a checkout folder or a command line); default env LPC_UNDER_TEST")
    ap.add_argument("--bin-dir", help="folder with a real lpws build (default env LPC_BIN_DIR, else the fake lpws)")
    ap.add_argument("--python", default=sys.executable, help="python for `-m lp.lpc.main` (default: this one)")
    ap.add_argument("--budget", default=BUDGET)
    ap.add_argument("--out", help="write the JSON here too")
    ap.add_argument("--no-server", action="store_true", help="skip steps 3-5 (cold / reuse / stop) and 6-8")
    ap.add_argument("--first-run", type=int, default=0, help="first-run opens: fresh binary copy + empty bytecode cache each (default 0)")
    ap.add_argument("--hub", type=int, default=0, help="cold opens of the LogicPacks page (lpc DIR), each with --reuse-per-cold reuses and a stop (default 0)")
    ap.add_argument("--page-weight", action="store_true", help="first-load bytes of the code page (and the hub page with --hub), gzip vs no Accept-Encoding")
    ap.add_argument("--timeout", type=float, default=60.0, help="seconds per command")
    ap.add_argument("--strict", action="store_true", help="exit 1 when a measured number is over its target")
    ap.add_argument("--dry-run", action="store_true", help="print the plan as JSON, run nothing")
    ap.add_argument("--keep-home", action="store_true", help="keep the temp LP_HOME (its path is in the JSON)")
    ap.add_argument("-q", "--quiet", action="store_true", help="no table on stderr")
    a = ap.parse_args(argv)
    if a.cold is None:
        a.cold = a.iterations
    for k in ("iterations", "cold", "importtime_runs", "top"):
        if getattr(a, k) < 1:
            ap.error("--%s must be at least 1" % k.replace("_", "-"))
    if a.first_run < 0 or a.hub < 0:
        ap.error("--first-run and --hub must be >= 0")
    if a.reuse_per_cold < 1 or a.warmup < 0:
        ap.error("--reuse-per-cold must be >= 1 and --warmup >= 0")
    return a


def write_json(res, path):
    text = json.dumps(res, indent=2, sort_keys=False)
    home = os.path.expanduser("~")
    if len(home) > 1:          # results get committed: the machine's home folder (a user name) becomes ~
        text = text.replace(json.dumps(home)[1:-1], "~")
    if path:
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        with open(path, "w") as f:
            f.write(text + "\n")
    print(text)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        budget = load_budget(args.budget)
        plan = build_plan(args)
    except (StepError, ValueError, OSError) as e:
        sys.stderr.write("measure.py: %s\n" % e)
        print(json.dumps({"schema": SCHEMA, "tool": "perf/lpc/measure.py", "ok": False, "error": str(e),
                          "errors": [{"step": "setup", "error": str(e)}]}, indent=2))
        return 2
    mach = machine()
    res = {"schema": SCHEMA, "tool": "perf/lpc/measure.py", "dry_run": bool(args.dry_run),
           "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "machine": mach, "lpc": plan["lpc"],
           "lpws": plan["lpws"], "budget_status": budget.get("status", "target")}
    if args.dry_run:
        res["plan"] = plan
        res["budget"] = compare({}, budget, mach["os"])
        write_json(res, args.out)
        return 0
    home = tempfile.mkdtemp(prefix="lpc-perf-")
    try:
        metrics, imports, imports_code, errors, weights = execute(plan, args, home)
    finally:
        if args.keep_home:
            sys.stderr.write("measure.py: kept %s\n" % home)
        else:
            shutil.rmtree(home, ignore_errors=True)          # the temp folder this run made, nothing else
    rows = compare(metrics, budget, mach["os"])
    res.update(metrics=metrics, imports=imports, imports_code_reuse=imports_code, page_weight=weights or None, budget=rows, over=[r["metric"] for r in over_targets(rows)], errors=errors)
    if args.keep_home:
        res["home"] = home
    write_json(res, args.out)
    if not args.quiet:
        sys.stderr.write(human_table(res) + "\n")
    if errors:
        return 2
    return 1 if (args.strict and res["over"]) else 0


if __name__ == "__main__":
    sys.exit(main())
