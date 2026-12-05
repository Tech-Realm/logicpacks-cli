# Contributing

Thanks for helping. Issues and pull requests are welcome.

## Ground rules

- **One dependency: `cryptography`.** `lp` runs on a bare Python 3.9+ (including Apple's), as a single `lp.pyz` zipapp;
  its only dependency is the `cryptography` library, and all crypto goes through `lp/crypto.py`. Never implement a
  cipher, MAC, KDF, curve or signature yourself, and please don't add other dependencies.
- **No secret values, ever,** in code, tests, fixtures, logs or docs. Build fake test keys at runtime (see `tests/test_keys.py`).
  `python3 -m lp scan` must be clean, and CI runs it.
- **Key handling changes need tests** that prove the value is absent where it must be absent (files, logs, output, the
  guest's side), not only that the happy path works.
- Keep output short and plain: lp is read by people and by agents.

## Development

```sh
git clone https://github.com/Tech-Realm/logicpacks-cli && cd logicpacks-cli
python3 -m lp --help                                # runs from the checkout
python3 -m unittest discover -s tests -v            # the test suite
python3 -m lp scan .                                # secret scan
python3 scripts/build_pyz.py                        # builds dist/lp.pyz
```

Tests give every simulated user its own `LP_HOME`, a file-backed master key (`LP_MASTER_BACKEND=file`) and its own keyd
ports (`LP_KEYD_PORT`, `LP_RELAY_PORT`), so they never touch your real vault or a running keyd. Do the same when you try
things by hand.

Tests that need a registry server are skipped in this repository (the registry is hosted and not part of it). If your
change touches sharing, tickets or grants, say so in the pull request and we'll run the full suite.

## Pull requests

- One topic per pull request, with a short description of the why.
- Add or update tests and docs.
- By sending a contribution you agree it's licensed under Apache-2.0 (the licence of this repository, Section 5).

## Releases and syncing

This repository is published from LogicPacks' main development tree as clean snapshots (one commit per release). Accepted
pull requests are applied upstream and come back here with the next snapshot, with credit in the commit message.
