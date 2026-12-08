#!/usr/bin/env python3
"""一键识别：扫描页 → 结构化 md 草稿（页码标记、标题、代码块、段落、表格区）。

定位：不是替代人写正文。工具负责版面判断（哪行是标题、哪段是代码、页眉页码丢弃、
表格区域先圈出来），人负责措辞核对、框类型标注和方言转换。

判据全部来自 OCR 框，不靠猜：
    - 正文左边距：x0 量化到 1mm 后的众数（代码行 ASCII 多、x0 右移，先排除）；
    - 页眉页脚：页面上下 8% 内的纯数字/章名行直接丢；
    - 标题：以节号开头（3.2.2）、或 小结/术语表、或字号明显偏大且行首顶格；
    - 代码：x0 右移 ≥3.5mm 且 ASCII 占比 >0.6（正文中文，代码英文）；
    - 代码缩进：相对本块最小 x0 的偏移，按 indent-unit 量化成 4 空格；
    - 表格：连续多行出现"左列 x0 ≈ 正文、右列 x0 ≈ 正文+40mm"的双簇结构。

用法：
    python3 tools/ocr_to_md.py 103-106 --page-offset 26 --cache /tmp/ocrcache
    python3 tools/ocr_to_md.py 103-106 --page-offset 26 --out draft.md
"""
import argparse
import json
import pathlib
import re
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ocr_lib
from page_ocr import DEFAULT_PDF, is_blank, parse_pages, render

MM = 25.4
SECNUM = re.compile(r"^(\d+(?:\.\d+){1,3})\s*(\S.*)$")
SPECIAL_HEAD = {"小结", "术语表"}
BOX_LABEL = re.compile(r"^(Note|WARNING|注意|提示|建议|练习\s*\d|读者请注意)")


def ocr_page(pdf, page, tmp, dpi, cache=None):
    """返回 [{x0,x1,y0,y1,h,text,conf}]（毫米，页面左上为原点）。"""
    cpath = pathlib.Path(cache) / f"p{page:04d}.json" if cache else None
    if cpath and cpath.exists():
        return json.loads(cpath.read_text())
    png = render(pdf, page, tmp, dpi)
    if is_blank(png):
        rows = []
    else:
        lines = ocr_lib.paddle_batch([str(png)]).get(str(png), [])
        rows = [{"x0": ln["box"][0] / dpi * MM, "x1": ln["box"][2] / dpi * MM,
                 "y0": ln["box"][1] / dpi * MM, "y1": ln["box"][3] / dpi * MM,
                 "text": ln["text"], "conf": ln.get("conf", 0.0)} for ln in lines]
        rows = [r for r in rows if r["text"].strip()]
        rows.sort(key=lambda r: (r["y0"], r["x0"]))
        for r in rows:
            r["h"] = r["y1"] - r["y0"]
            r["ink"] = _ink_ratio(png, r, dpi)
    if cpath:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(json.dumps(rows, ensure_ascii=False))
    return rows


def _ink_ratio(png, row, dpi):
    """行框内的墨密度：粗体（小标题）明显高于同尺寸正文。"""
    from PIL import Image
    im = _IMG_CACHE.get(str(png)) or Image.open(png).convert("L")
    _IMG_CACHE[str(png)] = im
    x0 = int(row["x0"] / MM * dpi)
    x1 = int(row["x1"] / MM * dpi)
    y0 = int(row["y0"] / MM * dpi)
    y1 = int(row["y1"] / MM * dpi)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    crop = im.crop((x0, y0, x1, y1))
    hist = crop.histogram()
    dark = sum(hist[:128])
    return dark / max(1, crop.width * crop.height)


_IMG_CACHE = {}


def ascii_ratio(s):
    letters = [c for c in s if not c.isspace()]
    return sum(1 for c in letters if c.isascii()) / len(letters) if letters else 0.0


def mode(xs, q=1.0):
    """量化后的众数（正文左边距用它，中位数会被大量代码行带偏）。"""
    counts = {}
    for x in xs:
        counts[round(x / q) * q] = counts.get(round(x / q) * q, 0) + 1
    return max(counts.items(), key=lambda kv: kv[1])[0] if counts else 0.0


def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0.0


def split_furniture(rows, page_h):
    keep = []
    for r in rows:
        t = r["text"].strip()
        in_margin = r["y0"] < page_h * 0.08 or r["y1"] > page_h * 0.93
        if t.isdigit() and len(t) <= 3:
            continue                      # 页码（含被 OCR 挤到正文行里的）
        if r["y0"] < page_h * 0.075 and len(t) <= 45 and not t.endswith("。"):
            continue                      # 书眉（奇偶页不同：章名 / 节名）
        if in_margin and len(t) <= 2:
            continue
        keep.append(r)
    return keep


