"""
日历 DOM 直选回归测试（不依赖 LLM，纯 DOM 操作）

验证 _select_date_from_calendar 三段式：定位日期输入框 → 打开/翻页日历 → 点目标格+回读。
1. 纯函数回归：_extract_target_date 各种写法
2. 当月/下月目标日（20 日）：直选后回读应为目标月日
3. 跨两月目标日（15 日）：验证面板翻页逻辑

直接运行：python test_date_dom.py
"""

import asyncio
import re
from datetime import datetime

from app.logger import logger
from app.tool.browser_use_tool import BrowserUseTool


def _md(val):
    """从回读值解析 (月, 日)，解析失败返回 None。"""
    m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", val or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def test_extract_target_date(tool):
    """_extract_target_date 纯函数回归（无需浏览器）。"""
    cases = {
        "9月20日": (9, 20),
        "2026-09-20": (9, 20),
        "2026/9/20": (9, 20),
        "20号": (None, 20),
        "20": (None, 20),
        "日历中9月份的20号日期": (None, 20),
        "出发日期输入框": None,
        "价格日历右侧的翻页箭头按钮": None,
    }
    for desc, want in cases.items():
        got = tool._extract_target_date(desc)
        assert got == want, f"_extract_target_date({desc!r}) = {got}，期望 {want}"
    logger.info("✓ _extract_target_date 纯函数回归全部通过")


async def test_dom_select(tool, page, t_month, t_day, label):
    """单次 DOM 直选用例，返回是否成功。"""
    val = await tool._select_date_from_calendar(page, t_month, t_day)
    got = _md(val) if val else None
    ok = got == (t_month, t_day)
    logger.info(f"{'✓' if ok else '✗'} [{label}] 目标 {t_month}月{t_day}日 → 回读 '{val}'")
    return ok


async def main():
    tool = BrowserUseTool()
    failures = 0
    try:
        test_extract_target_date(tool)

        logger.info("打开去哪儿机票搜索页...")
        await tool.execute(action="go_to_url", url="https://flight.qunar.com")
        context = await tool._ensure_browser_initialized()
        page = await context.get_current_page()
        await page.wait_for_load_state()
        await asyncio.sleep(2)

        now = datetime.now()
        # 用例1：20 日。当月 20 日已过则用下月（顺带覆盖"翻一页"场景）
        m1, y1 = now.month, now.year
        if now.day >= 20:
            m1 = now.month % 12 + 1
            if m1 == 1:
                y1 += 1
        # 用例2：+2 个月的 15 日（必翻页，覆盖跨月/跨年逻辑）
        m2 = (now.month - 1 + 2) % 12 + 1
        y2 = now.year if m2 > now.month else now.year + 1

        if not await test_dom_select(tool, page, m1, 20, f"近月 {y1}-{m1:02d}-20"):
            failures += 1
        if not await test_dom_select(tool, page, m2, 15, f"跨月 {y2}-{m2:02d}-15"):
            failures += 1

    except Exception as e:
        logger.error(f"测试异常: {e}")
        failures += 1
    finally:
        await tool.cleanup()

    if failures:
        logger.error(f"❌ {failures} 个用例失败")
        raise SystemExit(1)
    logger.info("✅ 全部用例通过")


if __name__ == "__main__":
    asyncio.run(main())
