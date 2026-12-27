#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -x ../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0 ]]; then
 ff=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
else ff=ffmpeg; fi
"$ff" -loglevel error -y -i work/picture.mp4 -i work/full.wav -map 0:v:0 -map 1:a:0 -c:v copy -c:a aac -b:a 256k -movflags +faststart -metadata title="Cortex Agent ｜ 最后一步" export/Cortex-Agent-4K.mp4
"$ff" -loglevel error -y -i export/Cortex-Agent-4K.mp4 -vf scale=1920:1080:flags=lanczos -pix_fmt yuv420p -colorspace bt709 -color_trc bt709 -color_primaries bt709 -c:v libx264 -preset fast -crf 16 -g 60 -c:a copy -movflags +faststart export/Cortex-Agent-1080p.mp4
