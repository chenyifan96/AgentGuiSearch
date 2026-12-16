"""同程机票链路相关逻辑的单元测试（无网络、无浏览器、无 LLM）。

覆盖 2026-12-16 为"机票查询改走同程"新增或修改的纯逻辑：导航重定向说明、
按页面文字点击的停止条件、带年份的日期回读、同程结果页摘要。
真实点击配方由零 token 探针在真站上验证（项目根目录的 BrowserUseTool 方法直跑）。
"""

import unittest
from datetime import date
from unittest.mock import patch

from app.tool.browser_use_tool import (BrowserUseTool, _is_same_page,
                                       _redirect_note)


class ToolStub:
    """承载被测方法的裸对象：借用真实实现，绕开 pydantic 构造与浏览器。"""

    _click_page_text = BrowserUseTool._click_page_text
    _read_ly_results_digest = BrowserUseTool._read_ly_results_digest

    def __init__(self):
        self.price_texts = []

    def _maybe_record_prices(self, text, source):
        self.price_texts.append(text)


class FakePage:
    """假页面：evaluate 返回预设值（或抛异常），并记录调用次数。"""

    def __init__(self, url="", result=None, raises=False):
        self.url = url
        self._result = result
        self._raises = raises
        self.evaluated = 0

    async def evaluate(self, js, *args):
        self.evaluated += 1
        if self._raises:
            raise RuntimeError("页面中间态")
        return self._result


def calendar(count=7, start=17):
    """12 月 17 日起连续几天的价格日历行；星期按 2026 年 12 月的真实日期生成。"""
    return [
        {
            "date": f"12-{d:02d}",
            "label": "12-%02d 周%s" % (d, "一二三四五六日"[date(2026, 12, d).weekday()]),
            "price": 300 + d,
        }
        for d in range(start, start + count)
    ]


class TestRedirectNote(unittest.TestCase):
    def test_same_page_ignores_trailing_slash_and_query(self):
        self.assertTrue(_is_same_page("https://www.ly.com", "https://www.ly.com/"))
        self.assertTrue(
            _is_same_page(
                "https://www.ly.com/flights/home", "https://www.ly.com/flights/home?x=1"
            )
        )
        self.assertEqual(
            _redirect_note("https://www.ly.com", "https://www.ly.com/"), ""
        )

    def test_redirected_to_other_host_is_reported(self):
        # 2026-12-16 实测：flight.qunar.com 被重定向到 www.qunar.com 品牌页
        note = _redirect_note("https://flight.qunar.com", "https://www.qunar.com/")
        self.assertIn("重定向", note)
        self.assertIn("https://www.qunar.com/", note)
        self.assertIn("https://flight.qunar.com", note)

    def test_redirected_to_other_path_is_reported(self):
        note = _redirect_note("https://www.ly.com/a", "https://www.ly.com/b")
        self.assertIn("重定向", note)

    def test_missing_final_url_is_silent(self):
        self.assertEqual(_redirect_note("https://www.ly.com/a", ""), "")
        self.assertEqual(_redirect_note("https://www.ly.com/a", None), "")


class TestClickPageText(unittest.TestCase):
    """按页面文字点击：目标是"文字旁边的控件"时不能去点文字本身。"""

    def test_stop_words_skip_without_touching_the_page(self):
        page = FakePage(result={"text": "价格日历", "x": 1, "y": 1})
        tool = ToolStub()
        for description in (
            "价格日历右侧的翻页箭头",
            "到达城市输入框",
            "下拉列表中的上海",
        ):
            self.assertIsNone(asyncio_run(tool._click_page_text(page, description)))
        self.assertEqual(page.evaluated, 0)

    def test_normal_description_uses_the_page(self):
        page = FakePage(result={"text": "机票", "x": 10, "y": 20})
        hit = asyncio_run(ToolStub()._click_page_text(page, "导航栏上的机票图标"))
        self.assertEqual(hit["text"], "机票")
        self.assertEqual(page.evaluated, 1)

    def test_page_error_is_none(self):
        page = FakePage(raises=True)
        self.assertIsNone(asyncio_run(ToolStub()._click_page_text(page, "机票")))


