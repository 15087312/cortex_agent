#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
ff=/opt/anaconda3/bin/ffmpeg
work=work/final
width=${1:-1920}
height=$((width*9/16))
fps=24
score=$(find "$work/audio" -maxdepth 1 -name 'music-*.wav' -print -quit)
pet=$(find "$work/service/data/output" -maxdepth 1 -name 'pet_tts_1798415050659*.wav' -print -quit)
variant=${2:-1080p}
clang++ -std=c++17 -fobjc-arc -O3 -framework Cocoa -framework CoreText take4/film.mm -o "$work/film"
/opt/anaconda3/envs/ai_backend/bin/python take4/mix.py
"$work/film" "$width" "$fps" | \
"$ff" -hide_banner -nostdin -loglevel warning -y -f rawvideo -pix_fmt rgba -s "${width}x${height}" -r "$fps" -i - -i "$work/audio/mix.wav" \
-vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd+full_chroma_int,format=yuv420p' -colorspace bt709 -color_primaries bt709 -color_trc bt709 \
-c:v libx264 -threads 8 -crf 17 -preset fast -g 48 -c:a aac -b:a 224k -movflags +faststart -metadata title='Cortex · 一次许愿' \
"export/final/Cortex-Once-$variant.mp4"
