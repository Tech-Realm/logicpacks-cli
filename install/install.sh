#!/bin/sh
# lpc installer for macOS and Linux. No sudo, no account, no API key.
#   curl -fsSL https://logicpacks.io/install.sh | sh                     install or update lpc
#   curl -fsSL https://logicpacks.io/install.sh | sh -s -- --uninstall   remove it again
#
# What it does (re-running it is safe: it skips what is already there and updates the rest):
#   1. uv: uses the uv already on your PATH. If there is none it downloads uv (astral.sh, pinned version below)
#      from its GitHub release, checks the SHA-256 written in this file and puts it in ~/.logicpacks/uv
#      (your PATH and shell files are not touched for uv).
#   2. `uv tool install logicpacks==<pinned version>`: the logicpacks package from PyPI in its own environment, on a
#      Python 3.12 that uv manages (no system Python needed). uv checks every file against the hashes PyPI lists.
#      This gives you `lpc` (and `logicpacks`).
#   3. makes sure uv's tool folder (`uv tool dir --bin`, usually ~/.local/bin) is on your PATH: if it is not, adds
#      one line marked "# lpc (LogicPacks)" to your shell rc files.
#   4. `lpc update`: downloads the native parts lpc runs (the workspace server and Creative Studio) for this
#      computer from the LogicPacks GitHub releases, each checked against its SHA-256, into ~/.logicpacks/bin.
#   5. prints the next step: `lpc .` in your project folder (and `lpc login`, optional).
#
# Options: --uninstall, --no-fetch (skip step 4), --no-modify-path (skip step 3), --version X.Y.Z, -h/--help.
# Environment: LPC_VERSION=X.Y.Z, LPC_NO_MODIFY_PATH=1, LPC_NO_FETCH=1, LPC_SPEC=<requirement or wheel path>
#   (advanced/testing: what uv installs instead of logicpacks==LPC_VERSION), LPC_PYTHON=<version or path> (default 3.12).
# Undo by hand: uv tool uninstall logicpacks; delete the "# lpc (LogicPacks)" lines from your shell rc files;
#   rm -rf ~/.logicpacks/uv (only if this script put uv there). Your keys and settings in ~/.logicpacks stay
#   until you delete that folder yourself.
# The older `lp` start flow is still here: `sh -s -- github.com/owner/repo` (or --start) runs https://logicpacks.io/lp.sh.
set -eu

LPC_VERSION_PIN="1.1.2"   # the logicpacks release this installer installs (bumped at each release)
UV_VERSION="0.14.0"       # uv used when none is installed; SHA-256 from its GitHub release
SITE="${LOGICPACKS_SITE:-https://logicpacks.io}"
LP_DIR="$HOME/.logicpacks"
MARK="# lpc (LogicPacks)"

say() { printf '%s\n' "$*"; }
warn() { printf 'lpc install: %s\n' "$*" >&2; }

