#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
work=work/iris
out=export/iris
film_title="Cortex · 一句话之后"
cp assets/iris-cover.jpg "$out/Cortex-一句话之后.jpg"
python take5/subs.py
for title in Narration Cinema; do
 ffmpeg -y -loglevel error -i "$work/audio/$title.wav" -c:a aac -ar 48000 -b:a 288k "$work/$title.m4a"
done
ffmpeg -v error -y -i "$work/picture.mp4" -i "$work/Narration.m4a" -i "$work/Cinema.m4a" -i "$out/Cortex-zh.srt" -map 0:v -map 1:a -map 2:a -map 3:s -c copy -c:s mov_text -disposition:s:0 0 -disposition:a:0 default -disposition:a:1 0 -metadata:s:a:0 language=zho -metadata:s:a:1 language=zho -metadata:s:a:0 handler_name="Serena 中文讲解" -metadata:s:a:1 handler_name="音乐与桌宠对话" -metadata:s:s:0 language=zho -metadata:s:s:0 handler_name="简体中文 · 讲解" -metadata title="$film_title" -movflags +faststart "$out/Cortex-Iris-4K.mp4"
publish(){
 ffmpeg -loglevel error -y -i "$work/picture-hd.mp4" -i "$work/$1.m4a" -i "$2" -map 0:v -map 1:a -map 2:s -c copy -c:s mov_text -disposition:s:0 0 -metadata:s:a:0 language=zho -metadata:s:s:0 language=zho -metadata:s:s:0 handler_name="简体中文" -metadata title="$film_title · $4" -movflags +faststart "$out/Cortex-$3-1080p.mp4"
}
publish Narration "$out/Cortex-zh.srt" Serena 中文讲解
publish Cinema "$work/pet.srt" Cinema 音乐与桌宠对话
