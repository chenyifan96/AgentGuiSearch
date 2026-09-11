"""通用表单日期原语（站点无关）。

`_click` / `_type` 的日期分支落在这一组原语上：定位日历面板、按月翻页、
按 onclick 内嵌日期直点格子（不受溢出裁剪影响）、坐标点击兜底，并一律以
"回读输入框值 → 解析出(月,日)"为成功判据（工具自述不算数）。

不含任何站点专属判断：12306 没有日历弹层，由调用方 `_click`/`_type`
分流到其专属日期快选条（`_select_date_12306`，阶段 3 搬入
sites/kyfw12306.py，当前仍在内核——mixin 经 MRO 解析，无需关心位置）。

以 DateMixin 形式注入 BrowserUseTool：**本模块只提供方法，不声明任何
pydantic 字段或私有属性，类体内除 def 外不得有赋值或注解**——原因与
实测证据见 app/tool/browser/vision.py 文件头。
"""

import asyncio
import re
from typing import Optional

from app.logger import logger


class DateMixin:
    def _extract_target_date(self, description: str) -> Optional[tuple]:
        """从元素描述中提取目标日期 (月, 日)。支持"9月20日"、"2026-09-20"、"20号"（仅日，月为 None）等写法。"""
        if not description:
            return None
        m = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", description)
        if m:
            return (int(m.group(1)), int(m.group(2)))
        m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", description)
        if m:
            return (int(m.group(1)), int(m.group(2)))
        m = re.search(r"(\d{1,2})[日号]", description) or re.fullmatch(
            r"(\d{1,2})", description.strip()
        )
        if m:
            return (None, int(m.group(1)))  # 只有"日"没有月份
        return None

    async def _verify_date_selected(self, page, element_description: str) -> tuple:
        """日期点击后回读验证：读取页面真实日期值，与描述中的目标日期比对。

        与城市选择器的 _verify_city_value 对齐——GUI-Plus 报告"点击成功"不代表
        日期真的被选中，必须回读页面真实状态（实测踩坑：视觉点击自称点中"9月20日"，
        搜索却带着默认日期出去）。

        读取来源：1) URL 中的日期参数（结果页 searchDepartureTime 等，优先出发日期）；
        2) 可见输入框中形如日期的值（搜索表单页）。
        返回 (是否匹配, 说明文本)。描述中无具体日期时返回 (True, "") 表示无法验证。
        """
        from urllib.parse import parse_qs, urlparse

        target = self._extract_target_date(element_description)
        if not target:
            return (True, "")
        t_month, t_day = target

        await asyncio.sleep(1.0)  # 等待日历组件把选中值写回输入框

        candidates = []
        # 1) URL 中的日期参数（结果页），优先出发日期相关参数，避免被返程日期干扰
        try:
            dep_vals, other_vals = [], []
            for key, values in parse_qs(urlparse(page.url).query).items():
                kl = key.lower()
                if "date" not in kl and "time" not in kl:
                    continue
                if not re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", values[0] or ""):
                    continue
                if "depart" in kl or "from" in kl:
                    dep_vals.extend(values)
                else:
                    other_vals.extend(values)
            candidates.extend(dep_vals or other_vals)
        except Exception:
            pass

        # 2) 可见输入框中形如日期的值（搜索表单页）
        try:
            vals = await page.evaluate(
                """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('input')) {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0) continue;
                        const v = (el.value || '').trim();
                        if (v && /\\d{4}-\\d{1,2}-\\d{1,2}|\\d{1,2}月\\d{1,2}日/.test(v)) out.push(v);
                    }
                    return out;
                }"""
            )
            candidates.extend(vals or [])
        except Exception:
            pass

        def _parse(val) -> Optional[tuple]:
            m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", str(val))
            if m:
                return (int(m.group(1)), int(m.group(2)))
            m = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", str(val))
            if m:
                return (int(m.group(1)), int(m.group(2)))
            return None

        for val in candidates:
            got = _parse(val)
            if not got:
                continue
            g_month, g_day = got
            if (g_month, g_day) == (t_month, t_day):
                return (True, str(val))
            if t_month is None and g_day == t_day:  # 描述只有"20号"，比对日即可
                return (True, str(val))
        if candidates:
            shown = ", ".join(str(c) for c in candidates[:3])
            return (False, f"页面当前日期为 {shown}，与目标不符")
        # 读不到任何日期值（如非标准 input 组件）→ 软跳过，避免误报"未选中"
        return (True, "未读到日期值，无法验证（跳过）")

    async def _operate_date_input(self, page, do_click: bool) -> Optional[str]:
        """定位日期输入框；do_click=True 时真实鼠标点击其中心打开日历（qunar 日历
        组件只认真实鼠标事件，DOM el.click() 打不开，实测踩坑）。返回输入框当前值，
        找不到返回 None。"""
        try:
            target = await page.evaluate(
                """() => {
                    const inputs = document.querySelectorAll('input');
                    let best = null;
                    for (const el of inputs) {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        const id = (el.id || '').toLowerCase();
                        const name = (el.name || '').toLowerCase();
                        const ph = el.placeholder || '';
                        if (id.includes('fromdate') || id.includes('from_date') || name.includes('fromdate')
                            || name.includes('from_date') || id.includes('departuredate')
                            || name.includes('departuredate') || id.includes('departdate')
                            || ph.includes('出发日期')) { best = el; break; }
                    }
                    if (!best) {
                        // 兜底：第一个值为日期格式的可见输入框
                        for (const el of inputs) {
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) continue;
                            if (/^\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}$/.test((el.value || '').trim())) {
                                best = el; break;
                            }
                        }
                    }
                    if (!best) return null;
                    best.scrollIntoView({ block: 'center' });
                    const r = best.getBoundingClientRect();
                    return { value: best.value || '', x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
                }"""
            )
            if not target:
                return None
            if do_click:
                await page.mouse.click(target["x"], target["y"])
            return target["value"]
        except Exception as e:
            logger.debug(f"[date-dom] 定位日期输入框失败: {e}")
            return None

    async def _read_date_input_value(self, page) -> str:
        """回读日期输入框当前值（不点击）。"""
        val = await self._operate_date_input(page, do_click=False)
        return val or ""

    async def _find_calendar_panel(self, page) -> Optional[dict]:
        """找到可见的日历大面板（含 ≥28 个日期格），返回 {months: [[年,月]...], text}，无则 None。"""
        try:
            return await page.evaluate(
                """() => {
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 200 || r.height < 150) continue;  // 只认大面板
                        if (r.y + r.height < 0 || r.y > window.innerHeight) continue;
                        const cells = el.querySelectorAll('td, [class*="day"]');
                        if (cells.length < 28) continue;
                        const text = el.innerText || '';
                        const months = [];
                        const re = /(\\d{4})\\s*年\\s*(\\d{1,2})\\s*月/g;
                        let m;
                        while ((m = re.exec(text)) !== null) months.push([parseInt(m[1]), parseInt(m[2])]);
                        return { months: months, text: text.slice(0, 150) };
                    }
                    return null;
                }"""
            )
        except Exception:
            return None

    async def _click_calendar_next(self, page) -> bool:
        """点击日历面板的"下月"箭头。返回是否点到。

        选择器按可靠性排序：qunar 的 onclick 内嵌 '+1M' > chevron-right 图标 >
        通用 class 含 next 的小元素。（实测 qunar 箭头是 span.chevron-right，
        class 不含 next，通用选择器找不到）
        """
        try:
            return await page.evaluate(
                """() => {
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 200 || r.height < 150) continue;
                        if (el.querySelectorAll('td, [class*="day"]').length < 28) continue;
                        const arrows = el.querySelectorAll(
                            "[onclick*='+1M'], [class*='chevron-right'], [class*='next']"
                        );
                        for (const a of arrows) {
                            const ar = a.getBoundingClientRect();
                            if (ar.width > 0 && ar.width < 80 && ar.height > 0 && ar.height < 80) {
                                a.click(); return true;
                            }
                        }
                        return false;
                    }
                    return false;
                }"""
            )
        except Exception:
            return False

    async def _find_day_cells(self, page, t_month: Optional[int], day: int) -> list:
        """在第一个可见日历面板中找目标日的格子坐标（按优先级排序）。

        精确路径（qunar 实测）：td 的 onclick 内嵌 new Date(y, m0, d)（月 0 起始），
        直接按月日精确匹配，天然排除补位格与禁用格；
        兜底：排除禁用格（data-info/class 含 disable）后按 innerText 精确匹配。
        注意：qunar 面板追加月份列后横向溢出会被裁剪，被裁剪的格子有 rect 但
        鼠标坐标点不到 → 坐标命中后必须回读验证，失败换 _click_day_cell_by_onclick。
        """
        try:
            return await page.evaluate(
                """(args) => {
                    const { month, day } = args;
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 200 || r.height < 150) continue;
                        if (el.querySelectorAll('td, [class*="day"]').length < 28) continue;
                        const exact = [], textual = [];
                        for (const c of el.querySelectorAll('td, [class*="day"]')) {
                            const cr = c.getBoundingClientRect();
                            if (!(cr.width > 0 && cr.height > 0)) continue;
                            const pos = { x: Math.round(cr.x + cr.width / 2), y: Math.round(cr.y + cr.height / 2) };
                            // 精确路径：onclick 内嵌完整日期
                            const oc = c.getAttribute('onclick') || '';
                            const m = oc.match(/new\\s+Date\\(\\s*(\\d{4})\\s*,\\s*(\\d{1,2})\\s*,\\s*(\\d{1,2})/);
                            if (m) {
                                const mo = parseInt(m[2]) + 1, d = parseInt(m[3]);
                                if (d === day && (month === null || mo === month)) exact.push(pos);
                                continue;
                            }
                            // 兜底：非禁用格且文本精确等于日期数字
                            const disabled = /disable/i.test(c.getAttribute('data-info') || '') ||
                                             /disable/i.test(c.className || '');
                            if (disabled) continue;
                            if ((c.innerText || '').trim() === String(day)) textual.push(pos);
                        }
                        return exact.length ? exact : textual;
                    }
                    return [];
                }""",
                {"month": t_month, "day": day},
            )
        except Exception:
            return []

    async def _click_day_cell_by_onclick(self, page, t_month: Optional[int], t_day: int) -> bool:
        """DOM 直点路径（qunar 实测）：td 的 onclick 内嵌 new Date(y, m0, d)，
        找到命中目标月日的格子直接 el.click() 触发内联处理器。

        面板追加月份列后横向溢出被裁剪，被裁格子鼠标坐标点不到但 DOM click
        照常触发（内联 onclick 同步执行），比坐标点击可靠。
        """
        try:
            return await page.evaluate(
                """(args) => {
                    const { month, day } = args;
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        if (el.querySelectorAll('td, [class*="day"]').length < 28) continue;
                        for (const c of el.querySelectorAll('td, [class*="day"]')) {
                            const oc = c.getAttribute('onclick') || '';
                            const m = oc.match(/new\\s+Date\\(\\s*(\\d{4})\\s*,\\s*(\\d{1,2})\\s*,\\s*(\\d{1,2})/);
                            if (!m) continue;
                            const mo = parseInt(m[2]) + 1, d = parseInt(m[3]);
                            if (d === day && (month === null || mo === month)) { c.click(); return true; }
                        }
                    }
                    return false;
                }""",
                {"month": t_month, "day": t_day},
            )
        except Exception:
            return False

    @staticmethod
    def _parse_month_day(val: Optional[str]) -> Optional[tuple]:
        """从回读值解析 (月, 日)，支持 '2026-09-20' 与 '9月20日' 两种格式。"""
        m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", val or "")
        if m:
            return (int(m.group(1)), int(m.group(2)))
        m = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", val or "")
        if m:
            return (int(m.group(1)), int(m.group(2)))
        return None

    async def _select_date_from_calendar(
        self, page, t_month: Optional[int], t_day: int
    ) -> Optional[str]:
        """【DOM 直选日期】点开日期输入框的日历，直接点目标日的格子，回读输入框验证。

        结构对齐 _select_city_from_dropdown：定位输入框 → 操作日历面板（面板包含目标月）
        → 点目标格子 + 回读自愈。返回回读到的日期值（如 '2026-09-20'），失败返回 None
        （调用方回退视觉路径）。

        实测要点（qunar）：
        - 日历只认真实鼠标事件，打开输入框必须 page.mouse.click；
        - "+1M"箭头不是翻页而是向面板**追加**月份列（月份头累积），所以停止条件是
          "面板月份列表包含目标月"而非"左面板==目标月"；
        - 追加列横向溢出会被裁剪，被裁格子鼠标坐标点不到 → 优先 DOM 直点
          （td onclick 内嵌精确日期，el.click() 触发内联处理器），坐标点击只做兜底。
        """
        # 1. 真实鼠标点击日期输入框打开日历（DOM click 打不开，实测踩坑）
        if await self._operate_date_input(page, do_click=True) is None:
            logger.info("[date-dom] 未定位到日期输入框")
            return None
        await asyncio.sleep(0.8)

        # 2. 等待日历面板出现
        panel = None
        for _ in range(6):
            panel = await self._find_calendar_panel(page)
            if panel:
                break
            await asyncio.sleep(0.5)
        if not panel:
            logger.info("[date-dom] 点击输入框后未出现日历面板（非标准日历组件）")
            return None

        # 3. 点"下月"箭头直到面板包含目标月（qunar 追加列/传统翻页器均适用；
        #    月份头解析不出或无月份目标时跳过，best effort）
        if t_month:
            for _ in range(13):
                months = [m for _, m in (panel.get("months") or [])]
                if not months or t_month in months:
                    break
                if not await self._click_calendar_next(page):
                    logger.info("[date-dom] 未找到日历翻页箭头")
                    break
                await asyncio.sleep(0.7)
                panel = await self._find_calendar_panel(page)
                if not panel:
                    logger.info("[date-dom] 翻页后面板消失")
                    return None

        # 4a. DOM 直点：onclick 内嵌目标日期的格子 el.click()（不受溢出裁剪影响）
        if await self._click_day_cell_by_onclick(page, t_month, t_day):
            await asyncio.sleep(0.9)  # 等日历把选中值写回输入框
            val = await self._read_date_input_value(page)
            got = self._parse_month_day(val)
            if got and got[0] == (t_month or got[0]) and got[1] == t_day:
                logger.info(f"[date-dom] ✓ 日历DOM直选成功（onclick直点），回读: {val}")
                return val
            logger.info(f"[date-dom] onclick直点后回读 '{val}' 与目标({t_month}月{t_day}日)不符")

        # 4b. 鼠标坐标兜底（通用站点）：逐候选点击 + 回读自愈（补位格会选中相邻月）
        tried = set()
        for _ in range(4):
            cands = await self._find_day_cells(page, t_month, t_day)
            cand = next((c for c in cands if (c["x"], c["y"]) not in tried), None)
            if not cand:
                break
            tried.add((cand["x"], cand["y"]))
            try:
                await page.mouse.click(cand["x"], cand["y"])
            except Exception as e:
                logger.debug(f"[date-dom] 点击日期格失败: {e}")
                continue
            await asyncio.sleep(0.9)
            val = await self._read_date_input_value(page)
            got = self._parse_month_day(val)
            if got:
                g_month, g_day = got
                if g_day == t_day and (t_month is None or g_month == t_month):
                    logger.info(f"[date-dom] ✓ 日历DOM直选成功，回读: {val}")
                    return val
                logger.info(
                    f"[date-dom] 点击后回读 '{val}' 与目标({t_month}月{t_day}日)不符，尝试下一候选"
                )
        logger.info("[date-dom] 候选日期格均未命中目标")
        return None

    def _date_recovery_advice(self, t_month: Optional[int], t_day: int) -> str:
        """日期选择彻底失败后的恢复路径建议（默认日期搜索→价格日历翻页→extract，实测有效）。"""
        label = f"{t_month}月{t_day}日" if t_month else f"{t_day}号"
        return (
            f"日期选择失败（已尝试日历DOM直选与视觉点击两种方式），不要再反复点日历。"
            f"恢复路径：1) 直接 click 搜索按钮，按当前默认日期搜索；"
            f"2) 进入结果页后找到横向'价格日历'，点击其右侧翻页箭头直到 {label} 可见；"
            f"3) extract_content 提取 {label} 的价格，然后 terminate。"
        )

