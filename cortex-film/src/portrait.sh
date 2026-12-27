#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -x ../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0 ]]; then
 ff=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
else ff=ffmpeg; fi
./work/film -1080 30 0 840 3 | "$ff" -nostdin -loglevel warning -y -f rawvideo -pix_fmt rgba -s 1080x1920 -framerate 30 -i pipe:0 -i work/portrait.wav -c:a aac -b:a 256k -vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd+full_chroma_int,format=yuv420p' -colorspace bt709 -color_trc bt709 -color_primaries bt709 -c:v libx264 -threads 6 -preset fast -crf 15 -g 60 -movflags +faststart -metadata title="Cortex Agent ｜ 最后一步 · 竖版" export/Cortex-Agent-Vertical.mp4
