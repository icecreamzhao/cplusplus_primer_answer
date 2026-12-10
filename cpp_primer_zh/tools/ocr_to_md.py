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
    - 表格：以题注"表 N.N："（必须带冒号，正文里的"表3.1列出了…"不算）为入口整块圈出；
    - 标注框：行框周围底色亮度 ≤240 即灰底框（白纸 255，Note/Tip/WARNING 约 211-225），
      连续灰底行成组；标签在框内左侧或紧贴框下沿（Note/Tip/WARNING/警告/提示/N.N节练习），
      标签行本身在白底上，靠"短行 + x0 明显偏左"认；整行没识别出来时把左侧窄条再 OCR 一次；
    - 框内文字一律不参与"标题/代码"判定——书里的小标题顶到版心左边界且没有灰底，
      灰底缩进的是框内正文，两者用"底色 + x0"两个特征区分，不能只看缩进。

用法：
    python3 tools/ocr_to_md.py 103-106 --page-offset 26 --cache /tmp/ocrcache
    python3 tools/ocr_to_md.py 103-106 --page-offset 26 --out draft.md
"""
import argparse
import base64
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ocr_lib
from page_ocr import DEFAULT_PDF, is_blank, parse_pages, render

MM = 25.4
SECNUM = re.compile(r"^(\d+(?:\.\d+){1,2})\s*(\S.{0,23})$")
SPECIAL_HEAD = {"小结", "术语表"}
BOX_LABEL = re.compile(r"^(Note|WARNING|注意|提示|建议|练习|读者请注意)")
EX_ITEM = re.compile(r"^练习\s*\d+(?:\.\d+)*\s*[：:]")     # "练习2.1：…" 是题目，不是框标签


_PNG = {}          # page -> 渲染图路径（标签条二次识别要用）


def ocr_page(pdf, page, tmp, dpi, cache=None):
    """返回 [{x0,x1,y0,y1,h,text,conf}]（毫米，页面左上为原点）。"""
    cpath = pathlib.Path(cache) / f"p{page:04d}-v2.json" if cache else None
    if cpath and cpath.exists() and not _json_is_empty(cpath):
        return json.loads(cpath.read_text())
    png = render(pdf, page, tmp, dpi)
    _PNG[page] = str(png)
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
            r["bg"] = _bg_mean(png, r, dpi)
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


def _bg_mean(png, row, dpi):
    """行框周围的底色亮度：灰底框（Note/Tip/WARNING/练习）≈215-225，白纸 255。"""
    from PIL import Image
    im = _IMG_CACHE.get(str(png)) or Image.open(png).convert("L")
    _IMG_CACHE[str(png)] = im
    W, H = im.size
    pad_x = int(6 / MM * dpi)
    pad_y = int(0.6 / MM * dpi)
    x0 = max(0, int(row["x0"] / MM * dpi) - pad_x)
    x1 = min(W, int(row["x1"] / MM * dpi) + pad_x)
    y0 = max(0, int(row["y0"] / MM * dpi) - pad_y)
    y1 = min(H, int(row["y1"] / MM * dpi) + pad_y)
    if x1 <= x0 or y1 <= y0:
        return 255
    hist = im.crop((x0, y0, x1, y1)).histogram()
    bright = [(i, c) for i, c in enumerate(hist) if i >= 200 and c]
    total = sum(c for _, c in bright)
    if not total:
        return 0
    seen = 0
    for i, c in bright:            # 只统计背景像素的亮度中位数，避开字
        seen += c
        if seen >= total / 2:
            return i
    return 255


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


def _json_is_empty(path):
    """空数组的缓存 = 上次 OCR 失败留下的，别信它，重新认一遍。"""
    try:
        return not json.loads(pathlib.Path(path).read_text())
    except Exception:
        return True


_HAN = "\u4e00-\u9fff"            # 只算汉字：全角标点、括号不算
# 英文/数字，含 C++、std::size、arr[0] 这类尾巴；开括号不算（中文里"字节(B)"不加空格），
# 斜杠也不算（"和/或"不能拆成"和 / 或"）
_LAT_AFTER = "\\-A-Za-z0-9+.#%)\\]"      # 出现在它左边的东西后面要空格
_LAT_BEFORE = "\\-A-Za-z0-9+.#%"          # 出现在它右边的东西前面要空格（开括号不算）


def space_cjk_latin(text):
    """中文与英文/数字之间加空格（用户定的排版规则）：使用C++版本的 → 使用 C++ 版本的。

    `行内代码` 整段挖出来占位，一个字符都不动；全角标点两侧不加空格。
    """
    spans = []

    def keep(m):
        spans.append(m.group(0))
        return f"\x00{len(spans) - 1}\x00"

    masked = re.sub(r"`[^`]*`", keep, text)
    masked = re.sub(f"([{_HAN}])([{_LAT_BEFORE}\x00])", r"\1 \2", masked)
    masked = re.sub(f"([{_LAT_AFTER}\x00])([{_HAN}])", r"\1 \2", masked)
    masked = re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], masked)
    masked = re.sub(r"[ \t]{2,}", " ", masked)
    return re.sub(r" +([，。；：、！？）》”’])", r"\1", masked)


def body_metrics(rows):
    """正文左边距与行高：只统计中文为主的行走（把代码/表格排除在外）。"""
    if not rows:                    # 空白页/纯图页：OCR 一行都没有
        return 0.0, 0.0
    prose = [r for r in rows if ascii_ratio(r["text"]) < 0.45 and r["h"] > 0]
    if not prose:
        prose = rows
    # 表里的"定义/说明"列会整片从 55mm 起排，众数会被它拉走（p125 的迭代器运算表就这样，
    # body_x 变成 55 之后所有"贴左"的判断都失效）。只在最左那一带里取众数。
    left = min(r["x0"] for r in prose)
    near = [r["x0"] for r in prose if r["x0"] <= left + 10]
    return mode(near or [r["x0"] for r in prose]), median([r["h"] for r in prose])


TINT_MAX = 240                      # 底色低于此值 = 在灰底框里
LABEL_RE = re.compile(r"^(Note|Tip|WARNING|注意|提示|警告|建议[：:].*|\d+(?:\.\d+)*\s*节练习)$")
LABEL_MAP = {
    "note": (".notice", "说明"),
    "tip": (".tip", "提示"),
    "warning": (".caution", "警告"),
    "注意": (".tip", "提示"),
    "提示": (".tip", "提示"),
    "警告": (".caution", "警告"),
}


TITLE_MAP = (
    (re.compile(r"^(关键概念|术语|概念)"), ".sidebar"),
    (re.compile(r"^(最佳实践|best\s*practice)", re.I), ".bestpractice"),
    (re.compile(r"^(建议|advice)", re.I), ".tip"),
    (re.compile(r"^(提示|注意|note\b|tip\b)", re.I), ".tip"),
    (re.compile(r"^(警告|warning)", re.I), ".caution"),
    (re.compile(r"^(练习|节练习)"), ".exercise"),
)


def map_title(t):
    """框顶那行如果本身就是标题（建议：…/关键概念：…/内置类型的机器实现），直接当标签用，
    不必再走"标签关键字 → 白底短行 → 裁图 OCR → 视觉模型"那条链。"""
    t = re.sub(r"\s+", " ", t).strip()
    if not t or len(t) > 18 or re.search(r"[。！？]", t):
        return None
    if t in ("小结", "术语表"):        # 章末标题，交给标题判定
        return None
    for rx, cls in TITLE_MAP:
        if rx.match(t):
            return (cls, t)
    # 没有任何前缀的短标题（"内置类型的机器实现"）在本书里都是 sidebar
    if len(t) <= 14 and not t.endswith(("。", "，", "、", "；")):
        return (".sidebar", t)
    return None


def box_label_of(t):
    """框标签 → (类名, 中文标题)；练习返回 exercise。"""
    t = t.strip()
    m = re.match(r"^(\d+(?:\.\d+)*)\s*节练习$", t)
    if m:
        return ".exercise", f"{m.group(1)} 节练习"
    key = t.lower() if t.isascii() else t
    return LABEL_MAP.get(key)


_CTX = {}          # pdf / tmp / dpi：命中缓存时没有渲染图，需要时才补渲染


def _png_for(page):
    if page in _PNG:
        return _PNG[page]
    if not _CTX:
        return None
    png = render(_CTX["pdf"], page, _CTX["tmp"], _CTX["dpi"])
    _PNG[page] = str(png)
    return str(png)


def label_from_strip(png, rows, start, end, body_x, interior_x, body_h, dpi):
    """框标签有时整行没被识别（Tip 这种小字 + 图标的），单独把左侧窄条再 OCR 一次。"""
    if not png:
        return None
    from PIL import Image
    im = Image.open(png).convert("L")
    W, H = im.size
    y0 = int(max(0, rows[start]["y0"] - body_h * 1.5) / MM * dpi)
    y1 = int(min(im.size[1], rows[end]["y1"] + body_h * 2.0) / MM * dpi)
    x0 = int(max(0, body_x - 2) / MM * dpi)
    x1 = int(min(W, interior_x - 1) / MM * dpi)
    if x1 <= x0 or y1 <= y0:
        return None
    import tempfile as _tf
    strip = pathlib.Path(_tf.mkdtemp()) / "label.png"
    im.crop((x0, y0, x1, y1)).resize(((x1 - x0) * 2, (y1 - y0) * 2)).save(strip)
    hits = ocr_lib.paddle_batch([str(strip)]).get(str(strip), [])
    for ln in hits:
        t = ln["text"].strip()
        if len(t) <= 14 and box_label_of(t):
            return box_label_of(t)
    return None


# 视觉模型：默认走 Hermes profile 里配置的那台 llama-swap（Windows 192.168.8.117:11434），
# 直连 HTTP，不再 ssh 到 WSL 里 curl——隧道一抖整轮识别就废。
VL = {"on": False, "model": os.environ.get("VL_MODEL", "gemma4-12b"),
      "ssh": "",                                   # 留空=直连；填了才走 ssh curl
      "base": "http://127.0.0.1:8091/v1", "key": "", "profile": "qwen4",
      "zoom": 2, "timeout": 600, "cache_path": None, "cache": {},
      "fb_model": None, "fb_cache": {}, "fb_path": None}


def load_vl_profile(name):
    """从 Hermes profile 的 config.yaml 取 model.base_url / api_key / default。
    key 只在内存里用，不打印、不写缓存。"""
    home = pathlib.Path.home() / ".hermes"
    cfg = home / "config.yaml" if name in ("", "default") else home / "profiles" / name / "config.yaml"
    if not cfg.exists():
        print(f"  [vl] 找不到 profile 配置：{cfg}", file=sys.stderr)
        return False
    txt = cfg.read_text(encoding="utf-8")
    m = re.search(r"^model:\n((?:\s+.*\n)+)", txt, re.M)
    if not m:
        return False
    blk = m.group(1)
    for key, field in (("default", "model"), ("base_url", "base"), ("api_key", "key")):
        mm = re.search(rf"^\s+{key}:\s*(\S+)", blk, re.M)
        if mm:
            VL[field] = mm.group(1)
    return True

VL_PROMPT = (
    "这张图是中文技术书 C++ Primer（第 5 版）里一个灰色标注框的左上角。"
    "请只输出图中最上面那一行文字，照抄即可——它可能是 Note / Tip / WARNING，"
    "也可能是「建议：…」「关键概念：…」「术语：…」「最佳实践」「2.3 节练习」，"
    "或者任意自定义小标题（例如「内置类型的机器实现」）。"
    "不要解释，不要输出框内正文。图中没有文字就输出 NONE。"
)

# 视觉模型给的标签 → 本项目方言（类别, 标题）
VL_LABELS = [
    (re.compile(r"best\s*practices?", re.I), (".bestpractice", "最佳实践")),
    (re.compile(r"^\s*notes?\b", re.I), (".notice", "说明")),
    (re.compile(r"^\s*tips?\b", re.I), (".tip", "提示")),
    (re.compile(r"warn", re.I), (".caution", "警告")),
    (re.compile(r"建议|advice", re.I), (".tip", None)),
    (re.compile(r"关键概念|术语|key concept|terminology", re.I), (".sidebar", None)),
    (re.compile(r"最佳实践"), (".bestpractice", "最佳实践")),
    (re.compile(r"\d+(?:\.\d+)*\s*节练习|exercises?"), (".exercise", None)),
]


# 标签一定以这些词开头；不是这些词开头、又长又带标点的，多半是模型把框内正文抄出来了
LABEL_PREFIX = re.compile(
    r"^\s*(note|tip|warning|建议|关键概念|术语|最佳实践|提示|注意|练习|小结|术语表)", re.I)


def _map_vl(line):
    """视觉模型返回的一行 → (类别, 标题)。
    缓存文件里可能是旧版本写下的 [类别, 标题] 数组（JSON 把 tuple 变成 list），
    这种直接当结果用。"""
    if isinstance(line, (list, tuple)):
        return tuple(line) if len(line) == 2 else None
    if not isinstance(line, str):
        return None
    line = line.strip().strip("`*。.,，:：")
    if not line or line.upper() == "NONE":
        return None
    if line in ("小结", "术语表"):      # 章末标题，不是框（必须排在标签匹配之前）
        return None
    for rx, (cls, title) in VL_LABELS:
        if rx.search(line) and len(line) <= 26:
            return (cls, title or line)
    # 不是标签开头、又长又带标点 → 模型抄了正文第一行，丢掉
    if not LABEL_PREFIX.match(line) and (len(line) > 14 or re.search(r"[。，；：、！？]", line)):
        return None
    # 有前缀就按前缀定类（提示→tip、建议→tip、关键概念/术语→sidebar、最佳实践→bestpractice）
    if LABEL_PREFIX.match(line):
        for rx2, cls2 in TITLE_MAP:
            if rx2.match(line):
                return (cls2, line)
    # 认不出类型但有文字：本书这种自定义标题的框都是 sidebar
    return (".sidebar", line) if len(line) <= 30 else None


def _vl_ask(img_path, model=None):
    """把裁图发给 llama-swap（OpenAI 兼容），返回标签文字。失败返回 None。"""
    try:
        b64 = base64.b64encode(pathlib.Path(img_path).read_bytes()).decode()
        req = {"model": model or VL["model"],
               "messages": [{"role": "user", "content": [
                   {"type": "text", "text": VL_PROMPT},
                   {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}]}],
               "max_tokens": 1200, "temperature": 0}
        url = VL["base"].rstrip("/") + "/chat/completions"
        body = json.dumps(req).encode()
        if VL["ssh"]:                       # 远端端点才走 ssh
            r = subprocess.run(
                ["ssh", VL["ssh"], f'curl -s --max-time {VL["timeout"]} {url} '
                 f'-H "Content-Type: application/json" -d @-'],
                input=body, capture_output=True, timeout=VL["timeout"] + 30)
            out = r.stdout
        else:
            rq = urllib.request.Request(url, data=body, headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + VL["key"]})
            with urllib.request.urlopen(rq, timeout=VL["timeout"]) as resp:
                out = resp.read()
        d = json.loads(out)
        msg = d["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        if not text:
            # 思考型模型偶尔只吐 reasoning（"The user wants me to identify…"），
            # 那不是标签，宁可不认也别造一个假标签出来
            print("  [vl] content 为空（只有 reasoning），当作没认出来", file=sys.stderr)
        return text or None
    except Exception as e:                # 网络/模型不可用不能拖垮整轮识别
        print(f"  [vl] 调用失败：{e}", file=sys.stderr)
        return None


def vl_label(png, rows, start, body_x, body_h, dpi, page):
    """裁框左上角（标签区）交给视觉模型认类别。结果按 (页, y) 缓存。"""
    if not (VL["on"] and png):
        return None
    y0 = rows[start]["y0"]
    key = f"p{page}@y{y0:.0f}"
    if key in VL["cache"]:
        return _map_vl(VL["cache"][key])
    from PIL import Image
    im = Image.open(png)
    W, H = im.size
    box = (int(max(0, body_x - 4) / MM * dpi), int(max(0, y0 - 4) / MM * dpi),
           int(min(W, (body_x + 80) / MM * dpi)), int(min(H, (y0 + 22) / MM * dpi)))
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    tmp = pathlib.Path(tempfile.mkdtemp()) / "vlbox.png"
    crop = im.crop(box)
    if VL["zoom"] and VL["zoom"] != 1:
        crop = crop.resize((crop.width * VL["zoom"], crop.height * VL["zoom"]),
                           Image.LANCZOS)
    crop.save(tmp)
    t0 = time.time()
    raw = _vl_ask(tmp)
    dt = time.time() - t0
    line = (raw or "").splitlines()[0] if raw else ""
    VL["cache"][key] = line                # 存原始回答，映射在读取时做
    res = _map_vl(line)
    if res:
        print(f"  [vl] p{page} → {res[0]} 「{res[1]}」 {dt:.1f}s", file=sys.stderr)
    elif not VL["fb_model"]:
        print(f"  [vl] p{page} → 未识别（{line[:20]!r}, {dt:.1f}s）", file=sys.stderr)
    # 主模型没认出来 → 问备用模型（默认不启用；qwen4 更准但 20 倍慢）
    if res is None and VL["fb_model"]:
        if key in VL["fb_cache"]:
            res = _map_vl(VL["fb_cache"][key])
        else:
            t1 = time.time()
            raw2 = _vl_ask(tmp, model=VL["fb_model"])
            line2 = (raw2 or "").splitlines()[0] if raw2 else ""
            VL["fb_cache"][key] = line2
            res = _map_vl(line2)
            print(f"  [vl] p{page} → 备用 {VL['fb_model']} "
                  f"{('「' + res[1] + '」') if res else '也没认出来'} {time.time() - t1:.1f}s",
                  file=sys.stderr)
    _vl_save()
    return res


def _vl_save():
    for path, data in ((VL["cache_path"], VL["cache"]), (VL["fb_path"], VL["fb_cache"])):
        if not path:
            continue
        try:
            pathlib.Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=0))
        except Exception:
            pass


def detect_boxes(rows, body_x, body_h, skip=frozenset(), png=None, dpi=400, page=None):
    """灰底框成组：连续灰底行 + 紧邻的短标签行（标签在白底上，靠 x0 偏左识别）。"""
    def tinted(k):
        # 表格行也有灰底（隔行底纹），先排除掉，否则整张表会被当成一个框
        return k not in skip and rows[k].get("bg", 255) <= TINT_MAX

    def label_like(k):
        t = rows[k]["text"].strip()
        return len(t) <= 14 and (box_label_of(t) is not None
                                 or re.match(r"^(best|practices?)$", t, re.I) is not None)

    boxes, i, n, used = [], 0, len(rows), set()
    while i < n:
        if not tinted(i) or i in used:
            i += 1
            continue
        j = i
        while j + 1 < n:
            if tinted(j + 1) and rows[j + 1]["y0"] - rows[j]["y1"] < body_h * 1.6:
                # 下一行是"建议：…"这类框顶标题 = 紧邻的另一个框开始了（p67 两个 Tip 上下相邻，
                # 中间只隔 4.8mm 行距，靠间距分不开）
                if rows[j + 1]["kind"] == "boxlabel":
                    break
                j += 1
            else:
                # 白底的标签行夹在两个灰底之间（Note/Tip 常压在框中间；"Best"/"Practices"
                # 还会拆成两行）。往下最多看 3 行，只要下一段灰底紧跟着就跳过去继续。
                look = j + 1
                while (look < n and look - j <= 3 and not tinted(look)
                       and len(rows[look]["text"].strip()) <= 12):
                    look += 1
                if (look > j + 1 and look < n and tinted(look)
                        and not EX_HEAD.match(rows[look]["text"].strip())
                        and rows[look]["y0"] - rows[look - 1]["y1"] < body_h * 1.6):
                    j = look       # 那行要是"3.4.1 节练习"，就是下一个框的顶栏，不能吞
                    continue
                break
        # 标签行：框前后各两行内的短行，且 x0 明显在框内文字左侧
        interior_x = min(r["x0"] for r in rows[i:j + 1])
        label, label_i = None, None
        # 框标签在书里一律贴框的下沿（WARNING/Note/Tip 都在左下），先看下方两行，
        # 再看上方两行；命中第一个就停——否则会把下一个框的"练习"标签吞进来。
        for k in (list(range(i, j + 1))          # 标签常压在框中间（Note/Tip）
                  + list(range(j + 1, min(n, j + 3)))
                  + list(range(max(0, i - 2), i))):
            if k in used:            # 已被上一个框消费掉的标签行，不能再被抢一次
                continue
            r = rows[k]
            t = r["text"].strip()
            inside = i <= k <= j
            # "Best"/"Practices" 会被拆成两行，还可能被 merge_same_line 排到正文前面，
            # 所以这两行不看 x0、不分前后，只要和另一半同框就算命中
            bp = re.match(r"^(best|practices?)$", t, re.I)
            if not inside and not bp and r["x0"] >= interior_x - 4:
                continue
            lab = box_label_of(t) if len(t) <= 14 else None
            if not lab and bp:
                other = r"practices?\b" if t.lower().startswith("best") else r"^best$"
                for m in list(range(k + 1, min(n, k + 4))) + list(range(max(0, k - 3), k)):
                    if re.match(other, rows[m]["text"].strip(), re.I):
                        lab = (".bestpractice", "最佳实践")
                        break
            if not lab and k == i:
                # 框顶那行就是标题（关键概念：…/提示：…/建议：…/自定义短标题）
                lab = map_title(t)
            if lab:
                label, label_i = lab, k
                break
        if not label:
            label = label_from_strip(png, rows, i, j, body_x, interior_x, body_h, dpi)
        if not label and page is not None:
            label = vl_label(png, rows, i, body_x, body_h, dpi, page)
        body = [r for k, r in enumerate(rows[i:j + 1]) if r["text"].strip()]
        if not label:
            # 练习框的顶栏有时整条压在灰底里（p125 的 3.4.1），标签 OCR 认不出，但文字本身认得
            for r in body[:3]:
                mt = EX_HEAD.match(r["text"].strip())
                if mt:
                    label = (".exercise", re.sub(r"\s*节练习", " 节练习", r["text"].strip()))
                    label_i = label_i if label_i is not None else rows.index(r)
                    break
        start = min(i, label_i if label_i is not None else i)
        end = max(j, label_i if label_i is not None else j)
        used.update(range(start, end + 1))
        boxes.append({"start": start, "end": end,
                      "cls": label[0] if label else None,
                      "title": label[1] if label else None,
                      "rows": body})
        i = j + 1

    # 练习框：书中是白底 + 顶栏标签（"3.1 节练习"），没有灰底，只能按标签找
    for k, r in enumerate(rows):
        if (k in used or k in skip or not EX_HEAD.match(r["text"].strip())
                or r["x0"] > body_x + 4.5):
            continue
        j = k
        while j + 1 < n:
            nx = rows[j + 1]
            if nx["kind"] not in ("body", "indent", "code"):
                break                       # 标题 / 另一个框标签：练习区到此为止
            if nx.get("bg", 255) <= TINT_MAX:
                break                       # 灰底 = 别的标注框，别吞
            if EX_HEAD.match(nx["text"].strip()):
                break
            # 练习题目之间段落间距比正文大，阈值放宽到 2.4 倍行高
            if nx["y0"] - rows[j]["y1"] >= body_h * 2.4:
                break
            j += 1
        boxes.append({"start": k, "end": j, "cls": ".exercise",
                      "title": re.sub(r"\s*节练习", " 节练习", r["text"].strip()),
                      "rows": [rows[x] for x in range(k, j + 1)]})
        used.update(range(k, j + 1))
    # 练习框兜底：题目常是白底，而框本身可能只有一条灰底的顶栏 —— 往后吃到下一个
    # 标题/框/灰底为止，否则 ::: 里只有标题、题目散在外面
    box_starts = {b["start"] for b in boxes}
    for b in boxes:
        if b["cls"] != ".exercise" or b["end"] - b["start"] > 2:
            continue
        j = b["end"]
        while j + 1 < n:
            nx = rows[j + 1]
            if nx["kind"] not in ("body", "indent", "code") or (j + 1) in box_starts:
                break
            if nx.get("bg", 255) <= TINT_MAX or EX_HEAD.match(nx["text"].strip()):
                break
            if nx["y0"] - rows[j]["y1"] >= body_h * 2.4:
                break
            j += 1
        if j > b["end"]:
            b["end"] = j
            b["rows"] = [rows[x] for x in range(b["start"], j + 1)]
    boxes.sort(key=lambda b: b["start"])
    return boxes


def classify(rows, body_x, body_h, ink_med=0.0):
    for r in rows:
        t = r["text"].strip()
        r["kind"] = "body"
        r["boxed"] = r.get("bg", 255) <= TINT_MAX
        if EX_HEAD.match(t) and r["x0"] <= body_x + 4.5:
            # 练习框顶栏：书里会略微缩进（+2.5mm），必须排在编号标题之前判，
            # 否则 "2.3.3 节练习" 会被 SECNUM 抢走当二级标题
            r["kind"] = "boxlabel"
            continue
        m = SECNUM.match(t)
        secnumish = bool(m) and not t.endswith("。") and "（第" not in t and not t.startswith(m.group(1) + "节")
        if m and secnumish and not r["boxed"] and r["x0"] <= body_x + 1.5:
            # 3.1 → 一级，3.2.2 → 二级（本书章节号层级 = 点的个数）
            r["kind"] = "h%d" % max(1, m.group(1).count("."))
            continue
        if t in SPECIAL_HEAD and not r["boxed"] and r["x0"] <= body_x + 1.5:
            r["kind"] = "h1"
            continue
        if EX_HEAD.match(t) and r["x0"] <= body_x + 2:
            r["kind"] = "boxlabel"
            continue
        starts_quote = t[:1] in "\"“'‘（(《"
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in t)
        if (ink_med and has_cjk and len(t) <= 24 and r.get("ink", 0) > ink_med * 1.25
                and not r["boxed"] and r["x0"] <= body_x + 1.5
                and t[-1] not in "。：:，、；" and not starts_quote):
            r["kind"] = "h3"      # 粗体短行 = 无编号小标题
            continue
        if BOX_LABEL.match(t) and not EX_ITEM.match(t) and r["x0"] > body_x:
            r["kind"] = "boxlabel"
            continue
        if r["x0"] > body_x + 3.5 and not r["boxed"]:
            far_right = r["x0"] > body_x + 30
            deep = r["x0"] > body_x + 5.5
            cjk_ratio = 1.0 - ascii_ratio(t)
            looks_code = (ascii_ratio(t) > 0.6 or t.startswith("//") or far_right or deep) and \
                         re.search(r"[;(){}\[\]=<>+*/#\"]|^\d+/", t) and \
                         (cjk_ratio < 0.35 or t.startswith("//"))
            if looks_code:
                # 句子收尾的顿号/逗号/句号 = 这是被断开的一行正文（p167 "较大的char类型…提升成
                # int、unsigned int、"），代码行不会这么收尾
                if t[-1] in "、，。":
                    r["kind"] = "indent"
                    continue
                r["kind"] = "code"
                continue
        if r["x0"] > body_x + 2.0:
            r["kind"] = "indent"
    return rows


# 代码本体里的全角/异体字符（OCR 常把 - 认成 −、? 认成 ？）：
# 只改 // 之前的部分，注释里的中文标点必须原样保留
CODE_FIX = str.maketrans({"−": "-", "？": "?", "，": ",", "；": ";", "：": ":",
                          "（": "(", "）": ")", "！": "!", "～": "~", "＋": "+"})


def fix_code_line(t):
    head, sep, tail = t.partition("//")
    return head.translate(CODE_FIX) + sep + tail


CAPTION = re.compile(r"^表\s*\d+\.\d+\s*[：:]")
EX_HEAD = re.compile(r"^\d+(?:\.\d+)*\s*节练习$")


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
        # 表格下面紧跟着的标注框（p108 表 3.3 之后的"建议："框）不能被表格区吞掉
        if box_label_of(r["text"].strip()) or LABEL_PREFIX.match(r["text"].strip()) \
                or EX_HEAD.match(r["text"].strip()):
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
    if bucket:
        out.extend(_join_bucket(bucket))
    return out


def _join_bucket(bucket):
    """同一视觉行里，右侧的代码/注释并到左边那行，注释对齐到固定列。"""
    if not bucket:
        return []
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




# ---------------------------------------------------------------- 面板表
PANEL_TITLE_MAX = 16
NOPLAIN = {"Unicode", "UTF-8", "ASCII"}


def _cell_md(t):
    """单元格转 md：标识符加反引号，汉字说明文字保持原样。
    表达式/运算符单元格必须整格包成行内代码：裸的 ^ 和 _ 会被 LaTeX 当成上下标
    （表 4.3 的 expr1 ^ expr2 就是这样把整章编译搞挂的）；单元格里的 | 也要转义。"""
    t = t.strip()
    if not t:
        return ""
    if not re.search(r"[\u4e00-\u9fff]", t) and re.search(r"[\^&|~<>!%=]", t):
        return "`" + t.replace("|", "\\|") + "`"
    if re.search(r"[\u4e00-\u9fff]", t):          # 含汉字：一格就是"f或F"才拆
        m = re.fullmatch(r"([A-Za-z0-9_]+)\s*或\s*([A-Za-z0-9_]+)", t)
        return f"`{m.group(1)}` 或 `{m.group(2)}`" if m else t
    if re.search(r"\s(or|and)\s", t):             # "u or U"
        return " ".join(w if w in ("or", "and") else f"`{w}`" for w in t.split())
    if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_ .\-+]*", t):
        return f"`{t}`" if (" " in t or t not in NOPLAIN) else t
    return t


def _grid_lines(rs, cols):
    """按列簇把单元格分组、列内按 y 排序，再按行号拼回二维网格。
    书里 表 2.3（C++ 关键字）、表 2.4（操作符替代名）都是"一列一列"排的，
    同一 y 上只有一格，靠 y 聚行会拼出满屏空洞。"""
    per = [[] for _ in cols]
    for r in rs:
        c = min(range(len(cols)), key=lambda i: abs(cols[i][0] - r["x0"]))
        per[c].append(r)
    for c in per:
        c.sort(key=lambda r: r["y0"])
    n = max(len(c) for c in per)
    return [[c[i] if i < len(c) else None for c in per] for i in range(n)]


def _cluster(xs, tol=6.0, merge_gap=12.0):
    """把 x0 聚成列簇，返回 [(left, right)]。
    表头单元格常右对齐（"用法" 起在 122mm，数据从 113mm 起），按 tol 会多切一列；
    所以最后再把挨得近（<12mm）的相邻簇并回去。"""
    xs = sorted(xs)
    cl, cur = [], [xs[0]]
    for x in xs[1:]:
        if x - cur[-1] <= tol:
            cur.append(x)
        else:
            cl.append(cur); cur = [x]
    cl.append(cur)
    out = [(min(c), max(c)) for c in cl]
    merged = [out[0]]
    for left, right in out[1:]:
        if left - merged[-1][1] < merge_gap:
            merged[-1] = (merged[-1][0], right)
        else:
            merged.append((left, right))
    return merged


def detect_panels(rows, cap_i, body_x, body_h, ink_med, col_w=76.0):
    """表题下面若是"无框线 + 多列 + 每列自带粗体小标题"的版式（书里的面板表，
    如 表 2.2 指定字面值的类型），按列簇和小标题重建成若干 ::: {.panel} 块。
    返回 (end_i, md_text)；不像面板表时返回 (None, None)。"""
    n = len(rows)
    cap = rows[cap_i]
    bold = max(0.18, ink_med * 1.85)

    # 1) 圈出带内所有行：短、窄、行距正常
    band, j, prev_bottom = [], cap_i + 1, cap["y1"]
    while j < n:
        r = rows[j]
        t = r["text"].strip()
        if not t:
            j += 1
            continue
        if r["y0"] - prev_bottom > 12:
            break
        if len(t) >= 28 or (r["x1"] - r["x0"]) > col_w * 0.72:
            break
        if CAPTION.match(t) or EX_HEAD.match(t):   # 下一张表的题注 / 练习框顶栏：带到此为止
            break
        band.append(r)
        prev_bottom = r["y1"]
        j += 1
    if len(band) < 4:
        return None, None

    def is_title(r):
        t = r["text"].strip()
        if CAPTION.match(t) or re.match(r"^表\s*[A-Za-z0-9]", t):
            return False              # 题注不是面板小标题
        return (r.get("ink", 0) >= bold and len(t) <= PANEL_TITLE_MAX
                and any("\u4e00" <= ch <= "\u9fff" for ch in t)
                and t[-1] not in "。：:，、")

    # 2) 先按 y 聚成"行"（同一 y 上的几个单元格算一行），再判断这一行是不是面板小标题：
    #    整行都是粗体短中文才算——否则 表头里的粗体格（"最小匹配类型"）会被误当成标题。
    lines = []
    for r in band:
        if lines and abs(r["y0"] - lines[-1][0]) <= 1.6:
            lines[-1][1].append(r)
        else:
            lines.append([r["y0"], [r]])
    blocks = []
    for y, rs in lines:
        if all(is_title(r) for r in rs):
            blocks.append({"titles": rs, "lines": []})
        elif blocks:
            blocks[-1]["lines"].append(rs)
    blocks = [b for b in blocks if b["lines"]]
    if not blocks:                      # 无小标题：整块当一张普通表
        blocks = [{"titles": [], "lines": [[r] for r in band]}]
        if len(blocks[0]["lines"]) < 2:
            return None, None

    # 3) 每个块重建一张表
    panels = []
    for b in blocks:
        allrows = [r for rs in b["lines"] for r in rs]
        cols = _cluster([r["x0"] for r in allrows])
        if len(cols) < 2 or len(b["lines"]) < 2:
            return None, None

        def row_cells(rs):
            cells = [""] * len(cols)
            for r in rs:
                best = min(range(len(cols)), key=lambda c: abs(cols[c][0] - r["x0"]))
                cells[best] = (cells[best] + " " + r["text"].strip()).strip()
            return cells

        # 同一 y 上多于一格的占多数 → 真的是横排表格；否则按列拼
        multi = sum(1 for ln in b["lines"] if len(ln) > 1)
        if multi * 2 >= len(b["lines"]):
            grid = b["lines"]
        else:
            grid = _grid_lines(allrows, cols)
        def line_cells(ln):
            cells = [""] * len(cols)
            for r in ln:
                if r is None:
                    continue
                best = min(range(len(cols)), key=lambda c: abs(cols[c][0] - r["x0"]))
                cells[best] = (cells[best] + " " + r["text"].strip()).strip()
            return cells
        header = line_cells(grid[0])
        body_lines = [line_cells(g) for g in grid[1:] if any(x is not None for x in g)]

        if not b["titles"]:             # 普通表：一行一条，不带 ::: 包裹
            head_md = "| " + " | ".join(_cell_md(c) for c in header) + " |"
            sep = "| " + " | ".join(":---" for _ in cols) + " |"
            body_md = ["| " + " | ".join(_cell_md(c) for c in l) + " |" for l in body_lines]
            panels.append(space_cjk_latin("\n".join([head_md, sep] + body_md)) + "\n")
            continue
        if len(b["titles"]) == 1:
            groups = [(b["titles"][0]["text"].strip(), list(range(len(cols))))]
        else:
            tcs = [(t["text"].strip(), t["x0"] + (t["x1"] - t["x0"]) / 2) for t in b["titles"]]
            groups = []
            for gi in range(len(tcs)):
                idx = [c for c in range(len(cols))
                       if min(range(len(tcs)), key=lambda k: abs(cols[c][0] + 4 - tcs[k][1])) == gi]
                if idx:
                    groups.append((tcs[gi][0], idx))
            if len(groups) != len(tcs):
                return None, None
        for name, idx in groups:
            head_md = "| " + " | ".join(_cell_md(header[c]) for c in idx) + " |"
            sep = "| " + " | ".join(":---" for _ in idx) + " |"
            body_md = ["| " + " | ".join(_cell_md(l[c]) for c in idx) + " |"
                       for l in body_lines if any(l[c].strip() for c in idx)]
            grp = ' group="row"' if len(groups) > 1 else ""
            panels.append(f'::: {{.panel title="{name}"{grp}}}\n'
                          + "\n".join([head_md, sep] + body_md) + "\n:::\n")
    if not panels:
        return None, None
    return j, "\n".join(panels)



# ---------------------------------------------------------------- 版面后处理

def is_table_page(rows):
    """整页都是表格（表 4.4 运算符优先级表跨两页）：每行都窄、按列聚成 3+ 簇、
    没有通栏句子。按正文处理会把每个单元格输出成一行"代码"，minted 里必然 Overfull。"""
    if len(rows) < 20:
        return False
    narrow = sum(1 for r in rows if r.get("x1", r["x0"]) - r["x0"] < 40)
    if narrow / len(rows) < 0.9:
        return False
    return len(_cluster([r["x0"] for r in rows])) >= 3


def is_chapter_opener(rows):
    """章首页 = "第N章" + "内容" + 本节目录。标题和章内目录由 intro/模板负责，
    正文从这里开始，所以整页丢掉（否则会变成两个 .sidebar 假框 + 一段 TOC 垃圾）。
    目录行的点线 OCR 时常只剩一个点，不能按 "..." 数，按"节号开头的行"数。"""
    if not rows:
        return False
    texts = [r["text"].strip() for r in rows]
    if "内容" not in texts:
        return False
    return sum(1 for t in texts if re.match(r"^\d+\.\d+\s*\S", t)) >= 5


def reorder_columns(rows, body_x):
    """双栏页（术语表）重排成「先左栏到底、再右栏到底」。
    注意有些页是混排：上半页单栏小结、下半页双栏术语表 —— 只重排尾部那段
    连续窄行，前面的宽行原样保留。"""
    n = len(rows)
    if n < 20:
        return rows
    widest = max(r.get("x1", r["x0"]) for r in rows) - body_x
    if widest < 100:
        return rows
    narrow = 0.62 * widest
    k = n
    while k > 0 and (rows[k - 1].get("x1", rows[k - 1]["x0"]) - rows[k - 1]["x0"]) < narrow:
        k -= 1
    block = rows[k:]
    # 块首常是上一段正文的短尾行、或者"术语表"这个标题本身：退回去按正文处理
    while block and len(block) > 16 and not (TERM_START.match(block[0]["text"].strip())
                                             or block[0]["text"].strip() in SPECIAL_HEAD):
        k += 1
        block = block[1:]
    if len(block) < 16:
        return rows
    left = [r for r in block if r["x0"] <= body_x + 45]
    right = [r for r in block if r["x0"] > body_x + 45]
    if len(left) < 6 or len(right) < 6:
        return rows
    left.sort(key=lambda r: (r["y0"], r["x0"]))
    right.sort(key=lambda r: (r["y0"], r["x0"]))
    block = left + right
    for r in block:
        if r["text"].strip() not in SPECIAL_HEAD:
            r["gloss"] = True      # 双栏块 = 术语表，按条目输出成列表（标题除外）
    return rows[:k] + block


# 术语表条目：中文术语（english）…；英文侧可能是运算符（>>、—、~），不能只认字母
TERM_START = re.compile(r"^[^\s（(]{1,24}\s*[（(][A-Za-z_<>\-—+^~|&*=!]")


def glossary_items(rows):
    """双栏块按「中文术语（english）」起条，续行接到当前条目上。
    最后输出成 - 列表，条目边界比大段糊在一起好改。"""
    items, cur = [], None
    for r in rows:
        t = r["text"].strip()
        if not t:
            continue
        if TERM_START.match(t):
            if cur:
                items.append(cur)
            cur = t
        elif cur is not None:
            cur += t
        else:
            items.append(t)        # 页首的续行：上一页没写完的条目
    if cur:
        items.append(cur)
    return ["- " + space_cjk_latin(x) + "\n" for x in items]


def join_section_titles(rows, body_x):
    """节标题在书上是「编号在页边 + 标题正文缩进」两行同一高度（4.11 + 类型转换），
    分开输出会变成 "# 4.11" 加一句跑到正文里的标题。"""
    out = []
    i = 0
    while i < len(rows):
        r = rows[i]
        t = r["text"].strip()
        if (SECNUM.fullmatch(t) and r["x0"] <= body_x + 2.5
                and i + 1 < len(rows)
                and abs(rows[i + 1]["y0"] - r["y0"]) < 2.0
                and rows[i + 1]["x0"] > body_x + 5):
            merged = dict(r)
            merged["text"] = f"{t} {rows[i + 1]['text'].strip()}"
            merged["x1"] = rows[i + 1].get("x1", r.get("x1", r["x0"]))
            out.append(merged)
            i += 2
            continue
        out.append(r)
        i += 1
    return out


def escape_stars(text):
    """正文里的裸 * 必须转义：`int *ptr` 会被 pandoc 当成斜体开头，
    一路吃到段尾就变成 \\myitalic 参数不完整，整章编不过。**粗体** 不受影响。"""
    return re.sub(r"(?<!\*)\*(?!\*)", r"\\*", text)


def box_body_md(rows):
    """标注框正文：连续 code 行单独成 ``` 块，其余按段落 reflow。"""
    parts, buf, code = [], [], []

    def flush_para():
        if buf:
            parts.append(escape_stars(space_cjk_latin(ocr_lib.reflow([r["text"].strip() for r in buf]))))
            buf.clear()

    def flush_code():
        if code:
            parts.append("```cpp\n" + "\n".join(fix_code_line(r["text"].rstrip()) for r in code) + "\n```")
            code.clear()

    for r in rows:
        if r.get("kind") == "code":
            flush_para()
            code.append(r)
        else:
            flush_code()
            buf.append(r)
    flush_para()
    flush_code()
    return "\n\n".join(parts)


def build_md(pages, rows_by_page, metrics, page_offset=None, dpi=400):
    """metrics: 每页的 (正文左边距, 行高)。书是双面印刷，左右页版心差 ~4mm，
    必须逐页算——用全书一个值时，少的那一侧的粗体小标题会被当成缩进正文吞掉。"""
    out = []
    carry = None            # 上一页末尾没打完的一段（句子被分页切开）
    for p in pages:
        rows = rows_by_page[p]
        body_x, body_h = metrics[p]
        if page_offset:
            out.append(f"\n<!-- page {p - page_offset} -->\n")
        if not rows:
            continue
        gloss = [r for r in rows if r.get("gloss")]
        if gloss:
            rows = [r for r in rows if not r.get("gloss")]
            if carry:                   # 上一页没写完的句子，落在这里
                out.append(carry + "\n")
                carry = None
        indent_unit = 7.6          # 本版扫描的代码缩进一级 ≈7.6mm
        code_xs = [r["x0"] for r in rows if r["kind"] == "code"]
        if code_xs:
            base = min(code_xs)
            deltas = [round(x - base, 1) for x in code_xs if x - base > 1.5]
            if deltas:
                # 缩进单位至少 3mm：OCR 会把某个代码行多切 0.5mm 出来，取 min 会让
                # 后续行缩进几百个空格，minted 一行撑爆整页（Overfull 200pt）
                indent_unit = max(3.0, min(deltas))

        table_rows = set()
        for k, r in enumerate(rows):
            if CAPTION.match(r["text"].strip()):
                table_rows.update(range(k, table_region(rows, k, body_x, body_h)))
        # 面板表：单靠文字几何就能重建，先做掉，并让灰底框别把它当框
        inks = [r["ink"] for r in rows if r.get("ink")]
        ink_med = median(inks) if inks else 0.1
        panels = {}
        for k, r in enumerate(rows):
            if CAPTION.match(r["text"].strip()):
                end_i, md = detect_panels(rows, k, body_x, body_h, ink_med)
                if md:
                    panels[k] = (end_i, md)
                    table_rows.update(range(k, end_i))
        boxes = detect_boxes(rows, body_x, body_h, skip=frozenset(table_rows),
                             png=_png_for(p), dpi=dpi, page=p)
        box_at = {b["start"]: b for b in boxes}
        in_box = set()
        for b in boxes:
            in_box.update(range(b["start"], b["end"] + 1))

        para, code = ([carry] if carry else []), []
        carry = None
        i = 0
        prev_bottom = None

        def flush():
            nonlocal para, code
            if code:
                out.append("```cpp\n" + "\n".join(code) + "\n```\n")
                code = []
            if para:
                out.append(escape_stars(space_cjk_latin(ocr_lib.reflow(para))) + "\n")
                para = []

        while i < len(rows):
            if i in box_at:
                flush()
                b = box_at[i]
                body = [rr for rr in b["rows"] if rr["text"].strip()]
                if b["cls"] and body:
                    t0 = body[0]["text"].strip()
                    if t0 == b["title"]:
                        body = body[1:]     # 顶栏那行已经当标题用了，正文里去掉
                    elif t0.startswith(b["title"]):
                        body[0] = dict(body[0], text=t0[len(b["title"]):].lstrip())
                # 框里夹代码的（练习 4.32 的 for 循环）要保住代码块：混进正文的
                # 裸 * 会被 md2tex 当斜体，直接让这一章编不过
                text = box_body_md(body)
                if b["cls"]:
                    out.append(f'::: {{{b["cls"]} title="{space_cjk_latin(b["title"])}"}}\n{text}\n:::\n')
                else:
                    out.append(f"<!-- 灰色框但没认出标签，请人工判断类型 -->\n{text}\n")
                prev_bottom = rows[min(b["end"], len(rows) - 1)]["y1"]
                i = b["end"] + 1
                continue
            if i in in_box:            # 已经被框吃掉
                i += 1
                continue
            r = rows[i]
            kind, t = r["kind"], r["text"].strip()
            # 表格区：表题之后的整块圈出来（列宽/合并要人判断，不硬转）
            if CAPTION.match(t):
                flush()
                if i in panels:
                    end_i, md = panels[i]
                    out.append(f"**{space_cjk_latin(t)}**\n\n{md}")
                    prev_bottom = rows[min(end_i, len(rows)) - 1]["y1"]
                    i = end_i
                    continue
                end = table_region(rows, i, body_x, body_h)
                out.append(f"<!-- 表格（题注：{t}）—— 已圈出，待手工转 md 表格：")
                for rr in rows[i + 1:end]:
                    out.append(f"  {rr['x0']:.0f}mm| {rr['text'].strip()}")
                out.append("-->")
                i = end
                continue
            if kind in ("h1", "h2", "h3"):
                flush()
                out.append("#" * int(kind[1]) + " " + space_cjk_latin(t) + "\n")
            elif kind == "boxlabel":
                flush()
                out.append(f"<!-- 框标题：{t} -->")
            elif kind == "code":
                if para:
                    flush()
                lvl = min(8, max(0, round((r["x0"] - min(code_xs)) / indent_unit))) if code_xs else 0
                code.append("    " * lvl + fix_code_line(t).replace("\t", " "))
            else:
                if code:
                    flush()
                gap = (r["y0"] - prev_bottom) if prev_bottom is not None else 0
                if gap > body_h * 1.2 and para:      # 段间距变大 → 新段
                    flush()
                para.append(t)
            prev_bottom = r["y1"]
            i += 1
        if code:
            flush()
        for item in glossary_items(gloss):
            out.append(item)
        if para:
            joined = ocr_lib.reflow(para)
            if joined and joined[-1] not in "。！？；：”」』…":
                carry = joined          # 句子还没结束，跨页
                para = []
            else:
                flush()
    if carry:               # 全书最后一页的残句也要吐出来，不能静默丢掉
        out.append(carry + "\n")
    return "\n".join(x for x in out if x)


def main():
    ap = argparse.ArgumentParser(description="一键识别：页 → md 草稿")
    ap.add_argument("pages", nargs="?")
    ap.add_argument("--pdf", default=str(DEFAULT_PDF))
    ap.add_argument("--dpi", type=int, default=400)
    ap.add_argument("--page-offset", type=int, default=None, help="印刷页 = 物理页 - offset")
    ap.add_argument("--cache", help="OCR 缓存目录（重跑只调版面，不再识别）")
    ap.add_argument("--out")
    ap.add_argument("--vl-labels", action="store_true",
                    help="认不出标签的框，裁左上角交给视觉模型判类别（需能 ssh 到 llama-swap）")
    ap.add_argument("--vl-model", default=None,
                    help="视觉模型名（默认 gemma4-12b；qwen4-35b-a3b-nvfp4 那台没开 --vision）")
    ap.add_argument("--vl-ssh", default="", help="端点只能从别的机器访问时才填，走 ssh curl")
    ap.add_argument("--vl-profile", default="qwen4",
                    help="从 Hermes profile 取视觉模型端点（默认 qwen4）")
    ap.add_argument("--vl-base", default=None,
                    help="OpenAI 兼容 base（默认取 Hermes profile 那台 llama-swap："
                         "http://192.168.8.117:11434/v1）")
    ap.add_argument("--vl-zoom", type=int, default=2, help="标签裁图放大倍数，默认 2")
    ap.add_argument("--vl-fallback", default=None,
                    help="主模型认不出时再问这个模型（例如 qwen4-35b-a3b-nvfp4，更准但慢 20 倍）")
    ap.add_argument("--vl-list", action="store_true",
                    help="列出远端可用模型后退出")
    a = ap.parse_args()

    if a.vl_list or a.vl_labels:
        load_vl_profile(a.vl_profile or VL["profile"])
        if a.vl_base:
            VL["base"] = a.vl_base
        # 模型优先级：--vl-model > $VL_MODEL > $VL_VISION_MODEL > gemma4-12b
        # （profile 里的默认模型是 qwen4-35b-a3b-nvfp4，那台服务没开 --vision，看图会 400）
        VL["model"] = (a.vl_model or os.environ.get("VL_MODEL")
                       or os.environ.get("VL_VISION_MODEL", "gemma4-12b"))
    if a.vl_list:
        base = VL["base"]
        try:
            rq = urllib.request.Request(base.rstrip("/") + "/models",
                                        headers={"Authorization": "Bearer " + VL["key"]})
            with urllib.request.urlopen(rq, timeout=30) as resp:
                data = json.loads(resp.read())
            for m in data.get("data", []):
                st = m.get("status", "")
                st = st.get("value", "") if isinstance(st, dict) else st
                print(f'{m.get("id", "?"):34s} {st}')
        except Exception as e:
            print(f"列模型失败：{e}", file=sys.stderr)
        return
    if not a.pages:
        ap.error("需要给 pages，例如 100-144")
    pages = parse_pages(a.pages)
    if a.vl_labels:
        VL["on"] = True
        VL["ssh"] = a.vl_ssh
        VL["zoom"] = max(1, a.vl_zoom)
        print(f"[vl] 端点 {VL['base']}  模型 {VL['model']}", file=sys.stderr)
        tag = re.sub(r"[^A-Za-z0-9_.-]", "_", VL["model"])
        cdir = pathlib.Path(a.cache or tempfile.gettempdir())
        cp = cdir / f"vl_labels.{tag}.json"
        if a.vl_fallback:
            VL["fb_model"] = a.vl_fallback
            ftag = re.sub(r"[^A-Za-z0-9_.-]", "_", a.vl_fallback)
            VL["fb_path"] = str(cdir / f"vl_labels.{ftag}.json")
            fp = pathlib.Path(VL["fb_path"])
            if fp.exists():
                try:
                    VL["fb_cache"] = json.loads(fp.read_text())
                except Exception:
                    VL["fb_cache"] = {}
        VL["cache_path"] = str(cp)
        if cp.exists():
            try:
                VL["cache"] = json.loads(cp.read_text())
            except Exception:
                VL["cache"] = {}
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ocrmd-"))
    _CTX.update(pdf=a.pdf, tmp=tmp, dpi=a.dpi)
    try:
        rows_by_page = {}
        for p in pages:
            rows_by_page[p] = ocr_page(a.pdf, p, tmp, a.dpi, cache=a.cache)
        from PIL import Image
        png = render(a.pdf, pages[0], tmp, a.dpi)
        page_h = Image.open(png).height / a.dpi * MM
        for p in pages:
            rows_by_page[p] = split_furniture(rows_by_page[p], page_h)
        # 章首页（第N章 + 内容 + 本节目录）不是正文，整页丢掉
        openers = [p for p in pages if is_chapter_opener(rows_by_page[p])]
        for p in openers:
            rows_by_page[p] = []

        all_rows = [r for p in pages for r in rows_by_page[p]]
        metrics = {p: body_metrics(rows_by_page[p]) for p in pages if rows_by_page[p]}
        if not metrics:
            raise SystemExit("这些页都是空白页或章首页，没有正文可识别")
        body_x = median([m[0] for m in metrics.values()])
        body_h = median([m[1] for m in metrics.values()])
        metrics = {p: metrics.get(p, (body_x, body_h)) for p in pages}
        for p in pages:
            if not rows_by_page[p]:
                continue
            # 墨密度基准按页算：不同页的代码/正文比例差别大，用全书中位数会飘
            page_ink = median([r.get("ink", 0.0) for r in rows_by_page[p]
                               if r.get("ink") and ascii_ratio(r["text"]) < 0.45])
            classify(rows_by_page[p], *metrics[p], page_ink)
            rows_by_page[p] = merge_same_line(rows_by_page[p])
            # 节标题的编号和标题文字在同一高度但分成两行，要合起来
            rows_by_page[p] = join_section_titles(rows_by_page[p], metrics[p][0])
            # 双栏重排必须放在最后：merge_same_line 会按 y 重排，把分好栏的行搅回交错
            rows_by_page[p] = reorder_columns(rows_by_page[p], metrics[p][0])
        md = build_md(pages, rows_by_page, metrics, a.page_offset, dpi=a.dpi)
    finally:
        # 渲出的整页 PNG 一趟 130MB 左右，跑完就删（失败也删：缓存另有目录）
        shutil.rmtree(tmp, ignore_errors=True)

    if a.out:
        pathlib.Path(a.out).write_text(md)
        print(f"已写入 {a.out}（{len(md.splitlines())} 行；正文左边距 {body_x:.1f}mm，行高 {body_h:.1f}mm）")
    else:
        print(md)


if __name__ == "__main__":
    main()
