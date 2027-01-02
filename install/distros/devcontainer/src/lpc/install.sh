#!/bin/sh
# Dev Container Feature "lpc": installs the logicpacks package (the lpc and logicpacks commands) into the image.
# POSIX sh: runs on debian, ubuntu and alpine (busybox) base images. The dev container CLI runs it as root with the
# feature options as env: VERSION, WITHNATIVE, NATIVEVERSION, INSTALLER (+ _REMOTE_USER(_HOME), _CONTAINER_USER(_HOME)).
#
# Layout (PREFIX = /usr/local): the tool venv under PREFIX/lib/logicpacks/{uv,pipx,venv}, lpc + logicpacks in PREFIX/bin
# (before /usr/sbin and /usr/bin on every PATH, so the CUPS printer tool `lpc` never wins), withNative binaries in
# PREFIX/lib/logicpacks/native/bin/<version>/, recorded into each user's ~/.logicpacks/bin/current.json.
#
# For tests and air-gapped builds (not feature options):
#   LPC_FEATURE_WHEELS=/dir    also look for wheels in /dir (pip --find-links), e.g. a logicpacks wheel built from the tree
#   LPC_FEATURE_OFFLINE=1      use only /dir (no package index)
#   LPC_FEATURE_PREFIX=/path   install somewhere else than /usr/local (then root is not needed)
#   LPC_FEATURE_NO_PKG=1       never run apt-get/apk (use what is on PATH)
#   LPC_MANIFEST_URL=...       binaries manifest for withNative (lpc's own variable: a staging release or a test file)
#
# Exit: 0 installed, 1 install failed (the message says why), 2 bad option value.
set -eu

VERSION=${VERSION:-latest}
WITHNATIVE=${WITHNATIVE:-false}
NATIVEVERSION=${NATIVEVERSION:-pinned}
INSTALLER=${INSTALLER:-auto}
PREFIX=${LPC_FEATURE_PREFIX:-/usr/local}
WHEELS=${LPC_FEATURE_WHEELS:-}
OFFLINE=${LPC_FEATURE_OFFLINE:-0}
LIB=$PREFIX/lib/logicpacks
BIN=$PREFIX/bin

say() { printf 'lpc feature: %s\n' "$*" >&2; }
die() { _c=$1; shift; printf 'lpc feature: error: %s\n' "$*" >&2; exit "$_c"; }

# ---- options ----
case "$VERSION" in
  latest) SPEC=logicpacks ;;
  ''|*[!0-9A-Za-z.+-]*) die 2 "version must be latest or a version such as 1.1.1 (got '$VERSION')" ;;
  *) SPEC="logicpacks==$VERSION" ;;
esac
case "$WITHNATIVE" in
  true|1|yes) WITHNATIVE=1 ;;
  false|0|no|'') WITHNATIVE=0 ;;
  *) die 2 "withNative must be true or false (got '$WITHNATIVE')" ;;
esac
case "$NATIVEVERSION" in
  pinned|latest) ;;
  ''|*[!0-9A-Za-z.+-]*) die 2 "nativeVersion must be pinned, latest or a version such as 0.1.0 (got '$NATIVEVERSION')" ;;
esac
case "$INSTALLER" in
  auto|uv|pipx|pip) ;;
  *) die 2 "installer must be auto, uv, pipx or pip (got '$INSTALLER')" ;;
esac
case "$OFFLINE" in 1|true) OFFLINE=1 ;; *) OFFLINE=0 ;; esac
if [ -n "$WHEELS" ]; then
  [ -d "$WHEELS" ] || die 2 "LPC_FEATURE_WHEELS is not a folder: $WHEELS"
  case "$WHEELS" in *' '*) die 2 "LPC_FEATURE_WHEELS must not contain spaces: $WHEELS" ;; esac
elif [ "$OFFLINE" = 1 ]; then
  die 2 "LPC_FEATURE_OFFLINE=1 needs LPC_FEATURE_WHEELS=/dir"
