"""多插件同进程共存实测（真框架 + 真管理器 + 真钩子）

用法：PYTHONPATH=/var/minis/shared/kira342 python3 tests/test_market_compat.py

重点验证：
  1. 与本插件同在 ON_LLM_RESPONSE 链路上的市场插件能否同时加载
  2. 执行顺序（SYS_HIGH → OUR(HIGH+10) → HIGH → LOW）是否被破坏
  3. 我们写入的转义文本，会不会被 xmlfixer / tag-filter 二次转义或被误删
  4. 我们的 <msg> 块删除，会不会让别的插件的消息计数错位
  5. 卸载后别家钩子不受影响、重载不累积
"""

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

WORK = tempfile.mkdtemp(prefix="owr_market_")
os.chdir(WORK)
os.makedirs(os.path.join(WORK, "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def _find_market():
    candidates = [os.environ.get("KIRA_PEERS_DIR", ""),
                  os.environ.get("KIRA_MARKET_AUDIT", ""),
                  "/var/minis/workspace/market_audit",
                  str(Path(ROOT).parent / "market_audit")]
    for item in candidates:
        if item and Path(item).is_dir():
            return Path(item)
    return None

MARKET = _find_market()
sys.path.insert(0, ROOT)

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


# 与本插件共享 ON_LLM_RESPONSE 的插件（按优先级从高到低）
PEERS = [
    ("kira-ai-plugin-multi-decision", "SYS_HIGH"),
    ("KiraAI_xml_tag_fixer_plugin", "HIGH"),
    ("kira-plugin-tag-filter", "HIGH"),
    ("KiraAI-anti-harass-plugin", "HIGH"),
    ("KiraAI_sustained_chat_plugin", "HIGH"),
    ("KiraAI_accelerator_plugin", "LOW"),
    ("KiraAI_Alife_memory_Z_plugin", "LOW"),
]


def hooks_of(module_name):
    from core.plugin.handlers import EventType, event_handler_reg
    out = []
    for et in EventType:
        for h in event_handler_reg.get_handlers(et):
            mod = getattr(h.handler, "__module__", "")
            if module_name in mod:
                out.append((et.value, int(h.priority), mod))
    return out


def main():
    if MARKET is None:
        print("SKIP: 未找到市场插件对照目录 market_audit（可设 KIRA_PEERS_DIR 指定）；跳过共存集成测试")
        return
    import core.plugin.manager as M
    import main as owr

    plugins_root = Path(WORK) / "plugins"
    plugins_root.mkdir()
    shutil.copytree(ROOT, plugins_root / "output_word_replacer",
                    ignore=shutil.ignore_patterns("__pycache__", ".git", "tests"))
    M.PLUGINS_DIR = str(plugins_root)

    mgr = M.PluginManager(_Ctx())
    mgr.plugin_dir = plugins_root

    print("[1] 本插件先加载")
    pid = asyncio.run(mgr.load_plugin_from_dir(plugins_root / "output_word_replacer"))
    check("本插件加载成功", pid == owr.PLUGIN_ID, str(pid))
    base_hooks = len(hooks_of("output_word_replacer"))
    check("钩子已注册", base_hooks >= 2, str(base_hooks))

    print("[2] 逐个加载市场插件（同一进程、同一事件总线）")
    loaded = []
    for name, prio in PEERS:
        src = MARKET / name
        if not src.is_dir():
            check(f"{name} 源码存在", False, str(src))
            continue
        dst = plugins_root / name
        try:
            shutil.copytree(src, dst,
                            ignore=shutil.ignore_patterns("__pycache__", ".git", "tests"))
        except Exception as exc:                       # noqa: BLE001
            check(f"{name} 拷贝", False, repr(exc))
            continue
        try:
            got = asyncio.run(mgr.load_plugin_from_dir(dst))
        except Exception as exc:                       # noqa: BLE001
            got = None
            check(f"{name} 加载不抛异常", False, repr(exc)[:120])
            continue
        ok = bool(got)
        # 市场插件自身的加载失败（缺依赖 / 用了更新框架的 API）与本插件无关，
        # 只记录不判失败；真正要保证的是「装了本插件之后，它的加载结果不变」，
        # 那一条在 AB 对照测试里验。
        if not ok:
            print(f"    [记录] {name} 在该框架版本下自身无法加载（与本插件无关）")
        else:
            loaded.append(name)
    print(f"    实际加载成功 {len(loaded)}/{len(PEERS)}: {', '.join(loaded)}")
    check("本插件自身加载成功", owr.PLUGIN_ID in mgr.plugin_instances)

    print("[3] 本插件钩子未丢 / 未变")
    check("本插件钩子仍在", len(hooks_of("output_word_replacer")) == base_hooks,
          f"{base_hooks} -> {len(hooks_of('output_word_replacer'))}")

    print("[4] 同链路优先级顺序")
    from core.plugin.handlers import EventType, event_handler_reg
    order = [(int(h.priority), getattr(h.handler, "__module__", ""))
             for h in event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE)]
    prios = [p for p, _ in order]
    check("ON_LLM_RESPONSE 按优先级降序", prios == sorted(prios, reverse=True), str(prios[:12]))
    ours = [i for i, (p, m) in enumerate(order) if m.endswith("output_word_replacer")]
    high = [i for i, (p, m) in enumerate(order) if p == 50]
    syshigh = [i for i, (p, m) in enumerate(order) if p == 100]
    if ours and syshigh:
        check("排在 SYS_HIGH 之后（不能在它前面抢跑）", ours[0] > min(syshigh),
              f"ours={ours} sys={syshigh}")
    if ours and high:
        check("排在 HIGH 之前（先改词再修 XML）", ours[0] < min(high),
              f"ours={ours} high={high[:3]}")

    print("[5] 本插件在两插件共存下的改写仍然正确")
    from core.provider import LLMResponse
    inst = mgr.plugin_instances.get(owr.PLUGIN_ID)
    inst.enabled = True
    _reconfigure(inst, rules=["我认/"], exempts=["我认/我认*"])
    resp = LLMResponse(text_response="<msg><text>我认为可以的</text></msg>"
                                    "<msg><text>好，我认</text></msg>")
    asyncio.run(inst.rewrite_response(None, resp))
    text = resp.text_response
    check("豁免生效", "我认为可以的" in text, text)
    check("短词被删", "我认</text>" not in text, text)
    check("输出仍可解析", _parseable(text), text)

    print("[6] 替换值含 XML 特殊字符时的二次转义检查")
    _reconfigure(inst, rules=["星月/<b>&"])
    resp2 = LLMResponse(text_response="<msg><text>星月</text></msg>")
    asyncio.run(inst.rewrite_response(None, resp2))
    out = resp2.text_response
    check("特殊字符被转义一次", "&lt;b&gt;&amp;" in out, out)
    check("没有双重转义", "&amp;lt;" not in out, out)
    check("仍可解析", _parseable(out), out)

    print("[7] 我们删除 <msg> 块后，别家的计数不炸")
    _reconfigure(inst, rules=["我认/"])
    three = "".join(f"<msg><text>第{i}句</text></msg>" for i in range(1, 4))
    resp3 = LLMResponse(text_response=three + '<msg><text>我认</text></msg>')
    asyncio.run(inst.rewrite_response(None, resp3))
    out3 = resp3.text_response
    check("整块被删掉", out3.count("<msg>") == 3, f"{out3.count('<msg>')}")
    check("删后仍可解析", _parseable(out3), out3)
    check("其余三条都在", all(f"第{i}句" in out3 for i in (1, 2, 3)), out3)

    print("[8] 卸载本插件后别家不受影响")
    before = len(event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE))
    asyncio.run(mgr.terminate(owr.PLUGIN_ID))
    after = len(event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE))
    check("只少了本插件的钩子", before - after <= base_hooks, f"{before}->{after}")
    check("别家钩子还在", after >= 1, str(after))

    print("[8.5] 真实链式执行：按框架顺序把所有钩子跑一遍")
    # 用框架自己的 IMAgentExecutionHooks.on_llm_response，而不是手工调我们一个
    from types import SimpleNamespace
    try:
        from core.agent.agent_executor import IMAgentExecutionHooks
    except ImportError:
        IMAgentExecutionHooks = None

    # [8] 已经 terminate 过，plugin_instances 里是空；必须重新加载拿新实例
    # （重新加载后配置回到默认，所以紧接着按真实配置入口重设一次）
    asyncio.run(mgr.load_plugin_from_dir(plugins_root / "output_word_replacer"))
    inst2 = mgr.plugin_instances.get(owr.PLUGIN_ID)
    check("[8.5] 实例已就绪", inst2 is not None)
    inst2.enabled = True
    # 注意：豁免形状 星月* 会放过「星月来了」（后面跟一个汉字），
    # 所以这里只用不带后缀的规则来验证替换本身，另用单独用例验豁免
    _reconfigure(inst2, rules=["星月/星师傅"], exempts=["星月/星月儿"])
    inst2.eat_mode = "空白＋相邻标点"
    inst2._eat_space = inst2._eat_punct = True

    ev = SimpleNamespace(is_stopped=False, messages=[], session=None, adapter=None,
                         bot=None, self_id="", event_id="t1")
    from core.plugin.handlers import EventType as _ET, event_handler_reg as _REG
    for _h in _REG.get_handlers(_ET.ON_LLM_RESPONSE):
        print(f"    DEBUG hook prio={int(_h.priority):4} mod={getattr(_h.handler,'__module__','')}"
              f" name={getattr(_h.handler,'__qualname__','')}")
    resp4 = LLMResponse(text_response="<msg><text>星月来了</text></msg>"
                                     "<msg><text>星月儿在这</text></msg>")
    hook_ctx = SimpleNamespace(event=ev)
    if IMAgentExecutionHooks is None:
        # 3.0.x 没有这个分派类：按框架同样的顺序（降序、遇 stop 即止）手工跑一遍
        class _Hooks:
            async def on_llm_response(self, ctx, response):
                for h in event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE):
                    await h.exec_handler(ctx.event, response)
                    if ctx.event.is_stopped:
                        return True
                return False
        hooks = _Hooks()
    else:
        hooks = IMAgentExecutionHooks()
    try:
        asyncio.run(hooks.on_llm_response(hook_ctx, resp4))
    except Exception as exc:                            # noqa: BLE001
        check("链式执行不抛异常", False, repr(exc)[:160])
    else:
        check("链式执行不抛异常", True)
        text4 = resp4.text_response
        check("我们的替换生效", "星师傅" in text4, text4)
        check("我们的豁免生效（星月儿被放过）", "星月儿" in text4, text4)
        check("链式后仍可解析", _parseable(text4), text4)
        check("消息条数未变", text4.count("<msg>") == 2, str(text4.count("<msg>")))

    print("[8.6] acc 抢发剥离锚定（防止重复投递）")
    import importlib.util as _ilu
    import random as _rnd
    _acc = Path("/var/minis/workspace/market_audit/KiraAI_accelerator_plugin/early_sent.py")
    if _acc.is_file():
        spec = _ilu.spec_from_file_location("acc_early_sent_probe", _acc)
        acc_mod = _ilu.module_from_spec(spec)
        sys.modules["acc_early_sent_probe"] = acc_mod
        try:
            spec.loader.exec_module(acc_mod)
            strip = acc_mod.strip_by_content
        except Exception as exc:                        # noqa: BLE001
            strip = None
            check("acc early_sent 可加载", False, repr(exc)[:120])
        if strip is not None:
            bad = 0
            for trial in range(120):
                r = _rnd.Random(trial)
                pl = owr.OutputRewriterPlugin(None, {
                    "enabled": True,
                    "replacements": ["星月/星师傅", "星月/星老师", "我认/"],
                    "exemptions": ["星月/星月儿"],
                    "word_boundary_guard": r.random() < 0.5,
                    "eat_adjacent_on_delete": r.choice(["不吃", "只吃空白", "空白＋相邻标点"]),
                })
                segs = [f"<msg><text>{r.choice(['星月来了', '星月儿在这', '好，我认。', '普通一句'])}</text></msg>"
                        for _ in range(r.randint(1, 5))]
                seed = r.getrandbits(32)
                sent = [pl._transform(x, allow_filter=True, use_placeholder=False, seed=seed)
                        for x in segs]
                full = "".join(segs) + "<msg><text>收尾</text></msg>"
                final = pl._transform(full, allow_filter=True, use_placeholder=False, seed=seed)
                rest = strip(final, sent)
                if rest is None or "收尾" not in rest:
                    bad += 1
            check("120 轮抢发剥离全部锚定成功", bad == 0, f"失败 {bad} 轮")

    print("[9] 重新加载不累积")
    n0 = len(event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE))
    for _ in range(3):
        asyncio.run(mgr.load_plugin_from_dir(plugins_root / "output_word_replacer"))
    n1 = len(event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE))
    check("三次重载后钩子数不涨", n1 <= n0 + 1, f"{n0} -> {n1}")

    print("[10] AB 对照：装了本插件不改变任何市场插件的加载结果")
    ab = _ab_compare(owr, PEERS)
    diff = [k for k, (a, b) in ab.items() if a != b]
    check("全部市场插件加载结果一致", not diff, f"不一致: {diff}")
    for name, (a, b) in sorted(ab.items()):
        if a != b:
            print(f"    {name}: 单独={a} / 有我们={b}")

    print()
    print("=" * 56)
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    print("=" * 56)
    if FAIL:
        print("失败项：", ", ".join(FAILED))
        sys.exit(1)


