#!/bin/bash
set -e
width=$1;shift
./work/film $width 30 0 $# 1 "$@"