def body_metrics(rows):
    """正文左边距与行高：只统计中文为主的行走（把代码/表格排除在外）。"""
    prose = [r for r in rows if ascii_ratio(r["text"]) < 0.45 and r["h"] > 0]
    if not prose:
        prose = rows
    return mode([r["x0"] for r in prose]), median([r["h"] for r in prose])


def classify(rows, body_x, body_h, ink_med=0.0):
    for r in rows:
        t = r["text"].strip()
        r["kind"] = "body"
        m = SECNUM.match(t)
        if m and r["x0"] <= body_x + 1.5 and (r["h"] >= body_h * 1.1 or len(t) < 40):
            # 3.1 → 一级，3.2.2 → 二级（本书章节号层级 = 点的个数）
            r["kind"] = "h%d" % max(1, m.group(1).count("."))
            continue
        if t in SPECIAL_HEAD and r["x0"] <= body_x + 1.5:
            r["kind"] = "h1"
            continue
        starts_quote = t[:1] in "\"“'‘（(《"
        if (ink_med and len(t) <= 26 and r.get("ink", 0) > ink_med * 1.22
                and r["x0"] <= body_x + 1.5 and not t.endswith("。") and not starts_quote):
            r["kind"] = "h3"      # 粗体短行 = 无编号小标题
            continue
        if BOX_LABEL.match(t) and r["x0"] > body_x:
            r["kind"] = "boxlabel"
            continue
        if r["x0"] > body_x + 3.5:
            far_right = r["x0"] > body_x + 30
            deep = r["x0"] > body_x + 5.5
            looks_code = (ascii_ratio(t) > 0.6 or t.startswith("//") or far_right or deep) and \
                         re.search(r"[;(){}\[\]=<>+*/#\"]|^\d+/", t)
            if looks_code:
                r["kind"] = "code"
                continue
        if r["h"] >= body_h * 1.22 and r["x0"] <= body_x + 1.5 and len(t) < 36:
            r["kind"] = "h3"      # 无编号的小标题（如"每个名字都需要独立的 using 声明"）
            continue
        if r["x0"] > body_x + 2.0:
            r["kind"] = "indent"
    return rows


CAPTION = re.compile(r"^表\s*\d+\.\d+")


def table_region(rows, i, body_x, body_h):
    """表题行之后的一段就是表格区。

    本书的表格一律有"表 N.N：…"题注，用它当入口最稳；区域终点是"连续两行顶格
    通栏正文"（表格行的左列短、或右列缩进到 body_x+25mm 之外）。
    """
    # 先从前几行估出两列的 x 簇，再用"行的 x0 落在簇里"判断表格是否继续
    head = rows[i + 1:i + 6]
    if not head:
        return i + 1
    left = min(r["x0"] for r in head)
    rights = [round(r["x0"] / 5) * 5 for r in head if r["x0"] > left + 12]
    right = max(rights) if rights else None
    j = i + 1
    while j < len(rows) and j < i + 40:
        r = rows[j]
        if r["kind"] in ("h1", "h2", "h3", "boxlabel"):
            break
        near_left = abs(r["x0"] - left) <= 2.0
        near_right = right is not None and abs(r["x0"] - right) <= 4.0
        if not (near_left or near_right):
            break
        j += 1
    return j


def merge_same_line(rows):
    """OCR 会把"代码 + 右对齐注释"拆成两行；按 y 邻近合并回一行。"""
    rows = sorted(rows, key=lambda r: (round(r["y0"] / 2.0), r["x0"]))
    out, bucket = [], []
    for r in rows:
        if bucket and abs(r["y0"] - bucket[0]["y0"]) > 2.0:
            out.extend(_join_bucket(bucket))
            bucket = []
        bucket.append(r)
    out.extend(_join_bucket(bucket))
    return out


def _join_bucket(bucket):
    """同一视觉行里，右侧的代码/注释并到左边那行，注释对齐到固定列。"""
    if len(bucket) == 1:
        return bucket
    bucket = sorted(bucket, key=lambda r: r["x0"])
    base = bucket[0]
    rest = bucket[1:]
    if not all(r["kind"] == "code" for r in rest) or base["kind"] != "code":
        return bucket
    text = base["text"].rstrip()
    for r in rest:
        frag = r["text"].strip()
        if not frag:
            continue
        pad = max(2, 40 - len(text)) if text.lstrip().startswith("//") is False else 2
        text = text + " " * pad + frag
    merged = dict(base)
    merged["text"] = text
    return [merged]


