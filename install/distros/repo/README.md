# Self-hosted apt + dnf repository for lpc

This folder turns the `.deb` and `.rpm` files from `../deb/` and `../rpm/` into signed package repositories. The output is
plain static files, so any static host can serve them. Users then install and upgrade lpc with their own package manager:

```sh
sudo apt install logicpacks        # Debian 13+, Ubuntu 24.04+
sudo dnf install logicpacks        # Fedora 42+
```

Nothing here uploads anything, sets up hosting or DNS, or makes a key. The release lead signs with the release key
(made as described in [KEYS.md](KEYS.md)) and uploads the folder. Pushing to the other stores (COPR, AUR, Snap Store,
Chocolatey, Scoop, winget) is covered in [PUSH-RUNBOOK.md](PUSH-RUNBOOK.md).

| File | What |
| --- | --- |
| `build_apt_repo.py` | `.deb` files -> `apt/` tree: pool, `Packages` indexes (apt-ftparchive), `Release`, `InRelease` + `Release.gpg`, keyring, client files |
| `build_yum_repo.py` | `.rpm` files -> `rpm/` tree: signed packages (rpmsign), `repodata/` (createrepo_c), `repomd.xml.asc`, key, `logicpacks.repo` |
| `repokit.py` | shared code: picks the signing key by fingerprint, runs gpg/gpgv and docker, writes the client files |
| `repo_e2e.py`, `repo_apt_in.sh`, `repo_dnf_in.sh` | end-to-end test: real apt and dnf clients install over HTTP from a served repo, then upgrade, and must refuse bad signatures |
| `KEYS.md` | how the release key is made, stored, rotated and revoked |
| `PUSH-RUNBOOK.md` | COPR, AUR, Snap Store, Chocolatey (+ Scoop, winget) push steps for the lead |

## Layout of the static site

One folder, served as is. `<base>` is wherever it is hosted (see "Where to host").

```
<base>/
  apt/
    dists/stable/Release, InRelease, Release.gpg
    dists/stable/main/binary-{all,amd64,arm64}/Packages{,.gz,.xz}, Release, by-hash/SHA256/<sha256>
    pool/main/l/logicpacks/logicpacks_<ver>_all.deb
    logicpacks-archive-keyring.gpg   (binary public key, for signed-by)
    logicpacks-archive-keyring.asc   (the same key, armored)
    KEY-FINGERPRINT                  (primary fingerprint, so people can compare it)
    logicpacks.list, logicpacks.sources
  rpm/
    packages/logicpacks-<ver>-<rel>.noarch.rpm      (each package signed)
    repodata/repomd.xml, repomd.xml.asc, repomd.xml.key, <sha256>-primary.xml.gz, ...
    RPM-GPG-KEY-logicpacks, KEY-FINGERPRINT
    logicpacks.repo
```

Build or update it:

```sh
FPR=<full 40-hex fingerprint of the release key>      # see KEYS.md; never a short key id
python3 install/distros/repo/build_apt_repo.py dist/logicpacks_<ver>_all.deb -o site/apt \
    --fingerprint "$FPR" --base-url https://pkg.logicpacks.io/apt
python3 install/distros/repo/build_yum_repo.py dist-rpm/logicpacks-<ver>-1.fc43.noarch.rpm -o site/rpm \
    --fingerprint "$FPR" --base-url https://pkg.logicpacks.io/rpm
```

- **Updating in place.** Run the same command on the existing `site/` with the new package. Packages already in the
  pool stay there, so users can still install an older version or roll back. A file that is already there under the same
  name but with different bytes is refused, because a published version must never change. Bump the version or
  the package release instead. (An `.rpm` is signed in place after it is copied, so the yum builder compares the
  package header and payload, which signing leaves alone: the same build given again is kept, a rebuild is refused.)
- **Packages signed by another key.** `build_yum_repo.py --rpm-fingerprint FPR` signs the packages with a second key
  (for a rotation to a new key). That key is published as `RPM-GPG-KEY-logicpacks-packages` and listed in
  `logicpacks.repo`'s `gpgkey=` next to the metadata key, so clients with `gpgcheck=1` can check both.
- **The key.** `--fingerprint` takes the primary fingerprint or the signing subkey's fingerprint. A primary that can only
  certify (the setup KEYS.md recommends) signs through its newest usable signing subkey. The builders check the key
  before they do any work: the secret part must be present, and the key must be able to sign and must not be expired
  or revoked. After signing they verify the result with gpgv against the public key they exported.
  `--gnupghome` (or `LP_REPO_GNUPGHOME`) picks the gpg home. A passphrase is asked for by your own gpg-agent and is
  never passed on the command line.
