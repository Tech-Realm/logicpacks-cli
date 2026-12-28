"""Spaces and packs from Python (the same as `lp spaces` and `lp pack`).

    lpc.spaces.search("pdf")          # public spaces (and yours when signed in)
    lpc.spaces.categories()
    lpc.spaces.packs()                # your packs and the ones shared with you
    lpc.spaces.find("invoice")        # packs that match
    lpc.spaces.use("space/pack")      # a pack's spec, routes and key needs
"""
from ._base import Info, Table, mocked, run_cli

__all__ = ["search", "categories", "packs", "find", "use"]


def _json(argv):
    _, text, objs = run_cli(argv)
    if objs:
        return objs[-1] if len(objs) == 1 else objs
    return {"text": text}


def _rows(d, *keys):
    if isinstance(d, list):
        return Table(Info(x) if isinstance(x, dict) else Info(value=x) for x in d)
    for k in keys:
        if isinstance(d.get(k), list):
            return Table(Info(x) if isinstance(x, dict) else Info(value=x) for x in d[k])
    return Info(d)


def search(query="", category=None):
    """Public-approved spaces that match (and yours when signed in)."""
    if mocked():
        return Table([Info(id="demo/pdf-tools", title="PDF tools (mock)", category="documents")])
    return _rows(_json(["spaces", "search"] + query.split() + (["--category", category] if category else []) + ["--json"]), "spaces", "results")


def categories():
    if mocked():
        return Table([Info(value="documents"), Info(value="media")])
    return _rows(_json(["spaces", "categories", "--json"]), "categories")


def packs():
    """Your packs and the ones shared with you."""
    if mocked():
        return Table()
    return _rows(_json(["packs", "--json"]), "packs")


def find(query):
    """Packs (registry and local spaces) that match."""
    if mocked():
        return Table([Info(pack="demo/pdf-tools/extract", summary="text out of PDFs (mock)")])
    return _rows(_json(["pack", "find"] + query.split() + ["--json"]), "packs", "results")


def use(ref):
    """A pack's spec, routes, env needs and key status."""
    return Info(_json(["pack", "use", ref, "--json"]))
