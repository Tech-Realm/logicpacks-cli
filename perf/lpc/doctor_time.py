"""How long `lpc doctor` takes, and where the time goes on the network (DNS, connect, TLS, HTTP).

    python3 perf/lpc/doctor_time.py --lpc /path/to/checkout            # 10 runs, JSON on stdout, a table on stderr
    python3 perf/lpc/doctor_time.py --lpc CHECKOUT -n 20 --out r.json --label alpine-bridge

What it measures (--runs each, after --warmup unmeasured runs):
  doctor_ms          wall time of `python -m lp.lpc.main doctor --json`, a fresh LP_HOME each run (no cached API answer, so
                     doctor probes the LogicPacks API every time: the first `lpc doctor` on a computer);
  doctor_api_off_ms  the same with LPC_API_OFF=1 (doctor without any network): doctor_ms minus this is the API probe;
  dns_ms             getaddrinfo(host, 443) for the API host (AF_UNSPEC, what urllib does), plus dns_a_ms / dns_aaaa_ms
                     (IPv4 / IPv6 only: musl asks both at once, glibc too unless told otherwise);
  connect_ms, tls_ms, http_ms  TCP connect to the first address, TLS handshake, GET /v1/health until the status line
                     (each with lpc's own 0.8 s timeout; a step that fails is counted with its error and the next is skipped).
The API host comes from --base, else what lpc itself would use (LPC_API_BASE, LP_REGISTRY, https://api.logicpacks.io).
getaddrinfo has no timeout of its own: socket timeouts (lpc's 0.8 s) do not bound it. That is why this tool times it alone.
Machine info: OS, release, arch, libc (glibc/musl), python, the resolver's options (attempts/timeout/ndots and how many
nameservers and search domains, never their addresses). Nothing else about the computer is recorded.

Exit codes: 0 measured, 2 setup failed (no lpc checkout, doctor failed to run). Stdlib only.
"""
import argparse
import glob
import json
import os
import platform
import shutil
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse

SCHEMA = 1
TIMEOUT = 0.8            # lp/lpc/api.py TIMEOUT


def percentile(xs, q):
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
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "p50": round(percentile(xs, 50), 2), "p95": round(percentile(xs, 95), 2),
            "min": round(min(xs), 2), "max": round(max(xs), 2), "mean": round(statistics.fmean(xs), 2)}


def libc():
    if glob.glob("/lib/ld-musl-*"):
        return "musl"
    if sys.platform == "darwin":
        return "libSystem"
    if sys.platform.startswith("win"):
        return "msvcrt"
    name, ver = platform.libc_ver()
    return ("%s %s" % (name, ver)).strip() or "unknown"


def resolver(path="/etc/resolv.conf"):
    """Options of the system resolver: counts only, never addresses or names."""
    try:
        with open(path) as f:
            lines = [ln.split() for ln in f if ln.strip() and not ln.lstrip().startswith(("#", ";"))]
    except OSError:
        return None
    opts = [w for ln in lines if ln[0] == "options" for w in ln[1:]]
    search = [w for ln in lines if ln[0] in ("search", "domain") for w in ln[1:]]
    return {"nameservers": sum(1 for ln in lines if ln[0] == "nameserver"), "search_domains": len(search), "options": opts}


def machine():
    return {"os": sys.platform, "os_release": platform.release(), "arch": platform.machine(), "libc": libc(),
            "python": platform.python_version(), "resolver": resolver()}


def api_base(explicit=None):
    if explicit:
        return explicit.rstrip("/")
    return (os.environ.get("LPC_API_BASE") or os.environ.get("LP_REGISTRY") or "https://api.logicpacks.io").rstrip("/")


def _ms(t0):
    return (time.perf_counter() - t0) * 1000.0


