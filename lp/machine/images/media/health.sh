#!/usr/bin/env bash
# outcome: speech is synthesized, muxed into a video with ffmpeg, transcribed back by faster-whisper, and an image is made with ImageMagick
. /opt/lp/lib.sh
d=$(mktemp -d)
espeak-ng -w $d/say.wav "hello from the logic packs media machine" || die espeak
ffmpeg -loglevel error -y -f lavfi -i testsrc=size=320x240:rate=25 -i $d/say.wav -shortest -c:v libx264 -pix_fmt yuv420p -c:a aac $d/clip.mp4 || die ffmpeg
dur=$(ffprobe -v error -show_entries format=duration -of csv=p=0 $d/clip.mp4)
txt=$(lp-whisper $d/clip.mp4 --model tiny --lang en 2>/dev/null | tr 'A-Z' 'a-z')
echo "$txt" | grep -q "media machine\|hello" || die "whisper transcript unexpected: $txt"
magick -size 64x64 xc:red $d/x.png 2>/dev/null || convert -size 64x64 xc:red $d/x.png || die imagemagick
yv=$(yt-dlp --version) || die yt-dlp
echo "HEALTH OK media clip=${dur}s whisper=\"$(echo $txt | head -c 80)\" yt-dlp=$yv imagemagick=ok"
