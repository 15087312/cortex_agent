#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p work/product export/product

ffmpeg_cmd=ffmpeg
if [[ -x ../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0 ]]; then
  ffmpeg_cmd=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
fi
if [[ ! -s work/product/audio.wav || ! -s work/product/captions.srt || src/product_audio.py -nt work/product/audio.wav ]]; then
  python_cmd=python3
  if [[ -x /opt/anaconda3/bin/python ]]; then python_cmd=/opt/anaconda3/bin/python; fi
  "$python_cmd" src/product_audio.py
fi
bash src/build.sh
export CORTEX_PRODUCT_CUT=1

width=${1:-1920}
height=$((width * 9 / 16))
fps=30
output="export/product/Cortex-Agent-${height}p.mp4"
staged="work/product/Cortex-Agent-${height}p.mp4"

./work/film "$width" "$fps" 0 $((88 * fps)) 1 |   "$ffmpeg_cmd" -loglevel warning -nostdin -y -f rawvideo -pix_fmt rgba     -video_size "${width}x${height}" -framerate "$fps" -i pipe:0     -i work/product/audio.wav     -vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd,format=yuv420p'     -c:v libx264 -threads 7 -preset fast -crf 17 -g 60 -colorspace bt709 -color_primaries bt709 -color_trc bt709     -c:a aac -b:a 256k -c:s mov_text -metadata:s:s:0 language=zho -disposition:s:0 0 -movflags +faststart -metadata title="Cortex Agent ｜ 从一句话开始" "$staged"

ffmpeg -v error -xerror -i "$staged" -f null -
mv "$staged" "$output"
cp work/product/captions.srt export/product/Cortex-Agent.zh.srt

./work/film 1920 "$fps" 0 1 2 85.2
sips -s format jpeg -s formatOptions 94 work/product/f08520.png --out export/product/Cortex-Agent-Cover.jpg
