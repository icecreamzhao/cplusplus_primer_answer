#!/bin/bash
# 用法: ./build.sh cpp11
set -e
cd "$(dirname "$0")"

build() {
    local target=$1
    echo "=== $target.svg to pdf ==="
    rsvg-convert -f pdf -o book/img/$target.pdf book/img/$target.svg
    echo "=== $target 完成: $target.pdf ==="
}

build $1