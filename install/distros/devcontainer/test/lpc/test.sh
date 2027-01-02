#!/bin/sh
# Checks an image built with the lpc feature. Used by tests/test_distro_devcontainer.py (inside each test container) and
# by `devcontainer features test` (run from install/distros/devcontainer). POSIX sh, no python needed: lpc's JSON is
# checked for its fixed keys with grep. Env: EXPECT_VERSION (logicpacks version), EXPECT_NATIVE=1 (withNative image),
# EXPECT_OFFLINE=1 (container without network: the doctor must say the API is not answering).
# Exit 0 = all checks passed; otherwise the number of failed checks.
set -u
FAILED=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILED=$((FAILED + 1)); }

P=$(command -v lpc 2>/dev/null) || P=""
case "$P" in
  "${LPC_FEATURE_PREFIX:-/usr/local}"/bin/lpc) pass "lpc on PATH ($P)" ;;
  "") fail "lpc on PATH" "not found" ;;
  *) fail "lpc on PATH" "the first lpc is $P (another lpc comes first)" ;;
esac
command -v logicpacks >/dev/null 2>&1 && pass "logicpacks on PATH" || fail "logicpacks on PATH" "not found"

V=$(lpc --version 2>&1); rc=$?
if [ "$rc" = 0 ] && printf '%s' "$V" | grep -q '^lpc [0-9]'; then pass "lpc --version: $V"; else fail "lpc --version" "rc $rc: $V"; fi
if [ -n "${EXPECT_VERSION:-}" ]; then
  case "$V" in "lpc $EXPECT_VERSION "*) pass "version is $EXPECT_VERSION" ;; *) fail "version" "want $EXPECT_VERSION, got $V" ;; esac
fi

J=$(lpc --json --version 2>&1); rc=$?
if [ "$rc" = 0 ] && printf '%s' "$J" | grep -q '"ok": *true'; then pass "lpc --json --version"; else fail "lpc --json --version" "rc $rc: $J"; fi

D=$(lpc doctor --json 2>/dev/null); rc=$?
if [ "$rc" = 0 ] && printf '%s' "$D" | grep -q '"checks"' && printf '%s' "$D" | grep -q '"ok": *true'; then
  pass "lpc doctor --json (exit 0)"
else
  fail "lpc doctor --json" "rc $rc: $(printf '%s' "$D" | head -c 300)"
fi
if [ "${EXPECT_OFFLINE:-0}" = 1 ]; then
  printf '%s' "$D" | grep -q 'not answering' && pass "doctor says the API is not answering" \
    || fail "doctor offline words" "no 'not answering' in the doctor JSON"
fi
if [ "${EXPECT_NATIVE:-0}" = 1 ]; then
  printf '%s' "$D" | tr -d '\n' | grep -q '"name": *"lpws", *"ok": *true' && pass "baked lpws verified by doctor" \
    || fail "baked lpws" "doctor does not report lpws ok"
fi
if [ -z "${LP_HOME:-}" ] && [ -d "$HOME/.logicpacks" ]; then
  if [ -n "$(find "$HOME/.logicpacks" -maxdepth 0 -user "$(id -u)")" ]; then pass "$HOME/.logicpacks is $(id -un)'s"
  else fail "home" "$HOME/.logicpacks is not owned by $(id -un)"; fi
fi

printf '%s checks failed\n' "$FAILED"
exit "$FAILED"
