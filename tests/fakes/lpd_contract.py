"""Parity contract between tests/fakes/fake_lp_api.py and M12's real lpd (deployd/mlpc.py + mtunnel.py on branch lpc/api).

One list of requests (CASES: account, probe, share tunnels, /v1/gen pass-through, with and without a key, gateway down) is sent to
either side and each answer is reduced to what a client can rely on: the status, the JSON shape (keys and value kinds, recursively),
a few exact fields (kind, error text, quotas, states) and which gateway headers came back. tests/fakes/lpd_contract.json holds what
the REAL lpd answered; tests/test_fake_api_parity.py checks the fake against it, and re-captures from lpd when its source is at hand.

Capture (writes the contract from real lpd; nothing real is called: lpd's gateway is a FakeLpApi, Cloudflare is a local fake):
    python tests/fakes/lpd_contract.py --lpd /path/to/deployd [--out tests/fakes/lpd_contract.json]
    python tests/fakes/lpd_contract.py --ref lpc/api          # git archive <ref> deployd into a temp folder first

lpd is imported in a child process (it reads its env at import and keeps module state), with a throwaway LPD_DATA, the key check
(mkeys.ask, the registry's keys/check) answered locally for the one test key, and LPD_PUBLIC_AI_BASE pointed at the fake gateway.
"""
import argparse
import hashlib
import http.client
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CONTRACT = os.path.join(HERE, "lpd_contract.json")
HANDLE = "lpqa_fake"
LPD_HOST = "deploy.logicpacks.io"
# fields compared by value, wherever they appear (the rest is compared by shape only)
EXACT = ("kind", "error", "api", "domain", "deleted", "state", "ok", "signed_in", "ai_known", "refused", "why", "live_left",
         "mints_left_today", "live_max", "day_max", "ai_ready", "share_tunnels_left", "handle", "plan", "label", "name", "on",
         "ai_usd", "studio_usd", "ai_credits_usd", "payg_left_usd", "status", "model", "seconds", "object")
HEADERS = ("Content-Type", "X-LP-Charged-USD", "X-LP-Balance-USD", "X-LP-Payg-Left-USD", "Retry-After", "Access-Control-Allow-Origin")

# (name, method, path, body, who, gateway_up). who: key | none | bad. "{a}", "{b}", "{v}" are filled from earlier answers.
CASES = (
    ("probe_nokey", "GET", "/v1/lpc/probe", None, "none", True),
    ("probe_key", "GET", "/v1/lpc/probe", None, "key", True),
    ("probe_badkey", "GET", "/v1/lpc/probe", None, "bad", True),
    ("probe_gw_down", "GET", "/v1/lpc/probe", None, "key", False),
    ("account", "GET", "/v1/lpc/account", None, "key", True),
    ("account_nokey", "GET", "/v1/lpc/account", None, "none", True),
    ("account_badkey", "GET", "/v1/lpc/account", None, "bad", True),
    ("account_gw_down", "GET", "/v1/lpc/account", None, "key", False),
    ("gen_models", "GET", "/v1/gen/models", None, "key", True),
    ("gen_check", "GET", "/v1/gen/check", None, "key", True),
    ("gen_image", "POST", "/v1/gen/images/generations", {"prompt": "a fox", "model": "fake-image-1"}, "key", True),
    ("gen_video", "POST", "/v1/gen/videos", {"prompt": "waves", "model": "fake-video-1", "seconds": 2}, "key", True),
    ("gen_video_state", "GET", "/v1/gen/videos/{v}", None, "key", True),
    ("gen_video_content", "GET", "/v1/gen/videos/{v}/content", None, "key", True),
    ("gen_unlisted", "GET", "/v1/gen/admin/keys", None, "key", True),
    ("gen_delete", "DELETE", "/v1/gen/videos/x", None, "key", True),
    ("gen_dotdot", "GET", "/v1/gen/../admin", None, "key", True),
    ("gen_nokey", "POST", "/v1/gen/chat/completions", {}, "none", True),
    ("gen_badkey", "POST", "/v1/gen/images/generations", {"prompt": "x"}, "bad", True),
    ("gen_gw_down", "POST", "/v1/gen/images/generations", {"prompt": "x"}, "key", False),
    ("share_nokey", "GET", "/v1/share/tunnels", None, "none", True),
    ("share_badkey", "POST", "/v1/share/tunnels", {"label": "x"}, "bad", True),
    ("share_mint", "POST", "/v1/share/tunnels", {"label": "My App!"}, "key", True),
    ("share_list", "GET", "/v1/share/tunnels", None, "key", True),
    ("share_get", "GET", "/v1/share/tunnels/{a}", None, "key", True),
    ("share_beat", "POST", "/v1/share/tunnels/{a}/beat", {}, "key", True),
    ("share_unknown", "GET", "/v1/share/tunnels/st_0000000000000000", None, "key", True),
    ("share_bad_id", "GET", "/v1/share/tunnels/tn_abc", None, "key", True),
    ("share_bad_name", "POST", "/v1/share/tunnels", {"name": "-bad-"}, "key", True),
    ("share_named", "POST", "/v1/share/tunnels", {"name": "parity-demo", "label": "Demo"}, "key", True),
    ("share_named_taken", "POST", "/v1/share/tunnels", {"name": "parity-demo"}, "key", True),
    ("share_reserved", "POST", "/v1/share/tunnels", {"name": "api"}, "key", True),
    ("share_third", "POST", "/v1/share/tunnels", {"label": "third"}, "key", True),
    ("share_live_max", "POST", "/v1/share/tunnels", {"label": "fourth"}, "key", True),
    ("share_delete", "DELETE", "/v1/share/tunnels/{a}", None, "key", True),
    ("share_delete_again", "DELETE", "/v1/share/tunnels/{a}", None, "key", True),
    ("share_beat_ended", "POST", "/v1/share/tunnels/{a}/beat", {}, "key", True),
    ("share_get_ended", "GET", "/v1/share/tunnels/{a}", None, "key", True),
    ("account_after_share", "GET", "/v1/lpc/account", None, "key", True),
    ("probe_after_share", "GET", "/v1/lpc/probe", None, "key", True),
)


