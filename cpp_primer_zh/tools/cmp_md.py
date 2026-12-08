#!/usr/bin/env python3
"""比对「人工核过的 md」和「识别脚本刚生成的草稿」，给出可核查的差异清单。

用法：
    python3 tools/cmp_md.py md/ch_03.md /tmp/soak/ch3.md

检查四类东西，按“能不能自动判断”从硬到软排：

1. 小标题：层级 + 标题文字。这是最容易出错也最容易比对的部分（脚本靠灰底/墨密度/
   版心判，人靠眼睛）。差异直接列出来，replace 的一并给出两边原文。
2. 标注框：类别（notice/tip/caution/exercise/sidebar…）+ 标题。判错类别时
   PDF 里颜色和边框都会变，属于硬错误。
3. 表题：正文里 `表 N.M：xxx` 与脚本圈的 `<!-- 表格（题注：xxx）-->` 对比，
   用来发现“漏圈表”或“把正文当表题”。
4. 正文段落：逐段去掉空白与标点后算相似度，只报 < 0.85 的段落，并带上
   最近的小标题和页码锚点，方便回原书核对。

退出码：有 1/2/3 类差异或段落相似度低于阈值 → 1。
"""

import difflib
import re
import sys

PUNCT = set(" \t\r\n\u3000　"
            "，。、；：？！“”‘’（）《》〈〉【】—…·,.;:?!\"'()[]{}<>-_/\\|`*~^+=&%$#@")

H_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
BOX_RE = re.compile(r'^:::\s*\{(\.\w+)(?:\s+title="([^"]*)")?')
CAP_REF_RE = re.compile(r"^表\s*(\d+\.\d+)\s*[：:]\s*(.+)$")
CAP_DRAFT_RE = re.compile(r"<!--\s*表格（题注：(.+?)）")
PAGE_RE = re.compile(r"<!--\s*page\s+(\d+)\s*-->")
BOX_CLS_CN = {".notice": "说明", ".tip": "提示", ".caution": "警告",
              ".exercise": "练习", ".sidebar": "侧栏", ".bestpractice": "最佳实践"}


def drop_table_dump(text):
    """脚本把表格圈成 "23mm| os<<s 56mm| 将s写到..." 这样的行，比对正文时剔掉。"""
    if "mm|" not in text:
        return text
    keep = []
    for frag in text.split("mm|"):
        if re.match(r"^\s*\d+$", frag.split("mm|")[0][-6:] or ""):
            continue
        keep.append(frag)
    return " ".join(keep)


def norm(s):
    """去掉标点、空白、markdown 记号、数字，只留文字本体。
    数字一起去掉：人工稿写 [3.3.1]{.pageref}（渲染成我们书的页码），
    脚本写原书页码，两者必然不同，留着只会把相似度压低。"""
    s = s.replace("\\", "")
    s = re.sub(r"\[[^\]]*\]\{\.[a-z]+\}", "", s)   # [3.3.1]{.pageref} 这类 span 整个丢掉
    s = re.sub(r"\{#[^}]*\}|\{\.[a-z]+[^}]*\}", "", s)
    return "".join(ch for ch in s
                   if ch not in PUNCT and not ch.isdigit() and ch not in "３.1")


def parse(path):
    """返回 (headings, boxes, caps, paras)。
    headings: [(level, text)]；boxes: [(cls, title)]；
    caps: [题注文本]；paras: [(page, text)]，page 为该段之前最近的 <!-- page N -->。
    """
    headings, boxes, caps, paras = [], [], [], []
    buf, page, in_code, in_box = [], None, False, False
    for line in open(path, encoding="utf-8"):
        line = line.rstrip("\n")
        m = PAGE_RE.search(line)
        if m:
            page = int(m.group(1))
            continue
        if line.startswith("```"):
            in_code = not in_code
            if in_code:
                if buf:
                    paras.append((page, " ".join(buf)))
                    buf = []
            continue
        if in_code:
            continue
        if line.startswith("<!--"):
            m = CAP_DRAFT_RE.search(line)
            if m:
                caps.append(m.group(1).strip())
            continue
        if line.startswith(":::"):
            if buf:
                paras.append((page, " ".join(buf)))
                buf = []
            m = BOX_RE.match(line)
            if m:
                boxes.append((m.group(1), (m.group(2) or "").strip()))
                in_box = True
            else:
                in_box = False
            continue
        m = H_RE.match(line)
        if m:
            if buf:
                paras.append((page, " ".join(buf)))
                buf = []
            headings.append((len(m.group(1)), m.group(2).strip()))
            continue
        m = CAP_REF_RE.match(line)
        if m:
            caps.append(f"表 {m.group(1)}：{m.group(2).strip()}")
            continue
        if line.startswith("|") or not line.strip():
            if buf:
                paras.append((page, " ".join(buf)))
                buf = []
            continue
        buf.append(line.strip())
    if buf:
        paras.append((page, " ".join(buf)))
    return headings, boxes, caps, paras


