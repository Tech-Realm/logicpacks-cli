#!/usr/bin/env bash
# lpc uninstaller for macOS and Linux. Keeps your data (vault, keys, spaces, notes, chats, settings) unless --purge.
#   bash uninstall.sh                 stop lpc, remove the lpc tool, its native parts, caches and OS integrations
#   bash uninstall.sh --purge --yes   also delete everything else in ~/.logicpacks (vault, keys, spaces, notes, chats)
#
# Steps:
#   1. stop running lpc servers (`lpc stop --all`, when lpc is on PATH).
#   2. `logicpacks uninstall --yes` (when logicpacks is installed): stops keyd and the key host, removes the keyd login
#      service, lp's MCP entries in Claude Code / Codex / OpenCode / Cursor / Gemini and the .lp-managed skills.
#      Then, whether or not that ran: a keyd still running for this LP_HOME is stopped and its login service
#      (launchd / systemd --user) removed; agent configs that still name logicpacks are listed as hints.
#   3. remove the tool install: `uv tool uninstall logicpacks` and/or `pipx uninstall logicpacks` when that tool lists
#      it (uv on PATH, in LP_HOME/uv or the installer's ~/.logicpacks/uv); Homebrew installs are only named.
#   4. remove the "# lpc (LogicPacks)" PATH lines install.sh / lp.sh added to shell rc files (a .lpc-backup is kept).
#   5. remove the OS integrations: "Open with LogicPacks" (Linux .desktop, Nautilus script, KDE service menu; macOS
#      Quick Action) and LogicPacks.app in ~/Applications or /Applications (only ours: bundle id io.logicpacks.app).
#   6. delete the program parts of ~/.logicpacks (LP_HOME): REMOVE_NAMES below (native binaries in bin/, caches, run
#      state), and the installer's own files in ~/.logicpacks when LP_HOME is elsewhere. Everything else is KEPT and
#      listed: vault, keys, spaces, notes, ws/ (workspace chats, checkpoints, keys, shares), hub/ (hub settings).
#   7. --purge: delete the whole LP_HOME folder. Needs --yes, or typing "purge" at the prompt.
# Options: --purge, --yes (no prompt, for agents), --json (one JSON summary on stdout), --dry-run, -h/--help.
# Exit codes: 0 done, 1 done with errors (listed), 2 bad option, 3 --purge without a confirm (nothing changed),
#   4 refused: HOME (or LP_HOME) empty, relative or "/".
# LPC_UNINSTALL_NO_SYSTEM=1 (tests): touch only files; no launchctl / systemctl / osascript / pbs, no /Applications.
# install.sh --uninstall is the light undo of the installer only (keeps bin/); this script is the full uninstall.
set -euo pipefail

# program parts, removed by default (a superset of lp/uninstall.py PROGRAM; tests check both lists). Never ws/ or hub/:
# they hold workspace chats, checkpoints, per-workspace keys, share state and hub settings.
REMOVE_NAMES="bin shim-bin pyshim uv ca keyd.json keyd.log keyd.out run-prefs.txt host.json skill-suggestions.json mcp.log run cache tmp lpc-install.json lpc-offered lpc-path-added.txt open-with-lpc"
# what install.sh / install.ps1 write under ~/.logicpacks even when LP_HOME is set (uv/ only with its .installed-by-lpc marker)
INSTALLER_NAMES="lpc-install.json lpc-offered lpc-path-added.txt open-with-lpc"
MARK="# lpc (LogicPacks)"

PURGE=0; YES=0; JSON=0; DRY=0; BAD=""
for a in "$@"; do
  case "$a" in
    --purge) PURGE=1 ;;
    --yes|-y) YES=1 ;;
    --json) JSON=1 ;;
    --dry-run) DRY=1 ;;
    -h|--help) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) [ -n "$BAD" ] || BAD="$a" ;;
  esac
done

say() { if [ "$JSON" = 1 ]; then printf '%s\n' "$*" >&2; else printf '%s\n' "$*"; fi; }
# JSON string body: escape \ and ", drop every control character (so any path still gives valid JSON)
jstr() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | LC_ALL=C tr -d '\001-\037\177'; }
jfail() {  # jfail <rc> <error> <message>: say it, one JSON line with --json, exit rc
  say "$3"
  if [ "$JSON" = 1 ]; then printf '{"ok": false, "error": "%s", "message": "%s"}\n' "$2" "$(jstr "$3")"; fi
  exit "$1"
}
jlist() {  # newline-separated items -> JSON array
  local first=1 out="[" x
  while IFS= read -r x; do
    [ -n "$x" ] || continue
    if [ $first = 1 ]; then first=0; else out="$out, "; fi
    out="$out\"$(jstr "$x")\""
  done <<< "${1:-}"
  printf '%s]' "$out"
}
refuse() { jfail 4 refused "refused: $*"; }

