"""
同程机票表单配方回归测试（不依赖 LLM，纯 DOM 操作）

2026-12-16 去哪儿网页版下线机票搜索后，机票查询改走同程。本文件是它配方的**站点漂移探针**：
同程改版时，不花 LLM token 就能第一时间发现"配方失效了"，而不是等 E2E 跑不通再回头 dump DOM。

断言六件事（全部是 2026-12-16 探针实测过的真信号）：
1. 入口：首页"机票"入口按页面文字即可点中（agent 给的描述不必等于元素文字）
2. 出发城市（热门城市）：输入框按字段标签定位，在城市面板第一页点选后回读值等于目标城市
3. 到达城市（非热门城市）：同程面板第一页只有 12 个热门城市，杭州要切到拼音分页 FGHJ 才看得见
   （2026-12-16 评测 near-week 用例在这里失败：通用配方点到了页面底部的同名链接）
4. 出发日期：日历 DOM 直选，回读出带年份的完整日期
5. 搜索：点击后跳转到结果页，URL 带上 date / from / to 三个参数
6. 结果摘要：搜索的返回里直接带目标日期的最低价和航班列表

直接运行：python test_ly_form.py   （会真实打开浏览器并向同程查询一次，不消耗 LLM token）
"""

import asyncio
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

from app.logger import logger
from app.tool.browser_use_tool import BrowserUseTool

HOME = "https://www.ly.com"


def check(label: str, ok: bool, detail: str) -> bool:
    logger.info(f"{'✓' if ok else '✗'} [{label}] {detail[:200]}")
    return ok


async def main():
    tool = BrowserUseTool()
    failures = 0
    try:
        target = datetime.now() + timedelta(days=4)
        iso = target.strftime("%Y-%m-%d")
        label = f"{target.month}月{target.day}日"

        await tool.execute(action="go_to_url", url=HOME)
        context = await tool._ensure_browser_initialized()
        page = await context.get_current_page()
        await page.wait_for_load_state()

        # 用例 1：入口点击——描述是说明性文字，页面上并没有同名元素
        entry = await tool._click(context, '顶部导航栏中写着"机票"文字的图标链接')
        if not check(
            "入口",
            "flights/home" in (entry.output or ""),
            entry.output or entry.error or "",
        ):
            failures += 1

        # 用例 2、3：城市（表单里预填的是别的城市，两个都要重新选；每个框只选一次——
        # 同一页面同一描述连续 3 次会被工具的防死循环闸拒绝）
        dep = await tool.execute(action="type", element_description="出发城市", text="北京")
        if not check(
            "出发城市", "✓" in dep.output and "'北京'" in dep.output, dep.output or ""
        ):
            failures += 1
        arr = await tool.execute(action="type", element_description="到达城市", text="杭州")
        if not check(
            "到达城市·非热门",
            "✓" in arr.output and "'杭州'" in arr.output,
            arr.output or "",
        ):
            failures += 1

        # 用例 3：日期（回读值必须带年份，且就是目标日期）
        date = await tool.execute(action="click", element_description=label)
        if not check(
            "出发日期", iso in (date.output or ""), date.output or date.error or ""
        ):
            failures += 1

        # 用例 4、5：搜索 → 结果页 URL 与结果摘要
        search = await tool.execute(action="click", element_description="搜索按钮")
        out = search.output or ""
        query = parse_qs(urlparse(page.url).query)
        url_ok = (
            "flights/itinerary/" in page.url
            and query.get("date") == [iso]
            and query.get("from") == ["北京"]
            and query.get("to") == ["杭州"]
        )
        if not check("搜索跳转", url_ok, f"URL: {page.url[:120]}"):
            failures += 1
        if not check("结果摘要", "最低价 ¥" in out and "趟可选航班" in out, out):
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
