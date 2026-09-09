"""任务卡纯逻辑单元测试（无网络、无 LLM）。

覆盖三块可离线验证的逻辑：
1. _normalize_date：多写法归一化 + 非法日期拒绝
2. verify_search_url：搜索结果页 URL 参数对卡校验（✓/⚠️/非机票页空）
3. summary / summary_line：提示词注入块与非机票查询的空降级

LLM 构建路径（build_task_card）不在此测——联网且非确定性，由 E2E 验收。
"""

import unittest
from urllib.parse import quote

from app.task_card import TaskCard


def make_card(**kwargs) -> TaskCard:
    """标准机票卡：北京→三亚 2027-01-16（其余字段可覆盖）。"""
    base = dict(
        task_type="flight_query",
        departure="北京",
        arrival="三亚",
        departure_date="2027-01-16",
        raw_query="帮我查2027年1月16日北京到三亚的机票",
    )
    base.update(kwargs)
    return TaskCard(**base)


class TestNormalizeDate(unittest.TestCase):
    def test_compact_iso(self):
        # LLM 常返回非补零写法
        self.assertEqual(TaskCard._normalize_date("2027-1-16"), "2027-01-16")

    def test_chinese_format(self):
        self.assertEqual(TaskCard._normalize_date("2027年1月16日"), "2027-01-16")

    def test_slash_and_dot(self):
        self.assertEqual(TaskCard._normalize_date("2027/1/16"), "2027-01-16")
        self.assertEqual(TaskCard._normalize_date("2027.1.16"), "2027-01-16")

    def test_already_normalized_passthrough(self):
        self.assertEqual(TaskCard._normalize_date(" 2027-01-16 "), "2027-01-16")

    def test_invalid_calendar_date_rejected(self):
        # 2027-13-40 格式合法但日历上不存在
        self.assertIsNone(TaskCard._normalize_date("2027-13-40"))

    def test_garbage_rejected(self):
        self.assertIsNone(TaskCard._normalize_date(""))
        self.assertIsNone(TaskCard._normalize_date(None))
        self.assertIsNone(TaskCard._normalize_date(20270116))
        self.assertIsNone(TaskCard._normalize_date("下周三"))


class TestFromLlmJson(unittest.TestCase):
    def test_full_flight_payload(self):
        card = TaskCard.from_llm_json(
            {
                "task_type": "flight_query",
                "departure": "北京",
                "arrival": "三亚",
                "departure_date": "2027-1-16",  # 非补零也应被归一化
            },
            raw_query="查机票",
        )
        self.assertTrue(card.is_flight_query)
        self.assertEqual(card.departure_date, "2027-01-16")
        self.assertEqual(card.raw_query, "查机票")

    def test_bad_task_type_falls_back_to_generic(self):
        # 模型越界输出（schema 外的枚举值）不能炸，降级 generic
        card = TaskCard.from_llm_json({"task_type": "hotel_query"})
        self.assertEqual(card.task_type, "generic")
        self.assertFalse(card.is_flight_query)

    def test_null_and_blank_fields_become_none(self):
        card = TaskCard.from_llm_json(
            {"task_type": "flight_query", "departure": None, "arrival": "  "}
        )
        self.assertIsNone(card.departure)
        self.assertIsNone(card.arrival)
        self.assertIsNone(card.departure_date)

    def test_non_dict_input(self):
        card = TaskCard.from_llm_json("not a dict")
        self.assertEqual(card.task_type, "generic")


class TestVerifySearchUrl(unittest.TestCase):
    """搜索 URL 最后一道闸：qunar 结果页 search* 参数对卡校验。"""

    URL = (
        "https://flight.qunar.com/site/oneway/list.htm"
        "?searchDepartureTime={date}"
        "&searchDepartureAirport={dep}"
        "&searchArrivalAirport={arr}"
        "&nextTracks=1"
    )

    def _url(self, date="2027-01-16", dep="北京", arr="三亚"):
        return self.URL.format(date=date, dep=quote(dep), arr=quote(arr))

    def test_all_match(self):
        notes = make_card().verify_search_url(self._url())
        self.assertEqual(len(notes), 3)
        self.assertTrue(all(n.startswith("✓") for n in notes), notes)

    def test_date_mismatch_warns(self):
        # 日期点错格/带默认日期搜出去——URL 会暴露真相
        notes = make_card().verify_search_url(self._url(date="2027-01-17"))
        self.assertEqual(len(notes), 3)
        bad = [n for n in notes if "搜索日期" in n]
        self.assertEqual(len(bad), 1)
        self.assertIn("⚠️", bad[0])
        self.assertIn("2027-01-17", bad[0])

    def test_arrival_mismatch_warns(self):
        notes = make_card().verify_search_url(self._url(arr="上海"))
        bad = [n for n in notes if "到达城市" in n]
        self.assertEqual(len(bad), 1)
        self.assertIn("⚠️", bad[0])

    def test_city_param_with_suffix_still_matches(self):
        # 真实 URL 城市参数常带机场码后缀，如 "北京(BJS)"
        notes = make_card().verify_search_url(self._url(dep="北京(BJS)"))
        dep_notes = [n for n in notes if "出发城市" in n]
        self.assertEqual(len(dep_notes), 1)
        self.assertIn("✓", dep_notes[0])

    def test_non_flight_url_returns_empty(self):
        card = make_card()
        self.assertEqual(card.verify_search_url("https://www.qunar.com/"), [])
        self.assertEqual(card.verify_search_url(""), [])
        self.assertEqual(card.verify_search_url(None), [])


class TestSummary(unittest.TestCase):
    def test_flight_summary_contains_route_and_date(self):
        s = make_card().summary()
        self.assertIn("北京 → 三亚", s)
        self.assertIn("2027-01-16", s)
        self.assertIn("任务卡", s)

    def test_generic_summary_is_empty(self):
        # 非出行查询不注入任何基准块，保持 agent 通用性
        card = TaskCard(task_type="generic", raw_query="写一首关于秋天的诗")
        self.assertEqual(card.summary(), "")
        self.assertIn("generic", card.summary_line())

    def test_missing_date_still_shows_route(self):
        s = make_card(departure_date=None).summary()
        self.assertIn("北京 → 三亚", s)
        self.assertNotIn("出发日期", s)


if __name__ == "__main__":
    unittest.main()
