#!/bin/bash
# Installs the "Open with LogicPacks" Quick Action for Finder (right-click a folder > Quick Actions, or Services).
# For this user only: copies the bundle into ~/Library/Services. No admin rights needed.
#
# Usage: install-quick-action.sh [--lpc /path/to/lpc] [--dest DIR] [--uninstall] [--dry-run] [--no-refresh]
#   --lpc      the lpc to run (default: found in ~/.local/bin, Homebrew, /usr/local/bin, Python user bins, PATH)
#   --dest     install folder (default ~/Library/Services); the Services menu is refreshed only for the default
# Exit codes: 0 done, 2 bad arguments.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
name="Open with LogicPacks.workflow"
dest="$HOME/Library/Services" dest_given=0 lpc_arg="" uninstall=0 dry=0 refresh=1
while [ $# -gt 0 ]; do
  case "$1" in
    --lpc) [ $# -ge 2 ] || { echo "install-quick-action.sh: --lpc needs a path" >&2; exit 2; }; lpc_arg="$2"; shift 2 ;;
    --dest) [ $# -ge 2 ] || { echo "install-quick-action.sh: --dest needs a folder" >&2; exit 2; }; dest="$2"; dest_given=1; shift 2 ;;
    --uninstall) uninstall=1; shift ;;
    --dry-run) dry=1; shift ;;
    --no-refresh) refresh=0; shift ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "install-quick-action.sh: unknown option $1" >&2; exit 2 ;;
  esac
done
[ -n "$dest" ] || { echo "install-quick-action.sh: empty --dest" >&2; exit 2; }
[ "$dest_given" = 1 ] && refresh=0
target="$dest/$name"
conf="$HOME/.logicpacks/open-with-lpc"

refresh_services() {
  [ "$refresh" = 1 ] && [ "$dry" = 0 ] && [ -x /System/Library/CoreServices/pbs ] && /System/Library/CoreServices/pbs -update >/dev/null 2>&1 || true
}

if [ "$uninstall" = 1 ]; then
  if [ -d "$target" ]; then
    if [ "$dry" = 1 ]; then echo "would remove $target"; else rm -rf -- "$target"; echo "removed $target"; fi
  fi
  if [ -f "$conf" ]; then
    if [ "$dry" = 1 ]; then echo "would remove $conf"; else rm -f -- "$conf"; fi
  fi
  refresh_services
  exit 0
fi

# Find lpc. /usr/sbin/lpc is the macOS printer tool with the same name: never use it.
lpc_bin=""
if [ -n "$lpc_arg" ]; then
  [ -x "$lpc_arg" ] && [ ! -d "$lpc_arg" ] || { echo "install-quick-action.sh: $lpc_arg is not an executable file" >&2; exit 2; }
  lpc_bin="$(cd "$(dirname "$lpc_arg")" && pwd -P)/$(basename "$lpc_arg")"
else
  cands=("$HOME/.local/bin/lpc" /opt/homebrew/bin/lpc /usr/local/bin/lpc)
  for c in "$HOME"/Library/Python/*/bin/lpc; do cands+=("$c"); done
  IFS=: read -r -a pdirs <<<"$PATH"
  for d in "${pdirs[@]}"; do [ -n "$d" ] && cands+=("$d/lpc"); done
  for c in "${cands[@]}"; do
    case "$c" in /usr/sbin/*|/sbin/*) continue ;; esac
    if [ -x "$c" ] && [ ! -d "$c" ]; then lpc_bin="$c"; break; fi
  done
fi
[ -n "$lpc_bin" ] || echo "note: lpc was not found yet; the Quick Action looks for it each time it runs (install: pip install logicpacks)" >&2

if [ "$dry" = 1 ]; then
  echo "would copy $here/$name to $target"
  [ -n "$lpc_bin" ] && echo "would write $conf ($lpc_bin)"
  exit 0
fi
mkdir -p "$dest"
tmp="$dest/.$name.tmp.$$"
cp -R "$here/$name" "$tmp"
[ -d "$target" ] && rm -rf -- "$target"
mv "$tmp" "$target"
echo "installed $target"
if [ -n "$lpc_bin" ]; then
  mkdir -p "$(dirname "$conf")"
  printf '%s\n' "$lpc_bin" >"$conf"
fi
refresh_services
echo "Right-click a folder in Finder: Quick Actions > Open with LogicPacks. Remove: install-quick-action.sh --uninstall"
