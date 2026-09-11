"""12306 站点策略纯逻辑单元测试（无网络、无浏览器、无 LLM）。

只覆盖"判断/回读/等终态"这类不需要真实页面的逻辑：页面用假对象（FakePage）替代。
真实点击配方由站点漂移探针 `test_12306_form.py` 直连 12306 验证。
"""

import unittest
from datetime import datetime

from app.tool.browser_use_tool import BrowserUseTool


class ToolStub:
    """承载被测方法的裸对象：直接借用真实实现，但绕开 BrowserUseTool 的 pydantic
    构造（不加载配置、不起浏览器、也没有 __del__ 噪音）。
    被测方法本身不依赖实例状态，所以裸 self 足够。"""

    _is_12306 = staticmethod(BrowserUseTool._is_12306)
    _read_12306_station = BrowserUseTool._read_12306_station
    _wait_12306_results = BrowserUseTool._wait_12306_results
    _click_city_option = BrowserUseTool._click_city_option


def make_tool():
    return ToolStub()


class FakeMouse:
    def __init__(self):
        self.clicks = []

    async def click(self, x, y):
        self.clicks.append((x, y))


class FakePage:
    """假页面：evaluate 依次返回预设值；序列耗尽后重复最后一个。"""

    def __init__(self, url="", results=None, raises=False):
        self.url = url
        self.mouse = FakeMouse()
        self._results = list(results or [])
        self._raises = raises
        self.evaluated = 0

    async def evaluate(self, js, *args):
        self.evaluated += 1
        if self._raises:
            raise RuntimeError("页面中间态")
        if not self._results:
            return None
        return self._results.pop(0) if len(self._results) > 1 else self._results[0]


class TestIs12306(unittest.TestCase):
    def test_detects_12306(self):
        page = FakePage(url="https://kyfw.12306.cn/otn/leftTicket/init")
        self.assertTrue(BrowserUseTool._is_12306(page))

    def test_other_site_is_false(self):
        page = FakePage(url="https://flight.qunar.com/")
        self.assertFalse(BrowserUseTool._is_12306(page))

    def test_no_url_attr_is_false(self):
        """page.url 取不到时不能抛异常——否则会把整条点击路径带崩。"""

        class Broken:
            @property
            def url(self):
                raise RuntimeError("页面已关闭")

        self.assertFalse(BrowserUseTool._is_12306(Broken()))


class TestRead12306Station(unittest.IsolatedAsyncioTestCase):
    async def test_returns_text_and_code(self):
        page = FakePage(results=[["北京", "BJP"]])
        self.assertEqual(await make_tool()._read_12306_station(page, False), ("北京", "BJP"))

    async def test_evaluate_failure_is_empty_pair(self):
        """回读失败必须返回空对，而不是抛异常——调用方靠空值判定"未能确认"。"""
        page = FakePage(raises=True)
        self.assertEqual(await make_tool()._read_12306_station(page, True), ("", ""))


class TestWait12306Results(unittest.IsolatedAsyncioTestCase):
    async def test_returns_row_count_when_rows_appear(self):
        page = FakePage(results=[0, 0, 54])
        self.assertEqual(await make_tool()._wait_12306_results(page, timeout=5), 54)

    async def test_returns_zero_on_timeout(self):
        """表单无效时 12306 永远 0 行且不报错——只能靠行数区分，必须如实返回 0。"""
        page = FakePage(results=[0])
        self.assertEqual(await make_tool()._wait_12306_results(page, timeout=0.1), 0)

    async def test_survives_evaluate_errors_mid_flight(self):
        """提交瞬间 evaluate 可能失败，不能因此中断等待。"""
        page = FakePage(results=[0, 0], raises=False)

        calls = {"n": 0}

        async def flaky(js, *args):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("中间态")
            return 7

        page.evaluate = flaky
        self.assertEqual(await make_tool()._wait_12306_results(page, timeout=5), 7)


class TestInfer12306Year(unittest.TestCase):
    """年份推断：12306 页面只给 MM-DD，补年份的口径必须与任务卡一致——
    否则闸会拿 '09-16' 去比 '2026-09-16'，把选对的日期报成"选错了"。"""

    def test_current_month_is_this_year(self):
        now = datetime.now()
        self.assertEqual(BrowserUseTool._infer_12306_year(now.month), now.year)

    def test_within_five_months_back_is_this_year(self):
        """差 5 个月以内仍算今年（日期快选条约 15 天窗口都落在这里）。"""
        now = datetime.now()
        t = now.month - 5
        if t < 1:
            self.skipTest("当前月份无法构造该边界")
        self.assertEqual(BrowserUseTool._infer_12306_year(t), now.year)

    def test_six_months_back_rolls_to_next_year(self):
        """差满 6 个月判定为明年的票（跨年查询）。"""
        now = datetime.now()
        t = now.month - 6
        if t < 1:
            self.skipTest("当前月份无法构造该边界")
        self.assertEqual(BrowserUseTool._infer_12306_year(t), now.year + 1)


class TestClickCityOption12306(unittest.IsolatedAsyncioTestCase):
    URL = "https://kyfw.12306.cn/otn/leftTicket/init"

    async def test_no_candidate_returns_false(self):
        """找不到候选必须返回 False——调用方据此重绑列表，而不是当作已选中继续走。"""
        page = FakePage(url=self.URL, results=[None])
        self.assertFalse(await make_tool()._click_city_option(page, "上海"))
        self.assertEqual(page.mouse.clicks, [])

    async def test_clicks_candidate_center_with_real_mouse(self):
        """必须用真实鼠标点击：JS el.click() 在 12306 会提交列表高亮项而非被点项。"""
        page = FakePage(url=self.URL, results=[{"x": 120, "y": 340}])
        self.assertTrue(await make_tool()._click_city_option(page, "北京"))
        self.assertEqual(page.mouse.clicks, [(120, 340)])


if __name__ == "__main__":
    unittest.main()
