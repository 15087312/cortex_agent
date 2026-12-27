#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
bash take2/build.sh
./work/live/film 2 4.8 6.7 9 12 14.7 17.8 21.7 25 27 29 31 34 36.9 38.6 42 45.4 48 51 55 58 61.9 64.7 67 70 74.4 77.5 79 82.4 85.5 86.7 88 89.5 90.5 91.9 94.8
