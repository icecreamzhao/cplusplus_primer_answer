#!/usr/bin/env python3
"""OCR page 10 of Cpp_primer_5th_ch.pdf with paddleocr on the WSL GPU box.

PDF lives here (Rockchip); the 5090D + paddleocr live in WSL on 192.168.8.117.
Render locally -> base64 the PNG into WSL -> OCR there -> print text back.

Usage: ocr_page.py [page] [pdf]     (page 0-based, default 10)
"""
import base64, pathlib, subprocess, sys, time

WIN = "littleboy@192.168.8.117"
SSH = ["sshpass", "-p", "970711dhz", "ssh", "-o", "StrictHostKeyChecking=no",
       "-o", "ConnectTimeout=20", WIN]
PY = "/home/littleboy/paddleocr-venv/bin/python"
PDF = "/home/ubuntu/projects/cplusplus_primer_answer/pdf/Cpp_primer_5th_ch.pdf"

SH = "sh"
OCR_SNIPPET = """\
import sys
from paddleocr import PaddleOCR
o = PaddleOCR(lang='ch', device='gpu:0')
print('\\n'.join(o.predict(sys.argv[1])[0]['rec_texts']))
"""


def sh(cmd, timeout=900, stdin=None):
    return subprocess.run([SH, "-c", cmd], capture_output=True, text=True,
                          input=stdin, timeout=timeout)


def win(cmd, timeout=900, stdin=None):
    """Run a command over ssh; WSL sshd on .117 occasionally drops the handshake."""
    for i in range(6):
        r = sh("sshpass -p 970711dhz ssh -o StrictHostKeyChecking=no "
               f"-o ConnectTimeout=20 {WIN} " + shlex_quote(cmd), timeout=timeout, stdin=stdin)
        if r.returncode == 0 or i == 5:
            return r
        print(f"  ssh retry {i+1}/6: {r.stderr.strip()[:80]}", file=sys.stderr)
        time.sleep(8)
    return r


def shlex_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def main():
    page = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    pdf = sys.argv[2] if len(sys.argv) > 2 else PDF

    # write next to this script, not /tmp
    here = pathlib.Path(__file__).resolve().parent
    png = here / f"page_{page:04d}.png"
    import pymupdf
    pymupdf.open(pdf)[page].get_pixmap(dpi=200).save(png)
    print(f"rendered {png} (page {page}, 0-based)", file=sys.stderr)

    # ARG_MAX bites on a 1.4MB b64 string — pipe it in on stdin instead.
    b64 = base64.b64encode(png.read_bytes()).decode()
    r = win("base64 -d > /tmp/p.png && wc -c /tmp/p.png", stdin=b64)
    if r.returncode:
        print("push failed:", r.stderr[-600:], file=sys.stderr); return 1
    print(r.stdout.strip(), file=sys.stderr)

    script = f"cat > /tmp/run_ocr.py <<'PYEOF'\n{OCR_SNIPPET}\nPYEOF\n"
    r = win(script + f"{PY} /tmp/run_ocr.py /tmp/p.png")
    out = here / f"page_{page:04d}.txt"
    out.write_text(r.stdout, encoding="utf-8")
    print(out)
    err = [l for l in r.stderr.splitlines() if "Warning" not in l]
    if r.returncode or err:
        print("\n".join(err[-10:]), file=sys.stderr)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
