#!/bin/sh
# Installs the LogicPacks Spaces command line tool (lp) for this user, no sudo:
#   curl -fsSL https://logicpacks.io/lp.sh | sh
# What it does:
#   1. finds Python 3.9+ (on a Mac it only uses /usr/bin/python3 when the Command Line Tools are
#      installed, so it never pops the "install developer tools" dialog); if none is found it installs
#      uv into ~/.logicpacks/uv and a private Python 3.12 into ~/.logicpacks/python
#   2. downloads lp.pyz named in the release manifest, checks its SHA-256
#   3. installs ~/.logicpacks/bin/lp.pyz and the wrapper ~/.logicpacks/bin/lp, and the `cryptography` library
#      (pyca, the vetted crypto lp uses) for that Python into ~/.logicpacks/lib/py3X with its pip (or uv)
#   4. puts ~/.logicpacks/bin FIRST on PATH in your shell rc files (macOS and Linux ship a printer
#      command /usr/bin/lp; this keeps `lp` pointing at LogicPacks)
# Re-running it upgrades in place. Options (environment):
#   LP_MANIFEST=<url>   release manifest {version,url,sha256} to use first
#   LP_PYTHON=<path>    Python to use
#   LP_NO_MODIFY_PATH=1 do not edit shell rc files
set -eu

LP_DIR="$HOME/.logicpacks"
BIN="$LP_DIR/bin"
say() { printf '%s\n' "$*"; }
fail() { printf 'lp install: %s\n' "$*" >&2; exit 1; }

command -v curl >/dev/null 2>&1 || fail "curl is required."
OS="$(uname -s)"

# ---------------------------------------------------------------- Python 3.9+
py_ok() { [ -n "$1" ] && [ -x "$1" ] && "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; }
find_python() {
  if [ -n "${LP_PYTHON:-}" ] && py_ok "$LP_PYTHON"; then echo "$LP_PYTHON"; return 0; fi
  # our own private Python from an earlier run
  for p in "$LP_DIR"/python/cpython-3*/bin/python3; do py_ok "$p" && { echo "$p"; return 0; }; done
  for p in /opt/homebrew/bin/python3 /usr/local/bin/python3; do py_ok "$p" && { echo "$p"; return 0; }; done
  if [ "$OS" = "Darwin" ]; then
    # /usr/bin/python3 is a stub until the Command Line Tools are installed: running it opens a dialog.
    if xcode-select -p >/dev/null 2>&1 && py_ok /usr/bin/python3; then echo /usr/bin/python3; return 0; fi
  else
    for p in $(command -v python3 2>/dev/null) /usr/bin/python3; do py_ok "$p" && { echo "$p"; return 0; }; done
  fi
  return 1
}

PY="$(find_python || true)"
if [ -z "$PY" ]; then
  say "No Python 3.9+ found: installing a private Python 3.12 for lp in $LP_DIR/python (uv, no sudo)..."
  mkdir -p "$LP_DIR/uv"
  curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$LP_DIR/uv" INSTALLER_NO_MODIFY_PATH=1 UV_NO_MODIFY_PATH=1 sh >/dev/null \
    || fail "could not install uv (https://astral.sh/uv). Install Python 3.9+ yourself and run this again."
  UV_PYTHON_INSTALL_DIR="$LP_DIR/python" "$LP_DIR/uv/uv" python install 3.12 >/dev/null \
    || fail "uv could not install Python 3.12."
  PY="$(UV_PYTHON_INSTALL_DIR="$LP_DIR/python" "$LP_DIR/uv/uv" python find --managed-python 3.12 2>/dev/null || true)"
  py_ok "$PY" || fail "Python 3.12 was installed but could not be found."
fi
say "Python: $PY ($("$PY" -c 'import platform; print(platform.python_version())'))"

# ---------------------------------------------------------------- lp.pyz
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
MAN=""
for u in ${LP_MANIFEST:-} https://downloads.logicpacks.io/lp/latest.json https://logicpacks.io/lp/latest.json; do
  if curl -fsSL --max-time 20 "$u" -o "$WORK/latest.json" 2>/dev/null && grep -q '"sha256"' "$WORK/latest.json"; then MAN="$u"; break; fi
done
[ -n "$MAN" ] || fail "could not download the lp release manifest (tried ${LP_MANIFEST:-} downloads.logicpacks.io, logicpacks.io)."
field() { "$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$WORK/latest.json" "$1"; }
VERSION="$(field version)"; URL="$(field url)"; SHA="$(field sha256)"
say "Downloading lp $VERSION ($URL)..."
curl -fsSL "$URL" -o "$WORK/lp.pyz" || fail "download failed: $URL"
GOT="$("$PY" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$WORK/lp.pyz")"
[ "$GOT" = "$SHA" ] || fail "checksum mismatch (expected $SHA, got $GOT). Nothing was installed."
say "Checksum OK."

mkdir -p "$BIN"
mv -f "$WORK/lp.pyz" "$BIN/lp.pyz"
cat > "$BIN/lp.new" <<EOF
#!/bin/sh
# LogicPacks Spaces lp (installed by lp.sh). Python: $PY
exec "$PY" "$BIN/lp.pyz" "\$@"
EOF
chmod 755 "$BIN/lp.new"; mv -f "$BIN/lp.new" "$BIN/lp"
# same tool under a name no OS command uses (macOS/Linux ship /usr/bin/lp, the printer command)
cp -f "$BIN/lp" "$BIN/logicpacks"; chmod 755 "$BIN/logicpacks"
# remember the update manifest when it is not the default
case "$MAN" in
  https://downloads.logicpacks.io/*) ;;
  *) "$PY" - "$LP_DIR/config.json" "$MAN" <<'PY'
import json, os, sys
p, url = sys.argv[1], sys.argv[2]
try:
    c = json.load(open(p))
except Exception:
    c = {}
c["update_url"] = url
open(p, "w").write(json.dumps(c, indent=2) + "\n")
os.chmod(p, 0o600)
PY
  ;;
esac

# ---------------------------------------------------------------- PATH
LINE='export PATH="$HOME/.logicpacks/bin:$PATH"  # LogicPacks lp (before /usr/bin/lp, the printer command)'
if [ "${LP_NO_MODIFY_PATH:-}" != "1" ]; then
  for rc in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.profile"; do
    case "$rc" in
      */.zshrc) [ "$OS" = "Darwin" ] || [ -f "$rc" ] || continue ;;
      */.bash_profile) [ -f "$rc" ] || continue ;;
    esac
    if ! grep -qs '\.logicpacks/bin' "$rc"; then printf '\n%s\n' "$LINE" >> "$rc"; say "Added ~/.logicpacks/bin to PATH in $rc"; fi
  done
fi

"$BIN/lp" --version >/dev/null 2>&1 || fail "lp was installed but does not run: $BIN/lp --version"
# the vetted crypto library lp uses (pyca/cryptography), once per Python, into ~/.logicpacks/lib/py3X
CRYPTO="$(PYTHONPATH="$BIN/lp.pyz" "$PY" -m lp.deps)" || fail "could not install the 'cryptography' library for $PY (see above)."
say "Crypto library: $CRYPTO"
say "Installed $("$BIN/lp" --version) at $BIN/lp (also as $BIN/logicpacks)"
say "Open a new shell (or run: export PATH=\"\$HOME/.logicpacks/bin:\$PATH\") so \`lp\` is LogicPacks, not the printer command."
