#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p export/code work/code
clang++ -std=c++17 -O3 -Wno-deprecated-declarations -fobjc-arc -framework Cocoa -framework Metal -framework MetalPerformanceShaders -framework CoreText take3/film.mm -o work/code/film
if [[ "${1:-}" == still ]]; then
 shift; work/code/film 1280 30 0 "$#" 1 "$@"; exit
fi
w=${1:-1920}; aa=${2:-1}; preset=${3:-fast}
if [[ $w == 1920 ]]; then k=1080p; else k=4K; fi
export PATH="/opt/homebrew/bin:$PATH"
ff=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
work/code/film "$w" 30 0 1440 "$aa" | "$ff" -nostdin -loglevel warning -y -f rawvideo -pix_fmt rgba -s "${w}x$((w*9/16))" -framerate 30 -i pipe:0 -i work/full.wav -vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd+full_chroma_int,format=yuv420p' -colorspace bt709 -color_trc bt709 -color_primaries bt709 -c:v libx264 -threads 8 -preset "$preset" -crf 15 -g 60 -c:a aac -b:a 256k -movflags +faststart -metadata title="Cortex Agent · 漏掉的那一行" -metadata comment="编程实测 · Cortex 0.2.4 · Agent" "export/code/Cortex-Coding-$k.mp4"
