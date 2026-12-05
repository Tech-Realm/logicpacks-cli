#!/usr/bin/env bash
# outcome: ComfyUI makes a short clip (Wan 2.2 TI2V 5B, 49 frames 640x352) on the GPU and it is a valid video
. /opt/lp/lib.sh
gpu_present || die "no GPU"
r=$(lp-comfy run /opt/lp/comfy/workflows/wan22-ti2v-5b.json --out /work/health --timeout 1500 2>&1) || die "workflow failed: $r"
f=$(echo "$r" | python3 -c 'import json,sys;print(json.load(sys.stdin)["files"][0])')
fr=$(ffprobe -v error -count_frames -select_streams v:0 -show_entries stream=nb_read_frames,width,height -of csv=p=0 "$f")
[ -n "$fr" ] || die "not a video: $f"
echo "HEALTH OK comfyui wan2.2-5b $(nvidia-smi --query-gpu=name --format=csv,noheader) video=$f frames(w,h,n)=$fr $(echo "$r" | grep -o '"seconds": [0-9.]*')"
