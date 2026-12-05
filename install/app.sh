#!/bin/bash
# Installs the LogicPacks app for Mac (menu bar app: your spaces, packs, keys and notes), no sudo:
#   curl -fsSL https://logicpacks.io/app.sh | bash
# With Homebrew: brew install --cask tech-realm/tap/logicpacks. Without it: downloads the DMG, checks
# its SHA-256, copies LogicPacks.app to /Applications (or ~/Applications when /Applications is not
# writable). The quarantine flag is kept, so macOS checks the signature as usual.
# Options (environment):
#   LOGICPACKS_DMG_URL=<url>   DMG to install (its checksum is read from <url>.sha256)
#   LOGICPACKS_APP_DIR=<dir>   install folder
#   LOGICPACKS_NO_OPEN=1       do not open the app afterwards
#   LOGICPACKS_NO_BREW=1       do not use Homebrew even when it is installed
set -euo pipefail

say() { printf '%s\n' "$*"; }
fail() { printf 'LogicPacks app install: %s\n' "$*" >&2; exit 1; }
[ "$(uname -s)" = "Darwin" ] || fail "the LogicPacks app is for macOS. On Linux and Windows lp alone is enough."

OURS=io.logicpacks.app
bundle_id() { /usr/bin/defaults read "$1/Contents/Info" CFBundleIdentifier 2>/dev/null || true; }

# The earlier LogicPacks workspace app (io.logicpacks.desktop) has the same file name. Never replace it.
DEST="${LOGICPACKS_APP_DIR:-}"
if [ -z "$DEST" ]; then
  if [ -d /Applications/LogicPacks.app ] && [ "$(bundle_id /Applications/LogicPacks.app)" != "$OURS" ]; then
    DEST="$HOME/Applications"
    say "/Applications/LogicPacks.app is a different app ($(bundle_id /Applications/LogicPacks.app)): leaving it alone, installing to ~/Applications."
  elif [ -d "$HOME/Applications/LogicPacks.app" ] && [ ! -d /Applications/LogicPacks.app ]; then DEST="$HOME/Applications"
  elif [ -w /Applications ]; then DEST=/Applications
  else DEST="$HOME/Applications"; fi
fi
APP="$DEST/LogicPacks.app"
if [ -d "$APP" ] && [ "$(bundle_id "$APP")" != "$OURS" ]; then fail "$APP is a different app ($(bundle_id "$APP")); not replacing it. Set LOGICPACKS_APP_DIR to another folder."; fi

open_app() {
  if [ "${LOGICPACKS_NO_OPEN:-}" = "1" ]; then say "Not opening it (LOGICPACKS_NO_OPEN=1)."; else open "$1" || true; fi
}

if [ -z "${LOGICPACKS_DMG_URL:-}" ] && [ "${LOGICPACKS_NO_BREW:-}" != "1" ] && [ "$DEST" = /Applications ] && command -v brew >/dev/null 2>&1; then
  say "Installing with Homebrew: brew install --cask tech-realm/tap/logicpacks"
  brew tap tech-realm/tap >/dev/null 2>&1 || true
  brew trust tech-realm/tap >/dev/null 2>&1 || true   # newer Homebrew asks to trust non-official taps
  if brew install --cask tech-realm/tap/logicpacks || brew upgrade --cask tech-realm/tap/logicpacks; then
    say "Installed /Applications/LogicPacks.app"
    open_app /Applications/LogicPacks.app
    exit 0
  fi
  say "Homebrew did not install it; downloading the DMG instead."
fi

URL="${LOGICPACKS_DMG_URL:-https://downloads.logicpacks.io/app/LogicPacks.dmg}"
WORK="$(mktemp -d)"; MOUNT="$WORK/mount"
cleanup() { [ -d "$MOUNT" ] && hdiutil detach -quiet "$MOUNT" >/dev/null 2>&1 || true; rm -rf "$WORK"; }
trap cleanup EXIT

say "Downloading $URL"
curl -fL --progress-bar "$URL" -o "$WORK/LogicPacks.dmg" || fail "download failed."
curl -fsSL "$URL.sha256" -o "$WORK/sha" || fail "could not download the checksum ($URL.sha256)."
WANT="$(awk '{print $1; exit}' "$WORK/sha")"
GOT="$(shasum -a 256 "$WORK/LogicPacks.dmg" | awk '{print $1}')"
[ -n "$WANT" ] && [ "$WANT" = "$GOT" ] || fail "checksum mismatch (expected $WANT, got $GOT). Nothing was installed."
say "Checksum OK."

mkdir -p "$MOUNT"
hdiutil attach -quiet -nobrowse -readonly -mountpoint "$MOUNT" "$WORK/LogicPacks.dmg" || fail "could not open the disk image."
[ -d "$MOUNT/LogicPacks.app" ] || fail "the disk image has no LogicPacks.app."
[ "$(bundle_id "$MOUNT/LogicPacks.app")" = "$OURS" ] || fail "the disk image holds an unexpected app ($(bundle_id "$MOUNT/LogicPacks.app"))."
codesign --verify --deep --strict "$MOUNT/LogicPacks.app" 2>/dev/null || fail "the app's code signature does not verify. Nothing was installed."

mkdir -p "$DEST"
osascript -e 'tell application id "io.logicpacks.app" to quit' >/dev/null 2>&1 || true
rm -rf "$APP.new"; ditto "$MOUNT/LogicPacks.app" "$APP.new"
rm -rf "$APP"; mv "$APP.new" "$APP"
say "Installed $APP ($(/usr/bin/defaults read "$APP/Contents/Info" CFBundleShortVersionString 2>/dev/null))"
spctl --assess --type execute "$APP" >/dev/null 2>&1 && say "Gatekeeper: accepted." \
  || say "Gatekeeper: this build is signed but not notarized yet; macOS may ask you to confirm the first open (System Settings > Privacy & Security > Open Anyway)."
open_app "$APP"
