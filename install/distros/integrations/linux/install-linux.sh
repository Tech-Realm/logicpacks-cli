#!/bin/bash
# Adds "Open with LogicPacks" to Linux file managers, for this user only (no sudo):
#   ~/.local/share/applications/logicpacks.desktop        "Open With > LogicPacks" for folders (GNOME, KDE, XFCE, ...)
#   ~/.local/share/nautilus/scripts/Open with LogicPacks   GNOME Files: right-click > Scripts
#   ~/.local/share/kio/servicemenus/logicpacks-open.desktop  Dolphin (KDE 6); kservices5/ServiceMenus for KDE 5
# Your default folder app stays the default: the installer reads it before and puts it back after.
#
# Usage: install-linux.sh [--lpc /path/to/lpc] [--uninstall] [--dry-run]
# Honors XDG_DATA_HOME. Exit codes: 0 done, 2 bad arguments.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
data="${XDG_DATA_HOME:-$HOME/.local/share}"
lpc_arg="" uninstall=0 dry=0
while [ $# -gt 0 ]; do
  case "$1" in
    --lpc) [ $# -ge 2 ] || { echo "install-linux.sh: --lpc needs a path" >&2; exit 2; }; lpc_arg="$2"; shift 2 ;;
    --uninstall) uninstall=1; shift ;;
    --dry-run) dry=1; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "install-linux.sh: unknown option $1" >&2; exit 2 ;;
  esac
done

app="$data/applications/logicpacks.desktop"
script="$data/nautilus/scripts/Open with LogicPacks"
kf6="$data/kio/servicemenus/logicpacks-open.desktop"
kf5="$data/kservices5/ServiceMenus/logicpacks-open.desktop"
conf="$HOME/.logicpacks/open-with-lpc"

run() { if [ "$dry" = 1 ]; then echo "would: $*"; else "$@"; fi; }

if [ "$uninstall" = 1 ]; then
  for f in "$app" "$script" "$kf6" "$kf5" "$conf"; do
    if [ -e "$f" ]; then run rm -f -- "$f"; [ "$dry" = 1 ] || echo "removed $f"; fi
  done
  if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$data/applications" ]; then
    run update-desktop-database "$data/applications" || true
  fi
  exit 0
fi

# Find lpc. /usr/sbin/lpc is the cups-bsd printer tool with the same name: never use it.
lpc_bin=""
if [ -n "$lpc_arg" ]; then
  [ -x "$lpc_arg" ] && [ ! -d "$lpc_arg" ] || { echo "install-linux.sh: $lpc_arg is not an executable file" >&2; exit 2; }
  lpc_bin="$(cd "$(dirname "$lpc_arg")" && pwd -P)/$(basename "$lpc_arg")"
else
  cands=("$HOME/.local/bin/lpc")
  IFS=: read -r -a pdirs <<<"$PATH"
  for d in "${pdirs[@]}"; do [ -n "$d" ] && cands+=("$d/lpc"); done
  for c in "${cands[@]}"; do
    case "$c" in /usr/sbin/*|/sbin/*) continue ;; esac
    if [ -x "$c" ] && [ ! -d "$c" ]; then lpc_bin="$c"; break; fi
  done
fi

# The Exec= program. Desktop-entry quoting: plain when safe, "double quoted" when it has spaces; paths with
# characters that need extra escaping there (" ` $ \ %) fall back to plain lpc on PATH.
exec_prog="lpc"
if [ -n "$lpc_bin" ]; then
  case "$lpc_bin" in
    *[\"\`\$\\%]*) echo "note: $lpc_bin has characters a .desktop Exec line can't carry safely; using lpc from PATH" >&2 ;;
    *[!A-Za-z0-9/._+_-]*) exec_prog="\"$lpc_bin\"" ;;
    *) exec_prog="$lpc_bin" ;;
  esac
else
  echo "note: lpc was not found; the menu entries will run lpc from PATH (install: pip install logicpacks)" >&2
fi

prev_default=""
if command -v xdg-mime >/dev/null 2>&1; then prev_default="$(xdg-mime query default inode/directory 2>/dev/null || true)"; fi

put() {  # put SRC DEST MODE: copy with Exec=lpc replaced by the found program
  local src="$1" dest="$2" mode="$3"
  if [ "$dry" = 1 ]; then echo "would write $dest"; return; fi
  mkdir -p "$(dirname "$dest")"
  local tmp="$dest.tmp.$$"
  EXEC_PROG="$exec_prog" awk '{ if (index($0, "Exec=lpc ") == 1) print "Exec=" ENVIRON["EXEC_PROG"] substr($0, 9); else print }' "$src" >"$tmp"
  chmod "$mode" "$tmp"
  mv -f "$tmp" "$dest"
  echo "wrote $dest"
}

put "$here/logicpacks.desktop" "$app" 644
put "$here/nautilus/Open with LogicPacks" "$script" 755
put "$here/dolphin/logicpacks-open.desktop" "$kf6" 755
put "$here/dolphin/logicpacks-open.desktop" "$kf5" 755
if [ -n "$lpc_bin" ]; then
  if [ "$dry" = 1 ]; then echo "would write $conf"; else mkdir -p "$(dirname "$conf")"; printf '%s\n' "$lpc_bin" >"$conf"; fi
fi

if command -v update-desktop-database >/dev/null 2>&1; then run update-desktop-database "$data/applications" || true; fi
if [ -n "$prev_default" ] && [ "$prev_default" != "logicpacks.desktop" ]; then
  run xdg-mime default "$prev_default" inode/directory || true
fi
echo "Right-click a folder: Open With > LogicPacks (GNOME: Scripts > Open with LogicPacks; Dolphin: Open with LogicPacks)."