[ -z "$BAD" ] || jfail 2 bad_option "unknown option: $BAD (try --help)"

# ---------------------------------------------------------------- safety: absolute, non-root homes only
HOME_DIR="${HOME:-}"
case "$HOME_DIR" in ''|/|//) refuse "HOME is empty or / ; nothing was changed" ;; /*) ;; *) refuse "HOME is not an absolute path ($HOME_DIR)" ;; esac
HOME_DIR="${HOME_DIR%/}"
HOME_LP="$HOME_DIR/.logicpacks"       # where install.sh always writes (it ignores LP_HOME)
LPD="${LP_HOME:-$HOME_LP}"
case "$LPD" in ''|/|//) refuse "LP_HOME is empty or /" ;; /*) ;; *) refuse "LP_HOME is not an absolute path ($LPD)" ;; esac
LPD="${LPD%/}"
[ "$LPD" != "$HOME_DIR" ] || refuse "LP_HOME is your home folder itself ($LPD)"
case "$LPD" in *"/../"*|*/..|*"/./"*|*/.) refuse "LP_HOME must not contain . or .. parts ($LPD)" ;; esac

REMOVED=""; KEPT=""; ERRORS=""; PATH_DONE=""; TOOL=""; HINTS=""; STOPPED="not running"; LPCLEAN="logicpacks not found"
add() { eval "$1=\"\${$1}\${2}
\""; }

# ---------------------------------------------------------------- purge confirm (before changing anything)
if [ "$PURGE" = 1 ] && [ "$YES" != 1 ] && [ "$DRY" != 1 ]; then
  if [ -t 0 ]; then
    printf 'This deletes %s: your vault, keys, spaces, notes and chats too. Type "purge" to go ahead: ' "$LPD" >&2
    read -r ans || ans=""
    [ "$ans" = purge ] || jfail 3 confirm "not confirmed: nothing changed"
  else
    jfail 3 confirm "--purge deletes your vault, keys, spaces and notes: re-run with --purge --yes (nothing was changed)"
  fi
fi

run() {  # run or, with --dry-run, only record
  if [ "$DRY" = 1 ]; then return 0; fi
  "$@"
}
NOSYS="${LPC_UNINSTALL_NO_SYSTEM:-0}"
sysrun() { if [ "$NOSYS" = 1 ] || [ "$DRY" = 1 ]; then return 0; fi; "$@"; }   # OS service managers: never in tests
with_timeout() { if command -v timeout >/dev/null 2>&1; then timeout 120 "$@"; else "$@"; fi; }

# what exists before anything runs (logicpacks uninstall deletes some of it itself; it is still reported as removed)
PRE=""
for n in $REMOVE_NAMES; do { [ -e "$LPD/$n" ] || [ -L "$LPD/$n" ]; } && add PRE "$LPD/$n"; done

