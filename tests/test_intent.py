"""意图引擎纯逻辑单元测试（无网络、无 LLM）。

覆盖：匹配策略（含日期归一化）、场景配置加载、字段绑定、值断言、URL 终闸、
提示词注入摘要、提取值清洗与动态 schema 生成。
LLM 提取路径（build_intent_card）不在此测——联网且非确定性，由 E2E 验收。
"""

import unittest
from urllib.parse import quote

from app.intent.card import IntentCard
from app.intent.extractor import _generic_tool, _spec_tool, clean_values
from app.intent.matchers import apply_match, normalize_date
from app.intent.spec import get_spec, load_specs


def make_flight_card(**value_overrides) -> IntentCard:
    """标准机票卡：北京→西安 2026-09-28（值可覆盖，传 None 表示未提取到）。"""
    spec = get_spec("flight_query")
    values = {"departure": "北京", "arrival": "西安", "departure_date": "2026-09-28"}
    values.update(value_overrides)
    return IntentCard(spec=spec, values=values, raw_query="查机票")


class TestNormalizeDate(unittest.TestCase):
    def test_compact_iso(self):
        # LLM 常返回非补零写法
        self.assertEqual(normalize_date("2027-1-16"), "2027-01-16")

    def test_chinese_format(self):
        self.assertEqual(normalize_date("2027年1月16日"), "2027-01-16")

    def test_slash_and_dot(self):
        self.assertEqual(normalize_date("2027/1/16"), "2027-01-16")
        self.assertEqual(normalize_date("2027.1.16"), "2027-01-16")

    def test_extracts_from_longer_string(self):
        # URL 参数值可能带时间后缀
        self.assertEqual(normalize_date("2026-09-28T08:00:00"), "2026-09-28")

    def test_already_normalized_passthrough(self):
        self.assertEqual(normalize_date(" 2026-09-28 "), "2026-09-28")

    def test_invalid_calendar_date_rejected(self):
        # 格式合法但日历上不存在
        self.assertIsNone(normalize_date("2027-13-40"))

    def test_garbage_rejected(self):
        self.assertIsNone(normalize_date(""))
        self.assertIsNone(normalize_date(None))
        self.assertIsNone(normalize_date(20270116))
        self.assertIsNone(normalize_date("下周三"))


class TestApplyMatch(unittest.TestCase):
    def test_eq(self):
        self.assertTrue(apply_match("eq", "北京", "北京"))
        self.assertFalse(apply_match("eq", "北京", "上海"))

    def test_contains_tolerates_suffix(self):
        self.assertTrue(apply_match("contains", "北京", "北京(BJS)"))
        self.assertFalse(apply_match("contains", "北京", "上海(SHA)"))

    def test_city_bidirectional(self):
        self.assertTrue(apply_match("city", "北京", "北京(BJS)"))
        self.assertFalse(apply_match("city", "北京", "上海"))

    def test_date_variant_equality(self):
        # 卡上是 ISO，页面回读可能是中文/非补零写法
        self.assertTrue(apply_match("date", "2027-01-16", "2027年1月16日"))
        self.assertTrue(apply_match("date", "2027-01-16", "2027-1-16"))
        self.assertFalse(apply_match("date", "2026-09-28", "2026-09-27"))

    def test_date_unparseable_actual_is_mismatch(self):
        self.assertFalse(apply_match("date", "2026-09-28", "选个日期"))

    def test_unknown_strategy_falls_back_to_eq(self):
        self.assertTrue(apply_match("fuzzy", "北京", "北京"))
        self.assertFalse(apply_match("fuzzy", "北京", "天津"))