class _ToolMgr:
    def __init__(self):
        self.tools = {}

    def register_tool(self, **kw):
        self.tools[kw.get("name")] = kw

    def unregister_tool(self, name):
        self.tools.pop(name, None)

    def get_tools(self, *a, **k):
        return list(self.tools.values())


class _Ctx:
    """市场插件会读 ctx.tool_mgr / ctx.plugin_mgr / ctx.config 等。"""

    def __init__(self):
        self.tool_mgr = _ToolMgr()
        self.plugin_mgr = None
        self.config = {}
        self.message_processor = None
        self.adapter_mgr = None
        self.provider_mgr = None
        self.subagent_mgr = None
        self.data_path = Path(WORK) / "data"

    def get_plugin_inst(self, _pid):
        return None

    def get_plugin_data_dir(self, _pid=None):
        d = Path(WORK) / "data" / str(_pid or "shared")
        d.mkdir(parents=True, exist_ok=True)
        return d


def _ab_compare(owr, peers):
    """同一批插件，分别在「装我们 / 不装我们」两种目录里加载，比对结果。"""
    import core.plugin.manager as M
    saved_dir = M.PLUGINS_DIR
    results = {}
    for with_ours in (False, True):
        base = Path(tempfile.mkdtemp(prefix="owr_ab_")) / "plugins"
        base.mkdir(parents=True)
        if with_ours:
            shutil.copytree(ROOT, base / "output_word_replacer",
                            ignore=shutil.ignore_patterns("__pycache__", ".git", "tests"))
        M.PLUGINS_DIR = str(base)
        mgr = M.PluginManager(_Ctx())
        mgr.plugin_dir = base
        if with_ours:
            asyncio.run(mgr.load_plugin_from_dir(base / "output_word_replacer"))
        for name, _prio in peers:
            src = MARKET / name
            if not src.is_dir():
                continue
            dst = base / name
            shutil.copytree(src, dst,
                            ignore=shutil.ignore_patterns("__pycache__", ".git", "tests"))
            try:
                got = asyncio.run(mgr.load_plugin_from_dir(dst))
                state = "OK" if got else "NONE"
            except Exception as exc:                    # noqa: BLE001
                state = "EXC:" + type(exc).__name__
            results.setdefault(name, [None, None])[1 if with_ours else 0] = state
    M.PLUGINS_DIR = saved_dir
    return {k: (v[0], v[1]) for k, v in results.items()}


def _reconfigure(inst, rules=None, exempts=None):
    """按真实配置入口重设规则（直接写 self.rules 会被 _rebuild_rules 覆盖）。"""
    if rules is not None:
        inst._config_rules, inst._config_comments = inst._parse_rules_with_comments(rules)
    if exempts is not None:
        inst._config_exempts, inst._config_exempt_comments = inst._parse_exempts_with_comments(exempts)
    inst._tool_rules = {}
    inst._tool_exempts = {}
    inst._rebuild_rules()


def _parseable(text: str) -> bool:
    import xml.etree.ElementTree as ET
    try:
        ET.fromstring(f"<root>{text}</root>")
        return True
    except Exception:                                  # noqa: BLE001
        return False


if __name__ == "__main__":
    main()
