#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
dest=export/live
mkdir -p "$dest" work/live
encoder=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
if [[ ! -x "$encoder" ]]; then encoder=ffmpeg; fi
if [[ ! -f work/live/mix.wav || take2/mix.py -nt work/live/mix.wav ]];then python take2/mix.py; fi
bash take2/build.sh
./work/live/film | "$encoder" -hide_banner -loglevel warning -nostdin -y -f rawvideo -pix_fmt rgba -video_size 1920x1080 -framerate 30 -i pipe:0 -i work/live/mix.wav -vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd,format=yuv420p' -af volume=-0.9dB -c:v libx264 -threads 7 -preset fast -crf 15 -g 60 -colorspace bt709 -color_primaries bt709 -color_trc bt709 -c:a aac -b:a 256k -movflags +faststart -metadata title="Cortex Agent ｜ 海边放映夜" -metadata comment="原版 Cortex 客户端，Mock API 剧本演示。桌面输入由浏览器自动化完成。" work/live/final.mp4
ffmpeg -v error -xerror -i work/live/final.mp4 -f null -
mv work/live/final.mp4 "$dest/Cortex-Agent-Live.mp4"
