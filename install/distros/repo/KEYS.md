# The LogicPacks package signing key (for the release lead)

One OpenPGP key signs the apt repo (`InRelease`, `Release.gpg`), the dnf repo (`repomd.xml.asc`) and every `.rpm`.
COPR and the Snap Store sign with their own keys. This file says how that key is made, where its parts live, and
how it is renewed, rotated or revoked. **No real key exists yet.** The tests make throwaway keys in a temp folder and
delete them afterwards.

## Shape

| Part | Algorithm | Can | Expiry | Lives |
| --- | --- | --- | --- | --- |
| primary | RSA 4096 | certify only (`cert`) | 5 years | **offline**: two encrypted USB sticks in two places, plus a paper backup of the secret (`paperkey`) |
| signing subkey | RSA 4096 | sign | 2 years (renewed yearly) | the signing machine's gpg home only (one machine, disk encryption, not a shared server) |
| revocation certificate | - | revoke the primary | - | printed + on the offline sticks, separate from the key |

Why RSA and not Ed25519: rpm on older EL and openSUSE, and some apt setups, still check signatures with code that
only knows RSA. RSA 4096 works everywhere. This can move to Ed25519 once every target reads it.

Why a subkey: the primary is what users trust (its fingerprint is in `KEY-FINGERPRINT` and on the download page).
If the signing machine is lost, only the subkey is exposed. It gets revoked and replaced from the offline primary, and
users keep the same fingerprint and change nothing.

## Making it (once, on an offline machine)

Use a machine that is not on the network: a live USB Linux system with networking off is fine. Set a strong
passphrase when gpg asks and store it in the team password manager.

```sh
export GNUPGHOME=$(mktemp -d)              # fresh, on the live system's RAM disk
gpg --full-generate-key --expert           # or non-interactive:
gpg --quick-generate-key "LogicPacks Packages <packages@logicpacks.io>" rsa4096 cert 5y
FPR=$(gpg --list-keys --with-colons | awk -F: '/^fpr/ {print $10; exit}')
gpg --quick-add-key "$FPR" rsa4096 sign 2y

gpg --output revoke-$FPR.asc --gen-revoke "$FPR"                  # reason 1 (compromised); print it, store it apart
gpg --armor --export-secret-keys "$FPR" > primary-secret.asc        # -> the two encrypted sticks
paperkey --secret-key <(gpg --export-secret-keys "$FPR") > primary-paperkey.txt   # -> print, then delete the file
gpg --armor --export "$FPR" > logicpacks-public.asc                 # public: goes everywhere
gpg --armor --export-secret-subkeys "$FPR" > signing-subkey.asc     # ONLY the subkey's secret: for the signing machine
```

On the signing machine:

```sh
gpg --import logicpacks-public.asc signing-subkey.asc
gpg --list-secret-keys --with-subkey-fingerprints     # the primary must show as "sec#" (its secret is not here)
shred -u signing-subkey.asc
```

Write the primary fingerprint in three places: the download page, the README's client section (when it goes
public), and a signed git tag message. It is the value users compare.

## Using it

The builders take the fingerprint, never a key id or a name:

```sh
build_apt_repo.py ... --fingerprint <primary fingerprint>      # picks the newest usable signing subkey
build_yum_repo.py ... --fingerprint <primary fingerprint>
```

Passing the subkey's own fingerprint pins that exact subkey. The builders refuse to start when the key is missing,
cannot sign, is expired or revoked, or when only an 8- or 16-hex key id is given. After signing they check the result
with gpgv against the exported public key. The passphrase is asked for by gpg-agent and never goes on a command line.
To sign without a passphrase prompt in the middle of a build, unlock the key first, for example by running
`gpg --sign` once on a dummy file.

## Expiry and renewal (calendar: every year, one month before the subkey expires)

Expiry is what makes a stolen or forgotten key die on its own. Renewing it does not change the fingerprint.

