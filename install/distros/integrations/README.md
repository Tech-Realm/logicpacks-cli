# Open with LogicPacks: file manager integrations

Right-click a folder, pick **Open with LogicPacks**, and it runs `lpc <folder>` (the LogicPacks page for that folder).
Everything here is per user: no admin rights, nothing system-wide. Install `lpc` first: `pip install logicpacks`.

| OS | Install | Remove |
|---|---|---|
| Windows (Explorer) | `powershell -ExecutionPolicy Bypass -File windows\install-context-menu.ps1` | `... install-context-menu.ps1 -Uninstall` |
| Windows, by hand | double-click `windows\open-with-lpc.reg` (needs `lpc.exe` on PATH) | `windows\remove-open-with-lpc.reg` |
| macOS (Finder) | `macos/install-quick-action.sh` | `macos/install-quick-action.sh --uninstall` |
| Linux (GNOME Files, Dolphin, any file manager's Open With) | `linux/install-linux.sh` | `linux/install-linux.sh --uninstall` |

All installers take `--dry-run` / `-DryRun` and an explicit lpc path (`--lpc PATH` / `-LpcPath PATH`).

## What goes where

- **Windows**: `HKCU\Software\Classes\Directory\shell\LogicPacks` (right-click a folder) and
  `HKCU\Software\Classes\Directory\Background\shell\LogicPacks` (right-click inside an open folder).
  The command is `"C:\...\lpc.exe" "%V"`; the background entry uses `"%V\."` so a drive root (`C:\`) does not end in `\"`,
  which Windows reads as an escaped quote. Windows 11 shows the entry under "Show more options".
  The PowerShell script writes the full path to `lpc.exe` and its icon; the `.reg` relies on PATH.
- **macOS**: `macos/Open with LogicPacks.workflow` is an Automator Quick Action for Finder (input: folders) with one
  Run Shell Script action. Its body is `macos/open-with-lpc.sh`; after editing that file run
  `python3 macos/build_workflow.py` to regenerate the bundle. The installer copies it to `~/Library/Services`.
- **Linux**: `logicpacks.desktop` (MimeType `inode/directory`, `Exec=lpc %f`) goes to `~/.local/share/applications`;
  the Nautilus script to `~/.local/share/nautilus/scripts/`; the Dolphin service menu to
  `~/.local/share/kio/servicemenus/` (KDE 6) and `~/.local/share/kservices5/ServiceMenus/` (KDE 5).
  The installer keeps your current default folder app as the default (`xdg-mime`), so LogicPacks only shows up in
  "Open With", it never takes over double-clicking a folder.

## Finding lpc

File managers start programs with a short PATH, so the installers record the full path of `lpc` in
`~/.logicpacks/open-with-lpc` and the macOS / Nautilus scripts also look in `~/.local/bin`, Homebrew, `/usr/local/bin`
and the Python user folders. `/usr/sbin/lpc` (the printer control tool that ships with macOS and cups-bsd) has the same
name and is always skipped.

Each run's output goes to `~/.logicpacks/open-with.log`; when lpc is missing or fails you get a dialog or notification.

## Tests

`python3 -m unittest tests.test_os_integrations` (from the repo root) parses the `.reg` files (ASCII or UTF-16),
checks folder paths with spaces and drive roots split into one argument, validates the `.desktop` files (stdlib checks,
plus `desktop-file-validate` when installed), parses the plists, runs the installers into temporary folders and runs the
real Quick Action through `automator` on macOS with a stand-in lpc. Nothing is installed on the machine running them.
