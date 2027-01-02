#!/bin/bash
# Body of the "Open with LogicPacks" Quick Action (Run Shell Script, bash, input as arguments).
# The same text is embedded as COMMAND_STRING in "Open with LogicPacks.workflow/Contents/document.wflow";
# tests/test_os_integrations.py checks the two are identical.
# Finder gives the selected folders as arguments. A selected file opens its folder.
# Services run with a bare PATH, so lpc is looked up in the usual install places. /usr/sbin/lpc is the
# system printer tool with the same name: never use it.
lpc_bin=""
conf="$HOME/.logicpacks/open-with-lpc"
if [ -f "$conf" ]; then
  c="$(head -n 1 "$conf")"
  [ -x "$c" ] && lpc_bin="$c"
fi
if [ -z "$lpc_bin" ]; then
  cands=("$HOME/.local/bin/lpc" /opt/homebrew/bin/lpc /usr/local/bin/lpc "$HOME"/Library/Python/*/bin/lpc)
  IFS=: read -r -a pdirs <<<"$PATH"
  for d in "${pdirs[@]}"; do [ -n "$d" ] && cands+=("$d/lpc"); done
  for c in "${cands[@]}"; do
    case "$c" in /usr/sbin/*|/sbin/*) continue ;; esac
    if [ -x "$c" ] && [ ! -d "$c" ]; then lpc_bin="$c"; break; fi
  done
fi
if [ -z "$lpc_bin" ]; then
  osascript -e 'display alert "LogicPacks" message "lpc was not found. Install it with: pip install logicpacks"' >/dev/null 2>&1
  exit 1
fi
mkdir -p "$HOME/.logicpacks"
log="$HOME/.logicpacks/open-with.log"
rc=0
for f in "$@"; do
  [ -d "$f" ] || f="$(dirname "$f")"
  if ! "$lpc_bin" "$f" >>"$log" 2>&1; then
    rc=1
    osascript -e 'on run argv' -e 'display alert "LogicPacks" message ("lpc could not open " & item 1 of argv & ". Details: ~/.logicpacks/open-with.log")' -e 'end run' "$f" >/dev/null 2>&1
  fi
done
exit $rc
