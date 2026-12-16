"""同程城市面板点选配方（sites/ly.py 的 _click_ly_panel_city）的单元测试（无网络、无浏览器、无 LLM）。

面板里的查找是页面内执行的 JS，由零 token 探针 test_ly_form.py 在真站上验证（上海 / 昆明 在热门页，
杭州 / 海口 在 FGHJ，三亚 在 QRST，乌鲁木齐 在 WXYZ）。这里只测 Python 这一侧的编排——
先找当前页，找不到就逐个点分页再找，命中后点城市——以及它怎么挂进通用的 _click_city_option。
"""

import asyncio
import unittest
from types import SimpleNamespace

from app.tool.browser_use_tool import BrowserUseTool


LY_URL = "https://www.ly.com/flights/home"
# 2026-12-16 探针量的面板分页标签中心坐标（热门页排在第一个）
TABS = [
    {"x": 324, "y": 303},  # 热门
    {"x": 404, "y": 303},  # ABCDE
    {"x": 471, "y": 303},  # FGHJ
    {"x": 550, "y": 303},  # KLMNP
    {"x": 618, "y": 303},  # QRST
    {"x": 692, "y": 303},  # WXYZ
]


class FakePage:
    """假页面：按脚本内容分派 evaluate。

    found 是每次"在面板当前页找城市"的结果（None = 这一页没有），用完以后重复最后一项。
    """

    def __init__(
        self, found, tabs=TABS, url=LY_URL, raises=False, forbid_evaluate=False
    ):
        self.found = list(found)
        self.tabs = tabs
        self.url = url
        self.raises = raises
        self.forbid_evaluate = forbid_evaluate
        self.clicks = []
        self.evaluated = 0
        self.mouse = SimpleNamespace(click=self._click)

    async def _click(self, x, y):
        self.clicks.append((x, y))

    async def evaluate(self, js, *args):
        if self.forbid_evaluate:
            raise AssertionError("不应该走到通用选择器")
        if self.raises:
            raise RuntimeError("页面中间态")
        self.evaluated += 1
        if "scrollIntoView" in js:  # _LY_PANEL_CITY_JS：在当前页找城市
            return self.found.pop(0) if len(self.found) > 1 else self.found[0]
        return list(self.tabs)  # _LY_PANEL_TABS_JS


class PanelStub:
    """承载被测方法的裸对象：借用真实实现，绕开 pydantic 构造。"""

    _click_ly_panel_city = BrowserUseTool._click_ly_panel_city
    _click_city_option = BrowserUseTool._click_city_option
    _is_ly = staticmethod(BrowserUseTool._is_ly)
    _is_12306 = staticmethod(BrowserUseTool._is_12306)

    def __init__(self, panel=None):
        if panel is not None:
            self._click_ly_panel_city = panel


class TestClickLyPanelCity(unittest.TestCase):
    def run_recipe(self, page, city="杭州"):
        return asyncio.run(PanelStub()._click_ly_panel_city(page, city))

    def test_hot_city_is_clicked_where_it_is(self):
        """热门页上就有（上海）：不切分页，直接点。"""
        page = FakePage(found=[{"x": 307, "y": 322}])
        self.assertTrue(self.run_recipe(page))
        self.assertEqual(page.clicks, [(307, 322)])  # 不切分页

    def test_non_hot_city_switches_tabs_until_found(self):
        """杭州在 FGHJ：热门页没有 → 逐个点分页，点到 FGHJ 才找到 → 点城市。"""
        # 四次查找：热门页没有 → 点热门（就在热门页）还没有 → 点 ABCDE 还没有 → 点 FGHJ 后有了
        page = FakePage(found=[None, None, None, {"x": 307, "y": 556}])
        self.assertTrue(self.run_recipe(page))
        self.assertEqual(page.clicks, [(324, 303), (404, 303), (471, 303), (307, 556)])

    def test_missing_city_tries_every_tab(self):
        page = FakePage(found=[None])
        self.assertFalse(self.run_recipe(page))
        self.assertEqual(page.clicks, [(t["x"], t["y"]) for t in TABS])

    def test_closed_panel_is_not_touched(self):
        """面板没打开（找不到分页标签）：什么都不点。"""
        page = FakePage(found=[None], tabs=[])
        self.assertFalse(self.run_recipe(page))
        self.assertEqual(page.clicks, [])

    def test_page_error_is_swallowed(self):
        self.assertFalse(self.run_recipe(FakePage(found=[None], raises=True)))


class TestHookIntoGenericRecipe(unittest.TestCase):
    def test_ly_page_uses_the_panel_recipe_first(self):
        """同程页面上先走面板配方；点到了就不再跑通用选择器（它会点到页面底部的同名链接）。"""
        clicked = []

        async def panel(page, city):
            clicked.append(city)
            return True

        page = FakePage(found=[None], forbid_evaluate=True)
        self.assertTrue(
            asyncio.run(
                PanelStub(panel)._click_city_option(page, "杭州", near={"x": 1, "y": 1})
            )
        )
        self.assertEqual(clicked, ["杭州"])

    def test_other_sites_keep_the_generic_path(self):
        async def panel(page, city):
            raise AssertionError("非同程页面不应该走同程配方")

        page = FakePage(
            found=[None], url="https://www.qunar.com/", forbid_evaluate=True
        )
        self.assertFalse(
            asyncio.run(
                PanelStub(panel)._click_city_option(page, "杭州", near={"x": 1, "y": 1})
            )
        )

    def test_is_ly(self):
        is_ly = BrowserUseTool._is_ly
        self.assertTrue(is_ly(SimpleNamespace(url=LY_URL)))
        self.assertFalse(is_ly(SimpleNamespace(url="https://www.qunar.com/")))
        self.assertFalse(is_ly(SimpleNamespace()))  # 没有 url 属性
        self.assertFalse(is_ly(SimpleNamespace(url=None)))


if __name__ == "__main__":
    unittest.main()
