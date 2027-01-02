# lpc on conda-forge

`recipe/meta.yaml` is a conda-forge recipe for the PyPI package `logicpacks` (the `lpc` and `logicpacks` commands):
`noarch: python`, built from the PyPI sdist with pip, run deps `python >={{ python_min }}` and `cryptography >=41`
(same floors as `pyproject.toml` and `install/distros/meta.json`). The recipe test runs `pip check`, the imports,
`lpc --version`, `logicpacks --version` and `lpc agent-help --json` (checked to be valid JSON with `ok: true`).

It is **not submitted** to conda-forge yet; nothing in this folder talks to conda-forge.

## Keep it in step

```sh
python3 install/distros/conda/conda_recipe.py check            # exit 1 when meta.yaml drifted (tests/test_distro_conda.py)
python3 install/distros/conda/conda_recipe.py bump             # version from lp/__init__.py, sha256 of PyPI's sdist
python3 install/distros/conda/conda_recipe.py bump --sdist dist/logicpacks-X.Y.Z.tar.gz   # before the sdist is on PyPI
```

Run `bump` only after the release's sdist is on PyPI (or with the exact file that will be uploaded): the sha256 must
match the PyPI file. Exit codes: 0 ok, 1 drift / build failed, 2 bad input, 3 PyPI or download unreachable, 4 build tool
unavailable. Every command takes `--json`.

## Build and test locally

```sh
python3 install/distros/conda/conda_recipe.py build                 # conda-build on PATH
python3 install/distros/conda/conda_recipe.py build --fetch-tool    # no conda: micromamba + conda-build in a temp dir
```

`build` makes an sdist of this tree (`python -m build --sdist`), points a copy of the recipe at it (`file://` URL + its
sha256; everything else is the published recipe) and runs `conda-build -c conda-forge`, which also runs the recipe
tests. The same build as a test: `python3 -m unittest tests.conda_e2e` (fetches the tool, Linux/macOS).

## Submitting later (staged-recipes path)

1. Release first: `logicpacks` X.Y.Z with the `lpc` entry point is on PyPI, then `conda_recipe.py bump` and `check`.
2. Fork `conda-forge/staged-recipes`, copy `recipe/meta.yaml` to `recipes/logicpacks/meta.yaml` (only that file).
3. Open the PR; the staged-recipes CI lints and builds it; reviewers from conda-forge merge it.
4. conda-forge then creates `conda-forge/logicpacks-feedstock` with the recipe maintainers as owners. After that,
   updates go to the feedstock (its bot opens version-bump PRs from PyPI on its own); keep this copy in step by hand.

`python_min`: on conda-forge the global pinning sets it; the recipe's `default("3.9")` is only for local builds and
matches `requires-python`. If that floor rises above conda-forge's global one, set it in the feedstock's
`recipe/conda_build_config.yaml` as well.

## The lpc name clash

An activated conda env puts its `bin` first on PATH, so `lpc` is this package there, not the CUPS printer tool
(`/usr/sbin/lpc`, `/usr/bin/lpc`). `lpc doctor` and `install/distros/clash-check.sh` say which one runs.
