#!/usr/bin/env bash
. /opt/lp/lib.sh
say "media: packages"
apt_install ca-certificates curl ffmpeg imagemagick espeak-ng sox python3 python3-venv python3-pip xz-utils
hb
python3 -m venv /opt/lp/venv
/opt/lp/venv/bin/pip -q install -U pip >>"$LP_LOG" 2>&1
retry /opt/lp/venv/bin/pip -q install faster-whisper==1.1.0 "av==13.1.0" requests yt-dlp >>"$LP_LOG" 2>&1 || die "pip faster-whisper/yt-dlp"
ln -sf /opt/lp/venv/bin/yt-dlp /usr/local/bin/yt-dlp
cat > /opt/lp/bin/lp-whisper <<'PY'
#!/opt/lp/venv/bin/python
"""lp-whisper <audio/video> [--model tiny|base|small|medium|large-v3] [--lang en]: transcript to stdout + .srt next to the input"""
import argparse, os, sys
from faster_whisper import WhisperModel
a = argparse.ArgumentParser(); a.add_argument("src"); a.add_argument("--model", default="small"); a.add_argument("--lang")
a = a.parse_args()
dev = "cuda" if os.path.exists("/dev/nvidia0") else "cpu"
m = WhisperModel(a.model, device=dev, compute_type="float16" if dev == "cuda" else "int8")
segs, info = m.transcribe(a.src, language=a.lang, vad_filter=True)
ts = lambda t: "%02d:%02d:%02d,%03d" % (t // 3600, t % 3600 // 60, t % 60, (t - int(t)) * 1000)
srt = []
for i, s in enumerate(segs, 1):
    print(s.text.strip()); sys.stdout.flush()
    srt.append("%d\n%s --> %s\n%s\n" % (i, ts(s.start), ts(s.end), s.text.strip()))
open(os.path.splitext(a.src)[0] + ".srt", "w").write("\n".join(srt))
print("lang=%s device=%s model=%s" % (info.language, dev, a.model), file=sys.stderr)
PY
chmod +x /opt/lp/bin/lp-whisper; ln -sf /opt/lp/bin/lp-whisper /usr/local/bin/lp-whisper
mkdir -p /work
say "media: ready $(ffmpeg -version | head -1)"
