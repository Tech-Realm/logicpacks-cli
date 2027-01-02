#!/usr/bin/env bash
# setup-lpc.sh: the install step of the setup-lpc GitHub Action (action.yml runs it). Also runs by hand:
#   INPUT_VERSION=1.1.1 bash setup-lpc.sh
# Installs logicpacks (lpc + logicpacks commands) as a uv tool in its own folder, optionally fetches the native
# binaries lpc pins, puts the folder first on PATH (GITHUB_PATH) and writes outputs (GITHUB_OUTPUT).
#
# Inputs (env): INPUT_VERSION (latest | X.Y.Z, exact pin), INPUT_NATIVE (true|false), INPUT_CACHE (true|false),
#   INPUT_PYTHON (empty | 3.12), INPUT_SOURCE (empty | pip spec), INPUT_UV_VERSION (latest | X.Y.Z),
#   INPUT_AGENT_ENV (true|false).
# Exit codes (same numbers as lpc's own table): 0 ok, 1 failed, 2 bad input, 6 version not found,
#   9 uv missing and could not be installed, 12 network (PyPI, GitHub or astral.sh unreachable).
set -euo pipefail

ver=${INPUT_VERSION:-latest}
native=${INPUT_NATIVE:-false}
cache=${INPUT_CACHE:-true}
py=${INPUT_PYTHON:-}
src=${INPUT_SOURCE:-}
uvver=${INPUT_UV_VERSION:-latest}
agentenv=${INPUT_AGENT_ENV:-true}

fail() { # fail <exit code> <message>
  echo "::error title=setup-lpc::$2" >&2
  exit "$1"
}
note() { echo "setup-lpc: $*" >&2; }

# ---- inputs (checked before anything runs or downloads)
ver=$(printf '%s' "$ver" | tr -d '[:space:]')
ver=${ver#v}
[ -n "$ver" ] || ver=latest
if [ "$ver" != latest ] && ! printf '%s' "$ver" | grep -Eq '^[0-9]+(\.[0-9]+){0,3}((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?$'; then
  fail 2 "version must be latest or a release like 1.1.1 (got '$ver')"
fi
for pair in "native=$native" "cache=$cache" "agent-env=$agentenv"; do
  case "${pair#*=}" in true|false) ;; *) fail 2 "${pair%%=*} must be true or false (got '${pair#*=}')";; esac
done
if [ -n "$py" ] && ! printf '%s' "$py" | grep -Eq '^3\.[0-9]+(\.[0-9]+)?$'; then
  fail 2 "python must be empty or like 3.12 (got '$py')"
fi
if [ "$uvver" != latest ] && ! printf '%s' "$uvver" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  fail 2 "uv-version must be latest or like 0.9.5 (got '$uvver')"
fi
case "$src" in -*) fail 2 "source must be a pip spec, not an option (got '$src')";; esac

# ---- where things go
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) win=1; exe=.exe ;; *) win=0; exe= ;; esac
base=${RUNNER_TEMP:-${TMPDIR:-/tmp}}/setup-lpc
mkdir -p "$base"
export UV_TOOL_DIR="$base/tools" UV_TOOL_BIN_DIR="$base/bin" UV_NO_PROGRESS=1
mkdir -p "$UV_TOOL_BIN_DIR"
cacheflag=()
if [ "$cache" = true ]; then
  export UV_CACHE_DIR="$HOME/.cache/setup-lpc/uv"   # the path action.yml's cache step saves
else
  cacheflag=(--no-cache)
fi

# ---- uv
uv=$(command -v uv || true)
if [ -z "$uv" ]; then
  udir="$base/uv"
  mkdir -p "$udir"
  if [ "$uvver" = latest ]; then path=""; else path="$uvver/"; fi
  note "uv not on PATH: installing uv ${uvver} into $udir"
  if [ "$win" = 1 ]; then
    UV_INSTALL_DIR="$udir" UV_NO_MODIFY_PATH=1 powershell -NoProfile -ExecutionPolicy Bypass -Command \
      "irm https://astral.sh/uv/${path}install.ps1 | iex" >&2 || true
  elif command -v curl >/dev/null 2>&1; then
    { curl -LsSf "https://astral.sh/uv/${path}install.sh" | UV_INSTALL_DIR="$udir" UV_NO_MODIFY_PATH=1 sh; } >&2 || true
  fi
  if [ ! -x "$udir/uv$exe" ]; then
    pyb=$(command -v python3 || command -v python || true)
    if [ -n "$pyb" ]; then
      note "the uv installer did not work: trying pip install uv"
      if [ "$uvver" = latest ]; then uspec=uv; else uspec="uv==$uvver"; fi
      "$pyb" -m pip install -q --disable-pip-version-check --target "$base/uvpip" "$uspec" >&2 || true
      for c in "$base/uvpip/bin/uv$exe" "$base/uvpip/Scripts/uv$exe"; do
        [ -x "$c" ] && cp "$c" "$udir/uv$exe"
      done
    fi
  fi
  [ -x "$udir/uv$exe" ] || fail 9 "uv is not on PATH and could not be installed (astral.sh installer and pip both failed)"
  uv="$udir/uv$exe"
