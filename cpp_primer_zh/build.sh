#!/bin/bash
# 编译 C++ Primer 双语书 — A4 和 A6 两个版本
# 用法: ./build.sh [a4|a6|all] [--no-gate] [--serial] [--fmt-check] [--fresh]
set -e
cd "$(dirname "$0")"

# ---------------------------------------------------------------------------
# md 源 → LaTeX 生成物
# 左边是源（手写，纳入 git），右边是生成物（与原章节同目录，相对路径才不失效）；
# 生成物不要手改，改 md 后重跑本脚本。新增 md 章节时在这里加一行。
# ---------------------------------------------------------------------------
MD_JOBS=(
    "md/preface.md:book/content/preface.gen.tex"
    "md/ch_01.intro.md:book/content/part0/ch_01.intro.gen.tex"
    "md/ch_01.md:book/content/part0/ch_01.gen.tex"
    "md/part_01.md:book/content/part1/part_01.gen.tex"
    "md/ch_02.intro.md:book/content/part1/ch_02.intro.gen.tex"
    "md/ch_02.md:book/content/part1/ch_02.gen.tex"
    "md/ch_03.intro.md:book/content/part1/ch_03.intro.gen.tex"
    "md/ch_03.md:book/content/part1/ch_03.gen.tex"
    "md/ch_04.intro.md:book/content/part1/ch_04.intro.gen.tex"
    "md/ch_04.md:book/content/part1/ch_04.gen.tex"
)

GATE=1
PARALLEL=1
FMTCHECK=0
FRESH=0
for arg in "$@"; do
    case "$arg" in
        --no-gate) GATE=0 ;;
        --serial)  PARALLEL=0 ;;
        --fmt-check) FMTCHECK=1 ;;
        --fresh)   FRESH=1 ;;
    esac
done

gen_md() {
    local job src out
    for job in "${MD_JOBS[@]}"; do
        src="${job%%:*}"
        out="${job##*:}"
        [ -f "$src" ] || continue
        # 产物比源文件和转换器都新就跳过（pandoc 一遍 0.3-0.4s，六份也有一秒多）
        if [ -f "$out" ] && [ "$out" -nt "$src" ] && [ "$out" -nt tools/md2tex.lua ] && [ "$out" -nt tools/build_md.sh ]; then
            echo "=== 跳过 $out（源未变动）==="
            continue
        fi
        echo "=== 生成 $out ← $src ==="
        tools/build_md.sh "$src" "$out"
    done
}

build() {
    local target=$1
    echo "=== 编译 $target 版本 ==="
    # 不再删除 .aux/.toc：保留上一次的交叉引用和目录，未改动的构建第 1 遍就收敛（省掉一整遍 ~20s）。
    # 第 0 遍的指纹取自现有文件，所以「没变化 = 1 遍」「页面位移 = 多编一遍」都能自动判定。
    local prev cur i
    # 防御：写盘被截断会在 .aux/.toc 开头留下成片的 NUL，xelatex 会报上百个 "invalid character"
    for f in "$target.aux" "$target.toc" "$target.out"; do
        if [ -f "$f" ] && ! cmp -s "$f" <(tr -d '\000' < "$f"); then
            echo "=== $f 含 NUL 字节（上次写入被截断），已删除重建 ==="
            rm -f "$f"
        fi
    done
    # --fresh：先删掉 .aux/.toc 从零编（页数可复现，代价是多一遍）
    [ "$FRESH" = 1 ] && rm -f "$target.aux" "$target.toc" "$target.out"
    prev=$(cat "$target.toc" "$target.aux" 2>/dev/null | md5sum)
    for i in 1 2 3 4; do
        xelatex -shell-escape -interaction=nonstopmode "$target.tex" >/dev/null 2>&1 || true
        cur=$(cat "$target.toc" "$target.aux" 2>/dev/null | md5sum)
        [ "$cur" = "$prev" ] && { echo "编译收敛: $i 遍"; break; }
        prev=$cur
    done
    if [ "$GATE" = 1 ]; then
        # 最后一编之后再校验：xref 断链 / 字体缺字 / Overfull / 标签重复等只 warn 不报错的问题
        # （放在第一遍之后会漏掉只在第二遍才出现的 Overfull）
        python3 tools/check_tex.py "$target.tex" || { echo "=== 门禁失败: $target ==="; exit 1; }
    fi
    echo "=== $target 完成: $target.pdf ==="
}

# 两个版本互不相干：各自的 .aux/.toc/.log、各自的 minted 缓存（_minted-book /
# _minted-book-a6）、只读共享 book/content/**.gen.tex。所以可以真并行。
# 注意 gen_md 必须在并行之前跑完：两个 target 若同时 build_md.sh 会抢写同一批 .gen.tex。
run_parallel() {
    local t pid rc=0
    local -a pids=()
    for t in "$@"; do
        build "$t" &
        pids+=($!)
    done
    for pid in "${pids[@]}"; do
        wait "$pid" || rc=1
    done
    return "$rc"
}

# 格式化检查放在最前面：比三遍编译快得多，格式不对就没必要等构建。
# 只查手写文件；book/content/**/*.gen.tex 是产物，不能放进来。
if [ "$FMTCHECK" = 1 ]; then
    if ! command -v tex-fmt >/dev/null 2>&1; then
        echo "=== 未安装 tex-fmt，跳过格式化检查 ==="
    else
        echo "=== 格式化检查 ==="
        tex-fmt -c styles/core.tex book/*.tex book.tex book-a6.tex \
            || { echo "=== 格式化检查失败：跑 tex-fmt -w styles/core.tex book/*.tex book.tex book-a6.tex ==="; exit 1; }
    fi
fi

# 括号用法检查也放在编译前：md 里成百上千个括注，配错肉眼很难发现，而检查只要 0.1 秒。
# 规则：英文/代码内容用半角 ()，中文内容用全角（），且左右必须同宽。
if [ "$GATE" = 1 ]; then
    echo "=== 检查 md 括号用法 ==="
    python3 tools/check_md.py md/*.md || { echo "=== 括号检查失败 ==="; exit 1; }
fi

gen_md
case "${1:-all}" in
    a4)   build book ;;
    a6)   build book-a6 ;;
    all)
        if [ "$PARALLEL" = 1 ]; then
            echo "=== 并行编译 A4 + A6（-j2；串行用 ./build.sh all --serial）==="
            run_parallel book book-a6 || { echo "=== 有版本编译失败 ==="; exit 1; }
        else
            build book
            build book-a6
        fi
        ;;
    *)    echo "用法: $0 [a4|a6|all] [--no-gate] [--serial] [--fmt-check] [--fresh]"; exit 1 ;;
esac
