#!/bin/bash
# 项目 PDF 浏览服务 (方案2): 在项目根起 HTTP 服务, Mac 浏览器直接看 PDF
# 用法: ./serve_pdf.sh [port]   (默认 8000)
cd "$(dirname "$0")"
PORT="${1:-8000}"
echo "=============================================="
echo "  PDF 浏览服务已启动:"
echo "  A4: http://192.168.8.231:${PORT}/book.pdf"
echo "  A6: http://192.168.8.231:${PORT}/book-a6.pdf"
echo "  编译后刷新浏览器即可看到最新版"
echo "  按 Ctrl+C 停止"
echo "=============================================="
exec python3 -m http.server "$PORT"
