# Decision: how lpc reaches winget (and Scoop for 1.1.0)

Status: proposed for the lead (1 Jan 2027). The prototype is built and tested. Nothing has been published.

## The problem
winget installs files, not Python packages. The winget manifest needs an https zip or exe with a fixed sha256, and
a `lpc.exe` inside it that runs with nothing else installed. Today `lpc` is a Python console script in the
`logicpacks` wheel. It downloads the native `lpws`/`m70` binaries itself (`lp/lpc/binaries.py`), so it needs Python
to run. `--exe` cannot point at `lpws.exe`: the hub binary would run without the Python router.

## Options

| | Option | Works offline after install | Build on our machines | Antivirus risk | Size | Effort |
|---|---|---|---|---|---|---|
| A | **Embedded CPython zip** (prototype): the python.org embeddable CPython 3.12 + logicpacks unpacked into `lib\` + pip's own `t64.exe` console launcher as `lpc.exe` | yes | yes: pure file assembly, cross-builds on Mac/Linux, reproducible | low: the same signed python.exe and launcher pip puts on every Windows machine | 16 MB zip | done |
| B | PyInstaller / Nuitka one-file `lpc.exe` | yes | Windows only (no cross-compile), so it needs a Windows builder. Public CI is for tests only | high: one-file bootloaders are a common false positive | 15 to 30 MB | medium |
| C | Native `lpc` router in Rust (inside `lpws` or a small new binary) | yes | yes (build host mingw / cargo-xwin, like lpws) | low | ~4 MB | large: the router, account, spaces, gen and the other commands are Python today |
| D | Installer exe that installs uv + the wheel (like install.ps1) | no: needs the network at install time | yes | medium (installer) | small | medium. winget prefers real packages over bootstrappers |

## Decision (proposed)
- **1.1.x: option A.** It ships the same code as PyPI, builds anywhere, is reproducible (same inputs give the same
  sha256) and adds no new runtime. `winget upgrade` moves lpc forward. The native binaries still update
  with `lpc update` as they do on every platform.
- **Later: option C**, only if lpc gets a native router for speed. The winget manifest stays the same: only the
  zip contents change.
- B and D are rejected: B needs a Windows builder and brings false positives, and D is what `install.ps1` already does.

## How the prototype works (`standalone/build_zip.py`)
```
lpc-1.1.0-windows-x64.zip
  lpc.exe          distlib t64.exe (pinned distlib 0.4.5 wheel) + "#!<launcher_dir>\python\python.exe" + zip(__main__.py)
  python\          python-3.12.10-embed-amd64.zip (pinned sha256); python312._pth = python312.zip, ., ..\lib
  lib\             logicpacks wheel + cryptography/cffi/pycparser win_amd64 wheels (pip download, marker-aware)
  build-info.json  sha256 of every input
```
- The launcher resolves `<launcher_dir>` to its own folder, so the zip works from any folder, including paths with
  spaces. Tested under Wine from `...\Program Files\lpc\`.
- `__main__.py` sets `LPC_INSTALL_KIND=winget-standalone`, so lpc can later say "update with winget upgrade".
- The embeddable Python's `._pth` isolates it: PYTHONPATH, user site-packages and other Pythons are ignored.
- The winget installer manifest sets `ArchiveBinariesDependOnPath: true`. winget then puts the install folder on
  PATH instead of a symlink in `WinGet\Links`. Through a symlink, `<launcher_dir>` would be the Links folder, which has
  no `python\`. That field needs manifest schema 1.9 or newer, so the templates moved from 1.6.0 to 1.10.0.

## Verified (1 Jan 2027, Mac + Wine 11)
- The real 1.1.0 wheel from this branch builds a 16 MB zip with 492 files, reproducibly.
- Under Wine from a folder with a space: `lpc.exe --version` prints `lpc 1.1.0 (binaries 0.1.0)`, exit 0.
  `lpc.exe no-such-cmd --json` exits 2 with a JSON error, `lpc.exe agent-help --json` and `lpc.exe doctor --json`
  answer, and the embedded python.exe imports cryptography 51 and does an AES-GCM round trip.
- `lpc.exe` runs as a zipapp on the host Python too (PYTHONPATH=lib), which is a fast check in CI on any OS.
- The filled winget manifests pass `fill_manifests.py --check`, and their keys exist in the official 1.10.0 JSON schema.

## Not verified yet (needs real Windows: public CI windows-latest, tests only)
- The `standalone/ci-standalone.yml` draft: build the zip on windows-latest, run lpc.exe from a folder with a space,
  run a `winget validate` when winget is present, and record what happens through a symlink (expected to fail, which
  is why the PATH mode is set).
- `winget install --manifest <folder>` end to end (needs winget on the runner or a Windows VM). `lpc .` with the
  native lpws.exe on real Windows (M8's area).
- Code signing: python.exe and python312.dll are signed by the PSF. The launcher is not signed (the same as every
  pip console script). Signing `lpc.exe` is a later decision.

## Release steps (the lead, after PyPI 1.1.0)
1. Scoop: `python install/distros/windows/winget/fill_manifests.py --scoop 1.1.0` (or `--scoop latest`). This
   resolves url + sha256 from the manifest's own `autoupdate` block, the same way Scoop does. It downloads the wheel,
   checks the sha256 and refuses it if it has no `lpc`. Commit the bumped `scoop/lpc.json`.
   `--dry-run` checks without writing. Until 1.1.0 is on PyPI it says plainly: `logicpacks 1.1.0 is not on PyPI`.
   After that, Scoop's own `checkver`/`autoupdate` (in a bucket with the excavator) moves it forward by itself.
2. winget: `python install/distros/windows/standalone/build_zip.py --version 1.1.0 --winget-url
   https://github.com/Tech-Realm/logicpacks-cli/releases/download/v1.1.0/lpc-1.1.0-windows-x64.zip`
   builds the zip from the PyPI wheel and fills `winget/out/manifests/t/TechRealm/LogicPacks/1.1.0/`.
   Upload the zip to the GitHub release (exact bytes: the sha256 is in the manifest), run the Windows CI job, then
   `winget validate` and open a PR to microsoft/winget-pkgs.
3. Build the zip on our own machines (Mac or our build host). The build is pure file assembly, so it needs no Windows builder.

## Tests
- `python3 -m unittest tests.test_distro_windows tests.test_distro_windows_standalone` (stdlib; fast)
- `LPC_STANDALONE_E2E=1 LPC_WINBUILD_CACHE=<dir> python3 -m unittest tests.test_distro_windows_standalone`: builds the
  real wheel with uv and the real zip, runs it, bumps Scoop to 1.1.0 from a local index serving the real wheel, and
  runs lpc.exe under Wine when `wine` is on PATH.
