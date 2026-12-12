"""防误伤（豁免）·按词匹配·删除清理 —— 专项自检

用法：

    PYTHONPATH=/path/to/KiraAI:. python3 tests/test_exempt.py

覆盖：
  形状语言（* ** ? 转义 全角）、字簇、前后缀、非法形状、优先级、
  与替换/随机/过滤/acc 的交互、写回一致性、性能守卫。
"""

import os
import sys
import tempfile
import time

os.chdir(tempfile.mkdtemp(prefix="owr_ex_test_"))
os.makedirs(os.path.join(os.getcwd(), "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import main as owr  # noqa: E402
from main import _self_check_shape  # noqa: E402

PASS = 0
FAIL = 0
FAILED = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"  {detail}" if detail else ""))


def mk(cfg=None):
    base = {"enabled": True}
    if cfg:
        base.update(cfg)
    return owr.OutputRewriterPlugin(None, base)


def sub(plugin, text):
    """只对裸文本跑一遍 _replace_segment（跳过 XML 层，看纯匹配语义）。"""
    import html as _html
    p = plugin
    out = p._replace_segment(_html.escape(text, quote=False), __import__("random").Random(0), 0)
    return _html.unescape(out)


def run(plugin, text):
    return plugin._transform("<msg><text>%s</text></msg>" % text)


def body(out):
    """<msg><text>X</text></msg> → X，方便断言。"""
    if out.startswith("<msg><text>") and out.endswith("</text></msg>"):
        return out[len("<msg><text>"):-len("</text></msg>")]
    return out


