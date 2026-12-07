#!/bin/bash
# md → LaTeX 片段。用法: tools/build_md.sh md/ch_01.md [输出.tex]
#
# 注意:
#  1) 只生成片段（不加 -s），preamble 仍由 book/css.tex 负责。
#  2) 输出必须落在原章节同一个目录（如 book/content/part0/），
#     否则 \includegraphics 等相对路径会按输出文件所在目录解析而失效。
set -euo pipefail
cd "$(dirname "$0")/.."
src="${1:?用法: tools/build_md.sh <in.md> [out.tex]}"
out="${2:-${src%.md}.gen.tex}"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

pandoc "$src" \
  -f markdown-smart-tex_math_dollars \
  -t latex --wrap=none \
  --lua-filter=tools/md2tex.lua \
  -o "$tmp"

{
  echo "% 本文件由 tools/build_md.sh 从 $src 自动生成，请勿手改。"
  # pandoc 的 LaTeX writer 在紧凑列表里会输出 \tightlist，标准模板自带定义，片段模式自行补上
  echo '\providecommand{\tightlist}{}'
  # 代码行折行时 minted(fvextra) 默认会在续行画一个数学字体箭头，生成物里关掉
  echo '\setminted{breaksymbolleft={},breaksymbolright={}}'
  cat "$tmp"
} > "$out"

echo "生成 $out ($(wc -l < "$out") 行)"
