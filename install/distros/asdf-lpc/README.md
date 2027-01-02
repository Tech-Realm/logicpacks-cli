# asdf-lpc: lpc for asdf and mise

An [asdf](https://asdf-vm.com) plugin for `lpc`, the LogicPacks CLI. [mise](https://mise.jdx.dev) runs asdf plugins too,
so the same folder works for both. Each lpc version gets its own Python venv with the `logicpacks` package from PyPI;
the shims put `lpc` and `logicpacks` on your PATH and pick the version from `.tool-versions` / `mise.toml`.

## Install

The plugin repo `Tech-Realm/asdf-lpc` is published from this folder at release time. Until it exists, use the
"from a checkout" lines below.

asdf:

```bash
asdf plugin add lpc https://github.com/Tech-Realm/asdf-lpc.git
asdf install lpc latest
asdf set lpc latest          # asdf >= 0.16 (older: asdf global lpc latest)
lpc --version
```

mise:

```bash
mise plugins install lpc https://github.com/Tech-Realm/asdf-lpc.git
mise use -g lpc@latest
lpc --version
```

From a checkout of this folder (no plugin repo needed):

```bash
mise plugins link lpc /path/to/install/distros/asdf-lpc
# asdf: copy or link the folder to ${ASDF_DATA_DIR:-~/.asdf}/plugins/lpc
```

Pin a version per project with `lpc 1.1.0` in `.tool-versions` (asdf and mise) or `lpc = "1.1.0"` in `mise.toml`.
`asdf install lpc ref:<git ref>` installs from the public source repo instead of PyPI; the ref must contain `lp/lpc`
(1.1.0 on), else the install stops with "has no lpc command" and leaves nothing behind.
`asdf latest lpc 1.1` / `asdf install lpc latest:1.1` pick the newest stable 1.1.x (mise: `lpc@1.1`).

## Needs

- Python 3.9 or newer (`python3` on PATH, or `ASDF_LPC_PYTHON=/path/to/python`). An asdf/mise-managed Python works.
- `uv` is used when it is on PATH (faster); otherwise `python -m venv` + pip.
- macOS or Linux. On Windows use `pip install logicpacks`, Scoop or winget (asdf plugins do not run there).

## How it works

| Script | What |
| --- | --- |
| `bin/list-all` | versions from PyPI's JSON API (`https://pypi.org/pypi/logicpacks/json`) that have lpc (1.1.0 on), yanked ones skipped, oldest first |
| `bin/latest-stable` | the newest of those without an rc/beta/dev tag |
| `bin/download` | the pure-Python wheel (or sdist) of that version into asdf's download folder, refused unless its sha256 matches the index |
| `bin/install` | a venv in the install folder, the wheel into it, then `bin/lpc` and `bin/logicpacks`: two-line wrappers that run the venv's commands under `python -I`, so another project's `PYTHONPATH`, `PYTHONHOME` or user site-packages cannot shadow lpc; checks the installed version; a failed install leaves nothing behind |
| `bin/list-bin-paths` | `bin` |

There is no `bin/exec-env` on purpose: mise applies exec-env variables to the whole shell environment, so the
isolation lives in the wrappers and touches nothing else you run.

The logic is one standard-library Python file, `lib/lpc_asdf.py`, so the plugin has no other dependencies.

## Settings

| Variable | Default | Use |
| --- | --- | --- |
| `ASDF_LPC_PYTHON` | `python3` | Python for the venv (>= 3.9) |
| `ASDF_LPC_USE_UV` | auto | `1` needs uv, `0` never uses it |
| `ASDF_LPC_PIP_ARGS` | none | extra `pip install` args, e.g. `--index-url https://mirror/simple` or `--no-index --find-links /wheels`; logins in URLs are shown as `***` in error messages |
| `ASDF_LPC_PYPI_URL` | `https://pypi.org/pypi` | a PyPI-compatible JSON API (mirrors) |
| `ASDF_LPC_WHEEL` | none | install this local `logicpacks-<version>-*.whl` instead of downloading it; its version must match |

`ASDF_LPC_WHEEL` alone still fetches lpc's dependencies (`cryptography` and the rest) from the index. For a fully
offline install, put those wheels in a folder too (`pip download logicpacks==<version> -d /wheels` on a machine with
network) and add `ASDF_LPC_PIP_ARGS="--no-index --find-links /wheels"`.

Exit codes: 0 ok, 1 error, 2 bad input (unknown version, sha256 mismatch, wrong wheel), 3 the index cannot be reached.

## Updating

`lpc update` updates lpc's binaries; lpc itself updates through the plugin: `asdf install lpc latest` (or
`mise upgrade lpc`), then point `.tool-versions` / `mise.toml` at the new version. The install leaves a
`logicpacks-distro.json` marker beside the package, so lp's "update available" notice and `logicpacks self-update`
give this advice instead of pipx / pip.

## Tests

`python3 -m unittest tests.test_distro_asdf` (from the repo root): a fake PyPI JSON server on 127.0.0.1 serves the release
list and wheels, installs run offline into a temp `ASDF_DATA_DIR`, and the real `lpc --version` runs through an
asdf-style shim. When `asdf` or `mise` is on PATH the test also installs through it. No network.
