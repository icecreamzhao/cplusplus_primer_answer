-- 这是一个 pandoc Lua filter。pandoc 遍历文档 AST 时，会按节点类型调用本文件
-- 中同名的全局 Handler：Header/Div/CodeBlock/Code/Str/Span/Image/Emph/RawInline。
-- 每个 handler 拿到对应的节点 el，返回值决定该节点在输出中的去留：
--   nil       = 不处理，原样保留（后文所有 return nil 都是这个意思）
--   element   = 用返回的元素替换原节点
--   element[] = 把原节点展开成多个元素
--   {}        = 空列表，相当于删除该节点（RawInline 的 \tightlist 就是这样丢掉的）
-- 因此这些函数不是“顺序执行一遍”的入口，而是被 pandoc 按文档顺序逐节点回调。
-- pandoc markdown → 自定义 LaTeX 过滤器
-- 覆盖: 标题分级 / 加粗命令 / 提示框 / 代码块 / 行内代码 / 图片
-- 前置声明: Header/Div 里要用，实现在文件后半
local inlines_tex, esc_arg

-- rawblock/rawinline 分别把字符串包成 RawBlock("latex", s) 与
-- RawInline("latex", s)。LaTeX 命令必须走 raw 节点：普通 Str 会被 writer
-- 转义（例如 \ 变成 \textbackslash{}），只有 raw 才能让命令原样穿过 writer。
local function rawblock(s) return pandoc.RawBlock("latex", s) end
local function rawinline(s) return pandoc.RawInline("latex", s) end

-- Div 的 class → 提示框环境名映射。md 里写 ::: {.tip title="..."}，pandoc
-- 解析成带 classes/attributes 的 Div；Div handler 查这张表换成对应环境。
-- 不在表里的 class 不匹配任何分支，Div 返回 nil，节点原样交给 pandoc 默认输出。
local BOXES = {
  exercise = "myExercise",
  tip      = "myTip",
  notice   = "myNotice",
  warning  = "myWarning",
  caution  = "myCaution",
  sidebar  = "mySidebar",
  bestpractice = "myBestPractice",
}

-- Div 多 class 时的匹配优先级。pairs 顺序未定义，同一份 md 两次构建可能生成
-- 不同环境；这里按固定数组依次匹配，多 class 时按 BOX_ORDER 先命中先用，
-- 不依赖 pairs 顺序。BOXES 只负责 class → 环境名的查表。顺序按严重度从高到低：
-- 练习是结构性的排最前，侧栏是纯版式排最后。
local BOX_ORDER = { "exercise", "warning", "caution", "notice", "tip", "bestpractice", "sidebar" }

-- 行内代码专用渲染器。\texttt{...} 的参数会被 LaTeX 正常解释，反斜杠得先写成
-- \textbackslash{}；而代码里的 \\ 进入这套转义链后极容易变成 \\textbackslash{}
-- 之类的错误。\verb 是逐字模式，内容完全不解释，所以含 \ { } % 的代码走这里。
-- 分隔符按 | ! + / @ 依次试探，必须挑一个代码正文里没出现的字符，否则 \verb
-- 会在内容中途提前结束；五个候选都出现时只能退回 \texttt 并手动转义特殊字符。
-- 行内代码含反斜杠/花括号时用 \verb（避免 \textbackslash 链式转义踩坑）
local function verb(text)
  for _, d in ipairs({ "|", "!", "+", "/", "@" }) do
    if not text:find(d, 1, true) then
      return rawinline("\\verb" .. d .. text .. d)
    end
  end
  return rawinline("\\texttt{" .. text:gsub("([%%%$#&_{}\\])", "\\%1") .. "}")
end

-- 行内代码共用的分叉：含反斜杠或 { } % 时走 verb 的逐字模式，否则套 \inlcpp。
-- Code handler 与 inline_tex 都调用它，标题里的行内代码因此也走同一套判断。
-- 返回 LaTeX 字符串；verb 返回的是节点，这里取 .text 供手拼参数使用。
local function code_inline(text)
  if text:find("\\", 1, true) or text:find("[{}%%]", 1) then
    return verb(text).text
  end
  return "\\inlcpp{" .. text .. "}"
end

