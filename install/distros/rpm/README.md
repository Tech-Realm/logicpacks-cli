# logicpacks .rpm (Fedora 43 and Rocky 10 install-tested; openSUSE untested)

A noarch package that installs `lpc` and `logicpacks` system-wide from the `logicpacks` wheel.
Not submitted anywhere yet: the release lead decides when it goes to COPR.

## Files

| File | What |
| --- | --- |
| `logicpacks.spec` | spec template; `@VERSION@`, `@PYVERSION@`, `@RELEASE@` are filled by `build_rpm.sh render` |
| `lp_rpm_install.py` | `%install` helper: unpacks the wheel, writes the wrappers from its entry points, the PATH snippets, places completions and man pages, writes the `%files` list |
| `build_rpm.sh` | `render`, `version`, `rpm` (rpmbuild here), `box` (build + verify in a fedora container on our build host) |

## Layout (shared with the .deb)

| Path | Content |
| --- | --- |
| `/usr/lib/logicpacks/` | the wheel's contents: `lp/`, `logicpacks/`, `logicpacks-<v>.dist-info/` (private: not on the system `sys.path`) |
| `/usr/lib/logicpacks/logicpacks-distro.json` | marker `{"manager": "rpm", "upgrade": "sudo dnf upgrade logicpacks"}`: `logicpacks self-update` and the daily update notice tell users that command instead of pip or `lp self-update` |
| `/usr/lib/logicpacks/bin/lpc`, `/usr/bin/logicpacks` | `#!/usr/bin/python3 -s` wrappers that put `/usr/lib/logicpacks` first on `sys.path`, prepend it to `PYTHONPATH` (so children started as `python3 -m lp`, such as gpu workers and the systemd reaper unit, find the package), set `PYTHONDONTWRITEBYTECODE=1` (no unowned `.pyc` files under the package), and call the wheel's console-script entry point |
| `/etc/profile.d/logicpacks.sh` (`%config(noreplace)`), `/usr/share/fish/vendor_conf.d/logicpacks.fish` | put `/usr/lib/logicpacks/bin` first on PATH for non-root shells |
| `/usr/share/bash-completion/completions/lpc` | bash completion, when present |
| `/usr/share/zsh/site-functions/_lpc` | zsh completion, when present |
| `/usr/share/fish/vendor_completions.d/lpc.fish` | fish completion, when present |
| `/usr/share/man/man1/lpc.1` | man page, when present (rpm stores it gzipped) |

Completions and man pages for `logicpacks` go to the same folders. The extras folder may use the names
`lpc.bash`, `_lpc` or `lpc.zsh`, `lpc.fish`, `lpc.1`, `lpc-<sub>.1`. The native binaries (lpws, m70) are not packaged:
`lpc` fetches them on first use, sha256-checked, into `~/.logicpacks/bin`, as it does for pip installs.

No `/usr/bin/lpc`: Fedora's `cups-client` ships `/usr/bin/lpc` (the CUPS printer tool, through alternatives), so owning
that path would fight it. `%post` runs the one lpc name-clash check (`../clash-check.sh`, inlined by `../meta.py`) and
says plainly which `lpc` a shell would run. `build_rpm.sh box` verifies it next to `cups-client`: a login shell's
`command -v lpc` must be `/usr/lib/logicpacks/bin/lpc`. Name, Summary, License, URL, Requires floors, `%description` and
`%post` come from `../meta.json` (`python3 install/distros/meta.py write`).

The .deb uses the same helper with `--manager deb --upgrade "sudo apt upgrade logicpacks"`.

Requires: `python3 >= 3.9`, `python3-cryptography >= 41` (the only runtime dependency in `pyproject.toml`, same floor).

## Build

```bash
# print the filled spec (any OS)
install/distros/rpm/build_rpm.sh render 1.0.47

# on a Fedora host or container with rpm-build
install/distros/rpm/build_rpm.sh rpm --wheel dist/logicpacks-1.0.47-py3-none-any.whl --out dist-rpm [--extras DIR]

# build + verify on our build host (docker only there; never on the Mac): wheel from a git ref, rpmbuild in fedora,
# then in a fresh container: rpm -i (refused without python3-cryptography first), lpc --version, logicpacks --version, rpm -V, rpm -e
install/distros/rpm/build_rpm.sh box --ref lpc/main --out dist-rpm [--fedora 43] [--also rockylinux/rockylinux:10]
```

Pre-releases map to rpm order: `1.0.48rc1` becomes `1.0.48~rc1`, `.dev3` becomes `~dev3`, `.post1` becomes `^post1`.

## COPR (when the lead says go; not done yet)

1. Create the project once: `copr-cli create logicpacks --chroot fedora-43-x86_64 --chroot fedora-42-x86_64`
   (noarch: one chroot builds it, the rest reuse it).
2. Make an SRPM from the release wheel: run `build_rpm.sh render <version> > logicpacks.spec`, put the wheel,
   `lp_rpm_install.py` and `logicpacks-extras.tar.gz` next to it, then `rpmbuild -bs --define "_sourcedir $PWD" --define "_srcrpmdir $PWD" logicpacks.spec`.
3. `copr-cli build logicpacks logicpacks-<version>-1.src.rpm`.
4. Users: `sudo dnf copr enable <owner>/logicpacks && sudo dnf install logicpacks`.

`--also IMAGE` (repeatable) runs the same install test in more images. Each verify also installs `cups-client`
first and then the rpm: `%post` must print the clash note, a user's login shell must still find our `lpc`, root keeps the
printer `lpc`, and `rpm -e` leaves it in place. If `dnf` hits a mirrorlist with no URLs (seen on Rocky 10.3), the verify
retries once on the repos' `baseurl`.

Install-tested 1 Jan 2027 (the 1.1.0 rpm built in fedora:43): Fedora 43 (python 3.14, cryptography 46) and Rocky Linux 10.3
(python 3.12, cryptography 49; its cups-client ships `/usr/sbin/lpc`), both green. The rpm was built on Fedora 43 only (the build carries Fedora macros and a `.fc43` dist tag). EL 9 is left out: its
`python3-cryptography` is older than the 41 floor. EL 10 installs the Fedora-built noarch rpm (tested on Rocky 10.3; a COPR epel-10 chroot is not set up). openSUSE is untested (Leap's
`python3` is 3.6; Tumbleweed would need its own chroot and macro check).
