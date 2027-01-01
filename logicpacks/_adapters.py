"""Adapters to the lpc modules other milestones wrote on their own branches, with the shapes they have there (31 Dec):

    M5 lpc/gpu      lp.gpurent.session.start(gpu, provider, max_price, hours, yes, attach=False, out, image) -> rec; .stop(rec);
                    lp.gpurent.keys.run(conn, id, cmd) / interactive_argv(conn, id); lp.gpurent.records.load(id) / cost(rec)
    M6 lpc/connect  lp.ship.deploy(root, name, domain, branch, out) -> {url, kind, ...}; lp.ship.push(root, name, org, private,
                    message, yes, out) -> {url, repo, remote, branch, commit, created}; lp.conn.ls() -> [{name, connected, ...}]
    M7 lpc/share    lp.lpc.share.share(path, role, domain, say) -> Share (url, mode, note, links, stop())

Each returns None when its module is not in this package (or in mock mode), so the SDK's own fallback runs.
"""
import importlib
import sys

from ._base import mocked


def mod(name):
    if mocked():
        return None
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


class GpurentSession:
    """lp.gpurent's record behind the SDK's Session interface (run, ssh_argv, cost_usd, stop; id, gpu, provider, dph)."""

    def __init__(self, rec):
        self.rec = rec
        self.id, self.gpu, self.provider, self.dph = rec["id"], rec.get("gpu"), "%s (your account)" % rec.get("provider"), rec.get("dph")

    def _m(self, name):
        return importlib.import_module("lp.gpurent." + name)

    def run(self, cmd):
        r = self._m("keys").run(self.rec["conn"], self.id, cmd, timeout=3600)
        if r.stdout:
            sys.stdout.write(r.stdout)
        if r.stderr:
            sys.stderr.write(r.stderr)
        return r.returncode

    def ssh_argv(self):
        return self._m("keys").interactive_argv(self.rec["conn"], self.id)

    def cost_usd(self):
        R = self._m("records")
        return round(float(R.cost(R.load(self.id))), 4)

    def stop(self):
        rec = self._m("session").stop(self.rec, reason="lpc.gpu.rent stop", out=sys.stdout)
        return {"cost_usd": round(float(self._m("records").cost(rec)), 4)}


def gpu_rent(gpu, minutes, max_price, image=None):
    """the SDK's own-account path: always the user's own Vast key (provider="vast"), never LogicPacks credits"""
    S = mod("lp.gpurent.session")
    if S is None:
        return None
    rec = S.start(gpu, provider="vast", max_price=max_price, hours=max(1, int(minutes)) / 60.0, yes=True, attach=False,
                  out=sys.stdout, image=image or "pytorch")
    if not isinstance(rec, dict) or not rec.get("id"):
        return None
    return GpurentSession(rec)


def ship_deploy(root, app, branch):
    ship = mod("lp.ship")
    if ship is None:
        return None
    return ship.deploy(root, name=app, branch=branch, out=print)


def ship_push(root, repo, private, message):
    """M6's push takes a repo name (it makes it under the signed-in GitHub user); "owner/name" and URLs stay with the SDK's own push."""
    ship = mod("lp.ship")
    if ship is None or (repo and ("/" in repo or ":" in repo)):
        return None
    return ship.push(root, name=repo, private=private, message=message, yes=True, out=print)


def conn_rows():
    conn = mod("lp.conn")
    if conn is None:
        return None
    out = []
    for r in conn.ls():
        how = r.get("how") or ("set in the environment" if r.get("env") else "lpc connect %s" % r.get("name"))
        if r.get("problem"):
            how = r["problem"]
        out.append({"name": r.get("name"), "connected": bool(r.get("connected")), "account": r.get("account") or r.get("login"), "how": how})
    return out


def share_obj(obj):
    """M7's Share object (or a dict) as (fields, stop)."""
    if isinstance(obj, dict):
        d = dict(obj)
        return d, d.pop("stop", None)
    d = {k: getattr(obj, k, None) for k in ("url", "mode", "note", "links", "folder")}
    return d, getattr(obj, "stop", None)
