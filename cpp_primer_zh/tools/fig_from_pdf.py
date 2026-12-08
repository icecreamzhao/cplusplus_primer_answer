#!/usr/bin/env python3
"""从原书扫描页里量出一张示意图，生成 TikZ 片段，并自动校验几何。

为什么要有闭环：
    让 VLM 直接看图写 TikZ，错的都是"编译不报、肉眼难查"的那类——框宽差几毫米、
    箭头起点落在框中心而不是框边、标签没对齐。只能靠把图量出来再比对。

流水线（第 2、4 步是确定性的，不靠模型）：
    1. 裁图    按 --region（mm）裁，或用 --list 找本页的候选图形带
    2. 量几何  框边 x/y、箭头端点、标签文字与位置 → 规格（mm）
    3. 出 TikZ --no-vlm 走模板直出；否则交给 VLM（qwen4-35b-a3b，llama-swap）
    4. 回测    编译 → 渲染 → 用同一套测量 → 与规格比（--tol 0.5mm），超差回喂模型重画

用法：
    python3 tools/fig_from_pdf.py --page 78 --list            # 这页有哪些候选图
    python3 tools/fig_from_pdf.py --page 78 --spec            # 只量，不生成
    python3 tools/fig_from_pdf.py --page 78 --out figs/p78.md # 完整流水线
    python3 tools/fig_from_pdf.py --page 78 --region 55,215,255,240
    python3 tools/fig_from_pdf.py --page 78 --no-vlm          # 模板直出，不调模型

约定：
    --region 和所有输出坐标都是 mm，原点在纸面左上角，x 向右、y 向下。
    生成的是 md 片段（`{=latex}` 围栏 + center + tikzpicture），直接粘进章节文件。
    图里的英文标识符用 \\inlcpp 包，靠 OCR 取字；中文标签 OCR 不可靠，需人工核对。
"""
import argparse
import base64
import json
import pathlib
import re
import subprocess
import sys
import tempfile

import ocr_lib

ROOT = pathlib.Path(__file__).resolve().parent.parent          # cpp_primer_zh/
DEFAULT_PDF = ROOT.parent / "pdf" / "Cpp_primer_5th_ch.pdf"
DPI = 600                    # 量图与回测都用 600dpi：1px ≈ 0.042mm
DARK = 170                   # 灰度阈值，小于它算墨
LONG_MM = 3.0                # 框边：单行连续墨至少这么长
ARROW_MIN_MM = 2.0           # 箭头单段最短
ARROW_MAX_MM = 40.0          # 箭头单段最长

def preamble():
    """最小可编译外壳：只要 tikz + 一个 \\inlcpp。

    字体走绝对路径 —— 编译发生在临时子目录里，相对路径会找不到 OpenMono。
    """
    fontdir = (ROOT / "book" / "fonts" / "openmono").as_posix()
    return r"""\documentclass[border=2mm]{standalone}
\usepackage{tikz}
\usetikzlibrary{arrows.meta}
\usepackage{xeCJK}
\setCJKmainfont{Noto Serif CJK SC}
\setmonofont{OpenMono}[Path=FONTDIR/,Extension=.ttf,UprightFont=*-Regular,BoldFont=*-Bold,ItalicFont=*-Italic,RawFeature={-calt;-liga}]
\newcommand{\inlcpp}[1]{\texttt{#1}}
\begin{document}
""".replace("FONTDIR", fontdir)


# ------------------------------------------------------------------ 渲染与裁图

def _run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    return r


def render_region(pdf, page, box_mm, out_prefix, dpi=DPI):
    """只渲染指定矩形（mm），避免整页 600dpi 的大图。"""
    x0, y0, x1, y1 = box_mm
    px = lambda v: int(round(v * dpi / 25.4))
    _run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(dpi), "-gray", "-png",
          "-x", str(px(x0)), "-y", str(px(y0)),
          "-W", str(px(x1 - x0)), "-H", str(px(y1 - y0)),
          str(pdf), out_prefix])
    got = sorted(pathlib.Path(out_prefix).parent.glob(pathlib.Path(out_prefix).name + "-*.png"))
    if not got:
        raise SystemExit(f"渲染失败：{pdf} 第 {page} 页 {box_mm}")
    return got[0]