def kind_of(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    return "dict"


def shape(v):
    """Keys and value kinds, recursively; a list is described by its first item."""
    if isinstance(v, dict):
        return {k: shape(x) for k, x in sorted(v.items())}
    if isinstance(v, list):
        return [shape(v[0])] if v else []
    return kind_of(v)


def exact(v, out=None, prefix=""):
    """The EXACT fields, by their dotted path."""
    out = {} if out is None else out
    if isinstance(v, dict):
        for k, x in sorted(v.items()):
            p = prefix + k
            if k in EXACT and not isinstance(x, (dict, list)):
                if k == "name" and isinstance(x, str):
                    x = re.sub(r"-[a-f0-9]{6}$", "-<6 hex>", x)       # a made-up name ends in 3 random bytes on both sides
                out[p] = round(x, 6) if isinstance(x, float) else x
            exact(x, out, p + ".")
    elif isinstance(v, list) and v:
        exact(v[0], out, prefix + "0.")
    return out


def reduce(status, raw, headers):
    ct = headers.get("Content-Type") or ""
    r = {"status": status, "headers": sorted(h for h in HEADERS if h in headers)}
    if "json" in ct:
        try:
            d = json.loads(raw.decode() or "null")
        except ValueError:
            d = None
        r["shape"], r["exact"] = shape(d), exact(d)
    else:
        r["body"] = {"content_type": ct.split(";")[0], "bytes": len(raw)}
    return r


class Side:
    """How to reach one side: call(method, path, body, headers) -> (status, raw, headers); gateway(up); fresh() between runs."""

    def call(self, method, path, body, headers):
        raise NotImplementedError

    def gateway(self, up):
        raise NotImplementedError

    def calm(self):
        """Forget rate-limit buckets (lpd limits mints to a burst of 5; the fake does not limit). Only for this sequence."""


def http_call(base, method, path, body, headers):
    u = urllib.parse.urlsplit(base)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
    data = None if body is None else json.dumps(body).encode()
    h = dict(headers)
    if data is not None:
        h["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    raw = r.read()
    hd = {_canon(k): v for k, v in r.getheaders()}
    c.close()
    return r.status, raw, hd


def _canon(k):
    for h in HEADERS:
        if h.lower() == k.lower():
            return h
    return k


def run(side, key, bad_key):
    """Every case in order; returns {name: reduced answer}."""
    out, ids = {}, {}
    for name, method, path, body, who, gw in CASES:
        path = path.format(**ids) if "{" in path else path
        side.gateway(gw)
        if name == "share_third":
            side.calm()
        h = {}
        if who == "key":
            h["Authorization"] = "Bearer " + key
        elif who == "bad":
            h["Authorization"] = "Bearer " + bad_key
        try:
            status, raw, hd = side.call(method, path, body, h)
        finally:
            side.gateway(True)
        r = reduce(status, raw, hd)
        out[name] = r
        try:
            d = json.loads(raw.decode() or "null") if "json" in (hd.get("Content-Type") or "") else None
        except ValueError:
            d = None
        if name == "share_mint" and isinstance(d, dict):
            ids["a"] = d.get("id", "st_missing")
        if name == "gen_video" and isinstance(d, dict):
            ids["v"] = d.get("id", "missing")
    return out


def sample_keys(api):
    """A good key the fake knows, and an unknown one in the same (real) format."""
    key = api.mint_key(HANDLE, name="parity")
    return key, "lpk_0000000000000000_" + "B" * 43


def diff(want, got, path=""):
    """Plain differences between two reduced answers (want = lpd, got = fake)."""
    out = []
    if type(want) is not type(got):
        return ["%s: lpd %r, fake %r" % (path or "/", want, got)]
    if isinstance(want, dict):
        for k in sorted(set(want) | set(got)):
            p = "%s.%s" % (path, k) if path else k
            if k not in got:
                out.append("%s: lpd has it, the fake does not (%r)" % (p, want[k]))
            elif k not in want:
                out.append("%s: the fake has it, lpd does not (%r)" % (p, got[k]))
            else:
                out += diff(want[k], got[k], p)
    elif isinstance(want, list):
        if len(want) != len(got):
            out.append("%s: lpd %r, fake %r" % (path, want, got))
        else:
            for i, (a, b) in enumerate(zip(want, got)):
                out += diff(a, b, "%s[%d]" % (path, i))
    elif want != got:
        out.append("%s: lpd %r, fake %r" % (path, want, got))
    return out


# ---------------------------------------------------------------------- the fake side
class FakeSide(Side):
    def __init__(self, api):
        self.api = api

    def call(self, method, path, body, headers):
        return http_call(self.api.url, method, path, body, headers)

    def gateway(self, up):
        self.api.set_gateway(up)


def run_fake():
    sys.path.insert(0, ROOT) if ROOT not in sys.path else None
    from tests.fakes.fake_lp_api import start_fake_api
    with start_fake_api("ok", video_polls=0) as api:
        key, bad = sample_keys(api)
        return run(FakeSide(api), key, bad)


# ---------------------------------------------------------------------- the real lpd side (a child process)
class _CF:
    """Cloudflare's tunnel + DNS API, as much as mtunnel.py uses; nothing leaves this machine."""

    def __init__(self):
        self.tunnels, self.records, self.n, self.lock = {}, {}, 0, threading.Lock()

    def handle(self, m, p, body):
        with self.lock:
            if m == "POST" and p.endswith("/cfd_tunnel"):
                self.n += 1
                tid = "00000000-0000-4000-8000-%012d" % self.n
                self.tunnels[tid] = body
                return 200, {"success": True, "result": {"id": tid, "name": body["name"]}}
            if m == "POST" and p.endswith("/dns_records"):
                if any(r["name"] == body["name"] for r in self.records.values()):
                    return 400, {"success": False, "errors": [{"code": 81053}]}
                self.n += 1
                self.records["rec%d" % self.n] = body
                return 200, {"success": True, "result": {"id": "rec%d" % self.n}}
            if m == "GET" and p.endswith("/token"):
                return 200, {"success": True, "result": "cf-run-token-" + p.split("/")[-2]}
            if m == "DELETE" and "/dns_records/" in p:
                self.records.pop(p.split("/")[-1], None)
                return 200, {"success": True, "result": {}}
            if m == "DELETE" and p.endswith("/connections"):
                return 200, {"success": True, "result": None}
            if m == "DELETE" and "/cfd_tunnel/" in p:
                self.tunnels.pop(p.split("/")[-1], None)
                return 200, {"success": True, "result": {}}
        return 404, {"success": False, "errors": [{"code": 7003}]}


def _serve(handler_cls):
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def _cf_server():
    cf = _CF()

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _go(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            st, d = cf.handle(self.command, self.path, json.loads(raw) if raw else None)
            b = json.dumps(d).encode()
            self.send_response(st)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        do_GET = do_POST = do_DELETE = _go

    return _serve(H)


def capture_child(deployd):
    """Runs in the child: the fake as lpd's gateway, lpd over HTTP, CASES against lpd. Prints the reduced answers as JSON."""
    sys.path.insert(0, ROOT)
    from tests.fakes.fake_lp_api import start_fake_api
    with start_fake_api("ok", video_polls=0) as gwapi:
        key, bad = sample_keys(gwapi)
        cf = _cf_server()
        data = tempfile.mkdtemp(prefix="lpd-parity-")          # lpd's throwaway database; removed below (only this folder)
        os.environ.update(LPD_DATA=data, LPD_APP_DOMAIN="example.test", LPD_SHARE_DOMAIN="example.test",
                          LPD_SHARE_CF_API="http://127.0.0.1:%d" % cf.server_address[1], LPD_SHARE_CF_TOKEN="parity-cf-token",
                          LPD_GATEWAY_URL=gwapi.url + "/ai", LPD_PUBLIC_AI_BASE=gwapi.url + "/ai/v1")
        os.environ.pop("LPM_NEW_SIGNUP_HOLD_FROM", None)
        sys.path.insert(0, deployd)
        import lpdeploy as L
        L.log = lambda *a: sys.stderr.write("lpd: " + " ".join(str(x) for x in a) + "\n")
        L.init_db()
        with L.DB_LOCK, L.db() as c:          # the launcher's column lpd reads for a key's account (deployd/test_lpc_api.py does the same)
            try:
                c.execute("alter table users add column registry_handle text")
                c.commit()
            except Exception:
                pass
        import mkeys
        import mlpc
        good = hashlib.sha256(key.encode()).hexdigest()

        def ask(act, body):          # the registry's keys/check, for the one key the fake gateway also knows
            if act != "check":
                time.sleep(0.5)
                return 0, {}
            if body.get("sha256") == good:
                return 200, {"ok": True, "account": HANDLE, "machine": None}
            return 401, {"error": {"code": "invalid_token", "message": "That LogicPacks key is not valid."}}
        mkeys.ask = ask
        real_gateway = mlpc.gateway
        down = "http://127.0.0.1:%d" % _closed_port()

        class LpdSide(Side):
            def __init__(self):
                self.srv = _serve(L.API)

            def call(self, method, path, body, headers):
                return http_call("http://127.0.0.1:%d" % self.srv.server_address[1], method, path, body, dict(headers, Host=LPD_HOST))

            def gateway(self, up):
                mlpc.gateway = real_gateway if up else (lambda: down)

            def calm(self):
                L.BUCKETS.clear()
        try:
            res = run(LpdSide(), key, bad)
        finally:
            import shutil
            if os.path.basename(data).startswith("lpd-parity-"):
                shutil.rmtree(data, ignore_errors=True)
    print(json.dumps(res, sort_keys=True))


def _closed_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def extract(ref, repo=ROOT):
    """git archive <ref> deployd into a fresh temp folder; returns the deployd path (the caller removes the folder)."""
    d = tempfile.mkdtemp(prefix="lpd-src-")
    a = subprocess.run(["git", "-C", repo, "archive", ref, "deployd"], capture_output=True, timeout=120)
    if a.returncode:
        raise RuntimeError("git archive %s deployd: %s" % (ref, a.stderr.decode(errors="replace").strip()))
    subprocess.run(["tar", "-x", "-C", d], input=a.stdout, check=True, timeout=120)
    return d, os.path.join(d, "deployd")


def capture(deployd, timeout=240):
    """Start the child on lpd's source folder; returns the reduced answers of the real lpd."""
    for f in ("lpdeploy.py", "mlpc.py", "mtunnel.py"):
        if not os.path.exists(os.path.join(deployd, f)):
            raise RuntimeError("%s has no %s: not M12's lpd (branch lpc/api)" % (deployd, f))
    env = dict(os.environ, PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([sys.executable, os.path.abspath(__file__), "--child", deployd], capture_output=True, text=True, timeout=timeout,
                       env=env, cwd=tempfile.gettempdir())
    if r.returncode:
        raise RuntimeError("lpd capture failed:\n" + r.stderr[-4000:])
    if "lpd: api error" in r.stderr:            # lpd answered 500 somewhere: that is a harness problem, not a contract
        raise RuntimeError("lpd failed inside while capturing:\n" + r.stderr[-4000:])
    return json.loads(r.stdout.strip().splitlines()[-1])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--lpd", help="M12's deployd folder")
    ap.add_argument("--ref", help="a git ref with M12's deployd (e.g. lpc/api); archived into a temp folder")
    ap.add_argument("--out", default=CONTRACT)
    ap.add_argument("--child", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.child:
        return capture_child(a.child)
    if not (a.lpd or a.ref):
        ap.error("--lpd or --ref")
    tmp = None
    try:
        if a.ref:
            tmp, deployd = extract(a.ref)
        else:
            deployd = os.path.abspath(a.lpd)
        res = capture(deployd)
    finally:
        if tmp:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
    src = a.ref or "a deployd folder"
    if a.ref:
        sha = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short=8", a.ref], capture_output=True, text=True).stdout.strip()
        src = "%s %s" % (a.ref, sha)
    with open(a.out, "w") as f:
        json.dump({"source": "lpd (deployd/mlpc.py, mtunnel.py) at " + src, "cases": res}, f, indent=1, sort_keys=True)
        f.write("\n")
    print("wrote %s (%d cases from %s)" % (a.out, len(res), src))


if __name__ == "__main__":
    main()
