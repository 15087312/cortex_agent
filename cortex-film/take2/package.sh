#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
dest=export/live
encoder=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
if [[ ! -x "$encoder" ]]; then encoder=ffmpeg; fi
"$encoder" -v error -y -i work/live/native.webm -t 34.5 -an -vf 'scale=1320:800:flags=lanczos,format=yuv420p' -c:v libx264 -preset fast -crf 15 -movflags faststart -metadata title="Cortex ｜ 对话页面原始录屏（Mock API）" "$dest/Cortex-Client.mp4"
"$encoder" -v error -y -i "$dest/Cortex-Agent-Live.mp4" -c:v libx264 -threads 8 -preset fast -crf 20 -g 60 -pix_fmt yuv420p -colorspace bt709 -color_primaries bt709 -color_trc bt709 -c:a copy -movflags +faststart "$dest/Cortex-Agent-1080p.mp4"
cp work/live/after.png "$dest/海边放映夜.png"
for item in "$dest"/*.mp4; do
 ffmpeg -v error -xerror -i "$item" -f null -
 ffprobe -v error -show_entries stream=codec_type,width,height,r_frame_rate,nb_frames,duration:format=filename,duration,size -of compact "$item"
done