# >>> lpc-clash-check (copied from install/distros/clash-check.sh by install/distros/meta.py; edit it there)
lpc_clash_check() {
    # lpc_clash_check [PATHLIST]: walk PATHLIST (default $PATH) in order and find the first executable lpc.
    # Sets LPC_CLASH_FIRST (that file, or empty) and LPC_CLASH_OTHERS (non-LogicPacks lpc files, space separated).
    # Returns 0 when the first lpc is LogicPacks, 1 when another lpc comes first, 2 when there is no lpc at all.
    LPC_CLASH_FIRST=""
    LPC_CLASH_OTHERS=""
    _lcc_rc=2
    _lcc_seen=" "
    _lcc_rest="${1-$PATH}:"
    while [ -n "$_lcc_rest" ]; do
        _lcc_d=${_lcc_rest%%:*}
        _lcc_rest=${_lcc_rest#*:}
        [ -n "$_lcc_d" ] || continue
        _lcc_f="${_lcc_d%/}/lpc"
        if [ ! -f "$_lcc_f" ] || [ ! -x "$_lcc_f" ]; then continue; fi
        _lcc_r=$(readlink -f "$_lcc_f" 2>/dev/null) || _lcc_r=""
        [ -n "$_lcc_r" ] || _lcc_r=$_lcc_f
        case "$_lcc_seen" in *" $_lcc_r "*) continue ;; esac
        _lcc_seen="$_lcc_seen$_lcc_r "
        if grep -qiE 'logicpacks|lp[.]lpc[.]main' "$_lcc_r" 2>/dev/null; then
            [ -n "$LPC_CLASH_FIRST" ] || { LPC_CLASH_FIRST=$_lcc_f; _lcc_rc=0; }
        else
            LPC_CLASH_OTHERS="$LPC_CLASH_OTHERS${LPC_CLASH_OTHERS:+ }$_lcc_f"
            [ -n "$LPC_CLASH_FIRST" ] || { LPC_CLASH_FIRST=$_lcc_f; _lcc_rc=1; }
        fi
    done
    return $_lcc_rc
}
# <<< lpc-clash-check
fail() { printf 'lpc install: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

VERSION="${LPC_VERSION:-$LPC_VERSION_PIN}"
NO_PATH="${LPC_NO_MODIFY_PATH:-}"
NO_FETCH="${LPC_NO_FETCH:-}"
UNINSTALL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) UNINSTALL=1 ;;
    --no-fetch) NO_FETCH=1 ;;
    --no-modify-path) NO_PATH=1 ;;
    --version) VERSION="${2:-}"; [ -n "$VERSION" ] || fail "--version needs a value, e.g. --version $LPC_VERSION_PIN"; shift ;;
    --version=*) VERSION="${1#--version=}" ;;
    -h|--help) sed -n '2,26p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true
               say "Usage: curl -fsSL $SITE/install.sh | sh [-s -- --uninstall|--no-fetch|--no-modify-path|--version X.Y.Z]"; exit 0 ;;
    --start|--agent|--model|--run|-y|--yes|github.com/*|https://github.com/*|*/*)
      # the lp start flow (repo + AI agent) lives in lp.sh: hand the same arguments over
      say "Starting the lp start flow ($SITE/lp.sh)..."
      have curl || fail "curl is required."
      curl -fsSL "$SITE/lp.sh" -o "${TMPDIR:-/tmp}/lp-start.$$.sh" || fail "could not download $SITE/lp.sh"
      set +e; sh "${TMPDIR:-/tmp}/lp-start.$$.sh" "$@"; rc=$?; rm -f "${TMPDIR:-/tmp}/lp-start.$$.sh"; exit $rc ;;
    *) fail "unknown option: $1 (try --help)" ;;
  esac
  shift
done
case "$VERSION" in *[!0-9A-Za-z.+-]*|'') fail "not a version: $VERSION" ;; esac

OS="$(uname -s)"
case "$OS" in Darwin|Linux) ;; *) fail "this installer is for macOS and Linux. On Windows (PowerShell): irm $SITE/install.ps1 | iex" ;; esac
[ "$(id -u)" = 0 ] && [ -z "${LPC_ALLOW_ROOT:-}" ] && warn "running as root: lpc goes into $HOME. Run it as your normal user unless that is what you want."

# ---------------------------------------------------------------- helpers
fetch() {  # fetch URL FILE
  if have curl; then curl -fsSL --retry 2 --connect-timeout 20 "$1" -o "$2"
  elif have wget; then wget -q -O "$2" "$1"
  else fail "curl or wget is required."; fi
}
sha256() {
  if have sha256sum; then sha256sum "$1" | awk '{print $1}'
  elif have shasum; then shasum -a 256 "$1" | awk '{print $1}'
  elif have openssl; then openssl dgst -sha256 "$1" | awk '{print $NF}'
  else fail "no SHA-256 tool found (sha256sum, shasum or openssl)."; fi
}
rc_files() {  # the shell rc files this script may edit (and clean up on --uninstall)
  for rc in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.profile"; do
    case "$rc" in
      */.zshrc) [ "$OS" = Darwin ] || [ -f "$rc" ] || continue ;;
      */.bashrc) [ "$OS" = Linux ] || [ -f "$rc" ] || continue ;;
      */.bash_profile) [ -f "$rc" ] || continue ;;
    esac
    echo "$rc"
  done
}
FISH_FILE="$HOME/.config/fish/conf.d/lpc.fish"

uv_target() {
  m="$(uname -m)"
  case "$m" in
    arm64|aarch64) arch=aarch64 ;;
    x86_64|amd64)
      arch=x86_64
      # an x86 shell on Apple silicon (Rosetta): use the native build
      [ "$OS" = Darwin ] && [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" = 1 ] && arch=aarch64 ;;
    *) fail "unsupported CPU: $m (lpc runs on x86_64 and arm64)" ;;
  esac
  if [ "$OS" = Darwin ]; then echo "$arch-apple-darwin"; else echo "$arch-unknown-linux-musl"; fi  # musl builds are static: glibc and Alpine alike
}
uv_sha() {
  case "$1" in
    aarch64-apple-darwin) echo 9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1 ;;
    x86_64-apple-darwin) echo 07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45 ;;
    x86_64-unknown-linux-musl) echo faea6f7a44be208b108a0356a889cad02491e558920276c8622cf8c9d2caca08 ;;
    aarch64-unknown-linux-musl) echo b2e6fd5c9810c7a510850c23d53b673c46c38cbdf88c20c20a4e2f2fcc6c699c ;;
    *) return 1 ;;
  esac
}
find_uv() {  # prints the uv to use, or nothing
  if [ -x "$LP_DIR/uv/uv" ]; then echo "$LP_DIR/uv/uv"; return 0; fi
  if have uv && uv tool --help >/dev/null 2>&1; then command -v uv; return 0; fi
  return 1
}