class TestDateWithYear(unittest.TestCase):
    """翻页和回读都要带年份：只比月日会把 2027-12-20 当成目标的 12月20日。"""

    def test_explicit_year_is_extracted(self):
        self.assertEqual(BrowserUseTool._extract_target_year("2027年1月15日"), 2027)
        self.assertEqual(BrowserUseTool._extract_target_year("2027-01-16"), 2027)
        self.assertIsNone(BrowserUseTool._extract_target_year("12月20日"))

    def test_year_resolves_to_next_occurrence(self):
        with patch("app.tool.browser.form_date.date") as fake_date:
            fake_date.today.return_value = date(2026, 12, 16)
            self.assertEqual(BrowserUseTool._resolve_target_year(12, 20, None), 2026)
            self.assertEqual(BrowserUseTool._resolve_target_year(1, 15, None), 2027)
            # 描述里写明了年份就以它为准
            self.assertEqual(BrowserUseTool._resolve_target_year(1, 15, 2030), 2030)
            self.assertIsNone(BrowserUseTool._resolve_target_year(None, 15, None))

    def test_readback_must_match_year(self):
        matches = BrowserUseTool._date_value_matches
        self.assertTrue(matches("2026-12-20", 2026, 12, 20))
        self.assertFalse(matches("2027-12-20", 2026, 12, 20))
        self.assertFalse(matches("2026-12-21", 2026, 12, 20))
        # 回读值不带年份时只比月日
        self.assertTrue(matches("12月20日", 2026, 12, 20))
        # 只有"20号"的目标：任何月份都行
        self.assertTrue(matches("2026-12-20", None, None, 20))


class TestLyResultsDigest(unittest.TestCase):
    def test_target_date_and_cheapest_flights(self):
        page = FakePage(
            url="https://www.ly.com/flights/itinerary/oneway/PEK-SHA?date=2026-12-20&from=%E5%8C%97%E4%BA%AC",
            result={
                "calendar": calendar(),
                "flights": [
                    {"price": 450, "text": "东方航空MU5168 08:05 虹桥机场T2 ¥450起"},
                    {"price": 400, "text": "东方航空MU5186 07:30 浦东机场T1 ¥400起"},
                ],
            },
        )
        tool = ToolStub()
        digest = asyncio_run(tool._read_ly_results_digest(page))
        self.assertIn("目标日期 12-20 周日 最低价 ¥320（来源：同程机票）", digest)
        self.assertIn("价格日历（每天最低价）：12-17 周四 ¥317", digest)
        self.assertIn("共 2 趟可选航班", digest)
        # 按价格从低到高
        self.assertLess(digest.index("MU5186"), digest.index("MU5168"))
        # "日期+价格"写进进度便签，供最终答案兜底提取
        self.assertTrue(any("12-20 周日 ¥320" in t for t in tool.price_texts))

    def test_same_month_day_in_another_year_is_not_a_match(self):
        # 日历行不带年份、长达一年多：2027-12-20（周一）不能匹配到 2026-12-20（周日）那一行
        page = FakePage(
            url="https://www.ly.com/flights/itinerary/oneway/PEK-SHA?date=2027-12-20",
            result={"calendar": calendar(), "flights": []},
        )
        digest = asyncio_run(ToolStub()._read_ly_results_digest(page))
        self.assertIn("没有目标日期 12-20 的报价", digest)
        self.assertIn("可能尚未开售", digest)

    def test_date_without_quote_says_so(self):
        page = FakePage(
            url="https://www.ly.com/flights/itinerary/oneway/PEK-SHA?date=2026-12-30",
            result={"calendar": calendar(), "flights": []},
        )
        digest = asyncio_run(ToolStub()._read_ly_results_digest(page))
        self.assertIn("没有目标日期 12-30 的报价", digest)
        self.assertIn("可能尚未开售", digest)

    def test_flights_only_page(self):
        page = FakePage(
            url="https://www.ly.com/flights/itinerary/oneway/PEK-SHA?date=2026-12-20",
            result={
                "calendar": [],
                "flights": [{"price": 400, "text": "MU5186 ¥400起"}],
            },
        )
        digest = asyncio_run(ToolStub()._read_ly_results_digest(page))
        self.assertIn("MU5186", digest)
        self.assertNotIn("价格日历里没有", digest)

    def test_other_pages_return_empty(self):
        page = FakePage(
            url="https://www.ly.com/flights/home",
            result={"calendar": [], "flights": []},
        )
        self.assertEqual(asyncio_run(ToolStub()._read_ly_results_digest(page)), "")
        broken = FakePage(url="https://www.ly.com/", raises=True)
        self.assertEqual(asyncio_run(ToolStub()._read_ly_results_digest(broken)), "")


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()
