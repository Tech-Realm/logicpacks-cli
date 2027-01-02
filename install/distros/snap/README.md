# lpc snap

The recipe is [`snap/snapcraft.yaml`](../../../snap/snapcraft.yaml) at the **repo root** (not in this folder). It
builds the `lpc` snap from this repo's source tree (PyPI package `logicpacks`, base core24, python plugin, amd64
and arm64). Publishing to the Snap Store is a release lead step only.

Build it from the repo root:

```
cd <repo root>
snapcraft pack                         # default: builds in an LXD/Multipass core24 instance
snapcraft remote-build                 # or on Launchpad (amd64 + arm64); needs the repo to be a git checkout
```

Or in containers, on any Linux amd64 docker host (no LXD, no snapd daemon; this is how it was packed and checked):

```
install/distros/pack-in-containers.sh <repo root> <out dir> snap                # on the Linux host itself
PACK_HOST=user@host install/distros/pack-remote.sh <commit> dist/distros snap   # from a Mac: one commit over ssh
```

It runs pinned snapcraft 8.x and core24 revisions (SHA3-384 checked) with `--destructive-mode` in a fresh
`ubuntu:24.04` container (= core24, so a clean build), then unpacks the `.snap` to `/snap/lpc/current` next to core24
and runs `lpc --version`, `logicpacks --version`, `lpc agent-help --json` and `lpc --help` the way snap-exec starts
them, in `ubuntu:24.04` (no host Python), `debian:12` and `fedora:41`. `all` instead of `snap` also packs the
Chocolatey package. Output: `lpc_<v>_amd64.snap`, `SHA256SUMS`, `logs/`. arm64 needs remote-build (or pinned arm64
revisions on an arm64 host). Emulating arm64 on an amd64 docker host is not the cheap way: the host needs qemu-user
binfmt handlers registered (a kernel-wide setting for every container on it, e.g. `docker run --privileged
tonistiigi/binfmt --install arm64`), arm64 snapcraft/core24 revisions pinned here, and a python part build under
qemu runs many times slower. Use `snapcraft remote-build` (Launchpad builds amd64 + arm64 natively) at release.

Why the repo root: snapcraft 8 with core24 builds in an isolated instance and mounts only the project folder
(the folder that holds `snap/snapcraft.yaml`) at `/root/project`; `remote-build` uploads only that folder too.
With the recipe under `snap/` at the repo root, the part's `source: .` is the repo root, so `pyproject.toml`
is there in every mode. `snapcraft pack --destructive-mode` also works, but only on an Ubuntu 24.04 host.

```
sudo snap install lpc --classic
lpc .
```

## Why classic confinement

`lpc` is a developer tool that works on the folders you point it at, the same way `code .` does. A strictly
confined snap could not do its job:

- **It opens any folder.** `lpc .` and `lpc code .` read and write the project folder you are in, anywhere on
  disk (including hidden folders, external drives and `/srv`-style paths). Strict snaps only see `$HOME`
  through the `home` interface, minus dot-folders.
- **It opens your browser.** The hub and the coding workspace open in your normal browser with a one-time pair
  token; `lpc login` opens the sign-in page. Under strict confinement `xdg-open` goes through a portal that
  is missing on many servers and minimal desktops.
- **It runs your tools.** The workspace terminal, Jupyter/Python (via uv), git, gh, wrangler and cloudflared
  are the user's own programs, started as the user. A strict snap cannot exec host binaries.
- **It downloads and runs its native binary** (`lpws`, sha256-checked, cached in `~/.logicpacks/bin`) and
  serves it on 127.0.0.1.

Classic confinement needs a manual review by the Snap Store. Request it with the points above.

## Build notes

- Classic snaps cannot use the base's Python at run time, so the part stages Python 3.12 from the archive,
  builds the venv with `--copies` and uses `enable-patchelf` so the binaries load the staged libraries.
- The apps start as `bin/python3 $SNAP/bin/<script>`, not `bin/<script>`: the venv scripts begin with
  `#!/usr/bin/env python3.12`, and a classic snap keeps the user's PATH, so that line finds the host's Python or
  none (the packed snap failed that way in a clean ubuntu:24.04). No `environment: PATH` either: it would leak the
  snap's python and pip into the terminal and tools lpc starts.
- The `lpc` app needs a `logicpacks` version that ships the `lpc` console script. The `logicpacks` app
  works on every version.
- The snap `version` must match `lp/__init__.py`; `tests/test_distro_snap_choco.py` checks it.
- The snap is built from the checked-out tree, not PyPI, so the version you build is the tree you have:
  bump `lp/__init__.py` and the snap `version` together (the test fails if they drift) before `snapcraft pack`.

## Undo

`sudo snap remove lpc`. Your files in `~/.logicpacks` stay.