# ---------------------------------------------------------------- uninstall
if [ -n "$UNINSTALL" ]; then
  UV="$(find_uv || true)"
  UVPY=""; UVCACHE=""
  [ -n "$UV" ] && UVPY="$("$UV" python dir 2>/dev/null || true)" && UVCACHE="$("$UV" cache dir 2>/dev/null || true)"
  if [ -n "$UV" ] && "$UV" tool list 2>/dev/null | grep -q '^logicpacks '; then
    "$UV" tool uninstall logicpacks && say "Removed the logicpacks tool (lpc, logicpacks)."
  else say "lpc is not installed with uv: nothing to remove there."; fi
  for rc in $(rc_files) "$HOME/.zshrc" "$HOME/.bashrc"; do
    # shellcheck disable=SC2015
    [ -f "$rc" ] && grep -qF "$MARK" "$rc" || continue
    { grep -vF "$MARK" "$rc" || true; } > "$rc.lpc-tmp"; cat "$rc.lpc-tmp" > "$rc"; rm -f "$rc.lpc-tmp"
    say "Removed the lpc PATH line from $rc"
  done
  [ -f "$FISH_FILE" ] && grep -qF "$MARK" "$FISH_FILE" && rm -f "$FISH_FILE" && say "Removed $FISH_FILE"
  if [ -f "$LP_DIR/uv/.installed-by-lpc" ]; then
    rm -f "$LP_DIR/uv/uv" "$LP_DIR/uv/uvx" "$LP_DIR/uv/.installed-by-lpc"; rmdir "$LP_DIR/uv" 2>/dev/null || true
    say "Removed the uv this installer put in $LP_DIR/uv"
  fi
  rm -f "$LP_DIR/lpc-install.json"
  [ -n "$UVPY" ] && say "Not removed (other tools that use uv may need them): uv's Python builds in $UVPY and its cache in $UVCACHE."
  say "Done. Kept: $LP_DIR (your keys, settings and the downloaded native parts in $LP_DIR/bin). Delete that folder to remove them too."
  exit 0
fi

# ---------------------------------------------------------------- 1. uv
WORK="$(mktemp -d 2>/dev/null || mktemp -d -t lpc)"
trap 'rm -rf "$WORK"' EXIT INT TERM
UV="$(find_uv || true)"
if [ -n "$UV" ]; then
  say "uv: $UV ($("$UV" --version 2>/dev/null || echo '?'))"
else
  T="$(uv_target)"
  SUM="$(uv_sha "$T")" || fail "no uv build pinned for $T"
  BASE="${LPC_UV_BASE:-https://github.com/astral-sh/uv/releases/download}"
  say "Installing uv $UV_VERSION into $LP_DIR/uv (from $BASE/$UV_VERSION)..."
  fetch "$BASE/$UV_VERSION/uv-$T.tar.gz" "$WORK/uv.tar.gz" || fail "could not download uv ($BASE/$UV_VERSION/uv-$T.tar.gz)."
  GOT="$(sha256 "$WORK/uv.tar.gz")"
  [ "$GOT" = "$SUM" ] || fail "uv checksum mismatch (expected $SUM, got $GOT). Nothing was installed."
  say "uv checksum OK."
  tar -xzf "$WORK/uv.tar.gz" -C "$WORK" || fail "could not unpack uv."
  mkdir -p "$LP_DIR/uv"
  for b in uv uvx; do
    [ -f "$WORK/uv-$T/$b" ] || fail "the uv archive has no $b."
    cp "$WORK/uv-$T/$b" "$LP_DIR/uv/$b.new" && chmod 755 "$LP_DIR/uv/$b.new" && mv -f "$LP_DIR/uv/$b.new" "$LP_DIR/uv/$b"
  done
  : > "$LP_DIR/uv/.installed-by-lpc"
  UV="$LP_DIR/uv/uv"
  "$UV" --version >/dev/null 2>&1 || fail "uv was installed but does not run: $UV --version"
fi

