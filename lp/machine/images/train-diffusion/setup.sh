#!/usr/bin/env bash
. /opt/lp/lib.sh
say "train-diffusion: packages"
apt_install git ca-certificates curl rsync libgl1 libglib2.0-0
PY=$(command -v python3 || command -v python)
reach_host huggingface.co || die "huggingface.co unreachable from this host (models download from there); try another machine"
hb; say "train-diffusion: ai-toolkit"
[ -d /opt/ai-toolkit ] || retry git clone -q --depth 1 https://github.com/ostris/ai-toolkit /opt/ai-toolkit >>"$LP_LOG" 2>&1 || die "ai-toolkit clone"
cd /opt/ai-toolkit && git submodule update -q --init --recursive >>"$LP_LOG" 2>&1
# keep the image's torch (matched to its CUDA); install the rest
grep -viE '^(torch|torchvision|torchaudio)([=<> ]|$)' requirements.txt > /tmp/req.txt
retry $PY -m pip -q install -r /tmp/req.txt "huggingface_hub[hf_transfer]>=0.26,<1.0" "brotli>=1.1" pillow >>"$LP_LOG" 2>&1 || die "pip ai-toolkit"
install -m 755 /opt/lp/image/lp-train-diffusion /opt/lp/bin/lp-train-diffusion; ln -sf /opt/lp/bin/lp-train-diffusion /usr/local/bin/
sed -i "1s|.*|#!$PY|" /opt/lp/bin/lp-train-diffusion
mkdir -p /work /models
say "train-diffusion: ready $($PY -c 'import torch,diffusers;print("torch",torch.__version__,"diffusers",diffusers.__version__)')"
