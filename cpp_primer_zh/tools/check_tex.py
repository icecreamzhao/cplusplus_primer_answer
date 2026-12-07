#!/usr/bin/env python3
"""
check_tex.py —— LaTeX 构建门禁

把「只 warn 不报错」的问题升级成失败：xref 断链、字体缺字、溢出页边、标签重复、
环境不配对、自定义宏拼错。静态扫描 + 日志解析两条独立来源，任一条命中即非零退出。

两条来源刻意保持独立，因为它们能看到的东西正好互补：
- 静态扫描只读 .tex 源码，能发现标签（label）/交叉引用（xref）/环境/宏拼写这类
  结构问题，但看不到宏展开后的结果、字体替换和实际排版。
- 日志解析读 .log，能发现缺字、Overfull、未定义引用等真实编译问题，但依赖日志
  新鲜度，而且 LaTeX 日志在 subfile/minted 切换处不一定能准确写出文件和行号。
任一条来源报告 error 都会让退出码变为 1，所以 CI 不需要再解析输出文本。

用法:
    python3 tools/check_tex.py book.tex
    python3 tools/check_tex.py book.tex --log book.log --max-overfull 5
    python3 tools/check_tex.py book.tex --json

退出码: 0 = 无 error；1 = 有 error（可直接用于 CI / pre-commit）
仅依赖 Python 3.8+ 标准库。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------- 配置

# 这些目录里放的是生成物或第三方内容：其中的 .tex 往往是 minted 缓存、依赖包源码
# 或构建中间产物，扫描它们既慢又会引入和本书无关的标签/引用，因此按前缀整棵剪掉。
SKIP_DIR_PREFIXES = ("_minted", ".git", ".venv", "node_modules", "build", "out")

# 常见宏包自带的代码环境名。代码块内部是 C++/shell 等原文，里面的 \ref、\label、
# \begin 都不应按 LaTeX 语义分析，所以扫描时需要把整块内容「挖掉」。
# 项目自己用 \newtcblisting / \newminted 定义的环境由 detect_code_envs 再补进来。
CODE_ENV_BUILTINS = {
    "minted", "lstlisting", "verbatim", "Verbatim", "verbatim*", "alltt", "lstinline",
}

# 行内代码命令：参数内容同样是逐字代码，必须整段抹掉，否则里面的 \ref、\label、
# 裸 _ 或 % 会被当成真正的 LaTeX 分析。\mintinline、\lstinline 是宏包原生的；
# 本项目 styles/core.tex 没有用 \newmintinline，而是用 \NewDocumentCommand 把
# \mintinline{cpp}{#1} 包成 \inlcpp，这种派生关系无法从定义文本稳定反推，
# 所以直接写死 \inlcpp。以后新增同类命令时在这里补一项即可。
INLINE_CODE_CMDS = {"mintinline", "lstinline", "inlcpp"}

# 会创建交叉引用（xref）的命令集合。这些命令的参数按逗号分隔，可一次引用多个标签。
REF_CMDS = {"ref", "pageref", "eqref", "autoref", "nameref", "vref", "Vref", "cref", "Cref"}

# 第一个参数是「被定义的名字」的宏。\newcommand 等既可能定义命令（\foo），也可能
# 定义环境名；这里只用于收集拼写检查的已知宏，不区分具体定义形式。
DEF_CMDS_ARG = {
    "newcommand", "renewcommand", "providecommand", "DeclareRobustCommand",
    "NewDocumentCommand", "RenewDocumentCommand", "DeclareDocumentCommand",
    "newenvironment", "renewenvironment", "newtcblisting", "renewtcblisting",
    "newtcolorbox", "renewtcolorbox", "newtcbtheorem", "newminted", "newmintinline",
    "newlength", "newcounter", "newfloat", "newtheorem",
}

# TeX 原语定义形式：\def\foo、\gdef\foo 等，名字后直接跟参数文本，没有花括号。
DEF_CMDS_BARE = {"def", "gdef", "edef", "xdef"}

# 计入条件嵌套深度的判据只有一条：一个 \if… 命令名必然只配对一个 \fi，因此可以
# 一次线性扫描数清嵌套深度。下面这组是 TeX 原语条件，全部满足该判据。
# \ifthenelse、\IfFileExists 等宏不在此列：它们可能展开成任意数量的 \if/\fi，
# 甚至不含 \fi，计入深度会让后面的 \begin/\end 被误判在分支内。
IF_CMDS = {
    "if", "ifx", "ifnum", "ifdim", "ifodd", "ifcase", "ifcat", "ifdefined", "ifcsname",
    "ifvmode", "ifhmode", "ifmmode", "ifinner", "ifvoid", "ifhbox", "ifvbox", "ifeof",
    "iftrue", "iffalse",
}

# 常见宏包用 \newif 派生的条件不是 TeX 原语，但同样是一个 \if… 配一个 \fi，
# 所以也满足上面的判据。单独分组是为了不把它们和原语混为一谈；项目里自己
# \newif 出来的条件由 scan_file 的 custom_ifs 另行收集。
NEWIF_IF_CMDS = {"ifpdf", "ifxetex"}


# ---------------------------------------------------------------- 扫描

# 遍历扫描根目录，产出所有需要检查的 .tex 路径（路径形式跟随传入的 root）。
# 会跳过生成目录和第三方目录，避免把缓存里的无关源码当成书籍内容。
def iter_tex_files(root: Path):
    # 递归收集扫描根目录下所有 .tex。返回的是生成器，调用方可以边遍历边处理。
    for dirpath, dirnames, filenames in os.walk(root):
        # 原地修改 dirnames，os.walk 才会真正剪掉这些子树；只是过滤后续访问不够。
        dirnames[:] = [d for d in dirnames
                       if not any(d.startswith(p) for p in SKIP_DIR_PREFIXES)]
        # 对每个目录内的文件名排序，让同一目录下的扫描顺序和告警顺序稳定；
        # 目录之间的遍历顺序仍由 os.walk 决定。
        for fn in sorted(filenames):
            if fn.endswith(".tex"):
                yield Path(dirpath) / fn


# 输入一段 LaTeX 源码，输出去掉注释、\verb 和行内代码内容后的等长文本。
# 关键假设：字符位置和换行必须保持不变，后续行号与列位置才能直接对应原文件。
def strip_tex(text: str):
    """返回 (可分析文本, 换行保留)。注释、\\verb 和行内代码内容替换为空格，保持行号不变。"""
    # 这里刻意逐字符复制而不是用正则整体替换：要保证输出与输入等长，且换行符原样保留，
    # 这样后面用 text.count("\n", 0, i) 推出来的行号就能和源文件一一对应。
    # 注释和 \verb、行内代码内容都被替换成空格而不是删除，也是同一个原因。
    out = list(text)

    # 把 [start, stop) 抹成空格，但保留换行；stop 允许越过末尾，由 min 截断。
    def blank(start, stop):
        for k in range(start, min(stop, len(text))):
            if out[k] != "\n":
                out[k] = " "

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "%":
            # TeX 注释从 % 一直到行尾；包括 % 本身在内全部抹成空格，只留下换行。
            # 转义的 \% 不会走到这里：上面的反斜杠分支会一次跳过两个字符。
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if c == "\\":
            # \verb|...| / \verb*|...|
            # 用捕获组取分隔符，支持任意单字符分隔；* 形式允许出现在 \verb 后。
            m = re.match(r"\\(?:verb|Verb)\*?(.)", text[i:])
            if m:
                delim = m.group(1)
                start = i + m.end()
                end = text.find(delim, start)
                nl = text.find("\n", start)
                # \verb 不允许跨行。找不到结束分隔符，或者结束分隔符出现在下一行之后，
                # 都视为到行尾为止，避免一个未闭合的 \verb 吞掉后面整个文件。
                if end < 0 or (0 <= nl < end):
                    end = n if nl < 0 else nl
                # 抹掉 \verb 命令到内容结束；换行保持不动，确保行号不漂移。
                blank(i, end + 1 if end < n else n)
                i = end + 1
                continue
            # \lstinline[opt]!code! / \mintinline[opt]{lang}|code|，以及项目自定义的
            # \inlcpp{code}。共同点是命令之后是可选参数、可选的 {语言}、一个分隔符，
            # 然后到同名分隔符（或配对花括号）为止都是代码。
            im = re.match(r"\\(mintinline|lstinline)\*?(?![A-Za-z@])", text[i:])
            if im:
                kind = im.group(1)
                pos = i + im.end()
            else:
                cm = re.match(r"\\([A-Za-z@]+)", text[i:])
                kind = cm.group(1) if cm and cm.group(1) in INLINE_CODE_CMDS else None
                pos = i + cm.end() if kind else i
            if kind:
                # 可选的 [...] 参数。
                om = re.match(r"\s*\[[^\]]*\]", text[pos:])
                if om:
                    pos += om.end()
                if kind == "mintinline":
                    # \mintinline 紧跟着语言参数 {cpp}；缺了它就无法定位分隔符，
                    # 此时原样放过，免得误吞后面的正文。
                    lm = re.match(r"\s*\{[^{}]*\}", text[pos:])
                    if not lm:
                        i = pos
                        continue
                    pos += lm.end()
                # 分隔符前的空白允许存在（如 \mintinline { cpp } { #1 }）。
                while pos < n and text[pos] in " \t":
                    pos += 1
                if pos >= n or text[pos] == "\n":
                    i = pos
                    continue
                # 自定义行内命令只有 {代码} 一种写法；像定义行里的
                # "\NewDocumentCommand { \inlcpp } { m }" 这样命令名后面先跟 "}"，
                # 说明这里是定义而不是调用，不能当代码吞掉。
                if kind not in ("mintinline", "lstinline") and text[pos] != "{":
                    i += 2
                    continue
                delim = text[pos]
                if delim == "{":
                    # 花括号形式按嵌套深度找收尾，代码里出现 {...} 也不会提前结束。
                    depth = 0
                    j = pos
                    while j < n:
                        if text[j] == "{":
                            depth += 1
                        elif text[j] == "}":
                            depth -= 1
                            if depth == 0:
                                j += 1
                                break
                        elif text[j] == "\n":
                            break
                        j += 1
                    stop = j
                else:
                    # 其它单字符分隔符（如 |、!）找下一个同名字符；行内代码不跨行，
                    # 找不到或先遇到换行就到行尾为止。
                    end = text.find(delim, pos + 1)
                    nl = text.find("\n", pos + 1)
                    if end < 0 or (0 <= nl < end):
                        stop = n if nl < 0 else nl
                    else:
                        stop = end + 1
                blank(i, stop)
                i = stop
                continue
            # 普通命令或转义字符：跳过反斜杠和下一个字符即可，内容不需要在这里解析。
            i += 2
            continue
        i += 1
    return "".join(out)


# 匹配一个 LaTeX 命令：字母/@ 组成的控制词（后面可带 *），或者单个非字母字符
# （如 \\、\{、\%）。后续扫描只在这些位置尝试识别标签、引用、环境和宏定义。
CMD_RE = re.compile(r"\\([A-Za-z@]+\*?|.)")


# 对单个 .tex 做一遍扫描，收集标签、引用、命令、宏定义和环境事件。
# code_envs 决定哪些环境整块跳过；返回字典供主流程做跨文件校验。
# 易错点：这里只做词法级识别，嵌套花括号和宏展开等复杂情况不在此解析。
def scan_file(path: Path, code_envs: set):
    # 单文件静态扫描主入口。输入是 .tex 路径和需要整块跳过的代码环境集合，
    # 输出四类线索：labels、refs、cmds 和 defs，外加环境配对错误 env_errors。
    # 这里只做词法级粗扫，不追求完整 TeX 解析；复杂参数（嵌套花括号、宏展开）交由
    # 编译器处理，本脚本只负责把明显会出问题的结构尽早拦下。
    raw = path.read_text(encoding="utf-8", errors="replace")
    # 先去掉注释和 \verb 内容，后面的所有分析都基于这份等长、保留换行的文本。
    text = strip_tex(raw)

    labels, refs, cmds, defs = [], [], [], {}
    env_events = []          # (kind, env, line, cond_depth)
    # 项目里 \newif 自定义的条件命令也要计入嵌套深度，否则它夹着的 \begin/\end
    # 会被当成无条件区，从而触发不配对误报。
    custom_ifs = set()
    cond_depth = 0

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        # 只有反斜杠位置才可能开始一个命令；其余字符快速掠过，避免逐字符做正则。
        if c != "\\":
            i += 1
            continue
        m = CMD_RE.match(text, i)
        if not m:
            i += 1
            continue
        name = m.group(1)
        # 行号由当前位置之前的换行数推出。strip_tex 保留了换行，所以这里得到的就是
        # 源文件行号，而不是剥离注释后的行号。
        line = text.count("\n", 0, i) + 1
        after = m.end()

        # 条件命令只改嵌套深度，不参与标签/引用/环境收集。\else、\or 不改变深度，
        # 因为每个 \if… 无论走哪个分支最终都只被一个 \fi 关闭。
        if name in IF_CMDS or name in NEWIF_IF_CMDS or name in custom_ifs:
            cond_depth += 1
            i = after
            continue
        if name == "fi":
            # 防御性截断到 0：源码里多出来的 \fi 不应该把深度算成负数，
            # 否则之后所有 \begin/\end 都会被误判成位于条件分支内。
            cond_depth = max(0, cond_depth - 1)
            i = after
            continue

        if name in ("begin", "end"):
            # \begin/\end 与花括号之间允许空白，环境名取第一对花括号里的内容。
            # 这里不解析嵌套花括号参数，够用于环境名识别。
            am = re.match(r"\s*\{([^}]*)\}", text[after:])
            env = (am.group(1) or "").strip() if am else ""
            end_pos = after + (am.end() if am else 0)
            env_events.append((name, env, line, cond_depth))
            if name == "begin" and env in code_envs:
                # 整块代码跳过：不当作 LaTeX 分析
                # 代码块必须整段挖掉，因为 minted/lstlisting 内容是逐字排版的源码，
                # 里面完全可能合法地出现 \ref、\label、\begin 等字样；若只跳过开始标签，
                # 这些字样会被当成真实命令，造成断链或环境不配对误报。
                close = re.search(r"\\end\s*\{" + re.escape(env) + r"\}", text[end_pos:])
                if close:
                    # 补一条配对的 end 事件再跳过整块，环境配对检查仍然能看到这对
                    # begin/end；行号按块内换行数平移，便于报告代码环境结束位置。
                    env_events.append(("end", env, line + text.count("\n", end_pos, end_pos + close.end()), cond_depth))
                    i = end_pos + close.end()
                    continue
            i = end_pos
            continue

        # 所有非 begin/end 的命令都先记下来，供后面的自定义宏拼写检查使用。
        cmds.append((name, line))

        if name == "newif":
            # \newif\iffoo 会定义 \iffoo 和 \footrue/\foofalse。这里只登记条件命令本身，
            # 让后面的 \iffoo 能像原语一样增加条件深度；同时消耗掉定义参数。
            am = re.match(r"\s*\\(if[A-Za-z@]+)", text[after:])
            if am:
                custom_ifs.add(am.group(1))
                defs[am.group(1)] = line
                i = after + am.end()
                continue

        if name == "label":
            # 只取简单形式的 \label{...}；标签名通常不含花括号，粗扫足够。
            am = re.match(r"\s*\{([^}]*)\}", text[after:])
            if am:
                label = am.group(1).strip()
                # 含 # 的是宏参数（如 \label{#1}），运行期才展开，不是字面标签。
                if "#" not in label:
                    labels.append((label, line))
                i = after + am.end()
                continue

        if name in REF_CMDS:
            # \cref{a,b} 这类命令一次可引用多个标签，按逗号拆开分别记录，
            # 后面每个目标都要能在全局标签表里找到。
            am = re.match(r"\s*\{([^}]*)\}", text[after:])
            if am:
                for tgt in am.group(1).split(","):
                    tgt = tgt.strip()
                    if tgt:
                        refs.append((name, tgt, line))
                i = after + am.end()
                continue

        if name in DEF_CMDS_ARG:
            # 命令定义：\newcommand{\foo}、\NewDocumentCommand{\foo} 等，允许先有
            # 一个可选参数（如参数个数/默认值），再取花括号里的定义名。
            am = re.match(r"\s*(?:\[[^\]]*\]\s*)?\{\s*\\([A-Za-z@]+)\s*\}", text[after:])
            if am:
                defs[am.group(1)] = line
                i = after + am.end()
                continue
            # 环境/其他定义：\newenvironment{name}、\newtcblisting{name} 等，名字不带
            # 反斜杠。第二个分支排除花括号里出现反斜杠的情况，避免把命令定义误当环境名。
            am = re.match(r"\s*(?:\[[^\]]*\]\s*)?\{([^}\\]*)\}", text[after:])
            if am:
                defs[am.group(1).strip()] = line
                i = after + am.end()
                continue

        if name in DEF_CMDS_BARE:
            # \def\foo、\gdef\foo 的宏名紧跟在定义命令后面，没有花括号。
            am = re.match(r"\s*\\([A-Za-z@]+)", text[after:])
            if am:
                defs[am.group(1)] = line
                i = after + am.end()
                continue

        i = after

    # 无条件区的 begin/end 严格配对；条件分支内的只校验同名数量
    # 为什么分两套规则：条件分支是互斥的，\ifx…\begin{A}\else\begin{B}\fi 这类写法
    # （\minitoc 中常见）只会在运行时走其中一支，按栈严格配对必然误报。因此这里对
    # 条件区只比较同名环境 begin/end 的数量，真正是否合法交给编译器判断。
    env_errors = []
    stack = []
    for kind, env, line, depth in env_events:
        # depth > 0 表示该事件位于任一条件分支内，留给下面按数量校验。
        if depth > 0:
            continue
        if kind == "begin":
            stack.append((env, line))
        else:
            # 非条件区必须后进先出：end 只能关闭栈顶同名环境，否则就是错配。
            if stack and stack[-1][0] == env:
                stack.pop()
            elif any(item[0] == env for item in stack):
                # 错配的 end 在栈更深处能对上 X，说明中间的环境忘了写 end。
                # 一路弹到 X，并为跳过的每个环境各报一次未闭合；弹掉后 X 不再
                # 出现在栈里，所以不会在文件末尾又被当成未闭合重复报告。
                skipped = []
                while stack and stack[-1][0] != env:
                    skipped.append(stack.pop())
                if stack:
                    stack.pop()
                for skipped_env, skipped_line in skipped:
                    env_errors.append((skipped_line,
                                       "\\begin{%s} 没有闭合（为对齐 \\end{%s} 而跳过）"
                                       % (skipped_env, env)))
            else:
                # 栈里根本没有 X：如果栈非空，说明栈顶的 begin 没闭合，这个 end
                # 撞在了它上面；弹掉栈顶让后续 end 重新对齐，避免一个错误演变成
                # 之后每个 end 都报一次，也不再额外报栈顶未闭合。只有栈空时，
                # 这个 end 才是真正的“多出一个”。
                if stack:
                    top_env, top_line = stack.pop()
                    env_errors.append((line, "\\end{%s} 时栈顶是 \\begin{%s}：\\begin{%s}（第 %d 行）没有闭合"
                                       % (env, top_env, top_env, top_line)))
                else:
                    env_errors.append((line, "多出一个 \\end{%s}" % env))
    # 扫描结束仍在栈里的 begin 都没有对应 end；逐个报告，方便一次修完。
    for env, line in stack:
        env_errors.append((line, "\\begin{%s} 没有闭合" % env))

    # 条件区只按环境名统计数量。两个分支各自成对时总数也相等；若真有一边漏写，
    # 数量就会不等，仍能被发现，同时不会把合法的 if/else 双分支判成错配。
    cond_begins, cond_ends = {}, {}
    for kind, env, line, depth in env_events:
        if depth <= 0:
            continue
        book = cond_begins if kind == "begin" else cond_ends
        book.setdefault(env, []).append(line)
    for env in set(cond_begins) | set(cond_ends):
        nb, ne = len(cond_begins.get(env, [])), len(cond_ends.get(env, []))
        if nb != ne:
            # 报告最早出现的位置，和真实错误通常最接近；列表为空时用 0 兜底。
            first = min(cond_begins.get(env, []) + cond_ends.get(env, []) or [0])
            env_errors.append((first, "条件分支内 \\begin{%s}×%d / \\end{%s}×%d 数量不一致"
                               % (env, nb, env, ne)))

    return {"labels": labels, "refs": refs, "cmds": cmds,
            "defs": defs, "env_errors": env_errors}


# 输入已扫描文件和第一遍扫描结果，输出内置环境加项目自定义代码环境的名字集合。
# 需要这个函数是因为自定义环境必须先收集，第二遍扫描才能整块跳过其中的代码。
def detect_code_envs(files, scan_results):
    """从 css.tex 之类的前导里找出用 minted 引擎定义的代码环境。"""
    # 内置代码环境先放进集合，再扫描所有 .tex 里的 \newminted / \newtcblisting 定义。
    # scan_results 目前没被使用，保留它是因为调用方已先做过一遍扫描；本函数只关心
    # 定义文本，所以直接读原文，注释里的定义也会被收进来，多收不会造成误报。
    envs = set(CODE_ENV_BUILTINS)
    for f, res in zip(files, scan_results):
        txt = f.read_text(encoding="utf-8", errors="replace")
        # \newminted{name}、\newminted[opts]{name} 等写法；这里匹配的是
        # 代码环境定义；名字允许 * 结尾（如 shell*）。
        for m in re.finditer(r"\\new(?:tcb)?minted(?:\[[^\]]*\])?\{([A-Za-z0-9*]+)\}", txt):
            envs.add(m.group(1))
        # \newtcblisting{name} 是本书自定义代码环境的主要写法，同样允许可选参数。
        # 之所以要做「两遍扫描」：第一遍只能用内置集合，收集到这些自定义环境后，
        # 第二遍才能把它们的代码块整段跳过，避免代码里的 LaTeX 字样被误分析。
        for m in re.finditer(r"\\newtcblisting(?:\[[^\]]*\])?\{([A-Za-z0-9*]+)\}", txt):
            envs.add(m.group(1))
    return envs


# 读取主 .aux，收集所有 \newlabel 的名字。动态标签（\label{#1}）只会在编译后
# 写入 .aux，静态扫描 .tex 看不到；引用检查需要把它当作 LaTeX 的真实标签表。
def parse_aux_labels(aux_path: Path):
    """返回 .aux 里 \newlabel{名字}{...} 的名字集合；文件不存在时返回空集合。"""
    try:
        text = aux_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return {m.group(1).strip() for m in re.finditer(r"\\newlabel\s*\{([^{}]*)\}", text)}


# 判断两个命令名是否只差一次编辑（替换/插入/删除/相邻换位）。
# 输入是待检查命令和已定义宏名；输出布尔值，用于决定是否给出拼写提示。
def edit_distance_1(a: str, b: str) -> bool:
    """Levenshtein <= 1（含相邻换位）。"""
    # 只判断编辑距离是否恰好为 1，不计算完整距离矩阵：拼写提示只需要「差一个字符」，
    # 这样对每个候选宏都能常数时间判断，长文档里也不会变慢。
    # 返回 False 也包括 a == b，因为相同宏不需要提示。
    if a == b:
        return False
    la, lb = len(a), len(b)
    # 长度差超过 1 时不可能只差一次插入/删除/替换，直接排除。
    if abs(la - lb) > 1:
        return False
    if la == lb:
        # 等长时只可能是单字符替换，或相邻两个字符互换（Damerau 换位）。
        # 先找出所有不同位置；diff 长度为 1 是替换，长度为 2 且相邻且交叉相等是换位。
        diff = [i for i in range(la) if a[i] != b[i]]
        if len(diff) == 1:
            return True
        if len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] \
                and a[diff[1]] == b[diff[0]]:
            return True
        return False
    # 长度差 1 时把短串放前面，然后尝试只跳过较长串里的一个字符。
    if la > lb:
        a, b = b, a
    i = j = 0
    skipped = False
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        if skipped:
            # 已经跳过一次仍然对不上，说明需要不止一次编辑。
            return False
        skipped = True
        j += 1
    # 循环正常结束时，短串已全部匹配；若还有未跳过的情况，多出的尾部字符就是
    # 那一次插入/删除，因此距离仍为 1。
    return True


# ---------------------------------------------------------------- 日志

# 下面这些正则对应 LaTeX 日志的几种固定格式。日志本身不是结构化数据，不同宏包
# 输出差异很大，所以只抓稳定、可判定的行，宁可漏判也不要把正常输出误报成 error。
# TeX 引擎错误的第一行：以 "! " 开头，真正的行号通常在随后几行的 "l.N" 里。
RE_ERROR = re.compile(r"^! (.*)")
# TeX 错误上下文里的源码行号，例如 "l.42 \badmacro"。
RE_LINENO = re.compile(r"^l\.(\d+)")
# file:line: message 形式（subfiles、minted 等会用），同时提供文件名和行号。
RE_FILELINE = re.compile(r"^([\w./\\-]+\.tex):(\d+): (.*)")
# 字体缺字：字符不在当前字体里，PDF 中会直接丢字，属于必须拦截的问题。
RE_MISSING_CHAR = re.compile(r"Missing character: There is no (.+?) in font (.+?)!?$")
# Overfull 盒子：内容超出页边/版心，pt 数越大视觉上越明显。
RE_OVERFULL = re.compile(r"Overfull \\[hv]box \(([\d.]+)pt too (?:wide|high)\) (.*)")
# 未定义的交叉引用或文献引用；Reference/Citation 两种都抓。
RE_REF_UNDEF = re.compile(r"LaTeX Warning: (?:Reference|Citation) .*?undefined")
# 标签重复定义；后续引用会指向最后定义的那个，容易造成静默错误。
RE_LABEL_DUP = re.compile(r"LaTeX Warning: Label `([^']*)' multiply defined")
# 通用 warning 行：LaTeX/Package/Class/Module 开头，后面才是警告正文。
RE_ANY_WARN = re.compile(r"^(?:LaTeX|Package|Class|Module)\b[^:]*?Warning:\s*(.*)")
# 宏包 warning 的折行续行，例如 "(fontspec)  Script "CJK"."
RE_WARN_CONT = re.compile(r"^\((?:[A-Za-z]+)\)\s+(.*)")
# LaTeX 收尾的汇总行 "There were ... warnings"，不是新的独立问题，跳过避免重复计数。
RE_WARN_AGGREGATE = re.compile(r"^LaTeX Warning: There were")
# 日志用 "(" 打开文件、"(" 之后跟路径；路径可能在列宽处折行，所以允许路径里
# 出现至多两个换行。只认带已知扩展名的 "(" 为文件打开，避免把 "(fontspec)"
# 这类续行括号误当成文件。
RE_LOG_FILE_OPEN = re.compile(
    r"\(([^\s()]*(?:\n[^\s()]*){0,2}\.(?:tex|sty|cls|def|cfg|fd|clo|ltx|pygtex|aux|toc|out|lof|lot|bbl))"
    r"(?![:\w])"
)


# 规范化日志里的文件名：去掉 "./" 前缀、去空白，空值用 "?" 代替。
# 输入是日志中抓到的原始路径，输出可直接放进报告的位置字符串。
def _norm_file(f: str) -> str:
    # 日志里的路径常带 "./" 前缀或空值；统一去掉前缀，空值显示为 "?"，
    # 这样输出和自检里的文件名比较更稳定。
    # 折行的长路径会把一个换行夹在文件名中间，这个换行只是日志排版产物，
    # 不删掉会让报告里的文件名断成两行。
    s = (f or "").replace("\r", "").replace("\n", "")
    return re.sub(r"^\./", "", s).strip() or "?"


# TeX 系统目录和 minted 缓存里的帧对作者不可操作，报告位置时跳过它们。
TEX_SYSTEM_DIRS = (
    "/usr/share/texlive",
    "/usr/local/texlive",
    "/etc/texmf",
    "/usr/share/texmf",
)
TEX_CACHE_SUFFIXES = (".pygtex", ".pyg", ".listing")


# 判断一个日志文件帧是否属于本次扫描的项目。相对路径按扫描根目录解析；
# 系统目录、minted 缓存和扫描根之外的路径都不算项目内帧。
def _is_project_frame(name: str, root: Path) -> bool:
    raw = (name or "").replace("\\", "/")
    if not raw or raw == "?":
        return False
    if "_minted-" in raw or raw.lower().endswith(TEX_CACHE_SUFFIXES):
        return False
    path = Path(raw)
    if not path.is_absolute():
        path = root / path
    try:
        path = path.resolve()
    except OSError:
        return False
    shown = str(path)
    for sysdir in TEX_SYSTEM_DIRS:
        if shown == sysdir or shown.startswith(sysdir + os.sep):
            return False
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


# 从栈顶往下找第一个项目内帧；找不到时退回栈顶，栈空仍是 "?"。
# 同时返回选中帧记录的行号，供错误位置在没有 l.N 时回退使用。
def _display_frame(active, root: Path):
    if not active:
        return "?", None
    for frame in reversed(active):
        if _is_project_frame(frame[0], root):
            return frame[0], frame[1]
    return active[-1][0], active[-1][1]


# 从日志消息里提取 "at lines N" / "on input line N" 的行号。
# 提取不到时返回 None，调用方不会退而猜测，避免报告错误位置。
def _line_in(msg: str):
    # 从 "at lines 100--102" / "on input line 55" 里提取行号；
    # 找不到就返回 None，调用方会把行号留空，避免错指到别的行。
    m = re.search(r"at lines? (\d+)", msg)
    return int(m.group(1)) if m else None


# 输入日志路径和两个阈值/开关，输出 (errors, warnings) 两个 (位置, 消息) 列表。
# 它只解析稳定格式，无法可靠判定的内容宁可漏掉，也不升级成 error。
# 关键假设：日志可能陈旧、文件归属可能不准，这些由 main 单独标注。
def parse_log(log_path: Path, max_overfull: float, underfull: bool, root: Path = None):
    # 解析一次编译日志，返回 (errors, warnings)，元素统一为 (位置, 消息)。
    # max_overfull 只影响 Overfull 的归类，不影响静态扫描；underfull 控制是否把
    # Underfull 也当 warning 输出。日志读不到时返回一条 error，明确告诉用户检查没做完。
    errors, warnings = [], []
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [("log", "-", "无法读取日志 %s: %s" % (log_path, exc))], []
    lines = raw.splitlines()
    root = (root or log_path.parent).resolve()

    # LaTeX 日志没有显式的文件栈：文件用 "(" 打开、")" 关闭，但关闭事件常和正文
    # 粘在同一行，路径还会在列宽处折行。这里按全文逐字符做括号配对：带已知扩展名
    # 的 "(" 压入真正的文件帧，其它 "("（如 "(fontspec)"）压入无名占位帧，")" 随即
    # 弹出对应帧。这样即使折行路径没被识别，也只是退化成无名帧，不会把外层文件
    # 提前弹掉，后续警告不会被归到上一个文件（张冠李戴）。
    #
    # 行号跟着帧一起存，切回旧文件时恢复该文件最后已知的行号；栈顶就是 last_file。
    # 栈空时输出 "?"，不拿最近见过的文件名凑一个看起来精确的错位置。
    def _file_stack_snapshots(text):
        frames = []
        snaps = []

        def snap():
            # 无名占位帧只用于括号配对，不参与文件归属。
            return tuple(fr for fr in frames if fr[0] is not None)

        snaps.append(snap())
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "\n":
                snaps.append(snap())
                i += 1
                continue
            if ch == "(":
                fm = RE_LOG_FILE_OPEN.match(text, i)
                if fm:
                    frames.append([_norm_file(fm.group(1)), None])
                    # 路径折行跨过的换行也要补快照，否则后面的行号会错位。
                    for k in range(i, fm.end()):
                        if text[k] == "\n":
                            snaps.append(snap())
                    i = fm.end()
                    continue
                frames.append([None, None])
                i += 1
                continue
            if ch == ")" and frames:
                frames.pop()
            i += 1
        return snaps

    # snaps[idx] 是第 idx 行行首的文件帧引用元组；帧是可变列表，因此 file:line
    # 更新某个文件的行号后，之后切回该文件时能恢复这个值。
    snaps = _file_stack_snapshots(raw)
    # 相同 warning 往往在每个段落/每页重复，先按「文件 + 去掉数字后的消息」聚合计数，
    # 最后只输出一条并带 ×N，避免几百条同质告警淹没真正的 error。
    warn_counts = {}

    for idx, ln in enumerate(lines):
        active = snaps[idx] if idx < len(snaps) else ()
        # 报告位置取栈里第一个项目内帧，避免把系统 .def / minted 缓存写进报告；
        # 没有项目内帧才退回栈顶，栈空时用 "?"。
        cur_file, cur_line = _display_frame(active, root)
        fm = RE_FILELINE.match(ln)
        if fm:
            # file:line: 是最可靠的位置来源：只把它记到同名帧名下，绝不套给栈顶的
            # 别的文件。日志里没有这个文件帧时无从归属，等具体消息再按栈顶处理。
            fpath, fline = fm.group(1), int(fm.group(2))
            for fr in reversed(active):
                if fr[0] == fpath:
                    fr[1] = fline
                    break

        em = RE_ERROR.match(ln)
        if em:
            msg = em.group(1)
            lineno = None
            # TeX 的 "! ..." 与 "l.N" 之间可能隔着若干行上下文，最多向后看 7 行；
            # 找不到就退回 cur_line（file:line 形式记录的行号）。
            for la in lines[idx + 1: idx + 8]:
                lm = RE_LINENO.match(la)
                if lm:
                    lineno = int(lm.group(1))
                    break
            errors.append((cur_file, lineno or cur_line,
                           "LaTeX 错误: %s" % msg))
            continue

        mc = RE_MISSING_CHAR.search(ln)
        if mc:
            # 缺字行通常不带行号，强行猜一个位置反而误导，所以行号留空。
            errors.append((cur_file, None,
                           "字体缺字: %r 不在 %s" % (mc.group(1), mc.group(2))))
            continue

        of = RE_OVERFULL.search(ln)
        if of:
            pt = float(of.group(1))
            # 阈值语义：超过 max_overfull（严格大于）算 error，等于或小于算 warning。
            # 这么分是因为轻微 Overfull 在中文排版里很常见、通常肉眼不可见；而超过
            # 阈值往往意味着表格/代码真的压到页边，必须阻断构建。
            target = errors if pt > max_overfull else warnings
            target.append((cur_file, _line_in(of.group(2)),
                           "Overfull %.1fpt（阈值 %.1f）：%s" % (pt, max_overfull, of.group(2)[:70])))
            continue

        if RE_REF_UNDEF.search(ln):
            # 未定义引用是静态扫描的日志侧补充：宏展开后才出现的引用只能在这里发现。
            errors.append((cur_file, _line_in(ln), "交叉引用未定义: %s" % ln.strip()[:110]))
            continue

        ld = RE_LABEL_DUP.search(ln)
        if ld:
            # 日志只说标签重复，不给出两个定义位置；位置由静态扫描负责更精确地报告。
            errors.append((cur_file, None, "标签重复定义: %s" % ld.group(1)))
            continue

        if ln.startswith("Underfull") and underfull:
            # Underfull 默认不算问题（只是排版松散），只有显式 --underfull 才输出。
            warnings.append((cur_file, None, ln.strip()[:100]))
            continue

        wm = RE_ANY_WARN.match(ln)
        if wm and not RE_WARN_AGGREGATE.match(ln):
            msg = wm.group(1).strip()
            # 拼接宏包告警的折行续行: "(fontspec)  Script "CJK"."
            # 续行以 "(包名)" 开头；遇到下一行真正的新 warning 就停止，避免把两条
            # 独立警告粘成一条。日志里同一条警告可能跨多行，不拼接会导致关键词丢失。
            j = idx + 1
            while j < len(lines):
                cm = RE_WARN_CONT.match(lines[j])
                if not cm or "Warning" in cm.group(1):
                    break
                msg += " " + cm.group(1).strip()
                j += 1
            # 数字归一化成 N 再作为聚合键：同一警告里的页码/行号/字体尺寸不同，
            # 但本质是同一类问题。截断到 120 字符避免超长行把输出撑坏。
            key = (cur_file, re.sub(r"\d+", "N", msg)[:120])
            warn_counts[key] = warn_counts.get(key, 0) + 1

    # 按出现次数从多到少输出聚合后的 warning，最多的问题排在最前面。
    for (wfile, key), cnt in sorted(warn_counts.items(), key=lambda kv: -kv[1]):
        suffix = "" if cnt == 1 else "（×%d）" % cnt
        warnings.append((wfile, key + suffix))

    def _where(items):
        # 输入内部错误/警告元组列表，输出统一形状的 (位置, 消息) 列表。
        # 兼容 3 元组（文件, 行, 消息）和 2 元组（文件, 消息）两种内部表示。
        # 把内部不同形状的元组统一成 (位置字符串, 消息)。error 多为 (文件, 行, 消息)，
        # 少量 warning 是 (文件, 消息)；行号为 None 或 "-" 时只显示文件名。
        out = []
        for it in items:
            if len(it) == 3:
                f, ln, msg = it
                out.append(("%s:%s" % (f, ln) if ln not in (None, "-") else str(f), msg))
            else:
                out.append((str(it[0]), it[1]))
        return out

    return _where(errors), _where(warnings)



# ---------------------------------------------------------------- 自检

# 自检用的最小项目：css.tex 里定义自定义宏、自定义代码环境和合法的条件双分支。
# \minitoc 这个例子刻意用 \ifx…\begin{A}\else\begin{B}\fi，证明本脚本不会把它
# 当成环境不配对；真正未闭合的 quote 环境在下一份样例里。
SELFTEST_CSS = r"""\documentclass{article}
\newcommand{\myLevelTwo}[1]{#1}
\newtcblisting{cpp}{listing engine=minted, minted language=c++}
\NewDocumentCommand{\minitoc}{}{\ifx\TARGETPAPER\a\begin{boxa}\else\begin{boxb}\fi
  \localtableofcontents
  \ifx\TARGETPAPER\a\end{boxa}\else\end{boxb}\fi}
"""

# 章节样例覆盖断链、重复标签、宏拼写错误、代码块内伪命令和未闭合环境。
# 代码块里的 \ref{fake} / \label{fake} 如果被扫描到，前两项计数就会失败。
SELFTEST_CH = r"""\myLevelTwo{正常}
\ref{sec:none}                     % 断链 -> error
\label{dup:x}
\label{dup:x}                      % 重复 -> error
\myLevelTow{拼错}                   % 拼写 -> warning
\begin{cpp}
  int x = 0;  % 代码里的 \ref{fake} 与 \label{fake} 不应被检查
\end{cpp}
\lstinline|\ref{inline:lst}|
\lstinline[language=C++]!\label{inline:lst}!
\mintinline{cpp}|\ref{inline:mint}|
\mintinline{cpp}{\label{inline:mint}}
\inlcpp{\ref{inline:inlcpp}}
\begin{quote}
未闭合的环境                        % 不配对 -> error
"""

# 环境栈回归样例：envA/envB 模拟「深处的 end 先出现」，envC/envZ 模拟错配 end
# 撞上未闭合的栈顶。修复前 envB 会让之后每个 end 都报不配对；修复后应只报
# envB 未闭合和「\end{envZ} 时栈顶是 \begin{envC}」。
SELFTEST_ENV = r"""\begin{envA}
\begin{envB}
\end{envA}
\begin{envC}
\end{envZ}
"""

# 模拟日志覆盖 TeX 错误、缺字、大/小 Overfull、未定义引用、重复标签和宏包警告。
# 12.3pt 超过默认阈值 5，因此是 error；1.5pt 只是 warning，用来固定阈值语义。
SELFTEST_LOG = r"""(./book.tex
! Undefined control sequence.
l.42 \badmacro
Missing character: There is no 龘 (U+9F98) in font X!
Overfull \hbox (12.3pt too wide) in paragraph at lines 100--102
Overfull \hbox (1.5pt too wide) in paragraph at lines 200--201
LaTeX Warning: Reference `sec:gone' on page 7 undefined on input line 55.
LaTeX Warning: Label `sec:dup' multiply defined.
Package fontspec Warning: Font "X" does not contain requested Script "CJK".
"""

# 日志文件栈回归样例：inner.tex 里的错误用 inner.tex 的行号；关闭 inner 后
# 的错误必须回到 outer.tex 并恢复它最后已知的行号 5，而不是继续套用 2。
SELFTEST_STACK_LOG = r"""(./outer.tex
outer.tex:5: marker
(./inner.tex
inner.tex:2: marker
! Undefined control sequence.
Package demo Warning: inner problem.
)
Package tail Warning: back in outer.
! Undefined control sequence.
LaTeX Warning: Reference `lost' on page 1 undefined on input line 9.
"""

# 没有任何文件帧时，警告位置只能是 "?"，不能编造一个最近见过的文件名。
SELFTEST_ORPHAN_LOG = r"""Package orphan Warning: no file open.
"""

# 系统 .def 内部发出的警告应当归到外层项目文件，而不是栈顶的系统文件。
SELFTEST_PROJECT_FRAME_LOG = r"""(./outer.tex
outer.tex:7: marker
(/usr/share/texlive/texmf-dist/tex/latex/ctex/fontset/ctex-fontset-fandol.def
Package fontspec Warning: Font "X" does not contain requested Script "CJK".
)
)
"""


# 内置自检：在临时目录构造最小项目，跑完整扫描与日志解析并断言结果。
# 返回 0 表示全部通过，1 表示有断言失败；不读取当前项目的任何文件。
def selftest() -> int:
    # 在临时目录里跑完整流程：写样例、两遍扫描、解析样例日志，并逐项断言。
    # 这个自检不依赖当前项目文件，能单独验证扫描和日志解析的核心约定。
    import tempfile
    ok = True
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "css.tex").write_text(SELFTEST_CSS, encoding="utf-8")
        (root / "ch.tex").write_text(SELFTEST_CH, encoding="utf-8")
        (root / "env.tex").write_text(SELFTEST_ENV, encoding="utf-8")
        (root / "book.tex").write_text("\\input{css}\n\\input{ch}\n", encoding="utf-8")
        (root / "book.log").write_text(SELFTEST_LOG, encoding="utf-8")
        (root / "stack.log").write_text(SELFTEST_STACK_LOG, encoding="utf-8")
        (root / "orphan.log").write_text(SELFTEST_ORPHAN_LOG, encoding="utf-8")
        (root / "project.log").write_text(SELFTEST_PROJECT_FRAME_LOG, encoding="utf-8")

        files = list(iter_tex_files(root))
        # 先只用内置代码环境扫一遍，收集自定义代码环境名，再用完整集合重扫。
        # 这正是主流程的两遍扫描逻辑，自检也顺便防止它退化。
        pre = [scan_file(f, CODE_ENV_BUILTINS) for f in files]
        code_envs = detect_code_envs(files, pre)
        results = {f: scan_file(f, code_envs) for f in files}
        ch = next(v for k, v in results.items() if k.name == "ch.tex")

        def check(label, got, want):
            # 输入用例名、实际值、期望值；比较结果并累积到外层 ok，同时打印诊断。
            # 没有返回值，通过闭包修改 ok。
            # 小断言器：累积 ok，并把实际值/期望值都打印出来，失败时不需要再猜。
            nonlocal ok
            good = got == want
            ok = ok and good
            print("  %s %-42s got=%s want=%s" % ("PASS" if good else "FAIL", label, got, want))

        check("代码块内的 \\ref 不误报", len(ch["refs"]), 1)
        check("断链被检出", sum(1 for k, t, _ in ch["refs"] if t == "sec:none"), 1)
        check("标签收集", len(ch["labels"]), 2)
        check("条件分支内 env 不误报", len(ch["env_errors"]), 1)
        check("含 cpp/shell 代码环境", "cpp" in code_envs, True)

        # 行内代码回归：\lstinline / \mintinline / \inlcpp 的内容都要被抹掉，
        # 且抹掉后仍与原文等长、换行数不变，否则行号推算会整体漂移。
        inline_src = ("a\\lstinline|x_y%z|TAIL\n"
                      "b\\lstinline[language=C++]!\\ref{inl}!TAIL\n"
                      "c\\mintinline{cpp}{p\\ref{q}_r}TAIL\n"
                      "d\\mintinline[breaklines]{cpp}|\\label{inl2}|TAIL\n"
                      "e\\inlcpp{std::vector<int>}TAIL\n")
        stripped = strip_tex(inline_src)
        check("行内代码抹掉后等长", len(stripped), len(inline_src))
        check("行内代码保留换行数", stripped.count("\n"), inline_src.count("\n"))
        check("行内代码内容被挖掉",
              any(tok in stripped for tok in ("x_y", "\\ref", "std::vector")), False)
        check("行内代码分隔符后的正文保留", stripped.count("TAIL"), 5)

        # 环境栈回归：深处 end 先出现时只报被跳过的环境，多余 end 只报一次，
        # 弹栈后后续 end 能重新对齐，不再一路级联误报。
        env_res = scan_file(root / "env.tex", code_envs)
        env_errs = env_res["env_errors"]
        check("错配环境只报必要的错误", len(env_errs), 2)
        check("深处 end 报被跳过的 envB 未闭合（新文本：\\begin{envB} 没有闭合）",
              any("\\begin{envB} 没有闭合" in m for _, m in env_errs), True)
        check("错配 end 报栈顶未闭合（新文本：\\end{envZ} 时栈顶是 \\begin{envC}：\\begin{envC}（第 4 行）没有闭合）",
              any("\\end{envZ} 时栈顶是 \\begin{envC}" in m and "（第 4 行）没有闭合" in m
                  for _, m in env_errs), True)
        check("已配对的 envA 不重复报未闭合",
              any("\\begin{envA} 没有闭合" in m for _, m in env_errs), False)
        check("被弹掉的 envC 不额外报未闭合（新文本只在栈顶消息里出现一次）",
              sum("envC" in m and "没有闭合" in m for _, m in env_errs), 1)

        lerr, lwarn = parse_log(root / "book.log", 5.0, False)
        # 日志侧断言：5 个 error 分别来自 TeX 错误、缺字、大溢出、断链、重复标签；
        # 2 个 warning 是小溢出和 fontspec 折行告警聚合后的结果。
        check("日志 error 数（缺字/溢出/断链/重复标签/TeX 错误）", len(lerr), 5)
        check("日志 warning 数（小溢出 + 包告警）", len(lwarn), 2)
        check("TeX 错误行号", any(w.endswith(":42") for w, _ in lerr), True)
        check("大溢出定位到行号", any(w.endswith(":100") for w, _ in lerr), True)
        check("小溢出只是警告", any(w.endswith(":200") for w, _ in lwarn), True)
        check("文件名去掉 ./ 前缀",
              {w.split(":")[0] for w, _ in lerr}, {"book.tex"})

        # 日志文件栈回归：行号跟着帧走；关闭内层后错误回到外层并恢复外层行号。
        serr, swarn = parse_log(root / "stack.log", 5.0, False)
        check("日志栈：内层警告归属内层文件",
              any(w == "inner.tex" and "inner problem" in m for w, m in swarn), True)
        check("日志栈：内层错误用内层行号",
              any(w == "inner.tex:2" and "LaTeX 错误" in m for w, m in serr), True)
        check("日志栈：关闭内层后恢复外层行号",
              any(w == "outer.tex:5" and "LaTeX 错误" in m for w, m in serr), True)
        check("日志栈：关闭内层后警告归属外层",
              any(w == "outer.tex" and "back in outer" in m for w, m in swarn), True)
        check("日志栈：引用错误归属外层文件",
              any(w == "outer.tex" and "lost" in m for w, m in serr), True)
        oerr, owarn = parse_log(root / "orphan.log", 5.0, False)
        check("日志栈：栈空时位置为 ?",
              any(w == "?" and "no file" in m for w, m in owarn), True)
        perr, pwarn = parse_log(root / "project.log", 5.0, False)
        check("系统 .def 内警告归到外层项目文件",
              any(w == "outer.tex" and "CJK" in m for w, m in pwarn), True)
        check("系统 .def 内警告不归到系统文件",
              any("texlive" in w for w, _ in pwarn), False)

        if ok:
            print("自检全部通过")
        else:
            print("自检失败")
    return 0 if ok else 1


# ---------------------------------------------------------------- 主流程

# 输入秒数，输出适合终端展示的中文时间描述（刚刚/分钟/小时/天）。
# 只做展示，边界值不影响任何检查结论。
def human_age(seconds: float) -> str:
    # 把日志年龄换成人类可读的粗粒度文本。阈值只是为了让「刚刚/分钟/小时/天」
    # 的分界看起来自然，不参与任何检查判断。
    if seconds < 90:
        return "刚刚"
    if seconds < 5400:
        return "%.0f 分钟前" % (seconds / 60)
    if seconds < 172800:
        return "%.1f 小时前" % (seconds / 3600)
    return "%.1f 天前" % (seconds / 86400)


# 命令行主流程：解析参数、两遍扫描源码、检查标签/引用/环境/宏，再合并日志结果。
# 输入 argv（默认 sys.argv[1:]），输出终端/JSON 报告并返回 0/1/2 退出码。
# 关键假设：静态扫描和日志解析互相独立，二者都只追加到统一的 errors/warnings。
def main(argv=None):
    # 命令行入口。退出码约定：0 = 没有 error，1 = 检查发现 error，2 = 参数或
    # 环境问题（根目录不存在、找不到 .tex）。把 2 和 1 分开，CI 才能区分「代码有问题」
    # 和「脚本没跑起来」。
    ap = argparse.ArgumentParser(description="LaTeX 构建门禁检查")
    ap.add_argument("main", nargs="?", default="book.tex", help="主 .tex（如 book.tex / book-a6.tex）")
    ap.add_argument("--root", help="扫描根目录（默认主文件所在目录）")
    ap.add_argument("--log", help="编译日志（默认同主文件同名的 .log）")
    ap.add_argument("--max-overfull", type=float, default=5.0, help="Overfull 阈值 pt（默认 5）")
    ap.add_argument("--underfull", action="store_true", help="把 Underfull 也列为警告")
    ap.add_argument("--no-log", action="store_true", help="只做静态检查")
    ap.add_argument("--no-env-check", action="store_true", help="跳过环境配对检查")
    ap.add_argument("--max-typo-report", type=int, default=20, help="宏拼写提示上限")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    ap.add_argument("--selftest", action="store_true", help="跑内置自检（不检查当前项目）")
    args = ap.parse_args(argv)

    # 自检模式在解析参数后立刻返回，不接触当前项目的任何文件。
    if args.selftest:
        return selftest()

    # 主文件和扫描根目录都转成绝对路径，后面 relative_to(root) 才能稳定工作。
    # 日志默认与主文件同名同目录；--log 可以指向 book-a6.log 等其他产物。
    main_tex = Path(args.main).resolve()
    root = Path(args.root).resolve() if args.root else main_tex.parent
    log_path = Path(args.log).resolve() if args.log else main_tex.with_suffix(".log")

    # 这两种情况属于「没法开始检查」，用退出码 2 和错误流提示，不伪装成检查失败。
    if not root.is_dir():
        print("根目录不存在: %s" % root, file=sys.stderr)
        return 2

    files = list(iter_tex_files(root))
    if not files:
        print("在 %s 下没找到 .tex 文件" % root, file=sys.stderr)
        return 2

    # 两遍扫描：第一遍用内置代码环境做粗扫，目的只是发现 \newtcblisting 等自定义
    # 代码环境；第二遍带上完整环境集合重扫，才能正确跳过这些代码块。
    # 如果只扫一遍，定义在 css.tex 里的 cpp 环境要等扫到后面才知道，前面的代码块
    # 可能已经被误分析，所以必须重扫而不是边扫边补。
    pre = [scan_file(f, CODE_ENV_BUILTINS) for f in files]
    code_envs = detect_code_envs(files, pre)
    results = {f: scan_file(f, code_envs) for f in files}

    errors, warnings = [], []

    # ---- 静态：标签 / 引用 / 环境 / 宏
    # 标签表按名字聚合所有定义位置，用于同时发现重复标签和断链。
    # 这里跨文件全局收集，因为引用可以指向其他章节文件里的标签。
    label_map = {}
    for f, res in results.items():
        for name, line in res["labels"]:
            label_map.setdefault(name, []).append((f, line))

    # .aux 是 LaTeX 运行期写出的真实标签表，能看到宏参数里动态生成的 \label。
    aux_labels = parse_aux_labels(main_tex.with_suffix(".aux"))

    for name, locs in label_map.items():
        if len(locs) > 1:
            # 重复标签报告在最后一个定义处，同时列出全部位置，方便决定保留哪一个。
            pretty = ", ".join("%s:%s" % (str(f.relative_to(root)), ln) for f, ln in locs)
            errors.append(("%s:%d" % (str(locs[-1][0].relative_to(root)), locs[-1][1]),
                           "标签 \\label{%s} 重复定义（全部位置: %s）" % (name, pretty)))

    for f, res in results.items():
        rel = str(f.relative_to(root))
        # 引用检查以全局标签表为准；找不到目标的 \ref/\cref 直接算 error，
        # 因为 PDF 里会显示 "??"，属于出版级缺陷。
        for kind, tgt, line in res["refs"]:
            if tgt not in label_map and tgt not in aux_labels:
                errors.append(("%s:%d" % (rel, line),
                               "\\%s{%s} 找不到对应 \\label" % (kind, tgt)))
        # 环境配对错误由 scan_file 提前算好；--no-env-check 可以临时跳过，
        # 适合模板本身含大量合法条件分支、暂时不想被环境检查干扰的场景。
        if not args.no_env_check:
            for line, msg in res["env_errors"]:
                errors.append(("%s:%d" % (rel, line), msg))

    # 收集全部已定义宏。同一个宏可能在多个文件重复定义，setdefault 保留先遇到的
    # 位置作为「定义出处」；拼写提示只需要一个来源，具体覆盖关系交由编译器判断。
    all_defs = {}
    for f, res in results.items():
        for name, line in res["defs"].items():
            all_defs.setdefault(name, (f, line))

    # 自定义宏拼写检查：不维护白名单，而是拿「代码里用了、但没定义」的命令与
    # 所有已定义宏比编辑距离。这样模板新增宏时检查自动跟上，零维护成本；
    # 只和已定义宏比较能覆盖项目方言，但标准命令若恰好与某个自定义宏差一个字符，
    # 仍可能被提示，所以这里只报 warning，由人确认。
    # 过滤条件同样是为了降噪：已定义的跳过；非纯字母名（如 \,）不检查；
    # 少于 4 个字符的名字互相只差一两个字母太常见，提示价值低。
    typo_hits = 0
    seen_typo = set()
    for f, res in results.items():
        rel = str(f.relative_to(root))
        for name, line in res["cmds"]:
            if name in all_defs or not name.isalpha() or len(name) < 4:
                continue
            if (name, line) in seen_typo:
                continue
            for d in all_defs:
                if edit_distance_1(name, d):
                    # 同一文件同一行只提示一次；找到第一个相近宏就停，避免一个拼错
                    # 名字同时匹配多个定义时刷屏。
                    seen_typo.add((name, line))
                    warnings.append(("%s:%d" % (rel, line),
                                     "\\%s 未定义，疑似 \\%s 的拼写错误（定义于 %s）"
                                     % (name, d, all_defs[d][0].name)))
                    typo_hits += 1
                    break
            # 拼写只是 warning，达到上限就提前停止；注意这个判断在每条命令处理完
            # 之后执行，跨文件时实际输出可能略多于上限。
            if typo_hits >= args.max_typo_report:
                break

    # ---- 日志
    # 日志是第二条独立来源：静态扫描看不到宏展开后的引用、字体替换和实际排版，
    # 这些只能从编译日志里读出来。
    log_info = None
    if not args.no_log:
        if log_path.exists():
            # 陈旧日志（stale）判定：只要任一 .tex 比 .log 新，日志就可能不代表当前
            # 源码。这里不阻断构建，只标注出来，因为静态扫描结果仍然有效；但用户
            # 看到 stale 时应当重新编译，再判断日志里的 error/warning。
            newest = max((f.stat().st_mtime for f in files), default=0)
            log_mtime = log_path.stat().st_mtime
            log_info = {"path": str(log_path), "mtime": log_mtime,
                        "stale": log_mtime < newest, "age": time.time() - log_mtime}
            lerr, lwarn = parse_log(log_path, args.max_overfull, args.underfull, root=root)
            errors.extend(lerr)
            warnings.extend(lwarn)
        else:
            # 没有日志时降级为纯静态检查，并明确 warning，避免用户误以为日志也查过了。
            warnings.append((str(log_path.name),
                             "日志不存在，只做了静态检查（先编译一次再跑本脚本）"))

    # ---- 输出
    # JSON 模式给 CI/编辑器消费，字段结构保持不变；ok 只取决于有没有 error。
    if args.json:
        print(json.dumps({
            "ok": not errors,
            "errors": [{"where": w, "msg": m} for w, m in errors],
            "warnings": [{"where": w, "msg": m} for w, m in warnings],
            "stats": {"tex_files": len(files), "labels": len(label_map),
                      "code_envs": sorted(code_envs), "log": log_info},
        }, ensure_ascii=False, indent=2))
    else:
        # 终端模式：error 用红色、warning 用黄色；固定宽度对齐位置列，便于扫读。
        if errors:
            print("\n\033[1;31m== 错误 (%d) ==\033[0m" % len(errors))
            for where, msg in errors:
                print("  [E] %-45s %s" % (where, msg))
        if warnings:
            print("\n\033[1;33m== 警告 (%d) ==\033[0m" % len(warnings))
            for where, msg in warnings:
                print("  [W] %-45s %s" % (where, msg))
        if log_info:
            # 明确标出日志是否已过期，避免把旧编译结果当成当前源码的结论。
            state = "已过期（源文件更新更晚，结果可能不代表当前内容）" if log_info["stale"] else "新鲜"
            print("\n日志: %s（%s，%s）" % (log_info["path"], human_age(log_info["age"]), state))
        print("\n扫描 %d 个 .tex，%d 个标签，代码环境: %s"
              % (len(files), len(label_map), ", ".join(sorted(code_envs))))
        if errors:
            print("\033[1;31m结论: 失败（%d 个错误）\033[0m" % len(errors))
        else:
            print("\033[1;32m结论: 通过（%d 个警告）\033[0m" % len(warnings))

    # 只要有一个 error 就返回 1；warning 再多也不影响退出码。
    return 1 if errors else 0


if __name__ == "__main__":
    # 用 sys.exit(main()) 把退出码原样传给 shell / CI。
    sys.exit(main())