def render_page(pdf, page, out_prefix, dpi=110):
    _run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(dpi), "-gray", "-png",
          str(pdf), out_prefix])
    return sorted(pathlib.Path(out_prefix).parent.glob(pathlib.Path(out_prefix).name + "-*.png"))[0]


# ------------------------------------------------------------------ 测量

def _runs(p, w, y, minlen, dark=DARK):
    out, x = [], 0
    while x < w:
        if p[x, y] < dark:
            x0 = x
            while x < w and p[x, y] < dark:
                x += 1
            if x - x0 >= minlen:
                out.append((x0, x))
        else:
            x += 1
    return out


def measure(png, dpi=DPI, ocr="tess"):
    """量出一张图的结构：框、箭头、标签、框内文字。坐标 mm，原点在裁图左上。"""
    from PIL import Image

    im = Image.open(png).convert("L")
    p, (w, h) = im.load(), im.size
    mm = 25.4 / dpi
    long_min = int(LONG_MM / mm)

    edge_rows = {}
    for y in range(h):
        r = _runs(p, w, y, long_min)
        if len(r) >= 2:
            edge_rows[y] = r
    if not edge_rows:
        return None

    # 相邻的墨行并成"带"，一条带对应框的一条横边（双线框会是相邻两条带）
    bands = []
    for y in sorted(edge_rows):
        if bands and y - bands[-1][1] <= int(1.2 / mm):
            bands[-1] = (bands[-1][0], y)
        else:
            bands.append((y, y))

    def segs(band):
        r = edge_rows.get((band[0] + band[1]) // 2) or _runs(p, w, (band[0] + band[1]) // 2, long_min)
        merged = []
        for a, b in r:                      # 双线/抗锯齿：0.6mm 内并成一段
            if merged and a - merged[-1][1] <= int(0.6 / mm):
                merged[-1] = (merged[-1][0], b)
            else:
                merged.append((a, b))
        return merged

    # 上下配对：x 位置吻合、间距 3~30mm 的两条带 = 框的上下边
    boxes = top = bottom = None
    for i in range(len(bands)):
        si = segs(bands[i])
        if len(si) < 2:
            continue
        for j in range(i + 1, len(bands)):
            dy = (bands[j][0] - bands[i][1]) * mm
            if dy < 3.0:
                continue
            if dy > 30.0:
                break
            sj = segs(bands[j])
            if len(sj) != len(si):
                continue
            if max(abs(a - c) for (a, _), (c, _) in zip(si, sj)) * mm > 0.8:
                continue
            boxes, top, bottom = si, bands[i], bands[j]
            break
        if boxes:
            break
    if not boxes:
        return None

    box_h = (bottom[0] - top[1]) * mm
    top_mm = top[0] * mm
    bottom_mm = bottom[1] * mm
    boxes = [(round(a * mm, 2), round(b * mm, 2)) for a, b in boxes]

    # 箭头：框中段的行，长度 2~40mm 的连续墨；按 x 重叠聚类，且必须跨过某个框边
    y_lo = int(top[1] + box_h * 0.25 / mm)
    y_hi = int(bottom[0] - box_h * 0.25 / mm)
    clusters = []
    for y in range(y_lo, y_hi + 1):
        for a, b in _runs(p, w, y, int(ARROW_MIN_MM / mm)):
            if (b - a) * mm > ARROW_MAX_MM:
                continue
            for c in clusters:
                if a < c["x1"] + int(0.5 / mm) and b > c["x0"] - int(0.5 / mm):
                    c["x0"], c["x1"] = min(c["x0"], a), max(c["x1"], b)
                    c["ys"].append(y)
                    break
            else:
                clusters.append({"x0": a, "x1": b, "ys": [y]})
    edges = [b for _, b in boxes]
    arrows = []
    for c in clusters:
        if len(c["ys"]) < 2:                     # 单行墨多半是字，不是线
            continue
        a, b = c["x0"] * mm, c["x1"] * mm
        if not any(a < e < b for e in edges) and not any(lo < a < hi for lo, hi in boxes):
            continue                             # 完全在框内：是文字不是箭头
        arrows.append({"x0": round(a, 2), "x1": round(b, 2),
                       "y": round(sum(c["ys"]) / len(c["ys"]) * mm, 2)})
    arrows.sort(key=lambda a: a["x0"])

    # 标签与框内文字：按框裁小块，交 ocr 后端识别（tess / paddle / vlm）
    labels, values = ([], [])
    if ocr:
        labels, values = _read_text(png, boxes, top_mm, bottom_mm, mm, ocr)

    return {"boxes": boxes, "box_h": round(box_h, 2), "top": round(top_mm, 2),
            "bottom": round(bottom_mm, 2), "arrows": arrows,
            "labels": labels, "values": values, "dpi": dpi}


def _prep(im, box_px, out_path, engine):
    """把一块区域存成图给 OCR 用。

    三个后端都放大 3×：示意图里的标签只有 7mm 宽、二十来像素高，不放大时
    PaddleOCR 的检测框会切歪（`pi` → `p¹`），VLM 也容易看错。tesseract 额外
    二值化并加白边（它喜欢留白）。
    """
    from PIL import Image

    x0, y0, x1, y1 = (max(0, v) for v in box_px)
    x1, y1 = min(im.width, x1), min(im.height, y1)
    if x1 - x0 < 6 or y1 - y0 < 6:
        return None
    c = im.crop((x0, y0, x1, y1))
    scale, pad = 3, 0
    c = c.resize((c.width * scale, c.height * scale), Image.LANCZOS)
    if engine == "tess":
        c = c.point(lambda v: 0 if v < DARK else 255)
        pad = 20
        canvas = Image.new("L", (c.width + 2 * pad, c.height + 2 * pad), 255)
        canvas.paste(c, (pad, pad))
        c = canvas
    c.save(out_path)
    return {"path": str(out_path), "off": (x0, y0), "scale": scale, "pad": pad}


def _read_text(png, boxes, top_mm, bottom_mm, mm, engine):
    """识别每框的标签（框上方）与框内文字。返回 (labels, values)。"""
    from PIL import Image

    im = Image.open(png).convert("L")
    wpx = lambda v: int(round(v / mm))
    jobs = []
    for i, (a, b) in enumerate(boxes):
        lab = _prep(im, (wpx(a - 1), wpx(top_mm - 2.8), wpx(b + 1), wpx(top_mm) - 1),
                    pathlib.Path(tempfile.mkdtemp(prefix="patch-")) / f"l{i}.png", engine)
        if lab:
            jobs.append({"kind": "label", "box": i, "span": (a, b), **lab})
        val = _prep(im, (wpx(a) + 6, wpx(top_mm) + 6, wpx(b) - 6, wpx(bottom_mm) - 6),
                    pathlib.Path(tempfile.mkdtemp(prefix="patch-")) / f"v{i}.png", engine)
        if val:
            jobs.append({"kind": "value", "box": i, "span": (a, b), **val})
    if not jobs:
        return [], []

    if engine == "paddle":
        res = ocr_lib.paddle_batch([j["path"] for j in jobs])
        for j in jobs:
            j["lines"] = res.get(j["path"], [])
    elif engine == "vlm":
        q = ("这是从一张示意图上裁下来的小块，里面只有文字。请逐字抄录这些文字，"
             "只输出文字本身，不要解释、不要加标点。")
        for j in jobs:
            try:
                j["lines"] = [{"text": ocr_lib.vlm_text(j["path"], q), "conf": 1.0, "box": []}]
            except Exception as e:
                j["lines"] = []
                j["error"] = str(e)[:120]
    else:                                     # tess
        for j in jobs:
            j["lines"] = ocr_lib.tess_words(j["path"], psm="7", lang="eng")

    ppm = DPI / 25.4                          # 原图每 mm 多少像素
    labels, values = [], []
    for j in jobs:
        # 低置信度和非文字结果先扔掉：空框里常会认出箭头（`←`）、框线（`|`）之类
        lines = [ln for ln in j["lines"]
                 if ln.get("text", "").strip() and ln.get("conf", 1.0) >= 0.55]
        lines = [ln for ln in lines if re.search(r"[A-Za-z0-9\u4e00-\u9fff]", ln["text"])]
        if not lines:
            continue
        text = ocr_lib.reflow([ln["text"] for ln in lines]) if engine != "tess" \
            else re.sub(r"[^A-Za-z0-9_]", "", "".join(ln["text"] for ln in lines))
        text = re.sub(r"[^\w\u4e00-\u9fff]+", "", text)
        if not text:
            continue
        xs = []
        for ln in lines:
            bx = ln.get("box") or []
            if len(bx) == 4:
                xs.append((j["off"][0] + (bx[0] - j["pad"]) / j["scale"]) / ppm)
                xs.append((j["off"][0] + (bx[2] - j["pad"]) / j["scale"]) / ppm)
        cx = round((min(xs) + max(xs)) / 2, 2) if xs else round((j["span"][0] + j["span"][1]) / 2, 2)
        rec = {"text": text, "box": j["box"], "cx": cx, "src": engine}
        if j.get("error"):
            rec["warn"] = j["error"]
        (labels if j["kind"] == "label" else values).append(rec)
    labels.sort(key=lambda r: r["cx"])
    return labels, values


def norm_text(t):
    """比对用：抹平 OCR 常见混淆（i/l/1、o/0、大小写）。"""
    t = t.lower().replace("l", "i").replace("1", "i").replace("0", "o")
    return re.sub(r"[^a-z0-9_]", "", t)


# ------------------------------------------------------------------ 生成

def tikz_from_spec(spec, indent="  "):
    """模板直出：规格里有什么就画什么，几何天然吻合。"""
    x0 = spec["boxes"][0][0]
    H = spec["box_h"]
    top = spec["top"]
    L = [r"\begin{tikzpicture}[x=1mm, y=1mm, font=\small]"]
    for a, b in spec["boxes"]:
        L.append(r"%s\draw (%.2f,0) rectangle (%.2f,%.2f);" % (indent, a - x0, b - x0, H))
    for lb in spec["labels"]:
        L.append(r"%s\node at (%.2f,%.2f) {\inlcpp{%s}};"
                 % (indent, lb["cx"] - x0, H + 1.6, lb["text"]))
    for v in spec["values"]:
        L.append(r"%s\node at (%.2f,%.2f) {\inlcpp{%s}};"
                 % (indent, v["cx"] - x0, H - (spec["box_h"] / 2), v["text"]))
    for ar in spec["arrows"]:
        y = H - (ar["y"] - top)
        L.append(r"%s\draw[-{Latex[length=1.4mm,width=1.1mm]}] (%.2f,%.2f) -- (%.2f,%.2f);"
                 % (indent, ar["x0"] - x0, y, ar["x1"] - x0, y))
    L.append(r"\end{tikzpicture}")
    return "\n".join(L)


def prompt_for(spec, feedback=None):
    x0 = spec["boxes"][0][0]
    rows = [f"框 {i + 1}：左边 x={b[0] - x0:.1f}mm，右边 x={b[1] - x0:.1f}mm"
            for i, b in enumerate(spec["boxes"])]
    rows.append(f"框高 {spec['box_h']:.1f}mm，框顶在 y={spec['box_h']:.1f}mm，框底在 y=0（TikZ 坐标）")
    for i, ar in enumerate(spec["arrows"], 1):
        rows.append(f"箭头 {i}：x 从 {ar['x0'] - x0:.1f}mm 到 {ar['x1'] - x0:.1f}mm，"
                    f"垂直位置 y={spec['box_h'] - (ar['y'] - spec['top']):.1f}mm")
    for lb in spec["labels"]:
        rows.append(f"框上方标签：\"{lb['text']}\"，中心 x={lb['cx'] - x0:.1f}mm")
    for v in spec["values"]:
        rows.append(f"框内文字：\"{v['text']}\"，中心 x={v['cx'] - x0:.1f}mm")
    spec_txt = "\n".join(rows)
    fb = ""
    if feedback:
        fb = "\n上一版的问题是（必须逐条修掉）：\n" + "\n".join("- " + f for f in feedback) + "\n"
    return f"""请把这张图用 LaTeX/TikZ 重画。下面是这张图量出来的精确尺寸，**数字必须照抄**：

{spec_txt}

规则：
1. 只输出从 \\begin{{tikzpicture}} 到 \\end{{tikzpicture}} 的代码，不要 preamble、不要 markdown 围栏、不要解释。
2. 环境写法固定为 \\begin{{tikzpicture}}[x=1mm, y=1mm, font=\\small]。
3. 方框用 \\draw ... rectangle ...；标签和框内文字用 \\node，并用 \\inlcpp{{...}} 包裹。
4. 箭头用 \\draw[-{{Latex[length=1.4mm,width=1.1mm]}}]，端点的 x 必须等于上面给的数字。
5. 图里出现的文字以我给的为准，不要自己猜或改写。
{fb}"""


def call_vlm(image_png, prompt, model, url, ssh, timeout=300):
    b64 = base64.b64encode(pathlib.Path(image_png).read_bytes()).decode()
    req = {"model": model, "temperature": 0.1, "max_tokens": 1200,
           "messages": [{"role": "user", "content": [
               {"type": "text", "text": prompt},
               {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}]}]}
    body = json.dumps(req)
    if ssh:
        cmd = ["ssh", ssh, f"curl -s --max-time {timeout} -X POST {url} "
                           '-H "Content-Type: application/json" -d @-']
        r = subprocess.run(cmd, input=body, capture_output=True, text=True)
    else:
        r = subprocess.run(["curl", "-s", "--max-time", str(timeout), "-X", "POST", url,
                            "-H", "Content-Type: application/json", "-d", "@-"],
                           input=body, capture_output=True, text=True)
    try:
        return json.loads(r.stdout)["choices"][0]["message"]["content"]
    except Exception:
        raise SystemExit("VLM 调用失败：\n" + (r.stdout or r.stderr)[:500])


def extract_tikz(text):
    m = re.search(r"\\begin\{tikzpicture\}.*?\\end\{tikzpicture\}", text, re.S)
    if not m:
        raise SystemExit("模型没给出 tikzpicture 代码：\n" + text[:400])
    return m.group(0)


def compile_and_measure(code):
    """编译一段 tikzpicture，渲染后测量。返回 (spec, 日志)。"""
    work = ROOT / ".figtest"
    work.mkdir(exist_ok=True)
    tex = work / "t.tex"
    tex.write_text(preamble() + code + "\n\\end{document}\n")
    subprocess.run(["xelatex", "-interaction=nonstopmode", "t.tex"],
                   cwd=work, capture_output=True, text=True)
    log = (work / "t.log").read_text(errors="ignore") if (work / "t.log").exists() else ""
    errs = [l for l in log.splitlines() if l.startswith("! ")]
    pdf = work / "t.pdf"
    if errs or not pdf.exists():
        return None, "编译错误：" + "；".join(errs[:3])
    png = render_region(pdf, 1, (0, 0, 300, 300), str(work / "r"), DPI)
    spec = measure(png, DPI, ocr=None)      # 回测只比几何，不用认字
    for f in work.iterdir():
        f.unlink()
    work.rmdir()
    return spec, "ok"


def compare(ref, got, tol):
    """逐项比几何，返回不一致描述列表（空 = 通过）。文字不参与判定，见 text_report。"""
    if got is None:
        return ["回测测量失败（生成的图里找不到框结构）"]
    bad = []
    if len(got["boxes"]) != len(ref["boxes"]):
        return [f"框数量 {len(got['boxes'])} ≠ 应为 {len(ref['boxes'])}"]
    rx0, gx0 = ref["boxes"][0][0], got["boxes"][0][0]
    for i, ((a, b), (c, d)) in enumerate(zip(ref["boxes"], got["boxes"]), 1):
        for name, v, t in (("左边", c - gx0, a - rx0), ("右边", d - gx0, b - rx0)):
            if abs(v - t) > tol:
                bad.append(f"框{i} {name} {v:.1f}mm，应为 {t:.1f}mm（差 {v - t:+.1f}）")
    if abs(got["box_h"] - ref["box_h"]) > tol:
        bad.append(f"框高 {got['box_h']:.1f}mm，应为 {ref['box_h']:.1f}mm")
    if len(got["arrows"]) != len(ref["arrows"]):
        bad.append(f"箭头数量 {len(got['arrows'])} ≠ 应为 {len(ref['arrows'])}")
    else:
        for i, (rg, gg) in enumerate(zip(ref["arrows"], got["arrows"]), 1):
            for name, v, t in (("起点", gg["x0"] - gx0, rg["x0"] - rx0),
                               ("终点", gg["x1"] - gx0, rg["x1"] - rx0)):
                if abs(v - t) > tol:
                    bad.append(f"箭头{i} {name} x={v:.1f}mm，应为 {t:.1f}mm（差 {v - t:+.1f}）")
    return bad


def text_report(ref, code):
    """文字核对：OCR 结果 vs 代码里实际写的字（OCR 会把 i 认成 l，只能提示，不判定）。"""
    used = re.findall(r"\\inlcpp\{([^}]*)\}", code)
    ocr = [x["text"] for x in ref["labels"] + ref["values"]]
    hit = {norm_text(u) for u in used}
    miss = [o for o in ocr if norm_text(o) not in hit]
    lines = []
    if ocr:
        lines.append("文字核对（OCR 可能把 i 认成 l，以图为准）：")
        lines.append("  OCR：" + " / ".join(ocr))
        lines.append("  代码：" + " / ".join(used))
        if miss:
            lines.append("  ⚠ OCR 有、代码里没有：" + " / ".join(miss))
    return lines


# ------------------------------------------------------------------ 其他

def find_bands(png, dpi):
    """本页的候选图形带：有长横线、且上下有空白分隔的行区间（mm）。"""
    from PIL import Image

    im = Image.open(png).convert("L")
    p, (w, h) = im.load(), im.size
    mm = 25.4 / dpi
    ink = []
    for y in range(h):
        if _runs(p, w, y, int(8.0 / mm)):
            ink.append(y)
    bands = []
    for y in ink:
        if bands and y - bands[-1][1] <= int(3.0 / mm):
            bands[-1] = (bands[-1][0], y)
        else:
            bands.append((y, y))
    out = []
    for a, b in bands:
        if (b - a) * mm >= 3.0:
            out.append((round(max(0, a * mm - 3), 1), round(b * mm + 3, 1)))
    return out


def wrap_md(code):
    return ("```{=latex}\n\\begin{center}\n" + code + "\n\\end{center}\n```\n")


def main():
    ap = argparse.ArgumentParser(description="量图 → 出 TikZ → 校验几何")
    ap.add_argument("--page", type=int, required=True)
    ap.add_argument("--pdf", default=str(DEFAULT_PDF))
    ap.add_argument("--region", help="x0,y0,x1,y1（mm）")
    ap.add_argument("--list", action="store_true", help="列出本页候选图形带")
    ap.add_argument("--spec", action="store_true", help="只量规格并打印")
    ap.add_argument("--out", help="输出 md 片段路径")
    ap.add_argument("--tol", type=float, default=0.5, help="几何容差 mm，默认 0.5")
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--no-vlm", action="store_true", help="模板直出，不调模型")
    ap.add_argument("--ocr", choices=("tess", "vlm", "paddle"), default="tess",
                    help="认字后端：tess 本机（默认，只认英数）/ vlm llama-swap / paddle WSL GPU")
    ap.add_argument("--labels", help="框上方标签，按框顺序逗号分隔（覆盖 OCR，OCR 会把 i 认成 l）")
    ap.add_argument("--values", help="框内文字，按框顺序逗号分隔（覆盖 OCR）")
    ap.add_argument("--model", default="qwen4-35b-a3b-unc")
    ap.add_argument("--vlm-url", default="http://127.0.0.1:11434/v1/chat/completions")
    ap.add_argument("--vlm-ssh", default="wsl-tunnel", help="经哪台跳板调 VLM（空=本机直连）")
    a = ap.parse_args()

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="figfrompdf-"))
    if a.list:
        png = render_page(a.pdf, a.page, str(tmp / "p"))
        for i, band in enumerate(find_bands(png, 110), 1):
            print(f"候选 {i}: y {band[0]}..{band[1]} mm")
        return

    if not a.region:
        png = render_page(a.pdf, a.page, str(tmp / "p"))
        bands = find_bands(png, 110)
        if len(bands) != 1:
            print(f"本页找到 {len(bands)} 个候选图形带，请用 --list 看清后指定 --region：")
            for i, band in enumerate(bands, 1):
                print(f"  候选 {i}: y {band[0]}..{band[1]} mm")
            return
        region = (45.0, bands[0][0], 210.0, bands[0][1])
    else:
        region = tuple(float(v) for v in a.region.split(","))

    crop = render_region(a.pdf, a.page, region, str(tmp / "c"))
    ref = measure(crop, DPI, ocr=a.ocr)
    if ref is None:
        raise SystemExit("测量失败：这个区域里找不到'上下配对的长横线'，"
                         "可以试 --list 看看图形带，或放宽 --region")

    # OCR 不可靠的地方用命令行覆盖：--labels ppi,pi,ival --values ,,1024
    if a.labels:
        for lab, txt in zip(ref["labels"], [t.strip() for t in a.labels.split(",")]):
            if txt:
                lab["text"], lab["src"] = txt, "cli"
        while len(ref["labels"]) < len(ref["boxes"]):
            i = len(ref["labels"])
            parts = [t.strip() for t in a.labels.split(",")]
            if i < len(parts) and parts[i]:
                b = ref["boxes"][i]
                ref["labels"].append({"text": parts[i], "box": i,
                                      "cx": round((b[0] + b[1]) / 2, 2), "src": "cli"})
            else:
                break
    if a.values:
        parts = [t.strip() for t in a.values.split(",")]
        ref["values"] = [{"text": t, "box": i, "cx": round((b[0] + b[1]) / 2, 2), "src": "cli"}
                         for i, (b, t) in enumerate(zip(ref["boxes"], parts)) if t]

    if a.spec:
        print(json.dumps(ref, ensure_ascii=False, indent=2))
        return

    if a.no_vlm:
        code = tikz_from_spec(ref)
        got, log = compile_and_measure(code)
        bad = compare(ref, got, a.tol)
        print(f"模板直出：{'几何通过' if not bad else '仍有偏差'}")
        for b in bad:
            print("  -", b)
    else:
        code, bad = None, None
        for attempt in range(1, a.attempts + 1):
            raw = call_vlm(crop, prompt_for(ref, bad), a.model, a.vlm_url, a.vlm_ssh)
            code = extract_tikz(raw)
            got, log = compile_and_measure(code)
            if got is None:
                bad = [log]
            else:
                bad = compare(ref, got, a.tol)
            print(f"第 {attempt} 次：{'通过' if not bad else f'{len(bad)} 处偏差'}")
            for b in bad or []:
                print("  -", b)
            if not bad:
                break
        if bad:
            print("\n最终仍有偏差，已退回模板直出：")
            code = tikz_from_spec(ref)
            got, log = compile_and_measure(code)
            bad2 = compare(ref, got, a.tol)
            print("  模板：" + ("通过" if not bad2 else "、".join(bad2)))

    for line in text_report(ref, code):
        print(line)
    md = wrap_md(code)
    if a.out:
        path = pathlib.Path(a.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(md)
        print(f"\n已写入 {path}")
    else:
        print("\n" + md)


if __name__ == "__main__":
    main()
