"""评测判分模块（纯函数，无 app 依赖，可独立单测）。

判分标准与项目验证基线一致（步数 ≤12、token <10 万、第一行直接给目标日期价格）：

核心三项决定用例是否通过：
1. has_answer      terminate 给出了实质答案（非兜底文案/步数拼接）
2. date_correct    目标日期出现在答案中
3. price_present   答案中含具体价格（allow_no_price 用例：日期正确且明确
                   说明未开售/暂无时可豁免；allow_availability 用例（火车票）：
                   日期正确且含车次+余票状态时可豁免，见 judge_case）

质量三项用于分层（不影响通过与否）：
4. first_line_direct   第一行直接给出"目标日期 + 价格"（或火车票的日期+余票）
5. steps_ok            步数 ≤ max_steps（默认 12）
6. tokens_ok           token ≤ max_tokens（默认 10 万）

status 分层：full（六项全过）> pass（核心三项过）> fail
"""

import re
from typing import List, Optional, Tuple

# 已知兜底文案：agent 未拿到实质结果时 run() 的输出
_FALLBACK_MARKERS = (
    "任务已结束，但未收集到有效数据",
    "No steps executed",
)

# 未开售/无数据说明标记：allow_no_price 用例豁免价格项的依据
# （远期日期航司未开售，价格客观不存在；样本取自 2026-09-08 cross-year 真实运行答案）
_NO_DATA_MARKERS = ("暂无符合", "未开售", "尚未开售", "尚未开放售票", "尚未放出", "未放出")

# 火车票余票标记：allow_availability 用例豁免价格项的依据
# （12306 官方列表只显示余票状态不显示票价；样本取自 2026-09-11 12306 真实结果页：
#   "二等座：有"、"商务座：候补"、G547/G1 等车次号）
_TRAIN_NO_RE = re.compile(r"[GDCKTZ]\d{1,4}")
_AVAILABILITY_MARKERS = ("有票", "余票", "充足", "候补", "无票")


def extract_dates(text: str) -> List[Tuple[int, int]]:
    """提取文本中所有日期提及，返回去重后的 [(月, 日), ...]。

    支持写法：2026-09-20 / 2026年9月20日 / 9月20日 / 09-20。
    裸 MM-DD 用负向断言避免吃掉完整日期的后半段和数字区间片段。
    """
    if not text:
        return []
    dates: List[Tuple[int, int]] = []
    # 含年份：2026-09-20 / 2026年9月20日 / 2026/9/20
    for _y, m, d in re.findall(
        r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})", text
    ):
        dates.append((int(m), int(d)))
    # 中文月日：9月20日 / 9月20
    for m, d in re.findall(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", text):
        dates.append((int(m), int(d)))
    # 裸 MM-DD：09-20 / 9/20（前不接数字或连字符，后不接数字）
    for m, d in re.findall(r"(?<![\d-])(\d{1,2})[-/](\d{1,2})(?!\d)", text):
        dates.append((int(m), int(d)))
    seen = set()
    out = []
    for d in dates:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def extract_prices(text: str) -> List[int]:
    """提取价格（单位元）：¥350 / ￥1,077 / 350元。"""
    if not text:
        return []
    prices = []
    for v in re.findall(r"[¥￥]\s*([\d,]+(?:\.\d+)?)", text):
        prices.append(int(float(v.replace(",", ""))))
    for v in re.findall(r"([\d,]+(?:\.\d+)?)\s*元", text):
        prices.append(int(float(v.replace(",", ""))))
    return prices


def has_availability(text: str) -> bool:
    """判断答案是否含火车票余票信息（车次号 + 余票状态词同时出现）。

    车次号（G/D/C/K/T/Z+数字）排除"只写了句有票"的空泛回答；
    余票状态词含"无票"——全部无票同样是完整、诚实的查询结果。
    """
    if not text:
        return False
    return bool(_TRAIN_NO_RE.search(text)) and any(
        m in text for m in _AVAILABILITY_MARKERS
    )


def get_first_line(answer: str) -> str:
    """取第一个非空行（判"第一行直答"用）。"""
    if not answer:
        return ""
    lines = [ln.strip() for ln in answer.strip().splitlines() if ln.strip()]
    return lines[0] if lines else ""


def has_real_answer(answer: str) -> bool:
    """判断答案是否为实质性内容（排除空答案、兜底文案、步数拼接输出）。"""
    if not answer or not answer.strip():
        return False
    a = answer.strip()
    if any(marker in a for marker in _FALLBACK_MARKERS):
        return False
    if a.startswith("Step 1:"):  # 未正常 terminate，run() 返回了步数拼接
        return False
    return len(a) >= 15


def judge_case(
    target_month: int,
    target_day: int,
    answer: str,
    steps: Optional[int] = None,
    tokens: Optional[int] = None,
    max_steps: int = 12,
    max_tokens: int = 100000,
    allow_no_price: bool = False,
    allow_availability: bool = False,
) -> dict:
    """对单个用例判分。返回 {status, passed, checks, fail_reasons, no_data, avail}。

    steps/tokens 传 None 表示该项未采集（判分跳过，不影响 status）。
    allow_no_price=True：答案含正确目标日期且明确说明未开售/暂无
    （_NO_DATA_MARKERS）时豁免 price_present——用于远期未开售用例。
    allow_availability=True：火车票用例——12306 官方列表只显示余票不显示票价，
    答案含正确目标日期且含车次+余票状态（has_availability）时豁免 price_present
    （first_line_direct 同口径豁免）。
    """
    target = (target_month, target_day)
    first = get_first_line(answer)
    # 未开售豁免：必须日期匹配 + 明确说明，二者缺一不可
    no_data = allow_no_price and target in extract_dates(answer) and any(
        m in answer for m in _NO_DATA_MARKERS
    )
    # 余票豁免（火车票）：必须日期匹配 + 车次号 + 余票状态词
    avail = allow_availability and target in extract_dates(answer) and has_availability(
        answer
    )
    checks = {
        "has_answer": has_real_answer(answer),
        "date_correct": target in extract_dates(answer),
        "price_present": len(extract_prices(answer)) > 0 or avail,
        "first_line_direct": target in extract_dates(first)
        and (
            len(extract_prices(first)) > 0
            or (allow_availability and has_availability(first))
        ),
        "steps_ok": None if steps is None else steps <= max_steps,
        "tokens_ok": None if tokens is None else tokens <= max_tokens,
    }
    core = checks["has_answer"] and checks["date_correct"] and (
        checks["price_present"] or no_data
    )
    # 质量项里 None（未采集）不拖累 full 判定，只有明确 False 才算未达标
    quality_ok = all(v is not False for v in checks.values())

    if core and quality_ok:
        status = "full"
    elif core:
        status = "pass"
    else:
        status = "fail"

    fail_reasons = [
        k
        for k in ("has_answer", "date_correct", "price_present")
        if not checks[k] and not (k == "price_present" and no_data)
    ]
    return {
        "status": status,
        "passed": core,
        "checks": checks,
        "fail_reasons": fail_reasons,
        "no_data": no_data,
        "avail": avail,
    }
