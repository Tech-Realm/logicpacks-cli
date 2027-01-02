# Uninstall lpc

| OS | Command |
| --- | --- |
| macOS, Linux | `bash install/distros/uninstall/uninstall.sh [--purge --yes] [--json] [--dry-run]` |
| Windows | `powershell -ExecutionPolicy Bypass -File install\distros\uninstall\uninstall.ps1 [-Purge -Yes] [-Json] [-DryRun]` |

Default run:

1. stops running lpc servers (`lpc stop --all`);
2. runs `logicpacks uninstall --yes` when it is installed: stops keyd and the key host, removes the keyd login service
   (launchd, systemd --user, Windows logon task), lp's MCP entries in Claude Code, Codex, OpenCode, Cursor and Gemini,
   and the `.lp-managed` skills. A keyd login service of this `LP_HOME` that is still there is removed directly, and
   agent configs that still name `logicpacks` are listed as hints;
3. removes the `uv tool` / `pipx` install of `logicpacks` (uv on PATH, in `LP_HOME/uv`, or the installer's
   `~/.logicpacks/uv`). Homebrew, Scoop, Chocolatey and winget installs are only named: run their uninstall yourself;
4. removes the lpc PATH lines (shell rc files; the Windows user PATH entry from `lpc-path-added.txt`);
5. removes the OS integrations: "Open with LogicPacks" (Linux `.desktop`, Nautilus script, KDE service menu; macOS
   Quick Action; Windows Explorer menu) and our `LogicPacks.app` (bundle id `io.logicpacks.app`) in `~/Applications`
   or `/Applications`;
6. deletes the program parts of `~/.logicpacks` (`LP_HOME`): native binaries in `bin/`, uv, caches and run state,
   plus the installer's own files in `~/.logicpacks` when `LP_HOME` points elsewhere.

Kept and listed: vault, keys, identity, settings, spaces/notes, ledgers, mail, share state, `ws/` (workspace chats,
checkpoints, attachments, per-workspace keys, shares) and `hub/` (hub settings, recents, sessions).

`--purge` deletes the whole `LP_HOME` folder. It needs `--yes` (agents) or typing `purge` at the prompt; without
either it exits 3 and changes nothing. Links and junctions are deleted as links, never followed (also in Windows
PowerShell 5.1).

`--json` prints one JSON object on stdout for every outcome, the same keys on both OSes: `ok, purge, dry_run, lp_home,
stopped, lp_cleanup, tool_removed, hints, path_cleaned, removed, kept, errors`, or `ok: false, error, message` for
exit codes 2 (`bad_option`), 3 (`confirm`) and 4 (`refused`).

Exit codes: 0 done, 1 done with errors (listed), 2 bad option, 3 purge not confirmed, 4 refused (HOME or LP_HOME
empty, relative, `/` or a drive root, or LP_HOME equal to HOME).

`install.sh --uninstall` / `install.ps1 -Uninstall` stay the light undo of the installer only (they keep `bin/` and
remove uv only when the installer put it there); these scripts are the full uninstall.

The remove list is a superset of `lp/uninstall.py` PROGRAM and never touches its DATA names, `ws` or `hub`;
`tests/test_uninstall_clean.py` checks that, checks both scripts carry the same list, and runs them in a throwaway
HOME (the .ps1 under pwsh when installed). `LPC_UNINSTALL_NO_SYSTEM=1` (tests) keeps them to files only.