# uv, found now: logicpacks uninstall (step 2) deletes LP_HOME/uv, so a uv living there is copied aside first
UV=""
if command -v uv >/dev/null 2>&1; then UV="$(command -v uv)"
elif [ -x "$LPD/uv/uv" ]; then UV="$LPD/uv/uv"
elif [ -x "$HOME_LP/uv/uv" ]; then UV="$HOME_LP/uv/uv"; fi
UVTMP=""
cleanup_uvtmp() { if [ -n "$UVTMP" ] && [ -d "$UVTMP" ]; then rm -rf -- "$UVTMP"; fi; }
trap cleanup_uvtmp EXIT
if [ "$DRY" != 1 ] && [ -n "$UV" ]; then
  case "$UV" in "$LPD"/*|"$HOME_LP"/*)
    UVTMP="$(mktemp -d "${TMPDIR:-/tmp}/lpc-uninstall.XXXXXX")"
    cp -p "$UV" "$UVTMP/uv" && UV="$UVTMP/uv" ;;
  esac
fi

# ---------------------------------------------------------------- 1. stop servers
LPC_BIN="$(command -v lpc 2>/dev/null || true)"
if [ -n "$LPC_BIN" ]; then
  if [ "$DRY" = 1 ]; then STOPPED="would run lpc stop --all"
  elif with_timeout "$LPC_BIN" stop --all --json </dev/null >/dev/null 2>&1; then STOPPED="stopped (lpc stop --all)"
  else STOPPED="lpc stop --all failed (continuing)"; fi
fi

# ---------------------------------------------------------------- 2. lp's own cleanup: keyd, login service, MCP entries, skills
LP_BIN="$(command -v logicpacks 2>/dev/null || true)"
if [ -z "$LP_BIN" ] && [ -n "$LPC_BIN" ] && [ -x "$(dirname "$LPC_BIN")/logicpacks" ]; then LP_BIN="$(dirname "$LPC_BIN")/logicpacks"; fi
if [ -n "$LP_BIN" ]; then
  if [ "$DRY" = 1 ]; then LPCLEAN="would run logicpacks uninstall --yes"
  elif with_timeout env LP_HOME="$LPD" "$LP_BIN" uninstall --yes </dev/null >/dev/null 2>&1; then LPCLEAN="done (logicpacks uninstall --yes)"
  else LPCLEAN="logicpacks uninstall failed (continuing)"; add ERRORS "logicpacks uninstall --yes failed; the steps below still ran"; fi
fi

# a keyd still running for this LP_HOME: stop it (only a process whose command line says keyd)
if [ -f "$LPD/keyd.json" ]; then
  kpid="$(sed -n 's/.*"pid"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' "$LPD/keyd.json" | head -n 1)"
  if [ -n "$kpid" ] && [ "$kpid" -gt 1 ] && ps -p "$kpid" -o command= 2>/dev/null | grep -q keyd; then
    if run kill "$kpid" 2>/dev/null; then STOPPED="$STOPPED; keyd stopped (pid $kpid)"; fi
  fi
fi

# the keyd login service (names as lp/keyd.py service_names: plain for ~/.logicpacks, else tagged by sha256(LP_HOME))
KTAG=""
LPD_REAL="$LPD"; [ -d "$LPD" ] && LPD_REAL="$(cd "$LPD" && pwd -P)"
HOME_LP_REAL="$HOME_LP"; [ -d "$HOME_LP" ] && HOME_LP_REAL="$(cd "$HOME_LP" && pwd -P)"
if [ "$LPD_REAL" != "$HOME_LP_REAL" ]; then
  if command -v sha256sum >/dev/null 2>&1; then KTAG="$(printf '%s' "$LPD_REAL" | sha256sum | cut -c1-10)"
  elif command -v shasum >/dev/null 2>&1; then KTAG="$(printf '%s' "$LPD_REAL" | shasum -a 256 | cut -c1-10)"; fi
fi
if [ -n "$KTAG" ]; then LABEL="io.logicpacks.keyd.$KTAG"; UNIT="lp-keyd-$KTAG"; else LABEL="io.logicpacks.keyd"; UNIT="lp-keyd"; fi
PLIST="$HOME_DIR/Library/LaunchAgents/$LABEL.plist"
SUNIT="$HOME_DIR/.config/systemd/user/$UNIT.service"
if [ -f "$PLIST" ]; then
  command -v launchctl >/dev/null 2>&1 && sysrun launchctl unload -w "$PLIST" >/dev/null 2>&1 || true
  if run rm -f -- "$PLIST"; then add REMOVED "$PLIST"; else add ERRORS "could not delete $PLIST"; fi
fi
if [ -f "$SUNIT" ]; then
  command -v systemctl >/dev/null 2>&1 && sysrun systemctl --user disable --now "$UNIT" >/dev/null 2>&1 || true
  if run rm -f -- "$SUNIT"; then add REMOVED "$SUNIT"; else add ERRORS "could not delete $SUNIT"; fi
fi
# agent configs that still name the logicpacks MCP server (lp edits them; without lp we only point at them)
for f in "$HOME_DIR/.codex/config.toml" "$HOME_DIR/.config/opencode/opencode.json" "$HOME_DIR/.cursor/mcp.json" "$HOME_DIR/.gemini/settings.json" "$HOME_DIR/.claude.json"; do
  if [ -f "$f" ] && grep -q '"logicpacks"\|mcp_servers\.logicpacks' "$f" 2>/dev/null; then
    if [ "$DRY" = 1 ] && [ -n "$LP_BIN" ]; then continue; fi   # logicpacks uninstall would handle it
    add HINTS "remove the logicpacks MCP entry from $f"
  fi
done

# ---------------------------------------------------------------- 3. the tool install
has_logicpacks() {  # read the whole list first: `cmd | grep -q` under pipefail fails when grep exits early (SIGPIPE)
  local listing
  listing="$("$@" 2>/dev/null || true)"
  grep -q '^logicpacks ' <<< "$listing"
}
if [ -n "$UV" ] && has_logicpacks "$UV" tool list; then
  if run "$UV" tool uninstall logicpacks >/dev/null 2>&1; then add TOOL "uv"; else add ERRORS "uv tool uninstall logicpacks failed"; fi
fi
if command -v pipx >/dev/null 2>&1 && has_logicpacks pipx list --short; then
  if run pipx uninstall logicpacks >/dev/null 2>&1; then add TOOL "pipx"; else add ERRORS "pipx uninstall logicpacks failed"; fi
fi
if command -v brew >/dev/null 2>&1; then
  for f in lpc logicpacks; do
    if brew list --formula "$f" >/dev/null 2>&1; then add HINTS "brew uninstall $f"; fi
  done
  if brew list --cask logicpacks >/dev/null 2>&1; then add HINTS "brew uninstall --cask logicpacks"; fi
fi

# ---------------------------------------------------------------- 4. PATH lines in shell rc files
for rc in "$HOME_DIR/.zshrc" "$HOME_DIR/.bashrc" "$HOME_DIR/.bash_profile" "$HOME_DIR/.profile"; do
  [ -f "$rc" ] || continue
  grep -qF "$MARK" "$rc" || continue
  if [ "$DRY" != 1 ]; then
    cp -p "$rc" "$rc.lpc-backup"
    { grep -vF "$MARK" "$rc" || true; } > "$rc.lpc-tmp"
    cat "$rc.lpc-tmp" > "$rc"
    rm -f -- "$rc.lpc-tmp"
  fi
  add PATH_DONE "$rc"
done
FISH="$HOME_DIR/.config/fish/conf.d/lpc.fish"
if [ -f "$FISH" ] && grep -qF "$MARK" "$FISH"; then run rm -f -- "$FISH"; add PATH_DONE "$FISH"; fi

# ---------------------------------------------------------------- 5. OS integrations ("Open with LogicPacks", LogicPacks.app)
del_exact() {  # delete one exact absolute path outside LP_HOME that we know is ours
  local p="$1"
  [ -e "$p" ] || [ -L "$p" ] || return 0
  if run rm -rf -- "$p"; then add REMOVED "$p"; else add ERRORS "could not delete $p"; fi
}
DATA_DIR="${XDG_DATA_HOME:-$HOME_DIR/.local/share}"
case "$DATA_DIR" in /?*) ;; *) DATA_DIR="$HOME_DIR/.local/share" ;; esac
INTEG=0
for f in "$DATA_DIR/applications/logicpacks.desktop" "$DATA_DIR/nautilus/scripts/Open with LogicPacks" \
         "$DATA_DIR/kio/servicemenus/logicpacks-open.desktop" "$DATA_DIR/kservices5/ServiceMenus/logicpacks-open.desktop"; do
  if [ -f "$f" ] && grep -qi 'logicpacks\|lpc' "$f" 2>/dev/null; then del_exact "$f"; INTEG=1; fi
done
if [ "$INTEG" = 1 ] && command -v update-desktop-database >/dev/null 2>&1 && [ -d "$DATA_DIR/applications" ]; then
  sysrun update-desktop-database "$DATA_DIR/applications" >/dev/null 2>&1 || true
fi
QA="$HOME_DIR/Library/Services/Open with LogicPacks.workflow"
if [ -d "$QA" ]; then
  del_exact "$QA"
  { [ -x /System/Library/CoreServices/pbs ] && sysrun /System/Library/CoreServices/pbs -update >/dev/null 2>&1; } || true
fi
is_our_app() {  # LogicPacks.app with bundle id io.logicpacks.app (xml Info.plist, or plutil when present)
  local plist="$1/Contents/Info.plist" id=""
  [ -f "$plist" ] || return 1
  if command -v plutil >/dev/null 2>&1; then id="$(plutil -extract CFBundleIdentifier raw -o - "$plist" 2>/dev/null || true)"; fi
  if [ -z "$id" ]; then id="$(grep -A1 '<key>CFBundleIdentifier</key>' "$plist" 2>/dev/null | sed -n 's/.*<string>\(.*\)<\/string>.*/\1/p' | head -n 1)"; fi
  [ "$id" = io.logicpacks.app ]
}
APPS=("$HOME_DIR/Applications/LogicPacks.app"); [ "$NOSYS" = 1 ] || APPS+=("/Applications/LogicPacks.app")
for app in "${APPS[@]}"; do
  is_our_app "$app" || continue
  if [ "$app" = /Applications/LogicPacks.app ] && command -v brew >/dev/null 2>&1 && brew list --cask logicpacks >/dev/null 2>&1; then continue; fi
  if [ -w "$(dirname "$app")" ]; then
    { command -v osascript >/dev/null 2>&1 && sysrun osascript -e 'tell application id "io.logicpacks.app" to quit' >/dev/null 2>&1; } || true
    del_exact "$app"
  else add HINTS "delete $app (no write access to $(dirname "$app"))"; fi