- **Where the tools run.** apt-ftparchive runs in `debian:trixie-slim`. createrepo_c and rpmsign run in
  `fedora:43`. For package signing the gpg home is mounted read-only and copied into a private folder inside that
  container, which is removed with it: nothing in your own gpg home is created, changed or handed to root. The key is
  therefore inside a third-party image for the length of the run, so pin the image (`--image fedora:43@sha256:...`)
  on the signing machine, and give the container a signing home that holds only the signing subkey (KEYS.md). A key
  with a passphrase cannot ask for it in there: use `--tool local` on a machine with rpm-sign and your own gpg-agent.
  `--tool local` uses tools installed on the machine instead. `LP_REPO_DOCKER_ARGS` adds `docker run` options such as CPU or memory limits.
- **`--sign-only`** re-signs an existing tree without touching the packages, for example after moving to a new signing
  subkey or key, or when `--valid-days` is about to run out. On the apt side it first brings `Release` up to date:
  `Signed-By` names the new signer's primary (or goes with `--no-signed-by-field`), and `--valid-days N` sets a new
  `Valid-Until` (and `Date`). Without `--valid-days` an existing `Valid-Until` stays, and one that has already passed
  is refused. The builders also refuse to sign a `Release` whose `Signed-By` names a different key.
- **`--no-sign`** builds an unsigned tree for local tests only. Clients then need `[trusted=yes]` or `gpgcheck=0`, and
  the builders write exactly that so nobody mistakes the tree for a release.
- Both scripts accept `--json` and print one JSON object, errors included. Exit codes: 0 ok, 2 bad input, missing tool or
  key problem, 1 internal error.

What `Release` carries beyond apt-ftparchive's fields:

- `Acquire-By-Hash: yes`, plus `by-hash/SHA256/<hash>` copies of every index. A CDN that briefly serves the new
  `InRelease` with old `Packages` files, or the reverse, cannot break `apt update`, because clients fetch the indexes by hash.
- `Signed-By: <primary fingerprint>`. apt 2.3 and later check it, so a `Release` signed by any other key is rejected
  even when that key sits in the client's keyring.
- `Valid-Until` only with `--valid-days N`. It protects against a mirror that replays old indexes, but the repo must then be
  re-signed (`--sign-only --valid-days N`) before the date passes. It is off by default because releases are irregular.

The yum side keeps the previous two metadata sets (createrepo_c `--retain-old-md 2`, with unique file names) for the
same reason. The metadata is gzip-compressed, so dnf 4 and 5, yum and zypper can all read it.

## Client setup

These are the files the builders write, shown here with the default base URL. Copy them as they are.

Debian 13+, Ubuntu 24.04+ (deb822 `.sources`):

```sh
sudo curl -fsSL https://pkg.logicpacks.io/apt/logicpacks-archive-keyring.gpg -o /usr/share/keyrings/logicpacks-archive-keyring.gpg
sudo curl -fsSL https://pkg.logicpacks.io/apt/logicpacks.sources -o /etc/apt/sources.list.d/logicpacks.sources
sudo apt update && sudo apt install logicpacks
```

`logicpacks.sources`:

```
Types: deb
URIs: https://pkg.logicpacks.io/apt
Suites: stable
Components: main
Signed-By: /usr/share/keyrings/logicpacks-archive-keyring.gpg
```

The same thing as a one-line `logicpacks.list`:

```
deb [signed-by=/usr/share/keyrings/logicpacks-archive-keyring.gpg] https://pkg.logicpacks.io/apt stable main
```

The key is used only for this repo (`signed-by`). It never goes into `/etc/apt/trusted.gpg.d`, where it would be
trusted for every repo on the machine.

Fedora 42+ (dnf 5):

```sh
sudo curl -fsSL https://pkg.logicpacks.io/rpm/logicpacks.repo -o /etc/yum.repos.d/logicpacks.repo
sudo dnf install logicpacks        # dnf shows the key fingerprint and imports it on the first install
```

`logicpacks.repo`:

```
[logicpacks]
name=LogicPacks
baseurl=https://pkg.logicpacks.io/rpm
enabled=1
gpgcheck=1
repo_gpgcheck=1
gpgkey=https://pkg.logicpacks.io/rpm/RPM-GPG-KEY-logicpacks
metadata_expire=6h
skip_if_unavailable=False
```

`repo_gpgcheck=1` checks `repomd.xml.asc`, the signature on the metadata. `gpgcheck=1` checks each package's own
signature. `skip_if_unavailable=False` matters: without it, Fedora's dnf5 prints "Bad PGP signature" for a tampered
`repomd.xml`, quietly skips the repo and exits 0, so nobody notices. With it, dnf stops with an error. A client compares the fingerprint dnf prints, or the one in `KEY-FINGERPRINT`, with the one published on
logicpacks.io/download.

Upgrades: `sudo apt update && sudo apt upgrade` and `sudo dnf upgrade`. Uninstall: `sudo apt purge logicpacks` or
`sudo dnf remove logicpacks`, then remove the source file and the key. `~/.logicpacks` is kept.

Which releases work: the `.deb` needs `python3-cryptography >= 41`, so Debian 13 / Ubuntu 24.04 or newer. apt refuses it
cleanly on older releases (see `../deb/README.md`). The `.rpm` is tested on Fedora 43.

