# Push runbook: COPR, AUR, Snap Store, Chocolatey (+ Scoop, winget)

This is for the release lead, at a release. Every step here publishes something under the project's name, so each
one is the lead's call. None has been done yet. The package recipes live in the sibling folders: `../rpm/`, `../aur/`,
`../../../snap/snapcraft.yaml` + `../snap/`, `../chocolatey/`, `../windows/`. The self-hosted apt/dnf repo is in
[README.md](README.md).

## 0. Before any store (the same for all)

1. Release order: `lp/__init__.py` version, then PyPI (`logicpacks==<ver>`, with the `lpc` console script), then the
   stores. Most store packages download the PyPI wheel or sdist by URL and sha256, so PyPI has to come first.
2. `python3 install/distros/meta.py check` passes (no packaging file has drifted from `meta.json`), and the distro tests
   are green: `python3 -m unittest tests.test_distro_meta tests.test_distro_aur tests.test_distro_snap_choco tests.test_distro_windows tests.test_distro_rpm tests.test_distro_deb tests.test_repo_kit`.
3. Confirm the wheel really has `lpc`: `pip download logicpacks==<ver> --no-deps -d /tmp/w && unzip -p /tmp/w/*.whl '*/entry_points.txt'`.
4. Store credentials stay in the key store (`lp vault`) and are used only through placeholders. Never paste them into
   a shell history, a CI log or a commit.
5. Write down each push (store, version, time, and the URL of the result) in the release log.

| Store | Account / credential needed (held by the lead) | Who reviews | Undo |
| --- | --- | --- | --- |
| COPR | Fedora account (FAS) + COPR API token (`~/.config/copr`) | nobody (builds right away) | `copr-cli delete-build`, or delete the project |
| AUR | AUR account + its SSH key | nobody (live on push) | push a fix; `orphan`/deletion request for the package |
| Snap Store | Snapcraft account, the `lpc` name registered | classic confinement needs a manual review, once | `snapcraft close lpc <channel>`; revert to an old revision |
| Chocolatey | community feed API key | moderation for every version (automatic checks, then a person) | `choco push` of a fixed version; ask moderators to unlist |
| Scoop | none (own bucket repo) or a PR to `ScoopInstaller/Extras` | bucket maintainers (Extras) | revert the commit |
| winget | GitHub account for a PR to `microsoft/winget-pkgs` | automatic validation + moderators | a PR that removes the version |

## 1. COPR (Fedora, `dnf copr enable`)

COPR builds and signs the rpm with COPR's own key, which complements the self-hosted dnf repo. It is the easy way
in for Fedora users.

```sh
pip install copr-cli                      # config: ~/.config/copr from https://copr.fedorainfracloud.org/api/ (token)
copr-cli create logicpacks --chroot fedora-43-x86_64 --chroot fedora-42-x86_64 \
    --description "lpc, the LogicPacks CLI" --instructions "sudo dnf copr enable <owner>/logicpacks && sudo dnf install logicpacks"
#   (once; noarch, so any one chroot builds it and the others reuse the result)

# SRPM from the release wheel (recipe: ../rpm/README.md "COPR")
V=<ver>; W=$(mktemp -d)
install/distros/rpm/build_rpm.sh render "$V" > "$W/logicpacks.spec"
cp dist/logicpacks-$V-py3-none-any.whl install/distros/rpm/lp_rpm_install.py "$W/"
tar -czf "$W/logicpacks-extras.tar.gz" -C install/distros/completions . -C ../../../docs/lpc/man .
rpmbuild -bs --define "_sourcedir $W" --define "_srcrpmdir $W" "$W/logicpacks.spec"     # fedora container is fine
copr-cli build logicpacks "$W"/logicpacks-*.src.rpm
```

Check: the build page shows every chroot as `succeeded`. Then, in a clean `fedora:43` container,
`dnf -y copr enable <owner>/logicpacks && dnf -y install logicpacks && runuser -l <user> -c 'lpc --version'`.
A pre-release goes into a separate project (`logicpacks-beta`), never into `logicpacks`.

## 2. AUR (`logicpacks`, `logicpacks-bin`)

Each package is its own git repo on the AUR, and a push is live immediately. First time only: add the SSH public key
to the AUR account, then run `git clone ssh://aur@aur.archlinux.org/logicpacks-bin.git` (an empty clone makes the package).

