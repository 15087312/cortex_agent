#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
sed 's/ typography();/ cover();/' take3/film.mm >work/code/cover.mm
clang++ -std=c++17 -O3 -Itake3 -Wno-deprecated-declarations -fobjc-arc -framework Cocoa -framework Metal -framework MetalPerformanceShaders -framework CoreText work/code/cover.mm -o work/code/cover
work/code/cover 3840 30 0 1 5 10.26
../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0 -y -v error -i work/code/f01026.png -q:v 2 -pix_fmt yuvj444p -frames:v 1 export/code/Cortex-Cover.jpg
