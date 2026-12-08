#!/usr/bin/env python3
"""在 WSL(dahaz) 上用 PaddleOCR 批量识别图片，结果以 JSON 打到 stdout。

用法：/home/littleboy/paddleocr-venv/bin/python ocr_remote.py img1.png [img2.png ...]
输出：[{"path": ..., "lines": [{"text": ..., "conf": 0.98, "box": [[x,y],...]}]}, ...]

调用方（本机 tools/fig_from_pdf.py / tools/ocr_columns.py）负责把图传到 /tmp 再调这个脚本。
"""
import json
import sys
import warnings

warnings.filterwarnings("ignore")


def build():
    from paddleocr import PaddleOCR

    # PaddleOCR 3.x：参数名 use_doc_orientation_classify 等；语言用 lang。
    # 关掉方向/矫正分类器，术语表这类正置文本用不上，能省一半时间。
    kw = dict(lang="ch", use_doc_orientation_classify=False, use_doc_unwarping=False,
              use_textline_orientation=False)
    try:
        return PaddleOCR(**kw)
    except TypeError:
        return PaddleOCR(use_angle_cls=False, lang="ch")


def to_lines(res):
    """把 3.x / 2.x 两种返回结构都压成 [{text, conf, box}]。"""
    out = []
    for item in res or []:
        # 3.x: item 是 dict 或带 .json 的对象，含 rec_texts / rec_scores / rec_polys
        d = None
        if isinstance(item, dict):
            d = item
        elif hasattr(item, "json"):
            try:
                d = item.json if isinstance(item.json, dict) else json.loads(item.json)
            except Exception:
                d = None
        if d and "res" in d and isinstance(d["res"], dict):
            d = d["res"]
        if d and "rec_texts" in d:
            txts, scs = d.get("rec_texts") or [], d.get("rec_scores") or []
            polys = d.get("rec_polys") or d.get("dt_polys") or []
            for i, t in enumerate(txts):
                box = polys[i] if i < len(polys) else []
                out.append({"text": t, "conf": float(scs[i]) if i < len(scs) else 0.0,
                            "box": [[float(p[0]), float(p[1])] for p in box]})
            continue
        # 2.x: item = [[ [4点], (文本, 置信度) ], ...]
        if isinstance(item, list):
            for line in item:
                try:
                    box, (txt, conf) = line[0], line[1]
                except Exception:
                    continue
                out.append({"text": txt, "conf": float(conf),
                            "box": [[float(p[0]), float(p[1])] for p in box]})
    return out


def main():
    paths = sys.argv[1:]
    if not paths:
        print("用法: ocr_remote.py img1.png [...]", file=sys.stderr)
        sys.exit(2)
    ocr = build()
    out = []
    for p in paths:
        try:
            if hasattr(ocr, "predict"):
                res = ocr.predict(p)
            else:
                res = ocr.ocr(p)
            out.append({"path": p, "lines": to_lines(res)})
        except Exception as e:                       # 单张失败不影响其他
            out.append({"path": p, "error": f"{type(e).__name__}: {e}", "lines": []})
    json.dump(out, sys.stdout, ensure_ascii=False)
    print()


if __name__ == "__main__":
    main()
