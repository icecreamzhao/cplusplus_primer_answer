#!/usr/bin/env python3
"""检查书稿 md 的两类问题，有违规就报错退出。

规则（2026-12-08 定）：
  1. 括号必须成对、类型一致（全角配全角、半角配半角），不许左边全角右边半角；
  2. 括号里是英文/代码就用半角 ()，是中文就用全角（）。

只检查正文：围栏代码块整块跳过，行内代码先换成哨兵字符再判断，
所以代码里的括号不会被误报（数组下标、函数调用、lambda 等都不受影响）。

第三类：围栏 div（::: {.tip …}）必须闭合。漏一个 ::: 时 pandoc 不报错，而是把整行
        当普通段落印出来（"::: {.sidebar title=…}" 会原样出现在 PDF 里），且它后面的
        内容全部失去框样式——2026-12-10 在 ch_02 的"关键概念：某些符号有多重含义"上出现过。

第四类：md 表格必须有分隔行（| :--- | :--- |）。缺了 pandoc 根本不生成 Table 节点，
        整张表退化成一行行带竖线的正文（表 3.3/3.5/3.7 曾这样印出来）。

第二类：C++ 代码块的本体（去掉注释、字符串、字符字面量后）里出现非 ASCII 字符。
         代码里的全角逗号之类会被 Pygments 判成 Error token，其样式自带红色边框，
         PDF 里就会画出一个红框；中文写在注释里是正常的，不算违规。

用法: python3 tools/check_md.py md/*.md      # 有违规时退出码 1
"""
import re
import sys
import pathlib

# 汉字与中文标点：判"这句话是中文"的依据。全角括号本身不算，避免嵌套时误判。
HAN = re.compile(r"[\u4e00-\u9fff\u3001\u3002\uff0c\uff1a\uff1b\uff01\uff1f"
                 r"\u201c\u201d\u300a\u300b\u3008\u3009]")
SENT = "\x01"          # 行内代码的占位符，非汉字，也不参与配对


def split_fences(text):
    """去掉围栏代码块，返回正文行（保留行号）。"""
    out = []
    in_fence = False
    for lineno, line in enumerate(text.split("\n"), 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append((lineno, line))
    return out


def mask_code(line):
    """把行内代码整段换成等长的 SENT，长度不变，括号下标才不会错位。"""
    return re.sub(r"`[^`]*`", lambda m: SENT * len(m.group(0)), line)


def fix_brackets(text):
    """把括号宽度统一成规则：括号里是中文用全角，是英文/代码用半角。
    只改能配对的（多余的/未闭合的不动），返回 (新文本, 改动数)。"""
    lines = text.split("\n")
    in_fence = False
    changed = 0
    for li, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        masked = mask_code(line)
        chars = list(line)
        stack = []
        pairs = []
        for i, ch in enumerate(masked):
            if ch in "（(":
                stack.append((ch, i))
            elif ch in "）)" and stack:
                op, oi = stack.pop()
                pairs.append((oi, i))
        for oi, ci in pairs:
            inner = re.sub(r"[（）()]", "", masked[oi + 1:ci])
            want = "（）" if HAN.search(inner) else "()"
            if chars[oi] != want[0] or chars[ci] != want[1]:
                if chars[oi] in "（(" and chars[ci] in "）)":
                    chars[oi], chars[ci] = want[0], want[1]
                    changed += 1
        if "".join(chars) != line:
            lines[li] = "".join(chars)
    return "\n".join(lines), changed


def check_file(path):
    """返回违规列表 [(行号, 说明, 片段)]。"""
    problems = []
    for lineno, line in split_fences(path.read_text(encoding="utf-8")):
        masked = mask_code(line)
        stack = []
        for i, ch in enumerate(masked):
            if ch in "（(":
                stack.append((ch, i))
            elif ch in "）)":
                if not stack:
                    problems.append((lineno, "多余的右括号", line.strip()[:60]))
                    continue
                op, oi = stack.pop()
                inner = re.sub(r"[（）()]", "", masked[oi + 1:i])
                has_cjk = bool(HAN.search(inner))
                if (op == "（") != (ch == "）"):
                    problems.append((lineno, f"括号类型不一致（{op} ↔ {ch}）",
                                     line[max(0, oi - 12):i + 8].strip()))
                elif op == "（" and not has_cjk:
                    problems.append((lineno, "全角括号里是英文，应改半角",
                                     masked[oi:i + 1][:60]))
                elif op == "(" and has_cjk:
                    problems.append((lineno, "半角括号里是中文，应改全角",
                                     masked[oi:i + 1][:60]))
        for op, oi in stack:
            problems.append((lineno, f"未闭合的 {op}", line[max(0, oi - 15):oi + 35].strip()))
    return problems




# ---- 第二类检查：C++ 代码块本体里的非 ASCII 字符 ----

def code_body(line, in_block):
    """返回该行的代码本体（去掉字符串、字符字面量、注释）与新的块注释状态。"""
    out = []
    i, n = 0, len(line)
    while i < n:
        if in_block:
            j = line.find("*/", i)
            if j < 0:
                return "".join(out), in_block
            in_block = False
            i = j + 2
            continue
        c = line[i]
        if c in "\"'":
            i += 1
            while i < n and line[i] != c:
                i += 2 if line[i] == "\\" else 1
            i += 1
            continue
        if line.startswith("//", i):
            break
        if line.startswith("/*", i):
            in_block = True
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out), in_block


