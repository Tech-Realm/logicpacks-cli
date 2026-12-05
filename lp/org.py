"""`lp org ...`: LogicPacks org operations (keys, sandbox re-runs) and `lp pack evidence` (anyone: check a re-run).

  lp org root init [--dev]                 make the ROOT key; it lives only in this machine's vault (key ceremony)
  lp org subkey new --out FILE              make an online SUBKEY on the signing host (secret stays in FILE, mode 600)
  lp org subkey certify <pub-hex> [--days]  the root certifies a subkey (prints the certificate JSON)
  lp org subkey install FILE CERT.json      attach the certificate to the subkey file
  lp org verify <space/pack> [--sandbox H] [--runs 3] [--submit]
                                            re-run the pack in the org's isolated sandbox VM, 3 fresh runs, and send the
                                            record to the registry, which signs it with the subkey
  lp pack evidence <space/pack>             fetch the signed evidence and check it against lp's pinned roots
"""
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time

from . import __version__, ed25519, orgkeys, util, yamlish
from .util import LpError

ROOT_NAME = "LP_ORG_ROOT_KEY"
SANDBOX_POLICY = "isolated VM on its own NAT bridge: public internet only; LAN, private ranges, the host and SMTP blocked; " \
                 "no keys, no vault, fresh HOME per run"

RUNNER = r'''
import hashlib, json, os, platform, shutil, socket, subprocess, sys, tarfile, time, urllib.request
work, ver, n, name = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
def get(u):
    return urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "lp-org-runner/1"}), timeout=120).read()
pyz = os.path.join(work, "lp.pyz")
if len(sys.argv) > 5:   # local test run: a given zipapp instead of the released one
    data = open(sys.argv[5], "rb").read()
    got = hashlib.sha256(data).hexdigest()
else:
    base = "https://downloads.logicpacks.io/lp/%s/lp.pyz" % ver
    data = get(base)
    want = get(base + ".sha256").decode().split()[0]
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        sys.exit("lp.pyz sha256 mismatch")
open(pyz, "wb").write(data)
src = os.path.join(work, "src", name)
with tarfile.open(os.path.join(work, "pack.tgz")) as t:
    for m in t.getmembers():
        if m.name.startswith("/") or ".." in m.name.split("/") or not (m.isfile() or m.isdir()):
            sys.exit("unsafe path in pack archive: %s" % m.name)
    t.extractall(src)
def hashes(d):
    out = {}
    for r, _, fs in os.walk(d):
        for f in fs:
            p = os.path.join(r, f)
            out[os.path.relpath(p, d)] = hashlib.sha256(open(p, "rb").read()).hexdigest()
    return out
eh = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); from lp import verify; print(verify.evidence_hash(%r))" % (pyz, src)],
                    capture_output=True, text=True).stdout.strip()
runs = []
for i in range(n):
    d = os.path.join(work, "run%d" % (i + 1), name)
    shutil.copytree(src, d)
    before = hashes(d)
    home = os.path.join(work, "home%d" % (i + 1))
    os.makedirs(home)
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": home, "LP_HOME": os.path.join(home, ".logicpacks"),
           "LP_NO_UPDATE_CHECK": "1", "LP_NO_NOTICES": "1", "LP_REGISTRY": "http://127.0.0.1:9", "LP_MASTER_BACKEND": "file", "LANG": "C.UTF-8"}
    t0 = time.time()
    try:
        p = subprocess.run([sys.executable, pyz, "pack", "check", d, "--json"], env=env, cwd=d, capture_output=True, text=True, timeout=1800)
        rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", "timeout after 1800 s"
    checks = []
    try:
        js = json.loads(out)
        for c in (js.get("results") or js.get("checks") or []):
            checks.append({"name": c.get("name"), "ok": bool(c.get("ok"))})
    except Exception:
        pass
    after = hashes(d)
    arts = {k: v for k, v in after.items() if before.get(k) != v}
    runs.append({"run": i + 1, "ok": rc == 0, "exit": rc, "secs": round(time.time() - t0, 1), "checks": checks,
                 "output_tail": (out + err)[-1500:], "artifacts": dict(sorted(arts.items())[:50])})
print(json.dumps({"evidence_hash": eh, "runs": runs,
                  "runner": {"host": socket.gethostname(), "os": platform.platform(), "python": platform.python_version(),
                             "lp": ver, "lp_sha256": got, "started": int(time.time())}}))
'''


def _vault():
    from . import vault
    return vault.Vault()


def root_secret():
    v = _vault().get(ROOT_NAME)
    if not v:
        raise LpError("no org root key in this vault (lp org root init)")
    d = json.loads(v)
    return d["kid"], bytes.fromhex(d["secret"])


