#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
clang++ -std=c++17 -O3 -Wno-deprecated-declarations -fobjc-arc -framework Cocoa -framework Metal -framework MetalPerformanceShaders -framework CoreText take2/film.mm -o work/live/film
