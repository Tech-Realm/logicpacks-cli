# Alpine (.apk)

`APKBUILD` packages the `logicpacks` wheel (the `lpc` and `logicpacks` commands + the Python SDK) for Alpine as a
noarch package with abuild, plus `-doc` (man page) and the `-bash/-zsh/-fish-completion` subpackages (installed
automatically next to those shells through abuild's `install_if`).

| File | What |
| --- | --- |
| `APKBUILD` | template: `@APKVERSION@`, `@PYVERSION@`, `@PKGREL@` and `sha512sums` are filled by `build_apk.sh`; name, description, URL, licence, depends and the layout dirs come from `../meta.json` (`meta.py write`) |
| `logicpacks.post-install`, `logicpacks.post-upgrade` | written by `../meta.py` from `../clash-check.sh`: the lpc name-clash note (same text as deb/rpm/AUR) |
| `build_apk.sh` | `version`, `render`, `apk` (abuild here, throwaway key), `box` (build + verify in docker on our build host) |

The wheel-to-layout step is `../rpm/lp_rpm_install.py` (one helper for every distro package); `build_apk.sh` copies it
and `docs/lpc/man/lpc.1` + `../completions/{lpc.bash,_lpc,lpc.fish}` next to the APKBUILD before abuild runs.

## Layout

Same as the .deb and .rpm: the wheel unpacked in `/usr/lib/logicpacks` (bytecode compiled in the package, so
`apk del` leaves nothing), `/usr/bin/logicpacks`, lpc in `/usr/lib/logicpacks/bin` and `/usr/bin/lpc`,
`/etc/profile.d/logicpacks.sh` + fish `vendor_conf.d/logicpacks.fish`, and `logicpacks-distro.json` (manager `apk`,
so `logicpacks self-update` says `sudo apk upgrade logicpacks`). Depends: `python3>=3.9 py3-cryptography>=41`.

## The CUPS lpc clash on Alpine

- `cups-client` ships the printer tool as `/usr/sbin/lpc`, so `/usr/bin/lpc` is free and the package ships it.
- Alpine's `/etc/profile` sets `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin` for every user,
  so with cups-client installed `/usr/sbin/lpc` would come first. `/etc/profile.d/logicpacks.sh` puts
  `/usr/lib/logicpacks/bin` first for non-root login shells; root keeps the printer tool. `post-install` prints the
  note when another lpc comes first.
- abuild would add `provides cmd:lpc` for `/usr/bin/lpc`, and cups-client provides `cmd:lpc` too, so apk refused to
  install both ("conflicts: cups-client[cmd:lpc]", seen on Alpine 3.24). The APKBUILD sets `options="!tracedeps"` and
  writes `provides="cmd:logicpacks=..."` by hand; the runtime depends are listed in full.

## Build

```bash
bash install/distros/alpine/build_apk.sh render 1.1.1            # the filled APKBUILD (any OS)
bash install/distros/alpine/build_apk.sh version 1.1.1rc1        # 1.1.1_rc1 (aN/bN/rcN/.postN; .devN refused)
# inside Alpine with abuild + python3 (e.g. a container):
bash install/distros/alpine/build_apk.sh apk --wheel dist/logicpacks-1.1.1-py3-none-any.whl --out dist-apk
# from the Mac: build the wheel from a ref and the apk in docker on our build host, then verify it in a fresh container
LPC_BUILD_HOST=user@host bash install/distros/alpine/build_apk.sh box --ref HEAD --alpine latest --out dist-apk
```

`apk` makes a throwaway abuild key in a private temp HOME, signs the packages, checks the sums are the local wheel's
(never a PyPI download of the same version), runs `apk verify`, and leaves only the `.apk` files and the public key
(`dist-apk/keys/*.rsa.pub`) behind. Users of such a build install with that key in `/etc/apk/keys` (or
`--allow-untrusted`). A real repo signs with the release key instead; publishing is the release lead's step.

`box` verification (docker on our build host only, load gate 30, everything it made is removed): apk add without the key is
refused; apk add with the key; `lpc --version`, `logicpacks --version`, `lpc_clash.py --json` agrees; a normal user's
login shell runs `/usr/lib/logicpacks/bin/lpc`; completions + man installed; provides has `cmd:logicpacks` and no
`cmd:lpc`; `apk audit` clean after running lpc; `apk del` leaves no file behind (file-list diff of the whole system);
then cups-client first: apk add prints the clash note, the user still gets LogicPacks lpc, root keeps `/usr/sbin/lpc`,
`apk del` keeps the printer tool.

Tests: `python3 -m unittest tests.test_distro_apk` (static checks, post scripts, the APKBUILD's `check()` and
`package()` on a small wheel); `LP_APK_BOX=1 LPC_BUILD_HOST=user@host` adds the container run.
