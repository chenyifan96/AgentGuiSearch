"""起飞前检查：探测 qunar 是否对本机放行（返回价格数据）。

用法：
    python eval/preflight_qunar.py            # 退出码 0=放行 2=空结果/被拦 1=异常

被 qunar 风控的典型表现是对有效日期返回"暂无符合条件的机票信息"（实测 2026-09-10：
昨天还正常出价，当天整时段空结果）。A/B 等批量测试前先跑本脚本，避免烧几小时废数据。
探测用与 agent 相同的完整结果页 URL（today+5，北京→杭州），headed 模式贴近真实指纹。
"""

import asyncio
import sys
from datetime import date, timedelta
from urllib.parse import quote

from playwright.async_api import async_playwright


async def main() -> int:
    target = date.today() + timedelta(days=5)
    url = (
        "https://flight.qunar.com/site/oneway/list.htm"
        f"?searchDepartureAirport={quote('北京')}&searchArrivalAirport={quote('杭州')}"
        f"&searchDepartureTime={target.isoformat()}&searchArrivalTime={target.isoformat()}"
        "&nextNDays=0&startSearch=true&fromCode=BJS&toCode=HGH"
        "&from=flight_dom_search&lowestPrice=null"
    )
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            page = await browser.new_page()
            await page.goto(url, wait_until="domcontentloaded")
            await asyncio.sleep(10)
            text = await page.evaluate("() => document.body.innerText.slice(0, 3000)")
            await browser.close()
    except Exception as e:
        print(f"[preflight] 异常: {e}")
        return 1

    if "暂无符合" in text:
        print(f"[preflight] qunar 返回空结果（目标 {target}）——本机疑似被风控，现在不适合跑批量测试")
        return 2
    if "¥" in text:
        print(f"[preflight] ✓ qunar 正常出价（目标 {target}），可以开始测试")
        return 0
    print("[preflight] 页面无价格也无空结果标记（可能加载慢），建议人工确认后再测")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
