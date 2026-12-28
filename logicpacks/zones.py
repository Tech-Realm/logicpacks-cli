"""Sharing a workspace and Zones from Python (the web's Share > People and Zones tabs; the same as `lp workspace share` and `lp zones`).

    lpc.zones.share("@ana", preset="sandboxed", project=8140)     # a developer invite with a preset; no preset = a viewer
    lpc.zones.ls()                                                 # each person's preset and zones
    lpc.zones.set(invite_id, preset="developer")                   # or zones={"terminal": "sandboxed", "deploy": "preview"}
    lpc.zones.presets(); lpc.zones.preset_save("mine", {...}); lpc.zones.preset_rm("mine")
    lpc.zones.unshare(invite_id)

The yolo preset (everything, your own shell) needs yes=True. Nothing here costs credits.
"""
from ._base import Info, NeedsLp, lp_call, mocked

__all__ = ["share", "unshare", "listing", "ls", "set", "presets", "preset_save", "preset_rm"]


def _z():
    try:
        from lp import zones
    except ImportError:
        raise NeedsLp("sharing and zones need a newer lp (`lp zones`): pip install -U logicpacks") from None
    return zones


def _m():
    from . import _mock
    return _mock


def share(who, preset=None, role=None, project=None, machine=None, yes=False, days=None):
    """Invite someone (email or @handle) to a project (a port, or "t3:<id>") of a workspace. Returns {invite (with .link), shares}."""
    if mocked():
        return _m().z_share(who, preset, role, yes)
    return Info(lp_call(_z().share, who, preset=preset, role=role, project=project, machine=machine, yes=yes, days=days))


def unshare(invite, machine=None):
    if mocked():
        return _m().z_unshare(invite)
    return Info(lp_call(_z().unshare, invite, machine))


def listing(machine=None):
    """Who the workspace is shared with."""
    if mocked():
        return _m().z_ls()
    return Info(lp_call(_z().listing, machine))


def ls(machine=None):
    """Each invited person's preset and zones."""
    if mocked():
        return _m().z_ls()
    return Info(lp_call(_z().zones_ls, machine))


def set(invite, preset=None, zones=None, machine=None, yes=False):
    """One preset for everything, or single zones (terminal, keys, coding, studio, gpu, deploy, apps, net)."""
    if mocked():
        return _m().z_set(invite, preset, zones, yes)
    return Info(lp_call(_z().set_zones, invite, preset=preset, zones=zones, machine=machine, yes=yes))


def presets(machine=None):
    if mocked():
        return Info(presets=dict(_m().Z_PRESETS), default="developer", order=list(_m().Z_PRESETS))
    return Info(lp_call(_z().presets, machine))


def preset_save(name, zones, key=None, machine=None):
    if mocked():
        _m().Z_PRESETS[key or name.lower()] = dict(zones)
        return presets()
    return Info(lp_call(_z().preset_save, name, zones, key=key, machine=machine))


def preset_rm(key, machine=None):
    if mocked():
        _m().Z_PRESETS.pop(key, None)
        return presets()
    return Info(lp_call(_z().preset_rm, key, machine))
