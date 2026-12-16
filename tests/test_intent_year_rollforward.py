"""意图卡里"没写年份的日期"的顺延规则（app/intent/extractor.py 的 roll_forward_undated）。

背景（2026-12-16 评测 colloquial 用例）：用户说"帮我看看1月5日北京飞西安的机票多少钱"，当天是
12 月 16 日。提示词原先让模型"未给年份默认今年"，于是任务卡上是 2026-01-05（已经过去），而工具
在日历里选中并回读到的是 2027-01-05，两边对不上，agent 认为任务没完成、直接向用户道歉收工。
现在提示词改成"取距今最近的一次"，代码里再兜一层：没写年份且落到了今天之前的日期顺延一年。
"""

import asyncio
import unittest
from datetime import date
from types import SimpleNamespace

from app.intent import extractor
from app.intent.extractor import build_intent_card, roll_forward_undated
from app.intent.spec import get_spec


TODAY = date(2026, 12, 16)
FLIGHT = get_spec("flight_query")
QUERY = "帮我看看1月5日北京飞西安的机票多少钱"


def roll(values, query=QUERY, today=TODAY, spec=FLIGHT):
    return roll_forward_undated(values, spec, query, today)


class TestRollForwardUndated(unittest.TestCase):
    def test_undated_date_in_the_past_moves_to_next_year(self):
        values = {
            "departure": "北京",
            "arrival": "西安",
            "departure_date": "2026-01-05",
        }
        self.assertEqual(
            roll(values),
            {"departure": "北京", "arrival": "西安", "departure_date": "2027-01-05"},
        )

    def test_original_mapping_is_not_mutated(self):
        values = {"departure_date": "2026-01-05"}
        roll(values)
        self.assertEqual(values, {"departure_date": "2026-01-05"})

    def test_today_and_future_dates_stay(self):
        self.assertEqual(
            roll({"departure_date": "2026-12-16"})["departure_date"], "2026-12-16"
        )
        self.assertEqual(
            roll({"departure_date": "2026-12-21"})["departure_date"], "2026-12-21"
        )
        self.assertEqual(
            roll({"departure_date": "2027-01-05"})["departure_date"], "2027-01-05"
        )

    def test_explicit_year_is_respected(self):
        for query in ("查2026年1月5日北京飞西安的机票", "查2026-01-05北京飞西安的机票", "2026/1/5 北京到西安"):
            with self.subTest(query=query):
                self.assertEqual(
                    roll({"departure_date": "2026-01-05"}, query=query)[
                        "departure_date"
                    ],
                    "2026-01-05",
                )

    def test_past_wording_is_respected(self):
        for query in ("去年12月25号的机票多少", "上周三北京飞西安", "昨天北京到上海的机票"):
            with self.subTest(query=query):
                self.assertEqual(
                    roll({"departure_date": "2026-01-05"}, query=query)[
                        "departure_date"
                    ],
                    "2026-01-05",
                )

    def test_empty_invalid_and_non_date_fields_are_left_alone(self):
        self.assertEqual(
            roll({"departure_date": None, "departure": "北京"}),
            {"departure_date": None, "departure": "北京"},
        )
        self.assertEqual(
            roll({"departure_date": "2026-13-40"}), {"departure_date": "2026-13-40"}
        )
        self.assertEqual(
            roll({"departure_date": "2026-01-05"}, query=None)["departure_date"],
            "2026-01-05",
        )
        self.assertEqual(
            roll({"departure_date": "2026-01-05"}, query="")["departure_date"],
            "2026-01-05",
        )

    def test_feb_29_becomes_feb_28_next_year(self):
        values = {"departure_date": "2024-02-29"}
        self.assertEqual(
            roll(values, query="看看2月29日北京飞上海的机票", today=date(2024, 3, 1))[
                "departure_date"
            ],
            "2025-02-28",
        )


class _FakeLLM:
    """假装是提取用的 LLM：固定返回一张"模型按今年算"的卡。"""

    def __init__(self, arguments, tool="submit_flight_query"):
        self.arguments = arguments
        self.tool = tool

    async def ask_tool(self, messages, tools, tool_choice, system_msgs=None, **kwargs):
        return SimpleNamespace(
            tool_calls=[
                SimpleNamespace(
                    function=SimpleNamespace(name=self.tool, arguments=self.arguments)
                )
            ]
        )


class TestBuildIntentCardWiring(unittest.TestCase):
    def test_card_date_is_rolled_forward_even_if_the_model_says_this_year(self):
        arguments = (
            '{"departure": "北京", "arrival": "西安", "departure_date": "2026-01-05"}'
        )
        card = asyncio.run(build_intent_card(QUERY, _FakeLLM(arguments), today=TODAY))
        self.assertIsNotNone(card)
        self.assertEqual(card.values["departure_date"], "2027-01-05")
        self.assertEqual(card.values["departure"], "北京")

    def test_explicit_year_in_query_is_kept(self):
        arguments = (
            '{"departure": "北京", "arrival": "西安", "departure_date": "2026-01-05"}'
        )
        query = "查2026年1月5日北京飞西安的机票"
        card = asyncio.run(build_intent_card(query, _FakeLLM(arguments), today=TODAY))
        self.assertEqual(card.values["departure_date"], "2026-01-05")

    def test_generic_task_still_means_no_card(self):
        card = asyncio.run(
            build_intent_card(
                QUERY, _FakeLLM("{}", tool="submit_generic_task"), today=TODAY
            )
        )
        self.assertIsNone(card)

    def test_prompt_states_the_nearest_occurrence_rule(self):
        prompt = extractor.load_prompts("intent")["extractor_user"]
        self.assertIn("取距今最近的一次", prompt)
        self.assertNotIn("默认今年", prompt)


if __name__ == "__main__":
    unittest.main()