```sh
python3 install/distros/aur/update_aur.py dist/logicpacks-$V.tar.gz dist/logicpacks-$V-py3-none-any.whl   # pkgver, sums, .SRCINFO
python3 -m unittest tests.test_distro_aur
# check it builds on Arch (container): makepkg -si in archlinux:latest as a non-root user, then lpc --version; namcap PKGBUILD
for p in logicpacks logicpacks-bin; do
  git clone ssh://aur@aur.archlinux.org/$p.git /tmp/aur-$p
  cp install/distros/aur/$p/* /tmp/aur-$p/            # PKGBUILD, .SRCINFO, logicpacks.install, profile snippets, man/completions
  git -C /tmp/aur-$p add -A && git -C /tmp/aur-$p commit -m "logicpacks $V"
  git -C /tmp/aur-$p push origin master               # the AUR only takes the master branch
done
```

`.SRCINFO` must match the `PKGBUILD` (update_aur.py writes it), or the AUR rejects the push. Bump `pkgrel` only when
the packaging changed and the version did not.

## 3. Snap Store (`lpc`, classic)

First time only: `snapcraft register lpc`, then request classic confinement on the forum (reasons in `../snap/README.md`:
it opens any folder, starts the user's browser and tools, and runs its native binary). Wait for approval before the
first upload.

```sh
snapcraft login                           # or SNAPCRAFT_STORE_CREDENTIALS from `snapcraft export-login` (kept in the key store)
snapcraft remote-build                    # amd64 + arm64 on Launchpad, from the repo root (the recipe is snap/snapcraft.yaml)
snapcraft upload --release=edge lpc_${V}_amd64.snap
snapcraft upload --release=edge lpc_${V}_arm64.snap
# test: sudo snap install lpc --classic --edge && lpc --version   (Ubuntu 24.04 VM)
snapcraft release lpc <revision> beta,candidate,stable            # promote after the edge check
```

The snap's `version` must equal `lp/__init__.py` (the test checks it). To roll back: `snapcraft release lpc <old revision> stable`.

## 4. Chocolatey (`lpc`)

The package installs the pinned PyPI version for the current user (`../chocolatey/README.md`). PyPI must already have
that version.

```powershell
cd install/distros/chocolatey
choco pack lpc.nuspec                      # lpc.<ver>.nupkg; the nuspec version = lp/__init__.py
choco install lpc -s . -y                  # test on a clean Windows VM or CI runner: lpc --version, then choco uninstall lpc
choco apikey --key <from the key store> --source https://push.chocolatey.org/
choco push lpc.$V.nupkg --source https://push.chocolatey.org/
```

Each version goes through moderation: automatic validation and verification first, then a person. Answers to the usual
moderator questions are in the Chocolatey README (the payload is downloaded from PyPI, pinned and checked by pip/uv
over HTTPS; the install is per user). A rejected version is fixed with a package-fix version, `<ver>.<yyyymmdd>`.

## 5. Scoop and winget (short)

- Scoop: `python install/distros/windows/winget/fill_manifests.py --scoop $V` pins the wheel and its sha256 and refuses a
  wheel without `lpc`. Then either commit `lpc.json` to our own bucket repo (`scoop bucket add logicpacks <repo url>`), or
  open a PR to `ScoopInstaller/Extras`. `checkver`/`autoupdate` follow PyPI from then on.
- winget: blocked until there is a standalone `lpc.exe` zip or installer (`../windows/README.md`, OPEN DECISION). After
  that: `fill_manifests.py --version $V --url <zip url> --file <zip>`, run `winget validate` on Windows, and open a PR to
  `microsoft/winget-pkgs` (wingetcreate can submit it).

## 6. The self-hosted apt/dnf repo (same release)

Build it with the release key (README.md, KEYS.md). Upload it in the order given there: pool first, signatures last.
Then check it from clean `debian:trixie-slim` and `fedora:43` containers, using the README's client lines against the real URL.
`repo_e2e.py` is the same check against a local server. Run it before the upload.

## After all pushes

- Check that `lpc doctor` and `lpc update` on each install path say the right upgrade command. The packages write
  `logicpacks-distro.json` with the manager's own upgrade line.
- Update the download page's install lines, but only for stores where the version is actually live and out of review.
- Record it in the release log.