1. Bring up the offline machine and import `primary-secret.asc`.
2. Extend the subkey (or, every other year, add a new one instead; see Rotation):
   `gpg --quick-set-expire <primary fpr> 2y <subkey fpr>`. Every 4 years, extend the primary as well:
   `gpg --quick-set-expire <primary fpr> 5y`.
3. Export the public key again and publish it everywhere it lives: `apt/logicpacks-archive-keyring.gpg` and `.asc`,
   `rpm/RPM-GPG-KEY-logicpacks`, `repomd.xml.key`. Rebuilding with `--sign-only` writes all of these. apt clients read
   `signed-by` from the file they downloaded once, so an expired copy there makes `apt update` fail. Tell users at
   each renewal (release notes, the download page) to download the keyring again:
   `sudo curl -fsSL <base>/apt/logicpacks-archive-keyring.gpg -o /usr/share/keyrings/logicpacks-archive-keyring.gpg`.
   For that reason, renew early (a month ahead), not on the last day.
4. dnf imports from `gpgkey=` when it meets a signature from a subkey it has not seen yet, after asking (or with `-y`).
   An already imported copy that has expired has to go first (`sudo rpm -e gpg-pubkey-<id>`); newer dnf versions
   offer to do that for you. apt users need the curl line above.

## Rotation (a new signing subkey; routine or after a suspected leak)

1. On the offline machine: `gpg --quick-add-key <primary fpr> rsa4096 sign 2y`. If the old subkey is suspected stolen,
   revoke it (`gpg --edit-key <primary fpr>`, `key N`, `revkey`, `save`).
2. Export the public key (now with both subkeys, or with the old one revoked) and the new subkey's secret, then set up the
   signing machine again as in "Making it".
3. Re-sign both trees with `--sign-only` (add `--valid-days N` if the repo uses `Valid-Until`), publish the new public
   key files, and publish the trees. Packages already in `rpm/packages/` keep their old signatures: rebuild them (a
   new release number) if the old subkey is revoked.
4. For a routine rotation, keep the old subkey valid until it expires, so clients with the older keyring copy still accept
   old signatures for a while. For a leak, revoke it at once and say so on the download page.

## Revocation (the primary itself is lost or stolen)

1. Import `revoke-<fpr>.asc` (`gpg --import revoke-<fpr>.asc`) and publish the revoked public key wherever the public key lives.
2. Make a completely new key by following this file again, re-sign everything (`--sign-only --fingerprint <new>`
   rewrites `Release`'s `Signed-By` to the new primary; rpms must be rebuilt and signed again), and publish the new fingerprint with a
   plain notice: the old key is revoked, here is the new one, and here is how to replace the keyring and `.repo` key.
3. Users must replace `/usr/share/keyrings/logicpacks-archive-keyring.gpg` and run `sudo rpm -e gpg-pubkey-<old id>`.
   Nothing updates this by itself, which is why the primary stays offline.

## Rules

- The secret key is never in this repo, never in CI, never in a container image, and never on the build server.
- Only the rpm package signing step runs the key in a container (`fedora:43`, rpmsign). It gets the gpg home read-only
  and works on a private copy that goes away with the container, so your own `~/.gnupg` is never written to and never
  ends up owned by root. It is still a third-party image holding the key for the length of the run: on the signing
  machine, pin the image by digest (`--image fedora:43@sha256:...`), point `--gnupghome` at a home that holds only the
  signing subkey (never the primary), and keep the network limited with `LP_REPO_DOCKER_ARGS` if you can. A subkey with
  a passphrase cannot prompt inside the container: sign with `--tool local` on a machine with rpm-sign instead. The apt
  builder and the yum metadata signature use gpg on the signing machine itself, never in a container.
- A test never uses the real key. Tests make their own throwaway keys (`repo_e2e.make_test_keys`) and delete them.
- If anyone sees the key material or its passphrase in a log, a chat or a commit, treat it as a leak: rotate, or revoke
  if it was the primary.
