" ============ cpp_primer_zh 项目级配置 ============
" 本文件由 ~/.vimrc 的 LoadProjectVimrc() 自动 source
" (打开本项目任意 tex 文件时触发)

" 编译走项目 build.sh (三遍 xelatex -shell-escape, A4/A6 双版本)
" :VimtexCompile 默认编 A4 (book.tex), 错误自动进 quickfix
let g:vimtex_compiler_method = 'generic'
let g:vimtex_compiler_generic = {
    \ 'command': './build.sh a4',
    \ 'hooks': [],
    \}

" 编译 A6 / 全部 (在 vim 里直接调, 需要从项目根运行 vim)
nnoremap <F4> :!./build.sh a6<CR><CR>
nnoremap <F5> :!./build.sh all<CR><CR>

" 编译完提示用浏览器看 (方案2: HTTP 服务)
nnoremap <F10> :!echo "浏览器打开: http://192.168.8.231:8000/book.pdf (先跑 serve_pdf.sh)"<CR>