def net_breakdown(base, timeout=TIMEOUT):
    """One pass: {"dns_ms", "dns_a_ms", "dns_aaaa_ms", "connect_ms", "tls_ms", "http_ms", "status", "errors"}.
    Times are None where the step did not run."""
    u = urllib.parse.urlsplit(base)
    host, https = u.hostname, u.scheme == "https"
    port = u.port or (443 if https else 80)
    r = {"dns_ms": None, "dns_a_ms": None, "dns_aaaa_ms": None, "connect_ms": None, "tls_ms": None, "http_ms": None,
         "status": None, "family": None, "errors": {}, "no_record": {}}
    addrs = None
    for key, fam in (("dns_ms", socket.AF_UNSPEC), ("dns_a_ms", socket.AF_INET), ("dns_aaaa_ms", socket.AF_INET6)):
        t0 = time.perf_counter()
        try:
            got = socket.getaddrinfo(host, port, fam, socket.SOCK_STREAM)
            r[key] = _ms(t0)
            if fam == socket.AF_UNSPEC:
                addrs = got
        except OSError as e:
            r[key] = _ms(t0)                    # a failed lookup still cost this long
            # no A or no AAAA for the host (an IPv4-only name, an IP literal on Linux) is normal, not an error; only the
            # lookup urllib does (AF_UNSPEC) failing is
            (r["errors"] if fam == socket.AF_UNSPEC else r["no_record"])[key] = type(e).__name__ + ": " + str(e)
    if not addrs:
        return r
    fam, stype, proto, _c, sa = addrs[0]
    r["family"] = "ipv6" if fam == socket.AF_INET6 else "ipv4"
    s = socket.socket(fam, stype, proto)
    s.settimeout(timeout)
    try:
        t0 = time.perf_counter()
        try:
            s.connect(sa)
            r["connect_ms"] = _ms(t0)
        except OSError as e:
            r["connect_ms"] = _ms(t0)
            r["errors"]["connect_ms"] = type(e).__name__ + ": " + str(e)
            return r
        conn = s
        if https:
            t0 = time.perf_counter()
            try:
                conn = ssl.create_default_context().wrap_socket(s, server_hostname=host)
                r["tls_ms"] = _ms(t0)
            except (OSError, ssl.SSLError) as e:
                r["tls_ms"] = _ms(t0)
                r["errors"]["tls_ms"] = type(e).__name__ + ": " + str(e)
                return r
        t0 = time.perf_counter()
        try:
            conn.sendall(("GET /v1/health HTTP/1.1\r\nHost: %s\r\nUser-Agent: lpc\r\nConnection: close\r\n\r\n" % host).encode())
            first = conn.recv(64)
            r["http_ms"] = _ms(t0)
            parts = first.split(b" ", 2)
            r["status"] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        except OSError as e:
            r["http_ms"] = _ms(t0)
            r["errors"]["http_ms"] = type(e).__name__ + ": " + str(e)
        try:
            conn.close()
        except OSError:
            pass
    finally:
        s.close()
    return r


def doctor_once(python, root, extra_env, timeout, pyc):
    """(wall ms, exit code, the api row of doctor's JSON or None). A fresh LP_HOME: no cached API answer."""
    home = tempfile.mkdtemp(prefix="lpc-doctor-")
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k not in ("LP_HOME", "LOGICPACKS_API_KEY")}
        env.update(LP_HOME=os.path.join(home, "lp"), PYTHONPATH=root, PYTHONPYCACHEPREFIX=pyc)
        env.update(extra_env)
        t0 = time.perf_counter()
        p = subprocess.run([python, "-m", "lp.lpc.main", "doctor", "--json"], cwd=root, env=env, capture_output=True,
                           timeout=timeout)
        ms = _ms(t0)
        api = None
        try:
            for c in json.loads(p.stdout.decode("utf-8", "replace") or "{}").get("checks", []):
                if c.get("group") == "logicpacks" and c.get("name") == "api":
                    api = {"ok": c.get("ok"), "detail": c.get("detail")}
        except ValueError:
            pass
        return ms, p.returncode, api
    finally:
        shutil.rmtree(home, ignore_errors=True)     # made above


def run(args):
    pyc = tempfile.mkdtemp(prefix="lpc-doctor-pyc-")      # bytecode for the checkout under test (read-only), kept across runs
    try:
        return _run(args, pyc)
    finally:
        shutil.rmtree(pyc, ignore_errors=True)        # made above