def cmp_sequence(ref, draft, label, show=40):
    """按文字序列做对齐，打印 replace/delete/insert。返回差异条数。"""
    a = [norm(x) for x in ref]
    b = [norm(x) for x in draft]
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    diffs = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        for k in range(i1, i2):
            diffs.append(("只有人工稿有", ref[k]))
        for k in range(j1, j2):
            diffs.append(("只有脚本有", draft[k]))
    print(f"\n== {label}：人工 {len(ref)} 个，脚本 {len(draft)} 个，差异 {len(diffs)} 处 ==")
    for tag, text in diffs[:show]:
        print(f"  [{tag}] {text[:70]}")
    if len(diffs) > show:
        print(f"  …还有 {len(diffs) - show} 处")
    return len(diffs)


def cmp_paras(ref_paras, draft_paras, threshold=0.85, show=25):
    """脚本草稿的每一段，在人工稿里找最像的一段；低于阈值就报出来。"""
    rn = [norm(t) for _, t in ref_paras]
    bad = []
    for page, text in draft_paras:
        n = norm(text)
        if len(n) < 25:          # 太短（如“int i = b;”被拆出来）跳过
            continue
        best, ratio = None, 0.0
        for k, r in enumerate(rn):
            if not r:
                continue
            # 先用长度砍掉明显不像的，省时间
            if abs(len(r) - len(n)) > max(len(n), len(r)) * 0.6:
                continue
            q = difflib.SequenceMatcher(None, n, r).quick_ratio()
            if q <= ratio:
                continue
            r2 = difflib.SequenceMatcher(None, n, r).ratio()
            if r2 > ratio:
                best, ratio = k, r2
        if ratio < threshold:
            bad.append((page, ratio, text))
    total = sum(1 for _, t in draft_paras if len(norm(t)) >= 25)
    print(f"\n== 正文段落：脚本 {total} 段（≥25 字），相似度 < {threshold} 的 {len(bad)} 段 ==")
    for page, ratio, text in bad[:show]:
        print(f"  p{page} 相似度 {ratio:.2f}  {text[:80]}")
    if len(bad) > show:
        print(f"  …还有 {len(bad) - show} 段")
    if total:
        print(f"  段落命中率：{(total - len(bad)) / total:.1%}")
    return len(bad)


def sections(headings, paras):
    """按小标题把正文切成节：[(标题, 正文拼接)]。标题用 norm 后的文字做 key。"""
    # paras 没记标题归属，重建：再扫一遍文件更简单，但这里用顺序近似——
    # 正文段落与其前面最近的小标题同属一节。
    out, cur, buf = [], None, []
    for page, text in paras:
        buf.append(text)
    return out


