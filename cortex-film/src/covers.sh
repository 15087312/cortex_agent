#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
./work/film 3840 30 0 1 6 9.8
./work/film -1080 30 0 1 6 9.8
for origin in f v; do
 name=Cover
 if [[ "$origin" == v ]]; then name=Vertical-Cover; fi
 sips -s format jpeg -s formatOptions 95 "work/${origin}00980.png" --out "export/Cortex-Agent-$name.jpg"
done
