#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
ff=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
target="export/code/Cortex-Coding-$1.mp4"
ffprobe -v error -show_entries stream=codec_name,height,width,r_frame_rate,nb_frames,pix_fmt,color_space,duration,sample_rate,channels:format=size,duration "$target"
"$ff" -nostdin -hide_banner -v error -xerror -i "$target" -f null -
"$ff" -nostdin -hide_banner -v error -y -i "$target" -an -vf "select='eq(mod(n,60),30)',scale=384:216,tile=4x6" -q:v 2 -frames:v 1 "work/code/sheet-$1.jpg"
"$ff" -nostdin -hide_banner -i "$target" -vn -af ebur128=peak=true -f null - 2>&1 |tail -13
