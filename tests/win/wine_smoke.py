"""Windows without a Windows machine: run the cross-built lpws.exe / m70.exe (/ lpmail.exe) and lpc (Windows CPython,
embeddable zip) under wine on the Mac or Linux, and check what an agent relies on: --json shape (exactly one JSON
object, one line, on stdout), documented exit codes, and plain words when the LogicPacks API is down.

Run it through tests/win/wine_smoke.sh (it makes the wine prefix, the Windows Python and the bin folder). Directly:
  python3 tests/win/wine_smoke.py --prefix P --py P/py/python.exe --bindir DIR --work DIR [--json-out F] [--md-out F]

Nothing here needs the network: the LogicPacks API is pointed at a closed port (127.0.0.1:9) on purpose, no provider
keys are set, and the user profile, LP_HOME and the project folder all live under --work (never the real home).
Tokens (pair links) are redacted in everything this writes. Exit 0 = every check passed (findings are reported, and
fail the run only with --strict), 1 = a check failed, 2 = bad setup.
"""
import argparse
import json
import os
import posixpath
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

DEAD_API = "http://127.0.0.1:9"          # nothing listens on the discard port: "the LogicPacks API is not answering"
JSON_RUN_TIMEOUT = 240


def winpath(p):
    """A host path as wine sees it through the Z: drive. The host is POSIX (wine runs on the Mac or Linux): an absolute
    POSIX path is taken as it is, so this gives the same answer whatever OS computes it."""
    if not p.startswith("/"):
        p = os.path.abspath(p).replace(os.sep, "/")
    return "Z:" + posixpath.normpath(p).replace("/", "\\")


def verbatim(p):
    """The same path in the Windows verbatim form (what canonicalize returns): \\\\?\\Z:\\..."""
    return "\\\\?\\" + winpath(p)


def is_plain_under(shown, host_path, tail=""):
    """None when `shown` is the plain Windows spelling of host_path(+tail) (no \\\\?\\ prefix), else why not."""
    want = winpath(host_path) + tail
    if shown.startswith("\\\\?\\"):
        return "verbatim form %r" % shown
    if shown.lower() != want.lower():
        return "%r is not %r" % (shown, want)
    return None


def redact(s, home=None):
    """Pair tokens out, and this computer's home folder (host and Z:\\ spellings, JSON-escaped too) and LAN addresses
    replaced, so a results file can be kept in tests/ (it is exported)."""
    s = re.sub(r"(token=)[A-Za-z0-9_\-]+", r"\1<redacted>", s)
    s = re.sub(r"([?&]c=)[A-Za-z0-9_\-]+", r"\1<redacted>", s)
    home = (home or os.path.expanduser("~")).rstrip("/")
    if home and home != "/":
        win = "Z:" + home.replace("/", "\\")
        for a, b in ((win.replace("\\", "\\\\"), "Z:\\\\home\\\\agent"), (win, "Z:\\home\\agent"), (home, "/home/agent")):
            s = re.sub(re.escape(a) + r"(?![A-Za-z0-9_.-])", lambda m: b, s, flags=re.I)
    s = re.sub(r"(?<![\d.])(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.])", "<lan address>", s)
    return s


def clean_stderr(b):
    """wine/MoltenVK chatter removed: only what the program itself wrote."""
    keep = []
    for line in b.decode("utf-8", "replace").splitlines():
        if line.startswith(("[mvk-", "wineserver:", "MoltenVK", "\t")):       # MoltenVK's lists are tab-indented
            continue
        keep.append(line)
    return "\n".join(keep).strip()