def cmd_root_init(a):
    v = _vault()
    if v.get(ROOT_NAME) and not a.force:
        raise LpError("this vault already holds an org root key (%s); --force replaces it" % json.loads(v.get(ROOT_NAME))["kid"])
    sk, pk = ed25519.generate()
    kid = "lp-root-%s%s" % ("dev-" if a.dev else "", time.strftime("%Y-%m"))
    v.put(ROOT_NAME, json.dumps({"kid": kid, "secret": sk.hex(), "dev": bool(a.dev)}),
          {"hosts": [], "provider": "logicpacks-org", "note": "org root signing key (never leaves this vault)"})
    print(json.dumps({"kid": kid, "pub": pk.hex(), "dev": bool(a.dev)}))
    print("Pin it in lp/orgkeys.py ROOTS and release lp. The secret is only in this vault.", file=sys.stderr)
    return 0


def cmd_subkey(a):
    if a.sub == "new":
        sk, pk = ed25519.generate()
        util.write_private(a.out, json.dumps({"secret": sk.hex(), "pub": pk.hex(), "cert": None}).encode())
        os.chmod(a.out, 0o600)
        print(pk.hex())
        return 0
    if a.sub == "certify":
        kid, sk = root_secret()
        print(json.dumps(orgkeys.make_cert(kid, sk, a.arg, days=a.days, sub_kid=a.kid), indent=1))
        return 0
    if a.sub == "install":
        d = json.load(open(a.arg, encoding="utf-8"))
        cert = json.load(open(a.cert, encoding="utf-8"))
        if cert.get("pub") != d.get("pub"):
            raise LpError("certificate is for another subkey")
        orgkeys.check_cert(cert)
        d["cert"] = cert
        util.write_private(a.arg, json.dumps(d).encode())
        os.chmod(a.arg, 0o600)
        print("subkey %s installed (root %s)" % (cert["kid"], cert["root"]))
        return 0
    raise LpError("usage: lp org subkey new|certify|install")


def run_in_sandbox(pdir, host, runs=3, local_pyz=None):
    name = os.path.basename(os.path.normpath(pdir))
    if not all(c.isalnum() or c in "-_." for c in name):
        raise LpError("unexpected pack folder name %r" % name)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for r, ds, fs in os.walk(pdir):
            ds[:] = [x for x in ds if x not in (".git", "__pycache__", "reviews")]
            for f in fs:
                p = os.path.join(r, f)
                rel = os.path.relpath(p, pdir)
                if rel in ("outcome/results.json", ".lp-bundle.json"):
                    continue
                t.add(p, arcname=rel)
    work = "/tmp/lp-org-%s" % os.urandom(6).hex()
    tmp = tempfile.mkdtemp()
    try:
        for fname, data in (("pack.tgz", buf.getvalue()), ("runner.py", RUNNER.encode())):
            with open(os.path.join(tmp, fname), "wb") as f:
                f.write(data)
        if host == "local":   # tests: same runner, this machine, a given zipapp
            w = os.path.join(tmp, "work")
            os.makedirs(w)
            os.replace(os.path.join(tmp, "pack.tgz"), os.path.join(w, "pack.tgz"))
            p = subprocess.run([sys.executable, os.path.join(tmp, "runner.py"), w, __version__, str(runs), name, local_pyz],
                               capture_output=True, text=True, timeout=3 * 1900)
            if p.returncode:
                raise LpError("local run failed: %s" % (p.stderr or p.stdout)[-800:])
            return json.loads(p.stdout.strip().splitlines()[-1])
        subprocess.run(["ssh", "-o", "BatchMode=yes", host, "mkdir -p %s" % work], check=True, timeout=60)
        subprocess.run(["scp", "-q", "-o", "BatchMode=yes", os.path.join(tmp, "pack.tgz"), os.path.join(tmp, "runner.py"),
                        "%s:%s/" % (host, work)], check=True, timeout=300)
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", host, "python3 %s/runner.py %s %s %d %s; rc=$?; rm -rf %s; exit $rc"
                            % (work, work, __version__, runs, name, work)], capture_output=True, text=True, timeout=3 * 1900 + 300)
        if p.returncode:
            raise LpError("sandbox run failed: %s" % (p.stderr or p.stdout)[-800:])
        return json.loads(p.stdout.strip().splitlines()[-1])
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_verify(a):
    from . import client, packs
    if "/" not in a.pack:
        raise LpError("give space/pack")
    space, name = a.pack.split("@")[0].split("/", 1)
    pdir = os.path.abspath(a.path) if a.path else packs.resolve_pack("%s/%s" % (space, name))
    if os.path.basename(os.path.normpath(pdir)) != name:
        raise LpError("--path must be the pack folder named %s" % name)
    pd = yamlish.load_file(os.path.join(pdir, "pack.yaml")) or {}
    res = run_in_sandbox(pdir, a.sandbox, a.runs)
    rec = {"space": space, "pack": name, "version": str(pd.get("version")), "evidence_hash": res["evidence_hash"],
           "runs": res["runs"], "runner": dict(res["runner"], policy=SANDBOX_POLICY),
           "needs_keys": list((pd.get("needs") or {}).get("env") or [])}
    ok = sum(1 for r in res["runs"] if r["ok"])
    print("%s/%s@%s: %d/%d sandbox runs passed (evidence %s)" % (space, name, rec["version"], ok, len(res["runs"]), rec["evidence_hash"][:19]))
    if a.submit:
        r = client.Registry().post("/v1/admin/evidence", rec, auth=True)
        print("signed and stored by the registry (subkey %s)" % r.get("kid"))
    elif a.json:
        print(json.dumps(rec, indent=1))
    return 0 if ok == len(res["runs"]) else 1


