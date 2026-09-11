"""比较策略：意图卡断言用的封闭小集合，全部纯函数（可离线单测）。

四策略：
- eq        字符串相等
- contains  期望值包含于实际值（URL 城市参数常带机场码后缀）
- city      双向包含（"北京" vs "北京(BJS)"）
- date      两侧归一化后比日期部分相等（容忍 2027-1-16 / 2027年1月16日 / 2027/1.16）

未知策略保守按 eq 处理。刻意不用 LLM 做比较——校验层的价值在于确定性。
"""

import re
from datetime import date as _date
from typing import Any, Optional

# 任意分隔符的完整日期（年 月/日、-、/、. 均可，月日不补零），从字符串中提取
_DATE_RE = re.compile(r"(\d{4})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})")


def normalize_date(value: Any) -> Optional[str]:
    """容忍多种写法，归一化为 YYYY-MM-DD；无法解析或日历上不存在返回 None。"""
    if not value or not isinstance(value, str):
        return None
    m = _DATE_RE.search(value)
    if not m:
        return None
    try:
        return _date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:  # 如 2027-13-40
        return None


def apply_match(match: str, expected: str, actual: str) -> bool:
    """按策略比较期望值（任务卡）与实际值（页面回读/URL 参数），返回是否一致。"""
    expected = expected or ""
    actual = actual or ""
    if match == "contains":
        return expected in actual
    if match == "city":
        return expected in actual or actual in expected
    if match == "date":
        norm_expected = normalize_date(expected)
        norm_actual = normalize_date(actual)
        return norm_expected is not None and norm_expected == norm_actual
    return expected == actual  # eq 及未知策略：保守按相等
