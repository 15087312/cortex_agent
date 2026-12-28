#!/bin/bash
set -eu
python take5/build.py
work/iris/film 960 30 0 "$#" 1 "$@"
