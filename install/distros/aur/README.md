# AUR packages

- `logicpacks/`: builds from the PyPI sdist (python-build + python-installer).
- `logicpacks-bin/`: installs the prebuilt PyPI wheel (no build step). The two conflict; both provide `lpc`.

Both depend on `python` and `python-cryptography` and install the `lpc` man page and bash/zsh/fish completions.

`lpc` goes to `/usr/lib/logicpacks/bin`, not `/usr/bin`: Arch's `cups` owns `/usr/bin/lpc` (the printer tool), so a
`/usr/bin/lpc` would make pacman refuse the install on any machine with CUPS. `logicpacks.sh` (to `/etc/profile.d/`) and
`logicpacks.fish` (to fish's `vendor_conf.d/`) put that folder first on PATH for non-root login shells, and
`logicpacks.install` runs the one lpc name-clash check after install/upgrade and says which `lpc` a shell would run.
Those three files, `pkgdesc`, `url`, `license`, the maintainer line and `_lpcdir` are written by
`python3 install/distros/meta.py write` from `../meta.json` (it also runs `update_aur.py --srcinfo`).
Files shipped inside the package (`lp/**/man/*.1`, `lp/**/completions/*`) win. Otherwise `lpc.1`, `lpc.bash`, `_lpc`,
`lpc.fish` next to each PKGBUILD are installed. `update_aur.py` copies them from the repo's generated files
(`docs/lpc/man/lpc.1`, `install/distros/completions/`) whenever those exist, so the small hand-written fallbacks here
retire once that work is merged. A release without an `lpc` command (1.0.46 ships only `logicpacks`) gets none of
these, so nobody gets completion or `man lpc` for a command that is not there.

## At a release

```bash
python3 install/distros/aur/update_aur.py dist/logicpacks-<ver>.tar.gz dist/logicpacks-<ver>-py3-none-any.whl
python3 tests/test_distro_aur.py
```

The script reads the version from the file names, checks it against the metadata inside, fills `pkgver`, resets
`pkgrel` to 1 on a new version, fills `sha256sums` and rewrites `.SRCINFO`. No network. `--check` exits 1 when a file
would change, `--srcinfo` refreshes only the local sums and `.SRCINFO` (after editing a fallback file), and `--json`
prints one JSON object. Exit codes: 0 ok, 1 changes pending (`--check`), 2 bad input (also a truncated or corrupt
file). A release older than the current `pkgver` is refused unless `--allow-downgrade` is given. When only a local
file changed (new generated completions, an edited fallback) under the same `pkgver`, `pkgrel` goes up by one so AUR
users get it. After merging new generated man page / completions, run `update_aur.py --srcinfo` once and commit the
result: `tests/test_distro_aur.py` checks that the package folders are in step with the repo.

Pushing to the AUR (`ssh://aur@aur.archlinux.org/<pkg>.git`, each folder its own repo) is a release step for the lead.
