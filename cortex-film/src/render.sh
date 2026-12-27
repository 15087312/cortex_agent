#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -d work/node_modules/gsap ]]; then npm install --prefix work --no-audit --no-fund --ignore-scripts gsap@3.13.0; fi
if [[ -x ../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0 ]]; then
 ff=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
else ff=ffmpeg; fi
node src/motion.cjs 30
bash src/build.sh
./work/film 3840 30 0 1440 2 | "$ff" -nostdin -loglevel warning -y -f rawvideo -pix_fmt rgba -s 3840x2160 -framerate 30 -i pipe:0 -an -vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd+full_chroma_int,format=yuv420p' -colorspace bt709 -color_trc bt709 -color_primaries bt709 -c:v libx264 -threads 8 -preset fast -crf 15 -g 60 -force_key_frames '2,4,8,12,16,20,22.5,26,30,32.7,34,36,40,44' work/picture.mp4
