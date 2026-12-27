#!/bin/bash
set -eo pipefail
cd "$(dirname "$0")/.."
for file in export/*.mp4; do
  echo "$file"
  ffmpeg -nostdin -v error -xerror -i "$file" -f null -
  ffprobe -v error -show_entries stream=codec_name,width,height,avg_frame_rate,nb_frames,duration,pix_fmt,color_space,sample_rate,channels,start_time -of compact "$file"
  ffmpeg -nostdin -hide_banner -i "$file" -vn -filter:a ebur128=peak=true -f null - 2>&1 | tail -12
done