-- Header：把 Markdown 的 1–5 级标题映射到项目的分级宏，书稿标题从 `#` 起：
--   level 1 → \myLevelTwo（最高内容级）
--   level 2 → \myLevelThree
--   level 3 → \myLevelFour
--   level 4 → \myLevelFive
--   level 5 → 只输出一行注释标记（core.tex 只有四档小标题宏）
-- 章标题仍由骨架里的 \myChapter{标题}{}{文件} 提供，所以书稿里不要用 `#`
-- 写章标题；否则会和骨架重复或错位。level 5 没有对应宏，只留标记。
-- 标题正文统一走 inlines_tex：Sales_data 里的 _ 等字符在 LaTeX 参数中有特殊
-- 含义，不转义会触发 Missing $ inserted；stringify 也不会替我们处理。
-- 六级及更深的标题不匹配任何分支，函数返回 nil，pandoc 原样保留。
-- pandoc 默认开启 auto_identifiers，会给每个标题自动生成 id（如“1.2 初识
-- 输入输出”→ 初识输入输出），不区分显式与隐式。这里用同样的 reader 重读标题
-- 文本，得到它自动生成的 id；与当前 id 相同（或只多了重复去重的 -1/-2 后缀）
-- 就当作没有显式 id。缓存按标题文本去重，避免每个标题都重读。
local AUTO_ID_CACHE = {}
local function is_auto_identifier(id, plain)
  if not plain or plain == "" then return false end
  local base = AUTO_ID_CACHE[plain]
  if base == nil then
    local ok, doc = pcall(pandoc.read, "# " .. plain, "markdown")
    base = false
    if ok and doc and doc.blocks[1] and doc.blocks[1].attr then
      base = doc.blocks[1].attr.identifier
    end
    AUTO_ID_CACHE[plain] = base
  end
  if not base then return false end
  if id == base then return true end
  -- 重复标题会被 pandoc 追加 -1/-2 … 保证 id 唯一
  return id:sub(1, #base) == base and id:sub(#base + 1):match("^%-%d+$") ~= nil
end

-- 文件级已用 id 表：多个 md 最终进同一个 PDF，id 必须整体唯一。
-- 重复时依次追加 -2、-3……；显式 {#id} 与自动生成的 id 走同一套去重。
local USED_IDS = {}

function Header(el)
  -- 标题里的 _ & % # 必须转义（否则 Sales_data 会触发 Missing $ inserted）
  local t = inlines_tex(el.content)
  -- 引用 id：md 里显式写的 {#id} 优先；否则标题以节号开头时按节号生成
  -- sec-x-y-z（点换横线），例如 1.2 → sec-1-2。两者都没有就不传可选参数，
  -- 输出与原来完全一致，不产生 label。
  local id = el.attr.identifier
  if id ~= nil and id ~= "" and is_auto_identifier(id, pandoc.utils.stringify(el.content)) then
    id = nil
  end
  if id == nil or id == "" then
    -- Lua 不支持把捕获组再量化（(%.%d+)+ 匹配不上），所以先取开头的
    -- “数字/点”串，再校验它确实是 x.y(.z) 的节号。
    local num = t:match("^([%d%.]+)%s")
    if num and num:match("^%d+%.%d") then
      id = "sec-" .. (num:gsub("%.+$", ""):gsub("%.", "-"))
    end
  end
  if id ~= nil and id ~= "" then
    local base, n = id, 1
    while USED_IDS[id] do
      n = n + 1
      id = base .. "-" .. n
    end
    USED_IDS[id] = true
  end
  local opt = (id and id ~= "") and ("[" .. id .. "]") or ""
  if el.level == 1 then
    return rawblock("\\myLevelTwo" .. opt .. "{" .. t .. "}")
  elseif el.level == 2 then
    return rawblock("\\myLevelThree" .. opt .. "{" .. t .. "}")
  elseif el.level == 3 then
    return rawblock("\\myLevelFour" .. opt .. "{" .. t .. "}")
  elseif el.level == 4 then
    return rawblock("\\myLevelFive" .. opt .. "{" .. t .. "}")
  elseif el.level == 5 then
    return rawblock("% [未定义层级] " .. t .. " — core.tex 只有四档小标题宏")
  end
end

-- Div：处理两类带 class 的容器。.minitoc 直接换成 \minitoc；
-- BOXES 里的提示框换成 \begin{env}{标题} ... \end{env}。
-- el.classes 是 pandoc 的 List，匹配用 includes(cls)，不要用 == 或下标比较。
function Div(el)
  if el.classes:includes("minitoc") then
    return rawblock("\\minitoc")
  end
  for _, cls in ipairs(BOX_ORDER) do
    local env = BOXES[cls]
    if env and el.classes:includes(cls) then
      -- 标题为空时也必须显式给 {}，否则环境会吃掉正文第一个 token
      -- title 缺省时 el.attributes.title 是 nil，用 "" 兜底；下面仍然拼出空参数 {}。
      -- 这个显式空参数不能省：环境定义会把紧随其后的正文第一个 token 当成标题吃掉。
      -- 有 icon 属性时在标题前插一个 height=1.2em 的图标；icon 是图片路径，
      -- 用 \detokenize 保护，避免 _ # % 破坏文件名（与 Image 的处理一致）。
      -- 标题正文是命令参数，必须走 esc_arg 转义 _ % # & $。
      local t = esc_arg(el.attributes.title or "")
      if el.attributes.icon then
        t = "\\includegraphics[height=1.2em]{\\detokenize{" .. el.attributes.icon .. "}} " .. t
      end
      -- 返回元素列表：begin、原 Div 的所有子块、end。这样 pandoc 会按顺序展开，
      -- 子块仍会各自经过对应 handler（例如里面的 CodeBlock/Str），不会丢格式。
      local out = { rawblock("\\begin{" .. env .. "}{" .. t .. "}") }
      for _, b in ipairs(el.content) do table.insert(out, b) end
      table.insert(out, rawblock("\\end{" .. env .. "}"))
      return out
    end
  end
end

-- 代码块整体作为一个 RawBlock：避免 \begin{cpp} 与代码之间被插空行（会多出空行号）
-- 代码顶格排版（原书 tex 里每行手写的 4 空格缩进已废弃）
-- el.classes[1] 是围栏代码块的语言标记（```cpp → cpp）；裸 ``` 没有 class，
-- 兜底成 shell，因为书中大多数无标记代码块都是命令行示例。
local ENV_RENAME = { python = "pythoncode" }   -- md 语言名 → LaTeX 环境名

function CodeBlock(el)
  local lang = el.classes[1]
  local env = lang and (ENV_RENAME[lang] or lang) or "shell"
  return rawblock("\\begin{" .. env .. "}\n" .. el.text .. "\n\\end{" .. env .. "}")
end

-- Code（行内代码）只分两路：含反斜杠或 { } % 时走 verb 的逐字模式，
-- 其余直接套项目的 \inlcpp{...}。判据正是会破坏 \inlcpp 参数或需要
-- 链式转义的字符；普通字符交给 \inlcpp 更符合项目里的代码字体样式。
function Code(el)  -- 行内代码
  return rawinline(code_inline(el.text))
end

-- pandoc 的紧凑列表会自动插入 latex 的 \tightlist。片段模式（build_md.sh
-- 不加 -s，没有模板）下这个命令没有定义，所以这里返回空列表把它丢掉。
-- build_md.sh 里还补了 \providecommand{\tightlist}{}，那是第二道保险。
-- pandoc 给紧凑列表插 \tightlist，片段模式下它没有定义
function RawInline(el)
  if el.format == "latex" and el.text:match("^\\tightlist%s*$") then
    return {}
  end
end

-- 命令参数里的正文要自己转义（pandoc 的 Str 转义在这里用不到）
-- esc_arg 用于“要拼进 LaTeX 命令参数里的正文”。这些字符串由下面的代码手拼，
-- 不经过 pandoc writer 的正常转义流程，所以 % # & _ $ < > 必须在这里自己处理，
-- 否则标题、加粗文字、路径里的特殊字符会直接破坏命令参数。
function esc_arg(s)
  s = s:gsub("[%%#&_%$]", "\\%0")
  s = s:gsub("<", "\\textless{}")
  s = s:gsub(">", "\\textgreater{}")
  return s
end

-- 正文里的特殊字符：
--   < > 逐个转义成 \textless{}/\textgreater{}（直接写 << 会被字体连字成 «）
--   “ ” ‘ ’ — – … 原样透传（pandoc 会改成 `` '' --- 的西文连字，中文里变成半角字形，与原文不符）
-- 为什么要逐码点拆：pandoc 的 smart 扩展会把中文引号、破折号、省略号当成
-- 西文标点，改写成 `` '' --- 之类的 TeX 连字，在中文里会变成半角字形。
-- KEEP_RAW 中的字符因此直接包成 RawInline 原样透传，不参与 writer 的 smart。
-- < > 也要单独提出来换成 \textless{}/\textgreater{}，否则 << 会被字体连字成 «。
local KEEP_RAW = {
  ["\u{201C}"] = true, ["\u{201D}"] = true, ["\u{2018}"] = true, ["\u{2019}"] = true,
  ["\u{2014}"] = true, ["\u{2013}"] = true, ["\u{2026}"] = true,
}

-- needs_split 是快速路径：绝大多数纯中文 Str 不含这些字符，直接返回 nil，
-- 避免给每个普通文本节点建表并逐码点扫描，减少整本书过滤的开销。
local function needs_split(s)
  for _, c in ipairs({ "<", ">", "\u{201C}", "\u{201D}", "\u{2018}", "\u{2019}",
                       "\u{2014}", "\u{2013}", "\u{2026}" }) do
    if s:find(c, 1, true) then return true end
  end
  return false
end

-- Str 是正文文本节点。命中特殊字符时按 utf8 码点拆成“普通文本缓冲 + RawInline”，
-- 未命中的字符先攒在 buf 里，遇到特殊字符或结尾才 flush 成 pandoc.Str。
-- 不能整串 gsub：必须让未命中的字符仍然连在一起，否则 a < b 会被拆成多个
-- Str，pandoc 可能按节点边界插入多余空格。返回元素列表就是替换原 Str。
function Str(el)
  local s = el.text
  if not needs_split(s) then return nil end
  local out, buf = {}, {}
  local function flush()
    if #buf > 0 then
      table.insert(out, pandoc.Str(table.concat(buf)))
      buf = {}
    end
  end
  for _, cp in utf8.codes(s) do
    local c = utf8.char(cp)
    if c == "<" then
      flush(); table.insert(out, rawinline("\\textless{}"))
    elseif c == ">" then
      flush(); table.insert(out, rawinline("\\textgreater{}"))
    elseif KEEP_RAW[c] then
      flush(); table.insert(out, rawinline(c))
    else
      table.insert(buf, c)
    end
  end
  flush()
  return out
end

-- 逐个子节点拼接：stringify 遇到 RawInline（Str 里已转义的 < >）会丢内容
-- inline_tex 把一个 inline 节点转成 LaTeX 片段，供 Header/Span/Emph 手拼参数。
-- 不用 pandoc.utils.stringify：它遇到 RawInline 会把内容丢掉，而 Str handler
-- 已把 < > 变成了 RawInline(\textless{} / \textgreater{})，stringify 会吞掉它们。
-- 所以 Str 走 esc_arg，RawInline 原样保留 text，其余节点才退回 stringify 再转义。
local function inline_tex(inline)
  if inline.t == "Str" then
    return esc_arg(inline.text)
  elseif inline.t == "Space" or inline.t == "SoftBreak" then
    return " "
  elseif inline.t == "RawInline" then
    return inline.text
  elseif inline.t == "Code" then
    return code_inline(inline.text)
  end
  return esc_arg(pandoc.utils.stringify(inline))
end

-- 顺序拼接所有 inline 的 LaTeX 结果，不额外插入分隔符，因为原有的
-- Space/SoftBreak 已经在 inline_tex 里被转换成单个空格。
function inlines_tex(list)
  local out = {}
  for _, i in ipairs(list) do table.insert(out, inline_tex(i)) end
  return table.concat(out)
end

-- Span：处理 pandoc 行内 span 的四种 class，语义分别是
-- bold=加粗、bolditalic=粗斜、italic=斜体、path=文件/系统路径。
-- 前三种直接换成项目的对应宏；Emph 也收敛到 \myitalic，所以 *x* 与
-- [x]{.italic} 最终走同一条命令（汉字楷体、西文真斜体）。
function Span(el)
  if el.classes:includes("pageref") then
    -- [2.3.2]{.pageref} → \pageref{sec-2-3-2}，页码交给 LaTeX 填。
    -- 非节号文本原样返回，退化成普通文字，不让转换中断。
    local s = pandoc.utils.stringify(el.content):match("^%s*(.-)%s*$")
    if s:find("%.") and not s:find("%.%.") and s:match("^%d+[%.%d]*%d$") then
      return rawinline("\\pageref{sec-" .. s:gsub("%.", "-") .. "}")
    end
    return el
  elseif el.classes:includes("bold") then
    return rawinline("\\mybold{" .. inlines_tex(el.content) .. "}")
  elseif el.classes:includes("bolditalic") then
    return rawinline("\\mybolditalic{" .. inlines_tex(el.content) .. "}")
  elseif el.classes:includes("italic") then
    return rawinline("\\myitalic{" .. inlines_tex(el.content) .. "}")
  elseif el.classes:includes("path") then
    -- path 必须逐子节点处理：pandoc 会把 \Users 这类反斜杠开头的内容解析成
    -- RawInline(latex)，直接 stringify 会丢反斜杠；同时 Str handler 已把 < >
    -- 换成 \textless{}/\textgreater{}，这里遇到这两种 RawInline 要还原成字面字符。
    -- 路径正文用 \textbackslash{} 而不是 \verb：\verb 会把整段路径变成等宽字体，
    -- 与正文中的路径排版不符；代价就是只能逐段转义，不能整段套 verb。
    -- 路径: 反斜杠用正文体的 \textbackslash 排出（不用 \verb，避免整段变等宽字体）
    -- 注意 pandoc 会把 \Users 这类解析成 RawInline(tex)，所以不能直接 stringify
    local parts = {}
    for _, i in ipairs(el.content) do
      if i.t == "Str" then
        -- 先把源文本里的反斜杠换成 \textbackslash{}，再跑 esc_arg 转义
        -- _ % # & $。顺序不能反过来：先 esc_arg 的话，它插入的转义反斜杠
        -- 会被随后的替换吃掉，dir_name 的 _ 就失去保护；esc_arg 本身不碰
        -- 反斜杠，所以“先替换源反斜杠、再 esc_arg”不会二次替换 \textbackslash{}。
        table.insert(parts, (esc_arg(i.text:gsub("\\", "\\textbackslash{}"))))
      elseif i.t == "RawInline" then
        -- Str handler 已经把 < > 变成 \textless{}/\textgreater{}，这里还原
        if i.text == "\\textgreater{}" then
          table.insert(parts, ">")
        elseif i.text == "\\textless{}" then
          table.insert(parts, "<")
        else
          -- pandoc 把 \Users 这类原样保留了反斜杠，替换成正文体的 \textbackslash
          table.insert(parts, "\\textbackslash{}" .. i.text:sub(2))
        end
      elseif i.t == "Space" or i.t == "SoftBreak" then
        table.insert(parts, " ")
      else
        table.insert(parts, pandoc.utils.stringify(i))
      end
    end
    return rawinline(table.concat(parts))
  end
  -- 没有匹配上述 class 的 Span 返回 nil，保留原节点。
end

-- 属性键先排序再拼，是为了让相同输入产出逐字节相同的 TeX：
-- Lua 的 pairs 遍历顺序不保证稳定，不排序会让 gen.tex 的 diff 出现无意义抖动。
-- \includegraphics 的可选参数写成 [k=v,k=v]，正好对应 pandoc 的 image attributes。
function Image(el)
  -- 透传所有属性: {width=...} {height=...} {scale=...} 等
  local keys = {}
  for k in pairs(el.attributes) do table.insert(keys, k) end
  table.sort(keys)
  local opt = ""
  if #keys > 0 then
    local parts = {}
    for _, k in ipairs(keys) do table.insert(parts, k .. "=" .. el.attributes[k]) end
    opt = "[" .. table.concat(parts, ",") .. "]"
  end
  -- 文件名用 \detokenize 包住，_ # % 不再需要 graphicx 宽容或手动转义；
  -- opt 里的 width/height 是 TeX 代码，保持原样。
  return rawinline("\\includegraphics" .. opt .. "{\\detokenize{" .. el.src .. "}}")
end

-- 原生 *文字* / _文字_ → 与 .italic 同一条命令（汉字排楷体，西文真斜体）
-- Strong 是原生 **x** 解析出的节点：与 Span 的 .bold 收敛到同一个 \mybold，
-- 这样 md 里写 **x** 和 [x]{.bold} 得到的排版完全一致，不必再手写 span。
function Strong(el)
  -- ***x*** 解析成 Strong[Emph[x]]：这种"粗斜"必须走 \mybolditalic，
  -- 不能拼成 \mybold{\myitalic{}}——楷体没有粗体字面，会掉回常规体、粗不起来。
  local c = el.content
  if #c == 1 then
    local only = c[1]
    if only.t == "Emph" then
      return rawinline("\\mybolditalic{" .. inlines_tex(only.content) .. "}")
    end
    -- pandoc 自底向上走：内层 Emph 通常已被换成 RawInline(\myitalic{…})，
    -- 这时要把包装拆掉，改套 \mybolditalic，否则会得到 \mybold{\myitalic{…}}
    if only.t == "RawInline" then
      local inner = only.text:match("^\\myitalic{(.*)}$")
      if inner then return rawinline("\\mybolditalic{" .. inner .. "}") end
    end
  end
  return rawinline("\\mybold{" .. inlines_tex(el.content) .. "}")
end

-- Emph 是原生 *x* 或 _x_ 解析出的节点。这里与 Span 的 .italic 用同一个宏，
-- 保证两种写法视觉一致：汉字由 \myitalic 排成楷体，西文仍是真斜体。
function Emph(el)
  return rawinline("\\myitalic{" .. inlines_tex(el.content) .. "}")
end

-- 表格输出：书稿里的 pipe table 由这里自己生成 longtable，而不是交给 pandoc 默认 writer。
-- 原因：原书（p30 表2.1、p37 表2.2）的表题是"表格内部的第一行"——排在第一条横线之下、
-- 表头之上，居中加粗、跨所有列；pandoc 的默认 longtable 只在表外放 caption，做不到这个位置。
-- 输出结构与原书一致：四条横线 = \toprule / \midrule（表题下）/ \midrule（表头下）/ \bottomrule。
local ALIGN = { AlignLeft = "l", AlignRight = "r", AlignCenter = "c", AlignDefault = "l" }

-- cell_tex：把单元格的 Blocks 转成 LaTeX；colspan>1 时套 \multicolumn。
local function cell_tex(cell)
  local parts = {}
  for _, blk in ipairs(cell.contents) do
    if blk.t == "Plain" or blk.t == "Para" then
      table.insert(parts, inlines_tex(blk.content))
    else
      table.insert(parts, pandoc.utils.stringify(blk))
    end
  end
  local s = table.concat(parts, " ")
  local span = cell.colspan or 1
  if span > 1 then
    return "\\multicolumn{" .. span .. "}{c}{" .. s .. "}"
  end
  return s
end

-- row_tex：一行单元格拼成 "a & b & c \\"。
local function row_tex(row)
  local cells = {}
  for i, cell in ipairs(row.cells) do cells[i] = cell_tex(cell) end
  return table.concat(cells, " & ") .. " \\\\"
end

-- header_rows(tbl)：表头行，丢掉全空的那一行。
-- md 里用 "| | | |" 这种空表头占位的表（如表2.3 关键字表）不算有表头，
-- 全空的表头行要丢掉，否则会多出一条空白行加一条 \midrule。
local function header_rows(tbl)
  local rows = {}
  for _, row in ipairs(tbl.head.rows) do
    local empty = true
    for _, cell in ipairs(row.cells) do
      if pandoc.utils.stringify(cell.contents) ~= "" then empty = false; break end
    end
    if not empty then table.insert(rows, row) end
  end
  return rows
end

-- ---- 面板表：一个表题、多个子表（原书 p37 表2.2 就是这种排版）----
-- 原书那处不是三张并列的表，而是一个表框里排三块：块1 横跨全宽，块2/块3 左右并排；
-- 框内一条横线都没有（只有表题带上下两条和组底一条），块与块之间靠留白分开。
-- md 写法（扁平的，不嵌套——嵌套 fenced div 会让内层先被 Blocks 渲染掉）：
--   ::: {.panel title="字符和字符串字面值"}   ← 独占一行
--   | 前缀 | 含义 | 类型 |
--   | :--- | :--- | :--- |
--   ...
--   :::
--   ::: {.panel title="整型字面值" group="row"}   ← 同 group 的连续面板左右并排
--   ...
--   :::
--   ::: {.panel title="浮点型字面值" group="row"}
--   ...
--   :::
-- 表题仍写成表格前的一个段落（"表 2.2：…"），由 Blocks 接到整组头上。

-- RENDERED_TABLES：Table 渲染时按序号登记的原始 Table 元素。
-- pandoc 自底向上遍历，面板里的 Table 一定先被 Blocks 换成 longtable 的 RawBlock；
-- 等外层看到 .panel Div 时手里只剩 RawBlock，只能靠 RawBlock 开头的 %pandoc-table-N
-- 注释把原始 Table 取回来，重新排成面板用的 tabular*。
local RENDERED_TABLES = {}

-- panel_tabular_tex：把一个表格渲染成面板的 tabular*；\extracolsep{\fill} 让列撑满可用宽度。
-- 面板内不画线，表头行直接排在数据上方（与原书一致）。
local function panel_tabular_tex(tbl, title)
  local spec = {}
  for i, cs in ipairs(tbl.colspecs) do spec[i] = ALIGN[tostring(cs[1])] or "l" end
  local out = {}
  table.insert(out, "\\begin{tabular*}{\\linewidth}{@{\\extracolsep{\\fill}}" ..
    table.concat(spec, " ") .. "@{}}")
  if title and title ~= "" then
    table.insert(out, "\\multicolumn{" .. #tbl.colspecs .. "}{c}{\\mybold{" .. esc_arg(title) .. "}}\\\\")
  end
  for _, row in ipairs(header_rows(tbl)) do table.insert(out, row_tex(row)) end
  for _, body in ipairs(tbl.bodies) do
    for _, row in ipairs(body.body) do table.insert(out, row_tex(row)) end
  end
  table.insert(out, "\\end{tabular*}")
  return table.concat(out, "\n")
end

-- has_class：判 Div 的 class（pandoc 3 的 List 有 includes，这里手写以免版本差异）。
local function has_class(el, name)
  for _, c in ipairs(el.classes) do if c == name then return true end end
  return false
end

-- is_panel：这一个块是不是面板（.panel Div）。
local function is_panel(b)
  return b.t == "Div" and has_class(b, "panel")
end

-- panel_table：从 .panel 的内容里取回原始 Table（靠 %pandoc-table-N 标记查登记表）。
local function panel_table(div)
  for _, blk in ipairs(div.content) do
    if blk.t == "RawBlock" then
      local n = blk.text:match("^%%pandoc%-table%-(%d+)")
      if n then return RENDERED_TABLES[tonumber(n)] end
    end
  end
  return nil
end

-- panel_tex：一个 .panel Div → 定宽 minipage；width 传 \linewidth 表示独占一行。
local function panel_tex(div, width)
  local tbl = panel_table(div)
  if not tbl then return nil end
  -- \vspace{0pt}：minipage[t] 按"首行基线"对齐，首个元素是 tabular 时两组面板的
  -- 顶边会错开（实测差 8.6pt）；先插一个零高行，让顶边真正对齐。
  return "\\noindent\\begin{minipage}[t]{" .. width .. "}\\vspace{0pt}\\centering\n" ..
    panel_tabular_tex(tbl, div.attributes["title"]) .. "\n\\end{minipage}"
end

-- table_group_tex(cap, panels)：表题带 + 若干面板 + 组底线，合成一个整体。
-- 连续且 group 属性相同的面板左右并排（各 0.46\linewidth，留 ~8% 栏沟），否则独占一行。
-- 组底线用 0.5pt 的 \rule 画满版心，这样三块面板共用一条底线，与原书"一个表框"的观感一致。
local function table_group_tex(cap, panels)
  local out = { "\\par\\vspace*{\\TableSpaceAbove}" }
  if cap then
    table.insert(out, "\\noindent\\begin{tabular*}{\\linewidth}{@{\\extracolsep{\\fill}}c@{}}\\toprule")
    table.insert(out, "\\myTableCaptionText{" .. esc_arg(cap) .. "}\\\\\\midrule")
    table.insert(out, "\\end{tabular*}")
    table.insert(out, "\\par\\vspace*{5pt}")
  end
  local i = 1
  while i <= #panels do
    local grp = panels[i].attributes["group"]
    local row, j = { panels[i] }, i + 1
    if grp and grp ~= "" then
      while j <= #panels and panels[j].attributes["group"] == grp do
        table.insert(row, panels[j]); j = j + 1
      end
    end
    local width = (#row > 1) and "0.46\\linewidth" or "\\linewidth"
    local parts = {}
    for _, panel in ipairs(row) do
      local tex = panel_tex(panel, width)
      if tex then table.insert(parts, tex) end
    end
    if #parts > 0 then
      table.insert(out, table.concat(parts, "\\hfill") .. "\\par\\vspace*{4pt}")
    end
    i = j
  end
  table.insert(out, "\\vspace*{1pt}\\noindent\\rule{\\linewidth}{0.5pt}\\par")
  return table.concat(out, "\n")
end

-- table_tex(tbl, cap)：cap 为表题文字（无表题传 nil）。
-- 用 longtable 而不是 tabular，是为了让长表格能跨页；\endhead/\endlastfoot 让跨页后的续表
-- 重复表头并保留上下边线。
-- 估算一格文字的显示宽度：CJK 占 2 个单位，其余 1 个；用于判断表格会不会超出版心。
local function vis_width(s)
  local n = 0
  for _, cp in utf8.codes(s) do
    n = n + ((cp >= 0x2E80) and 2 or 1)
  end
  return n
end

-- 格子里有没有行内代码（\inlcpp）；等宽字体比同字符数的正文宽得多，估算时要放大
-- 注意：全局 Inlines 过滤器已经把 Code 换成 RawInline「\inlcpp{...}」，
-- 走到这里时格子里通常已经没有 Code 了，必须两种都认，否则宽度全按正文算。
local function cell_parts(cell)
  local text, codelen = {}, 0
  for _, blk in ipairs(cell.contents) do
    if blk.t == "Plain" or blk.t == "Para" then
      for _, inl in ipairs(blk.content) do
        if inl.t == "Code" then
          text[#text + 1] = inl.text
          codelen = math.max(codelen, #inl.text)
        elseif inl.t == "RawInline" then
          local inner = inl.text:match("^\\inlcpp{(.*)}$")
          if not inner then
            -- 含花括号的代码退化成 \verb|...|（不能放进 \inlcpp 的参数），
            -- 宽度估算同样要把它当代码，否则含 { 的那列会被算窄、表格溢出
            inner = inl.text:match("^\\verb|(.*)|$") or inl.text:match("^\\verb.(.*).$")
          end
          if inner then
            text[#text + 1] = inner
            codelen = math.max(codelen, #inner)
          else
            text[#text + 1] = inl.text
          end
        else
          text[#text + 1] = pandoc.utils.stringify(inl)
        end
      end
    end
  end
  return table.concat(text), codelen
end

-- 每列的最大显示宽度 + 该列最长的行内代码长度；表头也算进去
local function col_widths(tbl)
  local w, cmax = {}, {}
  local function scan(rows)
    for _, row in ipairs(rows) do
      for i, cell in ipairs(row.cells) do
        local txt, clen = cell_parts(cell)
        local tw = vis_width(txt)
        if clen > 0 then
          tw = tw * 2.6                                 -- 等宽字体逐字更宽
          cmax[i] = math.max(cmax[i] or 0, clen)
        end
        w[i] = math.max(w[i] or 0, tw)
      end
    end
  end
  scan(tbl.head.rows)
  for _, body in ipairs(tbl.bodies) do scan(body.body) end
  return w, cmax
end

local function table_tex(tbl, cap)
  local ncol = #tbl.colspecs
  local spec = {}
  for i, cs in ipairs(tbl.colspecs) do
    spec[i] = ALIGN[tostring(cs[1])] or "l"
  end
  -- 自然宽度会超出版心时，改成按内容比例分配宽度的 p{} 列（允许换行）。
  -- 阈值 76 个单位 ≈ 本书正文字体下一行的容量；没超的表保持原来的自然宽度，
  -- 因为"列宽撑满版心居中"是本书既定的表格样式。
  local w, cmax = col_widths(tbl)
  local total, sumw = 0, 0
  for i = 1, ncol do sumw = sumw + (w[i] or 0) end
  total = sumw + 3 * (ncol - 1)
  if total > 76 and sumw > 0 then
    local fr = {}
    local sumf = 0
    for i = 1, ncol do
      fr[i] = math.max(0.18, (w[i] or 1) / sumw)
      -- 代码列还要留够放最长那一段代码的宽度：等宽 0.6em/字，版心约 41em 宽
      if cmax[i] and cmax[i] > 0 then
        fr[i] = math.max(fr[i], math.min(0.62, cmax[i] * 0.017 + 0.035))
      end
      sumf = sumf + fr[i]
    end
    for i = 1, ncol do
      local frac = fr[i] / sumf          -- 夹最小值后重新归一化，保证总和 = 1
      spec[i] = string.format(
        ">{\\raggedright\\arraybackslash}p{\\dimexpr %.3f\\linewidth-2\\tabcolsep\\relax}",
        frac)
    end
  end
  local out = {}
  table.insert(out, "\\par\\vspace*{\\TableSpaceAbove}")
  table.insert(out, "\\begin{longtable}[]{@{}" .. table.concat(spec) .. "@{}}")
  table.insert(out, "\\toprule\\noalign{}")
  if cap then
    -- 表题行：列数与表一致，样式在 core.tex 的 \myTableCaptionRow 里
    -- 表题行：\multicolumn 必须直接写在这里，不能包进宏（会被判 Misplaced \omit）
    table.insert(out, "\\multicolumn{" .. ncol .. "}{c}{\\myTableCaptionText{" ..
      esc_arg(cap) .. "}}\\\\")
    table.insert(out, "\\midrule\\noalign{}")
  end
  local hrows = header_rows(tbl)
  for _, row in ipairs(hrows) do table.insert(out, row_tex(row)) end
  if #hrows > 0 then table.insert(out, "\\midrule\\noalign{}") end
  table.insert(out, "\\endhead")
  table.insert(out, "\\bottomrule\\noalign{}")
  table.insert(out, "\\endlastfoot")
  for _, body in ipairs(tbl.bodies) do
    for _, row in ipairs(body.body) do table.insert(out, row_tex(row)) end
  end
  table.insert(out, "\\end{longtable}")
  return table.concat(out, "\n")
end

-- Blocks：逐块扫描，做三件事：
--   1) 认表题：段落以 "表 N.N：…" 开头且紧跟着表格 → 该段落当表题，塞进表格内部第一行
--      （正文里那种 "表 2.1 列出了……" 没有冒号，不会被误认）。
--   2) 表格一律用上面的 table_tex 生成，保证有无表题的表结构一致。
--   3) 面板表（.panel / .panels）交给 table_group_tex：表题 + 若干面板 + 一条组底线。
function Blocks(el)
  local out = pandoc.Blocks({})
  local i = 1
  while i <= #el do
    local b = el[i]
    local nxt = el[i + 1]
    local cap = nil
    -- 表题段落后面跟表格或面板组，都算"带表题的表"
    if b.t == "Para" and nxt and (nxt.t == "Table" or is_panel(nxt)) then
      local txt = pandoc.utils.stringify(b.content)
      if txt:match("^表%s*%d+[%.%-–]%d+%s*[:：]") then cap = txt end
    end

    -- 连续的面板块（.panel / .panels）合成一组，共用一个表题和一条组底线
    local panel_start = nil
    if cap and is_panel(nxt) then panel_start = i + 1
    elseif is_panel(b) then panel_start = i
    end

    if panel_start then
      local group = {}
      local j = panel_start
      while j <= #el and is_panel(el[j]) do
        table.insert(group, el[j]); j = j + 1
      end
      local ok, tex = pcall(table_group_tex, cap, group)
      if ok then
        table.insert(out, rawblock(tex)); i = j
      else
        table.insert(out, b); i = i + 1
      end
    elseif b.t == "Table" then
      local ok, tex = pcall(table_tex, b, cap)
      if ok then
        -- 登记原始 Table 并打序号标记：外层若发现这属于某个 .panel，会按序号取回重排。
        local n = #RENDERED_TABLES + 1
        RENDERED_TABLES[n] = b
        table.insert(out, rawblock("%pandoc-table-" .. n .. "\n" .. tex))
        i = i + 1
      else
        table.insert(out, b); i = i + 1
      end
    elseif cap then
      -- 表题段落 + 表格合并成一个块
      local ok, tex = pcall(table_tex, nxt, cap)
      if ok then
        table.insert(out, rawblock(tex))
        i = i + 2
      else
        table.insert(out, b); i = i + 1
      end
    else
      table.insert(out, b); i = i + 1
    end
  end
  return out
end