class TestLoadSpecs(unittest.TestCase):
    def test_all_domains_loaded(self):
        domains = {s.domain for s in load_specs()}
        self.assertIn("flight_query", domains)
        self.assertIn("hotel_query", domains)
        self.assertIn("train_query", domains)

    def test_flight_fields_parsed(self):
        spec = get_spec("flight_query")
        self.assertEqual(
            set(spec.fields), {"departure", "arrival", "departure_date"}
        )
        self.assertEqual(spec.fields["departure_date"].ftype, "date")
        self.assertIsNotNone(spec.fields["departure_date"].bind_pattern)

    def test_flight_url_asserts_parsed(self):
        spec = get_spec("flight_query")
        self.assertEqual(spec.url_asserts["departure_date"].param, "searchDepartureTime")
        self.assertEqual(spec.url_asserts["arrival"].match, "contains")

    def test_hotel_has_no_url_asserts(self):
        # hotel 只配 input_asserts——url_asserts 缺省应为空而非报错
        self.assertEqual(get_spec("hotel_query").url_asserts, {})

    def test_execution_notes_parsed(self):
        # 执行要点进配置（站点知识随卡注入）；未配置的领域缺省为空
        notes = " ".join(get_spec("train_query").execution_notes)
        self.assertIn("kyfw.12306.cn", notes)  # 官方 12306 GUI 表单路径（实测）
        self.assertIn("禁止拼接", notes)  # 设计约束：全程真实表单，不拼结果页 URL
        self.assertEqual(get_spec("flight_query").execution_notes, [])
        self.assertEqual(get_spec("hotel_query").execution_notes, [])

    def test_get_unknown_domain_returns_none(self):
        self.assertIsNone(get_spec("bus_query"))

    def test_train_fields_parsed(self):
        # 第三场景：字段集与机票相同——火车票查询表单本来也只有出发地/到达地/出发日
        spec = get_spec("train_query")
        self.assertEqual(set(spec.fields), {"departure", "arrival", "departure_date"})
        self.assertEqual(spec.fields["departure_date"].ftype, "date")

    def test_train_url_asserts_parsed(self):
        # 参数名来自 2026-09-10 实测结果页 stationToStation.htm
        spec = get_spec("train_query")
        self.assertEqual(spec.url_asserts["departure"].param, "fromStation")
        self.assertEqual(spec.url_asserts["arrival"].param, "toStation")
        self.assertEqual(spec.url_asserts["departure_date"].param, "date")
        self.assertEqual(spec.url_asserts["departure"].match, "city")


class TestBindFieldFlight(unittest.TestCase):
    def setUp(self):
        self.card = make_flight_card()

    def test_city_descriptions(self):
        self.assertEqual(self.card.bind_field("出发城市"), "departure")
        self.assertEqual(self.card.bind_field("到达城市"), "arrival")

    def test_date_description_binds_by_pattern(self):
        # "9月28日" 不含任何关键词，靠 bind_pattern 绑定
        self.assertEqual(self.card.bind_field("9月28日"), "departure_date")
        self.assertEqual(self.card.bind_field("2026-09-20"), "departure_date")
        self.assertEqual(self.card.bind_field("28号"), "departure_date")

    def test_mixed_description_binds_to_date_not_city(self):
        # "出发日期" 同时命中 出发(departure) 与 日期(departure_date) 的关键词，
        # bind_priority 必须让它绑到日期字段，否则会用日期值误比城市字段
        self.assertEqual(self.card.bind_field("出发日期"), "departure_date")

    def test_unrelated_description_returns_none(self):
        self.assertIsNone(self.card.bind_field("登录"))
        self.assertIsNone(self.card.bind_field(""))


class TestBindFieldHotel(unittest.TestCase):
    """第二场景证明配置驱动：同一引擎，不同 yaml，绑定语义正确。"""

    def setUp(self):
        self.card = IntentCard(
            spec=get_spec("hotel_query"),
            values={"city": "上海", "checkin": "2026-10-01", "checkout": "2026-10-03"},
        )

    def test_bindings(self):
        self.assertEqual(self.card.bind_field("入住日期"), "checkin")
        self.assertEqual(self.card.bind_field("离店日期"), "checkout")
        self.assertEqual(self.card.bind_field("城市"), "city")

    def test_verify_url_empty_without_asserts(self):
        # 未配置 url_asserts 的场景，URL 终闸直接空跳
        self.assertEqual(self.card.verify_url("https://hotel.qunar.com/?city=上海"), [])


class TestBindFieldTrain(unittest.TestCase):
    """第三场景：同一引擎、不同 yaml，绑定语义须与机票一致。"""

    def setUp(self):
        self.card = IntentCard(
            spec=get_spec("train_query"),
            values={"departure": "北京", "arrival": "上海", "departure_date": "2026-09-28"},
        )

    def test_city_and_date_bindings(self):
        self.assertEqual(self.card.bind_field("出发站"), "departure")
        self.assertEqual(self.card.bind_field("到达站"), "arrival")
        # "出发日期" 同时命中"出发"与"日期/出发日"，必须绑日期字段
        self.assertEqual(self.card.bind_field("出发日期"), "departure_date")
        self.assertEqual(self.card.bind_field("9月28日"), "departure_date")

    def test_non_form_descriptions_return_none(self):
        # 车次/席别不是查询表单的输入项（不设字段），描述绑不上 → 跳过校验
        self.assertIsNone(self.card.bind_field("车次输入框"))
        self.assertIsNone(self.card.bind_field("席别筛选"))
        self.assertIsNone(self.card.bind_field("登录"))

    def test_city_mismatch_warns(self):
        note = self.card.check_value("arrival", "杭州")
        self.assertIn("⚠️", note)
        self.assertIn("到达城市", note)


