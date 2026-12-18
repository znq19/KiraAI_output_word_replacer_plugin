"""热重载模拟（真实路径，可独立运行）

用法：PYTHONPATH=/path/to/KiraAI:. python3 tests/test_reload_sim.py

为什么不用「手动清模块再 import」：那会绕过框架的组件重置，测出来的现象是假的。
这里直接调真实的 `PluginManager.load_plugin_from_dir`（插件已加载时再调一次），
以及 WebUI 走的 `reload(plugin_id)`，分别断言钩子数量不增长。

背景（KiraAI 3.4.0）：
`load_plugin_from_dir` 会先把 `registry._plugin_components[id]` 换成新的
`PluginComponents()`，再导入模块；之后才 `init_plugin` → `terminate`。
此时 terminate 看到的是**新组件表**，旧 EventHandler 已无法从
`event_handler_reg` 摘除 —— 直接重复调用会让事件表每次 +1。
本插件在模块导入时清掉「本模块上次留下的」条目，因此两条路径都稳定为
1 个 llm_request + 1 个 llm_response。
"""

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.chdir(tempfile.mkdtemp(prefix="owr_reload_"))
os.makedirs(os.path.join(os.getcwd(), "data", "config"), exist_ok=True)

FRAMEWORK = os.environ.get("KIRA_FRAMEWORK", "")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if FRAMEWORK and os.path.isdir(FRAMEWORK):
    sys.path.insert(0, FRAMEWORK)
sys.path.insert(0, REPO)

from core.plugin import registry  # noqa: E402
from core.plugin.handlers import EventType, event_handler_reg  # noqa: E402
from core.plugin.manager import PluginManager  # noqa: E402
try:  # 3.5.0+
    from core.plugin.component_bindings import PluginComponentBindings  # noqa: E402
except ImportError:  # 3.4.x and earlier
    PluginComponentBindings = None

PID = "output_word_replacer"
PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


def counts():
    comp = registry._plugin_components.get(PID)
    return (
        len(comp.hooks) if comp else 0,
        len(event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE)),
        len(event_handler_reg.get_handlers(EventType.ON_LLM_REQUEST)),
        len(event_handler_reg.get_handlers(EventType.ON_IM_MESSAGE)),
    )


def main():
    work = Path(os.getcwd())
    plugins_dir = work / "data" / "plugins"
    pdir = plugins_dir / PID
    pdir.mkdir(parents=True)
    for name in ("main.py", "manifest.json"):
        shutil.copy(os.path.join(REPO, name), pdir / name)

    pm = PluginManager.__new__(PluginManager)
    if PluginComponentBindings is not None:
        pm.component_bindings = PluginComponentBindings(pm)
    pm.plugin_instances = {}
    pm.plugin_configs = {}
    pm.plugin_enabled = {PID: True}
    pm.ctx = None
    pm.plugin_dir = plugins_dir
    pm.plugin_data_dir = work / "data" / "plugin_data"
    pm._web_app = None

    async def go():
        print("[1] 直接重复 load_plugin_from_dir（已加载）")
        baseline = None
        for i in range(3):
            await pm.load_plugin_from_dir(pdir)
            got = counts()
            if baseline is None:
                baseline = got
            check(f"第 {i + 1} 次加载不增长 {got}", got == baseline, f"baseline={baseline}")

        print("[2] WebUI 路径 reload(plugin_id)")
        for i in range(3):
            await pm.reload(PID)
            check(f"第 {i + 1} 次 reload 不增长 {counts()}", counts() == baseline, f"baseline={baseline}")

    asyncio.run(go())

    print()
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