def build_md(pages, rows_by_page, body_x, body_h, page_offset=None):
    out = []
    for p in pages:
        rows = rows_by_page[p]
        if page_offset:
            out.append(f"\n<!-- page {p - page_offset} -->\n")
        if not rows:
            continue
        indent_unit = 7.6          # 本版扫描的代码缩进一级 ≈7.6mm
        code_xs = [r["x0"] for r in rows if r["kind"] == "code"]
        if code_xs:
            base = min(code_xs)
            deltas = [round(x - base, 1) for x in code_xs if x - base > 1.5]
            if deltas:
                indent_unit = min(deltas)

        para, code = [], []
        i = 0
        prev_bottom = None

        def flush():
            nonlocal para, code
            if code:
                out.append("```cpp\n" + "\n".join(code) + "\n```\n")
                code = []
            if para:
                out.append(ocr_lib.reflow(para) + "\n")
                para = []

        while i < len(rows):
            r = rows[i]
            kind, t = r["kind"], r["text"].strip()
            # 表格区：表题之后的整块圈出来（列宽/合并要人判断，不硬转）
            if CAPTION.match(t):
                flush()
                end = table_region(rows, i, body_x, body_h)
                out.append(f"<!-- 表格（题注：{t}）—— 已圈出，待手工转 md 表格：")
                for rr in rows[i + 1:end]:
                    out.append(f"  {rr['x0']:.0f}mm| {rr['text'].strip()}")
                out.append("-->")
                i = end
                continue
            if kind in ("h1", "h2", "h3"):
                flush()
                out.append("#" * int(kind[1]) + " " + t + "\n")
            elif kind == "boxlabel":
                flush()
                out.append(f"<!-- 框标题：{t} -->")
            elif kind == "code":
                if para:
                    flush()
                lvl = max(0, round((r["x0"] - min(code_xs)) / indent_unit)) if code_xs else 0
                code.append("    " * lvl + t.replace("\t", " "))
            else:
                if code:
                    flush()
                gap = (r["y0"] - prev_bottom) if prev_bottom is not None else 0
                if gap > body_h * 1.2 and para:      # 段间距变大 → 新段
                    flush()
                para.append(t)
            prev_bottom = r["y1"]
            i += 1
        flush()
    return "\n".join(x for x in out if x)


def main():
    ap = argparse.ArgumentParser(description="一键识别：页 → md 草稿")
    ap.add_argument("pages")
    ap.add_argument("--pdf", default=str(DEFAULT_PDF))
    ap.add_argument("--dpi", type=int, default=400)
    ap.add_argument("--page-offset", type=int, default=None, help="印刷页 = 物理页 - offset")
    ap.add_argument("--cache", help="OCR 缓存目录（重跑只调版面，不再识别）")
    ap.add_argument("--out")
    a = ap.parse_args()

    pages = parse_pages(a.pages)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ocrmd-"))
    rows_by_page = {}
    for p in pages:
        rows_by_page[p] = ocr_page(a.pdf, p, tmp, a.dpi, cache=a.cache)
    from PIL import Image
    png = render(a.pdf, pages[0], tmp, a.dpi)
    page_h = Image.open(png).height / a.dpi * MM
    for p in pages:
        rows_by_page[p] = split_furniture(rows_by_page[p], page_h)

    all_rows = [r for p in pages for r in rows_by_page[p]]
    body_x, body_h = body_metrics(all_rows)
    for p in pages:
        # 墨密度基准按页算：不同页的代码/正文比例差别大，用全书中位数会飘
        page_ink = median([r.get("ink", 0.0) for r in rows_by_page[p]
                           if r.get("ink") and ascii_ratio(r["text"]) < 0.45])
        classify(rows_by_page[p], body_x, body_h, page_ink)
        rows_by_page[p] = merge_same_line(rows_by_page[p])
    md = build_md(pages, rows_by_page, body_x, body_h, a.page_offset)

    if a.out:
        pathlib.Path(a.out).write_text(md)
        print(f"已写入 {a.out}（{len(md.splitlines())} 行；正文左边距 {body_x:.1f}mm，行高 {body_h:.1f}mm）")
    else:
        print(md)


if __name__ == "__main__":
    main()
