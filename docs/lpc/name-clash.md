# `lpc` and the printer tool `/usr/sbin/lpc`

macOS, and Linux with CUPS's BSD commands (Debian/Ubuntu package `cups-bsd`), already have a command called `lpc`:
the CUPS printer control tool in `/usr/sbin/lpc`. When it comes first on your PATH, typing `lpc .` runs the printer
tool instead of LogicPacks, and you see:

```
. is not implemented by the CUPS version of lpc.
```

(It exits 0, so a script cannot tell from the exit code. Check `lpc --version`.)

Windows has no `lpc` command, so there is nothing to clash with there.

## Check which `lpc` runs

```sh
type -a lpc            # bash, zsh: every lpc on PATH, in the order the shell tries them
which -a lpc           # the same in most shells
command -v lpc         # only the one that runs
lpc --version          # LogicPacks prints: lpc 1.1.1.1 (binaries 0.1.1)
```

fish: `type -a lpc`. PowerShell: `Get-Command lpc -All`.

Good (LogicPacks first):

```
lpc is /opt/homebrew/bin/lpc
lpc is /usr/sbin/lpc
```

The printer tool first, or only the printer tool:

```
lpc is /usr/sbin/lpc
```

## Fix: put LogicPacks' folder before /usr/sbin

The installer puts `lpc` in uv's tool folder (usually `~/.local/bin`; `uv tool dir --bin` tells you). It adds that
folder to the FRONT of PATH in your shell files (the line marked `# lpc (LogicPacks)`). It does not add the line
when the folder is already on PATH, even if it sits after `/usr/sbin`: that is the usual cause.

1. Open a new terminal (or `hash -r` in bash, `rehash` in zsh) and check again: the shell may remember the old one.
2. Look at the order: `echo "$PATH" | tr ':' '\n'`. `~/.local/bin` has to come before `/usr/sbin`.
3. If it does not, put this line LAST in `~/.zshrc` (zsh, the macOS default) or `~/.bashrc` / `~/.bash_profile`:

   ```sh
   export PATH="$HOME/.local/bin:$PATH"
   ```

   fish: `fish_add_path -m ~/.local/bin` (`-m` moves it to the front).
4. New terminal, `type -a lpc` again.

If you cannot change PATH (a locked-down machine, a CI image), call it by its full path or make an alias:

```sh
"$HOME/.local/bin/lpc" .
alias lpc="$HOME/.local/bin/lpc"       # in your shell file
```

Do not delete or rename `/usr/sbin/lpc`: it belongs to the system (on macOS it is protected anyway), and printing
uses it.

## sudo and root

lpc never needs root. Run it as your normal user.

- On Linux, `sudo lpc ...` usually runs the printer tool: most distributions' sudo resets PATH to `secure_path`,
  which has `/usr/sbin` but not your `~/.local/bin`. On macOS the default sudo setup has no `secure_path` and keeps
  your PATH, so `sudo lpc` finds your lpc, but runs it as root (the next point). Either way, do not use sudo with lpc.
- A root shell (`sudo -i`, `su -`) has root's own PATH and root's home: your user's lpc is not on it, and lpc
  installed there would keep its keys and settings in `/root/.logicpacks`, not yours. The installer warns when it is
  run as root for this reason.
- If a script really runs as root and must start your lpc, give the full path and your home:
  `sudo -u agent "/home/agent/.local/bin/lpc" doctor`.

## For coding agents

An agent's shell may have a different PATH from your terminal. Before driving lpc, check:

```sh
lpc --version 2>/dev/null | grep -q '^lpc ' || echo "not LogicPacks lpc: see docs/lpc/name-clash.md"
```

then use the full path from `uv tool dir --bin` if needed. `lpc doctor --json` reports what lpc can use on this
computer once the right one runs.