# ---------------------------------------------------------------- 2. logicpacks (lpc)
SPEC="${LPC_SPEC:-logicpacks==$VERSION}"
PY="${LPC_PYTHON:-3.12}"
say "Installing $SPEC with uv (Python $PY)..."
HAD=""; "$UV" tool list 2>/dev/null | grep -q '^logicpacks ' && HAD=1
# only-managed: uv's own Python build (checked by uv), never a system stub such as macOS's /usr/bin/python3
if ! UV_PYTHON_PREFERENCE=only-managed "$UV" tool install --python "$PY" "$SPEC"; then
  fail "uv could not install $SPEC (see above). If another \`logicpacks\` or \`lpc\` is in the way, remove it (pipx uninstall logicpacks) and run this again."
fi
BIN="$("$UV" tool dir --bin 2>/dev/null)" || fail "uv tool dir --bin failed."
LPC="$BIN/lpc"
if [ ! -x "$LPC" ]; then
  if [ -z "$HAD" ]; then "$UV" tool uninstall logicpacks >/dev/null 2>&1 || true; fi   # leave nothing half-done behind
  fail "$SPEC has no lpc command ($LPC). Pick a newer version: --version X.Y.Z"
fi
LPC_V="$("$LPC" --version 2>/dev/null)" || fail "lpc was installed but does not run: $LPC --version"
say "Installed: $LPC_V at $LPC"

# ---------------------------------------------------------------- 3. PATH
NEW_SHELL=""
case ":$PATH:" in *":$BIN:"*) ;; *)
  case "$BIN" in "$HOME"/*) SHOWN="\$HOME/${BIN#"$HOME"/}" ;; *) SHOWN="$BIN" ;; esac
  if [ -n "$NO_PATH" ]; then
    say "Not changing your shell files (--no-modify-path). Add this yourself: export PATH=\"$SHOWN:\$PATH\""
  else
    LINE="export PATH=\"$SHOWN:\$PATH\"  $MARK"
    for rc in $(rc_files); do
      if ! grep -qF "$MARK" "$rc" 2>/dev/null; then printf '\n%s\n' "$LINE" >> "$rc"; say "Added $SHOWN to PATH in $rc"; fi
    done
    if [ -d "$HOME/.config/fish" ] && [ ! -f "$FISH_FILE" ]; then
      mkdir -p "$HOME/.config/fish/conf.d"
      printf '%s\nfish_add_path -g "%s"\n' "$MARK" "$BIN" > "$FISH_FILE"; say "Added $SHOWN to PATH in $FISH_FILE"
    fi
  fi
  NEW_SHELL=1 ;;
esac

# another program called lpc (the CUPS printer tool: /usr/sbin/lpc on macOS and Debian/Ubuntu, /usr/bin/lpc on Arch and
# Fedora) may come before $BIN on PATH; then typing lpc runs the printer tool. Say so plainly (docs/lpc/name-clash.md).
CPATH="$PATH"; [ -n "$NEW_SHELL" ] && [ -z "$NO_PATH" ] && CPATH="$BIN:$PATH"
CLASH=0; lpc_clash_check "$CPATH" || CLASH=$?
if [ "$CLASH" = 1 ]; then
  case "$BIN" in "$HOME"/*) SHOWN="\$HOME/${BIN#"$HOME"/}" ;; *) SHOWN="$BIN" ;; esac
  warn "\`lpc\` runs $LPC_CLASH_FIRST here, another program with the same name (usually the CUPS printer tool; printing uses it, leave it)."
  warn "Put LogicPacks first: add this line LAST in your shell file (~/.zshrc, ~/.bashrc):  export PATH=\"$SHOWN:\$PATH\""
  warn "or call it by its full path: $LPC"
fi

# remember how lpc was installed (lpc update reads it)
mkdir -p "$LP_DIR"
printf '{"method": "install.sh", "uv": "%s", "spec": "%s", "bin": "%s"}\n' "$UV" "$SPEC" "$BIN" > "$LP_DIR/lpc-install.json"

# ---------------------------------------------------------------- 4. native parts
if [ -n "$NO_FETCH" ]; then
  say "Skipped the native download (--no-fetch): lpc gets it on first run."
elif BV=$("$LPC" --version 2>/dev/null | sed -n 's/.*(binaries \([^)]*\)).*/\1/p') && [ -n "$BV" ] && "$LPC" update --version "$BV"; then
  say "Native parts ready."
else
  warn "could not download the native parts now (see above). lpc tries again on first run; or run: lpc update"
fi

# ---------------------------------------------------------------- 5. next step
say ""
say "lpc is ready."
[ -n "$NEW_SHELL" ] && say "Open a new terminal first (or run: export PATH=\"$BIN:\$PATH\")."
say "Next: cd into your project and run   lpc ."
say "Optional: lpc login (LogicPacks credits; your own AI keys work without it)"
say "Uninstall: curl -fsSL $SITE/install.sh | sh -s -- --uninstall"
