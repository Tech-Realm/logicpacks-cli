# logicpacks .deb and apt repo

Builds a Debian/Ubuntu package of LogicPacks (`lpc` and `logicpacks`) from the PyPI wheel. Pure Python: runs on macOS or
Linux, no dpkg needed. Nothing here publishes or signs anything; the release lead does that.

## Build

```sh
uv build --wheel -o dist .                     # or: python3 -m build --wheel / pip wheel --no-deps -w dist .
python3 install/distros/deb/build_deb.py dist/logicpacks-<ver>-py3-none-any.whl -o dist/
python3 install/distros/deb/make_apt_repo.py dist/logicpacks_<ver>_all.deb -o build/apt
```

Package contents:

| Path | What |
| --- | --- |
| `/usr/lib/logicpacks/` | the wheel (`lp/`, `logicpacks/`, `.dist-info`) plus any `--vendor-wheel` pure-python deps |
| `/usr/bin/lpc`, `/usr/bin/logicpacks` | python3 wrappers (entry points from the wheel; `lpc` falls back to `lp.cli:main` until the wheel has the `lpc` script) |
| `/usr/share/bash-completion/completions/`, `/usr/share/zsh/vendor-completions/`, `/usr/share/fish/vendor_completions.d/` | from `install/distros/completions/` if present (`lpc.bash`, `_lpc` or `lpc.zsh`, `lpc.fish`) |
| `/usr/share/man/man1/` | from `install/distros/man/*.1` if present (gzipped) |

`Depends: python3 (>= 3.9), python3-cryptography (>= 41)`. The floor is the higher of `lp/deps.py` `MIN` (41) and the
wheel's own `cryptography>=` pin. `cryptography` is never vendored (it has native code). The wrappers set
`LP_NO_AUTO_DEPS=1`, so lp never pip-installs its own copy into `~/.logicpacks`. Any other `Requires-Dist` of the wheel
must be passed with `--vendor-wheel`, or the build stops with exit code 2. `postinst` byte-compiles `/usr/lib/logicpacks`
so the first start is fast, and `prerm` removes those `__pycache__` folders.

Supported releases (their `python3-cryptography` is 41 or newer): Ubuntu 24.04 and later, Debian 13 (trixie) and later.
On Debian 12 (38.0.4) and Ubuntu 22.04 (3.4.8), apt refuses the package with an unmet dependency. Use `pipx install
logicpacks` or the lp.sh installer there.

