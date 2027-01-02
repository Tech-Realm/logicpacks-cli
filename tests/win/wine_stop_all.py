"""Windows `lpc stop --all` end to end under wine: every kind of local server is started for real (lpws.exe code, m70.exe
Creative Studio, lpmail.exe Mail, the Spaces page (python.exe), the hub (lpws.exe hub) and a Creative Studio the HUB
started), then `lpc --json stop --all` runs, then wine's own process list (tasklist) must show none of them left.

Run it through tests/win/wine_stop_all.sh (it makes the prefix, the Windows Python and the bin folder). Directly:
  python3 tests/win/wine_stop_all.py --prefix P --py P/py/python.exe --bindir DIR --work DIR [--json-out F] [--md-out F]

The LogicPacks API is pointed at a closed port, no provider keys are set, the Windows profile, LP_HOME and the projects
live under --work. Tokens are never written out (pair links are redacted). Exit 0 = every check passed, 1 = a check
failed, 2 = bad setup.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEAD_API = "http://127.0.0.1:9"
RUN_TIMEOUT = 240
SERVER_EXES = ("lpws.exe", "m70.exe", "lpmail.exe", "python.exe", "uv.exe")


def winpath(p):
    return "Z:" + os.path.abspath(p).replace("/", "\\")


def redact(s):
    s = re.sub(r"(token=)[A-Za-z0-9_\-]+", r"\1<redacted>", s)
    s = re.sub(r"([?&]c=)[A-Za-z0-9_\-]+", r"\1<redacted>", s)
    s = re.sub(r'("token":\s*")[^"]+', r"\1<redacted>", s)
    return s


def clean_stderr(b):
    return "\n".join(ln for ln in b.decode("utf-8", "replace").splitlines()
                     if not ln.startswith(("[mvk-", "wineserver:", "MoltenVK", "\t"))).strip()


class Run:
    def __init__(self, a):
        self.a = a
        self.results = []
        self.work = os.path.abspath(a.work)
        self.proj = os.path.join(self.work, "proj")
        self.proj2 = os.path.join(self.work, "proj2")
        self.lphome = os.path.join(self.work, "lphome")
        self.env = dict(os.environ, WINEPREFIX=os.path.abspath(a.prefix), WINEDEBUG="-all", MVK_CONFIG_LOG_LEVEL="0",
                        LPC_BIN_DIR=winpath(a.bindir), LP_HOME=winpath(self.lphome),
                        USERPROFILE=winpath(os.path.join(self.work, "profile")),
                        HOME=winpath(os.path.join(self.work, "profile")),
                        LPC_API_BASE=DEAD_API, LP_REGISTRY=DEAD_API, LP_AI_URL=DEAD_API + "/ai",
                        LPC_NO_BROWSER="1", LPC_API_TIMEOUT="2", WINEDLLOVERRIDES="winemenubuilder.exe=d")
        for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN",
                  "LOGICPACKS_API_KEY", "FAL_KEY", "VAST_API_KEY", "PYTHONPATH", "PYTHONHOME"):
            self.env.pop(k, None)

    # ---- running things (files, not pipes: a server wine starts keeps the unix ends of our pipes open) ----
    def wine(self, exe, args, timeout=RUN_TIMEOUT):
        t0 = time.time()
        o_path, e_path = os.path.join(self.work, ".out"), os.path.join(self.work, ".err")
        with open(o_path, "wb") as fo, open(e_path, "wb") as fe:
            try:
                rc = subprocess.run(["wine", exe] + list(args), env=self.env, cwd=self.work, stdin=subprocess.DEVNULL,
                                    stdout=fo, stderr=fe, timeout=timeout).returncode
            except subprocess.TimeoutExpired:
                rc = None
        with open(o_path, "rb") as fo, open(e_path, "rb") as fe:
            return rc, fo.read(), fe.read(), int((time.time() - t0) * 1000)

    def lpc(self, *args):
        rc, out, err, ms = self.wine(self.a.py, ["-m", "lp.lpc.main"] + list(args))
        return rc, out.decode("utf-8", "replace"), clean_stderr(err), ms

    def lpc_json(self, *args):
        rc, out, err, ms = self.lpc("--json", *args)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        try:
            obj = json.loads(lines[-1]) if len(lines) == 1 else None
        except ValueError:
            obj = None
        return rc, obj, err, ms

    def tasks(self):
        """{pid: image name} of every Windows process in this prefix (wine's tasklist)."""
        rc, out, _, _ = self.wine("tasklist", ["/FO", "CSV", "/NH"], timeout=120)
        got = {}
        for ln in out.decode("utf-8", "replace").splitlines():
            parts = [p.strip('"') for p in ln.strip().split('","')]
            if len(parts) >= 2 and parts[1].isdigit():
                got[int(parts[1])] = parts[0]
        if not got:                                   # an older wine tasklist without /FO CSV: the table
            for ln in out.decode("utf-8", "replace").splitlines():
                m = re.match(r"^(\S+)\s+(\d+)\s", ln.strip())
                if m:
                    got[int(m.group(2))] = m.group(1)
        return got

    def servers_left(self):
        return {pid: n for pid, n in self.tasks().items() if n.lower() in SERVER_EXES}

    @staticmethod
    def http(url, method="GET", data=None, headers=None, timeout=5):
        req = urllib.request.Request(url, method=method, data=data, headers=headers or {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()
        except (OSError, urllib.error.URLError) as e:
            return None, {}, str(e).encode()

    def record(self, name, ok, detail="", ms=None):
        self.results.append({"name": name, "status": "pass" if ok else "fail", "detail": redact(str(detail))[:600], "ms": ms})
        sys.stderr.write("%s %-58s %s%s\n" % ("ok  " if ok else "FAIL", name, redact(str(detail))[:160],
                                              "" if ms is None else "  (%d ms)" % ms))
        return ok

    # ---- the hub: start a Creative Studio child through its API, as its page does ----
    def hub_child(self, kind, folder):
        with open(os.path.join(self.lphome, "hub", "hub.json")) as f:
            port = int(json.load(f)["port"])
        rc, out, err, _ = self.wine(os.path.join(self.a.bindir, "lpws.exe"),
                                    ["pair", "--state", winpath(os.path.join(self.lphome, "hub")), "--label", "owner",
                                     "--ttl", "60"], timeout=120)
        tok = (out.decode().strip().splitlines() or [""])[-1].strip()
        if rc != 0 or not tok:
            return None, "lpws pair for the hub failed (rc %s): %s" % (rc, clean_stderr(err)[-200:])
        base = "http://127.0.0.1:%d" % port
        h = {"Content-Type": "application/json", "X-LP-Hub": "1"}
        st, hd, _ = self.http(base + "/api/pair", "POST", json.dumps({"token": tok}).encode(), h)
        ck = (hd.get("Set-Cookie") or "").split(";")[0]
        if st != 200 or not ck:
            return None, "hub pairing answered %s" % st
        st, _, body = self.http(base + "/api/open", "POST", json.dumps({"path": winpath(folder), "kind": kind}).encode(),
                                dict(h, Cookie=ck), timeout=120)
        try:
            kid = json.loads(body).get("kid") or {}
        except ValueError:
            kid = {}
        if st != 200 or kid.get("state") != "ready":
            return None, "hub /api/open %s answered %s: %s" % (kind, st, body[:200])
        return kid, "pid %s port %s" % (kid.get("pid"), kid.get("port"))

    def run(self):
        for d in (self.proj, self.proj2, os.path.join(self.work, "profile")):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(self.proj, "README.md"), "w") as f:
            f.write("# wine stop --all\n")
        t0 = time.time()
        before = self.servers_left()
        self.record("no lpc servers before the run", not before, before or "none")
        started = {}

        rc, o, err, ms = self.lpc_json("code", winpath(self.proj), "--no-open")
        if self.record("lpc code proj (lpws.exe)", rc == 0 and o and o.get("pid"), "rc=%s %s %s" % (rc, json.dumps(o)[:160], err[-160:]), ms):
            started["code"] = o["pid"]
        rc, o, err, ms = self.lpc_json("creative", winpath(self.proj))
        if self.record("lpc creative proj (m70.exe)", rc == 0 and o and o.get("pid"), "rc=%s %s %s" % (rc, json.dumps(o)[:160], err[-160:]), ms):
            started["creative"] = o["pid"]
        rc, o, err, ms = self.lpc_json("mail", "--no-open")
        if self.record("lpc mail (lpmail.exe)", rc == 0 and o and o.get("pid"), "rc=%s %s %s" % (rc, json.dumps(o)[:160], err[-160:]), ms):
            started["mail"] = o["pid"]
        self.lpc_json("spaces", "new", "wine-stop")
        rc, out, err, ms = self.lpc("spaces", "open", "wine-stop")          # human mode: starts the Spaces page server
        sp = None
        try:
            with open(os.path.join(self.lphome, "run", "spaces-api.json")) as f:
                sp = json.load(f).get("pid")
        except (OSError, ValueError):
            pass
        if self.record("lpc spaces open (Spaces page, python.exe)", rc == 0 and sp, "rc=%s pid %s %s" % (rc, sp, err[-160:]), ms):
            started["spaces"] = sp
        rc, o, err, ms = self.lpc_json(winpath(self.proj2), "--no-open")
        if self.record("lpc proj2 (the hub, lpws.exe hub)", rc == 0 and o and o.get("pid"), "rc=%s %s %s" % (rc, json.dumps(o)[:160], err[-160:]), ms):
            started["hub"] = o["pid"]
            kid, why = self.hub_child("creative", self.proj2)
            if self.record("the hub starts Creative Studio for proj2 (m70.exe, its child)", kid is not None, why):
                started["hub-creative"] = kid["pid"]
        live = self.servers_left()
        self.record("all of them run (tasklist)", all(int(p) in live for p in started.values()),
                    "started %s; tasklist servers %s" % (started, live))

        rc, o, err, ms = self.lpc_json("stop", "--all")
        kinds = sorted({e.get("kind") for e in (o or {}).get("stopped") or []})
        self.record("lpc --json stop --all", rc == 0 and o and o.get("exit_code") == 0, "rc=%s kinds %s pids %s %s" % (
            rc, kinds, sorted(e.get("pid") for e in (o or {}).get("stopped") or []), err[-200:]), ms)
        want = sorted({"code", "creative", "mail", "spaces", "hub"})
        self.record("stop --all names every kind (code, creative, mail, spaces, hub)", all(k in kinds for k in want),
                    "stopped kinds %s" % kinds)
        t1 = time.time()
        left = self.servers_left()
        while left and time.time() - t1 < 10:
            time.sleep(0.5)
            left = self.servers_left()
        self.record("no lpws.exe / m70.exe / lpmail.exe / python.exe left (tasklist)", not left, left or "none")
        for k, pid in started.items():
            self.record("%s (pid %s) gone" % (k, pid), int(pid) not in left)
        rc, o, err, ms = self.lpc_json("stop", "--all")
        self.record("a second stop --all has nothing to stop", rc == 0 and o and o.get("stopped") == [], "rc=%s %s" % (rc, json.dumps(o)[:160]), ms)
        n = {s: sum(1 for r in self.results if r["status"] == s) for s in ("pass", "fail")}
        return {"ok": n["fail"] == 0, "counts": n, "seconds": int(time.time() - t0), "results": self.results}


def markdown(rep, meta):
    L = ["| check | result | ms | detail |", "|---|---|---:|---|"]
    for r in rep["results"]:
        L.append("| %s | %s | %s | %s |" % (r["name"], r["status"], "" if r["ms"] is None else r["ms"],
                                             r["detail"].replace("|", "\\|").replace("\n", " ")[:220]))
    return "%d pass, %d fail in %d s. %s\n\n%s\n" % (rep["counts"]["pass"], rep["counts"]["fail"], rep["seconds"], meta, "\n".join(L))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--py", required=True)
    ap.add_argument("--bindir", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--json-out")
    ap.add_argument("--md-out")
    ap.add_argument("--meta", default="")
    a = ap.parse_args(argv)
    if not shutil.which("wine"):
        sys.stderr.write("wine is not installed\n")
        return 2
    for p in (a.py, os.path.join(a.bindir, "lpws.exe"), os.path.join(a.bindir, "m70.exe"), os.path.join(a.bindir, "lpmail.exe")):
        if not os.path.isfile(p):
            sys.stderr.write("missing %s\n" % p)
            return 2
    rep = Run(a).run()
    if a.json_out:
        with open(a.json_out, "w") as f:
            json.dump(rep, f, indent=1)
    if a.md_out:
        with open(a.md_out, "w") as f:
            f.write(markdown(rep, a.meta))
    sys.stderr.write("\n%d pass, %d fail\n" % (rep["counts"]["pass"], rep["counts"]["fail"]))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
