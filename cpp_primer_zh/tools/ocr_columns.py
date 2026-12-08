#!/usr/bin/env python3
"""双栏术语表/索引整节 OCR：按栏切分 → 逐栏识别 → 按英文词条名分段 → 出 md 片段。

为什么要这个脚本：
    原书术语表是两栏排的，整页横着 OCR 会把两栏不同词条的句子交错（"默认初始化……初始化行 /
    为。由类本身负责执行的类对象的初始化"）。而且词条按英文字母序排列，光看中文发现不了串位。
    这里用「英文词条名」当锚点切分：既解决两栏顺序，又顺带做了条数与顺序校验。

用法：
    # 先把英文词条名列出来（一行一个，按字母序）
    python3 tools/ocr_columns.py --pages 51-53 --names /tmp/ch1_names.txt --engine paddle
    python3 tools/ocr_columns.py --pages 51-53 --names /tmp/ch1_names.txt --engine vlm --out /tmp/x.md
    # 交叉校验：两个引擎都跑，只报差异大的条目
    python3 tools/ocr_columns.py --pages 51-53 --names /tmp/ch1_names.txt --crosscheck

选项：
    --first-from 0.4   第一页正文从页高的哪儿开始（术语表常从页中开始）
    --split 0.49       手动指定列缝（占页宽比例），默认自动找最空的竖带
    --dpi 400
"""
import argparse
import pathlib
import re
import subprocess
import sys
import tempfile

import ocr_lib

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_PDF = ROOT.parent / "pdf" / "Cpp_primer_5th_ch.pdf"
CJK = ocr_lib.CJK

VLM_PROMPT = ("这是一页中文书（术语表）的一栏。请逐行抄录图中全部文字，保留原有换行；"
              "不要解释、不要翻译、不要补全、不要改错别字。")


# ---------------------------------------------------------------- 渲染与切栏

def render(pdf, page, tmp, dpi):
    subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(dpi),
                    "-gray", "-png", str(pdf), str(tmp / f"p{page}")], check=True)
    got = sorted(tmp.glob(f"p{page}-*.png"))
    if not got:
        raise SystemExit(f"渲染失败：{pdf} 第 {page} 页")
    return got[0]