def cmd_evidence(a):
    from . import client, packs
    ref = a.pack.split("@")[0]
    if "/" not in ref:
        raise LpError("give space/pack")
    space, name = ref.split("/", 1)
    version = a.pack.split("@")[1] if "@" in a.pack else None
    local_hash = None
    try:
        from .verify import evidence_hash
        pdir = packs.resolve_pack(ref)
        pd = yamlish.load_file(os.path.join(pdir, "pack.yaml")) or {}
        version = version or str(pd.get("version"))
        local_hash = evidence_hash(pdir)
    except LpError:
        if not version:
            raise
    doc = client.Registry().get("/v1/evidence/%s/%s/%s" % (space, name, version), auth=client.have_identity())
    payload, root = orgkeys.check_doc(doc)
    same = local_hash is None or local_hash == payload["evidence_hash"]
    out = {"pack": "%s/%s@%s" % (space, name, version), "signed_by": doc["cert"]["kid"], "root": root["kid"],
           "dev_root": bool(root.get("dev")), "ok_runs": payload["ok_runs"], "total_runs": payload["total_runs"],
           "issued_at": payload["issued_at"], "runner": payload["runner"], "matches_local_copy": same}
    if a.json:
        print(json.dumps(dict(out, payload=payload), indent=1))
    else:
        print("%s: re-run by LogicPacks in its isolated sandbox, %d/%d runs passed, %s" % (
            out["pack"], out["ok_runs"], out["total_runs"], time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(out["issued_at"]))))
        print("signature OK: subkey %s, root %s%s" % (out["signed_by"], out["root"],
                                                      "  (TEMPORARY DEV ROOT, before the key ceremony)" if out["dev_root"] else ""))
        print("runner: %s, lp %s, %s" % (payload["runner"].get("os"), payload["runner"].get("lp"), payload["runner"].get("policy")))
        for r in payload["runs"]:
            print("  run %d: %s (%ss) %s" % (r["run"], "PASS" if r["ok"] else "FAIL", r.get("secs"),
                                            ", ".join("%s %s" % (c["name"], "ok" if c["ok"] else "FAIL") for c in r.get("checks") or [])))
        if not same:
            print("WARNING: your local copy differs from what LogicPacks re-ran (evidence hash mismatch)")
    return 0 if same and payload["ok_runs"] == payload["total_runs"] else 1


def add_parsers(sub, psub):
    o = sub.add_parser("org", help="LogicPacks org operations: root/subkey signing keys, sandbox re-runs")
    osub = o.add_subparsers(dest="org_cmd")
    r = osub.add_parser("root", help="org root key (key ceremony)")
    r.add_argument("action", choices=["init"])
    r.add_argument("--dev", action="store_true", help="a TEMPORARY development root (before the ceremony)")
    r.add_argument("--force", action="store_true")
    r.set_defaults(fn=cmd_root_init)
    s = osub.add_parser("subkey", help="online signing subkey: new | certify <pub-hex> | install FILE CERT.json")
    s.add_argument("sub", choices=["new", "certify", "install"])
    s.add_argument("arg", nargs="?")
    s.add_argument("cert", nargs="?")
    s.add_argument("--out")
    s.add_argument("--days", type=int, default=90)
    s.add_argument("--kid")
    s.set_defaults(fn=cmd_subkey)
    v = osub.add_parser("verify", help="re-run a pack in the org sandbox VM (3 fresh runs) and submit the record")
    v.add_argument("pack")
    v.add_argument("--sandbox", default="oh-sandbox", help="ssh host of the isolated sandbox VM")
    v.add_argument("--runs", type=int, default=3)
    v.add_argument("--path", help="the pack folder (e.g. from a clone of the space repo) instead of resolving it")
    v.add_argument("--submit", action="store_true", help="send to the registry (admin), which signs and stores it")
    v.add_argument("--json", action="store_true")
    v.set_defaults(fn=cmd_verify)
    e = psub.add_parser("evidence", help="LogicPacks' signed sandbox re-run of a pack: fetch and check the signature")
    e.add_argument("pack")
    e.add_argument("--json", action="store_true")
    e.set_defaults(fn=cmd_evidence)
