"""M17 contract guard: every lp.gpurent.link module imports and keeps the signatures in release-window/M17-CONTRACT.md.

Parts may ADD keyword parameters with defaults (after the contract ones); they may not rename, drop or reorder the contract ones.
Owner: M17-INT. Change this file only together with M17-CONTRACT.md.
"""
import dataclasses
import importlib
import inspect
import unittest

# module -> {name: [contract parameter names in order]}; a class maps "__init__" (self left out) or None (just exists)
CONTRACT = {
    "filesel": {
        "is_secret": ["relpath", "head"],
        "select": ["root", "with_secrets", "extra_ignores"],
    },
    "remote": {
        "Remote.from_rec": ["rec"],
        "Remote.ssh_argv": ["cmd", "batch", "tty"],
        "Remote.rsync_e": [],
        "Remote.target": ["path"],
        "rsync_bin": [],
    },
    "xfer": {
        "push": ["remote", "sel", "remote_dir", "delete"],
        "pull": ["remote", "root", "remote_dir", "exclude_secret", "only"],
    },
    "watch": {
        "SyncLoop.__init__": ["remote", "root", "remote_dir", "interval", "with_secrets"],
        "SyncLoop.start": [],
        "SyncLoop.stop": ["final"],
        "SyncLoop.status": [],
    },
    "note": {
        "info_from": ["rec", "mode", "remote_dir", "sync"],
        "write": ["root", "info"],
        "mark_stopped": ["root", "cost", "ended"],
        "read": ["root"],
    },
    "modes": {
        "choose": ["flag", "tty", "json_out", "ask"],
        "start": ["mode", "rec", "root", "opts"],
        "on_stop": ["mode", "rec", "root", "opts", "ask"],
    },
    "move": {
        "install_lpc": ["remote", "version", "wheel_sha256"],
        "state_paths": ["ws_root"],
        "push_state": ["remote", "ws_root"],
        "pull_state": ["remote", "ws_root"],
        "start_remote_hub": ["remote", "remote_dir"],
        "Forward.__init__": ["remote", "remote_port", "local_port"],
        "Forward.close": [],
        "hand_off": ["ws_id", "forward", "rec"],
        "hand_back": ["ws_id"],
    },
}

DATACLASS_FIELDS = {
    ("filesel", "Selection"): ["root", "files", "skipped_secret", "skipped_ignored", "total_bytes"],
    ("xfer", "Result"): ["ok", "sent", "bytes", "method", "changed", "error"],
    ("remote", "Remote"): ["rid", "conn", "home"],
}

CONSTANTS = {
    ("note", "NOTE"): "GPU-ACCESS.md",
    ("note", "STATE"): ".lpc/gpu.json",
}


def _get(mod, dotted):
    obj = mod
    for part in dotted.split("."):
        obj = getattr(obj, part)
    return obj


def _params(fn, drop_self):
    sig = inspect.signature(fn)
    ps = [p for p in sig.parameters.values() if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    if drop_self and ps and ps[0].name in ("self", "cls"):
        ps = ps[1:]
    return ps


class ContractTest(unittest.TestCase):
    def test_package(self):
        pkg = importlib.import_module("lp.gpurent.link")
        self.assertEqual(pkg.MODES, ("terminal", "sync", "note", "move"))

    def test_signatures(self):
        for modname, names in CONTRACT.items():
            mod = importlib.import_module("lp.gpurent.link." + modname)
            for dotted, want in names.items():
                with self.subTest(f"{modname}.{dotted}"):
                    obj = _get(mod, dotted)
                    self.assertTrue(callable(obj), f"{modname}.{dotted} is not callable")
                    if dotted.endswith("from_rec"):
                        obj = inspect.unwrap(obj)
                    ps = _params(obj, drop_self="." in dotted)
                    got = [p.name for p in ps][: len(want)]
                    self.assertEqual(got, want, f"{modname}.{dotted}: contract params changed")
                    # anything added after the contract ones needs a default, so old callers keep working
                    for p in ps[len(want):]:
                        self.assertIsNot(p.default, p.empty, f"{modname}.{dotted}: new param {p.name} needs a default")

    def test_defaults_that_callers_rely_on(self):
        filesel = importlib.import_module("lp.gpurent.link.filesel")
        xfer = importlib.import_module("lp.gpurent.link.xfer")
        modes = importlib.import_module("lp.gpurent.link.modes")
        sig = inspect.signature
        self.assertEqual(sig(filesel.is_secret).parameters["head"].default, b"")
        self.assertEqual(tuple(sig(filesel.select).parameters["with_secrets"].default), ())
        self.assertIs(sig(xfer.push).parameters["delete"].default, False)
        self.assertIs(sig(xfer.pull).parameters["exclude_secret"].default, True)
        self.assertIsNone(sig(modes.choose).parameters["flag"].default)

    def test_dataclasses(self):
        for (modname, cls), want in DATACLASS_FIELDS.items():
            with self.subTest(f"{modname}.{cls}"):
                obj = getattr(importlib.import_module("lp.gpurent.link." + modname), cls)
                self.assertTrue(dataclasses.is_dataclass(obj))
                got = [f.name for f in dataclasses.fields(obj)][: len(want)]
                self.assertEqual(got, want)

    def test_constants(self):
        for (modname, name), want in CONSTANTS.items():
            self.assertEqual(getattr(importlib.import_module("lp.gpurent.link." + modname), name), want)


if __name__ == "__main__":
    unittest.main()