def cmp_sections(ref_path, draft_path, show=18):
    """按「小标题 → 该节所有正文」比对，绕开分段差异（我改稿时常合并/拆分段）。"""
    def load(path):
        secs, cur, buf = [], None, []
        in_code = False
        raw = open(path, encoding="utf-8").read()
        raw = re.sub(r"<!--.*?-->", lambda m: (re.search(r"框标题[：:]\s*(.*?)\s*$", m.group(0)).group(1)
                                              if "框标题" in m.group(0) else ""),
                     raw, flags=re.S)
        for line in raw.splitlines():
            line = line.rstrip("\n")
            if line.startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            m = H_RE.match(line)
            if m:
                if cur is not None:
                    secs.append((cur, "".join(buf)))
                cur, buf = (len(m.group(1)), m.group(2).strip()), []
                continue
            if line.startswith("<!--"):
                m = re.search(r"框标题[：:]\s*(.*?)\s*-->", line)
                if m:
                    buf.append(m.group(1))
                continue
            if line.startswith((":::", "|")) or not line.strip():
                continue
            buf.append(drop_table_dump(line.strip()))
        if cur is not None:
            secs.append((cur, "".join(buf)))
        return secs

    ref = [(h, norm(t)) for h, t in load(ref_path)]
    dra = [(h, norm(t)) for h, t in load(draft_path)]
    dmap = {}
    for h, t in dra:
        dmap.setdefault(norm(h[1]), []).append((h, t))
    rows = []
    for h, t in ref:
        cands = dmap.get(norm(h[1]), [])
        if not cands:
            rows.append((0.0, h, "脚本没有这一节", len(t)))
            continue
        best = max(cands, key=lambda c: difflib.SequenceMatcher(None, t, c[1]).ratio()
                   if t and c[1] else 0)
        r = difflib.SequenceMatcher(None, t, best[1]).ratio() if t and best[1] else 0.0
        rows.append((r, h, "", len(t)))
    rows.sort()
    bad = [x for x in rows if x[0] < 0.97]
    print(f"\n== 按节比对正文：{len(ref)} 节，相似度 < 0.97 的 {len(bad)} 节 ==")
    for r, h, note, ln in bad[:show]:
        print(f"  {r:.3f}  H{h[0]} {h[1][:44]}   {note or ('人工 %d 字' % ln)}")
    if len(bad) > show:
        print(f"  …还有 {len(bad) - show} 节")
    if ref:
        print(f"  节命中率（≥0.97）：{(len(ref) - len(bad)) / len(ref):.1%}")
    return len(bad)


def _grams(text, n=4):
    return {text[i:i + n] for i in range(max(0, len(text) - n + 1))}


def cmp_coverage(ref_path, draft_path, show=20):
    """覆盖率：人工稿每个段落里，有多少 4-gram 在草稿全文中出现过。
    这是最稳的指标——不依赖分段、不依赖标题对齐，只看“这段文字草稿到底抓到没有”。"""
    def load(path):
        raw = open(path, encoding="utf-8").read()
        raw = re.sub(r"<!--.*?-->", lambda m: (re.search(r"框标题[：:]\s*(.*?)\s*$", m.group(0)).group(1)
                                              if "框标题" in m.group(0) else ""), raw, flags=re.S)
        blocks, buf, in_code = [], [], False
        for line in raw.splitlines():
            if line.strip().startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            if line.startswith(("|", ":::")) or not line.strip():
                if buf:
                    blocks.append("".join(buf)); buf = []
                continue
            buf.append(line.strip())
        if buf:
            blocks.append("".join(buf))
        return [norm(b) for b in blocks if len(norm(b)) >= 30]

    ref, dra = load(ref_path), load(draft_path)
    pool = set()
    for t in dra:
        pool |= _grams(t)
    tot = cov_chars = 0
    bad = []
    for t in ref:
        g = _grams(t)
        hit = len(g & pool) / len(g) if g else 0
        tot += len(t); cov_chars += len(t) * hit
        if hit < 0.85:
            bad.append((hit, t))
    print(f"\n== 覆盖率（草稿抓到了人工稿多少字）：{cov_chars / max(tot, 1):.1%} ==")
    bad.sort()
    print(f"   抓得不全的段落 {len(bad)} / {len(ref)} 段（<85%）")
    for hit, t in bad[:show]:
        print(f"  {hit:.2f}  {t[:76]}")
    if len(bad) > show:
        print(f"  …还有 {len(bad) - show} 段")
    return cov_chars / max(tot, 1)


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 2
    ref_path, draft_path = argv[1], argv[2]
    rh, rboxes, rcaps, rparas = parse(ref_path)
    dh, dboxes, dcaps, dparas = parse(draft_path)

    n1 = cmp_sequence([("H%d" % lv) + t for lv, t in rh],
                      [("H%d" % lv) + t for lv, t in dh], "小标题（层级+文字）")
    n2 = cmp_sequence(["%s|%s" % (c, t) for c, t in rboxes],
                      ["%s|%s" % (c, t) for c, t in dboxes], "标注框（类别+标题）")
    n3 = cmp_sequence(rcaps, dcaps, "表题")
    cov = cmp_coverage(ref_path, draft_path)
    n5 = cmp_sections(ref_path, draft_path)
    n4 = cmp_paras(rparas, dparas)

    print("\n== 结论 ==")
    print(f"覆盖率 {cov:.1%}；小标题差异 {n1}、标注框差异 {n2}、表题差异 {n3}、"
          f"按节低相似 {n5}、低相似段落 {n4}")
    return 1 if (n1 or n2 or n3 or n4) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
