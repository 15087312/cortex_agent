#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
python take5/voice_wave.py
python take5/build.py
exec 2>work/iris/render.log
work/iris/film 3840 30 0 2820 1 | ffmpeg -hide_banner -loglevel error -y -f rawvideo -pix_fmt rgba -s 3840x2160 -r 30 -i - -vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd+full_chroma_int,format=yuv420p' -colorspace bt709 -color_primaries bt709 -color_trc bt709 -c:v h264_videotoolbox -b:v 43M -g 45 -movflags +faststart work/iris/picture.mp4