done

# ---------------------------------------------------------------- 6. program parts and caches (never ws/ or hub/)
del() {  # delete one exact absolute path under LP_HOME or the installer's ~/.logicpacks
  local p="$1"
  case "$p" in "$LPD"/?*|"$HOME_LP"/?*) ;; *) add ERRORS "skipped unsafe path $p"; return 0 ;; esac
  if [ ! -e "$p" ] && [ ! -L "$p" ]; then
    case "
$PRE" in *"
$p
"*) add REMOVED "$p" ;; esac   # logicpacks uninstall already deleted it
    return 0
  fi
  if run rm -rf -- "$p"; then add REMOVED "$p"; else add ERRORS "could not delete $p"; fi
}
if [ -d "$LPD" ]; then
  for n in $REMOVE_NAMES; do del "$LPD/$n"; done
fi
if [ "$LPD" != "$HOME_LP" ] && [ -d "$HOME_LP" ]; then
  for n in $INSTALLER_NAMES; do del "$HOME_LP/$n"; done
  [ -f "$HOME_LP/uv/.installed-by-lpc" ] && del "$HOME_LP/uv"
fi

# ---------------------------------------------------------------- 7. --purge, or list what stays
if [ -d "$LPD" ]; then
  if [ "$PURGE" = 1 ]; then
    if run rm -rf -- "$LPD"; then add REMOVED "$LPD"; else add ERRORS "could not delete $LPD"; fi
  else
    for p in "$LPD"/* "$LPD"/.[!.]* "$LPD"/..?*; do
      [ -e "$p" ] || [ -L "$p" ] || continue
      case "
$REMOVED" in *"
$p
"*) continue ;; esac
      add KEPT "$p"
    done
  fi
fi

# ---------------------------------------------------------------- summary
RC=0; [ -z "$ERRORS" ] || RC=1
if [ "$JSON" = 1 ]; then
  printf '{"ok": %s, "purge": %s, "dry_run": %s, "lp_home": "%s", "stopped": "%s", "lp_cleanup": "%s", "tool_removed": %s, "hints": %s, "path_cleaned": %s, "removed": %s, "kept": %s, "errors": %s}\n' \
    "$([ $RC = 0 ] && echo true || echo false)" "$([ $PURGE = 1 ] && echo true || echo false)" "$([ $DRY = 1 ] && echo true || echo false)" \
    "$(jstr "$LPD")" "$(jstr "$STOPPED")" "$(jstr "$LPCLEAN")" "$(jlist "$TOOL")" "$(jlist "$HINTS")" "$(jlist "$PATH_DONE")" "$(jlist "$REMOVED")" "$(jlist "$KEPT")" "$(jlist "$ERRORS")"
  exit $RC
fi
pre=""; [ "$DRY" = 1 ] && pre="(dry run, nothing changed) "
say "${pre}lpc servers: $STOPPED"
say "${pre}lp cleanup (keyd, MCP entries, skills): $LPCLEAN"
if [ -n "$TOOL" ]; then say "${pre}removed the logicpacks tool via: $(printf '%s' "$TOOL" | tr '\n' ' ')"; else say "no uv/pipx install of logicpacks found"; fi
while IFS= read -r x; do [ -n "$x" ] && say "run yourself: $x"; done <<< "$HINTS"
while IFS= read -r x; do [ -n "$x" ] && say "${pre}removed the lpc PATH line from $x"; done <<< "$PATH_DONE"
while IFS= read -r x; do [ -n "$x" ] && say "${pre}deleted $x"; done <<< "$REMOVED"
if [ -n "$KEPT" ]; then
  say "kept (your data; --purge --yes deletes it):"
  while IFS= read -r x; do [ -n "$x" ] && say "  $x"; done <<< "$KEPT"
fi
while IFS= read -r x; do [ -n "$x" ] && say "error: $x"; done <<< "$ERRORS"
exit $RC
