# Distro packages for lpc

One package (`logicpacks` on PyPI: the `lpc` and `logicpacks` commands), many ways in:

| Folder | What |
| --- | --- |
| `deb/` | `.deb` + apt repo layout (pure Python builder) |
| `rpm/` | noarch `.rpm` (spec, install helper, fedora container build on our build host) |
| `alpine/` | noarch `.apk` (APKBUILD, abuild in an alpine container with a throwaway key) |
| `aur/` | `logicpacks` (sdist) and `logicpacks-bin` (wheel) PKGBUILDs |
| `nix/` | flake (`nix run`) |
| `conda/` | conda-forge recipe (`recipe/meta.yaml`, noarch python; staged-recipes path, not submitted) |
| `asdf-lpc/` | asdf and mise plugin (`asdf install lpc latest`, `mise use lpc@latest`), one venv per version |
| `../../snap/snapcraft.yaml`, `snap/` | classic snap (recipe at the repo root, notes here) |
| `chocolatey/`, `windows/` | Chocolatey, Scoop, winget |
| `completions/` | shell completions + `docs/lpc/man/lpc.1`, generated from one table (`completions/gen.py`); Nushell `lpc.nu` and Elvish `lpc.elv` from the same table by `completions/gen_extra.py` |
| `integrations/` | "Open with LogicPacks" for Explorer, Finder and Linux file managers |
| `smoke/` | cross-distro install smoke (docker, build host only) |
| `matrix/` | build + install matrix on a Linux docker host: deb install/refuse, makepkg of both PKGBUILDs, `nix build`; `table.py` writes the release table (`docs/release/DISTRO-BUILDS-*.md`) |
| `repo/` | self-hosted signed apt + dnf repository kit (apt-ftparchive / createrepo_c), client setup, `KEYS.md`, store push runbook |
| `devcontainer/` | Dev Container Feature `lpc` (`src/lpc/`: feature JSON, install.sh with uv/pipx; not on ghcr yet) |
| `github-action/` | `setup-lpc` composite GitHub Action (uv install, optional native binaries, PATH, outputs) |
| `docker/` | lpc image for headless agents and CI (Dockerfile, build.sh; never pushed) |

## One metadata source: `meta.json`

Name, summary, description, maintainer, publisher, licence, URLs, tags, Python and cryptography floors, package ids,
the paths of the generated man page and completions, the Linux layout and the clash data all live in `meta.json`. The
version stays in `lp/__init__.py`. `meta.py` checks `meta.json` against `pyproject.toml` and `lp/deps.py` and writes
every packaging file from it:

```bash
python3 install/distros/meta.py check     # exit 1 when a file drifted (tests/test_distro_meta.py runs it)
python3 install/distros/meta.py write     # rewrite them (also refreshes the AUR sums + .SRCINFO)
python3 install/distros/meta.py show --json
```

Builders that run away from the repo (the rpm install helper inside rpmbuild, the deb builder) carry a generated
`distro-meta` block; the Nix package reads `meta.json` itself. Release-driven fields (AUR/Scoop pkgver, URL, sha256 of
files already on PyPI) stay with `aur/update_aur.py` and Scoop's checkver.

## The lpc name clash: `clash-check.sh`

The CUPS printer tool is also called `lpc`: `/usr/sbin/lpc` on Debian/Ubuntu (`cups-bsd`, `lprng`) and macOS,
`/usr/bin/lpc` on Arch (`cups`) and Fedora (`cups-client`). So:

- System packages put lpc in `/usr/lib/logicpacks/bin` and ship `/etc/profile.d/logicpacks.sh` + fish's
  `vendor_conf.d/logicpacks.fish`, which put that folder first on PATH for non-root shells. rpm and AUR do not ship
  `/usr/bin/lpc` (CUPS owns it there); the deb and the apk keep it (CUPS is in `/usr/sbin` on Debian and Alpine;
  the apk writes its `provides` by hand so apk does not see a `cmd:lpc` conflict with cups-client).
- `clash-check.sh` is the one check: walk PATH, find the `lpc` that runs, call it LogicPacks when the file mentions
  logicpacks (it never runs it). `meta.py` inlines its function into the deb `postinst`, the rpm `%post`, the apk
  `post-install`/`post-upgrade`, the AUR `logicpacks.install` and `install/install.sh`, which then say plainly when another `lpc` comes first and how to fix it.
  The smoke matrix runs it in every container (one image has `cups-bsd`).
- Windows has no other `lpc`. Nix and pip/uv/pipx installs put their bin folder first on PATH already; install.sh
  warns when that folder sits after another `lpc`.

Standalone: `sh install/distros/clash-check.sh [--path PATHLIST] [--json]` (exit 0 LogicPacks runs, 1 another lpc
runs, 2 no lpc). More for users: `docs/lpc/name-clash.md`.
