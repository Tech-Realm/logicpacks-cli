# shellcheck shell=bash
# The Python that runs the plugin helper (not the one inside lpc's venv): ASDF_LPC_PYTHON, then python3, then python.
asdf_lpc_python() {
  local c
  if [ -n "${ASDF_LPC_PYTHON:-}" ] && ! command -v "$ASDF_LPC_PYTHON" >/dev/null 2>&1; then
    echo "asdf-lpc: ASDF_LPC_PYTHON $ASDF_LPC_PYTHON is not an installed Python (not found)" >&2
    return 2
  fi
  for c in "${ASDF_LPC_PYTHON:-}" python3 python; do
    [ -n "$c" ] || continue
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
      command -v "$c"
      return 0
    fi
  done
  echo "asdf-lpc: needs Python >= 3.9 (python3 on PATH, or set ASDF_LPC_PYTHON)" >&2
  return 2
}