Output is reproducible (`SOURCE_DATE_EPOCH` or the wheel's build time; root:root; sorted). Both scripts take `--json`. With
`--json` every result is one JSON object, errors included (`{"ok": false, "error": ..., "exit_code": 2}`). Exit codes: 0 ok,
2 bad input (corrupt wheel or .deb, folder you cannot write to, missing dependency), 1 internal error.

Versions: PEP 440 maps to Debian versions that dpkg sorts the same way. Examples: `1.0.48.dev3` -> `1.0.48~~dev3`,
`1.0.48a1` -> `1.0.48~a1`, `1.0.48rc1` -> `1.0.48~rc1`, `1.0.48+abc` -> `1.0.48+local.abc`, `1.0.48.post1` -> `1.0.48+post1`,
`2!1.0` -> `2:1.0`.

## The `lpc` name clash on Ubuntu desktops

`cups-bsd`, which the Ubuntu desktop metapackages pull in, and `lprng` both ship `/usr/sbin/lpc` (line-printer
control), and Ubuntu's `/etc/environment` puts `/usr/sbin` before `/usr/bin`. So the package also puts lpc in
`/usr/lib/logicpacks/bin` and ships `/etc/profile.d/logicpacks.sh` (a conffile) plus fish's
`vendor_conf.d/logicpacks.fish`, which put that folder first on PATH for non-root login shells. Root shells are left
alone (`sudo lpc` keeps running the printer tool; lpc never needs root). `postinst` runs the one clash check
(`../clash-check.sh`, inlined by `../meta.py`) and says plainly when another `lpc` comes first. `/usr/bin/lpc` stays,
because Debian's CUPS tool is in `/usr/sbin`, so nothing else owns that path (`meta.json` `linux.usr_bin_lpc`).

## Repo layout

```
pool/main/l/logicpacks/logicpacks_<ver>_all.deb
dists/stable/Release
dists/stable/main/binary-{all,amd64,arm64}/{Packages,Packages.gz,Release}
```

## Signing (release lead, on the machine that holds the key; the key is never in this repo)

```sh
cd build/apt/dists/stable
gpg --local-user <KEYID> --clearsign -o InRelease Release
gpg --local-user <KEYID> -abs -o Release.gpg Release
gpg --export <KEYID> > ../../logicpacks-archive-keyring.gpg     # public key only
```

## One-line install (for later, once the repo is served and signed; host TBD by the lead, e.g. apt.logicpacks.io)

```sh
curl -fsSL https://apt.logicpacks.io/logicpacks-archive-keyring.gpg | sudo tee /usr/share/keyrings/logicpacks.gpg >/dev/null && echo "deb [signed-by=/usr/share/keyrings/logicpacks.gpg] https://apt.logicpacks.io stable main" | sudo tee /etc/apt/sources.list.d/logicpacks.list && sudo apt-get update && sudo apt-get install -y logicpacks
```

Or just the file: `sudo apt-get install ./logicpacks_<ver>_all.deb`.

## Test

`python3 -m unittest tests.test_distro_deb` builds a fresh wheel of this checkout, builds the .deb, parses it with the
stdlib (ar members, control fields, md5sums, file list, wrappers executable), runs the unpacked `lpc --version`, and checks
the apt indexes. `LP_DISTRO_WHEEL=<path>` uses a given wheel instead of building one.

### End to end in clean containers (`apt_e2e.py`)

```sh
python3 install/distros/deb/apt_e2e.py --wheel dist/logicpacks-<ver>-py3-none-any.whl      # needs docker + gpg
LP_DEB_E2E=1 LP_DISTRO_WHEEL=dist/logicpacks-<ver>-py3-none-any.whl python3 -m unittest tests.test_deb_apt_e2e
```

It builds two debs (the wheel's version and a `.post1` copy), puts both in one local repo, and signs `Release` with a
throwaway gpg key made for the run. That key is deleted afterwards and never leaves the run. Then it runs
`apt_e2e_in.sh` in a fresh `docker run --rm` container per image, with the repo mounted read-only and used with
`signed-by`:

| Image | Expect | Checks |
| --- | --- | --- |
| `debian:trixie-slim`, `ubuntu:24.04` | `ok` | `apt-get install logicpacks=<v1>`, `dpkg --verify`, postinst byte-compile; as a plain user with the API off: `lpc --version [--json]`, `logicpacks --version`, `lpc agent-help --json`, exit code 2 on a bad flag, `lpc spaces new/ls`, `lpc note new/search`; cryptography comes from `/usr/lib/python3/dist-packages` with nothing pip-installed into `~/.logicpacks/lib`; upgrade to `<v1>+post1` (the note is still there); remove leaves no `/usr/lib/logicpacks`; purge keeps the user's `~/.logicpacks` |
| `debian:bookworm-slim`, `ubuntu:22.04` | `refuse` | apt refuses on `python3-cryptography (>= 41)` and installs nothing |
| `debian:trixie-slim` | `badsig` | the repo copy whose `InRelease` was changed after signing is rejected and nothing is installed |

`--image IMAGE=ok|refuse|badsig` (can be given more than once) picks other images. `--build-only` makes only the repo,
`--no-sign` uses `[trusted=yes]`, and `--json` prints one result object. Exit codes: 0 every image as expected, 1 an
image failed, 2 bad input. Without docker, the unittest runs every part except the containers. The script refuses to
run outside a container.
