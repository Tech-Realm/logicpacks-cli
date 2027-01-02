# lpc (LogicPacks CLI) Dev Container Feature

Installs `lpc` and `logicpacks` (the `logicpacks` package from PyPI) into a dev container, with uv or pipx. Works on
Debian, Ubuntu and Alpine base images, and on the `mcr.microsoft.com/devcontainers/*` images built on them.

## Example usage

```jsonc
"features": {
    "ghcr.io/tech-realm/devcontainer-features/lpc:1": {}
}
```

Pinned version, native binaries baked into the image:

```jsonc
"features": {
    "ghcr.io/tech-realm/devcontainer-features/lpc:1": {
        "version": "1.1.1",
        "withNative": true
    }
}
```

Not published to ghcr yet. Until it is, copy `src/lpc/` into your repo's `.devcontainer/lpc/` and use it as a local
feature: `"features": {"./lpc": {}}`.

## Options

| Options Id | Description | Type | Default Value |
|-----|-----|-----|-----|
| version | Version of the logicpacks package to install: `latest`, or an exact version such as `1.1.1`. | string | latest |
| withNative | Also download the native binaries (lpws, m70) this lpc pins, sha256-checked, at image build time (`lpc update --version`), so the first `lpc .` needs no download. | boolean | false |
| nativeVersion | With withNative: which binaries version to bake in. `pinned` = the one this lpc release was tested with; `latest`; or a version such as `0.1.0`. | string | pinned |
| installer | `auto` (uv when it is on PATH, else pipx, installed with apt/apk if missing, else a plain venv), `uv`, `pipx` or `pip` (a venv). | string | auto |

## What it does

- Installs Python 3 and pipx with `apt-get` or `apk` when they are missing (unless uv is already there). Python 3.9 or
  newer is needed: Ubuntu 20.04 images are too old unless you use `installer: uv`.
- The tool lives in `/usr/local/lib/logicpacks/` (`uv/`, `pipx/` or `venv/`); `lpc` and `logicpacks` go in
  `/usr/local/bin`. That folder comes before `/usr/sbin` and `/usr/bin` on every PATH, so the CUPS printer tool that
  is also called `lpc` never runs instead (see `docs/lpc/name-clash.md`).
- With `withNative`, the binaries go to `/usr/local/lib/logicpacks/native/bin/<version>/` and are recorded in
  `~/.logicpacks/bin/current.json` of root, the remote user and the container user (owned by each user, kept if it
  already exists). `lpc doctor` re-hashes them; `lpc update` later installs newer ones into the user's own folder.
  Without it, lpc downloads its binaries on first use, as everywhere else.
- Sets `LP_NO_AUTO_DEPS=1` in the container: the package manager already installed `cryptography`, so lpc never tries
  to pip-install anything at run time.
- Nothing is signed in and no keys are baked in. Run `lpc login` (or set your own provider keys) inside the container.
  Without network or while the LogicPacks API is not answering, `lpc doctor` says so plainly and own keys and local
  models keep working.

## Checks after the build

```sh
lpc --version          # exit 0: lpc <version> (binaries <version>)
lpc doctor --json      # exit 0: {"ok": true, "checks": [...]}; read each check's ok
```

Exit codes of the install script: 0 installed, 1 install failed (the message says why), 2 bad option value.

## Tests and air-gapped builds

`install.sh` also reads (not feature options):

| Variable | What |
|---|---|
| `LPC_FEATURE_WHEELS=/dir` | also look for wheels in `/dir` (pip `--find-links`), e.g. a wheel built from this tree |
| `LPC_FEATURE_OFFLINE=1` | use only `/dir`, no package index |
| `LPC_FEATURE_PREFIX=/path` | install somewhere else than `/usr/local` (then root is not needed) |
| `LPC_FEATURE_NO_PKG=1` | never run apt-get/apk (use what is on PATH) |
| `LPC_MANIFEST_URL=...` | binaries manifest for withNative (lpc's own variable) |

`tests/test_distro_devcontainer.py` checks the JSON and the script, installs into a temp prefix on Linux, and, with
`LPC_DEVC_DOCKER=1`, builds Debian, Ubuntu 24.04/22.04 and Alpine images with the feature (auto, uv, pip and
withNative variants) and runs `test/lpc/test.sh` in each with no network. `install/distros/devcontainer/run-box.sh`
runs that on a docker build host over ssh (`LPC_BUILD_HOST=user@host`) under the load gate. `devcontainer features test` can use the same `test/lpc/` folder.
