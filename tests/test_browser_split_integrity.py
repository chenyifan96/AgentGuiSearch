"""browser_use_tool 分层拆分的结构不变量（无网络、无 LLM、无浏览器）。

把 BrowserUseTool 的方法分散到若干 mixin 模块后，有三类错误**不会在 import
期或常规测试里暴露**，只会在某条具体路径被真实调用时才现形：

1. **跨 mixin 重名** —— MRO 会静默丢弃其中一个实现，不报任何错。
2. **mixin 遮蔽 pydantic 公有 API** —— mixin 排在 BaseTool 之前，若定义了
   `model_dump` / `dict` / `copy` 这类名字，pydantic 自身会坏掉。
3. **mixin 类体内出现赋值或裸注解** —— pydantic v2 会把普通 mixin 类体里的
   注解当成字段收集，污染 `model_fields` 与 `model_dump()`。

第 3 条还有个反向陷阱：pydantic 的 `ModelMetaclass` 收集私有属性时只遍历
`isinstance(base, ModelMetaclass)` 的基类，**普通 mixin 的 `PrivateAttr`
不会被收集**（`__private_attributes__` 为空，读它会拿到 ModelPrivateAttr
描述符本身）。所以全部 Field / PrivateAttr 必须留在最终类体内。

这些约束靠"跑一次 E2E"很难稳定发现（要恰好走到那条路径、且恰好观测到差异），
故固化成单测。新增 mixin 时本文件应保持全绿。
"""

import ast
import builtins
import inspect
import symtable
import unittest
from typing import Generic

from pydantic import BaseModel

from app.tool.base import BaseTool
from app.tool.browser_use_tool import BrowserUseTool

# 拆出去的 mixin 提供的代表性方法（每个模块挑一个，防"忘了加进基类"）
_MIXIN_METHODS = [
    "_execute_vision_action",
    "_execute_vision_task",
    "_vision_analyze",
    "_select_date_from_calendar",
    "_select_city_from_dropdown",
    "_select_12306_station",
    "_read_ly_results_digest",
    "set_intent_card",
]

# 阶段 0（删死代码）之后、拆分之前的自有方法总数。
# 这个数字**故意写死**：拆分若搬丢一个方法，此处必须有人手动改一次。
# 2026-12-16：55 → 60，新增内核方法 _click_page_text（按页面文字点击，视觉模型之前的降级层）、
# form_date.py 的三个年份相关静态方法（_extract_target_year / _resolve_target_year /
# _date_value_matches）、sites/ly.py 的 _read_ly_results_digest（同程机票结果页摘要）。
# 2026-12-16 晚：60 → 62，sites/ly.py 新增 _is_ly 与 _click_ly_panel_city（同程城市面板点选：
# 非热门城市要切拼音分页才看得见）。视觉层同日把驾驶协议换成快照版，方法一增一减，总数不变。
_EXPECTED_METHOD_COUNT = 62


def _mixins():
    """MRO 里位于 BaseTool 之前的自定义 mixin 类。

    用**位置**而非 isinstance 判定：ABC / Generic 不是 BaseModel 的子类，
    靠 issubclass 过滤会漏，把它们当成 mixin（实测踩过这个坑）。
    """
    mro = BrowserUseTool.__mro__
    return list(mro[1 : mro.index(BaseTool)])


def _unresolved_globals(source: str, filename: str) -> list:
    """source 里所有"按全局作用域解析、又无 import/定义可落"的名字。

    漏 import 的症状是运行时 NameError——且只在那条路径被真实调用时才炸，
    import 冒烟与常规测试都可能绿着漏过（阶段 1 实例：`execute` 侧的
    `_repair_json_object` 只在 LLM 返回畸形 JSON 时才走到）。
    """
    st = symtable.symtable(source, filename, "exec")
    free, bound = set(), set()

    def walk(table):
        for sym in table.get_symbols():
            if sym.is_global():
                free.add(sym.get_name())
            if sym.is_assigned() or sym.is_imported() or sym.is_parameter():
                bound.add(sym.get_name())
        for child in table.get_children():
            walk(child)

    walk(st)
    return sorted(free - bound - set(dir(builtins)))


def _own_methods(cls):
    """类体内定义的函数/静态方法/类方法/属性（排除类对象与普通属性）。"""
    out = {}
    for name, value in vars(cls).items():
        if name.startswith("__") and name.endswith("__"):
            continue
        if inspect.isfunction(value) or isinstance(
            value, (staticmethod, classmethod, property)
        ):
            out[name] = value
    return out


