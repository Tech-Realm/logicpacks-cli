"""The example notebooks that come with the SDK.

    lpc.examples.ls()              # names and what each shows
    lpc.examples.copy()            # copy them all into ./logicpacks-examples (never overwrites your edits)
    lpc.examples.path("01_quickstart")
"""
import os
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))


def _all():
    return sorted(f for f in os.listdir(HERE) if f.endswith(".ipynb"))


def ls():
    """[{name, title}] of every example notebook."""
    import json
    out = []
    for f in _all():
        title = ""
        try:
            with open(os.path.join(HERE, f), encoding="utf-8") as fh:
                cells = json.load(fh).get("cells") or []
            src = "".join(cells[0].get("source") or []) if cells else ""
            title = next((ln.lstrip("# ").strip() for ln in src.splitlines() if ln.strip()), "")
        except (OSError, ValueError):
            pass
        out.append({"name": f[:-6], "title": title})
    return out


def path(name):
    """The full path of one example (by name, with or without .ipynb, or by its number: "01")."""
    for f in _all():
        if f == name or f[:-6] == name or f.startswith(str(name) + "_"):
            return os.path.join(HERE, f)
    raise FileNotFoundError("no example called %s; lpc.examples.ls() lists them" % name)


def copy(dest="logicpacks-examples", overwrite=False):
    """Copy the notebooks into dest (made if needed). Existing files are kept unless overwrite=True. Returns the copied paths."""
    os.makedirs(dest, exist_ok=True)
    done = []
    for f in _all():
        to = os.path.join(dest, f)
        if os.path.exists(to) and not overwrite:
            continue
        shutil.copyfile(os.path.join(HERE, f), to)
        done.append(to)
    return done
