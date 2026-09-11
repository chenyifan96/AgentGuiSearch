"""
12306 表单配方回归测试（不依赖 LLM，纯 DOM 操作）

2026-09-11 探针实测出的配方固化在这里，用途是**站点漂移探针**：12306 改版时
不花 LLM token 就能第一时间发现"配方失效了"，而不是等到 E2E 跑不通再回头 dump DOM。

断言四件事（全部是探针实测过的真信号）：
1. 出发地城市：`_select_12306_station` 返回城市名，且**隐藏电码非空**（BJP）
2. 到达地城市：同上（SHH）——这一步专门覆盖"两个输入框共用一个候选列表，
   第二个框不重绑就选不中"这个坑
3. 出发日期：`_select_date_12306` 命中日期快选条，`#date_range li.sel` 对得上
4. 查询：点查询后 URL 不变（12306 是原地 AJAX），但 `#queryLeftTable` 出现数据行

直接运行：python test_12306_form.py
"""

import asyncio
from datetime import datetime, timedelta

from app.logger import logger
from app.tool.browser_use_tool import BrowserUseTool

URL = "https://kyfw.12306.cn/otn/leftTicket/init"


async def test_station(tool, page, is_destination: bool, city: str, label: str) -> bool:
    """城市选择用例：以隐藏电码非空为成功信号（文本框对了但电码空 = 没真选中）。"""
    val = await tool._select_12306_station(page, is_destination, city)
    text_val, code = await tool._read_12306_station(page, is_destination)
    ok = val == city and bool(code)
    logger.info(
        f"{'✓' if ok else '✗'} [{label}] 目标 '{city}' → 返回 '{val}'"
        f"，回读 文本框='{text_val}' 电码='{code}'"
    )
    return ok


async def main():
    tool = BrowserUseTool()
    failures = 0
    try:
        logger.info("打开 12306 余票查询页（无需登录）...")
        await tool.execute(action="go_to_url", url=URL)
        context = await tool._ensure_browser_initialized()
        page = await context.get_current_page()
        await page.wait_for_load_state()
        await asyncio.sleep(3)

        assert tool._is_12306(page), f"落地页不是 12306：{page.url}"
        logger.info("✓ 已落在 12306 查询表单页")

        # 用例 1/2：出发地 北京 → 到达地 上海。
        # 顺序固定（先出发后到达）：第二个框正是"候选列表不重绑就选不中"的场景。
        if not await test_station(tool, page, False, "北京", "出发地"):
            failures += 1
        if not await test_station(tool, page, True, "上海", "到达地"):
            failures += 1

        # 用例 3：日期快选条（覆盖约 15 天窗口，取 +5 天避开跨月边界）
        target = datetime.now() + timedelta(days=5)
        want = f"{target.month:02d}-{target.day:02d}"
        got = await tool._select_date_12306(page, target.month, target.day)
        sel = await tool._read_12306_selected_date(page)
        # 返回值必须是**补全年份的完整日期**（与任务卡同口径），否则闸会把选对的日期
        # 报成"选错了"——目标只差 5 天，其日历年份就是 target.year，可独立断言。
        ok = got == f"{target.year:04d}-{want}" and sel == want
        logger.info(
            f"{'✓' if ok else '✗'} [出发日期] 目标 {target.year:04d}-{want} → "
            f"返回 '{got}'，li.sel='{sel}'"
        )
        if not ok:
            failures += 1

        # 用例 4：查询是原地 AJAX——URL 不变但结果表出现数据行
        url_before = page.url
        clicked = await tool._click_submit_button(page)
        rows = await tool._wait_12306_results(page, timeout=25) if clicked else 0
        url_after = page.url
        ok = bool(clicked) and rows > 0
        logger.info(
            f"{'✓' if ok else '✗'} [查询] 按钮='{clicked}'，车次行={rows}"
            f"，URL 是否变化={url_after != url_before}（不变是正常的）"
        )
        if not ok:
            failures += 1

        # 用例 5：结果摘要必须自带车次、时刻、席别表头
        # （extract_content 会把整页按 2000 字符截断丢掉表格，所以结果得由工具直接给）
        digest = await tool._read_12306_results_digest(page) if rows else ""
        import re as _re

        ok = bool(_re.search(r"\d+\.\s*\S+\s+\S+", digest)) and bool(
            _re.search(r"\d{2}:\d{2}", digest)
        )
        logger.info(
            f"{'✓' if ok else '✗'} [结果摘要] {len(digest)} 字符，含车次行与时刻；"
            f"首行示例: {digest.splitlines()[2][:90] if len(digest.splitlines()) > 2 else digest[:90]!r}"
        )
        if not ok:
            failures += 1

    except Exception as e:
        logger.error(f"测试异常: {e}")
        failures += 1
    finally:
        await tool.cleanup()

    if failures:
        logger.error(f"❌ {failures} 个用例失败（站点可能已改版，或触发了限流，先重跑一次确认）")
        raise SystemExit(1)
    logger.info("✅ 全部用例通过")


if __name__ == "__main__":
    asyncio.run(main())
