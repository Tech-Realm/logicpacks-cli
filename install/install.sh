#!/bin/bash
# LogicPacks in one line, no licence, no account, no API key (macOS, Linux):
#   curl -fsSL https://logicpacks.io/install.sh | bash
# 1. installs OpenCode (open source coding agent, https://opencode.ai) if it is missing, using its
#    official installer (to ~/.opencode/bin, no sudo)
# 2. runs OpenCode once, non-interactively, on its default free model with this instruction:
#    read https://logicpacks.io/setup.md and follow it (install lp + the keyd service, and on a Mac
#    the LogicPacks app), then run `lp doctor` and report.
# The one run may use bash, edit files, fetch web pages and write outside the current folder
# (it installs into ~/.logicpacks); that permission is passed for this run only and is not saved.
# Options (environment):
#   LOGICPACKS_NO_AGENT=1   skip OpenCode: run lp.sh (and app.sh on a Mac) directly
#   LOGICPACKS_MODEL=<id>   OpenCode model (default: OpenCode's own default, a free model)
#   LOGICPACKS_SITE=<url>   where setup.md / lp.sh / app.sh live (default https://logicpacks.io)
#   SETUP_URL=<url>         setup guide to follow (default $LOGICPACKS_SITE/setup.md)
#   LOGICPACKS_SKIP_APP=1   do not install the Mac app
set -euo pipefail

SITE="${LOGICPACKS_SITE:-https://logicpacks.io}"
SETUP_URL="${SETUP_URL:-$SITE/setup.md}"
say() { printf '\033[1m%s\033[0m\n' "$*"; }
fail() { printf 'LogicPacks install: %s\n' "$*" >&2; exit 1; }
command -v curl >/dev/null 2>&1 || fail "curl is required."
case "$(uname -s)" in Darwin|Linux) ;; *) fail "this installer is for macOS and Linux. On Windows (PowerShell): irm $SITE/install.ps1 | iex" ;; esac

if [ "${LOGICPACKS_NO_AGENT:-}" = "1" ]; then
  say "LogicPacks: installing lp directly (LOGICPACKS_NO_AGENT=1)"
  curl -fsSL "$SITE/lp.sh" | sh
  LP="$HOME/.logicpacks/bin/lp"
  "$LP" keyd install || "$LP" keyd start
  if [ "$(uname -s)" = "Darwin" ] && [ "${LOGICPACKS_SKIP_APP:-}" != "1" ]; then curl -fsSL "$SITE/app.sh" | bash; fi
  "$LP" doctor || true
  exit 0
fi

# ---------------------------------------------------------------- OpenCode
OC="$(command -v opencode 2>/dev/null || true)"
[ -z "$OC" ] && [ -x "$HOME/.opencode/bin/opencode" ] && OC="$HOME/.opencode/bin/opencode"
if [ -z "$OC" ]; then
  say "LogicPacks: installing OpenCode (open source agent, official installer from opencode.ai)..."
  curl -fsSL https://opencode.ai/install | bash || fail "the OpenCode installer failed. Install it yourself (https://opencode.ai) or rerun with LOGICPACKS_NO_AGENT=1."
  OC="$HOME/.opencode/bin/opencode"
  [ -x "$OC" ] || fail "OpenCode did not land in ~/.opencode/bin."
fi
say "LogicPacks: OpenCode $("$OC" --version 2>/dev/null) at $OC"

# ---------------------------------------------------------------- bootstrap run
OSNAME="$(uname -s)"; [ "$OSNAME" = "Darwin" ] && OSNAME="macOS"
EXTRA=""
[ "${LOGICPACKS_SKIP_APP:-}" = "1" ] && EXTRA=" Skip the LogicPacks app step (the user set LOGICPACKS_SKIP_APP=1)."
PROMPT="Set up LogicPacks on this computer ($OSNAME, user $(id -un), home $HOME). Fetch $SETUP_URL and follow every step in it yourself, running the commands with your bash tool. The site for the scripts it names is $SITE. Do not ask me questions: this is a non-interactive install. Only change files under $HOME/.logicpacks, $HOME/Applications and the shell rc files the scripts edit; never read or print key values, the vault, or keyd.json.${EXTRA} When done, run ~/.logicpacks/bin/lp doctor and report its full output, what you installed and where, and anything that failed."

say "LogicPacks: OpenCode is now following $SETUP_URL (a few minutes; free model, no key)..."
cd "$HOME"
PERM='{"permission":{"bash":"allow","edit":"allow","webfetch":"allow","external_directory":"allow"}}'
ARGS=(run)
[ -n "${LOGICPACKS_MODEL:-}" ] && ARGS+=(-m "$LOGICPACKS_MODEL")
OPENCODE_CONFIG_CONTENT="$PERM" LOGICPACKS_SITE="$SITE" "$OC" "${ARGS[@]}" "$PROMPT" </dev/null || fail "the OpenCode run failed. Rerun, or use LOGICPACKS_NO_AGENT=1 to install without an agent."

echo
if "$HOME/.logicpacks/bin/lp" --version >/dev/null 2>&1; then
  say "LogicPacks: done. lp is $HOME/.logicpacks/bin/lp (open a new shell so \`lp\` finds it before /usr/bin/lp)."
else
  fail "the agent finished but ~/.logicpacks/bin/lp is not there. Rerun with LOGICPACKS_NO_AGENT=1."
fi
