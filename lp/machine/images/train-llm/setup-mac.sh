#!/usr/bin/env bash
# train-llm on Apple Silicon (bare folder machine; MLX uses the Mac's GPU). Heavy parts live in the shared model cache
# ($LP_MODEL_CACHE, default ~/.cache/lp-models) so they install once, not per machine.
set -o pipefail
: "${LP_ROOT:?}" "${LP_LOG:=$LP_ROOT/log/setup.log}"
C=${LP_MODEL_CACHE:-$HOME/.cache/lp-models}; mkdir -p "$C" "$LP_ROOT/lp/bin"
say() { echo "[lp $(date -u +%H:%M:%S)] $*"; }
die() { echo "LP_FAIL: $*" >&2; tail -n 25 "$LP_LOG" >&2 2>/dev/null; exit 1; }
PY=$(command -v python3.12 || command -v python3.11 || command -v python3)
V=$C/venv-mlx
if [ ! -x "$V/bin/python" ] || ! "$V/bin/python" -c 'import mlx_lm' 2>/dev/null; then
  say "train-llm: MLX venv in $V (one time)"
  "$PY" -m venv "$V" || die venv
  "$V/bin/pip" -q install --no-cache-dir --upgrade pip >>"$LP_LOG" 2>&1
  "$V/bin/pip" -q install --no-cache-dir "mlx-lm>=0.31" sentencepiece protobuf >>"$LP_LOG" 2>&1 || die "pip mlx-lm"
fi
# GGUF export on a Mac is opt-in (LP_GGUF=1): it needs torch + llama.cpp (~1.5 GB)
if [ "${LP_GGUF:-0}" = 1 ] && [ ! -f "$C/llama.cpp/convert_hf_to_gguf.py" ]; then
  say "train-llm: llama.cpp GGUF converter (one time)"
  git clone -q --depth 1 https://github.com/ggml-org/llama.cpp "$C/llama.cpp" >>"$LP_LOG" 2>&1 || die "llama.cpp clone"
fi
if [ "${LP_GGUF:-0}" = 1 ]; then
  "$V/bin/python" -c 'import gguf, torch' 2>/dev/null || "$V/bin/pip" -q install --no-cache-dir torch -e "$C/llama.cpp/gguf-py" >>"$LP_LOG" 2>&1 || die "gguf-py + torch"
fi
ln -sfn "$V" "$LP_ROOT/venv"
cp "$LP_ROOT/lp/image/lp-train-llm" "$LP_ROOT/lp/bin/lp-train-llm"
sed -i '' "1s|.*|#!$V/bin/python|" "$LP_ROOT/lp/bin/lp-train-llm"; chmod +x "$LP_ROOT/lp/bin/lp-train-llm"
say "train-llm: ready mlx $("$V/bin/python" -c 'import mlx.core as m;print(m.__version__)') on $(sysctl -n machdep.cpu.brand_string)"