fi
note "using $("$uv" --version 2>/dev/null || echo uv)"

# ---- logicpacks
if [ -n "$src" ]; then spec=$src
elif [ "$ver" = latest ]; then spec=logicpacks
else spec="logicpacks==$ver"
fi
pyflag=()
[ -n "$py" ] && pyflag=(--python "$py")
log="$base/uv-install.log"
note "uv tool install $spec"
set +e
"$uv" tool install --force ${cacheflag[@]+"${cacheflag[@]}"} ${pyflag[@]+"${pyflag[@]}"} "$spec" >"$log" 2>&1
rc=$?
set -e
cat "$log" >&2
if [ "$rc" != 0 ]; then
  if grep -Eqi 'no solution found|not found in the package registry|no matching distribution|no versions of logicpacks' "$log"; then
    fail 6 "logicpacks $ver was not found on PyPI (uv exit $rc)"
  elif grep -Eqi 'failed to fetch|dns error|connection refused|connect error|timed out|network|could not connect' "$log"; then
    fail 12 "could not reach the package index to install $spec (uv exit $rc)"
  fi
  fail 1 "uv tool install $spec failed (exit $rc)"
fi

lpc="$UV_TOOL_BIN_DIR/lpc$exe"
[ -x "$lpc" ] || fail 1 "uv installed $spec but there is no lpc in $UV_TOOL_BIN_DIR (is it a logicpacks build with lpc?)"
export PATH="$UV_TOOL_BIN_DIR:$PATH"

vjson() { # the JSON of `lpc version --json`, empty on failure
  LPC_API_OFF=1 LP_NO_UPDATE_CHECK=1 "$lpc" version --json 2>/dev/null || true
}
field() { # field <json> <name>: a string value out of flat JSON (no jq / python needed)
  printf '%s' "$1" | sed -n 's/.*"'"$2"'"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1
}
vj=$(vjson)
got=$(field "$vj" version)
[ -n "$got" ] || fail 1 "lpc is installed but 'lpc version --json' did not answer"
if [ "$ver" != latest ] && [ "$got" != "$ver" ]; then
  fail 1 "asked for logicpacks $ver but lpc reports $got"
fi

# ---- native binaries (optional)
if [ "$native" = true ]; then
  note "fetching native binaries (lpc doctor --fetch)"
  set +e
  LPC_NO_INPUT=1 LP_NO_UPDATE_CHECK=1 "$lpc" doctor --fetch --json >"$base/doctor.json"
  rc=$?
  set -e
  if [ "$rc" != 0 ]; then
    cat "$base/doctor.json" >&2 || true
    fail "$rc" "lpc doctor --fetch could not get the native binaries (exit $rc)"
  fi
  vj=$(vjson)
fi
bins=$(field "$vj" binaries)

# ---- PATH, env and outputs for later steps
bindir=$UV_TOOL_BIN_DIR
lpcpath=$lpc
if [ "$win" = 1 ] && command -v cygpath >/dev/null 2>&1; then
  bindir=$(cygpath -w "$UV_TOOL_BIN_DIR")
  lpcpath=$(cygpath -w "$lpc")
fi
if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$bindir" >>"$GITHUB_PATH"
fi
if [ "$agentenv" = true ] && [ -n "${GITHUB_ENV:-}" ]; then
  printf 'LPC_NO_INPUT=1\nLPC_NO_BROWSER=1\n' >>"$GITHUB_ENV"
fi
first=$(command -v lpc || true)
if [ "$first" != "$lpc" ]; then
  note "warning: another lpc comes first on PATH ($first); use the lpc-path output"
fi
outs="version=$got
binaries=$bins
lpc-path=$lpcpath
bin-dir=$bindir"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  printf '%s\n' "$outs" >>"$GITHUB_OUTPUT"
else
  printf '%s\n' "$outs"
fi
note "lpc $got ready (binaries ${bins:-?}${native:+, native=$native}) in $bindir"
