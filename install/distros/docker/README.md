# lpc in docker (headless agents and CI)

A small image with `lpc` (the `logicpacks` wheel built from this tree) and the pinned native binaries (`lpws`, `m70`),
for coding agents, CI jobs and servers. No browser, no update nags, runs as a non-root user. Nothing is pushed to a
registry: you build it yourself.

```bash
install/distros/docker/build.sh                       # -> logicpacks/lpc:<version>-local
docker run --rm logicpacks/lpc:1.1.0-local --version
docker run --rm logicpacks/lpc:1.1.0-local doctor --json
docker volume create lpc-data
docker run --rm -v lpc-data:/home/lpc/.logicpacks logicpacks/lpc:1.1.0-local spaces ls --json
docker run --rm -v lpc-data:/home/lpc/.logicpacks -v "$PWD:/work" logicpacks/lpc:1.1.0-local note new "from CI" --body "build ok" --json
```

## What is inside

| Stage | What |
| --- | --- |
| `wheel` | `pip wheel` of pyproject.toml, PYPI.md, MANIFEST.in, oss/, lp/, logicpacks/ (nothing else is copied) |
| `app` | a venv in `/opt/lpc` with that wheel; the binaries manifest of `<BIN_VERSION>` is read once (what `lpc update` does) and `lpws`, `m70` are downloaded, size- and sha256-checked, copied flat to `/opt/lpc/native` |
| `runtime` | python slim + git + ca-certificates, user `lpc` (uid/gid 10001), `/opt/lpc` from `app` |

Runtime settings: `LPC_BIN_BAKED=/opt/lpc/native`, `LP_NO_BROWSER=1`, `LPC_NO_BROWSER=1`, `LP_NO_UPDATE_CHECK=1`,
`HOME=/home/lpc`, workdir `/work`, `ENTRYPOINT ["lpc"]`.

Binaries: the baked parts (`lpws`, `m70` by default) run from `/opt/lpc/native` with no network. `LPC_BIN_BAKED` is a
soft fallback, not a pin like `LPC_BIN_DIR`: any part that is not baked in (`lpmail` for `lpc mail`, `cloudflared`,
or all of them with `--no-binaries`) is downloaded and sha256-checked into `~/.logicpacks/bin` on first use, so that
needs network in the container (mount the volume to keep it). `-e LPC_BIN_DIR=...` still pins a folder of your own.

Healthcheck (`/opt/lpc/healthcheck.py`): healthy means `lpc doctor --json` runs and every baked binary is present,
executable and reported ok. The LogicPacks API being down or keys being unset do not make the container unhealthy.

User data (spaces, notes, the local key store, sign-in) lives in `/home/lpc/.logicpacks`: mount a named volume there to
keep it between runs. A bind mount must be writable by uid 10001 (or run with `--user "$(id -u):$(id -g)"` and
`-e HOME=/work`).

## Build options

```bash
build.sh --tag my/lpc:ci                  # another name
build.sh --bin-version 0.1.2              # another binaries release (default: BIN_VERSION in lp/lpc/binaries.py)
build.sh --binaries "lpws m70 lpmail"     # which native parts to bake in
build.sh --no-binaries                    # none baked: lpc fetches each on first use (needs network at run time)
build.sh --python-digest sha256:<hex>     # another base digest (the Dockerfile pins python:3.12-slim-bookworm)
build.sh --platform linux/arm64           # cross-build with buildx/qemu (binaries exist for x64 and arm64)
build.sh --print-context                  # the files that go to docker
build.sh --dry-run                        # the docker command only
```

`build.sh` needs bash and a tar with `--null -T` (Linux, macOS; on Windows run it from WSL or Git Bash). The image
itself is linux only.

The build context is staged by `build.sh`: only the wheel inputs and this folder, and in a git checkout only tracked
or unignored files, so `.env`, keys and anything else `.gitignore` hides never reach docker. Building needs network
(the base image, and the binaries from GitHub Releases on Tech-Realm/logicpacks-cli).

Bump the base: update `PYTHON_DIGEST` (and `PYTHON_IMAGE` if the tag changes) at the top of the Dockerfile:

```bash
curl -s https://hub.docker.com/v2/repositories/library/python/tags/3.12-slim-bookworm | jq -r .digest
```

## Account, keys and credits

Keys are never baked into the image. Pass them at run time: `-e OPENAI_API_KEY`, or `-e LOGICPACKS_API_KEY` for
LogicPacks credits, or sign in once with `lpc login` into the mounted volume. `lpc doctor --json` reports each key as
set/not set, never its value. When the LogicPacks API does not answer, lpc says so and works with own keys and local
models only.

## Hub in a container

`lpc .` binds 127.0.0.1 inside the container, so it is not reachable from the host by design. The image is for the
headless commands (`doctor`, `spaces`, `note`, `gen`, `push`, `deploy`, `agent-help`, ...). Use a local install for
the hub.

## Test

`tests/test_distro_docker.py` lints the Dockerfile and build.sh everywhere; where docker answers (not on macOS unless
`LPC_DOCKER_E2E=1`) it builds the image, runs `lpc --version`, `lpc doctor --json` and `lpc spaces ls --json` in a
temp volume, then removes the image and the volume. `LPC_DOCKER_LOAD_MAX=30` waits for the 1-min load to drop first.
