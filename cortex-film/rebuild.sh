#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p work export
if [[ -x /opt/anaconda3/bin/python ]]; then
 /opt/anaconda3/bin/python src/mix.py
else
 python3 src/mix.py
fi
bash src/render.sh
bash src/portrait.sh
bash src/package.sh
bash src/covers.sh
bash src/check.sh
