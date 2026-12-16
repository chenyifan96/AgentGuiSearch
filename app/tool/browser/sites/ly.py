"""同程机票（ly.com）站点配方：城市面板点选 + 结果页读取。

2026-12-16 探针实测：去哪儿 PC 网页版已没有机票搜索（flight.qunar.com 被重定向到品牌页，
旧结果页地址返回 404），机票查询改走同程。表单在 www.ly.com/flights/home，日期、
搜索按钮都能用通用原语完成（见 form_date.py / browser_use_tool.py），
需要站点专属处理的有两处：

1. **城市面板**：第一页只有 12 个热门城市，其余城市按拼音首字母分在 5 个分页里；在输入框里
   打字不会出现联想列表。通用配方只认"当前可见的候选"，选杭州、三亚这类非热门城市时会点到
   页面底部的同名链接而失效（2026-12-16 评测 near-week 用例因此失败）。见 _click_ly_panel_city。
2. **结果页**：extract_content 把整页转成文本后只截前 2000 字符交给 LLM，
   而同程结果页共 27000 多字符、前 2000 字符全是导航菜单，价格日历和航班列表都在后面。
   所以和 12306 一样，结果由工具直接从 DOM 读出来交给 agent。

以 LyMixin 形式注入 BrowserUseTool：**本模块只提供方法，不声明任何 pydantic 字段或私有属性**
——原因与实测证据见 app/tool/browser/vision.py 文件头。
"""

import asyncio
from datetime import date
from urllib.parse import parse_qs, urlparse

from app.logger import logger


# 城市面板的分页标签（热门 / ABCDE / FGHJ / KLMNP / QRST / WXYZ，按页面里的顺序），返回各自的中心坐标。
# 面板重新打开时停在上次看的分页，所以"热门"也要在列表里且排第一，热门城市才找得快。
_LY_PANEL_TABS_JS = r"""() => [...document.querySelectorAll('em')]
    .filter(e => /^(热门|[A-Z]{3,5})$/.test((e.textContent || '').trim()) && e.getBoundingClientRect().width > 0)
    .map(e => {
        const r = e.getBoundingClientRect();
        return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
    })"""

# 在面板当前显示的那一页里找城市，返回中心坐标；面板没打开或这一页没有该城市返回 None。
# 面板容器 = 从"热门"标签往上找、第一个文本里含"热门城市"（面板标题）的祖先——
# 页面底部还有一份同名的城市链接（.hot-city 里的 dd），不在面板容器里，点到它没有任何效果。
_LY_PANEL_CITY_JS = r"""(city) => {
    const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const hotTab = [...document.querySelectorAll('em')].find(
        el => (el.textContent || '').trim() === '热门' && visible(el));
    if (!hotTab) return null;
    let root = hotTab.parentElement;
    while (root && !(root.textContent || '').includes('热门城市')) root = root.parentElement;
    if (!root) return null;
    const hit = [...root.querySelectorAll('*')].find(
        el => el.children.length === 0 && (el.textContent || '').trim() === city);
    if (!hit) return null;
    hit.scrollIntoView({ block: 'center' });
    const r = hit.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
}"""


