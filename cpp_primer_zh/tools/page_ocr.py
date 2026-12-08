#!/usr/bin/env python3
"""整页 OCR（正文页）：按阅读顺序输出文本 + 左边距，供转录 md 时还原缩进和代码块。

和 ocr_columns.py 的分工：
    - ocr_columns.py：双栏术语表/索引，用英文词条名当锚点切分条目并校验条数；
    - 本脚本：正文页（单栏），不做语义切分，只给"每行文字 + 左边距毫米 + 置信度"。
    两者共用 ocr_lib 的 OCR 后端，识别质量完全一样，差别只在切分策略。

用法：
    python3 tools/page_ocr.py 100-102                 # 打印
    python3 tools/page_ocr.py 100-102 --json out.json # 落盘，供后续分批取用
    python3 tools/page_ocr.py 100-102 --engine vlm    # 换后端对照
    python3 tools/page_ocr.py 100 --dpi 600           # 小字/公式页提高分辨率

输出格式：`左边界mm<TAB>置信度<TAB>文字`，按 (y, x) 排序；空白页会单独标出。
"""
import argparse
import json
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ocr_lib

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_PDF = ROOT.parent / "pdf" / "Cpp_primer_5th_ch.pdf"


def parse_pages(spec):
    pages = []
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            pages.extend(range(int(a), int(b) + 1))
        else:
            pages.append(int(part))
    return pages


def render(pdf, page, tmp, dpi):
    subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(dpi),
                    "-gray", "-png", str(pdf), str(tmp / f"p{page:04d}")], check=True)
    got = sorted(tmp.glob(f"p{page:04d}-*.png"))
    if not got:
        raise SystemExit(f"渲染失败：{pdf} 第 {page} 页")
    return got[0]


def is_blank(png, ink_ratio=0.0015):
    """墨量极低视为空白页（扫描里的章间空页）。"""
    from PIL import Image

    im = Image.open(png).convert("L")
    w, h = im.size
    # 先缩小再统计；用直方图代替逐像素索引（400dpi 整页有上千万像素）
    small = im.resize((max(1, w // 4), max(1, h // 4)))
    hist = small.histogram()
    dark = sum(hist[:170])
    return dark / max(1, small.width * small.height) < ink_ratio


def read_page(png, dpi, engine):
    """返回 [{x_mm, conf, text}]，按阅读顺序。"""
    if engine == "paddle":
        lines = ocr_lib.paddle_batch([str(png)]).get(str(png), [])
    elif engine == "vlm":
        txt = ocr_lib.vlm_text(png, "请逐行抄录这一页的全部文字，保留换行，不要解释、不要补全。",
                               max_tokens=2500)
        lines = [{"text": ln, "conf": 1.0, "box": [0, i * 30, 0, 0]}
                 for i, ln in enumerate(txt.splitlines()) if ln.strip()]
    else:
        words = ocr_lib.tess_words(png, psm="6", lang="chi_sim+eng")
        rows = {}
        for wd in words:
            rows.setdefault(round(wd["box"][1] / 25), []).append(wd)
        lines = []
        for key in sorted(rows):
            ws = sorted(rows[key], key=lambda wd: wd["box"][0])
            lines.append({"text": "".join(wd["text"] for wd in ws),
                          "conf": sum(wd["conf"] for wd in ws) / len(ws),
                          "box": [ws[0]["box"][0], ws[0]["box"][1], 0, 0]})
    lines = [ln for ln in lines if ln["text"].strip()]
    # 同一视觉行可能被切成多块，按 y 分桶后左→右拼接
    lines.sort(key=lambda ln: (round(ln["box"][1] / 18), ln["box"][0]))
    return [{"x_mm": round(ln["box"][0] / dpi * 25.4, 1),
             "conf": round(ln.get("conf", 0.0), 2),
             "text": ln["text"]} for ln in lines]


def main():
    ap = argparse.ArgumentParser(description="整页 OCR（正文）")
    ap.add_argument("pages", help="100-102 或 100,101")
    ap.add_argument("--pdf", default=str(DEFAULT_PDF))
    ap.add_argument("--dpi", type=int, default=400)
    ap.add_argument("--engine", choices=("paddle", "vlm", "tess"), default="paddle")
    ap.add_argument("--json", help="把结果写成 JSON（含每行左右坐标）")
    a = ap.parse_args()

    pages = parse_pages(a.pages)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="pageocr-"))
    out = {}
    for p in pages:
        png = render(a.pdf, p, tmp, a.dpi)
        if is_blank(png):
            out[p] = []
            print(f"\n===== p{p} 空白页 =====")
            continue
        rows = read_page(png, a.dpi, a.engine)
        out[p] = rows
        print(f"\n===== p{p}（{len(rows)} 行）=====")
        for r in rows:
            print(f"{r['x_mm']:6.1f}\t{r['conf']:.2f}\t{r['text']}")
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1))
        print(f"\nJSON → {a.json}")


if __name__ == "__main__":
    main()
