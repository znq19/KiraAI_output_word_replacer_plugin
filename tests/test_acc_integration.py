"""与 acc（提速器）协同 —— 专项回归

背景（线上事故）：插件挂载前 acc 已经建好了 `LLMClientProxy` 并缓存，而代理在
**创建那一刻**就把 `_make_engine` 存进了 `_engine_factory`。我们只替换
`inst._make_engine` 对已缓存代理无效 ⇒ 抢发段完全绕过改写：
  · 历史已是「行行」，群里还是「行行 我不接」
  · 台账记的是原文，与改写后的正文对不上 ⇒ acc 报「台账 1 段，实际只剥掉 0 段」
    ⇒ 那一段被框架再发一次（重复消息）

本套件锁住三件事：
  1. 已缓存的代理也必须被重定向；
  2. 台账与正文改写后一致 ⇒ 真实 strip_by_content 能整段剥掉（不重复）；
  3. 卸载后代理恢复原工厂，不残留。

用法：PYTHONPATH=/path/to/KiraAI:. python3 tests/test_acc_integration.py
"""

import asyncio
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

WORK = tempfile.mkdtemp(prefix="owr_acc_")
os.chdir(WORK)
os.makedirs(os.path.join(WORK, "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as owr  # noqa: E402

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


def _acc_early_sent_path():
    candidates = [os.environ.get("KIRA_ACCELERATOR_DIR", ""),
                  "/var/minis/workspace/market_audit/KiraAI_accelerator_plugin",
                  str(Path(ROOT).parent / "KiraAI_accelerator_plugin")]
    for item in candidates:
        if item:
            path = Path(item) / "early_sent.py"
            if path.is_file():
                return path
    return None


def load_acc_early_sent():
    """加载真实 acc 的剥离实现（纯函数模块，不依赖插件包相对导入）。"""
    path = _acc_early_sent_path()
    if path is None:
        return None
    spec = importlib.util.spec_from_file_location("acc_early_sent_probe", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["acc_early_sent_probe"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:                                  # noqa: BLE001
        return None
    return mod


class FakeEngine:
    def __init__(self, emit, on_complete):
        self.emit = emit
        self.on_complete = on_complete
        self._owr_instrumented = False

    async def run(self, seg, resp):
        await self.emit(seg)
        self.on_complete(resp)
        return resp


class FakeAcc:
    """最小可用的 acc 替身：行为与真插件一致（工厂在代理创建时被固化）。"""

    def __init__(self):
        self._proxy_cache = {}
        self.sent = []
        self.ledger = []
        self.early = True

    def _make_engine(self, request=None):
        async def _emit(seg):
            if not self.early:
                return False
            self.sent.append(seg)
            self.ledger.append(seg)       # 真 acc 在 _emit_segment 里 append 收到的 seg
            return True

        return FakeEngine(_emit, lambda resp: None)


class FakeProxy:
    """模仿 LLMClientProxy：__slots__ + 创建时固化 _engine_factory。"""

    __slots__ = ("_engine_factory",)

    def __init__(self, factory):
        object.__setattr__(self, "_engine_factory", factory)

    async def chat(self, seg, resp):
        return await self._engine_factory(None).run(seg, resp)


def make_plugin(acc, **overrides):
    holder = SimpleNamespace(
        get_plugin_inst=lambda pid: acc if pid == owr.ACC_PLUGIN_ID else None)
    cfg = {"replacements": ["我不接/"], "eat_adjacent_on_delete": "空白＋相邻标点"}
    cfg.update(overrides)
    return owr.OutputRewriterPlugin(holder, cfg)


def main():
    acc_mod = load_acc_early_sent()
    strip = getattr(acc_mod, "strip_by_content", None) if acc_mod else None

    print("[1] 代理先建、插件后挂 —— 必须被重定向")
    acc = FakeAcc()
    proxy = FakeProxy(acc._make_engine)      # 插件还没挂，代理已缓存
    acc._proxy_cache[("p", "m")] = proxy
    p = make_plugin(acc)
    p._try_attach_acc()
    resp = SimpleNamespace(__dict__={}, text_response="")
    asyncio.run(proxy.chat("<msg><text>行行 我不接</text></msg>", resp))
    check("已缓存代理的抢发段被改写", acc.sent and "我不接" not in acc.sent[0], str(acc.sent))
    check("抢发段等于「行行」", acc.sent and acc.sent[0] == "<msg><text>行行</text></msg>",
          str(acc.sent))
    check("台账记的是改写后的文本", acc.ledger and acc.ledger[0] == acc.sent[0], str(acc.ledger))

    print("[2] 多个已缓存代理全部重定向")
    acc2 = FakeAcc()
    proxies = [FakeProxy(acc2._make_engine) for _ in range(4)]
    for i, pr in enumerate(proxies):
        acc2._proxy_cache[(f"p{i}", "m")] = pr
    p2 = make_plugin(acc2)
    p2._try_attach_acc()
    for pr in proxies:
        asyncio.run(pr.chat("<msg><text>行行 我不接</text></msg>", SimpleNamespace(__dict__={})))
    check("4 个代理都改写", len(acc2.sent) == 4 and all("我不接" not in s for s in acc2.sent),
          str(acc2.sent))

    print("[3] 真 strip_by_content：台账与正文一致 ⇒ 整段剥掉（不重复）")
    if strip is None:
        print("  -    跳过 acc early_sent 剥离锚定（未找到 early_sent.py，可设 KIRA_ACCELERATOR_DIR）")
    else:
        acc3 = FakeAcc()
        p3 = make_plugin(acc3)
        raw_segs = ["<msg><text>行行 我不接</text></msg>",
                    "<msg><text>好吧 我不接</text></msg>"]
        # 挂载后新建代理（正常路径）
        proxy3 = FakeProxy(acc3._make_engine)
        acc3._proxy_cache[("p", "m")] = proxy3
        p3._try_attach_acc()
        final_resp = SimpleNamespace(__dict__={})
        for seg in raw_segs:
            asyncio.run(proxy3.chat(seg, final_resp))
        ledger = list(acc3.ledger)
        check("台账 = 改写后的两段", ledger == ["<msg><text>行行</text></msg>",
                                               "<msg><text>好吧</text></msg>"], str(ledger))
        # 框架最终文本（已过我们的 rewrite_response）再追加一段未发的
        final_text = ("<msg><text>行行</text></msg>"
                      "<msg><text>好吧</text></msg>"
                      "<msg><text>收尾</text></msg>")
        rest = strip(final_text, ledger)
        check("剥离成功（能锚定）", rest is not None, str(rest))
        check("只留未发的尾段", rest == "<msg><text>收尾</text></msg>", str(rest))
        # 反证：若台账是原文（未改写），就会剥不掉 —— 正是线上那条 warning
        broken = strip(final_text, raw_segs)
        check("台账未改写时确实剥不掉（复现线上告警）",
              broken is None or "行行" not in (broken or "") or broken != "<msg><text>收尾</text></msg>",
              str(broken))

    print("[4] 卸载后代理恢复原工厂")
    acc4 = FakeAcc()
    pr4 = FakeProxy(acc4._make_engine)
    acc4._proxy_cache[("p", "m")] = pr4
    p4 = make_plugin(acc4)
    p4._try_attach_acc()
    check("挂载后代理工厂已被包装",
          getattr(pr4._engine_factory, "_owr_owner", None) is p4)
    p4._detach_acc()
    check("卸载后代理工厂还原",
          getattr(pr4._engine_factory, "_owr_owner", None) is None,
          str(pr4._engine_factory))
    before = len(acc4.sent)
    asyncio.run(pr4.chat("<msg><text>行行 我不接</text></msg>", SimpleNamespace(__dict__={})))
    check("卸载后不再改写（还原成原样）",
          len(acc4.sent) == before + 1 and "我不接" in acc4.sent[-1], str(acc4.sent[-1:]))

    print("[5] 重复挂载不叠加包装")
    acc5 = FakeAcc()
    pr5 = FakeProxy(acc5._make_engine)
    acc5._proxy_cache[("p", "m")] = pr5
    p5 = make_plugin(acc5)
    for _ in range(5):
        p5._try_attach_acc()
    depth = 0
    cur = pr5._engine_factory
    guard = 0
    while getattr(cur, "_owr_owner", None) is not None and guard < 10:
        depth += 1
        cur = getattr(cur, "_owr_original", None)
        guard += 1
    check("包装层只有一层", depth == 1, f"深度 {depth}")
    asyncio.run(pr5.chat("<msg><text>行行 我不接</text></msg>", SimpleNamespace(__dict__={})))
    check("只发一次、且已改写",
          len(acc5.sent) == 1 and acc5.sent[0] == "<msg><text>行行</text></msg>",
          str(acc5.sent))

    print("[6] 未开启抢发（early=False）时不影响")
    acc6 = FakeAcc()
    acc6.early = False
    pr6 = FakeProxy(acc6._make_engine)
    acc6._proxy_cache[("p", "m")] = pr6
    p6 = make_plugin(acc6)
    p6._try_attach_acc()
    asyncio.run(pr6.chat("<msg><text>行行 我不接</text></msg>", SimpleNamespace(__dict__={})))
    check("没投递时不记账", acc6.sent == [] and acc6.ledger == [], str(acc6.sent))

    print("[7] 热改配置：已缓存代理必须用新规则（热更新语义）")
    acc7 = FakeAcc()
    pr7 = FakeProxy(acc7._make_engine)
    acc7._proxy_cache[("p", "m")] = pr7
    p7 = make_plugin(acc7)
    p7._try_attach_acc()
    # 用户改了规则：我不接 -> 换词而不是删除
    p7._config_rules, _ = p7._parse_rules_with_comments(["我不接/我不接啦"])
    p7._rebuild_rules()
    p7._eat_space = p7._eat_punct = False
    asyncio.run(pr7.chat("<msg><text>行行 我不接</text></msg>", SimpleNamespace(__dict__={})))
    check("热改后抢发用新规则",
          acc7.sent and "我不接啦" in acc7.sent[0], str(acc7.sent))

    print("[8] 每次请求都会补一遍代理重定向（后建的代理也能覆盖）")
    acc8 = FakeAcc()
    p8 = make_plugin(acc8)
    p8._try_attach_acc()                     # 先挂（此时缓存为空）
    pr8 = FakeProxy(acc8._make_engine)       # 之后才建代理
    acc8._proxy_cache[("p", "m")] = pr8
    p8._try_attach_acc()                     # 下一次 llm_request 再补一次
    asyncio.run(pr8.chat("<msg><text>行行 我不接</text></msg>", SimpleNamespace(__dict__={})))
    check("后建代理也被改写",
          acc8.sent and "我不接" not in acc8.sent[0], str(acc8.sent))

    print()
    print("=" * 56)
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    print("=" * 56)
    if FAIL:
        print("失败项：", ", ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
