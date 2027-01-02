#!/usr/bin/env bash
# Windows without a Windows machine: run the cross-built lpws.exe / m70.exe / lpmail.exe and lpc (Windows CPython)
# under wine, then check --json shape, exit codes and API-down words (tests/win/wine_smoke.py does the checks).
#
#   tests/win/wine_smoke.sh DIST_DIR [CACHE_DIR]
#
# DIST_DIR  the binaries folder of a build (lpws-windows-x64.exe, m70-windows-x64.exe, optional lpmail-windows-x64.exe
#           and SHA256SUMS; e.g. lpc-build/dist/0.1.0). Every .exe is sha256-checked against SHA256SUMS when present.
# CACHE_DIR where the wine prefix, the Windows Python and the scratch folders go
#           (default ~/Desktop/ada_codes/lp/.cache/wf-wine-smoke). Made here; only its run/ subfolder is wiped per run.
# Env: WINE_SMOKE_STRICT=1 makes findings fail the run. run/ (results.md, results.json, logs) stays until the next run.
# Needs: wine (brew install --cask wine-stable, or distro wine), python3, curl, unzip. No network except the one
# Python download (python.org, sha256 pinned). Nothing here talks to the LogicPacks API (it is pointed at a closed port).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "$HERE/../.." && pwd -P)"
DIST="${1:?usage: wine_smoke.sh DIST_DIR [CACHE_DIR]}"
DIST="$(cd "$DIST" && pwd -P)"
CACHE="${2:-$HOME/Desktop/ada_codes/lp/.cache/wf-wine-smoke}"
PYVER=3.12.8
PYSHA=8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb   # python.org SPDX for the embed-amd64 zip

command -v wine >/dev/null || { echo "wine is not installed" >&2; exit 2; }
mkdir -p "$CACHE"
CACHE="$(cd "$CACHE" && pwd -P)"
case "$CACHE" in /*/.cache/*|/tmp/*|/private/*) ;; *) echo "refusing cache dir $CACHE (must be under a .cache folder or tmp)" >&2; exit 2;; esac
export WINEPREFIX="$CACHE/prefix" WINEDEBUG=-all MVK_CONFIG_LOG_LEVEL=0 WINEDLLOVERRIDES="winemenubuilder.exe=d"

sha() { if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

# 1. the Windows Python (embeddable zip), with this checkout on its path (the ._pth file ignores PYTHONPATH)
PY="$CACHE/py/python.exe"
if [ ! -f "$PY" ]; then
  mkdir -p "$CACHE/pyzip" "$CACHE/py"
  [ -f "$CACHE/pyzip/py.zip" ] || curl -fsSL -o "$CACHE/pyzip/py.zip" \
    "https://www.python.org/ftp/python/$PYVER/python-$PYVER-embed-amd64.zip"
  got="$(sha "$CACHE/pyzip/py.zip")"
  [ "$got" = "$PYSHA" ] || { echo "python zip sha256 mismatch ($got)" >&2; exit 2; }
  unzip -q -o "$CACHE/pyzip/py.zip" -d "$CACHE/py"
fi
WROOT="Z:$(printf '%s' "$ROOT" | tr '/' '\\')"
printf 'python312.zip\r\n.\r\n%s\r\nimport site\r\n' "$WROOT" > "$CACHE/py/python312._pth"

# 2. the binaries, named the way lpc looks for them in LPC_BIN_DIR (lpws.exe, m70.exe), hash-checked
RUN="$CACHE/run"
if [ -d "$RUN" ]; then
  [ "$(cd "$RUN/.." && pwd -P)" = "$CACHE" ] || exit 1
  rm -rf "$RUN"
fi
mkdir -p "$RUN/bin" "$RUN/work"
for n in lpws m70 lpmail; do
  src="$DIST/$n-windows-x64.exe"
  if [ ! -f "$src" ]; then
    [ "$n" = lpmail ] && continue
    echo "missing $src" >&2; exit 2
  fi
  if [ -f "$DIST/SHA256SUMS" ]; then
    want="$(awk -v f="$n-windows-x64.exe" '$2==f || $2=="*"f {print $1}' "$DIST/SHA256SUMS")"
    got="$(sha "$src")"
    [ -n "$want" ] && [ "$want" = "$got" ] || { echo "$n-windows-x64.exe sha256 does not match SHA256SUMS" >&2; exit 2; }
  fi
  cp "$src" "$RUN/bin/$n.exe"
done

# 3. warm the prefix (first boot makes it; later runs take a few seconds) and keep one wineserver up for the run
wine "$RUN/bin/lpws.exe" version >/dev/null 2>&1 || true
wineserver -p 900 >/dev/null 2>&1 || true

META="binaries: $(basename "$DIST") ($(awk 'NR==1' "$DIST/SHA256SUMS" 2>/dev/null | cut -c1-12)...), $(wine --version), Windows Python $PYVER, host $(uname -sm)"
set +e
python3 "$HERE/wine_smoke.py" --prefix "$WINEPREFIX" --py "$PY" --bindir "$RUN/bin" --work "$RUN/work" \
  --json-out "$RUN/results.json" --md-out "$RUN/results.md" --meta "$META" ${WINE_SMOKE_STRICT:+--strict}
rc=$?
set -e

# 4. stop only this prefix's wine processes (the servers lpc started under it included)
wineserver -k >/dev/null 2>&1 || true
echo "results: $RUN/results.md (json: $RUN/results.json)" >&2
exit $rc
