#!/bin/bash
# 编译 C++ Primer 双语书 — A4 和 A6 两个版本
# 用法: ./build.sh [a4|a6|all]
set -e
cd "$(dirname "$0")"

build() {
    local target=$1
    echo "=== 编译 $target 版本 ==="
    rm -f "$target.aux" "$target.log" "$target.toc" "$target.out"
    # 三遍编译: etoc 局部目录/交叉引用需要多遍收敛
    xelatex -shell-escape -interaction=nonstopmode "$target.tex"
    xelatex -shell-escape -interaction=nonstopmode "$target.tex"
    echo "=== $target 完成: $target.pdf ==="
}

case "${1:-all}" in
    a4)   build book ;;
    a6)   build book-a6 ;;
    all)  build book; build book-a6 ;;
    *)    echo "用法: $0 [a4|a6|all]"; exit 1 ;;
esac