def find_split(png, y0=0.03, y1=0.97, lo=0.35, hi=0.70, win=40):
    """找列缝：中部一条最空的竖带（墨量最小）。返回像素 x。"""
    from PIL import Image

    im = Image.open(png).convert("L")
    px, (w, h) = im.load(), im.size
    col = [sum(1 for y in range(int(h * y0), int(h * y1), 2) if px[x, y] < 170)
           for x in range(w)]
    best = (w // 2, 10 ** 9)
    for x in range(int(w * lo), int(w * hi) - win):
        s = sum(col[x:x + win])
        if s < best[1]:
            best = (x + win // 2, s)
    return best[0]


def split_columns(png, tmp, page, split_frac=None, first_from=0.0):
    """返回 [(标签, 图路径)]，按左→右；空白栏会被跳过。"""
    from PIL import Image

    im = Image.open(png).convert("L")
    w, h = im.size
    x = int(w * split_frac) if split_frac else find_split(png)
    out = []
    ytop = int(h * first_from)          # 术语表常从页中开始：左右栏都要从同一高度切
    for tag, (x0, x1) in (("L", (0, x)), ("R", (x, w))):
        c = im.crop((x0, ytop, x1, h))
        # 空白栏（扫描缺页/纯页眉）直接跳过
        ink = sum(1 for yy in range(0, c.height, 3) for xx in range(0, c.width, 3)
                  if c.load()[xx, yy] < 170)
        if ink < 50:
            continue
        f = tmp / f"c{page}{tag}.png"
        c.save(f)
        out.append((f"{page}{tag}", f))
    return out


# ---------------------------------------------------------------- 识别

def ocr_columns(cols, engine):
    """返回 {标签: [行文本, ...]}（按阅读顺序）。"""
    res = {}
    if engine == "paddle":
        batch = ocr_lib.paddle_batch([str(f) for _, f in cols])
        for tag, f in cols:
            lines = batch.get(str(f), [])
            lines = [ln for ln in lines if ln["text"].strip()]
            # 按 y 再按 x 排（PaddleOCR 顺序基本正确，这里保险）
            lines.sort(key=lambda ln: (round(ln["box"][1] / 12), ln["box"][0]))
            res[tag] = [ln["text"] for ln in lines]
    elif engine == "vlm":
        for tag, f in cols:
            txt = ocr_lib.vlm_text(f, VLM_PROMPT, max_tokens=2000)
            res[tag] = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    else:
        for tag, f in cols:
            words = ocr_lib.tess_words(f, psm="6", lang="chi_sim+eng")
            rows = {}
            for wd in words:
                key = round(wd["box"][1] / 25)
                rows.setdefault(key, []).append(wd)
            lines = []
            for key in sorted(rows):
                ws = sorted(rows[key], key=lambda wd: wd["box"][0])
                lines.append("".join(wd["text"] for wd in ws))
            res[tag] = lines
    return res


# ---------------------------------------------------------------- 分段

HEADER = re.compile(r"^(术语表|第\s*[0-9一二三四五六七八九十]+\s*章.*|\d{1,3}|\s*)$")
NORM = re.compile(r"[^a-z0-9]")


def norm_letters(s):
    return NORM.sub("", s.lower())


SEP = " \u3000，。；：、（）()　:"


def _flat(lines):
    """把逐行文本压成 (归一化字符串, 位置表)。

    位置表每项是 (行号, 列号)，用来把"归一化字符串里的匹配位置"还原成原文位置。
    这样即使 OCR 把多个词条并成一行，也能从行中间开始切条目。
    """
    chars, pos = [], []
    for li, ln in enumerate(lines):
        for ci, ch in enumerate(ln):
            c = ch.lower()
            if c.isalnum():
                chars.append(c)
                pos.append((li, ci))
    return "".join(chars), pos


def _boundary_ok(lines, li, ci):
    """匹配点前面不是 ASCII 字母数字即可（避免在单词中间命中）。

    不能用"必须是分隔符"：`#include` 前面是 `#`，`(void)` 前面是 `(`，都不在分隔符表里。
    """
    if ci == 0:
        return True
    prev = lines[li][ci - 1]
    return (not prev.isascii()) or (not prev.isalnum())


OP_LINE = re.compile(r"^[^\w\s]{1,4}\s*(运算符|[（(])")


def make_matcher(name):
    """返回 (归一化探针, 额外判定) —— 运算符词条改用符号认。"""
    nn = norm_letters(name)
    sym = re.match(r"^[^A-Za-z0-9\u4e00-\u9fff]*", name).group(0).strip()
    if sym and nn.endswith("operator"):
        def ok(lines, li, ci):
            s = lines[li].strip()
            return s.startswith(sym) and ("运算符" in s[:12] or "operator" in norm_letters(s)[:20])
        return "", ok
    return nn[:min(8, max(4, len(nn)))], None


def segment(lines, names):
    """按英文名锚点切条目。返回 (条目列表, 未定位到的名字)。"""
    flat, pos = _flat(lines)
    head_chars = [0]                        # head_chars[i] = lines[:i] 里的有效字符数
    for ln in lines:
        head_chars.append(head_chars[-1] + sum(1 for ch in ln if ch.lower().isalnum()))

    # 运算符词条：符号本身 OCR 不稳定（`--` 常被认成 `一`），改成"先认出所有符号行，再按顺序配名字"
    op_names = [n for n in names if norm_letters(n).endswith("operator")]
    op_lines = [i for i, ln in enumerate(lines)
                if OP_LINE.match(ln.strip()) and not HEADER.match(ln.strip())]
    op_map = dict(zip(op_names, op_lines))
    if op_names and len(op_lines) != len(op_names):
        print(f"  ⚠ 运算符词条 {len(op_names)} 条，但认出 {len(op_lines)} 行，可能错位",
              file=__import__("sys").stderr)

    cursor = 0
    spans, missing = [], []
    for name in names:
        probe, special = make_matcher(name)
        hit = None
        if name in op_map:                   # 运算符词条：直接取配对的行
            hit = (op_map[name], 0)
        elif special:                        # 兜底：逐行看行首符号
            for li in range(len(lines)):
                if head_chars[li] < cursor or HEADER.match(lines[li].strip()):
                    continue
                if special(lines, li, 0):
                    hit = (li, 0)
                    break
        else:
            k = flat.find(probe, cursor) if probe else -1
            while k >= 0:
                li, ci = pos[k]
                if _boundary_ok(lines, li, ci):
                    hit = (li, ci)
                    break
                k = flat.find(probe, k + 1)
        if hit is None:
            missing.append(name)
            continue
        li, ci = hit
        cursor = head_chars[li] if special else flat.find(probe, cursor) + len(probe)
        spans.append((name, li, ci))

    # 每条在"行内"的起点：默认行首（这样中文名不会丢）；同一行挤了两条时，后一条从自己位置起
    starts = []
    for idx, (name, li, ci) in enumerate(spans):
        prev = spans[idx - 1] if idx else None
        starts.append((li, ci) if prev and prev[1] == li else (li, 0))

    entries = []
    for idx, (name, li, ci) in enumerate(spans):
        s_li, s_ci = starts[idx]
        nxt = starts[idx + 1] if idx + 1 < len(starts) else None
        if nxt and nxt[0] == s_li:
            body = [lines[s_li][s_ci:nxt[1]]]
        else:
            end_li = nxt[0] if nxt else len(lines)
            body = [lines[s_li][s_ci:]] + [ln for ln in lines[s_li + 1:end_li]
                                           if not HEADER.match(ln.strip())]
        text = ocr_lib.reflow([b for b in body if b.strip()])
        zh, en, desc = _split_name(text, name)
        entries.append({"name": name, "zh": zh, "en": en, "body": desc})
    return entries, missing


def _split_name(text, name):
    """把 "中文名（english）：说明" 拆成 (中文名, 英文名, 说明)。

    不去猜括号在哪，而是先在原文里定位**英文名**（用归一化后的字母串找），
    再往前找最近的左括号、往后找最近的右括号 —— 运算符词条（`()运算符(()operator)`）
    和纯代码词条（`cerr`、`#include`）都能处理。
    """
    nn = norm_letters(name)
    buf = [(i, ch.lower()) for i, ch in enumerate(text)
           if ch.isascii() and ch.isalnum()]
    s_letters = "".join(c for _, c in buf)
    k = s_letters.find(nn) if nn else -1
    if k < 0:
        return "", name, text.strip()
    start_i = buf[k][0]
    # 英文名紧跟在左括号后（`()运算符(()operator)`）：括号就在前一个字符
    if start_i > 0 and text[start_i - 1] in "（((":
        open_i = start_i - 1
    else:
        open_i = max(text.rfind("（", 0, start_i), text.rfind("(", 0, start_i))
    zh = text[:open_i].strip() if open_i > 0 else ""
    closes = [x for x in (text.find("）", start_i), text.find(")", start_i)) if x >= 0]
    if closes:
        close_i = min(closes)
        body = text[close_i + 1:].lstrip("：: 　")
        inner = text[open_i + 1:close_i].strip() if open_i >= 0 else ""
        en = inner if inner and nn in norm_letters(inner) else name     # 保留"实参，"这类括注
    else:
        body = text[start_i + len(nn):].lstrip("：: 　")
        en = name
    return zh, en, body


def to_md(entries):
    out = []
    for e in entries:
        label = f"{e['zh']}({e['en']})" if e["zh"] else f"({e['en']})"
        out.append(f"- **{label}**：{e['body']}" if e["body"] else f"- **{label}**")
    return out


# ---------------------------------------------------------------- 主流程

def run(pdf, pages, names, engine, dpi, first_from, split_frac):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ocrcols-"))
    stream, cols_all = [], []
    for k, pg in enumerate(pages):
        png = render(pdf, pg, tmp, dpi)
        cols = split_columns(png, tmp, pg, split_frac, first_from if k == 0 else 0.0)
        cols_all.extend(cols)
        res = ocr_columns(cols, engine)
        for tag, _ in cols:
            stream.extend(res.get(tag, []))
    entries, missing = segment(stream, names)
    return entries, missing, len(stream), cols_all


def main():
    ap = argparse.ArgumentParser(description="双栏术语表整节 OCR")
    ap.add_argument("--pdf", default=str(DEFAULT_PDF))
    ap.add_argument("--pages", required=True, help="51-53 或 51,52,53")
    ap.add_argument("--names", required=True, help="英文词条名文件，一行一个，按字母序")
    ap.add_argument("--engine", choices=("paddle", "vlm", "tess"), default="paddle")
    ap.add_argument("--crosscheck", action="store_true", help="paddle + vlm 都跑，只报差异大的条目")
    ap.add_argument("--first-from", type=float, default=0.0, help="第一页正文起始位置（0-1）")
    ap.add_argument("--split", type=float, default=None, help="手动指定列缝（占页宽比例）")
    ap.add_argument("--dpi", type=int, default=400)
    ap.add_argument("--out", help="输出 md 路径")
    a = ap.parse_args()

    pages = []
    for part in a.pages.split(","):
        if "-" in part:
            s, e = part.split("-")
            pages.extend(range(int(s), int(e) + 1))
        else:
            pages.append(int(part))
    names = [ln.strip() for ln in pathlib.Path(a.names).read_text().splitlines()
             if ln.strip() and not ln.strip().startswith("//")]

    engines = ["paddle", "vlm"] if a.crosscheck else [a.engine]
    results = {}
    for eng in engines:
        print(f"[{eng}] 识别 {len(pages)} 页 …", flush=True)
        entries, missing, nlines, cols = run(a.pdf, pages, names, eng, a.dpi,
                                             a.first_from, a.split)
        results[eng] = entries
        print(f"  行数 {nlines}，匹配到 {len(entries)}/{len(names)} 条")
        if missing:
            print("  未定位到的词条：" + "、".join(missing))
        if a.crosscheck is False and not missing:
            md = to_md(entries)
            if a.out:
                pathlib.Path(a.out).write_text("\n".join(md) + "\n")
                print(f"  已写入 {a.out}")
            else:
                print("\n".join(md))

    if a.crosscheck:
        pe, ve = results["paddle"], results["vlm"]
        print(f"\n交叉校验：paddle {len(pe)} 条 / vlm {len(ve)} 条")
        hard, soft = [], []
        for e_p, e_v in zip(pe, ve):
            pt = f"{e_p['zh']}({e_p['en']})：{e_p['body']}"
            vt = f"{e_v['zh']}({e_v['en']})：{e_v['body']}"
            sim = ocr_lib.similarity(pt, vt)
            if sim < 0.93:
                hard.append((e_p["name"], sim, pt, vt))
            elif re.sub(r"\s", "", pt) != re.sub(r"\s", "", vt):
                soft.append((e_p["name"], sim, pt, vt))     # 只差标点/斜杠这类
        for name, sim, pt, vt in hard:
            print(f"\n—— {name} 相似度 {sim:.2f}")
            print(f"   paddle: {pt[:170]}")
            print(f"   vlm   : {vt[:170]}")
        if soft:
            print(f"\n字符级差异（归一化后一致，但原文不同，多半是标点/斜杠）：{len(soft)} 条")
            for name, sim, pt, vt in soft[:8]:
                print(f"   {name}: paddle={pt[:80]!r}")
                print(f"   {' ' * len(name)}  vlm   ={vt[:80]!r}")
        print(f"\n硬差异 {len(hard)} / {len(pe)}（相似度 < 0.93），字符级差异 {len(soft)} 条")
        if not hard and not soft:
            print("两路完全一致，可以直接用")


if __name__ == "__main__":
    main()