SKIP_MARK = re.compile(r"^<!--\s*code-ascii-check:\s*off\s*-->$")


def check_code_ascii(path):
    """只看 cpp / c++ 围栏；{=latex} 这类原样块跳过。

    要在某个代码块里故意留非 ASCII 字符（例如演示"注释界定符不能嵌套"那段），
    就在这个围栏前一行写 <!-- code-ascii-check: off -->，只影响紧跟的那一块。
    """
    problems = []
    in_fence, in_block, lang = False, False, ""
    pending_skip, skip_now = False, False
    for lineno, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_fence:
                in_fence, in_block, skip_now = False, False, False
            else:
                in_fence = True
                lang = stripped[3:].strip().lower()
                skip_now = pending_skip
                pending_skip = False
            continue
        if SKIP_MARK.match(stripped):
            pending_skip = True
            continue
        if not in_fence or skip_now or lang not in ("cpp", "c++"):
            continue
        body, in_block = code_body(line, in_block)
        for ch in body:
            if ord(ch) > 127:
                problems.append((lineno, f"代码里有非 ASCII 字符 {ch!r}（U+{ord(ch):04X}）",
                                 line.strip()[:60]))
                break
    return problems

# ---- 第三类：围栏 div 是否闭合 ----


def check_divs(path):
    problems = []
    depth = 0
    openers = []
    in_fence = False
    for lineno, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        st = line.strip()
        if st.startswith(":::") and st != ":::":
            depth += 1
            openers.append(lineno)
        elif st == ":::":
            if depth == 0:
                problems.append((lineno, "多余的 ::: 闭合", ""))
            else:
                depth -= 1
                openers.pop()
    for lineno in openers:
        problems.append((lineno, "围栏 div 未闭合（缺一行 :::），PDF 里会把这行当正文印出来", ""))
    return problems


# ---- 第四类：表格缺分隔行 ----


SEP_ROW = re.compile(r"^\|[\s:|-]+\|$")


def check_tables(path):
    problems = []
    lines = path.read_text(encoding="utf-8").split("\n")
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            in_fence = not in_fence
            i += 1
            continue
        if not in_fence and line.lstrip().startswith("|"):
            j = i
            while j + 1 < len(lines) and lines[j + 1].lstrip().startswith("|"):
                j += 1
            if j > i and not SEP_ROW.match(lines[i + 1].strip()):
                problems.append((i + 1, "表格缺分隔行（| :--- | :--- |），会退化成正文", line.strip()[:50]))
            i = j + 1
            continue
        i += 1
    return problems


HAN_RE = re.compile(r"[\u4e00-\u9fff]")
# 中文与英文/数字之间必须留一个空格（用户 2026-12-11 定的排版规则）；
# 行内代码本身算"英文"，所以"使用`vector`对象"要写成"使用 `vector` 对象"。
LAT_RE = re.compile(r"[A-Za-z0-9]")


def check_spacing(path):
    problems = []
    for lineno, line in split_fences(path.read_text(encoding="utf-8")):
        if line.startswith("<!--"):
            continue
        masked = mask_code(line)
        for i in range(len(masked) - 1):
            a, b = masked[i], masked[i + 1]
            if (HAN_RE.match(a) and LAT_RE.match(b)) or (LAT_RE.match(a) and HAN_RE.match(b)):
                problems.append((lineno, "中文与英文/数字之间要加空格", masked[max(0, i - 12):i + 14]))
                break
    return problems


def main(argv):
    args = [a for a in argv[1:] if a != "--fix"]
    fix = "--fix" in argv[1:]
    files = [pathlib.Path(a) for a in args]
    if not files:
        print("用法: python3 tools/check_md.py [--fix] md/*.md")
        return 2
    if fix:
        # 括号宽度是纯机械规则（中文↔全角、英文/代码↔半角），OCR 稿先跑一遍能省掉
        # 上百处人工修改；改完再走下面的检查，剩下的才是真要人看的
        for f in files:
            new, n = fix_brackets(f.read_text(encoding="utf-8"))
            if n:
                f.write_text(new, encoding="utf-8")
                print(f"{f}: 修正 {n} 处括号宽度")
    total = 0
    for f in files:
        problems = (check_file(f) + check_code_ascii(f)
                    + check_divs(f) + check_tables(f) + check_spacing(f))
        if problems:
            total += len(problems)
            print(f"{f}: {len(problems)} 处违规")
            for lineno, msg, frag in problems[:40]:
                print(f"  L{lineno}: {msg}  …{frag}…")
    if total:
        print(f"结论: 失败（{total} 处违规）")
        return 1
    print(f"结论: 通过（{len(files)} 个文件：括号用法 + 代码字符集 + div 闭合 + 表格分隔行 + 中英文空格）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
