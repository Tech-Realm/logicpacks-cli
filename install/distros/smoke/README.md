# Cross-distro install smoke (lpc)

Checks that the `logicpacks` wheel built from this branch installs and runs on six Linux distros (seven images), the way each quick
start says, with no browser, no lpws/m70 binaries and (by default) no network.

| distro | base image | install |
|---|---|---|
| ubuntu-24.04 | ubuntu:24.04 | `pipx install` |
| ubuntu-24.04-cups | ubuntu:24.04 + cups-bsd | `pipx install` |
| ubuntu-22.04 | ubuntu:22.04 | `python3 -m pip install --user` |
| debian-stable | debian:stable | `pipx install` |
| fedora | fedora:latest | `uv tool install` |
| archlinux | archlinux:latest | `uv tool install` |
| alpine | alpine:latest (musl) | `pipx install` |

Each container runs `lpc --version`, `lpc --help`, `lpc doctor --json` and the one lpc name-clash check
(`../clash-check.sh --json`): LogicPacks' lpc must be the one that runs. The cups image also has the CUPS printer tool
`/usr/sbin/lpc`; its clash row must see it (`LPC_SMOKE_EXPECT_OTHER`) and still find ours first. Offline (`--network none`, the default) the
doctor's `logicpacks/api` row must say plainly that the API is not answering.

```bash
uv build --wheel --out-dir /some/scratch            # on the Mac, from this worktree
# copy the wheel + this folder to your own dir on our build host, then there:
nice -n 19 bash run_smoke.sh --wheel logicpacks-X-py3-none-any.whl --out <dir> [--distros alpine,fedora] [--network bridge]
```

Results: `<dir>/<distro>.json` per distro, `<dir>/summary.json`, raw outputs under `<dir>/raw/<distro>/`.
Exit 0 = all passed, 1 = a distro failed, 2 = usage/wrong host, 3 = the load never dropped under the gate.

Rules it keeps: build host only (the hosts named in `LPC_SMOKE_HOSTS`), load gate (start < 30, pause our container / stop our build at 40), nice 19,
low CPU weight in `lpd-internal.slice`. It creates and removes only `lpc-smoke-<run id>-*` containers and
`lpc-smoke-<distro>:<run id>` images (each right after its distro), and removes a base image only if this run pulled it.
It never prunes. `tests/test_distro_smoke_files.py` checks these files locally without docker.
