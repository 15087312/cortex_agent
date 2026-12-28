#!/bin/bash
set -eu -o pipefail
cd "$(dirname "$0")/.."
for f in export/iris/*.mp4; do
 echo "Decode $f"
 ffmpeg -xerror -hide_banner -loglevel error -i "$f" -map 0:v -map '0:a?' -f null -
done
for f in export/iris/Cortex-*-1080p.mp4; do
 echo "Loudness $f"
 ffmpeg -nostats -hide_banner -i "$f" -vn -af ebur128=peak=true -f null - 2>&1|tail -13
done
ffmpeg -hide_banner -v error -y -i export/iris/Cortex-Serena-1080p.mp4 -map 0:s -c:s srt work/iris/check.srt
python - <<'PY'
from pathlib import Path
a=Path('export/iris/Cortex-zh.srt').read_text().strip()
b=Path('work/iris/check.srt').read_text().strip()
assert a==b
print("字幕回读一致。")
PY
