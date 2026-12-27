#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p work/core export/core
ffmpeg_cmd=ffmpeg
if [[ -x ../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0 ]]; then
 ffmpeg_cmd=../_mptlibs/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0
fi
python_cmd=python3
if [[ -x /opt/anaconda3/bin/python ]]; then
 python_cmd=/opt/anaconda3/bin/python
fi
export CORTEX_CORE_CUT=1
"$python_cmd" src/core_mix.py
bash src/build.sh

render() {
  local width="$1" dimensions="$2" bitrate="$3" samples="$4" filename="$5"
  ./work/film "$width" 30 0 1440 "$samples" |     "$ffmpeg_cmd" -nostdin -loglevel warning -y       -f rawvideo -pix_fmt rgba -s "$dimensions" -framerate 30 -i pipe:0       -i work/core/score.wav -vf 'scale=in_range=full:out_range=tv:out_color_matrix=bt709:flags=accurate_rnd+full_chroma_int,format=yuv420p'       -color_range tv -colorspace bt709 -color_trc bt709 -color_primaries bt709       -c:v h264_videotoolbox -b:v "$bitrate" -g 60 -c:a aac -b:a 256k       -movflags +faststart -metadata title="Cortex Agent ｜ 回执丢失之后" "$filename"
}
case "${1:-all}" in
  wide|all)
    render 3840 3840x2160 48M 2 export/core/Cortex-Core-4K.mp4
    "$ffmpeg_cmd" -nostdin -loglevel warning -y -i export/core/Cortex-Core-4K.mp4        -vf scale=1920:1080:flags=lanczos -pix_fmt yuv420p -colorspace bt709 -color_trc bt709 -color_primaries bt709        -c:v libx264 -threads 6 -preset fast -crf 17 -g 60 -c:a copy -movflags +faststart export/core/Cortex-Core-1080p.mp4
    ;;
  vertical) ;;
  *) exit 2 ;;
esac
if [[ "${1:-all}" != wide ]]; then
  render -1080 1080x1920 16M 2 export/core/Cortex-Core-Vertical.mp4
fi
