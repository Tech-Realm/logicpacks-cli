# Cryptography in lp and keyd

lp implements no cipher, MAC, KDF, curve or signature itself. Every primitive comes from
[`cryptography`](https://cryptography.io) (pyca, backed by OpenSSL) through one module, [`lp/crypto.py`](lp/crypto.py).
The converter page (convert.logicpacks.io) uses the browser's WebCrypto. What this protects against, and what it does
not: [docs/threat-model.md](docs/threat-model.md).

## Where each primitive is used

| What | Primitive | Library | Code |
|---|---|---|---|
| Vault (`~/.logicpacks/vault.bin`, format LPV2) | AES-256-GCM, 96-bit random nonce, AAD = header | `cryptography` AESGCM | `lp/vault.py` |
| Vault key | HKDF-SHA256 from a 32-byte random master key | `cryptography` HKDF | `lp/vault.py` |
| Master key | 32 bytes from `secrets.token_bytes`, kept in the macOS Keychain, Windows Credential Manager (DPAPI as a fallback) or libsecret (a 0600 file only when none exists) | OS secret store | `lp/vault.py` |
| Identity key at rest (`identity.bin`) | sealed like the vault (LPV2) | `cryptography` | `lp/client.py` |
| Identity, request signing, run tickets, grants, invites, reviews, org certificates | Ed25519 | `cryptography` Ed25519 | `lp/ed25519.py` |
| Handover and `repo share` files, env, notes (format LPE2) | AES-256-GCM under a random 32-byte content key (the link's `#k=` fragment, never sent to a server); key via HKDF-SHA256 | `cryptography` / WebCrypto | `lp/e2e.py` (and the converter page) |
| Content key to a handle (lp-wrap-v2) | ephemeral X25519 with the recipient's identity key (Ed25519 → X25519 map), HKDF-SHA256, then LPE2 | `cryptography` X25519 / WebCrypto X25519 | `lp/e2e.py` |
| Repo-pack private part (`.logicpacks/private/`) | AES-256-GCM (LPV2) under a random content key, wrapped per granted device with ephemeral X25519 + HKDF-SHA256 | `cryptography` | `lp/privpart.py` |
| Content key to a pack code | LPE2 under SHA-256 of the code (80 random bits); the server only sees a separate SHA-256 code id | `cryptography` / WebCrypto | `lp/e2e.py` |
| keyd's local CA (TLS interception for `lp run`) | RSA-2048 keys, X.509 v3 certificates, SHA-256 signatures | `cryptography` x509 / rsa | `lp/ca.py` |
| Passkeys (human review confirmation) | ECDSA P-256, Ed25519, RSA PKCS#1 v1.5 signature checks | `cryptography` | `lp/webauthn.py` |
| Consent records | HMAC-SHA256, key = HKDF-SHA256 of the master key | stdlib `hmac` + `cryptography` HKDF | `lp/consent.py` |
| Placeholders (`lp_sealed_…`), session ids, control secret, pack codes, nonces | OS CSPRNG | `secrets` | everywhere |
| Secret comparisons (tokens, MACs, control secret) | constant time | `hmac.compare_digest` | everywhere |

What is still lp's own code, none of it a cryptographic primitive: the Ed25519 → X25519 public-key map
(`u = (1+y)/(1-y) mod p`, RFC 7748 §4.1, on public data only), CBOR and WebAuthn ceremony checks, and the read-only
decoders for the formats below.

## Versions

- `cryptography >= 41` (pip, pipx and uv installs pull it in). `lp.pyz` installs it once per Python into
  `~/.logicpacks/lib/py3X` with that Python's pip or uv (`python3 -m lp.deps`; `LP_NO_AUTO_DEPS=1` turns that off).
- Tested with cryptography 41.0.7 (Ubuntu 24.04's package) on Python 3.12, 49.0.0 on Apple's Python 3.9 and 51.0.1 on
  Python 3.14.
- `lp doctor` prints the library and OpenSSL version in use and the vault's format.
- Browser: WebCrypto AES-GCM, HKDF, SHA-256 and X25519 (Chrome 133+, Safari 17+, Firefox 130+).

## Older formats

lp 1.0.21 and older used stdlib-only constructions: LPV1 vaults and LPE1 packs (an HMAC-SHA256 or SHA-256 counter-mode
keystream with an HMAC-SHA256 tag, encrypt-then-MAC), a pure-Python Ed25519 and X25519, and a hand-built CA. lp still
reads LPV1 and LPE1 and never writes them:

- The first unlock of an LPV1 vault or identity re-encrypts it as LPV2 and keeps the old file as `vault.bin.v1.bak` /
  `identity.bin.v1.bak` (0600, still encrypted with the same master key). Delete the backup once you no longer need to
  go back to an older lp; an older lp cannot read LPV2.
- LPE1 files and lp-wrap-v1 keys in packs shared before the change still decrypt. Third-party handover clients may still
  send LPE1; new ones should send LPE2 (see the handover protocol).
- Ed25519 signatures are deterministic, so identities, tickets, reviews and org certificates made before are unchanged.
- An existing local CA keeps its keys and certificate; only new leaf certificates are made by `cryptography`.

The fixtures in `tests/fixtures/crypto-v1/` were written by lp 1.0.21 and the old converter page, and
`tests/test_crypto.py` opens every one of them with the current code.

## Reporting

See [SECURITY.md](SECURITY.md). lp has not had an independent audit; reviews of this file and `lp/crypto.py` are welcome.
