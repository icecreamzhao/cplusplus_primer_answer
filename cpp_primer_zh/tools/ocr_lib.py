#!/usr/bin/env python3
"""OCR 三个后端的公共层：tesseract（本机）、PaddleOCR（WSL GPU）、VLM（llama-swap）。

为什么要有这一层：
    - tesseract 快、零依赖，但只认英文/数字，中文基本不可用；
    - PaddleOCR（WSL 上的 paddleocr-venv，GPU）中文准、有字框和置信度、可复现，适合大批量；
    - VLM 懂版式、能按语义接续跨栏断句，但慢、不确定、可能漏行。
    三者用途不同，工具里用同一套接口切换，比对和校验逻辑只写一次。

约定：所有函数吃/吐「本地文件路径」，远端调用自己负责传文件（tar 过去、一次调用、删临时目录）。
"""
import hashlib
import json
import pathlib
import re
import subprocess
import tarfile
import tempfile
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
REMOTE_SCRIPT = ROOT / "tools" / "ocr_remote.py"
DEFAULT_SSH = "wsl-tunnel"
PADDLE_PY = "/home/littleboy/paddleocr-venv/bin/python"
DEFAULT_VLM = "http://127.0.0.1:11434/v1/chat/completions"
DEFAULT_MODEL = "qwen4-35b-a3b-unc"

CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")


def _ssh(cmd, stdin_bytes=None, timeout=600, tries=4):
    """ssh 到 WSL（走反向隧道）。对端重启/隧道抖动时重试——每一页都重连一次很贵，
    但比整轮识别中途失败重来便宜。"""
    import time
    last = ""
    for k in range(tries):
        try:
            r = subprocess.run(["ssh", "-o", "ConnectTimeout=10", DEFAULT_SSH, cmd],
                               input=stdin_bytes, capture_output=True, timeout=timeout)
            if r.returncode == 0:
                return r.stdout
            last = r.stderr.decode(errors="ignore")[:400]
        except subprocess.TimeoutExpired:
            last = f"timeout {timeout}s"
        if k + 1 < tries:
            time.sleep(5 * (k + 1))
    raise RuntimeError(f"ssh 失败：{cmd[:80]}\n{last}")


def ensure_remote(ssh=DEFAULT_SSH):
    """把 ocr_remote.py 传到远端（按内容哈希判断要不要重传）。"""
    want = hashlib.md5(REMOTE_SCRIPT.read_bytes()).hexdigest()
    got = _ssh("md5sum /root/ocr_remote.py 2>/dev/null | cut -d' ' -f1 || true").decode().strip()
    if got != want:
        _ssh("cat > /root/ocr_remote.py", REMOTE_SCRIPT.read_bytes())


# ---------------------------------------------------------------- tesseract

def tess_words(png, psm="6", lang="chi_sim+eng"):
    """本机 tesseract，返回 [{text, conf, box:[x0,y0,x1,y1]}]（原图像素坐标）。"""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="tess-"))
    base = str(tmp / "o")
    subprocess.run(["tesseract", str(png), base, "-l", lang, "--psm", psm, "tsv"],
                   capture_output=True)
    tsv = pathlib.Path(base + ".tsv")
    out = []
    if not tsv.exists():
        return out
    for line in tsv.read_text(errors="ignore").splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 12:
            continue
        txt, conf = f[11].strip(), f[10]
        if not txt:
            continue
        try:
            c = float(conf)
        except ValueError:
            continue
        if c < 0:
            continue
        x, y, w, h = (int(f[i]) for i in (6, 7, 8, 9))
        out.append({"text": txt, "conf": c / 100.0, "box": [x, y, x + w, y + h]})
    return out


# ---------------------------------------------------------------- PaddleOCR（WSL）

def paddle_batch(paths, ssh=DEFAULT_SSH, timeout=900):
    """一次调用识别多张图（模型只加载一次）。返回 {path: [{text, conf, box}]}。"""
    ensure_remote(ssh)
    paths = [pathlib.Path(p) for p in paths]
    if not paths:
        return {}
    work = f"/tmp/figocr-{uuid.uuid4().hex[:8]}"
    _ssh(f"mkdir -p {work}")
    # 用 tar 一次传完，避免每张图一次 ssh
    buf = tempfile.NamedTemporaryFile(suffix=".tar", delete=False)
    with tarfile.open(buf.name, "w") as tf:
        for i, p in enumerate(paths):
            tf.add(str(p), arcname=f"{i:03d}.png")
    _ssh(f"tar -xf - -C {work}", pathlib.Path(buf.name).read_bytes())
    pathlib.Path(buf.name).unlink()
    listing = " ".join(f"{work}/{i:03d}.png" for i in range(len(paths)))
    out = _ssh(f"{PADDLE_PY} /root/ocr_remote.py {listing}", timeout=timeout)
    _ssh(f"rm -rf {work}")
    try:
        data = json.loads(out.decode(errors="ignore").strip().splitlines()[-1])
    except Exception:
        raise RuntimeError("PaddleOCR 输出不是 JSON：" + out.decode(errors="ignore")[:300])
    res = {}
    for i, item in enumerate(data):
        key = str(paths[i])
        res[key] = [{"text": ln["text"], "conf": ln.get("conf", 0.0),
                     "box": _flat_box(ln.get("box"))} for ln in item.get("lines", [])]
        if item.get("error"):
            res[key + "#error"] = item["error"]
    return res


def _flat_box(box):
    """4 点坐标 → [x0,y0,x1,y1]。"""
    if not box:
        return [0, 0, 0, 0]
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    return [min(xs), min(ys), max(xs), max(ys)]


# ---------------------------------------------------------------- VLM

def vlm_text(png, prompt, model=DEFAULT_MODEL, url=DEFAULT_VLM, ssh=DEFAULT_SSH,
             timeout=300, max_tokens=1800):
    import base64
    b64 = base64.b64encode(pathlib.Path(png).read_bytes()).decode()
    req = {"model": model, "temperature": 0.0, "max_tokens": max_tokens,
           "messages": [{"role": "user", "content": [
               {"type": "text", "text": prompt},
               {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}]}]}
    body = json.dumps(req).encode()
    if ssh:
        out = _ssh(f"curl -s --max-time {timeout} -X POST {url} "
                   '-H "Content-Type: application/json" -d @-', body, timeout=timeout + 30)
    else:
        out = subprocess.run(["curl", "-s", "--max-time", str(timeout), "-X", "POST", url,
                              "-H", "Content-Type: application/json", "-d", "@-"],
                             input=body, capture_output=True, timeout=timeout + 30).stdout
    try:
        return json.loads(out.decode())["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError("VLM 调用失败：" + out.decode(errors="ignore")[:400])


# ---------------------------------------------------------------- 文本整理

def reflow(lines):
    """把逐行 OCR 结果拼成一段：中文之间不加空格，中英文之间加一个空格。"""
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if not out:
            out = ln
            continue
        a, b = out[-1], ln[0]
        if CJK.match(a) and CJK.match(b):
            out += ln
        elif a.isascii() and a.isalnum() and b.isascii() and b.isalnum():
            out += " " + ln
        else:
            out += " " + ln
    return out


def norm(text):
    """比对用：去掉空白和标点差异。"""
    t = text.lower().replace("l", "i").replace("1", "i").replace("0", "o")
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", t)


def similarity(a, b):
    import difflib
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()
