#!/usr/bin/env bash
# Build the lpc docker image from this tree. It never pushes to a registry.
#
# usage: build.sh [--tag NAME:TAG] [--bin-version V] [--binaries "lpws m70"] [--no-binaries] [--python-digest sha256:...]
#                 [--platform linux/amd64] [--manifest-url URL] [--print-context] [--dry-run]
#   --tag            image name (default logicpacks/lpc:<lp version>-local)
#   --bin-version    native binaries release to pin (default BIN_VERSION in lp/lpc/binaries.py)
#   --binaries       native parts baked in (default "lpws m70"); --no-binaries bakes none. Parts not baked in are
#                    fetched (sha256-checked) on first use inside the container, which then needs network
#   --python-digest  override the pinned base image digest (Dockerfile ARG PYTHON_DIGEST)
#   --print-context  list the files that would go into the build context, then exit
#   --dry-run        print the docker command, build nothing
#
# The build context is staged, not the whole folder: only what the wheel needs (pyproject.toml, PYPI.md, MANIFEST.in,
# oss/, lp/, logicpacks/) plus this folder, and in a git checkout only tracked or unignored files (so .env, keys and
# anything else .gitignore hides never reach docker). Exit: docker's rc; 2 usage / no docker.
# Needs bash and a tar with --null -T (GNU or BSD: Linux, macOS; on Windows run it from WSL or Git Bash).
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
ROOT=$(cd "$HERE/../../.." && pwd -P)
[ -f "$ROOT/pyproject.toml" ] && [ -d "$ROOT/lp/lpc" ] || { echo "build.sh: $ROOT is not the logicpacks tree" >&2; exit 2; }

LP_VERSION=$(sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p' "$ROOT/lp/__init__.py" | head -1)
BIN_VERSION=$(sed -n 's/^BIN_VERSION *= *"\([^"]*\)".*/\1/p' "$ROOT/lp/lpc/binaries.py" | head -1)
TAG="logicpacks/lpc:${LP_VERSION}-local"; BINARIES="lpws m70"; DIGEST=""; PLATFORM=""; MANIFEST=""; DRY=0; LIST=0

usage() { echo "build.sh: $*" >&2; exit 2; }
val() {   # val OPTION [VALUE...]: the option's value; a missing one (or an empty one, except --binaries) is a usage error
  [ $# -ge 2 ] || usage "$1 needs a value"
  [ -n "$2" ] || [ "$1" = --binaries ] || usage "$1 needs a value"
  case "$2" in --*) usage "$1 needs a value (got $2)" ;; esac
  printf '%s' "$2"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --tag) TAG=$(val "$@"); shift 2 ;;
    --bin-version) BIN_VERSION=$(val "$@"); shift 2 ;;
    --binaries) BINARIES=$(val "$@"); shift 2 ;;
    --no-binaries) BINARIES=""; shift ;;
    --python-digest) DIGEST=$(val "$@"); shift 2 ;;
    --platform) PLATFORM=$(val "$@"); shift 2 ;;
    --manifest-url) MANIFEST=$(val "$@"); shift 2 ;;
    --print-context) LIST=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "build.sh: unknown option $1" >&2; exit 2 ;;
  esac
done
case "$DIGEST" in ""|sha256:[0-9a-f]*) ;; *) echo "build.sh: --python-digest must look like sha256:<hex>" >&2; exit 2 ;; esac
case "$BIN_VERSION" in *[!A-Za-z0-9._-]*|"") echo "build.sh: bad --bin-version" >&2; exit 2 ;; esac
for n in $BINARIES; do case "$n" in lpws|m70|lpmail|cloudflared) ;; *) echo "build.sh: unknown binary $n" >&2; exit 2 ;; esac; done

PATHS="pyproject.toml PYPI.md MANIFEST.in oss lp logicpacks install/distros/docker"
context_files() {   # NUL-separated relative paths of the build context
  if git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    # shellcheck disable=SC2086
    git -C "$ROOT" ls-files -z --cached --others --exclude-standard -- $PATHS | while IFS= read -r -d '' f; do
      [ -f "$ROOT/$f" ] && printf '%s\0' "$f"   # skip tracked files deleted in the tree
    done
  else
    # shellcheck disable=SC2086
    (cd "$ROOT" && find $PATHS -type f ! -name '*.pyc' ! -path '*/__pycache__/*' ! -name '.env*' ! -name '*.pem' ! -name '*.key' ! -name 'id_rsa*' ! -name 'id_ed25519*' -print0)
  fi
}

if [ "$LIST" = 1 ]; then context_files | tr '\0' '\n'; exit 0; fi

ARGS=(build -f install/distros/docker/Dockerfile -t "$TAG"
      --build-arg "LPC_VERSION=$LP_VERSION" --build-arg "LPC_BIN_VERSION=$BIN_VERSION" --build-arg "LPC_BINARIES=$BINARIES")
[ -n "$DIGEST" ] && ARGS+=(--build-arg "PYTHON_DIGEST=$DIGEST")
[ -n "$MANIFEST" ] && ARGS+=(--build-arg "LPC_MANIFEST_URL=$MANIFEST")
[ -n "$PLATFORM" ] && ARGS+=(--platform "$PLATFORM")
ARGS+=(-)

if [ "$DRY" = 1 ]; then printf 'docker'; printf ' %q' "${ARGS[@]}"; printf ' < <context tar>\n'; exit 0; fi
command -v docker >/dev/null 2>&1 || { echo "build.sh: docker not found" >&2; exit 2; }

CTX=$(mktemp "${TMPDIR:-/tmp}/lpc-docker-ctx.XXXXXX")
trap 'rm -f -- "$CTX"' EXIT
context_files | (cd "$ROOT" && tar --null -T - -cf "$CTX")
echo "build.sh: $TAG (lpc $LP_VERSION, binaries $BIN_VERSION: ${BINARIES:-none}), context $(du -k "$CTX" | cut -f1) KB" >&2
docker "${ARGS[@]}" < "$CTX"
echo "build.sh: built $TAG (not pushed)" >&2
