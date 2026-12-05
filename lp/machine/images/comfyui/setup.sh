#!/usr/bin/env bash
. /opt/lp/lib.sh
say "comfyui: packages"
apt_install ca-certificates curl git ffmpeg libgl1 libglib2.0-0
PY=$( [ -x /opt/conda/bin/python3 ] && echo /opt/conda/bin/python3 || command -v python3)
if [ ! -d /opt/comfy/ComfyUI ]; then
  mkdir -p /opt/comfy && git clone -q --depth 1 https://github.com/comfyanonymous/ComfyUI /opt/comfy/ComfyUI || die "clone ComfyUI"
fi
hb; say "comfyui: python deps"
# current ComfyUI (comfy_kitchen) needs torch >= 2.7; cu126 wheels run on any host driver >= 525 (CUDA 12 minor-version compat)
if ! $PY -c 'import torch,sys; v=tuple(int(x) for x in torch.__version__.split("+")[0].split(".")[:2]); sys.exit(0 if v>=(2,7) else 1)' 2>/dev/null; then
  say "upgrading torch (cu126)"
  retry $PY -m pip -q install --upgrade torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu126 >>"$LP_LOG" 2>&1 || die "pip torch"
fi
cd /opt/comfy/ComfyUI && retry $PY -m pip -q install -r requirements.txt huggingface_hub >>"$LP_LOG" 2>&1 || die "pip ComfyUI"
mkdir -p /opt/lp/comfy/workflows /work
cp /opt/lp/image/workflows/*.json /opt/lp/comfy/workflows/ 2>/dev/null
install -m 755 /opt/lp/image/lp-comfy /opt/lp/bin/lp-comfy && sed -i "1s|.*|#!$PY|" /opt/lp/bin/lp-comfy && ln -sf /opt/lp/bin/lp-comfy /usr/local/bin/lp-comfy
hb; say "comfyui: models wan22-5b"
lp-comfy models wan22-5b || die "model download"
lp-comfy start
say "comfyui: ready"