def main():
    print("[1] 形状解析：位置")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认*"]})
    check("后缀形状被记录", p.exemptions.get("我认") is not None, p.exemptions)
    check("无规则的原词不进监控表", owr.OutputRewriterPlugin(
        None, {"enabled": True, "exemptions": ["无关/无关*"]}).exemptions == {})

    print("[2] * = 一个字")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认*"]})
    check("* 覆盖 1 字：我认为", body(run(p, "我认为")) == "我认为")
    check("* 覆盖 1 字：我认识", body(run(p, "我认识")) == "我认识")
    check("* 保护「我认认真真」（后面还有字）", body(run(p, "我认认真真")) == "我认认真真")
    check("* 不吃标点：我认，", body(run(p, "我认，")) == "，")
    check("* 不吃空格：我认 了", body(run(p, "我认 了")) == " 了")
    check("* 单字仍然删：我认", body(run(p, "我认")) == "")

    print("[3] ** = 两个字")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认**"]})
    check("** 不覆盖 1 字", body(run(p, "我认为")) == "为")
    check("** 覆盖 2 字", body(run(p, "我认认真")) == "我认认真")
    check("** 覆盖 2 字（他）", body(run(p, "我认识他")) == "我认识他")

    print("[4] _ = 一个非空白")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认_"]})
    check("_ 吃中文标点", body(run(p, "我认。")) == "我认。")
    check("_ 吃汉字", body(run(p, "我认为")) == "我认为")
    check("_ 不吃空格", body(run(p, "我认 了")) == " 了")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认_"]})
    check("_ 吃 emoji", body(run(p, "我认😀")) == "我认😀")
    check("_ 在段尾不误匹配", body(run(p, "我认")) == "")
    # ? / ？ 退回字面量：用户敲什么就是什么，没有全角半角歧义
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认?"]})
    check("半角 ? 是字面", body(run(p, "我认?")) == "我认?")
    check("半角 ? 不匹配全角", body(run(p, "我认？")) == "？")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认？"]})
    check("全角 ？ 是字面", body(run(p, "我认？")) == "我认？")
    check("全角 ？ 不匹配半角", body(run(p, "我认?")) == "?")
    p = mk({"replacements": ["我认/"], "exemptions": [r"我认/我认\_"]})
    check(r"\_ 表示字面下划线", body(run(p, "我认_")) == "我认_")

    print("[5] 前缀形状")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/*我认"]})
    check("前缀 1 字：你我认", body(run(p, "你我认")) == "你我认")
    check("前缀不覆盖：我认罪", body(run(p, "我认罪")) == "罪")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/*我认*"]})
    check("前后各 1 字", body(run(p, "你我认了")) == "你我认了")
    check("只有前缀不成立", body(run(p, "我认了")) == "了")

    print("[6] 精确字面 + 转义")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认同"]})
    check("精确放过 我认同", body(run(p, "我认同")) == "我认同")
    check("精确不放过 我认为", body(run(p, "我认为")) == "为")
    p = mk({"replacements": ["我认/"], "exemptions": [r"我认/我认\*"]})
    check(r"\* 表示字面星号", body(run(p, "我认*")) == "我认*")
    check(r"\* 不放过汉字", body(run(p, "我认为")) == "为")
    p = mk({"replacements": ["我认/"], "exemptions": [r"我认/我认\?"]})
    check(r"\? 表示字面问号（兼容写法）", body(run(p, "我认?")) == "我认?")
    check(r"\? 不放过汉字", body(run(p, "我认为")) == "为")
    p = mk({"replacements": ["我认/"], "exemptions": [r"我认/我认\s"]})
    check(r"\s 表示空格", body(run(p, "我认 了")) == "我认 了")
    check(r"\s 不放过汉字", body(run(p, "我认为")) == "为")
    p = mk({"replacements": ["我认/"], "exemptions": [r"我认/我认\\"]})
    check(r"\\ 表示字面反斜杠", body(run(p, "我认\\")) == "我认\\")
    p = mk({"replacements": ["我认/"], "exemptions": [r"我认/我认\/"]})
    check(r"\/ 表示字面斜杠", body(run(p, "我认/")) == "我认/")

    print("[7] 全角不当通配")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认＊"]})
    check("全角＊是字面（不放过汉字）", body(run(p, "我认为")) == "为")
    check("全角＊匹配自身", body(run(p, "我认＊")) == "我认＊")

    print("[8] 字簇")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认*"]})
    check("组合字符算 1 字", body(run(p, "我认e\u0301")) == "我认e\u0301")
    p2 = mk({"replacements": ["我认/"], "exemptions": ["我认/我认_"]})
    check("ZWJ 家族算 1 个", body(run(p2, "我认\U0001F468\u200d\U0001F469\u200d\U0001F467"))
          == "我认\U0001F468\u200d\U0001F469\u200d\U0001F467")
    check("肤色修饰算 1 个", body(run(p2, "我认\U0001F44D\U0001F3FD")) == "我认\U0001F44D\U0001F3FD")

    print("[9] 多形状 = 并集")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认*", "我认/我认可"]})
    check("第一条命中", body(run(p, "我认为")) == "我认为")
    check("第二条命中", body(run(p, "我认可")) == "我认可")
    check("都不命中则删", body(run(p, "我认")) == "")

    print("[9.5] 问号是普通字符，不参与通配")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认?"]})
    check("? 规则不会放过汉字", body(run(p, "我认为")) == "为")
    check("? 规则只放过字面 ?", body(run(p, "我认?")) == "我认?")
    p = mk({"replacements": ["为什么?/"], "exemptions": ["为什么?/为什么?_"]})
    check("原词含 ? 时豁免仍可用", p.exemptions.get("为什么?") is not None, p.exemptions)
    check("原词含 ? 且后缀 _", body(run(p, "为什么?啊")) == "为什么?啊")

    print("[9.6] 原词本身含通配符字符")
    # 原词含下划线：转义后可用
    p = mk({"replacements": ["a\\_b/"], "exemptions": ["a\\_b/a\\_b_"]})
    check("转义原词能匹配", body(run(p, "a_b")) == "", p.rules)
    check("转义原词的豁免生效", body(run(p, "a_bc")) == "a_bc")
    check("原词 a_b 不被当通配", body(run(p, "axb")) == "axb")
    # 原词含星号
    p = mk({"replacements": ["a\\*/"], "exemptions": ["a\\*/a\\*_"]})
    check("原词含星号能匹配", body(run(p, "a*")) == "")
    check("原词含星号的豁免生效", body(run(p, "a*了")) == "a*了")
    # 未转义写法仍然按字面处理，不误伤
    p = mk({"replacements": ["a_b/"]})
    check("未转义下划线原词照旧可用", body(run(p, "a_b")) == "")
    check("未转义下划线不匹配变体", body(run(p, "axb")) == "axb")
    # 形状里没转义 ⇒ 锚点对不上，按约定拒绝
    check("形状里忘转义则拒绝", _self_check_shape("a_b", "a_b_") is None)
    # 混合写法：替换规则不转义、豁免形状转义，键必须对得上
    p = mk({"replacements": ["a_b/"], "exemptions": ["a\\_b/a\\_b_"]})
    check("混合写法键能配对", p.exemptions.get("a_b") is not None, p.exemptions)
    check("混合写法豁免生效", body(run(p, "a_bc")) == "a_bc")
    check("混合写法短词仍删", body(run(p, "a_b")) == "")

    print("[10] 非法形状")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我*认"]})
    check("原词被打断 → 丢弃", p.exemptions.get("我认") is None, p.exemptions)
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认我认*"]})
    check("原词出现两次 → 丢弃", p.exemptions.get("我认") is None, p.exemptions)
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/星月*"]})
    check("形状不含原词 → 丢弃", p.exemptions.get("我认") is None, p.exemptions)
    p = mk({"replacements": ["我认/"], "exemptions": ["没有分隔符"]})
    check("缺少分隔符 → 丢弃", p.exemptions == {})

    print("[11] 形状同原词 = 永久停用")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认"]})
    check("任何位置都不再删", body(run(p, "我认")) == "我认")
    check("但仍然生效于其他词", body(run(p, "我认罪")) == "我认罪")

    print("[12] 替换型规则同样受豁免")
    p = mk({"replacements": ["我认/我错了"], "exemptions": ["我认/我认*"]})
    check("放过更长的词", body(run(p, "我认为")) == "我认为")
    check("短词正常替换", body(run(p, "我认")) == "我错了")

    print("[13] 词边界守卫")
    p = mk({"replacements": ["我认/"], "word_boundary_guard": True})
    check("守卫：我更长的词不动", body(run(p, "我认为")) == "我认为")
    check("守卫：单字仍删", body(run(p, "我认")) == "")
    check("守卫：句尾仍删", body(run(p, "说的对 我认")) == "说的对 ")
    p = mk({"replacements": ["我认/我错了"], "word_boundary_guard": True})
    check("守卫对替换也生效", body(run(p, "我认为")) == "我认为")
    p = mk({"replacements": ["我认/"], "word_boundary_guard": True,
            "exemptions": ["我认/我认同"]})
    check("守卫 + 豁免并存", body(run(p, "我认同")) == "我认同")

    # 中文没有词分隔符：前一个字属于上一个词，不能算「粘连」
    p = mk({"replacements": ["我认/"], "word_boundary_guard": True})
    check("守卫不拦「这局我认」", body(run(p, "这局我认")) == "这局", body(run(p, "这局我认")))
    check("守卫不拦「行 这局我认 是」",
          body(run(p, "行 这局我认 是")) == "行 这局 是", body(run(p, "行 这局我认 是")))
    check("守卫仍拦「我认为」", body(run(p, "我认为")) == "我认为")
    check("守卫仍拦「我认了」", body(run(p, "我认了")) == "我认了")
    # 中英混排：拉丁字母不会粘在汉字上，必然是两个字/词
    check("守卫不拦「wc我认」", body(run(p, "wc我认")) == "wc", body(run(p, "wc我认")))
    check("守卫不拦「我a我认」", body(run(p, "我a我认")) == "我a", body(run(p, "我a我认")))
    pe = mk({"replacements": ["我认/"], "word_boundary_guard": True,
             "eat_adjacent_on_delete": "空白＋相邻标点"})
    check("守卫不拦「我a 我认」（空格一并吃掉）",
          body(run(pe, "我a 我认")) == "我a", body(run(pe, "我a 我认")))

    # 用空格分词的文字：前一个字母说明被粘连，仍要拦
    p = mk({"replacements": ["cat/dog"], "word_boundary_guard": True})
    check("拉丁文守卫仍拦 bobcat", body(run(p, "bobcat")) == "bobcat", body(run(p, "bobcat")))
    check("拉丁文独立词照常替换", body(run(p, "cat")) == "dog")
    check("拉丁文词尾拼接仍拦 cats", body(run(p, "cats")) == "cats")

    print("[14] 删除清理三档")
    p = mk({"replacements": ["我认/"]})
    check("不吃：留下空格", body(run(p, "说的对 我认")) == "说的对 ")
    p = mk({"replacements": ["我认/"], "eat_adjacent_on_delete": "只吃空白"})
    check("只吃空白：吃掉前导空格", body(run(p, "说的对 我认")) == "说的对")
    check("只吃空白：不吃标点", body(run(p, "说的对，我认。")) == "说的对，。")
    p = mk({"replacements": ["我认/"], "eat_adjacent_on_delete": "空白＋相邻标点"})
    check("吃标点：整段干净", body(run(p, "说的对，我认。")) == "说的对")
    check("吃标点：开头也不留残渣", body(run(p, "我认。")) == "")
    check("吃标点：不吃 Markdown 星号", body(run(p, "**我认**")) == "****")
    check("吃标点：成对括号整组吃掉", body(run(p, "（我认）")) == "")
    check("吃标点：成对书名号整组吃掉", body(run(p, "「我认」")) == "")
    check("吃标点：落单的右括号保留（不成对）", body(run(p, "我认）")) == "）")
    check("吃标点：落单的左括号保留（不成对）", body(run(p, "（我认")) == "（")
    check("吃标点：不吞上一句的收尾引号", body(run(p, '"你好。"我认')) == '"你好。"')
    check("吃标点：两侧普通标点各吃一个", body(run(p, "第一点，我认，第二点")) == "第一点第二点")

    # 各种 Unicode 空白都要吃掉（网页/PDF 复制常见细空格、en/em 空格）
    for _name, _cp in (("半角", 0x20), ("全角", 0x3000), ("NBSP", 0xA0),
                       ("thin", 0x2009), ("en", 0x2002), ("em", 0x2003),
                       ("narrow-nbsp", 0x202F), ("math", 0x205F)):
        check(f"吃空白：{_name}",
              body(run(p, "这局" + chr(_cp) + "我认")) == "这局",
              repr(body(run(p, "这局" + chr(_cp) + "我认"))))
    # 但**不能**吃换行（会把两行粘起来）
    for _name, _cp in (("\\n", 0x0A), ("行分隔", 0x2028)):
        check(f"不吃换行：{_name}",
              "我认" not in body(run(p, "这局" + chr(_cp) + "我认"))
              and body(run(p, "这局" + chr(_cp) + "我认")).endswith(chr(_cp)),
              repr(body(run(p, "这局" + chr(_cp) + "我认"))))
    # 冷门成对括号：内容在括号里时不能只吃左半边
    for _ch in ("〖abc〗", "〔abc〕", "〘abc〙", "｛abc｝", "〈abc〉"):
        check(f"括号不残缺：{_ch}",
              body(run(p, "我认" + _ch)) == _ch,
              repr(body(run(p, "我认" + _ch))))
    # 成对夹住原词时整套吃掉
    check("成对标点夹住（方头括号）", body(run(p, "这局〖我认〗")) == "这局")
    check("成对标点夹住（六角括号）", body(run(p, "这局〔我认〕")) == "这局")
    check("吃标点：括号里的内容不动", body(run(p, "我认（abc）")) == "（abc）")
    check("吃标点：括号里的内容不动（在前）", body(run(p, "（abc）我认")) == "（abc）")
    p = mk({"replacements": ["星月/星师傅"], "eat_adjacent_on_delete": "空白＋相邻标点"})
    check("替换不受清理影响", body(run(p, "说的对，星月。")) == "说的对，星师傅。")

    print("[15] 单遍与随机不被打乱")
    p = mk({"replacements": ["星月/星师傅", "星师傅/老师"], "exemptions": ["星月/星月*"]})
    check("仍然单遍", body(run(p, "星月")) == "星师傅")
    p = mk({"replacements": ["a/1", "a/2"], "exemptions": ["a/a*"]})
    vals = {body(run(p, "ax")) for _ in range(4)}
    check("豁免不影响非命中处", vals == {"ax"})
    outs = {body(run(p, "a")) for _ in range(30)}
    check("多候选仍随机", outs <= {"1", "2"} and len(outs) >= 1)

    print("[16] 与过滤器共存")
    canned = "Sorry, I haven't learned how to answer this question yet and cannot provide relevant information at this time."
    p = mk({"replacements": ["Sorry/SORRY"], "filter_enabled": True,
            "exemptions": ["Sorry/Sorry*"], "filter_patterns": [canned]})
    out = run(p, canned)
    check("过滤仍按原文判定", out.startswith("<retry"), out)

    print("[17] 写回与回读一致")
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, "data"), exist_ok=True)
    from pathlib import Path
    p = mk({"replacements": ["我认/"], "exemptions": [r"我认/我认\*", "我认/我认可"]})
    p._config_path = Path(d) / "cfg.json"
    p._save_lists()
    import json as _json
    saved = _json.loads(p._config_path.read_text(encoding="utf-8"))
    check("写回保留原始行", saved["exemptions"] == [r"我认/我认\*", "我认/我认可"], saved.get("exemptions"))
    p._config_path = None
    p2 = mk({"replacements": ["我认/"], "exemptions": saved["exemptions"]})
    check("回读后语义不变", body(run(p2, "我认*")) == "我认*")
    check("回读后字面仍字面", body(run(p2, "我认为")) == "为")

    print("[18] 性能守卫：无豁免时走快路径")
    p = mk({"replacements": ["我认/"]})
    check("三特性全关 ⇒ 无豁免正则", p._exempt_pattern is None and not p._eat_space
          and not p.word_boundary_guard)
    big = "正常的回复内容，没有任何命中点。" * 4000
    t0 = time.perf_counter()
    for _ in range(5):
        p._replace_segment(big, __import__("random").Random(0), 0)
    base = (time.perf_counter() - t0) / 5
    p2 = mk({"replacements": ["我认/"], "exemptions": ["我认/我认*"]})
    t0 = time.perf_counter()
    for _ in range(5):
        p2._replace_segment(big, __import__("random").Random(0), 0)
    with_ex = (time.perf_counter() - t0) / 5
    check("无命中时开销可忽略（<3ms）", base < 0.003, f"{base*1000:.2f}ms")
    check("加豁免后无数量级退化（<3 倍）", with_ex < base * 3 + 0.002,
          f"{base*1000:.2f}ms → {with_ex*1000:.2f}ms")

    print("[18.5] 改写范围（功能标签/属性/围栏不动）")
    p = mk({"replacements": ["星月/星师傅"]})
    keep = [
        '<msg><reasoning>星月</reasoning><text>星月</text></msg>',
        '<msg><ignore>星月</ignore><text>星月</text></msg>',
        '<msg><text>星月</text><img path="星月.png"/></msg>',
        '<msg><at>星月</at><text>星月</text></msg>',
        '<msg><emoji>星月</emoji><text>星月</text></msg>',
    ]
    for src in keep:
        out = p._transform(src)          # src 已带 <msg>，不能再套一层
        check(f"非文本节点不动：{src[:28]}", out.count("星师傅") == 1, out)
    fenced = "<msg><text>```\n星月\n```</text></msg>"
    check("代码围栏内一处都不改", p._transform(fenced) == fenced, p._transform(fenced))
    p2 = mk({"replacements": ["星月/星师傅"]})
    check("行内单反引号内的词会被改（已知行为）",
          body(run(p2, "`星月`")) == "`星师傅`")

    print("[18.7] 幂等 / 播种一致性 / 历史稳定")
    import random as _r
    bad_idem = 0
    for i in range(150):
        rr = _r.Random(i)
        pl = mk({
            "replacements": ["星月/星师傅", "我认/", "a/b"],
            "exemptions": ["星月/星月儿"],
            "word_boundary_guard": rr.random() < 0.5,
            "eat_adjacent_on_delete": rr.choice(["不吃", "只吃空白", "空白＋相邻标点"]),
        })
        alpha = ["星月", "我认", "星月儿", "a", "，", "。", " ", "好"]
        t = "<msg><text>" + "".join(rr.choice(alpha) for _ in range(rr.randint(0, 20))) + "</text></msg>"
        if pl._transform(t) != pl._transform(pl._transform(t)):
            bad_idem += 1
    check("150 例改写幂等", bad_idem == 0, f"非幂等 {bad_idem}")

    # 分块处理必须等于整体处理（acc 抢发/台账/正文三遍一致的根基）
    pm = mk({"replacements": ["星月/甲", "星月/乙", "星月/丙"],
             "exemptions": ["星月/星月儿"], "random_per_occurrence": True})
    seg1, seg2 = "<msg><text>星月 星月</text></msg>", "<msg><text>星月儿 星月</text></msg>"
    bad_seed = 0
    for seed in range(60):
        if pm._transform(seg1, seed=seed) + pm._transform(seg2, seed=seed) \
                != pm._transform(seg1 + seg2, seed=seed):
            bad_seed += 1
    check("60 个 seed 分块≡整体", bad_seed == 0, f"{bad_seed} 处不一致")

    print("[19] 最坏情况不崩")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认*"],
            "eat_adjacent_on_delete": "空白＋相邻标点"})
    worst = "我认，" * 20000          # 每个命中点都带可吃标点，逼加宽逻辑跑满
    t0 = time.perf_counter()
    out = p._replace_segment(worst, __import__("random").Random(0), 0)
    dt = time.perf_counter() - t0
    check("4 万命中点 + 全开清理 <2s", dt < 2.0, f"{dt*1000:.1f}ms")
    check("最坏情况结果正确", out == "")

    print()
    print("=" * 56)
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    print("=" * 56)
    if FAIL:
        print("失败项：", ", ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