class TestMixinLayout(unittest.TestCase):
    def test_mixins_are_discovered(self):
        """拆分后必须至少发现一个 mixin；否则本文件其余断言全部空转。"""
        self.assertTrue(_mixins(), "未发现任何 mixin——拆分是否被回退成了单类？")

    def test_mixins_come_before_basetool(self):
        """直接基类列表里，mixin 必须排在 BaseTool 之前，Generic 排最后。

        覆盖框架基类（如 BaseTool.execute）是**有意**的；但 mixin 若排在
        BaseTool 之后，它的实现会被 pydantic 侧的同名成员静默盖掉。
        """
        bases = list(BrowserUseTool.__bases__)
        self.assertIn(BaseTool, bases, "BaseTool 必须是直接基类")
        self.assertIs(bases[-1], Generic, "Generic[Context] 必须排在基类列表最后")
        for mixin in _mixins():
            self.assertIn(mixin, bases, f"{mixin.__name__} 不在直接基类列表里")
            self.assertLess(
                bases.index(mixin),
                bases.index(BaseTool),
                f"{mixin.__name__} 排在 BaseTool 之后，其方法会被静默遮蔽",
            )

    def test_no_duplicate_names_across_units(self):
        """自有类之间（mixin ↔ mixin ↔ 最终类）不得重名。

        重名会让 MRO 静默丢弃一个实现，不报任何错。**只查项目自己写的类**：
        覆盖 BaseTool/BaseModel 的方法是有意的（`execute` 就覆盖了抽象方法）。
        """
        seen: dict = {}
        for cls in [BrowserUseTool] + _mixins():
            for name in _own_methods(cls):
                self.assertNotIn(
                    name,
                    seen,
                    f"方法名冲突: {name} 同时定义于 " f"{seen.get(name)} 和 {cls.__name__}",
                )
                seen[name] = cls.__name__

    def test_own_method_count_frozen(self):
        """自有方法总数冻结——搬丢一个方法必须有人手动改这个常量。"""
        total = sum(len(_own_methods(c)) for c in [BrowserUseTool] + _mixins())
        self.assertEqual(
            total,
            _EXPECTED_METHOD_COUNT,
            f"自有方法数 {total} != 冻结值 {_EXPECTED_METHOD_COUNT}；"
            f"若是有意增删方法，请同步更新 _EXPECTED_METHOD_COUNT",
        )

    def test_mixins_do_not_shadow_pydantic_api(self):
        """mixin 排在 BaseTool 之前，与 pydantic 公有 API 同名会让它坏掉。

        只查非 dunder：`__doc__` / `__annotations__` 这类每个类都自带，
        mixin 上有自己的副本是正常语义，与遮蔽无关。
        """
        reserved = {
            n
            for n in set(dir(BaseTool)) | set(dir(BaseModel))
            if not (n.startswith("__") and n.endswith("__"))
        }
        for cls in _mixins():
            overlap = sorted(set(_own_methods(cls)) & reserved)
            self.assertFalse(
                overlap, f"{cls.__name__} 遮蔽了 pydantic/BaseTool 的 API: {overlap}"
            )

    def test_mixins_contain_only_methods(self):
        """mixin 类体里除 def 外不得有赋值或注解——否则会被当成 pydantic 字段。"""
        for cls in _mixins():
            annotations = getattr(cls, "__annotations__", {})
            self.assertFalse(
                annotations,
                f"{cls.__name__} 类体含注解 {sorted(annotations)}，" f"会被 pydantic 收集成字段",
            )
            for name, value in vars(cls).items():
                if name.startswith("__") and name.endswith("__"):
                    continue
                self.assertTrue(
                    callable(value)
                    or isinstance(value, (staticmethod, classmethod, property)),
                    f"{cls.__name__}.{name} 不是方法（{type(value).__name__}）——"
                    f"mixin 体内只允许 def",
                )

    def test_private_attrs_live_on_final_class_only(self):
        """PrivateAttr 声明必须在最终类体内（普通 mixin 的不会被收集）。"""
        for cls in _mixins():
            self.assertFalse(
                getattr(cls, "__private_attributes__", {}),
                f"{cls.__name__} 声明了 PrivateAttr——pydantic 不会从普通 mixin "
                f"收集它，应移到 BrowserUseTool 类体内",
            )
        # 最终类上必须真的有私有属性（10 个跨模块共享状态）
        self.assertGreaterEqual(
            len(BrowserUseTool.__private_attributes__),
            5,
            "最终类上的私有属性异常少，拆分可能搬走了声明",
        )


