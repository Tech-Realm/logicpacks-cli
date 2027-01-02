# lpc on Chocolatey

```
choco install lpc
lpc .
```

The package installs the `logicpacks` PyPI package for the **current user** and adds `lpc` / `logicpacks`
shims. That is the only system-wide change (the shims in Chocolatey's bin folder).

- With `uv` on PATH: `uv tool install logicpacks==<version>`.
- Otherwise: `python -m pip install --user logicpacks==<version>` with Python 3.9+ (py launcher or python.exe,
  never the Microsoft Store stub). Python is not installed for you.
- Force one: `choco install lpc --params "'/Method:uv'"` or `"'/Method:pip'"` (or `LPC_CHOCO_METHOD`).
- Run choco from your own elevated account, not SYSTEM, so the user install lands in your profile.

`choco uninstall lpc` removes the shims and that user install (it records the method in
`tools\lpc-install-state.txt`). `%USERPROFILE%\.logicpacks` stays.

Package version = `lp/__init__.py` version. The install script maps it to the PyPI version: a 4th part is a
package fix (1.0.47.20270101 installs 1.0.47), a prerelease label loses its dots (1.0.48-rc1 and 1.0.48-rc.1
both install 1.0.48rc1), `+build` metadata is dropped.
Build: `choco pack lpc.nuspec`. Pushing to the community feed is a release lead step only.
Or in containers on a Linux docker host: `install/distros/pack-in-containers.sh <repo root> <out dir> choco`
(from a Mac: `PACK_HOST=user@host install/distros/pack-remote.sh <commit> dist/distros choco`). It packs with
`chocolatey/choco` (Linux), then runs `tests/test_distro_snap_choco.py` under PowerShell 7 against the packed
`.nupkg`: its contents, and its own install / uninstall scripts for the uv and pip paths (Chocolatey helpers stubbed).

## Before `choco pack` (release order)

The package does not carry lpc: at install time it pulls `logicpacks==<nuspec version>` from **PyPI**. So:

1. Bump `lp/__init__.py`, the nuspec `<version>` and the snap `version` together (the test fails if they drift).
2. Publish that version to PyPI first, and check it has the `lpc` console script
   (`pip download logicpacks==<v> --no-deps` and look for `lpc = ` in `entry_points.txt`).
   PyPI 1.0.47 and older have no `lpc` entry point: a package packed against them installs no `lpc` command and
   only shims `logicpacks`, with a warning.
3. Only then `choco pack` and push.

## Community feed moderation and multi-user machines

- The package downloads logicpacks from PyPI at install time. It is pinned to one exact version, and pip/uv check
  the PyPI file hashes over HTTPS, but the package itself carries no checksum. Moderators may ask about this;
  the answer is that the payload is a pinned PyPI release installed per user, the same as `pipx install`.
- The shims point into the installing user's profile (uv's tool bin, or Python's user Scripts folder). Other
  users on the same machine get a shim that points at a profile they cannot read, so for them `lpc` fails.
  Each user who needs lpc on a shared machine should run `uv tool install logicpacks` (or
  `pip install --user logicpacks`) themselves instead.
The scripts are PowerShell 5.1 safe; `tests/test_distro_snap_choco.py` lints them.
