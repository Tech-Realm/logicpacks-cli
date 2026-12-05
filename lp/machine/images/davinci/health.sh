#!/usr/bin/env bash
# outcome: Resolve (free) builds a timeline from two clips and renders it on the GPU; the output is a valid video
. /opt/lp/lib.sh
gpu_present || die "no GPU"
in=/work/resolve/health-in; out=/work/resolve/health-out; rm -rf $in $out; mkdir -p $in $out
for c in red blue; do
  ffmpeg -loglevel error -y -f lavfi -i "color=c=$c:size=1920x1080:rate=24:duration=3,drawtext=text='lp $c':fontsize=120:x=200:y=400:fontcolor=white" \
    -f lavfi -i sine=frequency=440:duration=3 -c:v dnxhd -profile:v dnxhr_lq -pix_fmt yuv422p -c:a pcm_s16le $in/$c.mov 2>/dev/null \
  || ffmpeg -loglevel error -y -f lavfi -i "color=c=$c:size=1920x1080:rate=24:duration=3" -f lavfi -i sine=frequency=440:duration=3 \
    -c:v dnxhd -profile:v dnxhr_lq -pix_fmt yuv422p -c:a pcm_s16le $in/$c.mov || die "ffmpeg test clips"
done
chown -R editor:editor /work
( for i in $(seq 1 400); do nvidia-smi --query-compute-apps=process_name,used_memory --format=csv,noheader 2>/dev/null; sleep 1; done ) > /tmp/lp-gpu-apps.log 2>&1 &
mon=$!
r=$(lp-resolve render $in $out 2>&1); kill $mon 2>/dev/null
echo "$r" | grep -q "^ok " || die "render failed: $(echo "$r" | tail -5)"
f=$(ls $out/lp_render* 2>/dev/null | head -1); [ -n "$f" ] || die "no output file"
n=$(ffprobe -v error -count_frames -select_streams v:0 -show_entries stream=nb_read_frames -of csv=p=0 "$f")
[ "${n:-0}" -ge 140 ] || die "expected ~144 frames, got $n"
g=$(grep -i resolve /tmp/lp-gpu-apps.log | sort -t, -k2 -h | tail -1)
[ -n "$g" ] || die "Resolve never appeared as a GPU compute process"
echo "HEALTH OK davinci Resolve $(cat /opt/resolve/LP_VERSION) $(echo "$r" | grep '^ok') out=$(basename $f) frames=$n gpu_proc=\"$g\" $(nvidia-smi --query-gpu=name --format=csv,noheader)"
