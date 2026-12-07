# 说明

本项目使用 `latex` 编写 《C++ primer》第五版的译文。

# 架构

| 路径 | 作用 |
|---|---|
| `book.tex` | 整本文档的配置与入口（A4） |
| `book-a6.tex` | A6 入口，只定义 `\TARGETPAPER{a6}` 后复用 `book.tex` |
| `book/index.tex` | 整本文档的骨架（前言 / 各部分 / 各章的引入顺序） |
| `book/css.tex` | **样式入口**（薄壳）：装 core 与 theme |
| `book/cpp_primer_zh.tex` | **本书版式**（文件名=书名）：纸张字号、字体、列表、代码块、提示框配色、标题字号 |
| `styles/core.tex` | **共享内核**：宏包、自定义宏、环境、目录、表格（换书不动） |
| `md/` | 书稿源文件（markdown，手写与 OCR 产出都放这里） |
| `tools/md2tex.lua` | pandoc Lua filter：md → 项目自定义 LaTeX 片段 |
| `tools/build_md.sh` | md → `book/content/**.gen.tex` 的唯一入口（flag 固定） |
| `tools/check_tex.py` | 编译后门禁：error / Overfull / 缺字 / 结构一致性 |
| `book/content/` | 章节内容；`*.gen.tex` 是生成物（gitignore，不要手改） |

## core / theme 的分界

- **core**（`styles/core.tex`）是工程：pandoc 方言对应的宏、`myNotice`/`myExercise`/`mySidebar` 等环境、
  etoc 章内目录、tocloft 目录样式、longtable 支持。换一本书记也不改。
- **theme**（`book/cpp_primer_zh.tex`）是版式：这本是 11pt A4 双尺寸、等宽英文正文（OpenMono）+ 思源宋体、
  裸命令行代码块、橙/蓝/绿/黄提示框、`mySidebar` 灰底标注块。换书时复制一份改值即可。

接一本新书的最小步骤：`cp book/cpp_primer_zh.tex <新书>/book/<新书名>.tex` → 改纸张/字体/配色 →
`styles/core.tex` 原样复用 → `md/` 放书稿 → `build.sh` 里加 `MD_JOBS` 与 `index.tex` 骨架。

## 依赖

- **Python + Pygments**：minted 用 Pygments 做代码高亮，需自行安装：

  ```bash
  pip install Pygments
  ```

- **`-shell-escape`**：minted 编译时要调用 Pygments，`xelatex` 必须带这个参数（`build.sh` 已带）。
- **XeLaTeX + 中文 CJK 字体**：字体由 fontspec / xeCJK / ctex 驱动。ctex 默认用 TeX Live 自带的
  Fandol，免装字体但字形与字重覆盖有限；本书改用 Noto Serif CJK SC（思源宋体），需系统已装该字体
  （`fc-list :lang=zh` 可查），楷体等正文差异由 `book/cpp_primer_zh.tex` 的 `\ThemeCJKFont` 控制。
- **英文/代码字体 OpenMono**：随书附带在 `book/fonts/openmono/`（4 个样式 TTF + OFL 许可），
  用 `Path=` 直接引用，**不需要系统安装**，也不受 fontconfig 影响。升级换版本时替换这四个文件即可。
- **可选**：`tex-fmt` 格式化手写 `.tex`，`texlab` 提供编辑器诊断。

## 构建

```bash
./build.sh a4     # 生成 book.pdf（自动重建 md → gen.tex，编译到目录收敛，最后跑门禁）
./build.sh a6     # 生成 book-a6.pdf
./build.sh all    # 两个尺寸：默认并行（-j2）
./build.sh all --serial   # 串行（调试时想看清单个版本的完整输出）
./build.sh a4 --no-gate   # 探路时跳过门禁
```

`all` 并行是安全的：两个版本各自的 `.aux/.toc/.log`、各自的 minted 缓存（`_minted-book` /
`_minted-book-a6`），只共享只读的 `book/content/**.gen.tex`。`gen_md` 在并行之前先跑完，
否则两个 target 会抢写同一批 `.gen.tex`。RK3588（8 核）实测：串行 112s → 并行 60s，两个 PDF
逐页像素一致。

`css.tex` 内部还会 `\input{book/cpp_primer_zh.tex}` 与 `\input{styles/core.tex}`，驱动的 `\input{book/css.tex}`
写法保持不变。

## 像素回归

**规矩**：任何改动（改样式、改宏、重构 core/theme 拆分、格式化源码）都必须做到 A4 与 A6
两个尺寸逐页 0 像素差；页数一致不算通过。

```bash
tools/pixdiff.py old.pdf new.pdf          # 默认 100 dpi
tools/pixdiff.py old.pdf new.pdf -r 150   # 指定分辨率
tools/pixdiff.py old.pdf new.pdf --keep   # 保留渲染出的 PNG
```

退出码：`0` = 逐页 0 像素差；`1` = 页数不同；`2` = 有页面存在像素差；`3` = 环境/参数问题。

采用 100 dpi 灰度 + 阈值 8，是为了吃掉 PDF 渲染器的舍入抖动，同时任何真实排版变化
（哪怕只有 1pt 位移、一个空格、一个字重变化）都会产生成百上千个超阈值像素。

依赖：`poppler-utils`（提供 `pdftoppm`）与 `Pillow`。

典型工作流：改前 `cp book.pdf /tmp/before.pdf` → 改动 → `./build.sh all` →
两个尺寸各比一次。

## 格式化

手写的 LaTeX 源码统一交给 `tex-fmt`（Rust 写的单二进制，装在 `~/.local/bin`）。配置在仓库根的
`tex-fmt.toml`：`wraplen = 100`、2 空格缩进、`format-tables = false`（longtable 是手工对齐的，不交给它）。
只格式化手写文件，`book/content/**.gen.tex` 是构建产物，不要碰。

```bash
tex-fmt -w styles/core.tex book/*.tex book.tex book-a6.tex   # 就地格式化
tex-fmt -c styles/core.tex book/*.tex book.tex book-a6.tex   # 只检查，未格式化则退出码 1
./build.sh all --fmt-check   # 构建前先跑一遍 -c，失败立即中止
```

`styles/core.tex` 里有一段 `% tex-fmt: off` … `% tex-fmt: on`，包住了 expl3 区。原因是那一块的空格会被
TeX 丢弃，格式化没有收益；而且区内有写在宏参数里的 `\begin{...}`，会让 tex-fmt 的缩进追踪失步。
**这两行标记必须单独成行**，后面跟说明文字会让标记失效。

硬规矩：格式化产生的任何改动都必须过「逐页 0 像素差」这一关，输出变了就说明格式改动改变了排版。
