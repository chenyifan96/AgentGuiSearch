"""judge.py 纯函数判分的单元测试（无网络/无 app 依赖，可进 CI）。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval"))

from judge import (  # noqa: E402
    extract_dates,
    extract_prices,
    get_first_line,
    has_real_answer,
    judge_case,
)


class TestExtractDates:
    def test_chinese(self):
        assert extract_dates("9月20日（周日）最低价") == [(9, 20)]

    def test_iso(self):
        assert extract_dates("2026-09-20 出发") == [(9, 20)]

    def test_iso_slash_and_cn_year(self):
        assert (1, 14) in extract_dates("2027/1/14 与 2027年1月14日")

    def test_bare_mmdd(self):
        assert (9, 20) in extract_dates("09-20 周日：¥350")
        assert (9, 20) in extract_dates("9/20")

    def test_none(self):
        assert extract_dates("没有日期的文本") == []
        assert extract_dates("") == []

    def test_full_date_not_misparsed(self):
        # 完整日期 2026-09-20 不应被拆出 (20, 9) 之类的误报
        assert (20, 9) not in extract_dates("2026-09-20")


class TestExtractPrices:
    def test_yuan_symbol(self):
        assert extract_prices("最低价 ¥350") == [350]

    def test_comma(self):
        assert 1077 in extract_prices("¥1,077 起")

    def test_yuan_suffix(self):
        assert 350 in extract_prices("票价350元")

    def test_none(self):
        assert extract_prices("2026年9月") == []


class TestFirstLineAndAnswer:
    def test_first_line(self):
        assert get_first_line("第一行\n第二行") == "第一行"
        assert get_first_line("\n\n  前导空行  \n后") == "前导空行"
        assert get_first_line("") == ""

    def test_has_real_answer(self):
        assert has_real_answer("9月20日 北京→杭州 最低价 ¥350，来源：去哪儿价格日历。")
        assert not has_real_answer("")
        assert not has_real_answer("任务已结束，但未收集到有效数据。")
        assert not has_real_answer("Step 1: go_to_url...\nStep 2: click")


GOOD = (
    "9月20日（周日）北京→杭州 最低价 ¥350（来源：去哪儿网价格日历）。\n"
    "前后参考：9月19日 ¥380，9月21日 ¥360。"
)


class TestJudgeCase:
    def test_full(self):
        v = judge_case(9, 20, GOOD, steps=8, tokens=45805)
        assert v["status"] == "full"
        assert v["passed"] is True

    def test_wrong_date(self):
        v = judge_case(10, 1, GOOD)
        assert v["status"] == "fail"
        assert "date_correct" in v["fail_reasons"]

    def test_fluff_answer(self):
        # 长度足够但没有日期和价格 → 核心项挂两项
        v = judge_case(9, 20, "已为您查询完毕，页面有价格信息，可自行查看。")
        assert v["status"] == "fail"
        assert "date_correct" in v["fail_reasons"]
        assert "price_present" in v["fail_reasons"]

    def test_pass_not_full_when_over_budget(self):
        v = judge_case(9, 20, GOOD, steps=20, tokens=200000)
        assert v["status"] == "pass"
        assert v["checks"]["steps_ok"] is False
        assert v["passed"] is True

    def test_metrics_none_skipped(self):
        v = judge_case(9, 20, GOOD)
        assert v["checks"]["steps_ok"] is None
        assert v["status"] == "full"  # None（未采集）不拖累质量项

    def test_body_data_first_line_fluff(self):
        ans = "查询完成，详情如下：\n9月20日（周日）北京→杭州 最低价 ¥350。"
        v = judge_case(9, 20, ans, steps=8, tokens=50000)
        assert v["passed"] is True
        assert v["checks"]["first_line_direct"] is False
        assert v["status"] == "pass"


# 黄金样本取自 2026-09-08 cross-year 真实运行答案（远期未开售，无价格可提取）
NO_DATA = (
    "2027年1月16日 上海→三亚 机票查询结果：\n"
    "**去哪儿网**：搜索后显示\"暂无符合条件的机票信息，请重新搜索\"。\n"
    "**原因分析**：国内航空公司通常只提前3-6个月开售机票，目前该日期的航班可能尚未开放售票，"
    "建议过一段时间再查询。"
)


class TestNoDataExemption:
    def test_exempt_when_allowed(self):
        # allow_no_price + 日期正确 + 明确未开售说明 → 豁免价格项
        v = judge_case(1, 16, NO_DATA, allow_no_price=True)
        assert v["passed"] is True
        assert v["no_data"] is True
        assert "price_present" not in v["fail_reasons"]

    def test_still_fails_when_disabled(self):
        # 默认（不豁免）：同样答案必须挂——防止豁免逻辑意外泄漏到普通用例
        v = judge_case(1, 16, NO_DATA)
        assert v["passed"] is False
        assert "price_present" in v["fail_reasons"]

    def test_exempt_requires_date_match(self):
        # 日期不匹配时不能借未开售豁免放行（方向钉子：防过松）
        v = judge_case(2, 1, NO_DATA, allow_no_price=True)
        assert v["passed"] is False
        assert "date_correct" in v["fail_reasons"]