def one_json(stdout):
    """(obj, problem): stdout must be exactly one JSON object on one line."""
    text = stdout.decode("utf-8", "replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) != 1:
        return None, "stdout has %d non-empty lines, want exactly 1" % len(lines)
    try:
        obj = json.loads(lines[0])
    except ValueError as e:
        return None, "stdout is not JSON: %s" % e
    if not isinstance(obj, dict):
        return None, "stdout JSON is not an object"
    return obj, None


class Smoke:
    def __init__(self, a):
        self.a = a
        self.results = []
        self.work = os.path.abspath(a.work)
        self.proj = os.path.join(self.work, "proj")
        self.env = dict(os.environ, WINEPREFIX=os.path.abspath(a.prefix), WINEDEBUG="-all", MVK_CONFIG_LOG_LEVEL="0",
                        LPC_BIN_DIR=winpath(a.bindir), LP_HOME=winpath(os.path.join(self.work, "lphome")),
                        USERPROFILE=winpath(os.path.join(self.work, "profile")),
                        HOME=winpath(os.path.join(self.work, "profile")),
                        LPC_API_BASE=DEAD_API, LP_REGISTRY=DEAD_API, LP_AI_URL=DEAD_API + "/ai",
                        LPC_NO_BROWSER="1", LPC_API_TIMEOUT="2", WINEDLLOVERRIDES="winemenubuilder.exe=d")
        for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "REPLICATE_API_TOKEN",
                  "LOGICPACKS_API_KEY", "FAL_KEY", "VAST_API_KEY", "PYTHONPATH", "PYTHONHOME"):
            self.env.pop(k, None)
        # WINEPATH etc. must not leak the host; LP_HOME/USERPROFILE above keep lpc away from the real ~/.logicpacks

    # ---- running things ----
    def wine(self, exe, args, timeout=JSON_RUN_TIMEOUT):
        # Files, not pipes: a server lpc starts in the background (lpws.exe, m70.exe) is a unix child of wine and keeps
        # the unix ends of our pipes open, so reading pipes to EOF would wait for the server to exit (wine only; on real
        # Windows the DETACHED_PROCESS child gets no handles).
        t0 = time.time()
        o_path, e_path = os.path.join(self.work, ".out"), os.path.join(self.work, ".err")
        with open(o_path, "wb") as fo, open(e_path, "wb") as fe:
            try:
                p = subprocess.run(["wine", exe] + list(args), env=self.env, cwd=self.work, stdin=subprocess.DEVNULL,
                                   stdout=fo, stderr=fe, timeout=timeout)
                rc = p.returncode
            except subprocess.TimeoutExpired:
                rc = None
        with open(o_path, "rb") as fo, open(e_path, "rb") as fe:
            out, err = fo.read(), fe.read()
        return rc, out, err if rc is not None else err + b"\ntimeout", int((time.time() - t0) * 1000)

    def lpc(self, *args):
        """`lpc --json ARGS` under wine: (rc, obj, problem, stderr, ms)."""
        rc, out, err, ms = self.wine(self.a.py, ["-m", "lp.lpc.main", "--json"] + list(args))
        obj, prob = one_json(out) if rc is not None else (None, "timed out")
        return rc, obj, prob, clean_stderr(err), ms

    def record(self, name, status, detail="", ms=None):
        self.results.append({"name": name, "status": status, "detail": redact(str(detail))[:600], "ms": ms})
        mark = {"pass": "ok  ", "fail": "FAIL", "finding": "note"}[status]
        sys.stderr.write("%s %-46s %s%s\n" % (mark, name, redact(str(detail))[:160], "" if ms is None else "  (%d ms)" % ms))

    def check(self, name, cond, detail="", ms=None):
        self.record(name, "pass" if cond else "fail", detail, ms)
        return cond

    def json_case(self, name, args, rc_want, code_want=None, extra=None):
        """Run lpc --json ARGS; check exit code, the one-line JSON, exit_code/ok/error.code fields, then extra(obj)."""
        rc, obj, prob, err, ms = self.lpc(*args)
        if prob:
            self.check(name, False, "rc=%s %s; stderr: %s" % (rc, prob, err[-300:]), ms)
            return None
        why = []
        if rc != rc_want:
            why.append("rc=%s want %s" % (rc, rc_want))
        if obj.get("exit_code") != rc:
            why.append("exit_code field %r != process rc %r" % (obj.get("exit_code"), rc))
        if rc == 0 and obj.get("ok") is not True:
            why.append("ok is not true on exit 0")
        if rc != 0:
            e = obj.get("error") or {}
            if obj.get("ok") is not False or not isinstance(e, dict) or not e.get("message"):
                why.append("error shape wrong: %s" % json.dumps(obj)[:200])
            elif code_want and e.get("code") != code_want:
                why.append("error.code %r want %r" % (e.get("code"), code_want))
        if not why and extra:
            msg = extra(obj)
            if msg:
                why.append(msg)
        self.check(name, not why, "; ".join(why) or "rc=%s %s" % (rc, json.dumps(obj)[:240]), ms)
        return obj

    # ---- HTTP from the host to servers wine started ----
    @staticmethod
    def http(url, method="GET", data=None, headers=None, opener=None, timeout=5):
        req = urllib.request.Request(url, method=method, data=data, headers=headers or {})
        try:
            with (opener or urllib.request.build_opener()).open(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (OSError, urllib.error.URLError) as e:
            return None, str(e).encode()

    @staticmethod
    def listen_hosts(port):
        """Addresses something listens on for `port` (lsof on the host sees wine's sockets)."""
        if not shutil.which("lsof"):
            return None
        r = subprocess.run(["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-Fn"], capture_output=True, text=True)
        return sorted({ln[1:].rsplit(":", 1)[0] for ln in r.stdout.splitlines() if ln.startswith("n")})

    @staticmethod
    def lan_ip():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 9))          # TEST-NET: no packet is sent for a UDP connect
            ip = s.getsockname()[0]
            s.close()
            return None if ip.startswith("127.") else ip
        except OSError:
            return None

    # ---- the checks ----
    def binaries(self):
        b = self.a.bindir
        for name in ("lpws", "m70", "lpmail"):
            exe = os.path.join(b, name + ".exe")
            if not os.path.isfile(exe):
                if name != "lpmail":
                    self.check("%s.exe present" % name, False, exe)
                continue
            rc, out, err, ms = self.wine(exe, ["version"], timeout=180)
            txt = out.decode("utf-8", "replace").strip()
            self.check("%s.exe version" % name, rc == 0 and re.fullmatch(r"%s \d+\.\d+\.\d+\S*" % name, txt) is not None,
                       "rc=%s out=%r" % (rc, txt), ms)
            rc, out, err, ms = self.wine(exe, ["--definitely-not-a-flag"], timeout=180)
            e = clean_stderr(err)
            self.check("%s.exe bad argument -> exit 2 + usage" % name, rc == 2 and "usage" in e.lower(),
                       "rc=%s stderr=%r" % (rc, e[:160]), ms)

    def lpc_basics(self):
        self.json_case("lpc --json version", ["version"], 0,
                       extra=lambda o: None if o.get("version") and o.get("binaries") else "no version/binaries")
        self.json_case("lpc --json unknown command -> 2 usage", ["frobnicate"], 2, "usage")
        self.json_case("lpc --json agent-help", ["agent-help"], 0)
        self.json_case("lpc --json stop --bogus -> 2 usage", ["stop", "--bogus"], 2, "usage")

        def doctor(o):
            c = {(x.get("group"), x.get("name")): x for x in o.get("checks") or []}
            plat = (c.get(("system", "platform")) or {}).get("detail", "")
            api = c.get(("logicpacks", "api")) or {}
            if not plat.startswith("windows-x64"):
                return "platform detail %r is not windows-x64" % plat
            if api.get("ok") is not False or "not answering" not in api.get("detail", ""):
                return "API check does not say the API is down: %r" % api
            for n in ("lpws", "m70"):
                if not (c.get(("binaries", n)) or {}).get("ok"):
                    return "doctor does not see %s.exe" % n
            return None
        self.json_case("lpc --json doctor (windows, API down)", ["doctor"], 0, extra=doctor)

    def api_down(self):
        self.json_case("lpc --json whoami -> 3 not_signed_in", ["whoami"], 3, "not_signed_in",
                       extra=lambda o: None if o.get("api") is False else "api field should be false with the API down")

        def plain(o):
            m = (o.get("error") or {}).get("message", "")
            return None if "not answering" in m and "own keys" in m else "message is not plain about the API: %r" % m
        self.json_case("lpc --json login (API down) -> 4", ["login", "--no-open"], 4, "api_unavailable", extra=plain)

        rc, obj, prob, err, ms = self.lpc("gen", "image", "a red cube")
        code = ((obj or {}).get("error") or {}).get("code")
        self.check("lpc --json gen image (no keys, API down) -> 3|4", not prob and rc in (3, 4) and
                   code in ("not_signed_in", "api_unavailable") and obj.get("exit_code") == rc,
                   "rc=%s %s" % (rc, prob or json.dumps(obj)[:240]), ms)
        rc, obj, prob, err, ms = self.lpc("spaces", "new", "wine-sync", "--sync")
        self.check("lpc --json spaces new --sync (API down) -> 3|4", not prob and rc in (3, 4) and obj.get("exit_code") == rc,
                   "rc=%s %s" % (rc, prob or json.dumps(obj)[:240]), ms)

    def spaces(self):
        self.json_case("lpc --json spaces ls (local)", ["spaces", "ls"], 0,
                       extra=lambda o: None if isinstance(o.get("spaces"), list) else "no spaces list")
        self.json_case("lpc --json spaces new wine-smoke", ["spaces", "new", "wine-smoke"], 0)
        self.json_case("lpc --json spaces ls has wine-smoke", ["spaces", "ls"], 0,
                       extra=lambda o: None if "wine-smoke" in json.dumps(o.get("spaces")) else "new space not listed")
        self.json_case("lpc --json note new (in wine-smoke)", ["note", "new", "Windows check", "--space", "wine-smoke"], 0)
        self.json_case("lpc --json note search finds it", ["note", "search", "Windows", "--space", "wine-smoke"], 0,
                       extra=lambda o: None if "Windows check" in json.dumps(o) else "note not found by search")
        self.json_case("lpc --json note read missing -> 6", ["note", "read", "no-such-note", "--space", "wine-smoke"], 6,
                       "not_found")

    def code(self):
        self.json_case("lpc --json code <missing folder> -> 6", ["code", winpath(os.path.join(self.work, "nope"))], 6,
                       "not_found")
        o = self.json_case("lpc --json code <proj> (starts lpws.exe)", ["code", winpath(self.proj), "--no-open"], 0,
                           extra=lambda o: None if o.get("port") and str(o.get("url", "")).startswith("http://127.0.0.1:")
                           and o.get("reused") is False else "want a fresh 127.0.0.1 server: %s" % json.dumps(o)[:200])
        if not o or not o.get("port"):
            return None
        port = o["port"]
        st, body = self.http("http://127.0.0.1:%d/healthz" % port)
        ok = st == 200 and json.loads(body or b"{}").get("ok") is True
        self.check("lpws.exe /healthz from the host", ok, "%s %s" % (st, body[:80]))
        st, body = self.http("http://127.0.0.1:%d/" % port)
        self.check("lpws.exe / page loads", st == 200 and len(body) > 200, "%s %d bytes" % (st, len(body)))
        hosts = self.listen_hosts(port)
        if hosts is not None:
            self.check("lpws.exe listens on 127.0.0.1 only", hosts == ["127.0.0.1"], "listen %s" % hosts)
        ip = self.lan_ip()
        if ip:
            st, _ = self.http("http://%s:%d/healthz" % (ip, port), timeout=2)
            self.check("lpws.exe not reachable on the LAN address", st is None, "%s -> %s" % (ip, st))
        self.json_case("lpc --json code <proj> again -> reused", ["code", winpath(self.proj), "--no-open"], 0,
                       extra=lambda o: None if o.get("reused") is True and o.get("port") == port else "not reused: %s"
                       % json.dumps(o)[:200])
        return port

    def creative(self):
        o = self.json_case("lpc --json creative <proj> (starts m70.exe)", ["creative", winpath(self.proj)], 0,
                           extra=lambda o: None if o.get("port") and o.get("pair") else "no port/pair")
        if not o or not o.get("port"):
            return None
        port = o["port"]
        base = "http://127.0.0.1:%d" % port
        d = str(o.get("dir") or "")
        if d.startswith("\\\\?\\"):
            self.record("creative dir path is a plain Windows path", "finding",
                        "m70 reports the verbatim form %r (\\\\?\\ prefix from canonicalize); shown to people as is" % d)
        else:
            self.check("creative dir path is a plain Windows path", d.lower().endswith("\\creative"), d)
        st, body = self.http(base + "/api/health")
        h = json.loads(body or b"{}") if st == 200 else {}
        self.check("m70.exe /api/health from the host", st == 200 and h.get("ok") is True and h.get("pid") == o.get("pid"),
                   "%s %s" % (st, body[:100]))
        st, _ = self.http(base + "/api/health", headers={"Host": "evil.example"})
        self.check("m70.exe refuses a foreign Host (DNS rebinding) -> 421", st == 421, "status %s" % st)
        st, _ = self.http(base + "/api/state")
        self.check("m70.exe /api/state without pairing -> 401", st == 401, "status %s" % st)
        hosts = self.listen_hosts(port)
        if hosts is not None:
            self.check("m70.exe listens on 127.0.0.1 only", hosts == ["127.0.0.1"], "listen %s" % hosts)
        jar = CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        st, _ = self.http(o["pair"], opener=op)
        self.check("m70.exe pair link works once", st is not None and st < 400 and len(jar) > 0, "status %s, %d cookie(s)"
                   % (st, len(jar)))
        st, body = self.http(base + "/api/state?fresh=1", opener=op, timeout=20)
        self.check("m70.exe /api/state paired (API down)", st == 200 and body[:1] == b"{", "%s %s" % (st, body[:400]))
        try:
            state = json.loads(body)
        except ValueError:
            state = {}
        models = [m for m in (state.get("models") or []) if isinstance(m, dict) and m.get("kind") == "image"]
        why = str(state.get("key") or "")
        self.check("m70.exe says plainly why nothing can run (no key, API down)",
                   not models and "own key" in why and "LogicPacks" in why, "models %d, key: %r" % (len(models), why[:200]))
        gen = {"prompt": "a red cube", "kind": "image", "model": models[0].get("id") if models else "none"}
        st, _ = self.http(base + "/api/generate", "POST", json.dumps(gen).encode(), {"Content-Type": "application/json"},
                          opener=op)
        self.check("m70.exe POST without X-M70 (CSRF guard) -> 403", st == 403, "status %s" % st)
        st, body = self.http(base + "/api/generate", "POST", json.dumps(gen).encode(),
                             {"Content-Type": "application/json", "X-M70": "1"}, opener=op, timeout=30)
        msg = ""
        try:
            j = json.loads(body)
            msg = j.get("error") or j.get("message") or ""
        except ValueError:
            pass
        self.check("m70.exe generate with no key + API down -> plain 4xx", st is not None and 400 <= st < 500 and bool(msg),
                   "%s %r" % (st, (msg or body[:160]))[:240])
        st, _ = self.http(base + "/api/health")
        self.check("m70.exe still healthy after the refused generate", st == 200, "status %s" % st)
        return port

    def verbatim_root(self):
        """A project opened under a \\\\?\\ path: through lpc, and m70.exe started directly with --root \\\\?\\Z:\\..."""
        vproj = os.path.join(self.work, "vproj")
        os.makedirs(vproj, exist_ok=True)
        with open(os.path.join(vproj, "README.md"), "w") as f:
            f.write("# verbatim\n")
        o = self.json_case("lpc --json creative \\\\?\\<proj> (verbatim root)", ["creative", verbatim(vproj)], 0,
                           extra=lambda o: None if o.get("port") and o.get("pair") else "no port/pair")
        if o and o.get("port"):
            base = "http://127.0.0.1:%d" % o["port"]
            why = is_plain_under(str(o.get("dir") or ""), vproj, "\\creative")
            self.check("verbatim root: creative dir is shown plain", why is None, why or o.get("dir"))
            self.check("verbatim root: results folder made", os.path.isdir(os.path.join(vproj, "creative", "images")),
                       os.path.join(vproj, "creative"))
            st, body = self.http(base + "/api/health")
            self.check("verbatim root: m70.exe /api/health", st == 200, "%s %s" % (st, body[:80]))
            jar = CookieJar()
            op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
            st, _ = self.http(o["pair"], opener=op)
            st, body = self.http(base + "/api/state?fresh=1", opener=op, timeout=20)
            try:
                d = json.loads(body).get("dir") if st == 200 else None
            except ValueError:
                d = None
            self.check("verbatim root: paired /api/state names dir relative to the root", d == "creative",
                       "%s dir=%r" % (st, d))
            # the same folder again, verbatim: the running server is reused and "dir" (from lpc's status) is plain
            o2 = self.json_case("lpc --json creative \\\\?\\<proj> again (reuse)", ["creative", verbatim(vproj)], 0,
                                extra=lambda o2: None if o2.get("reused") and o2.get("port") == o["port"] else
                                "not reused: %s" % redact(json.dumps(o2))[:200])
            if o2:
                why = is_plain_under(str(o2.get("dir") or ""), vproj, "\\creative")
                self.check("verbatim root: reuse shows the creative dir plain", why is None, why or o2.get("dir"))
            o3 = self.json_case("lpc --json creative \\\\?\\<proj> --status", ["creative", verbatim(vproj), "--status"], 0,
                                extra=lambda o3: None if o3.get("running") and o3.get("port") == o["port"] else
                                "not running on %s: %s" % (o["port"], redact(json.dumps(o3))[:200]))
            if o3:
                why = is_plain_under(str(o3.get("dir") or ""), vproj, "\\creative")
                self.check("verbatim root: --status shows the creative dir plain", why is None, why or o3.get("dir"))
            # stopped with the plain spelling: one folder, one server, whichever spelling started it
            self.json_case("lpc --json creative <proj> --stop (plain spelling, started verbatim)", ["creative", winpath(vproj), "--stop"], 0,
                           extra=lambda o: None if o.get("stopped") else "not stopped: %s" % json.dumps(o)[:200])
            time.sleep(1)
            st, _ = self.http(base + "/api/health", timeout=2)
            self.check("verbatim root: m70.exe gone after --stop", st is None, "status %s" % st)
        # m70.exe directly, --root in the verbatim form: its first stdout line and server.json show plain paths
        run = os.path.join(self.work, "vrun")
        o_path = os.path.join(self.work, ".vout")
        with open(o_path, "wb") as fo, open(os.path.join(self.work, ".verr"), "wb") as fe:
            p = subprocess.Popen(["wine", os.path.join(self.a.bindir, "m70.exe"), "serve", "--local", "--root", verbatim(vproj),
                                  "--port", "0", "--run", winpath(run)], env=self.env, cwd=self.work,
                                 stdin=subprocess.DEVNULL, stdout=fo, stderr=fe)
        info, t0 = None, time.time()
        while time.time() - t0 < 90 and info is None:
            time.sleep(0.5)
            with open(o_path, "rb") as fo:
                line = fo.read().split(b"\n")[0]
            try:
                info = json.loads(line) if line.strip() else None
            except ValueError:
                info = None
        if not self.check("m70.exe serve --root \\\\?\\Z:\\... starts", bool(info and info.get("url")), redact(str(info))[:200],
                          int((time.time() - t0) * 1000)):
            p.kill()
            return
        why = [w for w in (is_plain_under(str(info.get("root")), vproj), is_plain_under(str(info.get("dir")), vproj, "\\creative"),
                           is_plain_under(str(info.get("run")), run)) if w]
        self.check("m70.exe start line: root/dir/run shown plain", not why, "; ".join(why) or
                   "root=%s dir=%s" % (info.get("root"), info.get("dir")))
        try:
            sj = json.load(open(os.path.join(run, "server.json")))
        except (OSError, ValueError) as e:
            sj = {"error": str(e)}
        why = is_plain_under(str(sj.get("root")), vproj)
        self.check("m70.exe server.json root shown plain", why is None, why or sj.get("root"))
        st, _ = self.http(info["url"] + "api/health")
        self.check("m70.exe (verbatim root) /api/health", st == 200, "status %s" % st)
        subprocess.run(["wine", "taskkill", "/F", "/PID", str(info.get("pid"))], env=self.env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()

    def stop(self, code_port, creative_port):
        self.json_case("lpc --json stop --all", ["stop", "--all"], 0,
                       extra=lambda o: None if isinstance(o.get("stopped"), list) else "no stopped list")
        time.sleep(1)
        if code_port:
            st, _ = self.http("http://127.0.0.1:%d/healthz" % code_port, timeout=2)
            self.check("lpws.exe gone after stop --all", st is None, "status %s" % st)
        if creative_port:
            st, _ = self.http("http://127.0.0.1:%d/api/health" % creative_port, timeout=2)
            if st is not None:
                self.record("m70.exe gone after stop --all", "finding",
                            "Creative Studio still answers (%s): lpc stop only knows the servers registry; cmd_creative keeps"
                            " its own (LP_HOME/creative/<id>/server.json). Same on every OS." % st)
            else:
                self.check("m70.exe gone after stop --all", True)
            self.json_case("lpc --json creative --stop", ["creative", winpath(self.proj), "--stop"], 0)
            time.sleep(1)
            st, _ = self.http("http://127.0.0.1:%d/api/health" % creative_port, timeout=2)
            self.check("m70.exe gone after creative --stop", st is None, "status %s" % st)

    def run(self):
        os.makedirs(self.proj, exist_ok=True)
        os.makedirs(os.path.join(self.work, "profile"), exist_ok=True)
        with open(os.path.join(self.proj, "README.md"), "w") as f:
            f.write("# wine smoke\n")
        t0 = time.time()
        self.binaries()
        self.lpc_basics()
        self.api_down()
        self.spaces()
        cp = crp = None
        try:
            cp = self.code()
            crp = self.creative()
        finally:
            self.stop(cp, crp)
        self.verbatim_root()
        n = {s: sum(1 for r in self.results if r["status"] == s) for s in ("pass", "fail", "finding")}
        return {"ok": n["fail"] == 0, "counts": n, "seconds": int(time.time() - t0), "results": self.results,
                "api_base": DEAD_API}


def markdown(rep, meta):
    L = ["| check | result | ms | detail |", "|---|---|---:|---|"]
    for r in rep["results"]:
        L.append("| %s | %s | %s | %s |" % (r["name"], r["status"], "" if r["ms"] is None else r["ms"],
                                             r["detail"].replace("|", "\\|").replace("\n", " ")[:220]))
    head = "%d pass, %d fail, %d finding(s) in %d s. %s" % (rep["counts"]["pass"], rep["counts"]["fail"],
                                                          rep["counts"]["finding"], rep["seconds"], meta)
    return head + "\n\n" + "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--py", required=True, help="the Windows python.exe (embeddable) inside or next to the prefix")
    ap.add_argument("--bindir", required=True, help="folder with lpws.exe, m70.exe (lpmail.exe optional)")
    ap.add_argument("--work", required=True, help="scratch folder: profile, LP_HOME and the project live here")
    ap.add_argument("--json-out")
    ap.add_argument("--md-out")
    ap.add_argument("--meta", default="")
    ap.add_argument("--strict", action="store_true", help="findings fail the run too")
    a = ap.parse_args(argv)
    if not shutil.which("wine"):
        sys.stderr.write("wine is not installed\n")
        return 2
    for p in (a.py, os.path.join(a.bindir, "lpws.exe"), os.path.join(a.bindir, "m70.exe")):
        if not os.path.isfile(p):
            sys.stderr.write("missing %s\n" % p)
            return 2
    rep = Smoke(a).run()
    if a.json_out:
        with open(a.json_out, "w") as f:
            f.write(redact(json.dumps(rep, indent=1)))
    if a.md_out:
        with open(a.md_out, "w") as f:
            f.write(redact(markdown(rep, a.meta)))
    sys.stderr.write("\n%d pass, %d fail, %d finding(s)\n" % (rep["counts"]["pass"], rep["counts"]["fail"], rep["counts"]["finding"]))
    if rep["counts"]["fail"] or (a.strict and rep["counts"]["finding"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
