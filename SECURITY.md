# Security policy

## Reporting a vulnerability

Email **security@logicpacks.io**, or open a private report through GitHub's "Report a vulnerability" button on this
repository (Security tab). Please don't open a public issue for a vulnerability.

Include what you found, the version (`logicpacks --version`), your OS, and steps or a proof of concept. Please give us a
reasonable time to fix it before you publish. We'll confirm we got your report, keep you updated, and credit you in the
release notes if you want.

The machine-readable contact is at https://logicpacks.io/.well-known/security.txt.

## Scope

In scope: this repository, that is the `lp` CLI, LogicPacks keys (keyd, the vault, the local CA, the relay), the local MCP
server, `lp machine` and the install scripts. Especially:

- a key value reaching anything other than the allowed API host: a log, a file, the registry, a ticket, a child process
  without `--inject`, a guest's machine, or a response the agent can read
- keyd swapping a placeholder for a host the key does not allow, or for a request outside an `lp run` session
- a guest using a key after revoke or expiry, outside its pack, or beyond its rate limit
- a forged or replayed ticket or grant being accepted
- the local CA being trusted beyond the child process `lp run` started

Reports about the hosted services (api.logicpacks.io, mcp.logicpacks.io, logicpacks.io) are welcome at the same address.

## Verifying a release

Releases are moving to [.github/workflows/release.yml](.github/workflows/release.yml) in this repository: PyPI Trusted
Publishing (no long-lived API token), PEP 740 attestations on PyPI, and a Sigstore-signed provenance attestation for every
file listed in the release's SHA256SUMS (wheel, sdist, lp.pyz). A release published that way has a "Verify" section in
its release notes and can be checked like this:

```sh
gh release download v<version> -R Tech-Realm/logicpacks-cli
sha256sum -c SHA256SUMS                                   # the files match the signed list
gh attestation verify lp.pyz -R Tech-Realm/logicpacks-cli # built and published by this repo's release workflow
```

On PyPI, the "Verified details" and "Provenance" sections of each such file show the same workflow.
Releases up to and including 1.0.24 were uploaded with an API token: they have SHA256SUMS (from 1.0.21 on) and no attestations.
[OpenSSF Scorecard](https://scorecard.dev/viewer/?uri=github.com/Tech-Realm/logicpacks-cli) checks this repository weekly.

## Supported versions

Only the latest release on PyPI (`logicpacks`) gets security fixes. `logicpacks self-update` or `pipx upgrade logicpacks`
updates it.

See [docs/threat-model.md](docs/threat-model.md) for what keyd is designed to protect against and what it isn't.
