"""模糊测试：随机 Unicode + 随机规则组合，要求「不抛异常、不变形、可解析」。

用法：PYTHONPATH=/path/to/KiraAI:. python3 tests/fuzz_exempt.py
"""

import os
import random
import sys
import tempfile
import xml.etree.ElementTree as ET

os.chdir(tempfile.mkdtemp(prefix="owr_fuzz_"))
os.makedirs(os.path.join(os.getcwd(), "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as owr  # noqa: E402

ALPHABET = list("我认为了识同罪可错，。！？、；：（）「」《》〖〗〔〕｛｝«»…—·\"'*?\\/ -_~`#\n\t")
ALPHABET += ["\u3000", "\u00a0", "\u2009", "\u2002", "\u2003", "\u202f", "\u205f", "\u2028"]
ALPHABET += ["😀", "👍🏽", "👨\u200d👩\u200d👧", "e\u0301", "\u3000", "\u00a0", "a", "1", "１"]
SHAPES = ["我认/我认*", "我认/我认**", "我认/*我认", "我认/*我认*", "我认/我认_",
          "我认/我认同", "我认/我认?", "我认/我认？", r"我认/我认\*",
          r"我认/我认\s", "我认/我认", "认/*认_", "了/了*", r"我认/我认\\"]
EATS = ["不吃", "只吃空白", "空白＋相邻标点"]
RULES = ["我认/", "我认/我错了", "我认/1", "认/", "了/", "*/*"]

SEEDS = 4000
bad = 0
crashes = 0

for i in range(SEEDS):
    rnd = random.Random(i)
    cfg = {
        "enabled": True,
        "replacements": rnd.sample(RULES, rnd.randint(1, 3)),
        "exemptions": rnd.sample(SHAPES, rnd.randint(0, 3)),
        "word_boundary_guard": rnd.random() < 0.5,
        "eat_adjacent_on_delete": rnd.choice(EATS),
        "random_per_occurrence": rnd.random() < 0.5,
    }
    p = owr.OutputRewriterPlugin(None, cfg)
    n = rnd.randint(0, 120)
    text = "".join(rnd.choice(ALPHABET) for _ in range(n))
    payload = "<msg><text>%s</text></msg>" % (
        __import__("xml.sax.saxutils", fromlist=["escape"]).escape(text))
    try:
        out = p._transform(payload)
    except Exception as exc:                       # noqa: BLE001
        crashes += 1
        if crashes <= 5:
            print(f"  CRASH #{i}: {exc!r}\n    cfg={cfg}\n    text={text!r}")
        continue
    try:
        ET.fromstring("<root>%s</root>" % out)
    except Exception as exc:                       # noqa: BLE001
        bad += 1
        if bad <= 5:
            print(f"  BAD XML #{i}: {exc!r}\n    text={text!r}\n    out={out!r}")
        continue
    # <msg> 数不得变化（message_id 错位的硬约束）
    if out.count("<msg>") != payload.count("<msg>"):
        # 允许整块被删空（0 个 <msg>），但不允许凭空多出
        if out.count("<msg>") > payload.count("<msg>"):
            bad += 1
            print(f"  MSG 增加 #{i}: {payload!r} -> {out!r}")

print(f"fuzz: {SEEDS} 例，崩溃 {crashes}，不可解析/变形 {bad}")
sys.exit(1 if (crashes or bad) else 0)