class TestCrossModuleWiring(unittest.TestCase):
    def test_mixin_self_attributes_resolve(self):
        """每个 mixin 模块里 `self.<name>` 的引用都必须能在 BrowserUseTool 上解析。

        这是"模块级自由全局名检查"的实例属性版本：搬移方法时若引用了一个仍留在
        原类的状态、但名字写错或被改名，静态检查在这里就红，不必等运行时才炸。
        因为按 `__module__` 自动发现 mixin，**新增 mixin 时无需维护任何名单**。
        """
        resolvable = (
            set(dir(BrowserUseTool))
            | set(BrowserUseTool.__private_attributes__)
            | set(BrowserUseTool.model_fields)
        )
        for cls in _mixins():
            module = inspect.getmodule(cls)
            self.assertIsNotNone(module, f"{cls.__name__} 没有对应的模块")
            tree = ast.parse(inspect.getsource(module))
            seen, unresolved = set(), set()
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                ):
                    seen.add(node.attr)
                    if node.attr not in resolvable:
                        unresolved.add(node.attr)
            # 防呆：扫描若失效（返回空集）本测试会空过，所以先证明它读到了东西
            self.assertTrue(
                seen,
                f"{module.__name__} 里没扫到任何 self.<name> —— AST 扫描失效了",
            )
            self.assertFalse(
                unresolved,
                f"{module.__name__} 引用了无法在 BrowserUseTool 上解析的 self 属性: "
                f"{sorted(unresolved)}（该属性是否被搬走或改名了？）",
            )

    def test_mixin_module_globals_resolve(self):
        """G3 常驻化：mixin 模块里每个按全局解析的名字都必须有 import/定义。"""
        for cls in _mixins():
            module = inspect.getmodule(cls)
            source = inspect.getsource(module)
            unresolved = _unresolved_globals(source, module.__name__)
            self.assertFalse(
                unresolved,
                f"{module.__name__} 存在未解析的全局名: {unresolved}（缺 import？）",
            )

    def test_mixin_modules_have_no_module_level_side_effect_import_needs(self):
        """mixin 模块不得 import 主模块或 app.tool 包——否则引入 import 环。

        约束来源：mixin 由主模块在 import 期加载，此时 app.tool 包尚未初始化完。
        """
        for cls in _mixins():
            module = inspect.getmodule(cls)
            tree = ast.parse(inspect.getsource(module))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(
                        node.module,
                        ("app.tool.browser_use_tool", "app.tool"),
                        f"{module.__name__} 从 {node.module} 导入，会重新引入 import 环",
                    )


class TestMethodCompleteness(unittest.TestCase):
    def test_mixin_methods_resolve_on_class(self):
        """mixin 提供的方法必须能从 BrowserUseTool 上访问到（防漏加基类）。"""
        for name in _MIXIN_METHODS:
            self.assertTrue(
                hasattr(BrowserUseTool, name), f"BrowserUseTool 上找不到 {name}"
            )

    def test_duck_typing_contract_methods_present(self):
        """外部靠 hasattr 探测的方法名（app/agent/browser.py、manus.py）。"""
        for name in (
            "get_current_state",
            "get_findings_summary",
            "set_intent_card",
            "cleanup",
            "execute",
        ):
            self.assertTrue(hasattr(BrowserUseTool, name), f"鸭子类型契约方法缺失: {name}")

    def test_action_enum_unchanged(self):
        """execute() 的 action 契约（app/mcp/server.py、Prompt/*.yaml 依赖）。"""
        params = BrowserUseTool().to_param()["function"]["parameters"]
        expected = {
            "go_to_url",
            "click",
            "type",
            "scroll_down",
            "scroll_up",
            "send_keys",
            "go_back",
            "wait",
            "extract_content",
            "switch_tab",
            "open_tab",
            "close_tab",
        }
        self.assertTrue(
            expected.issubset(set(params["properties"]["action"]["enum"])),
            f"action enum 缺失: {expected - set(params['properties']['action']['enum'])}",
        )

    def test_browser_description_shim_intact(self):
        """protocol/a2a/app/main.py 直接 import 这个私有名，不能丢。"""
        from app.tool.browser_use_tool import _BROWSER_DESCRIPTION

        self.assertIsInstance(_BROWSER_DESCRIPTION, str)
        self.assertTrue(_BROWSER_DESCRIPTION.strip())


if __name__ == "__main__":
    unittest.main()