fi
case "$PREFIX" in /*) ;; *) die 2 "LPC_FEATURE_PREFIX must be an absolute path (got '$PREFIX')" ;; esac

IS_ROOT=0
[ "$(id -u)" = 0 ] && IS_ROOT=1
if [ "$IS_ROOT" = 0 ] && [ -z "${LPC_FEATURE_PREFIX:-}" ]; then
  die 1 "run as root (dev container features do), or set LPC_FEATURE_PREFIX to a folder you own"
fi

umask 022
TMPD=$(mktemp -d "${TMPDIR:-/tmp}/lpc-feature.XXXXXX")
# shellcheck disable=SC2329  # called by the EXIT trap
cleanup() {
  case "$TMPD" in */lpc-feature.*) rm -rf -- "$TMPD" ;; esac
  if [ "${APT_UPDATED:-0}" = 1 ]; then rm -rf /var/lib/apt/lists/*; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ---- OS packages (root only) ----
APT_UPDATED=0
pkg_install() {
  [ "$IS_ROOT" = 1 ] || return 1
  [ "${LPC_FEATURE_NO_PKG:-0}" = 1 ] && return 1
  if command -v apk >/dev/null 2>&1; then
    say "apk add $*"
    apk add --no-cache -q "$@" >&2
  elif command -v apt-get >/dev/null 2>&1; then
    if [ "$APT_UPDATED" = 0 ]; then
      say "apt-get update"
      DEBIAN_FRONTEND=noninteractive apt-get update -qq >&2
      APT_UPDATED=1
    fi
    say "apt-get install $*"
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "$@" >/dev/null
  else
    return 1
  fi
}

py_ok() {
  command -v python3 >/dev/null 2>&1 \
    && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null
}
need_python() {
  if ! py_ok; then
    if command -v apk >/dev/null 2>&1; then pkg_install python3 ca-certificates || true
    else pkg_install python3 python3-venv ca-certificates || true; fi
  fi
  py_ok || die 1 "lpc needs Python 3.9 or newer (python3 on PATH is $(python3 --version 2>&1 || echo missing)); use a newer base image or installer uv"
}
get_pipx() {
  command -v pipx >/dev/null 2>&1 && return 0
  pkg_install python3 pipx ca-certificates || return 1
  command -v pipx >/dev/null 2>&1
}

METHOD=$INSTALLER
if [ "$METHOD" = auto ]; then
  if command -v uv >/dev/null 2>&1; then METHOD=uv
  elif get_pipx; then METHOD=pipx
  else METHOD=pip; fi
fi
case "$METHOD" in
  uv) command -v uv >/dev/null 2>&1 || die 1 "installer uv: uv is not on PATH (add a uv feature first, or use installer auto or pipx)" ;;
  pipx) get_pipx || die 1 "installer pipx: pipx is not on PATH and the OS package manager could not install it (use installer pip)"
        need_python ;;
  pip) need_python ;;
esac

# ---- install ----
FIND=""
[ -n "$WHEELS" ] && FIND="--find-links $WHEELS"
[ "$OFFLINE" = 1 ] && FIND="$FIND --no-index"
mkdir -p "$LIB" "$BIN"
say "installing $SPEC with $METHOD into $LIB (commands in $BIN)"
case "$METHOD" in
  uv)
    # shellcheck disable=SC2086  # FIND is a word list on purpose
    UV_TOOL_DIR="$LIB/uv" UV_TOOL_BIN_DIR="$BIN" UV_PYTHON_INSTALL_DIR="$LIB/python" UV_CACHE_DIR="$TMPD/uv-cache" \
      uv tool install --force $FIND "$SPEC" >&2 || die 1 "uv tool install $SPEC failed"
    VPY=$LIB/uv/logicpacks/bin/python
    ;;
  pipx)
    if [ -n "$FIND" ]; then
      PIPX_HOME="$LIB/pipx" PIPX_BIN_DIR="$BIN" PIPX_MAN_DIR="$PREFIX/share/man" PIP_NO_CACHE_DIR=1 \
        pipx install --force --pip-args "$FIND" "$SPEC" >&2 || die 1 "pipx install $SPEC failed"
    else
      PIPX_HOME="$LIB/pipx" PIPX_BIN_DIR="$BIN" PIPX_MAN_DIR="$PREFIX/share/man" PIP_NO_CACHE_DIR=1 \
        pipx install --force "$SPEC" >&2 || die 1 "pipx install $SPEC failed"
    fi
    VPY=$LIB/pipx/venvs/logicpacks/bin/python
    ;;
  pip)
    python3 -m venv "$LIB/venv" >&2 || die 1 "python3 -m venv failed (on Debian/Ubuntu the python3-venv package is missing)"
    # shellcheck disable=SC2086
    "$LIB/venv/bin/python" -m pip install -q --no-cache-dir --disable-pip-version-check -U $FIND "$SPEC" >&2 \
      || die 1 "pip install $SPEC failed"
    ln -sf "$LIB/venv/bin/lpc" "$BIN/lpc"
    ln -sf "$LIB/venv/bin/logicpacks" "$BIN/logicpacks"
    VPY=$LIB/venv/bin/python
    ;;
esac
[ -x "$BIN/lpc" ] || die 1 "installed, but $BIN/lpc is missing"
[ -x "$VPY" ] || die 1 "installed, but the tool's python $VPY is missing"

# a throwaway LP_HOME: the check must not leave a ~/.logicpacks owned by root behind
GOT=$(LP_HOME="$TMPD/home" LP_NO_UPDATE_CHECK=1 "$BIN/lpc" --version 2>&1) || die 1 "lpc --version failed: $GOT"
say "$GOT"

# ---- withNative: bake the pinned binaries in ----
seed_home() {   # seed_home HOME USER: record the baked binaries in HOME/.logicpacks/bin/current.json (kept if present)
  _h=$1; _u=$2
  [ -n "$_h" ] && [ -d "$_h" ] || return 0
  _d=$_h/.logicpacks
  [ -f "$_d/bin/current.json" ] && { say "kept $_d/bin/current.json"; return 0; }
  mkdir -p "$_d/bin"
  chmod 700 "$_d"
  cp "$NATIVE/bin/current.json" "$_d/bin/current.json"
  if [ "$IS_ROOT" = 1 ] && [ -n "$_u" ] && [ "$_u" != root ] && id "$_u" >/dev/null 2>&1; then
    chown -R "$_u:$(id -gn "$_u")" "$_d"
  fi
  say "binaries recorded for ${_u:-$_h}"
}
if [ "$WITHNATIVE" = 1 ]; then
  NATIVE=$LIB/native
  NV=$NATIVEVERSION
  if [ "$NV" = pinned ]; then
    NV=$("$VPY" -c 'from lp.lpc import binaries; print(binaries.BIN_VERSION)') || die 1 "could not read the pinned binaries version"
  fi
  say "getting the native binaries $NV (sha256-checked)"
  LP_HOME="$NATIVE" LP_NO_UPDATE_CHECK=1 "$BIN/lpc" update --version "$NV" >&2 \
    || die 1 "lpc update --version $NV failed (no network, or no binaries for this computer); rebuild with withNative false to skip"
  # lpc update gets lpws; Creative Studio (m70) comes the same way, when this release has it for this computer
  LP_HOME="$NATIVE" "$VPY" -c 'import sys
from lp.lpc import binaries
v, done = binaries.update(names=["m70"], ver=sys.argv[1], quiet=True)
sys.stderr.write("lpc feature: m70 %s\n" % ("installed" if done else "not in binaries %s for this computer" % v))' "$NV" \
    || die 1 "getting m70 $NV failed"
  [ -f "$NATIVE/bin/current.json" ] || die 1 "lpc update wrote no $NATIVE/bin/current.json"
  chmod 755 "$NATIVE" "$NATIVE/bin"
  find "$NATIVE/bin" -type d -exec chmod 755 {} +
  find "$NATIVE/bin" -type f -exec chmod a+rX {} +
  seed_home "${HOME:-/root}" "$(id -un)"
  [ -n "${_REMOTE_USER_HOME:-}" ] && [ "${_REMOTE_USER_HOME:-}" != "${HOME:-/root}" ] && seed_home "$_REMOTE_USER_HOME" "${_REMOTE_USER:-}"
  [ -n "${_CONTAINER_USER_HOME:-}" ] && [ "${_CONTAINER_USER_HOME:-}" != "${HOME:-/root}" ] \
    && [ "${_CONTAINER_USER_HOME:-}" != "${_REMOTE_USER_HOME:-}" ] && seed_home "$_CONTAINER_USER_HOME" "${_CONTAINER_USER:-}"
fi

say "done: run lpc doctor"
exit 0
