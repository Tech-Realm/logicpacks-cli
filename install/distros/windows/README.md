# lpc on Windows: Scoop and winget

- `scoop/lpc.json`: Scoop manifest. Scoop downloads the `logicpacks` wheel from PyPI (sha256-checked), the embedded
  installer installs it with `uv tool install` (if uv is on PATH) or `py -m pip install --user`, and writes `lpc.cmd` /
  `logicpacks.cmd` wrappers that Scoop shims. `LPC_SCOOP_METHOD=uv|pip` forces one. `checkver`/`autoupdate` follow PyPI.
  The wrappers name user folders as `%LOCALAPPDATA%` / `%APPDATA%` / `%USERPROFILE%` and are written in the console OEM
  code page, so a non-ASCII user name (C:\Users\Jürgen) still works. `install-method.txt` records the method, the bin
  folder and (pip) the exact Python, which the uninstaller uses; a failed removal is reported with the command to run.
  Install: `scoop install <path or URL of lpc.json>`.
- Scoop for 1.1.0: bumped (1 Jan 2027) with `python winget/fill_manifests.py --scoop latest`, which resolves url +
  sha256 from the manifest's own `checkver`/`autoupdate` blocks, the same way Scoop does, downloads the wheel, checks
  its sha256 and refuses a wheel without `lpc` (`--skip-lpc-check` forces). `--dry-run` checks without writing;
  `--scoop-manifest PATH` works on a copy; `--pypi-base http://127.0.0.1:<port>` points at a test index.
  `--scoop-status --json` reports the pinned wheel's commands and exits 2 if `lpc` is missing.
- winget 1.1.0, ready to submit: `winget/manifests/t/TechRealm/LogicPacks/1.1.0/` (real URL + sha256), the zip pinned
  by `winget/release-1.1.0.lock.json` (`standalone/reproduce_zip.py` rebuilds it byte-identical), checked offline by
  `winget/validate_offline.py` against the official 1.10.0 schemas in `winget/schemas/1.10.0/`. Submit steps:
  `docs/release/WINDOWS-SUBMIT.md`. Tests: `tests/test_winget_scoop.py`.
- `winget/templates/`: winget 1.10.0 manifests (version, installer, defaultLocale) for the standalone zip with a
  portable `lpc.exe`. `ArchiveBinariesDependOnPath: true` (schema 1.9+) puts the install folder on PATH, because
  lpc.exe finds `python\python.exe` next to itself.
- `standalone/build_zip.py`: builds that zip (embedded CPython 3.12 + logicpacks + pip's console launcher; pinned,
  reproducible, cross-builds on Mac/Linux). Decision and release steps: `DECISION-winget.md`.
  `python standalone/build_zip.py --version 1.1.0 --winget-url <https zip url>` builds it and fills the manifests
  into `winget/out/manifests/t/TechRealm/LogicPacks/<v>/`; then `winget validate --manifest <that folder>` on Windows
  before submitting to winget-pkgs. `standalone/ci-standalone.yml` is the draft windows-latest test job.
- `ci-scoop.yml`: draft GitHub Actions job that runs `scoop install` of the local manifest on windows-latest (tests only).
- `fill_manifests.py --json` always prints `ok`, `error` and `errors[]`; exit 0 ok, 1 runtime/network, 2 bad input.
- Follow-up: Scoop shims a `.cmd`, so Ctrl+C on a long `lpc .` can show cmd's "Terminate batch job (Y/N)?" prompt.
  Shimming the real `lpc.exe` (copied into the app dir by the installer, or an absolute `bin` target) would avoid it;
  needs testing on real Windows first.
- Tests: `python3 -m unittest tests.test_distro_windows tests.test_distro_windows_standalone -v`; real zip + Wine
  end-to-end with `LPC_STANDALONE_E2E=1` (see DECISION-winget.md). Stdlib only; the Scoop PowerShell end-to-end runs
  when `pwsh` is on PATH or `LPC_PWSH` points at it; on Windows it also runs the wrappers through cmd.exe.
