#!/usr/bin/env bash
# train-llm on Linux + NVIDIA (pytorch base image: torch + CUDA already there)
. /opt/lp/lib.sh
say "train-llm: packages"
apt_install git ca-certificates curl rsync
PY=$(command -v python3 || command -v python)
reach_host huggingface.co || die "huggingface.co unreachable from this host (models download from there); try another machine"
hb; say "train-llm: python libs"
retry $PY -m pip -q install "transformers>=4.46,<5" "peft>=0.13" "bitsandbytes>=0.44" accelerate sentencepiece protobuf "huggingface_hub>=0.26,<1.0" "brotli>=1.1" >>"$LP_LOG" 2>&1 || die "pip train libs"
hb; say "train-llm: llama.cpp GGUF converter"
[ -d /opt/llama.cpp ] || retry git clone -q --depth 1 https://github.com/ggml-org/llama.cpp /opt/llama.cpp >>"$LP_LOG" 2>&1 || die "llama.cpp clone"
retry $PY -m pip -q install -e /opt/llama.cpp/gguf-py mistral-common >>"$LP_LOG" 2>&1 || die "gguf-py"
install -m 755 /opt/lp/image/lp-train-llm /opt/lp/bin/lp-train-llm; ln -sf /opt/lp/bin/lp-train-llm /usr/local/bin/lp-train-llm
sed -i "1s|.*|#!$PY|" /opt/lp/bin/lp-train-llm
mkdir -p /work /models
say "train-llm: ready $($PY -c 'import torch,transformers,peft;print("torch",torch.__version__,"transformers",transformers.__version__,"peft",peft.__version__)')"
