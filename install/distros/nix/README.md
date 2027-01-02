# lpc on Nix

A Nix flake that builds the `logicpacks` Python package (the `lpc` and `logicpacks` commands) from this repo with
`buildPythonPackage` (python3 >= 3.9, cryptography) and puts both commands in a `python3.withPackages` env.
Systems: x86_64-linux, aarch64-linux, x86_64-darwin, aarch64-darwin.

Why the env: lp and lpc start their own background processes as `sys.executable -m lp ...` (keyd, the vault daemon behind
lp placeholders and credits; mcp; gpu jobs; lpc spaces, mail and probes) and write that path into systemd/launchd units.
In the env `sys.executable` is the env's own python, which finds lp and cryptography on its own; nothing is added to
`PYTHONPATH`, so other Python programs on the machine are not affected.

## Use it

Once the public repo carries this folder (later, after the release):

```sh
nix run 'github:Tech-Realm/logicpacks-cli?dir=install/distros/nix' -- --version
nix profile install 'github:Tech-Realm/logicpacks-cli?dir=install/distros/nix'
```

From a local checkout (the flake reads the package from the repo root, three folders up, so use the git checkout):

```sh
nix build ./install/distros/nix        # result/bin/lpc, result/bin/logicpacks
nix run ./install/distros/nix -- --version
```

Without flakes: `nix-build -E 'with import <nixpkgs> {}; callPackage ./install/distros/nix/package.nix { src = ./.; }'`
from the repo root.

## Outputs

- `packages.<system>.default` (also `.logicpacks`, `.lpc`)
- `apps.<system>.default` = `lpc`, plus `apps.<system>.logicpacks`
- `checks.<system>.default` builds the package and runs the install check: `logicpacks --version`, `lpc --version`, then a
  child started the way lp starts its own (lp's shim, `sys.executable -m lp`) with an empty environment, which must import
  lp, lpc, keyd and cryptography
- `packages.<system>.default.unwrapped` is the plain Python package, `.env` the python env

## Notes

- Shell completions (`install/completions/` or `completions/`: `lpc.bash`, `_lpc`/`lpc.zsh`, `lpc.fish`) and the man page
  (`install/man/lpc.1`, `docs/man/lpc.1` or `man/lpc.1`) are installed when the source tree has them.
- `bin/lpc` and `bin/logicpacks` are the two console scripts from `pyproject.toml`.
- The version is read from `lp/__init__.py`; nothing to edit here on a release bump.
- Licence files are taken from `oss/` (this repo) or the root (the public repo, where `scripts/export-oss.sh` moves them),
  so the same flake builds in both.
- `.pyc`/`.pyo`/`.DS_Store` litter in a working tree is left out of the source, so a non-flake build from a checkout hashes
  the same as a clean one.
- x86_64-darwin builds from `nixpkgs-26.05-darwin` (nixpkgs 26.11 dropped Intel Macs); the other three systems use
  `nixos-unstable`. Both are pinned in `flake.lock` (`nix flake update --flake ./install/distros/nix` to move them).
- Known gap on NixOS: `lpc` downloads its native binaries (lpws, lpmail) at first run into `~/.logicpacks/bin`. They are
  glibc-linked, so the hub, the coding workspace and mail need `programs.nix-ld.enable = true` on NixOS until those binaries
  are packaged here too. Other Linux distros and macOS with Nix are not affected.
- x86_64-darwin is pinned to `nixpkgs-26.05-darwin`, the last nixpkgs branch with Intel Macs; it gets no updates once that
  branch is end of life.
- Proof (31 Dec 2026): `nix build` + `nix run -- --version` in a `nixos/nix` container on x86_64-linux (Python 3.14) printed
  `lp 1.0.47`; `nix flake show --all-systems` evaluates all four systems.
- Not submitted to nixpkgs.
