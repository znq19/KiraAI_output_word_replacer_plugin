"""输出改写器（Output Rewriter）for KiraAI.

本插件只做两件事，但都发生在**模型响应写入历史之前**：

1. 词面替换：把bot输出里的词换成另一个词（例如 星月 → 星师傅）。
   因为改的是 ``resp.text_response``，所以发送内容、会话记忆、出站归档
   三处完全一致 —— 模型下一轮读到的历史也是替换后的。

2. 无意义回复过滤（默认关闭）：整条回复只有「罐头话术」时不发送。
   过滤后往历史里写什么由 ``filter_placeholder`` 决定：
     * 自定义标签（默认 ``<retry/>``）：不发送，也不会被 z/S 聊天插件判成
       「AI 空消息」，因此一般不会被判成沉默轮；
     * ``<msg/>``：框架原生沉默；
     * 空内容：历史里什么都不留（个别渠道不接受空消息，请谨慎）。

设计约束（都是踩过的坑）：

* 只替换**文本节点**，绝不碰标签名与属性；代码围栏内不替换。
* 单遍替换（所有规则合成一个正则），因此 ``A→B`` 与 ``B→C`` 不会链式连改，
  也不会出现 ``\\1`` 这种替换模板注入。
* 部分命中时**整块删除** ``<msg>…</msg>``，绝不把块清空成 ``<msg></msg>``：
  框架的 ``add_message_ids`` 按 ``<msg>`` 下标贴 message_id，块数一变就会
  让后面所有消息的 id 错位。
* acc 提速器会「边写边发」，所以这里同时包一层它的 ``emit`` 并同步已发台账，
  保证替换后的文本不会被当成「没发过」而重复投递。
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import unicodedata
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from core.adapter.capabilities import IMCapability
from core.chat.message_elements import Forward, Text
from core.chat.message_utils import KiraMessageBatchEvent, KiraMessageEvent, MessageChain
from core.plugin import BasePlugin, EventType, Priority, logger, on
from core.provider import LLMResponse

PLUGIN_ID = "output_word_replacer"
ACC_PLUGIN_ID = "kira_accelerator"

# 默认「重试」标签：未注册的根级标签，框架会静默忽略（不发送），
# 但它在历史里是非空的，模型能看出这一轮出了状况。
TOOL_NAME = "replacer_manage"
TOOL_DESC = (
    "管理输出改写器的两项配置：替换项（原词/候选）与防误伤项（原词/形状）。"
    "替换项的候选留空（列表里的「原词/」）表示把该词删掉；"
    "防误伤项的形状命中时这一处不替换，形状里的 * 是一个汉字/字母/数字，"
    "** 是两个，_ 是一个任意非空白字符（标点/emoji 也算），形状必须包含原词，"
    "例如 我认/我认*、我认/我认_。"
    "默认 bot 只能改自己添加的项；配置里的项需要白名单用户在场或开启全量编辑。"
)
TOOL_PARAMS = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["list", "add", "update", "delete"],
                   "description": "list 查看/搜索；add 新增项；update 改某一项的候选；delete 删除某一项"},
        "target": {"type": "string", "enum": ["rule", "exempt"],
                   "description": "rule 操作替换项（默认）；exempt 操作防误伤项。exempt 时不支持 update，改形状请先 delete 再 add"},
        "items": {
            "type": "array",
            "description": "要操作的项，最多 50 个",
            "items": {
                "type": "object",
                "properties": {
                    "old": {"type": "string", "description": "原词（空格也算内容）"},
                    "replacement": {"type": "string",
                                    "description": "rule 时是候选（空字符串＝删除该词，显示为「原词/」）；exempt 时是形状，如 我认* 或 *我认*"},
                    "new_replacement": {"type": "string", "description": "update 时：改成这个新候选"},
                },
                "required": ["old", "replacement"],
            },
        },
        "query": {"type": "string", "description": "list 时按原词或候选搜索"},
        "limit": {"type": "integer", "description": "list 返回条数，默认 20，最大 100"},
    },
    "required": ["action"],
}

DEFAULT_COMMAND_PREFIXES = ["/rep", "/仇恨之书"]
DEFAULT_MESSAGES = {
    "msg_permission_denied": "你没有权限使用这个命令。",
    "msg_added": "已添加。",
    "msg_updated": "已修改。",
    "msg_deleted": "已删除。",
    "msg_exists": "这条替换已经存在。",
    "msg_not_found": "没有找到「{old}/{option}」这一项。",
    "msg_no_candidate": "请指定候选：{prefix} add 原词/候选",
    "msg_reset_confirm": "这会清空 bot 添加的项；确认请发 {prefix} reset confirm",
    "msg_reset_done": "bot 添加的项已清空。",
    "msg_list_title": "替换规则（共 {count} 条）",
    "msg_exempt_title": "防误伤（共 {count} 条）；形状命中时这一处不替换",
    "msg_exempt_added": "已添加防误伤项。",
    "msg_exempt_deleted": "已删除防误伤项。",
    "msg_exempt_invalid": ("「{old}/{option}」不是合法形状：形状里必须包含原词，且只能出现一次；"
                           "原词自身含 * 或 _ 时，原词和形状里都要用 \\* / \\_ 写成字面量。"),
    "msg_help": (
        "用法：\n"
        "{prefix} list [关键词]\n"
        "{prefix} add 原词/候选        例：星月/星师傅\n"
        "{prefix} add 原词/            例：星月/（把该词删掉）\n"
        "{prefix} del 原词/候选        例：星月/星师傅\n"
        "{prefix} ex 原词/形状         例：我认/我认*（带字就不删）\n"
        "{prefix} unex 原词/形状       例：我认/我认*\n"
        "{prefix} reset confirm\n"
        "（/仇恨之书 同样可用）"
    ),
}
MAX_ITEMS_PER_CALL = 50

DEFAULT_PLACEHOLDER_TAG = "retry"
# 与已注册根标签撞名时的退路（本插件自己的前缀）。
FALLBACK_PLACEHOLDER_TAG = "owr_retry"

DEFAULT_FILTER_PATTERNS = [
    "Sorry, I haven't learned how to answer this question yet and cannot provide relevant information at this time.",
    "作为一个人工智能语言模型，我还没学习如何回答这个问题，您可以向我问一些其它的问题，我会尽力帮您解决的。",
    "The prompt could not be submitted. The prompt contains sensitive words that violate Google's "
    "[Generative AI Prohibited Use policy](https://policies.google.com/terms/generative-ai/use-policy). "
    "Try rephrasing the prompt. If you think this was an error, "
    "[send feedback](https://aistudio.google.com/docs/troubleshooting).",
]

# 标签切分用线性扫描（str.find），不要用 `<[^>]*>` 正则：
# 模型退化时可能吐出几万个没有闭合的 `<`，正则在每个位置都扫到结尾，
# 复杂度 O(n²)（实测 50KB 要 1.4 秒，足以卡住事件循环）。
def _iter_tag_spans(text: str):
    pos = 0
    length = len(text)
    while pos < length:
        start = text.find("<", pos)
        if start < 0:
            return
        # 找标签结束的 '>'，但要跳过**引号内**的 '>'：
        # `<img path="a>b.png"/>` 里的 > 不是标签结束符。
        # 旧实现直接 find(">")，会把这里劈成 `<img path="a>` + 正文 `b.png"/>`，
        # 后者落进标签栈（栈顶不是 text）⇒ 同一 <text> 里后续的正文**全部漏改**，
        # 用户规则静默失效（比越界改写更隐蔽）。
        j = start + 1
        quote = ""
        while j < length:
            ch = text[j]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in ("\"", "'"):
                quote = ch
            elif ch == ">":
                break
            j += 1
        if j >= length:
            return                      # 没有闭合的 '>'：后面全当正文，交给调用方
        yield start, j + 1
        pos = j + 1


def _drop_invisible(text: str) -> str:
    """去掉零宽/格式控制符（Cf 类），保留换行与制表（Cc 里的 \n \t 另有用途）。"""
    if text.isascii() and not any(c in text for c in "\ufeff"):
        return text
    return "".join(ch for ch in text
                   if unicodedata.category(ch) != "Cf")


def _is_visually_blank(text: str) -> bool:
    """空白、零宽字符、BOM 之类都算“看不见”。

    ``str.strip()`` 不认为 ``\u200b``（零宽空格）是空白，所以删完词只剩一个
    零宽字符时，旧判定会认为“还有内容”⇒ 发出一条视觉上完全空的消息。
    """
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc"):          # 格式控制符 / 控制符（含零宽、BOM、换行）
            continue
        if ch.isspace():                 # Zs / Zl / Zp / 制表
            continue
        return False
    return True


def _strip_tags(text: str) -> str:
    out = []
    pos = 0
    for start, end in _iter_tag_spans(text):
        out.append(text[pos:start])
        pos = end
    out.append(text[pos:])
    return "".join(out)

# <msg> 扫描：开口（含自闭合）与任意定界符
_MSG_OPEN_RE = re.compile(r"<msg(?:\s[^>]*?)?(/?)>")
_MSG_ANY_RE = re.compile(r"<msg(?:\s[^>]*?)?(/?)>|</msg\s*>")

# 规则分隔符
_RULE_ARROWS = ("=>", "→")

# 标签名合法性
_TAG_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def _unescape_rule(text: str) -> str:
    """解析规则里的转义：``\\/`` ``\\\\`` ``\\s`` ``\\*`` ``\\_`` ``\\?``。

    ``\\*`` ``\\_`` ``\\?`` 是「把通配符写成字面量」的写法。原词侧和替换值侧
    共用同一套，所以「要删掉含下划线的词」直接写 ``a\\_b/c`` 即可，两边语义
    一致；不写反斜杠时它们保持原样，不影响已有规则。
    """
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in "/\\*_?":
                out.append(nxt)
                i += 2
                continue
            if nxt == "s":
                out.append(" ")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


MAX_OUTPUT_CHARS = 256 * 1024
MAX_RULES = 500
MAX_FILTERS = 200
MAX_REGEX_LEN = 500
# 正则匹配的长度上限。真正的第一道防线是**静态拒绝高危形态**（见
# _risky_regex_reason）：实测 16 种经典 ReDoS 写法全部被拒，最坏耗时 0ms。
# 这里只是第二道保险 —— 万一有漏网的形态，短文本也炸不起来。
# 取值依据：真实罐头文本归一化后 110~317 字符（英文拒绝模板 / Google 拦截页），
# 所以不能压得太狠，否则正常用户的正则整句匹配会直接失效。
MAX_REGEX_TEXT = 400

# 高危正则形态：嵌套量词 / 重复分支 / 可选嵌套量词。
# 这些是 (a+)+、(\w+\s*)+、(a|a)*、(a?)+ 这类指数回溯的典型写法。
# 注意：`(?:` 非捕获分组的匹配写在下面各条里，不要把「可选的 :」写成
# `\(\?:?` —— 那个是「字面 ( 后跟字面 ?」，一个都匹配不上（曾经的 bug）。

_RISKY_REGEX_PATTERNS = (
    (re.compile(r"\([^()]*[+*]\)[+*]"), "分组内量词又整体加量词"),
    (re.compile(r"\([^()]*[+*]\)\{"), "分组内量词 + 外层重复次数"),
    (re.compile(r"\((\w)\|\1\)[+*]"), "分组内是重复的同一分支"),
    (re.compile(r"\([^()]*\?[^()]*\)[+*]"), "分组内含可选却又整体加量词"),
)

# 分支前缀重叠：(a|aa)+ / (x|xy)* / (?:a|aa)+ —— 匹配失败时回溯路径按 1.6^n 增长，
# 实测 32 字符 415ms、40 字符约 50s。这里静态抓不出来（要解析分支内容），
# 所以交给 MAX_REGEX_TEXT=24 的长度上限兜底。
_BRANCH_GROUP_RE = re.compile(r"\((?:\?:)?([^()|]*\|[^()]*)\)([+*])")


def _has_overlapping_branches(pattern: str) -> bool:
    """``(a|aa)+`` 这类「一个分支是另一个的前缀」的写法会指数回溯。

    ``([a-z]|[a-z][0-9])+`` 虽然是前缀关系但属于**正常写法**（字符类各不相同，
    实际只有一条路能匹配），所以含字符类的分支一律不算重叠。
    """
    for m in _BRANCH_GROUP_RE.finditer(pattern):
        inner, quant = m.group(1), m.group(2)
        if quant not in ("+", "*"):
            continue
        branches = inner.split("|")
        if any("[" in b for b in branches):
            continue                     # 字符类分支：判定过于保守，放过
        for i, a in enumerate(branches):
            for j, b in enumerate(branches):
                if i != j and a and b.startswith(a):
                    return True
    return False


def _risky_regex_reason(pattern: str) -> str:
    """粗判这条正则是否会灾难性回溯；返回原因，安全则返回空串。

    保守判定：宁可拒绝一条其实没问题的复杂正则（用户会看到告警），
    也不能让它把事件循环卡住几十秒。
    """
    for rx, reason in _RISKY_REGEX_PATTERNS:
        try:
            if rx.search(pattern):
                return reason
        except Exception:                                  # noqa: BLE001
            continue
    try:
        if _has_overlapping_branches(pattern):
            return "分支之间存在前缀重叠（如 (a|aa)+）"
    except Exception:                                      # noqa: BLE001
        pass
    # 相邻的量词组：(a+)(a+)+ —— 两条路径能切同一段文本，同样指数回溯
    try:
        if re.search(r"\)[+*]?\(", pattern) and re.search(
                r"\([^()]*[+*][^()]*\)[^()]*\([^()]*[+*][^()]*\)[+*]", pattern):
            return "相邻量词组（如 (a+)(a+)+）"
    except Exception:                                      # noqa: BLE001
        pass
    # 嵌套分组量词：((a)+)+ / ((a*))*
    try:
        if re.search(r"\([^()]*\([^()]*\)[^()]*[+*]\)[+*]", pattern) \
                or re.search(r"\(\s*\([^()]*\)\s*[+*]\s*\)[+*]", pattern):
            return "嵌套分组的量词（如 ((a)+)+）"
    except Exception:                                      # noqa: BLE001
        pass
    return ""

# ================= 防误伤（豁免）形状语言 =================
#
# 形状 = 一段「原词前后各可带通配」的模板：``我认*``、``*我认``、``*我认*``、``我认同``。
# 规则 ``我认/`` 命中某处时，只要该处**同时**符合某条豁免形状，这一处就保持原样。
#
# 通配符（只认半角）：
#   ``*``    一个「字」= ``ch.isalnum()``，按**字簇**吃（``👨‍👩‍👧`` / ``e``+组合符 都算 1 个）
#   ``**``   两个字，最多 MAX_SHAPE_STARS 个
#   ``_``    一个任意**非空白**字符（标点、符号、emoji 都算）
#   ``\*`` ``\_`` ``\\`` ``\/`` ``\s``   字面量（``\s`` = 一个空格）
#
# 为什么用 ``_`` 而不用 ``?``：
#   · 中文输入法会把半角 ``?`` 自动转成全角 ``？``，而全角一律当字面
#     ⇒ 用户照着文档敲，实际得到另一条规则，**静默不生效**。``_`` 没有全角形态，
#       中文输入法也不会自动替换，不存在这个坑。
#   · ``?`` 在中文正文里本来就常见（问句），规则里出现它会读不出哪一个是通配。
#   · ``_`` 的视觉隐喻是「填空横线 = 这里有一个字」，且 SQL ``LIKE`` 里 ``_``
#     就是「一个任意字符」的行业惯例。
#   把 ``_`` 让给通配后，``?`` 与 ``？`` 都退回**字面量**，用户不必再管自己敲的是
#   哪个——「放过『我认?』」直接写 ``我认/我认?``。
#
# ``*`` 为什么不算 emoji：``我认😀`` 里 ``😀`` 是句尾表情，删掉「我认」留下表情
# 才是对的；想让表情也算一个字，用 ``_``。

MAX_SHAPE_STARS = 8


def _is_shape_word(ch: str) -> bool:
    """一个「字」：字母/数字/汉字/假名/谚文。emoji、标点、空白都不算。"""
    return ch.isalnum()


# 不用空格分词的书写系统（汉 / 假名 / 谚文）。在这类文字里，「前一个字紧挨着」
# 通常意味着**上一个词**，而不是同一个词的一部分：
#   「这局我认」= 这局 + 我认    ← 「局」属于上一个词，不能据此判断「我认」被粘连
# 反过来，拉丁文这类**用空格分词**的文字里，字母紧挨着往往就是同一个词：
#   「bobcat」= bob + cat        ← 前面的 b 说明 cat 被粘连，应当拦下
_CJK_RANGES = (
    (0x3040, 0x30FF),   # 平假名 / 片假名
    (0x3400, 0x4DBF),   # 汉字扩展 A
    (0x4E00, 0x9FFF),   # 汉字基本区
    (0xF900, 0xFAFF),   # 兼容汉字
    (0xAC00, 0xD7AF),   # 谚文音节
    (0x1100, 0x11FF),   # 谚文字母
    (0x20000, 0x2FA1F), # 汉字扩展 B~F
)


def _is_cjk(ch: str) -> bool:
    """这个字符是否属于「不用空格分词」的文字（汉字/假名/谚文）。"""
    if not ch:
        return False
    code = ord(ch)
    if code < 0x1100:
        return False                     # ASCII / 拉丁扩展：最常见的分支，先短路
    for lo, hi in _CJK_RANGES:
        if lo <= code <= hi:
            return True
    return False


def _prev_cluster(text: str, i: int) -> int:
    """返回**结束于 i** 的那个字簇的起始下标；没有可回退的簇时返回 i。"""
    j = i - 1
    if j < 0:
        return i

    def _is_mark(ch: str) -> bool:
        return unicodedata.category(ch) in ("Mn", "Me", "Sk") or ch in ("\ufe0f", "\ufe0e")

    while j >= 0 and _is_mark(text[j]):
        j -= 1
    # ZWJ 家族（👨‍👩‍👧 = base ZWJ base ZWJ base）：不能只回退一个 base，
    # 必须成对跳（ZWJ + 前一个 base），否则会把一个家庭表情切成两半。
    while j - 1 >= 0 and text[j - 1] == "\u200d":
        j -= 2
        while j >= 0 and _is_mark(text[j]):
            j -= 1
    return j if j >= 0 else i


def _eat_cluster(text: str, i: int) -> int:
    """从 i 起吃掉一个「字簇」，返回新位置。

    组合字符（``é`` 拆成 ``e`` + U+0301）、变体选择符、肤色修饰、ZWJ 家族
    都必须算**一个**字，否则会只吃半个字，留下看不见的残渣。
    """
    n = len(text)
    if i >= n or not _is_shape_word(text[i]):
        return i
    i += 1
    while i < n:
        ch = text[i]
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me", "Sk") or ch in ("\ufe0f", "\ufe0e"):
            i += 1
            continue
        if ch == "\u200d" and i + 1 < n:      # ZWJ：连同下一个基字符一起
            i += 2
            continue
        break
    return i


# 形状里的转义表（右侧原文**不**做 unescape，必须在这里一次性翻译干净）
_SHAPE_ESCAPES = {
    "s": " ",
    "n": "\n",
    "t": "\t",
    "*": "*",
    "_": "_",
    "?": "?",          # 兼容旧写法：\? 仍表示字面问号
    "\\": "\\",
    "/": "/",
}


def _tokenize_shape(seg: str) -> list[tuple[str, Any]]:
    """把形状片段拆成 ``('lit', 文本)`` / ``('char', n)`` / ``('any', n)``。

    形状保留的是用户**原始写法**（``我认\\s`` 就是反斜杠 + s），所以转义必须在
    这里翻译：``\\s`` → 空格、``\\*`` → 字面星号、``\\?`` → 字面问号。
    未列出的 ``\\x`` 一律退化为字面 x（与替换规则的既定行为一致）。
    """
    tokens: list[tuple[str, Any]] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            tokens.append(("lit", "".join(buf)))
            buf.clear()

    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "\\" and i + 1 < n:
            buf.append(_SHAPE_ESCAPES.get(seg[i + 1], seg[i + 1]))
            i += 2
            continue
        if ch == "*":
            run = 1
            while i + run < n and seg[i + run] == "*":
                run += 1
            flush()
            tokens.append(("char", min(run, MAX_SHAPE_STARS)))
            i += run
            continue
        if ch == "_":
            flush()
            tokens.append(("any", 1))
            i += 1
            continue
        buf.append(ch)
        i += 1
    flush()
    return tokens


def _self_check_shape(old: str, shape: str) -> tuple[list[tuple[str, Any]], list[tuple[str, Any]]] | None:
    """把形状按「原词」切成 (前缀 token, 后缀 token)；不合法返回 None。

    合法条件：原词必须**完整地**出现在**唯一一个**字面 token 里。
    ``我*认``（被通配打断）、``我认我认*``（出现两次）都属于歧义写法，直接拒绝。

    原词自身含 ``*`` / ``_``（例如要处理 ``a_b`` 这个变量名）时**可以**写形状，
    只要在形状里把那个字符转义成字面量：``旧词`` 用 ``\\_`` / ``\\*`` 写进形状，
    锚定在「已翻译成字面量」的 token 上就不会漂移。
    """
    literal_old = _unescape_rule(old)
    if not literal_old:
        return None
    tokens = _tokenize_shape(shape)
    hit: tuple[int, int] | None = None
    for idx, (kind, value) in enumerate(tokens):
        if kind != "lit":
            continue
        pos = value.find(literal_old)
        if pos < 0:
            continue
        if hit is not None or value.find(literal_old, pos + 1) >= 0:
            return None                      # 出现不止一次（跨 token 或在同一段里）
        hit = (idx, pos)
    if hit is None:
        return None

    idx, pos = hit
    literal = tokens[idx][1]
    prefix: list[tuple[str, Any]] = list(tokens[:idx])
    suffix: list[tuple[str, Any]] = []
    if pos:
        prefix.append(("lit", literal[:pos]))
    tail = literal[pos + len(literal_old):]
    if tail:
        suffix.append(("lit", tail))
    suffix.extend(tokens[idx + 1:])
    return prefix, suffix


def _match_shape_forward(tokens: list[tuple[str, Any]], text: str, i: int) -> int | None:
    """从 i 往后匹配 token 序列，成功返回结束位置，失败返回 None。

    最常见形状是「原词 + 一个 ``*``」，所以单个 ``char`` 有一个内联快路径：
    先一次 ``isalnum`` 判掉绝大多数不匹配的位置，避免进 ``_eat_cluster`` 的
    多层函数调用（这个函数在热路径上，每个命中点都要跑一次）。
    """
    n = len(text)
    for kind, value in tokens:
        if kind == "lit":
            end = i + len(value)
            if end > n or text[i:end] != value:
                return None
            i = end
        elif kind == "char":
            for _ in range(value):
                if i >= n or not text[i].isalnum():
                    return None
                i = _eat_cluster(text, i)
        else:                                # any：一个非空白字符（整簇）
            if i >= n or text[i].isspace():
                return None
            nxt = _eat_cluster(text, i)
            i = nxt if nxt != i else i + 1
    return i


def _match_shape_backward(tokens: list[tuple[str, Any]], text: str, i: int) -> bool:
    """从 i 往回匹配 token（顺序是「离原词近的在后」），整体成立返回 True。"""
    for kind, value in reversed(tokens):
        if kind == "lit":
            start = i - len(value)
            if start < 0 or text[start:i] != value:
                return False
            i = start
        elif kind == "char":
            for _ in range(value):
                if i <= 0 or not text[i - 1].isalnum():
                    # 可能是组合符结尾（é = e + U+0301），回退再判一次
                    prev = _prev_cluster(text, i)
                    if prev >= i or not _is_shape_word(text[prev]):
                        return False
                    i = prev
                    continue
                i = _prev_cluster(text, i)
        else:                                # any
            if i <= 0 or text[i - 1].isspace():
                return False
            prev = _prev_cluster(text, i)
            i = prev if prev < i else i - 1
    return True


# 删除时「相邻标点」的边界：Markdown 元字符不要吃，否则会把加粗/斜体/代码带坏
_EAT_SPACE_CHARS = " \t\u3000\u00a0"
# 明确**不**吃掉的行分隔符：吃掉会把两行粘成一行
_EAT_SPACE_STOP = "\n\r\v\f\u2028\u2029"


def _is_eat_space(ch: str) -> bool:
    """是否算「可吃掉的空白」。

    不能只认 " \\t 全角 NBSP"：从网页/PDF 复制来的文本常带细空格 \u2009、
    en/em 空格 \u2002\u2003、窄 NBSP \u202f 等，只认前几个会留下看不见的残渣。
    这里用 ``str.isspace()`` 兜住全部 Unicode 空白，但**排除换行**（会把两行粘起来）。
    """
    if not ch or ch in _EAT_SPACE_STOP:
        return False
    return ch in _EAT_SPACE_CHARS or ch.isspace()
_EAT_PUNCT_EXCLUDE = frozenset("*_~`#")


def _is_eatable_punct(ch: str) -> bool:
    if not ch or ch.isspace() or ch.isalnum() or ch in _EAT_PUNCT_EXCLUDE:
        return False
    return unicodedata.category(ch).startswith("P")


# 成对标点：左开右合。清理时**成对才吃** —— 否则会出现「（我认）→（）」
# 这种只剩空括号，或者「"你好。"我认」把上一句的收尾引号吃掉的不平衡情况。
_EAT_PAIRS = {
    "（": "）", "(": ")", "「": "」", "『": "』", "【": "】",
    "[": "]", "《": "》", "〈": "〉", "“": "”", "‘": "’",
}
# 左右同形的引号（" 与 '）：既可能开也可能合，单独一侧一律不吃。
_EAT_AMBIGUOUS = frozenset("\"'")


def _is_open_bracket(ch: str) -> bool:
    """开括号类（Unicode Ps=起始标点 / Pi=起始引号）。

    不靠硬编码表：``〘`` ``〖`` ``〔`` ``｛`` 这些冷门括号同样要覆盖，
    否则会遇到「只吃左半边、留下一个孤零零的右括号」——实测
    ``我认〖abc〗`` → ``abc〗``。
    """
    return bool(ch) and unicodedata.category(ch) in ("Ps", "Pi")


def _is_close_bracket(ch: str) -> bool:
    """闭括号类（Pe=结束标点 / Pf=结束引号）。"""
    return bool(ch) and unicodedata.category(ch) in ("Pe", "Pf")


def _split_rule(line: str) -> tuple[str | None, str | None]:
    """把一行规则拆成 (原词, 替换词)。替换词可以为空（=删除）。

    ★ 取**最靠前**的未转义分隔符（``/``、``=>``、``→`` 里谁先出现用谁）。

    旧实现是「先找箭头、再找斜杠」，只要替换值里出现 ``→`` 或 ``=>``，
    整行就会从箭头处被劈开：``星月/星→师傅`` 被解析成原词 ``星月/星``。
    片段语法里箭头很常见（``我认/我认→``），所以必须按位置判优。
    """
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line):
            i += 2                       # 跳过被转义的字符
            continue
        if ch == "/":
            return _unescape_rule(line[:i]), _unescape_rule(line[i + 1:])
        for arrow in _RULE_ARROWS:
            if line.startswith(arrow, i):
                return _unescape_rule(line[:i]), _unescape_rule(line[i + len(arrow):])
        i += 1
    return None, None


def _split_rule_raw(line: str) -> tuple[str, str] | None:
    """把一行拆成 (原词, **未反转义的**右侧原文)。

    豁免必须保留右侧的原始写法：加了反斜杠的星号（字面）与裸星号（通配）
    只差一个反斜杠，一旦先 unescape 再拼回去，语义就反了。
    """
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line):
            i += 2
            continue
        if ch == "/":
            return _unescape_rule(line[:i]), line[i + 1:]
        for arrow in _RULE_ARROWS:
            if line.startswith(arrow, i):
                return _unescape_rule(line[:i]), line[i + len(arrow):]
        i += 1
    return None


def _shape_of(raw_line: str) -> str:
    """从一行「原词/形状」里取出右侧原文（用于列表里判断形状是否合法）。"""
    split = _split_rule_raw(raw_line)
    return split[1] if split is not None else raw_line


def _drop_stale_hooks() -> None:
    """热重载护栏：清掉上一次导入本模块时留下的钩子登记。

    KiraAI 3.4.0 的 reload 路径（prepare_plugin_reload → terminate）只把
    EventHandler 从 event_handler_reg 里摘掉，**不会**清
    ``registry._plugin_components[plugin_id].hooks``；模块重新导入时装饰器
    又追加一份，于是每热更一次，同一个钩子就多执行一次（实测 2→4→6）。

    这里只清理「本插件 id 下、handler.__module__ 等于本模块」的条目，
    不碰别的插件；任何异常都静默跳过，最坏情况退回框架原行为。
    """
    module_name = __name__
    try:
        from core.plugin import registry
        comp = registry._plugin_components.get(PLUGIN_ID)
        if comp is not None and comp.hooks:
            comp.hooks[:] = [
                h for h in comp.hooks
                if getattr(h.handler, "__module__", "") != module_name
            ]
    except Exception:
        logger.debug("[输出改写器] 组件钩子清理跳过", exc_info=True)

    try:
        from core.plugin.handlers import event_handler_reg
        for event_type in EventType:
            registered = event_handler_reg.get_handlers(event_type)
            stale = [h for h in registered
                     if getattr(h.handler, "__module__", "") == module_name]
            for hook in stale:
                event_handler_reg.del_handler(hook)
    except Exception:
        logger.debug("[输出改写器] 事件钩子清理跳过", exc_info=True)


_drop_stale_hooks()


class OutputRewriterPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        cfg = cfg if isinstance(cfg, dict) else {}

        self.enabled = bool(cfg.get("enabled", True))

        # ---- 规则（replacements + tool_rules，合并去重）----
        self._cfg: dict = dict(cfg)
        self._config_rules, self._config_comments = self._parse_rules_with_comments(
            cfg.get("replacements", []))
        self._tool_rules, self._tool_comments = self._parse_rules_with_comments(
            cfg.get("tool_rules", []))
        self._config_path: Path | None = None
        self.rules: dict[str, list[str]] = {}
        self._has_deletions = False
        self._has_multi = False
        self._rule_pattern = None

        # ---- 防误伤（豁免）----
        self._config_exempts, self._config_exempt_comments = self._parse_exempts_with_comments(
            cfg.get("exemptions", []))
        self._tool_exempts, self._tool_exempt_comments = self._parse_exempts_with_comments(
            cfg.get("tool_exemptions", []))
        self.exemptions: dict[str, list[tuple[list, list]]] = {}
        self._exempt_pattern = None
        # 三档清理（默认关）
        self.eat_mode = str(cfg.get("eat_adjacent_on_delete", "不吃") or "不吃")
        self._eat_space = self.eat_mode.startswith("只吃空白") or self.eat_mode.startswith("空白")
        self._eat_punct = self.eat_mode.startswith("空白")
        # 粗粒度守卫（默认关）
        self.word_boundary_guard = bool(cfg.get("word_boundary_guard", False))
        self._rebuild_rules()

        # ---- 运行时管理（工具 / 命令）----
        self.tools_enabled = bool(cfg.get("tools_enabled", False))
        self.tool_allowed_users = [
            str(x).strip() for x in (cfg.get("tool_allowed_users") or [])
            if x is not None and str(x).strip()]
        self.whitelist_natural_full = bool(cfg.get("whitelist_natural_full", True))
        self.bot_can_edit_all = bool(cfg.get("bot_can_edit_all", False))
        self.commands_enabled = bool(cfg.get("commands_enabled", False))
        self.command_allowed_users = [
            str(x).strip() for x in (cfg.get("command_allowed_users") or [])
            if x is not None and str(x).strip()]
        raw_prefixes = cfg.get("command_prefixes")
        if raw_prefixes is None:
            raw_prefixes = DEFAULT_COMMAND_PREFIXES
        elif isinstance(raw_prefixes, str):
            # 用户手写字符串（" /rep,/仇恨之书" 或单个 "/rep"）：
            # 绝不能按字符拆，否则 prefixes 会变成 ['/','r','e','p']，
            # 任何以 / 开头的普通消息都会被 discard+stop 静默吞掉。
            raw_prefixes = [x for x in re.split(r"[,，\n]", raw_prefixes)]
        self.command_prefixes = [
            str(x).strip() for x in raw_prefixes
            if x is not None and str(x).strip()
        ] or list(DEFAULT_COMMAND_PREFIXES)
        self.forward_list = bool(cfg.get("forward_list", True))
        try:
            self.forward_threshold = int(cfg.get("forward_threshold", 0) or 0)
        except (TypeError, ValueError):
            self.forward_threshold = 0
        try:
            self.forward_node_max_chars = int(cfg.get("forward_node_max_chars", 800) or 800)
        except (TypeError, ValueError):
            self.forward_node_max_chars = 800
        self._tool_registered = False

        # ---- 无意义回复过滤 ----
        self.filter_enabled = bool(cfg.get("filter_enabled", False))
        self.filter_match = str(cfg.get("filter_match", "严格（逐字）"))
        self._loose = self.filter_match.startswith("宽松")
        raw_patterns = cfg.get("filter_patterns")
        if raw_patterns is None:
            # 配置文件里没这个键时（首次安装/旧配置），用内置的三条兜底
            raw_patterns = DEFAULT_FILTER_PATTERNS
        self._patterns, self._regexes = self._parse_filters(raw_patterns)
        self.placeholder_mode = str(cfg.get("filter_placeholder", "自定义标签"))
        self.placeholder_tag_raw = str(cfg.get("filter_placeholder_tag", "") or "")
        self.placeholder_fallback_raw = str(cfg.get("filter_placeholder_fallback_tag", "") or "")
        # 两级标签都撞名时是否退回 <msg/>；默认关（不自动改变用户配置的标签）
        self.placeholder_msg_fallback = bool(cfg.get("filter_placeholder_msg_fallback", False))
        # 同句出现多次原词时：True=每次独立随机（可能出现多个名字），False=每句只选一个
        self.per_occurrence = bool(cfg.get("random_per_occurrence", True))
        self._warned_placeholder: set[tuple] = set()
        self._oversize_warned = False

        # 已注册标签缓存（避免自定义占位标签撞上真正的根级标签）。
        # 只需要根级：msg 级同名标签在根位置本来就会被框架忽略。
        self._root_tags: set[str] = set()

        # acc 协同只保存「自己挂上去的那一层」。
        # _acc_active：terminate 后置 False。即使旧包装还夹在别的插件的闭包里，
        # 它也会退化成直通，不会继续套用旧规则。
        self._acc_instance = None
        self._acc_original = None
        self._acc_active = True

    # ================= 运行时规则（工具 / 命令） =================

    def _rebuild_rules(self) -> None:
        """把 replacements 与 tool_rules 合并成当前生效的规则表（去重，无覆盖）。"""
        merged: dict[str, list[str]] = {}
        for source in (self._config_rules, self._tool_rules):
            for old, options in source.items():
                bucket = merged.setdefault(old, [])
                for option in options:
                    if option not in bucket:
                        bucket.append(option)
        self.rules = merged
        self._has_deletions = any("" in values for values in merged.values())
        self._has_multi = any(len(values) > 1 for values in merged.values())
        self._rule_pattern = None
        if merged:
            ordered = sorted(merged, key=len, reverse=True)
            self._rule_pattern = re.compile("|".join(re.escape(k) for k in ordered))
        self._rebuild_exempts()

    def _rebuild_exempts(self) -> None:
        """重建豁免表，并算出真正需要监控的一组原词。

        ``_exempt_pattern`` 只包含「既有替换规则、又有豁免形状」的原词 ——
        没有规则的原词根本不参与替换，监控它纯属浪费；没有豁免的原词也走不到
        ``hit()``。两者都为空时这个正则就是 ``None``，调用方直接跳过。
        """
        merged: dict[str, list[tuple[list, list]]] = {}
        for source in (self._config_exempts, self._tool_exempts):
            for old, shapes in source.items():
                bucket = merged.setdefault(old, [])
                for shape in shapes:
                    if shape not in bucket:
                        bucket.append(shape)
        # 只保留真有替换规则的原词
        self.exemptions = {old: v for old, v in merged.items() if old in self.rules}
        self._exempt_pattern = None
        if self.exemptions:
            ordered = sorted(self.exemptions, key=len, reverse=True)
            self._exempt_pattern = re.compile("|".join(re.escape(k) for k in ordered))

    @staticmethod
    def _escape_rule_part(value: str) -> str:
        return value.replace("\\", "\\\\").replace("/", "\\/")

    def _rule_lines(self, mapping: dict[str, list[str]], layout=None) -> list[str]:
        """写回：每个原词前输出它自己的注释块，新项追加在末尾。"""
        blocks: dict[str, tuple] = {}
        trailing: tuple = ()
        for entry in (layout or []):
            if not isinstance(entry, tuple) or len(entry) != 2:
                continue
            anchor, lines = entry
            if anchor is None:
                trailing = lines
            else:
                blocks.setdefault(anchor, lines)
        out: list[str] = []
        for old, options in mapping.items():
            out.extend(blocks.pop(old, ()))
            for option in options:
                out.append(f"{self._escape_rule_part(old)}/{self._escape_rule_part(option)}")
        for anchor, lines in blocks.items():        # 规则已不存在，注释仍在
            out.extend(lines)
        out.extend(trailing)
        return out

    def _exempt_lines(self, mapping, layout=None) -> list[str]:
        """写回配置：**原样回放用户当初写的那一行**。

        不重新拼装是有原因的：形状里的星号和问号是通配符，加了反斜杠才是
        字面量。只要经过一次 unescape 再拼回去，就必然把两者搞反。存原始行
        既杜绝这类错误，也保留了用户习惯的分隔符与空格。
        """
        blocks: dict[str, tuple] = {}
        trailing: tuple = ()
        for entry in (layout or []):
            if not isinstance(entry, tuple) or len(entry) != 2:
                continue
            anchor, lines = entry
            if anchor is None:
                trailing = lines
            else:
                blocks.setdefault(anchor, lines)
        lines: list[str] = []
        seen: set[str] = set()
        for old, shapes in mapping.items():
            lines.extend(blocks.pop(old, ()))
            for item in shapes:
                raw = item[3] if len(item) > 3 else item[2]
                if raw in seen:
                    continue
                seen.add(raw)
                lines.append(raw)
        for _anchor, notes in blocks.items():
            lines.extend(notes)
        lines.extend(trailing)
        return lines

    def _resolve_config_path(self) -> Path | None:
        try:
            from core.utils.path_utils import get_config_path
            return Path(get_config_path()) / "plugins" / f"{PLUGIN_ID}.json"
        except Exception:
            return None

    def _save_lists(self) -> None:
        self._cfg["replacements"] = self._rule_lines(self._config_rules, self._config_comments)
        self._cfg["tool_rules"] = self._rule_lines(self._tool_rules, self._tool_comments)
        self._cfg["exemptions"] = self._exempt_lines(self._config_exempts, self._config_exempt_comments)
        self._cfg["tool_exemptions"] = self._exempt_lines(self._tool_exempts, self._tool_exempt_comments)
        path = self._config_path
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(self._cfg, ensure_ascii=False, indent=4), encoding="utf-8")
                os.replace(tmp, path)
            except Exception:
                logger.warning("[输出改写器] 配置写回失败", exc_info=True)
        mgr = getattr(self.ctx, "plugin_mgr", None) if self.ctx is not None else None
        if mgr is not None:
            try:
                mgr.plugin_configs[PLUGIN_ID] = dict(self._cfg)
            except Exception:
                logger.debug("[输出改写器] 同步插件配置失败", exc_info=True)

    def _batch_senders(self, event) -> set[str]:
        senders: set[str] = set()
        for message in (getattr(event, "messages", None) or []):
            if getattr(message, "is_notice", False):
                continue
            sender = getattr(message, "sender", None)
            uid = getattr(sender, "user_id", None) if sender is not None else None
            if uid is not None:
                senders.add(str(uid))
        return senders

    def _tool_allowed(self, event) -> bool:
        if not self.tools_enabled:
            return False
        if not self.tool_allowed_users:
            return True
        return bool(self._batch_senders(event) & set(self.tool_allowed_users))

    def _full_permission(self, event) -> bool:
        if self.bot_can_edit_all:
            return True
        if not self.whitelist_natural_full:
            return False
        if not self.tool_allowed_users:
            return True
        return bool(self._batch_senders(event) & set(self.tool_allowed_users))

    @staticmethod
    def _command_sender(event) -> str:
        message = getattr(event, "message", None)
        sender = getattr(message, "sender", None) if message is not None else None
        uid = getattr(sender, "user_id", None) if sender is not None else None
        return str(uid) if uid is not None else ""

    def _command_allowed(self, sender: str) -> bool:
        if not self.command_allowed_users:
            return True
        return sender in self.command_allowed_users

    def _locate(self, old: str, option: str) -> tuple[bool, bool]:
        return (option in self._config_rules.get(old, []),
                option in self._tool_rules.get(old, []))

    def _exempt_locate(self, old: str, raw: str) -> tuple[bool, bool]:
        def _has(store) -> bool:
            return any(entry[2] == raw for entry in store.get(old, []))
        return _has(self._config_exempts), _has(self._tool_exempts)

    def _add_exempt(self, old: str, raw: str, *, to_config: bool) -> str:
        old, raw = str(old), str(raw)
        if not old or not raw:
            return "invalid"
        in_config, in_tool = self._exempt_locate(old, raw)
        if in_config or in_tool:
            return "exists"
        parts = _self_check_shape(old, raw)
        if parts is None:
            return "invalid"
        target = self._config_exempts if to_config else self._tool_exempts
        line = f"{self._escape_rule_part(old)}/{raw}"
        target.setdefault(old, []).append((parts[0], parts[1], raw, line))
        self._rebuild_exempts()
        self._save_lists()
        return "ok"

    def _delete_exempt(self, old: str, raw: str, *, full: bool) -> str:
        old, raw = str(old), str(raw)
        in_config, in_tool = self._exempt_locate(old, raw)
        if not in_config and not in_tool:
            return "not_found"
        if in_config and not full:
            return "denied"
        for store in (self._config_exempts, self._tool_exempts):
            entries = store.get(old)
            if not entries:
                continue
            kept = [e for e in entries if e[2] != raw]
            if kept:
                store[old] = kept
            else:
                store.pop(old, None)
        self._rebuild_exempts()
        self._save_lists()
        return "ok"

    def _add_item(self, old: str, option: str, *, to_config: bool) -> str:
        old, option = str(old), str(option)
        if not old:
            return "invalid"
        in_config, in_tool = self._locate(old, option)
        if in_config or in_tool:
            return "exists"
        target = self._config_rules if to_config else self._tool_rules
        target.setdefault(old, []).append(option)
        self._rebuild_rules()
        self._save_lists()
        return "ok"

    def _update_item(self, old: str, option: str, new_option: str, *, full: bool) -> str:
        old, option, new_option = str(old), str(option), str(new_option)
        in_config, in_tool = self._locate(old, option)
        if not in_config and not in_tool:
            return "not_found"
        if in_config and not full:
            return "denied"
        if option == new_option:
            return "same"
        if in_config:
            remaining = [x for x in self._config_rules.get(old, []) if x != option]
            if remaining:
                self._config_rules[old] = remaining
            else:
                self._config_rules.pop(old, None)
        if in_tool:
            remaining = [x for x in self._tool_rules.get(old, []) if x != option]
            if remaining:
                self._tool_rules[old] = remaining
            else:
                self._tool_rules.pop(old, None)
        new_in_config, new_in_tool = self._locate(old, new_option)
        if not new_in_config and not new_in_tool:
            target = self._config_rules if in_config else self._tool_rules
            target.setdefault(old, []).append(new_option)
        self._rebuild_rules()
        self._save_lists()
        return "merged" if (new_in_config or new_in_tool) else "ok"

    def _delete_item(self, old: str, option: str, *, full: bool) -> str:
        old, option = str(old), str(option)
        in_config, in_tool = self._locate(old, option)
        if not in_config and not in_tool:
            return "not_found"
        if in_config and not full:
            return "denied"
        if in_config:
            remaining = [x for x in self._config_rules.get(old, []) if x != option]
            if remaining:
                self._config_rules[old] = remaining
            else:
                self._config_rules.pop(old, None)
        if in_tool:
            remaining = [x for x in self._tool_rules.get(old, []) if x != option]
            if remaining:
                self._tool_rules[old] = remaining
            else:
                self._tool_rules.pop(old, None)
        self._rebuild_rules()
        self._save_lists()
        return "ok"

    def _format_rule_list(self, query: str = "", limit: int = 20) -> str:
        q = (query or "").strip().lower()
        rows: list[str] = []
        total = 0
        for old, options in self.rules.items():
            if q and q not in old.lower() and not any(q in o.lower() for o in options):
                continue
            total += 1
            if len(rows) >= limit:
                continue
            cells = []
            for option in options:
                in_config, in_tool = self._locate(old, option)
                source = "配置＋bot" if (in_config and in_tool) else ("配置" if in_config else "bot")
                shown = "/" if option == "" else option
                cells.append(f"{shown}［{source}］")
            rows.append(f"{old} → {'、'.join(cells)}")
        if total == 0:
            return "没有匹配的替换项。" if q else "当前没有替换项。"
        head = self._msg("msg_list_title", count=total) + "；「原词/」表示删掉该词。"
        more = f"\n…还有 {total - len(rows)} 条，可用 query 搜索。" if total > len(rows) else ""
        return head + "\n" + "\n".join(rows) + more

    def _format_exempt_list(self, query: str = "", limit: int = 20) -> str:
        """豁免列表。单独展示，并标出三种「不会按预期工作」的情况。"""
        q = (query or "").strip().lower()
        all_items: list[tuple[str, str, bool, bool]] = []
        for source, to_config in ((self._config_exempts, True), (self._tool_exempts, False)):
            for old, entries in source.items():
                for entry in entries:
                    all_items.append((old, entry[3] if len(entry) > 3 else entry[2],
                                      to_config, True))
        if q:
            all_items = [x for x in all_items
                         if q in x[0].lower() or q in x[1].lower()]
        if not all_items:
            return "没有匹配的防误伤项。" if q else "当前没有防误伤项。"
        rows: list[str] = []
        for old, raw, to_config, _ in all_items[:limit]:
            tag = "配置" if to_config else "bot"
            parts = _self_check_shape(old, _shape_of(raw))
            note = ""
            if old not in self.rules:
                note = "（无对应替换规则，不生效）"
            elif parts is not None and not parts[0] and not parts[1]:
                note = "（形状同原词，规则被永久停用）"
            rows.append(f"{raw}［{tag}］{note}")
        head = self._msg("msg_exempt_title", count=len(all_items))
        more = f"\n…还有 {len(all_items) - len(rows)} 条，可用 query 搜索。" if len(all_items) > len(rows) else ""
        return head + "\n" + "\n".join(rows) + more

    def _msg(self, key: str, **fmt: Any) -> str:
        text = ""
        section = self._cfg.get("messages")
        if isinstance(section, dict):
            text = str(section.get(key) or "")
        if not text:
            text = DEFAULT_MESSAGES.get(key, "")
        for name, value in fmt.items():
            text = text.replace("{" + name + "}", str(value))
        return text

    async def _tool_manage(self, event=None, action=None, items=None, query=None, limit=None,
                           target=None, **_):
        if event is None:
            return "缺少会话上下文，无法操作改写配置。"
        if not self.tools_enabled:
            return "改写配置管理工具未启用。"
        if not self._tool_allowed(event):
            return "当前这一轮没有白名单用户，无法操作改写配置。"
        action = str(action or "").strip().lower()
        target = str(target or "rule").strip().lower()
        if target not in ("rule", "exempt"):
            return "target 必须是 rule 或 exempt。"
        if action == "list":
            try:
                count = int(limit or 20)
            except (TypeError, ValueError):
                count = 20
            count = max(1, min(100, count))
            query = str(query or "")
            if target == "exempt":
                return self._format_exempt_list(query, count)
            return self._format_rule_list(query, count)
        if action not in ("add", "update", "delete"):
            return "action 必须是 list / add / update / delete。"
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = None
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list) or not items:
            return "缺少 items。"
        full = self._full_permission(event)
        added = existed = updated = merged = deleted = missing = denied = 0
        for entry in items[:MAX_ITEMS_PER_CALL]:
            if not isinstance(entry, dict):
                missing += 1
                continue
            old = str(entry.get("old") or "")
            if "replacement" not in entry:
                missing += 1
                continue
            option = entry.get("replacement")
            if option is None:
                missing += 1
                continue
            option = str(option)

            if target == "exempt":
                # 豁免：replacement 字段承载「形状」；不支持 update（改形状等于删+加）
                if action == "add":
                    result = self._add_exempt(old, option, to_config=False)
                    if result == "ok":
                        added += 1
                    elif result == "exists":
                        existed += 1
                    else:
                        missing += 1
                elif action == "update":
                    missing += 1
                else:
                    result = self._delete_exempt(old, option, full=full)
                    if result == "ok":
                        deleted += 1
                    elif result == "denied":
                        denied += 1
                    else:
                        missing += 1
                continue

            if action == "add":
                result = self._add_item(old, option, to_config=False)
                if result == "ok":
                    added += 1
                elif result == "exists":
                    existed += 1
                else:
                    missing += 1
            elif action == "update":
                new_option = entry.get("new_replacement")
                if new_option is None:
                    missing += 1
                    continue
                result = self._update_item(old, option, str(new_option), full=full)
                if result == "ok":
                    updated += 1
                elif result == "merged":
                    updated += 1
                    merged += 1
                elif result == "denied":
                    denied += 1
                elif result == "same":
                    existed += 1
                else:
                    missing += 1
            else:
                result = self._delete_item(old, option, full=full)
                if result == "ok":
                    deleted += 1
                elif result == "denied":
                    denied += 1
                else:
                    missing += 1
        noun = "防误伤" if target == "exempt" else "替换"
        if action == "add":
            parts = [f"已新增 {added} 项{noun}"]
            if existed:
                parts.append(f"{existed} 项已存在")
            if missing:
                parts.append(f"{missing} 项无效" if target != "exempt"
                             else f"{missing} 项无效（形状必须包含原词）")
        elif action == "update":
            parts = [f"已修改 {updated} 项{noun}"]
            if merged:
                parts.append(f"{merged} 项与已有候选合并")
            if missing:
                parts.append(f"{missing} 项未找到")
            if denied:
                parts.append(f"{denied} 项无权限")
        else:
            parts = [f"已删除 {deleted} 项{noun}"]
            if missing:
                parts.append(f"{missing} 项未找到")
            if denied:
                parts.append(f"{denied} 项无权限")
        return "；".join(parts) + "。"

    def _extract_text(self, event) -> str:
        try:
            return "".join(elem.text for elem in event.message.chain if isinstance(elem, Text)).strip()
        except Exception:
            return ""

    async def _reply(self, sid: str, text: str) -> None:
        if not sid or not text or self.ctx is None:
            return
        try:
            await self.ctx.message_processor.send_message_chain(
                session=sid, chain=MessageChain([Text(text)]))
        except Exception:
            logger.exception("[输出改写器] 命令回复失败")

    def _chunk_text(self, text: str, limit: int) -> list[str]:
        if limit <= 0 or len(text) <= limit:
            return [text]
        return [text[i:i + limit] for i in range(0, len(text), limit)]

    @staticmethod
    def _forward_node(text: str, name: str, uin: str, fmt: int = 0) -> dict:
        try:
            uid = int(uin)
        except (TypeError, ValueError):
            uid = uin
        variants = [
            {"type": "node", "data": {"name": name, "uin": uin, "content": text}},
            {"type": "node", "data": {"name": name, "uin": uin,
                                      "content": [{"type": "text", "data": {"text": text}}]}},
            {"type": "node", "data": {"user_id": uid, "nickname": name,
                                      "content": [{"type": "text", "data": {"text": text}}]}},
        ]
        return variants[fmt % len(variants)]

    async def _supports_forward(self, event) -> bool:
        """问适配器：这个平台支不支持合并转发（``Forward`` 元素）。

        走框架自己的能力元数据（``IMCapability.get_message_metadata()``），
        这是平台无关的标准探测方式，不用按平台名硬编码。
        探测失败一律当作「不支持」——降级成纯文本，消息一定发得出去。
        """
        try:
            adapter_mgr = getattr(self.ctx, "adapter_mgr", None) if self.ctx is not None else None
            adapter = adapter_mgr.get_adapter(event.adapter.name)
            cap = adapter.get_capability(IMCapability)
            meta = await cap.get_message_metadata()
            return "forward" in (meta.supported_elements or [])
        except Exception:
            return False

    @staticmethod
    def _forward_chain_from_lines(lines: list[str]) -> MessageChain:
        """把若干行文本包成一条 ``Forward``（合并转发）消息链。"""
        nodes = [MessageChain([Text(line)]) for line in lines if line]
        return MessageChain([Forward(chains=nodes, merge=True)])

    async def _send_forward_qq(self, event, lines: list[str]) -> bool:
        """QQ 的 OneBot action 兜底（老版本框架的 forward 元素可能没接好）。"""
        if not lines or self.ctx is None:
            return False
        try:
            adapter = self.ctx.adapter_mgr.get_adapter(event.adapter.name)
            client = adapter.get_client() if adapter is not None else None
        except Exception:
            return False
        if client is None or not hasattr(client, "send_action"):
            return False
        platform = str(getattr(getattr(event, "adapter", None), "platform", "") or "").lower()
        if platform != "qq":
            return False
        session = getattr(event, "session", None)
        is_group = getattr(session, "session_type", "") == "gm"
        raw_id = getattr(session, "session_id", "")
        try:
            target_id = int(raw_id)
        except (TypeError, ValueError):
            target_id = raw_id
        self_id = str(getattr(event, "self_id", "") or "")
        nick = ""
        try:
            nick = str(getattr(event.bot, "nickname", "") or "")
        except Exception:
            nick = ""
        if not nick:
            nick = "bot"
        chunks: list[str] = []
        for line in lines:
            chunks.extend(self._chunk_text(line, self.forward_node_max_chars))
        if is_group:
            plan = [("send_group_forward_msg", "group_id", 0),
                    ("send_group_forward_msg", "group_id", 1),
                    ("send_group_forward_msg", "group_id", 2),
                    ("send_forward_msg", "group_id", 0)]
        else:
            plan = [("send_private_forward_msg", "user_id", 0),
                    ("send_private_forward_msg", "user_id", 1),
                    ("send_private_forward_msg", "user_id", 2),
                    ("send_forward_msg", "user_id", 0)]
        try:
            import inspect
            has_timeout = "timeout" in inspect.signature(client.send_action).parameters
        except Exception:
            has_timeout = False
        for action, id_key, fmt in plan:
            nodes = [self._forward_node(chunk, nick, self_id, fmt) for chunk in chunks]
            params = {id_key: target_id, "messages": nodes}
            try:
                if has_timeout:
                    response = await client.send_action(action, params, timeout=60)
                else:
                    response = await client.send_action(action, params)
            except Exception:
                continue
            if isinstance(response, dict):
                if response.get("status") == "failed":
                    continue
                if response.get("retcode") not in (None, 0):
                    continue
            return True
        return False

    async def _send_forward(self, event, lines: list[str]) -> bool:
        """发合并转发，**平台无关**：

        1. 适配器声明支持 ``forward`` ⇒ 用框架统一的 ``Forward`` 消息元素；
        2. 否则（Telegram / Discord / 微信 / B站 等）⇒ 交给调用方降级成分条文本，
           绝不因为「不是 QQ」就把整段列表丢掉。
        3. QQ 且框架路径失败时，再用 OneBot action 兜底一次。
        """
        if not lines or self.ctx is None:
            return False
        if await self._supports_forward(event):
            try:
                sid = getattr(getattr(event, "session", None), "sid", "") or ""
                if sid:
                    await self.ctx.message_processor.send_message_chain(
                        session=sid, chain=self._forward_chain_from_lines(lines))
                    return True
            except Exception:
                logger.debug("[输出改写器] Forward 元素发送失败，尝试平台兜底", exc_info=True)
        return await self._send_forward_qq(event, lines)

    async def _send_list(self, event, sid: str, text: str) -> None:
        if not text:
            return
        if not self.forward_list:
            await self._reply(sid, text)
            return
        if self.forward_threshold > 0 and len(text) < self.forward_threshold:
            await self._reply(sid, text)
            return
        if await self._send_forward(event, text.splitlines()):
            return
        await self._reply(sid, text)

    def _register_tool(self) -> None:
        try:
            tool_mgr = getattr(self.ctx, "tool_mgr", None) if self.ctx is not None else None
            if tool_mgr is None:
                return
            tool_mgr.register_tool(name=TOOL_NAME, description=TOOL_DESC,
                                   parameters=TOOL_PARAMS, func=self._tool_manage)
            self._tool_registered = True
        except Exception:
            logger.exception("[输出改写器] 管理工具注册失败")

    def _remove_stale_tool(self) -> None:
        """工具关闭时清掉可能残留的旧注册（例如旧实例未正常卸载）。"""
        try:
            tool_mgr = getattr(self.ctx, "tool_mgr", None) if self.ctx is not None else None
            if tool_mgr is not None:
                tool_mgr.unregister_tool(TOOL_NAME)
        except Exception:
            logger.debug("[输出改写器] 清理残留工具失败", exc_info=True)

    def _unregister_tool(self) -> None:
        if not self._tool_registered:
            return
        try:
            tool_mgr = getattr(self.ctx, "tool_mgr", None) if self.ctx is not None else None
            if tool_mgr is not None:
                tool_mgr.unregister_tool(TOOL_NAME)
        except Exception:
            logger.debug("[输出改写器] 管理工具卸载失败", exc_info=True)
        self._tool_registered = False

    @on.im_message(priority=Priority.HIGH)
    async def handle_command(self, event: KiraMessageEvent, *_):
        if not self.commands_enabled:
            return
        if getattr(event, "is_notice", False):
            return
        text = self._extract_text(event)
        if not text:
            return
        prefix_used = ""
        rest_text = ""
        for prefix in self.command_prefixes:
            if not prefix:
                continue
            if text.lower().startswith(prefix.lower()):
                rest = text[len(prefix):]
                if rest and not rest[0].isspace():
                    continue
                prefix_used = prefix
                rest_text = rest
                break
        if not prefix_used:
            return
        event.discard(force=True)
        event.stop()

        sid = getattr(getattr(event, "session", None), "sid", "") or ""
        sender = self._command_sender(event)
        if not sender:
            return
        if not self._command_allowed(sender):
            await self._reply(sid, self._msg("msg_permission_denied"))
            return

        rest = rest_text.lstrip()
        cmd, _, arg = rest.partition(" ")
        cmd = cmd.lower()
        if cmd in ("", "help", "?"):
            await self._reply(sid, self._msg("msg_help", prefix=prefix_used))
            return
        if cmd == "list":
            await self._send_list(event, sid, self._format_rule_list(arg.strip(), 100000))
            return
        if cmd in ("ex", "exempt"):
            # 不带参数 = 看全部防误伤项；带参数 = 新增一条
            if not arg.strip():
                await self._send_list(event, sid, self._format_exempt_list("", 100000))
                return
            # ★ 形状必须用「未反转义」的原文：``\s`` 若在这里变成真空格，
            #   写进配置就成了一行尾随空格，之后在 WebUI 里一编辑就被 TagInput
            #   trim 掉，变成「形状 == 原词」，规则静默永久失效。
            split = _split_rule_raw(arg)
            if split is None:
                await self._reply(sid, self._msg("msg_no_candidate", prefix=prefix_used))
                return
            old, shape = split
            if not shape:
                await self._reply(sid, self._msg("msg_no_candidate", prefix=prefix_used))
                return
            result = self._add_exempt(old, shape, to_config=True)
            if result == "ok":
                await self._reply(sid, self._msg("msg_exempt_added"))
            elif result == "exists":
                await self._reply(sid, self._msg("msg_exists"))
            else:
                await self._reply(sid, self._msg("msg_exempt_invalid", old=old, option=shape))
            return
        if cmd in ("unex", "unexempt"):
            split = _split_rule_raw(arg)
            if split is None:
                await self._reply(sid, self._msg("msg_no_candidate", prefix=prefix_used))
                return
            old, shape = split
            if not shape:
                await self._reply(sid, self._msg("msg_no_candidate", prefix=prefix_used))
                return
            result = self._delete_exempt(old, shape, full=True)
            if result == "ok":
                await self._reply(sid, self._msg("msg_exempt_deleted"))
            else:
                await self._reply(sid, self._msg("msg_not_found", old=old, option=shape))
            return
        if cmd == "reset":
            if arg.strip().lower() != "confirm":
                await self._reply(sid, self._msg("msg_reset_confirm", prefix=prefix_used))
                return
            self._tool_rules = {}
            self._tool_exempts = {}
            self._rebuild_rules()
            self._save_lists()
            await self._reply(sid, self._msg("msg_reset_done"))
            return
        if cmd in ("add", "del", "delete", "remove"):
            old, new = _split_rule(arg)
            if old is None or new is None:
                await self._reply(sid, self._msg("msg_no_candidate", prefix=prefix_used))
                return
            if cmd == "add":
                result = self._add_item(old, new, to_config=True)
                await self._reply(sid, self._msg("msg_added") if result == "ok"
                                  else self._msg("msg_exists"))
            else:
                result = self._delete_item(old, new, full=True)
                if result == "ok":
                    await self._reply(sid, self._msg("msg_deleted"))
                else:
                    await self._reply(sid, self._msg("msg_not_found", old=old, option=new))
            return
        await self._reply(sid, self._msg("msg_help", prefix=prefix_used))

    # ================= 配置解析 =================

    @staticmethod
    def _parse_rules_with_comments(raw: Any) -> tuple[dict[str, list[str]], list[str]]:
        """返回 (规则表, 版式行)。

        「版式行」= 原始列表里那些**不是规则**的行（注释、空行），按原顺序保留。
        写回时把它们原样放回去，用户的分组注释与空行就不会因为一次 bot 操作
        被全部挪到顶部、整份配置的排版被搅乱。
        """
        mapping = OutputRewriterPlugin._parse_rules(raw)
        layout: list[str] = []
        pending: list[str] = []          # 还没归属的注释/空行
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, str):
                    continue
                line = item.strip("\r\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    pending.append(line)
                    continue
                split = _split_rule_raw(line)
                if split is None or not split[0]:
                    continue                  # 非法行：丢弃（本来就进不了规则表）
                if pending:
                    layout.append((split[0], tuple(pending)))
                    pending = []
                else:
                    layout.append((split[0], ()))
        if pending:
            layout.append((None, tuple(pending)))    # 文件末尾的注释
        return mapping, layout

    @staticmethod
    def _parse_exempts_with_comments(raw: Any) -> tuple[dict[str, list[tuple]], list[str]]:
        """同 ``_parse_rules_with_comments``：保留注释与空行的原始顺序。"""
        mapping = OutputRewriterPlugin._parse_exempts(raw)
        layout: list[str] = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, str):
                    continue
                line = item.strip("\r\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    layout.append(line)
        return mapping, layout

    @staticmethod
    def _parse_exempts(raw: Any) -> dict[str, list[tuple]]:
        """解析「原词/形状」行，编译成 ``(前缀 token, 后缀 token, 原始形状)``。

        原始形状要留着：写回配置时必须还原成用户当初写的样子（含 ``\\*`` 转义），
        不能拿 token 重新拼 —— 那会把 ``**`` 拼成 ``*\\**`` 之类的东西。
        """
        mapping: dict[str, list[tuple]] = {}
        if not isinstance(raw, list):
            if raw:
                logger.warning("[输出改写器] exemptions 必须是列表，已忽略当前值")
            return mapping
        for item in raw:
            if not isinstance(item, str):
                continue
            line = item.strip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            split = _split_rule_raw(line)
            if split is None:
                logger.warning("[输出改写器] 豁免缺少分隔符（用 / 、=> 或 →）: %r", line)
                continue
            old_raw, shape_typed = split
            if not old_raw:
                logger.warning("[输出改写器] 豁免原词为空，已跳过: %r", line)
                continue
            parts = _self_check_shape(old_raw, shape_typed)
            prefix, suffix = parts if parts is not None else (None, None)
            if parts is None:
                logger.warning(
                    "[输出改写器] 豁免形状不合法（原词必须完整出现且只出现一次）: %r", line)
                continue
            if not prefix and not suffix:
                # 形状 == 原词 ⇒ 永远成立 ⇒ 这条替换规则等于被永久停用。
                # 多数情况是 WebUI 把尾随空格 trim 掉了，用户并不知道。
                logger.warning(
                    "[输出改写器] 豁免形状与原词完全相同，该规则将永不生效: %r"
                    "（想表示空格请写 \\s）", line)
            entry = (prefix, suffix, shape_typed, line)
            bucket = mapping.setdefault(old_raw, [])
            if not any(e[2] == shape_typed for e in bucket):
                bucket.append(entry)
        return mapping

    @staticmethod
    def _parse_rules(raw: Any) -> dict[str, list[str]]:
        mapping: dict[str, list[str]] = {}
        if not isinstance(raw, list):
            if raw:
                logger.warning("[输出改写器] replacements 必须是列表，已忽略当前值")
            return mapping
        for item in raw:
            if len(mapping) >= MAX_RULES:
                logger.warning("[输出改写器] 替换规则超过 %d 条，其余已忽略", MAX_RULES)
                break
            if not isinstance(item, str):
                logger.warning("[输出改写器] 跳过非字符串规则: %r", item)
                continue
            # ★ 空格是规则内容的一部分：只去掉换行符，不做 strip
            line = item.strip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            old, new = _split_rule(line)
            if old is None:
                logger.warning("[输出改写器] 规则缺少分隔符（用 / 、=> 或 →）: %r", line)
                continue
            if not old:
                logger.warning("[输出改写器] 规则原词为空，已跳过: %r", line)
                continue
            mapping.setdefault(old, [])
            value = new or ""
            if value not in mapping[old]:
                mapping[old].append(value)
        if any(len(values) > 1 for values in mapping.values()):
            logger.info("[输出改写器] 同一原词配置了多个替换：默认每次出现独立随机")
        return mapping

    def _parse_filters(self, raw: Any) -> tuple[set[str], list[re.Pattern]]:
        patterns: set[str] = set()
        regexes: list[re.Pattern] = []
        if not isinstance(raw, list):
            if raw:
                logger.warning("[输出改写器] filter_patterns 必须是列表，已忽略当前值")
            return patterns, regexes
        for item in raw:
            if len(patterns) + len(regexes) >= MAX_FILTERS:
                logger.warning("[输出改写器] 过滤模板超过 %d 条，其余已忽略", MAX_FILTERS)
                break
            if not isinstance(item, str):
                continue
            line = item.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("re:"):
                pattern = line[3:].strip()
                if len(pattern) > MAX_REGEX_LEN:
                    logger.warning("[输出改写器] 正则模板过长（>%d），已跳过", MAX_REGEX_LEN)
                    continue
                risky = _risky_regex_reason(pattern)
                if risky:
                    logger.warning(
                        "[输出改写器] 正则模板「%s」%s，可能导致灾难性回溯，已跳过；"
                        "请改写得更具体（例如用明确的字符类而不是嵌套量词）",
                        line, risky)
                    continue
                try:
                    regexes.append(re.compile(pattern))
                except re.error as exc:
                    logger.warning("[输出改写器] 正则模板无效，已跳过: %r (%s)", line, exc)
                continue
            patterns.add(self._normalize(line))
        return patterns, regexes

    # ================= 归一化 / 匹配 =================

    @staticmethod
    def _visible(block: str) -> str:
        """取出可见文本：去标签、反转义、空白压成单空格。

        严格模式只做到这里 —— 大小写、标点、引号、链接都属于内容，
        不做任何"宽容"处理，避免误伤正常回复。
        """
        text = _strip_tags(block or "")
        text = html.unescape(text)
        # 零宽字符（\u200b 等）与 BOM 是**不可见**的，模型输出里偶尔会夹带
        # （复制粘贴、流式拼接残留）。它们不该让「罐头话术」匹配不上，
        # 也不该让两条本该相同的话被当成不同内容。
        text = _drop_invisible(text)
        return re.sub(r"\s+", " ", text).strip()

    def _normalize(self, text: str) -> str:
        text = self._visible(text)
        if not self._loose:
            return text
        # 宽松模式（需用户显式开启）：只在"同一个字符的不同写法"上让步
        text = (
            text.replace("’", "'").replace("‘", "'").replace("ʼ", "'")
            .replace("“", '"').replace("”", '"')
        )
        text = re.sub(r"\[([^\]]*)\]\((?:https?://)?[^)]*\)", r"\1", text)
        text = re.sub(r"https?://\S+", " ", text)
        text = text.lower()
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"\(\s*\)|（\s*）", "", text)
        return text.strip("。．.!！?？,，、;；:：…~～ ")

    def _matches_normalized(self, probe: str) -> bool:
        if not probe:
            return False
        if probe in self._patterns:
            return True
        if len(probe) > MAX_REGEX_TEXT:
            return False
        for regex in self._regexes:
            try:
                if regex.fullmatch(probe):
                    return True
            except Exception:
                logger.debug("[输出改写器] 正则匹配异常（忽略）", exc_info=True)
        return False

    # ================= 文本改写 =================

    def _exempt_hit(self, text: str, start: int, end: int, old: str | None = None) -> bool:
        """这一处命中是否被豁免（放过）。任一条形状成立即算。"""
        if old is None:
            old = text[start:end]
        entries = self.exemptions.get(old)
        if not entries:
            return False
        for prefix, suffix, _raw, _line in entries:
            if prefix and not _match_shape_backward(prefix, text, start):
                continue
            if suffix and _match_shape_forward(suffix, text, end) is None:
                continue
            return True
        return False

    def _guard_hit(self, text: str, start: int, end: int) -> bool:
        """粗粒度词边界守卫：紧邻「字」就不改（默认关）。

        两侧规则**不一样**，这一点很关键：

        * **后面**紧挨着字 ⇒ 一定拦。这正是本功能的目的：
          「我认」后面跟「为/识/罪/了」时就该放过（我认为 / 我认识 / 我认了）。
        * **前面**紧挨着字 ⇒ 只在**用空格分词**的文字里拦（拉丁字母等）：
          「bobcat」里的 cat 确实被粘住了。
          但**汉字/假名/谚文不用空格分词**，前一个字通常属于**上一个词**：
          「这局我认」= 这局 + 我认。把中文也按拉丁文规则处理，会导致
          「X我认」这种再正常不过的写法全部失效（线上实测：整句原样输出）。
        """
        # 后侧紧挨着字：先排除「连着两次出现」的情形。
        # 「我认我认」是**两段**原词，不是「我认」被粘连；此时后面那个字
        # 恰好是下一处命中的开头（「我」+「认」）。若这里也拦，就会出现
        # 只删掉后一个、前一个留着的怪现象（实测「我认我认」→「我认」）。
        if end < len(text) and _is_shape_word(text[end]):
            if self._rule_pattern is None or self._rule_pattern.match(text, end) is None:
                return True
        if start > 0:
            lead = text[start - 1]
            # 只有「同一个词可能被切开」时才拦：前一个字与命中的首字都属于
            # 用空格分词的文字（例如 bobcat 里的 cat）。
            # 两种文字混排（"wc我认" / "我a我认"）必然是**两个不同的词**，
            # 拉丁字母不会粘在汉字上，所以照常替换。
            if (_is_shape_word(lead) and not _is_cjk(lead)
                    and not _is_cjk(text[start])):
                return True
        return False

    def _widen_for_delete(self, text: str, start: int, end: int) -> tuple[int, int]:
        """删除时清理残留：向两侧吃掉连续空白（可选再吃一个标点）。"""
        n = len(text)
        if self._eat_space:
            while start > 0 and _is_eat_space(text[start - 1]):
                start -= 1
            while end < n and _is_eat_space(text[end]):
                end += 1
        if self._eat_punct:
            # ① 先看「成对标点夹住原词」：『（我认）』『「我认」』整套吃掉。
            left = text[start - 1] if start > 0 else ""
            right = text[end] if end < n else ""
            paired = bool(right) and (
                _EAT_PAIRS.get(left) == right
                or (_is_open_bracket(left) and _is_close_bracket(right)))
            if paired:
                start -= 1
                end += 1
                while start > 0 and _is_eat_space(text[start - 1]):
                    start -= 1
                while end < n and _is_eat_space(text[end]):
                    end += 1
                return start, end
            # ② 否则两侧各最多吃一个**普通**标点：任何括号的左/右半边都不单独吃
            #    （否则会留下配不上对的一半，『我认（abc）』→『abc）』）。
            if start > 0 and _is_eatable_punct(left) and not _is_open_bracket(left) \
                    and not _is_close_bracket(left) and left not in _EAT_AMBIGUOUS:
                start -= 1
                while start > 0 and _is_eat_space(text[start - 1]):
                    start -= 1
            if end < n and _is_eatable_punct(right) and not _is_open_bracket(right) \
                    and not _is_close_bracket(right) and right not in _EAT_AMBIGUOUS:
                end += 1
                while end < n and _is_eat_space(text[end]):
                    end += 1
        return start, end

    def _pick(self, old: str, rng: random.Random, salt: int) -> str:
        options = self.rules.get(old)
        if not options:
            # 内部状态不一致（rules 与 _rule_pattern 没同步重建）时的兜底：
            # 原样返回，绝不抛 KeyError 打断整轮回复。
            return old
        if len(options) == 1:
            return options[0]
        if self.per_occurrence:
            return rng.choice(options)              # 每次出现独立随机
        # 每轮只选一个：由 salt + 原词决定，所有块/所有遍数结果一致
        index = (zlib.crc32(old.encode("utf-8", "surrogatepass")) ^ salt) % len(options)
        return options[index]

    def _sub_guarded(self, text: str, rng: random.Random, salt: int) -> str:
        """只有「豁免 / 守卫」时的路径：仍然走 ``re.sub``（扫描交给 C）。

        这两者都只是「跳过」，不改动区间，因此可以在回调里原样返回 match ——
        比 Python 手工拼字符串快一倍以上，最坏情况也更省内存。
        删除清理需要改动区间，只有那时才走 ``_emulate``。
        """
        exemptions = self.exemptions
        guard = self.word_boundary_guard

        def _sub(match: re.Match) -> str:
            old = match.group(0)
            if exemptions and old in exemptions:
                start, end = match.span()
                if self._exempt_hit(text, start, end, old):
                    return old
                if guard and self._guard_hit(text, start, end):
                    return old
            elif guard:
                start, end = match.span()
                if self._guard_hit(text, start, end):
                    return old
            return self._pick(old, rng, salt)

        return self._rule_pattern.sub(_sub, text)

    def _emulate(self, text: str, rng: random.Random, salt: int) -> str:
        """慢路径：豁免 / 守卫 / 清理，三者任何一项开启时走这里。

        只输出**真正会被替换**的那些命中，未命中的部分一律原样搬过去 ——
        因此它和 ``re.sub`` 的差异只有「跳过」与「加宽」，不会有别的副作用。
        """
        out: list[str] = []
        last = 0
        changed = False
        for match in self._rule_pattern.finditer(text):
            start, end = match.span()
            if start < last:                        # 已被上一处覆盖
                continue
            old = match.group(0)
            if self._exempt_pattern is not None and self._exempt_hit(text, start, end, old):
                continue
            if self.word_boundary_guard and self._guard_hit(text, start, end):
                continue
            replacement = self._pick(old, rng, salt)
            if not replacement and (self._eat_space or self._eat_punct):
                start, end = self._widen_for_delete(text, start, end)
                if start < last:
                    start = last
                # 防御：加宽理论上不会越过下一个命中点（_widen_for_delete 最多
                # 只吃相邻的一个标点+空白，互不重叠）。但若将来放宽它的规则，
                # 越过就会造成「本处吃掉下一处、finditer 游标还停在原处」的
                # 重复处理。这里保留一层检查，代价是每个删除命中一次 search；
                # 实测 4 万命中点仍是线性，可接受。
                if end > match.end():
                    nxt = self._rule_pattern.search(text, match.end())
                    if nxt is not None and end > nxt.start():
                        continue
            out.append(text[last:start])
            out.append(replacement)
            last = end
            changed = True
        if not changed:
            return text
        out.append(text[last:])
        return "".join(out)

    def _replace_segment(self, seg: str, rng: random.Random, salt: int) -> str:
        """在一个纯文本片段里做单遍替换。

        先在**反转义后**的文本上匹配（这样规则里的 ``&``、``<`` 和用户看到的
        字符一致，也不会把 ``&amp;`` 里的 ``amp`` 当成正文改掉），命中后再统一
        转义回去。没命中就原样返回，绝不动已有的实体写法。

        三个防误伤特性（豁免 / 词边界守卫 / 删除清理）**全部关闭**时仍然走
        ``re.sub`` 快路径：这是热路径，不能为了新功能给所有人加开销。
        """
        if not seg:
            return seg
        decoded = html.unescape(seg)

        if (self._exempt_pattern is None and not self.word_boundary_guard
                and not self._eat_space and not self._eat_punct):
            new = self._rule_pattern.sub(lambda m: self._pick(m.group(0), rng, salt), decoded)
        elif not (self._eat_space or self._eat_punct):
            new = self._sub_guarded(decoded, rng, salt)
        else:
            new = self._emulate(decoded, rng, salt)
        if new == decoded:
            return seg
        return xml_escape(new)

    def _rewrite_plain(self, text: str, rng: random.Random, salt: int) -> str:
        """纯文本片段内做单遍替换；代码围栏内保持原样。"""
        if not self._rule_pattern or not text:
            return text
        if "```" not in text:
            return self._replace_segment(text, rng, salt)
        parts = text.split("```")
        for i in range(0, len(parts), 2):
            parts[i] = self._replace_segment(parts[i], rng, salt)
        return "```".join(parts)

    def _rewrite_fragment(self, text: str, rng: random.Random, salt: int) -> str:
        """对一个片段做标签栈感知的替换（标签名/属性/功能标签值不动）。"""
        out: list[str] = []
        stack: list[str] = []
        pos = 0
        for start, end in _iter_tag_spans(text):
            chunk = text[pos:start]
            if chunk and (not stack or stack[-1] == "text"):
                out.append(self._rewrite_plain(chunk, rng, salt))
            else:
                out.append(chunk)

            token = text[start:end]
            out.append(token)
            pos = end

            if token.startswith("</"):
                if not stack:
                    # 退化输入（成千上万个孤立 </msg>）时省掉标签名解析
                    continue
                name = token[2:].strip(">").strip().split()[0] if token[2:].strip(">").strip() else ""
                name = name.lower()
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i] == name:
                        del stack[i:]
                        break
            elif token.startswith("<!") or token.startswith("<?"):
                continue
            elif token.endswith("/>"):
                continue
            else:
                name = token[1:].strip(">").strip().split()[0] if token[1:].strip(">").strip() else ""
                stack.append(name.lower())

        tail = text[pos:]
        if tail and (not stack or stack[-1] == "text"):
            out.append(self._rewrite_plain(tail, rng, salt))
        else:
            out.append(tail)
        return "".join(out)

    def _rewrite_text_nodes(self, xml_text: str, seed: int | None = None) -> str:
        """按 ``<msg>`` 块分别改写；同一个块用固定种子，保证多遍处理结果一致。

        为什么按块：acc 抢发的段、已发台账、最终 text_response 会分别走三次改写，
        只有"同一个块文本 + 同一个种子"才能得到完全相同的结果，剥离才锚得上。
        """
        if not self._rule_pattern or not xml_text:
            return xml_text
        # 没有「同一原词多替换」时不需要随机：整段快路径（零额外开销）
        if not self._has_multi:
            return self._rewrite_fragment(xml_text, random.Random(0), 0)

        salt = seed if seed is not None else random.getrandbits(32)
        # 非 acc 路径：整段一个随机源即可；acc 需要按 <msg> 块播种，
        # 保证抢发段 / 台账 / 最终正文三遍得到完全相同的结果
        if seed is None:
            return self._rewrite_fragment(xml_text, random.Random(salt), salt)

        out: list[str] = []
        for _is_msg, piece in self._split_msg_blocks(xml_text, keep_gaps=True):
            if not piece:
                continue
            mix = (zlib.crc32(piece.encode("utf-8", "surrogatepass")) ^ (salt & 0xFFFFFFFF)) & 0xFFFFFFFF
            out.append(self._rewrite_fragment(piece, random.Random(mix), salt))
        return "".join(out)

    # ================= 过滤器 =================

    @staticmethod
    def _split_msg_blocks(text: str, keep_gaps: bool = False) -> list[tuple[bool, str]]:
        """按深度配对切出 ``<msg>`` 块与散段，顺序保持。

        keep_gaps=True 时保留块之间的空白（改写路径需要逐字节保真）。
        """
        segments: list[tuple[bool, str]] = []
        pos = 0
        length = len(text)
        while pos < length:
            match = _MSG_OPEN_RE.search(text, pos)
            if not match:
                tail = text[pos:]
                if tail and (keep_gaps or tail.strip()):
                    segments.append((False, tail))
                break
            if match.start() > pos:
                gap = text[pos:match.start()]
                if gap and (keep_gaps or gap.strip()):
                    segments.append((False, gap))
            if match.group(1) == "/":
                segments.append((True, match.group(0)))
                pos = match.end()
                continue
            depth = 1
            scan = match.end()
            closed = False
            while depth > 0:
                nxt = _MSG_ANY_RE.search(text, scan)
                if not nxt:
                    break
                if nxt.group(0).startswith("</"):
                    depth -= 1
                    if depth == 0:
                        segments.append((True, text[match.start():nxt.end()]))
                        pos = nxt.end()
                        closed = True
                        break
                elif nxt.group(1) == "/":
                    pass
                else:
                    depth += 1
                scan = nxt.end()
            if not closed:
                segments.append((True, text[match.start():]))
                pos = length
        return segments

    @staticmethod
    def _block_is_empty(block: str) -> bool:
        """``<msg>`` 是否「有 text 子元素、但全被替换成空」——这种块会发空气泡。

        注意：``<msg/>`` / ``<msg></msg>`` 本身就不产出消息（框架解析为 0 条），
        属于模型自己写的合法沉默，**不能删**；只有带 ``<text>`` 且内容为空的块
        才需要整块丢弃（否则 ``Text("")`` 照样会被发出去）。

        这里用字符串检查而不是 ET 解析：删除型规则会逐块调用，1000 条消息时
        ET 解析要十几毫秒，字符串检查只要 1~2ms。
        """
        if "<text" not in block:
            return False
        if not _is_visually_blank(_strip_tags(block)):
            return False
        for start, end in _iter_tag_spans(block):
            token = block[start:end]
            if token.startswith("</"):
                body = token[2:].strip(">").strip()
            elif token.endswith("/>"):
                body = token[1:].strip(">").strip("/ ").strip()
            else:
                body = token[1:].strip(">").strip()
            name = (body.split()[0] if body else "").lower()
            if name not in ("msg", "text"):
                return False
        return True

    @staticmethod
    def _sanitize_tag_name(raw: str) -> str:
        """从用户输入里取出标签名，容忍完整标签写法。

        ``<retry/>`` / ``<retry>`` / ``</retry>`` / ``retry`` / ``<retry x="1"/>``
        都会归一化成 ``retry``；含非法字符则返回空串（由调用方回落到默认值）。
        """
        value = (raw or "").strip()
        if not value:
            return ""
        if value.startswith("<"):
            # 完整标签：取尖括号里的名字，属性/自闭合/闭合斜杠都忽略
            value = value.lstrip("<").lstrip("/").strip()
            value = re.split(r"[\s/>]", value, maxsplit=1)[0]
        else:
            # 只写了名字：要求整个值就是合法名字（避免 "bad name!" 被截成 "bad"）
            value = value.strip("/").strip()
        return value if _TAG_NAME_RE.fullmatch(value or "") else ""

    def _resolve_placeholder(self) -> str:
        if self.placeholder_mode.startswith("空内容"):
            return ""
        if self.placeholder_mode.startswith("<msg"):
            return "<msg/>"

        name = self._sanitize_tag_name(self.placeholder_tag_raw) or DEFAULT_PLACEHOLDER_TAG

        # 只有**根级**注册标签会被框架当作 RootTagAction 执行；msg 级同名标签
        # 在根位置本来就会被忽略，不需要改名。
        if name not in self._root_tags:
            return f"<{name}/>"

        fallback = (
            self._sanitize_tag_name(self.placeholder_fallback_raw)
            or FALLBACK_PLACEHOLDER_TAG
        )
        if fallback not in self._root_tags:
            if ("fallback", name, fallback) not in self._warned_placeholder:
                self._warned_placeholder.add(("fallback", name, fallback))
                logger.warning(
                    "[输出改写器] 占位标签 <%s> 与已注册根标签冲突，改用 <%s>",
                    name, fallback,
                )
            return f"<{fallback}/>"

        if self.placeholder_msg_fallback:
            if ("msg", name, fallback) not in self._warned_placeholder:
                self._warned_placeholder.add(("msg", name, fallback))
                logger.warning(
                    "[输出改写器] 占位标签 <%s> 与备选 <%s> 都和根级标签撞名，按配置退回 <msg/>",
                    name, fallback,
                )
            return "<msg/>"

        # 默认不自动退回 <msg/>：仍然输出用户配置的备选标签。
        # 若它确实是某个根级标签，框架会执行它 —— 这是用户显式选择的结果，只告警。
        if ("keep", name, fallback) not in self._warned_placeholder:
            self._warned_placeholder.add(("keep", name, fallback))
            logger.warning(
                "[输出改写器] 占位标签 <%s> 与备选 <%s> 都和根级标签撞名；"
                "按配置不退回 <msg/>，仍输出 <%s>（同名根标签可能被执行）",
                name, fallback, fallback,
            )
        return f"<{fallback}/>"

    def _filter_or_placeholder(self, text: str, use_placeholder: bool = True) -> str:
        segments = self._split_msg_blocks(text)
        msg_blocks = [piece for is_msg, piece in segments if is_msg]
        if not msg_blocks:
            # 整段裸文本（模型忘了写 <msg>）：整条命中时同样要拦。
            # 带 root 标签的散段不会命中（_visible 会带上标签里的值），不会被误删。
            if use_placeholder and self._matches_normalized(self._normalize(text)):
                return self._resolve_placeholder()
            return text

        # 1) 整条回复（所有 <msg> 的可见文本拼起来）命中
        # 两条 msg 可能是同一句话被模型拆开的：空格拼接与直接拼接都试一次。
        # 每块只归一化一次，后面逐块判定直接复用（1000 条消息时省 2/3 开销）。
        probes = {i: self._normalize(piece) for i, (is_msg, piece) in enumerate(segments) if is_msg}
        joined_space = " ".join(probes.values())
        joined_raw = "".join(probes.values())
        if self._matches_normalized(joined_space) or self._matches_normalized(joined_raw):
            others = "".join(piece for is_msg, piece in segments if not is_msg)
            # 同时存在 root 标签时不再追加占位：两个裸块会让 xml 修复器把
            # 整段当"末尾散段"包进 <msg>，root 级标签会被降级（父级不符而失效）。
            if others.strip() or not use_placeholder:
                return others
            return self._resolve_placeholder()

        # 2) 逐块判定：命中整块删除（保持 <msg> 数与链数同步）
        kept: list[str] = []
        removed = 0
        remaining = 0
        for i, (is_msg, piece) in enumerate(segments):
            if is_msg and self._matches_normalized(probes.get(i, "")):
                removed += 1
                continue
            if is_msg:
                remaining += 1
            kept.append(piece)

        if not removed:
            return text
        if not remaining:
            others = "".join(piece for is_msg, piece in segments if not is_msg)
            if others.strip() or not use_placeholder:
                return others
            return self._resolve_placeholder()
        return "".join(kept)

    def _drop_empty_blocks(self, text: str) -> str:
        """删掉替换后已经空掉的 <msg>（否则会发出一条空气泡）。"""
        segments = self._split_msg_blocks(text)
        if not any(is_msg and self._block_is_empty(piece) for is_msg, piece in segments):
            return text
        return "".join(piece for is_msg, piece in segments if not (is_msg and self._block_is_empty(piece)))

    # ================= 主流程 =================

    @staticmethod
    def _is_parseable(text: str) -> bool:
        try:
            ET.fromstring(f"<root>{text}</root>")
            return True
        except Exception:
            return False

    def _transform(self, raw: str, *, allow_filter: bool = True, use_placeholder: bool = True,
                   seed: int | None = None) -> str:
        # 超大输出直接放弃改写：宁可这一轮不替换，也不让事件循环长时间被占住。
        if len(raw) > MAX_OUTPUT_CHARS:
            if not self._oversize_warned:
                self._oversize_warned = True
                logger.warning("[输出改写器] 输出过大（%d 字符），跳过改写（后续同类只记 debug）", len(raw))
            else:
                logger.debug("[输出改写器] 输出过大（%d 字符），跳过改写", len(raw))
            return raw
        # ★ 先过滤、后替换：过滤必须对着模型的原文判定。
        #   否则一条「回答→答复」的替换规则会把罐头话术改掉，滤网永远不命中。
        text = raw
        if self.filter_enabled and allow_filter:
            text = self._filter_or_placeholder(text, use_placeholder=use_placeholder)

        if self._rule_pattern:
            new = self._rewrite_text_nodes(text, seed)
            if new != text and self._has_deletions:
                # 只有「删除型规则」真的可能把某个 <msg> 的 text 掏空；
                # 普通替换不可能让非空文本变空，省掉逐块解析。
                new = self._drop_empty_blocks(new)
            text = new
        return text

    @on.llm_request(priority=Priority.LOW)
    async def cache_registered_tags(self, event, req, tag_set, *_):
        """缓存已注册标签名，供自定义占位标签撞名检测。

        acc 的引擎工厂是在请求发出时创建的，所以协同必须在这里挂，
        否则要等到下一轮才生效。
        """
        self._try_attach_acc()
        try:
            self._root_tags = {t.name for t in tag_set.get_all_root()}
        except Exception:
            logger.debug("[输出改写器] 标签缓存失败（忽略）", exc_info=True)

    @on.llm_response(priority=Priority.HIGH + 10)
    async def rewrite_response(self, event: KiraMessageBatchEvent, resp: LLMResponse, *_):
        if not self.enabled:
            return
        if not self._rule_pattern and not self.filter_enabled:
            return  # 什么都没配：零侵入，连 <msg/> 都不碰
        # 插件热重载/加载顺序变化后自动重挂 acc
        self._try_attach_acc()

        raw = getattr(resp, "text_response", "") or ""
        if not isinstance(raw, str):
            # 正常路径永远是 str；非 str 说明上游插件塞了别的东西。
            # 直接跳过而不是抛异常，避免往日志里刷无意义的调用栈。
            logger.debug("[输出改写器] text_response 不是字符串（%s），跳过本轮",
                         type(raw).__name__)
            return
        if not raw or getattr(resp, "status", "success") == "error":
            return

        try:
            # 带 tool_calls 的中间步只换词，不做"整条吞掉"——
            # 那会吞掉工具前的解说，甚至打断工具循环。
            # acc 抢发时已经选过的随机变体要沿用，否则正文与已发段对不上（会重复投递）
            seed = getattr(resp, "_owr_seed", None)
            new = self._transform(raw, allow_filter=not getattr(resp, "tool_calls", None),
                                  seed=seed)
        except Exception:
            logger.exception("[输出改写器] 改写异常，保持原文")
            return

        if new == raw:
            return
        if not self._is_parseable(new):
            if self._is_parseable(raw):
                logger.warning("[输出改写器] 改写结果不可解析，已回滚原文")
            else:
                # 原文本身就解析不了（模型写了裸 < 之类）：回滚即可，不当作本插件的错误
                logger.debug("[输出改写器] 原文不可解析，跳过本轮改写")
            return

        resp.text_response = new
        logger.debug("[输出改写器] 已改写本轮输出（%d → %d 字符）", len(raw), len(new))

    # ================= acc 提速器协同 =================

    @staticmethod
    def _splice_own_layers(node, depth: int = 0):
        """把链条里「上一代本插件」的包装层摘掉（最多向下找 6 层）。

        场景：本插件先包了 acc，随后别的插件（如 xml_修复器）又包在我们外面；
        这时本插件热重载，terminate 够不到最外层，旧层会留在别人的包装里，
        新实例再包一次就会变成「旧规则 + 新规则」两层。这里在挂载/卸载时
        沿已知的包装属性把带 ``_owr_owner`` 标记的旧层剪掉。
        """
        if node is None or depth > 6:
            return node
        for attr in ("_xtf_acc_original", "_owr_original", "_acc_original"):
            inner = getattr(node, attr, None)
            if inner is None:
                continue
            if getattr(inner, "_owr_owner", None) is not None:
                try:
                    setattr(node, attr, getattr(inner, "_owr_original", None))
                    logger.info("[输出改写器] 已摘掉上一代残留的 acc 包装层")
                except Exception:
                    logger.debug("[输出改写器] 摘除残留包装失败（忽略）", exc_info=True)
                return node
            OutputRewriterPlugin._splice_own_layers(inner, depth + 1)
        return node

    def _wrap_engine_factory(self, base):
        """把一个引擎工厂包一层：引擎建好后立刻插桩（改写抢发段 + 同步台账）。"""
        def make_engine(request=None):
            if not self._acc_active or not self.enabled:
                return base(request)
            engine = base(request)
            try:
                self._instrument_engine(engine)
            except Exception:
                logger.exception("[输出改写器] acc 引擎协同异常（按原引擎放行）")
            return engine

        make_engine._owr_owner = self
        make_engine._owr_original = base
        return make_engine

    def _patch_cached_proxies(self, inst) -> int:
        """把 acc **已经建好并缓存**的流式代理也重定向到我们的工厂。

        为什么必须做这一步：
        ``LLMClientProxy(client, plugin._make_engine)`` 在**创建那一刻**就把工厂
        方法存进了 ``_engine_factory``，之后我们再替换 ``inst._make_engine``，
        对**已缓存的代理没有任何影响** ⇒ 抢发段完全绕过改写：
          · 群里看到的仍是原文（示例：历史已是「行行」，群里还是「行行 我不接」）
          · 台账里记的也是原文 ⇒ 与改写后的正文对不上 ⇒ acc 报
            「台账 N 段，实际只剥掉 0 段」，那一段会被框架再发一次（重复消息）
        代理缓存按 (provider, model) 长期复用，所以不修这一步，热更新之后
        绝大多数请求都走老引擎。
        """
        cache = getattr(inst, "_proxy_cache", None)
        if not isinstance(cache, dict) or not cache:
            return 0
        patched = 0
        for proxy in list(cache.values()):
            try:
                cur = getattr(proxy, "_engine_factory", None)
            except Exception:
                continue
            if cur is None or getattr(cur, "_owr_owner", None) is self:
                continue
            owner = getattr(cur, "_owr_owner", None)
            base = getattr(cur, "_owr_original", cur) if owner is not None else cur
            wrapped = self._wrap_engine_factory(base)
            try:
                object.__setattr__(proxy, "_engine_factory", wrapped)
                patched += 1
                continue
            except Exception:
                pass
            try:
                proxy._engine_factory = wrapped
                patched += 1
            except Exception:
                logger.debug("[输出改写器] 重定向 acc 流式代理失败（忽略）", exc_info=True)
        return patched

    def _try_attach_acc(self) -> None:
        if not (self.enabled and (self._rule_pattern or self.filter_enabled)):
            return
        try:
            inst = self.ctx.get_plugin_inst(ACC_PLUGIN_ID)
        except Exception:
            return
        if inst is None:
            return
        current = getattr(inst, "_make_engine", None)
        if not callable(current):
            return
        if getattr(current, "_owr_owner", None) is self:
            self._acc_instance = inst
            self._acc_original = getattr(current, "_owr_original", None)
            # 已装过也要补一次：插件挂载前就缓存的代理不认新工厂。
            self._patch_cached_proxies(inst)
            return
        # 别人的包装层里可能还压着上一代本插件：先剪掉，避免新旧规则叠加
        current = self._splice_own_layers(current)
        if current is not getattr(inst, "_make_engine", None):
            inst._make_engine = current
        if self._acc_instance is inst:
            self._patch_cached_proxies(inst)
            return  # 已有别的包装层，不重复叠加

        original = getattr(current, "_owr_original", current)
        inst._make_engine = self._wrap_engine_factory(original)
        self._acc_instance = inst
        self._acc_original = original
        patched = self._patch_cached_proxies(inst)
        logger.info("[输出改写器] 已接入 acc 抢发协同（替换 + 台账同步）%s",
                    "；并重定向 %d 个已缓存的流式代理" % patched if patched else "")

    def _instrument_engine(self, engine) -> None:
        if getattr(engine, "_owr_instrumented", False):
            return
        salt = random.getrandbits(32)
        original_emit = getattr(engine, "emit", None)
        if callable(original_emit):
            async def emit_rewritten(seg):
                if not self.enabled or not self._acc_active:
                    return await original_emit(seg)
                try:
                    new = self._transform(seg, allow_filter=self.filter_enabled,
                                          use_placeholder=False, seed=salt)
                except Exception:
                    logger.exception("[输出改写器] acc 抢发段改写异常（按原段放行）")
                    return await original_emit(seg)
                if not new.strip():
                    # 整段被过滤：视为已消费但不投递，保住 acc 的防重复台账
                    return True
                return await original_emit(new)

            engine.emit = emit_rewritten

        previous = getattr(engine, "on_complete", None)

        def complete(resp):
            if not self._acc_active:
                if previous is not None:
                    previous(resp)
                return
            try:
                segs = resp.__dict__.get("_accel_early_sent_segments")
                if isinstance(segs, list):
                    # 与 text_response 用同一套变换（含同一组随机选择），
                    # 保证 strip_by_content 仍能锚定、不重复投递
                    resp.__dict__["_accel_early_sent_segments"] = [
                        self._transform(seg, allow_filter=self.filter_enabled,
                                        use_placeholder=False, seed=salt)
                        for seg in segs
                    ]
                resp.__dict__["_owr_seed"] = salt
            except Exception:
                logger.exception("[输出改写器] acc 台账同步异常（保留原台账）")
            if previous is not None:
                previous(resp)

        engine.on_complete = complete
        engine._owr_instrumented = True

    def _detach_acc(self) -> None:
        inst, original = self._acc_instance, self._acc_original
        if inst is not None:
            try:
                current = getattr(inst, "_make_engine", None)
                if getattr(current, "_owr_owner", None) is self:
                    inst._make_engine = getattr(current, "_owr_original", original)
                elif current is not None:
                    # 我们被别的插件包在里面：沿链条把本层剪掉
                    self._splice_own_layers(current)
            except Exception:
                logger.debug("[输出改写器] acc 协同卸载跳过", exc_info=True)
            # 已缓存的代理也要还原，否则插件卸载后它们还指向我们的包装
            cache = getattr(inst, "_proxy_cache", None)
            if isinstance(cache, dict):
                for proxy in list(cache.values()):
                    try:
                        cur = getattr(proxy, "_engine_factory", None)
                        if getattr(cur, "_owr_owner", None) is self:
                            restored = getattr(cur, "_owr_original", cur)
                            try:
                                object.__setattr__(proxy, "_engine_factory", restored)
                            except Exception:
                                proxy._engine_factory = restored
                    except Exception:
                        logger.debug("[输出改写器] 还原 acc 代理失败（忽略）", exc_info=True)
        self._acc_active = False
        self._acc_instance = self._acc_original = None

    # ================= 生命周期 =================

    async def initialize(self):
        self._config_path = self._resolve_config_path()
        self._rebuild_rules()
        if self.tools_enabled:
            self._register_tool()
        else:
            self._remove_stale_tool()
        logger.info(
            "[输出改写器] 已加载：%d 条替换项（配置 %d / bot %d），过滤=%s，工具=%s，命令=%s",
            len(self.rules), len(self._config_rules), len(self._tool_rules),
            "开" if self.filter_enabled else "关",
            "开" if self.tools_enabled else "关",
            "开" if self.commands_enabled else "关",
        )

    async def terminate(self):
        self._unregister_tool()
        self._detach_acc()
        logger.info("[输出改写器] 已卸载")