class TestCheckValue(unittest.TestCase):
    def test_city_with_suffix_matches(self):
        note = make_flight_card().check_value("arrival", "西安(XIY)")
        self.assertIn("✓", note)
        self.assertIn("西安", note)

    def test_mismatch_warns_with_label(self):
        note = make_flight_card().check_value("departure", "天津")
        self.assertIn("⚠️", note)
        self.assertIn("天津", note)
        self.assertIn("出发城市", note)  # 文案带字段中文名，agent 才知道错在哪

    def test_date_variant_matches(self):
        note = make_flight_card().check_value("departure_date", "2026-9-28")
        self.assertIn("✓", note)

    def test_missing_expected_value_skips(self):
        # 字段未提取到值 → 无法比较 → 跳过而非误报
        self.assertEqual(make_flight_card(departure=None).check_value("departure", "天津"), "")


class TestVerifyUrl(unittest.TestCase):
    """搜索 URL 终闸：qunar 结果页 search* 参数对卡校验。"""

    URL = (
        "https://flight.qunar.com/site/oneway/list.htm"
        "?searchDepartureTime={date}"
        "&searchDepartureAirport={dep}"
        "&searchArrivalAirport={arr}"
        "&nextTracks=1"
    )

    def _url(self, date="2026-09-28", dep="北京", arr="西安"):
        return self.URL.format(date=date, dep=quote(dep), arr=quote(arr))

    def test_all_match(self):
        notes = make_flight_card().verify_url(self._url())
        self.assertEqual(len(notes), 3)
        self.assertTrue(all(n.startswith("✓") for n in notes), notes)

    def test_date_mismatch_warns(self):
        # 日期点错格/带默认日期搜出去——URL 会暴露真相
        notes = make_flight_card().verify_url(self._url(date="2026-09-27"))
        bad = [n for n in notes if "searchDepartureTime" in n]
        self.assertEqual(len(bad), 1)
        self.assertIn("⚠️", bad[0])
        self.assertIn("2026-09-27", bad[0])

    def test_arrival_mismatch_warns(self):
        notes = make_flight_card().verify_url(self._url(arr="上海"))
        bad = [n for n in notes if "searchArrivalAirport" in n]
        self.assertEqual(len(bad), 1)
        self.assertIn("⚠️", bad[0])

    def test_city_param_with_suffix_still_matches(self):
        # 真实 URL 城市参数常带机场码后缀，如 "北京(BJS)"
        notes = make_flight_card().verify_url(self._url(dep="北京(BJS)"))
        dep_notes = [n for n in notes if "searchDepartureAirport" in n]
        self.assertEqual(len(dep_notes), 1)
        self.assertIn("✓", dep_notes[0])

    def test_missing_field_value_skips_its_assert(self):
        notes = make_flight_card(arrival=None).verify_url(self._url())
        self.assertFalse(any("searchArrivalAirport" in n for n in notes))

    def test_non_flight_url_returns_empty(self):
        card = make_flight_card()
        self.assertEqual(card.verify_url("https://www.qunar.com/"), [])
        self.assertEqual(card.verify_url(""), [])
        self.assertEqual(card.verify_url(None), [])

    def test_train_url_all_match(self):
        # 实测火车票结果页参数：fromStation/toStation/date
        card = IntentCard(
            spec=get_spec("train_query"),
            values={"departure": "北京", "arrival": "上海", "departure_date": "2026-09-28"},
        )
        notes = card.verify_url(
            "https://train.qunar.com/stationToStation.htm"
            "?fromStation=%E5%8C%97%E4%BA%AC&toStation=%E4%B8%8A%E6%B5%B7&date=2026-09-28"
        )
        self.assertEqual(len(notes), 3)
        self.assertTrue(all(n.startswith("✓") for n in notes), notes)

    def test_train_url_date_mismatch_warns(self):
        card = IntentCard(
            spec=get_spec("train_query"),
            values={"departure": "北京", "arrival": "上海", "departure_date": "2026-09-28"},
        )
        notes = card.verify_url(
            "https://train.qunar.com/stationToStation.htm"
            "?fromStation=%E5%8C%97%E4%BA%AC&toStation=%E4%B8%8A%E6%B5%B7&date=2026-09-29"
        )
        bad = [n for n in notes if "date" in n]
        self.assertEqual(len(bad), 1)
        self.assertIn("⚠️", bad[0])


