#!/bin/bash
set -e
mkdir -p work export
clang++ -std=c++17 -O3 -Wno-deprecated-declarations -fobjc-arc -framework Cocoa -framework Metal -framework MetalPerformanceShaders -framework CoreText src/film.mm -o work/film