def _run(args, pyc):
    root = os.path.abspath(args.lpc)
    if not os.path.isfile(os.path.join(root, "lp", "lpc", "main.py")):
        raise SystemExit("no lp/lpc/main.py under %s" % root)
    base = api_base(args.base)
    extra = {"LPC_API_BASE": base} if args.base else {}
    samples, errors, api_rows, nets = {}, [], [], []
    for i in range(args.warmup + args.runs):
        keep = i >= args.warmup
        for name, env in (("doctor_ms", extra), ("doctor_api_off_ms", dict(extra, LPC_API_OFF="1"))):
            try:
                ms, rc, api = doctor_once(args.python, root, env, args.timeout, pyc)
            except subprocess.TimeoutExpired:
                errors.append({"step": name, "error": "timed out after %ss" % args.timeout})
                continue
            if rc != 0:
                errors.append({"step": name, "error": "doctor exited %d" % rc})
                continue
            if keep:
                samples.setdefault(name, []).append(ms)
                if name == "doctor_ms" and api:
                    api_rows.append(api)
        n = net_breakdown(base, timeout=TIMEOUT)
        if keep:
            nets.append(n)
            for k in ("dns_ms", "dns_a_ms", "dns_aaaa_ms", "connect_ms", "tls_ms", "http_ms"):
                if n[k] is not None:
                    samples.setdefault(k, []).append(n[k])
    if samples.get("doctor_ms") and samples.get("doctor_api_off_ms"):
        samples["api_probe_ms"] = [max(0.0, a - b) for a, b in zip(samples["doctor_ms"], samples["doctor_api_off_ms"])]
    net_errors = {}
    for n in nets:
        for k, e in n["errors"].items():
            net_errors.setdefault(k, {}).setdefault(e, 0)
            net_errors[k][e] += 1
    return {"schema": SCHEMA, "tool": "perf/lpc/doctor_time.py", "label": args.label,
            "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "machine": machine(),
            "api_host": urllib.parse.urlsplit(base).hostname, "runs": args.runs,
            "metrics": {k: summarize(v) for k, v in sorted(samples.items())},
            "http_status": sorted({n["status"] for n in nets if n["status"] is not None}),
            "families": sorted({n["family"] for n in nets if n["family"]}),
            "net_errors": net_errors,
            "doctor_api_row": api_rows[-1] if api_rows else None, "errors": errors}


def table(res):
    out = ["lpc doctor on %s %s/%s (%s, python %s) [%s]" % (res["machine"]["os"], res["machine"]["os_release"],
           res["machine"]["arch"], res["machine"]["libc"], res["machine"]["python"], res["label"] or "-")]
    for k, m in res["metrics"].items():
        if m.get("n"):
            out.append("  %-18s p50 %9.1f  p95 %9.1f  max %9.1f  (n=%d)" % (k, m["p50"], m["p95"], m["max"], m["n"]))
    for k, errs in res["net_errors"].items():
        for e, c in errs.items():
            out.append("  %s failed %dx: %s" % (k, c, e))
    if res["doctor_api_row"]:
        out.append("  doctor says: api %s" % res["doctor_api_row"]["detail"])
    for e in res["errors"]:
        out.append("  ERROR %s: %s" % (e["step"], e["error"]))
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="perf/lpc/doctor_time.py", description="lpc doctor time and its network breakdown")
    ap.add_argument("--lpc", required=True, help="an lpc checkout (a folder with lp/lpc/main.py)")
    ap.add_argument("-n", "--runs", type=int, default=10)
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--base", help="the API base to probe (default: what lpc uses)")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--timeout", type=float, default=90.0, help="seconds per doctor run")
    ap.add_argument("--label", default="")
    ap.add_argument("--out")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    if a.runs < 1 or a.warmup < 0:
        ap.error("--runs must be >= 1 and --warmup >= 0")
    try:
        res = run(a)
    except SystemExit as e:
        print(json.dumps({"schema": SCHEMA, "ok": False, "error": str(e)}))
        return 2
    text = json.dumps(res, indent=2)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text + "\n")
    print(text)
    if not a.quiet:
        sys.stderr.write(table(res) + "\n")
    return 2 if not res["metrics"].get("doctor_ms", {}).get("n") else 0


if __name__ == "__main__":
    sys.exit(main())