class TestSummary(unittest.TestCase):
    def test_contains_labels_and_values(self):
        s = make_flight_card().summary()
        self.assertIn("出发城市", s)
        self.assertIn("北京", s)
        self.assertIn("2026-09-28", s)
        self.assertIn("任务卡", s)

    def test_all_values_missing_returns_empty(self):
        # 一个值都没提取到 → 不注入任何基准块
        card = make_flight_card(departure=None, arrival=None, departure_date=None)
        self.assertEqual(card.summary(), "")

    def test_partial_values_list_present_ones(self):
        s = make_flight_card(departure_date=None).summary()
        self.assertIn("出发城市", s)
        self.assertNotIn("出发日期", s)

    def test_summary_appends_execution_notes(self):
        # 配置了执行要点的领域，summary 一并注入（无字段的领域不会走到这里）
        card = IntentCard(
            spec=get_spec("train_query"),
            values={"departure": "北京", "arrival": "上海", "departure_date": "2026-09-28"},
        )
        s = card.summary()
        self.assertIn("执行要点", s)
        self.assertIn("kyfw.12306.cn", s)
        # flight 未配 notes，summary 不应出现该小节
        self.assertNotIn("执行要点", make_flight_card().summary())

    def test_summary_line_has_domain_and_values(self):
        line = make_flight_card().summary_line()
        self.assertIn("flight_query", line)
        self.assertIn("2026-09-28", line)


class TestCleanValues(unittest.TestCase):
    """LLM 提取值清洗（纯逻辑部分）。"""

    def test_date_field_normalized(self):
        values = clean_values(
            get_spec("flight_query"),
            {"departure": "北京", "arrival": "西安", "departure_date": "2026-9-28"},
        )
        self.assertEqual(values["departure_date"], "2026-09-28")

    def test_invalid_date_becomes_none(self):
        values = clean_values(
            get_spec("flight_query"), {"departure_date": "下周三"}
        )
        self.assertIsNone(values["departure_date"])

    def test_blank_and_null_become_none(self):
        values = clean_values(
            get_spec("flight_query"), {"departure": None, "arrival": "  "}
        )
        self.assertIsNone(values["departure"])
        self.assertIsNone(values["arrival"])

    def test_non_dict_input(self):
        values = clean_values(get_spec("flight_query"), "not a dict")
        self.assertEqual(values, {"departure": None, "arrival": None, "departure_date": None})


class TestSpecToolGeneration(unittest.TestCase):
    """提取工具 schema 由配置动态生成——配置驱动通用性的直接验证。"""

    def test_flight_tool_schema(self):
        tool = _spec_tool(get_spec("flight_query"))
        self.assertEqual(tool["function"]["name"], "submit_flight_query")
        self.assertEqual(
            set(tool["function"]["parameters"]["properties"]),
            {"departure", "arrival", "departure_date"},
        )
        # date 字段的描述要引导模型输出绝对日期
        self.assertIn(
            "YYYY-MM-DD",
            tool["function"]["parameters"]["properties"]["departure_date"]["description"],
        )

    def test_hotel_tool_schema_differs(self):
        tool = _spec_tool(get_spec("hotel_query"))
        self.assertEqual(tool["function"]["name"], "submit_hotel_query")
        self.assertEqual(
            set(tool["function"]["parameters"]["properties"]),
            {"city", "checkin", "checkout"},
        )

    def test_train_tool_schema(self):
        # 字段集与机票相同，但工具名不同——分类靠工具名分叉，卡注入的领域说明也不同
        tool = _spec_tool(get_spec("train_query"))
        self.assertEqual(tool["function"]["name"], "submit_train_query")
        self.assertEqual(
            set(tool["function"]["parameters"]["properties"]),
            {"departure", "arrival", "departure_date"},
        )

    def test_generic_tool_lists_configured_domains(self):
        # 兜底工具描述由配置动态生成——否则新增场景后这里会残留过期文案
        desc = _generic_tool(load_specs())["function"]["description"]
        for spec in load_specs():
            self.assertIn(spec.description, desc)


if __name__ == "__main__":
    unittest.main()