## Where to host (options for the lead; nothing is set up)

The site is static files that change only at a release, so it needs no server code. Cache rules for any host:

| Path | Cache |
| --- | --- |
| `apt/dists/*/InRelease`, `Release`, `Release.gpg`, `rpm/repodata/repomd.xml*`, the `.repo`/`.list`/`.sources` files | short: `max-age=300` |
| `apt/pool/**`, `apt/dists/**/by-hash/**`, `rpm/packages/**`, `rpm/repodata/<sha>-*` | long: `max-age=31536000, immutable` (the names never change) |
| keys, `KEY-FINGERPRINT` | `max-age=3600` |

Upload order at each release, so a client never sees an index that points at a missing file: (1) `pool/` and
`packages/`, (2) the indexes, `by-hash/` and the `repodata/<sha>-*` files, (3) `InRelease`, `Release`, `Release.gpg`,
`repomd.xml`, `repomd.xml.asc` last. Never delete old pool files in the same step.

1. **Object storage bucket + CDN on a subdomain, e.g. `pkg.logicpacks.io` (recommended).** This could be a Cloudflare
   R2 bucket with a custom domain, or any S3-compatible bucket behind a CDN. There is no server to keep up, it holds
   large files fine, and uploads can be scripted with `rclone sync` or `aws s3 sync`, run in the order above (pool
   first, signatures last). Set the cache headers per prefix. A bucket serves no directory listings, which is fine
   because apt and dnf never need one.
2. **A path on the project website, e.g. `logicpacks.io/apt` and `logicpacks.io/rpm`.** Everything lives on one domain
   and it is easy to explain. The catch: a static-site host redeploys the whole site to change one file, often has a
   per-file size limit, and a repo that grows with every release makes every site deploy bigger. If chosen, keep
   `pool/` and `packages/` in a bucket and serve only the small index files from the site. apt can follow redirects
   from `pool/` to the bucket.
3. **Your own server behind a tunnel on a project subdomain.** Nginx serving the folder (the e2e does exactly that).
   You control everything and it is quick to try, but the repo is only up while that one machine and its tunnel are
   up, and a package repo is something users' `apt update` hits every day. Good for a beta channel, not the main one.

The builders default the client files to `https://pkg.logicpacks.io/{apt,rpm}`. Pass `--base-url` for any other choice.
Changing the host later means every user edits their source file, so pick the final name before the first public release.

## Tests

```sh
python3 -m unittest tests.test_repo_kit          # any machine: no docker needed (gpg used when installed)
LP_REPO_E2E=1 python3 -m unittest tests.test_repo_kit.RealContainers      # docker + gpg (Linux build box)
python3 install/distros/repo/repo_e2e.py --json [--wheel dist/logicpacks-<ver>-py3-none-any.whl] [--only apt|dnf]
```

`repo_e2e.py` runs the whole flow with throwaway keys made in its temp folder. The keys are set up the way KEYS.md sets
up the real one: a certify-only RSA primary and an RSA signing subkey, valid for two days, with only the subkey's
secret in the signing home. A second unrelated key plays the attacker. Nothing is published, and the keys are deleted with
the temp folder. Steps:

1. Builds two `.deb` and two `.rpm` packages: this checkout's wheel and a `.post1` copy (the rpms are built in fedora).
2. Serves the trees with nginx on a private docker network.
3. Runs a fresh client container for each case:

| Client | Case | Must |
| --- | --- | --- |
| `debian:trixie-slim` (`.list`), `ubuntu:24.04` (`.sources`) | ok | download the keyring and source file over HTTP; `apt update` without warnings; install V1; run `lpc --version --json`, `lpc agent-help --json`, `lpc note new` as a plain user. Then the test republishes V2 in place and re-signs it, and the client must see V2 after `apt update`, upgrade with `apt upgrade`, keep the note, still list V1, and purge cleanly |
| `debian:trixie-slim` | badsig | `InRelease` was edited after signing: apt reports it, offers no candidate, installs nothing |
| `debian:trixie-slim` | wrongkey | the repo is signed by another key: apt reports `NO_PUBKEY`, installs nothing |
| `fedora:43` | ok | get `logicpacks.repo` over HTTP; `dnf makecache`; `dnf install` imports the key and installs V1; `rpm -V`; lpc as a plain user through the login-shell PATH. Then the republish: `dnf upgrade --refresh` installs V2, the note is kept, V1 is still listed, and removal is clean |
| `fedora:43` | badsig | `repomd.xml` was edited after signing: dnf refuses the repo |
| `fedora:43` | wrongkey | `repomd.xml` is signed by another key: dnf refuses the repo |
| `fedora:43` | badpkg | the metadata signature is fine but the package is signed by another key: dnf refuses to install it |

Exit codes: 0 every client as expected, 1 a client failed, 2 bad input, no docker or no gpg. `--build-only -o DIR --keep`
makes the keys, packages and trees without starting any client.
