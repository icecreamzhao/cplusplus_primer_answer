#!/usr/bin/env python3
"""逐页像素比对：把两个 PDF 用 pdftoppm 渲染成 PNG，逐页比较灰度差。

用法:
    tools/pixdiff.py a.pdf b.pdf            # 100 dpi（默认）
    tools/pixdiff.py a.pdf b.pdf -r 150     # 指定分辨率
    tools/pixdiff.py a.pdf b.pdf --keep     # 保留渲染出的 PNG（默认临时目录用完即删）

退出码: 0 = 逐页 0 像素差；1 = 页数不同；2 = 有页面存在像素差；3 = 环境/参数问题

为什么用 100 dpi 灰度 + 阈值 8:
  100 dpi 下 A4 是 ~827×1169，一页约 1MP，比对足够快；灰度化避免子像素抗锯齿噪声；
  阈值 8 能吃掉 PDF 渲染器的舍入抖动，同时任何真实排版变化（哪怕只有 1pt 位移、
  一个空格、一个字重变化）都会产生成百上千个超阈值像素。
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from PIL import Image, ImageChops
except ImportError:
    print("缺少 Pillow：pip install Pillow", file=sys.stderr)
    sys.exit(3)

THRESHOLD = 8


def render(pdf: Path, outdir: Path, dpi: int, tag: str):
    subprocess.run(
        ["pdftoppm", "-r", str(dpi), "-png", str(pdf), str(outdir / tag)],
        check=True,
    )
    return sorted(outdir.glob(f"{tag}-*.png"))


def main() -> int:
    ap = argparse.ArgumentParser(description="逐页像素比对两个 PDF")
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("-r", "--dpi", type=int, default=100)
    ap.add_argument("--keep", action="store_true", help="保留渲染出的 PNG")
    args = ap.parse_args()

    if not shutil.which("pdftoppm"):
        print("缺少 pdftoppm：apt install poppler-utils", file=sys.stderr)
        return 3
    pa, pb = Path(args.a), Path(args.b)
    for p in (pa, pb):
        if not p.is_file():
            print(f"文件不存在: {p}", file=sys.stderr)
            return 3

    tmp = Path(tempfile.mkdtemp(prefix="pixdiff-"))
    try:
        ia = render(pa, tmp, args.dpi, "a")
        ib = render(pb, tmp, args.dpi, "b")
        print(f"{pa}: {len(ia)} 页 / {pb}: {len(ib)} 页  ({args.dpi} dpi)")
        if len(ia) != len(ib):
            print(f"结论: 页数不同（{len(ia)} vs {len(ib)}）")
            return 1

        bad = []
        for i, (x, y) in enumerate(zip(ia, ib), 1):
            ix = Image.open(x).convert("L")
            iy = Image.open(y).convert("L")
            if ix.size != iy.size:
                bad.append((i, -1))
                continue
            hist = ImageChops.difference(ix, iy).histogram()
            n = sum(hist[THRESHOLD:])       # 灰度差 >= 8 的像素数
            if n:
                bad.append((i, n))

        if not bad:
            print(f"结论: 逐页 0 像素差（灰度差>={THRESHOLD} 的像素数为 0）")
            return 0
        print(f"结论: {len(bad)} 页有差异")
        for i, n in bad[:20]:
            print(f"  p{i}: {'尺寸不同' if n < 0 else f'{n} 像素'}")
        if len(bad) > 20:
            print(f"  …另有 {len(bad) - 20} 页")
        return 2
    finally:
        if args.keep:
            print(f"PNG 保留在: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