class LyMixin:
    @staticmethod
    def _is_ly(page) -> bool:
        """当前页面是否同程（ly.com）。"""
        try:
            return ".ly.com" in (page.url or "")
        except Exception:
            return False

    async def _click_ly_panel_city(self, page, city: str) -> bool:
        """在同程**已打开**的城市面板里点选目标城市，返回是否点到（是否生效由调用方回读验证）。

        先在当前这一页找（刚打开时是热门页）；找不到就按顺序逐个点分页再找（热门页排第一：面板
        重新打开时停在上次看的分页，热门城市得先切回热门页）。命中后把元素滚进
        可视区，用真实鼠标点。2026-12-16 探针：上海 / 昆明（热门）、杭州 / 海口（FGHJ）、
        三亚（QRST）、乌鲁木齐（WXYZ）都能选中，回读值等于目标城市。
        """
        try:
            pos = await page.evaluate(_LY_PANEL_CITY_JS, city)
            if pos is None:
                for tab in await page.evaluate(_LY_PANEL_TABS_JS):
                    await page.mouse.click(tab["x"], tab["y"])
                    await asyncio.sleep(0.5)
                    pos = await page.evaluate(_LY_PANEL_CITY_JS, city)
                    if pos is not None:
                        break
            if pos is None:
                return False
            await page.mouse.click(pos["x"], pos["y"])
            await asyncio.sleep(0.8)
            return True
        except Exception as e:
            logger.debug(f"[ly] 城市面板点选失败: {e}")
            return False

    async def _read_ly_results_digest(self, page) -> str:
        """同程机票结果页摘要：目标日期的最低价、前后几天参考价、价格最低的几趟航班。

        只在同程机票结果页（页面里有 .flight-item 或价格日历）返回内容，否则返回空串，
        调用方据此回退到常规输出。价格日历的每行形如"12-20 周日 ¥400"，没有年份，
        目标日期取自结果页 URL 的 date 参数，并用日历行里的星期区分同名的"月-日"
        （日历长达一年多，12-20 会出现两次）。
        """
        try:
            data = await page.evaluate(
                r"""() => {
                    const norm = s => (s || '').replace(/\s+/g, ' ').trim();
                    const toPrice = s => {
                        const m = (s || '').match(/[¥￥]\s*([\d,]+)/);
                        return m ? parseInt(m[1].replace(/,/g, '')) : null;
                    };
                    const calendar = [];
                    document.querySelectorAll('.calendarContainer li').forEach(li => {
                        const m = norm(li.innerText).match(/^(\d{2}-\d{2})(\s*周[一二三四五六日])?\s*[¥￥]\s*([\d,]+)/);
                        if (m) calendar.push({ date: m[1], label: m[1] + (m[2] || ''), price: parseInt(m[3].replace(/,/g, '')) });
                    });
                    const flights = [];
                    document.querySelectorAll('.flight-item').forEach(el => {
                        const priceBox = el.querySelector('.head-prices');
                        const price = priceBox ? toPrice(priceBox.innerText) : null;
                        if (price === null) return;
                        flights.push({ price: price, text: norm(el.innerText).replace(/\s*选择\s*$/, '') });
                    });
                    return { calendar: calendar, flights: flights };
                }"""
            )
        except Exception as e:
            logger.debug(f"[ly] 读取结果页失败: {e}")
            return ""
        calendar = (data or {}).get("calendar") or []
        flights = (data or {}).get("flights") or []
        if not calendar and not flights:
            return ""

        target_date = None
        try:
            raw = parse_qs(urlparse(page.url).query).get("date", [""])[0]
            target_date = date.fromisoformat(raw) if raw else None
        except ValueError:
            target_date = None
        target = target_date.strftime("%m-%d") if target_date else ""

        # 价格日历的日期不带年份，而日历长达一年多，同一个"月-日"会出现两次（2026-12-20 与
        # 2027-12-20）。日历每行带星期，用星期把它们区分开
        target_weekday = "周" + "一二三四五六日"[target_date.weekday()] if target_date else ""
        has_weekday = any("周" in c["label"] for c in calendar)

        def is_target(entry: dict) -> bool:
            if entry["date"] != target:
                return False
            return not (has_weekday and target_weekday) or entry["label"].endswith(
                target_weekday
            )

        lines = []
        nearby = []
        index = next((i for i, c in enumerate(calendar) if is_target(c)), None)
        if index is not None:
            hit = calendar[index]
            lines.append(f"目标日期 {hit['label']} 最低价 ¥{hit['price']}（来源：同程机票）")
            nearby = calendar[max(0, index - 3) : index + 4]
            lines.append(
                "价格日历（每天最低价）：" + "｜".join(f"{c['label']} ¥{c['price']}" for c in nearby)
            )
        elif calendar:
            nearby = calendar
            lines.append(
                f"价格日历里没有目标日期 {target} 的报价（可能尚未开售）；"
                f"有报价的日期到 {calendar[-1]['label']} 为止"
            )
        if nearby:
            # 进度便签记下"日期+价格"，最终答案的兜底提取靠这个格式
            self._maybe_record_prices(
                "\n".join(f"{c['label']} ¥{c['price']}" for c in nearby), page.url
            )
        if flights:
            ordered = sorted(flights, key=lambda f: f["price"])
            lines.append(f"共 {len(flights)} 趟可选航班，按价格从低到高的前 5 趟：")
            for i, flight in enumerate(ordered[:5], 1):
                lines.append(f"{i}. {flight['text']}")
        return "\n".join(lines)
