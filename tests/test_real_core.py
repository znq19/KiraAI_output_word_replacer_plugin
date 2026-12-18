"""实机测试：真框架 + 真插件管理器 + 真钩子注册（不打桩 core）

用法：
    PYTHONPATH=/var/minis/shared/kira342:. python3 tests/test_real_core.py

覆盖：
  1. 真 PluginManager.load_plugin_from_dir 能加载并注册钩子
  2. schema 26 项全部生成，新增 4 项都在
  3. 反复重载钩子数不增长（热重载护栏）
  4. 真 rewrite_response 链路上豁免/守卫/清理都生效
  5. 与 xmlfixer 同进程共存：各自的钩子互不覆盖
  6. 与 acc 协同：包装可装可卸、卸后直通、旧包装失效
  7. 性能与内存：20KB 无命中 <5ms；500 次改写 RSS 不增长
"""

import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

WORK = tempfile.mkdtemp(prefix="owr_real_")
os.chdir(WORK)
os.makedirs(os.path.join(WORK, "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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


def hook_count(module_name: str) -> int:
    from core.plugin.handlers import EventType, event_handler_reg
    total = 0
    for et in EventType:
        for h in event_handler_reg.get_handlers(et):
            mod = getattr(h.handler, "__module__", "")
            if mod == module_name or mod.endswith("." + module_name):
                total += 1
    return total


def main():
    import core.plugin.manager as M
    import main as owr

    plugins_root = Path(WORK) / "plugins"
    plugins_root.mkdir()
    shutil.copytree(ROOT, plugins_root / "output_word_replacer",
                    ignore=shutil.ignore_patterns("__pycache__", ".git", "tests"))
    M.PLUGINS_DIR = str(plugins_root)

    mgr = M.PluginManager(None)
    mgr.plugin_dir = plugins_root
    plugin_dir = plugins_root / "output_word_replacer"

    print("[1] 真管理器加载")
    pid = asyncio.run(mgr.load_plugin_from_dir(plugin_dir))
    check("加载成功", pid == owr.PLUGIN_ID, str(pid))
    check("实例已创建", pid in mgr.plugin_instances)

    print("[2] schema")
    fields = mgr.get_plugin_schema(owr.PLUGIN_ID)
    keys = {getattr(f, "key", "") for f in fields}
    check("26 项配置", len(fields) == 26, str(len(fields)))
    for want in ("exemptions", "tool_exemptions", "word_boundary_guard", "eat_adjacent_on_delete"):
        check(f"含 {want}", want in keys)

    print("[3] 钩子与热重载")
    mod_name = owr.__name__
    first = hook_count(mod_name)
    check("钩子已注册（>=3）", first >= 3, str(first))
    for _ in range(3):
        asyncio.run(mgr.load_plugin_from_dir(plugin_dir))
    after = hook_count(mod_name)
    check("重载后钩子不增长", after <= first, f"{first} -> {after}")

    print("[4] 真改写链路")
    from core.provider import LLMResponse
    inst = mgr.plugin_instances.get(owr.PLUGIN_ID)
    inst.enabled = True
    inst.rules = {"我认": [""]}
    inst._has_deletions = True
    inst._rebuild_rules()
    inst._config_exempts, _ = inst._parse_exempts_with_comments(["我认/我认*"])
    inst._rebuild_exempts()
    inst.eat_mode = "空白＋相邻标点"
    inst._eat_space = inst._eat_punct = True
    resp = LLMResponse(text_response="<msg><text>我认为这样</text></msg>"
                                    "<msg><text>说的对，我认。</text></msg>")
    asyncio.run(inst.rewrite_response(None, resp))
    text = resp.text_response
    check("豁免生效（我认为）", "我认为这样" in text, text)
    check("清理生效（说的对）", "说的对" in text, text)
    check("无残留标点", "，。" not in text, text)

    print("[5] 与 xmlfixer 共存")
    xml_root = None
    candidates = [os.environ.get("KIRA_XMLFIXER_DIR", ""),
                  "/var/minis/workspace/xmlfixer",
                  str(Path(ROOT).parent / "KiraAI_xml_tag_fixer_plugin"),
                  str(Path(ROOT).parent / "xmlfixer")]
    for candidate in candidates:
        if candidate and (Path(candidate) / "main.py").is_file():
            xml_root = Path(candidate)
            break
    if xml_root is not None:
        shutil.copytree(xml_root, plugins_root / "xmlfixer",
                        ignore=shutil.ignore_patterns("__pycache__", ".git"))
        xid = asyncio.run(mgr.load_plugin_from_dir(plugins_root / "xmlfixer"))
        check("xmlfixer 也加载成功", bool(xid), str(xid))
        check("本插件仍在", owr.PLUGIN_ID in mgr.plugin_instances)
        check("本插件钩子未丢", hook_count(mod_name) >= 3, str(hook_count(mod_name)))
    else:
        print("  -    跳过 xmlfixer 共存（未找到 peer 插件，可用 KIRA_XMLFIXER_DIR 指定）")

    print("[6] acc 协同")
    class FakeEngine:
        def __init__(self):
            self.emitted = []

        async def emit(self, seg):
            self.emitted.append(seg)
            return True

    class FakeAcc:
        def __init__(self):
            self._make_engine = self._build
            self.engines = []

        def _build(self, request=None):
            e = FakeEngine()
            self.engines.append(e)
            return e

    holder = type("Ctx", (), {})()
    acc = FakeAcc()
    holder.get_plugin_inst = lambda p: acc if p == owr.ACC_PLUGIN_ID else None
    p = owr.OutputRewriterPlugin(holder, {"enabled": True, "replacements": ["我认/"],
                                          "exemptions": ["我认/我认*"]})
    original = acc._make_engine
    p._try_attach_acc()
    wrapper = acc._make_engine
    check("包装已装上", getattr(wrapper, "_owr_owner", None) is p)
    engine = wrapper()
    check("引擎被插桩", getattr(engine, "_owr_instrumented", False))
    out = asyncio.run(engine.emit("<msg><text>我认为</text></msg>"))
    check("抢发段按豁免放行", out is True and engine.emitted[-1] == "<msg><text>我认为</text></msg>",
          str(engine.emitted[-1:]))
    out = asyncio.run(engine.emit("<msg><text>行，我认。</text></msg>"))
    check("抢发段被改写后投递（标点保留、词被删）",
          out is True and "我认" not in engine.emitted[-1] and "。" in engine.emitted[-1],
          str(engine.emitted[-1:]))
    before = len(engine.emitted)
    out = asyncio.run(engine.emit("<msg><text>我认</text></msg>"))
    check("整块被删空时消费但不投递", out is True and len(engine.emitted) == before,
          str(engine.emitted[before:]))
    p._detach_acc()
    check("卸载后还原", getattr(acc._make_engine, "_owr_owner", None) is None or
          acc._make_engine is getattr(original, "_owr_original", None) or
          not getattr(acc._make_engine, "_owr_owner", None))

    print("[6.5] WebUI 保存路径（update_plugin_config）热更新")
    cfg = dict(mgr.plugin_configs.get(owr.PLUGIN_ID) or {})
    cfg["replacements"] = ["星月/新名字", "我认/"]
    cfg["exemptions"] = ["星月/星月儿"]
    cfg["eat_adjacent_on_delete"] = "空白＋相邻标点"
    asyncio.run(mgr.update_plugin_config(owr.PLUGIN_ID, cfg))
    inst3 = mgr.plugin_instances.get(owr.PLUGIN_ID)
    check("热更后实例存在", inst3 is not None)
    if inst3 is not None:
        check("热更后替换生效",
              inst3._transform("<msg><text>星月</text></msg>") == "<msg><text>新名字</text></msg>",
              inst3._transform("<msg><text>星月</text></msg>"))
        check("热更后豁免生效",
              inst3._transform("<msg><text>星月儿</text></msg>") == "<msg><text>星月儿</text></msg>")
        check("热更后清理生效",
              inst3._transform("<msg><text>说的对，我认。</text></msg>") == "<msg><text>说的对</text></msg>",
              inst3._transform("<msg><text>说的对，我认。</text></msg>"))

    print("[7] 性能与内存")
    import random
    p2 = owr.OutputRewriterPlugin(None, {"enabled": True, "replacements": ["我认/"],
                                         "exemptions": ["我认/我认*"]})
    text = "正常的回复内容，没有任何命中点。" * 2000
    t0 = time.perf_counter()
    for _ in range(20):
        p2._replace_segment(text, random.Random(0), 0)
    dt = (time.perf_counter() - t0) / 20
    check("20KB 无命中 <5ms", dt < 0.005, f"{dt*1000:.2f}ms")

    rss0 = int(open("/proc/self/statm").read().split()[1]) * 4096 // 1024
    heavy = "我认，" * 1000
    for _ in range(500):
        p2._replace_segment(heavy, random.Random(0), 0)
    rss1 = int(open("/proc/self/statm").read().split()[1]) * 4096 // 1024
    check("500 次改写内存不涨（<8MB）", rss1 - rss0 < 8192, f"{rss0}->{rss1}MB")

    print()
    print("=" * 56)
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    print("=" * 56)
    if FAIL:
        print("失败项：", ", ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
