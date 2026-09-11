"""12306（kyfw.12306.cn）站点配方。

唯一拥有整组前缀方法 + 清晰边界判据（`_is_12306`）的站点，故 sites/
目录由它开局。核心知识均来自 headed 浏览器实测：
- 车站候选必须真实鼠标点击——JS el.click() 提交的是列表"高亮项"而非
  被点项；成功判据是隐藏电码字段非空（如 BJP/SHH），不是文本框显示值
- 日期走快选条而非日历弹层（12306 没有日历组件），选中态在 li.sel
- 查询是原地 AJAX（URL 永不变化），以结果表 #queryLeftTable 行数为
  判据轮询，不能沿用"URL 跳转即成功"的通用判据

qunar/同程等站点的逻辑是内联在通用方法里的分支，抽出需改成策略接口
（= 改行为），明确不在本轮搬移范围；sites/ 目录为它们预留位置。

以 Kyfw12306Mixin 形式注入 BrowserUseTool：**本模块只提供方法，不声明
任何 pydantic 字段或私有属性，类体内除 def 外不得有赋值或注解**——
原因与实测证据见 app/tool/browser/vision.py 文件头。
"""

import asyncio
import re
from datetime import datetime
from typing import Optional

from app.logger import logger


class Kyfw12306Mixin:
    async def _wait_12306_results(self, page, timeout: float = 20.0) -> int:
        """等待 12306 查询结果，返回数据行数（0 表示没查到）。

        12306 的查询是**原地 AJAX**：URL 从头到尾都是 /otn/leftTicket/init 不变，
        结果直接加载进 `#queryLeftTable`。所以上层"URL 变了才算成功"的判据在这里
        永远不成立，必须换判据——用结果数据行 `tr[id^="ticket_"]` 的条数：
        表单有效时 2-3 秒内出现上百行（实测 115）；表单无效（车站电码为空）时
        **永远 0 行且页面不报任何错**（实测），只能靠行数区分。
        """
        js = """() => document.querySelectorAll('#queryLeftTable tr[id^="ticket_"]').length"""
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                rows = await page.evaluate(js)
            except Exception:
                rows = 0  # 提交瞬间页面可能处于中间态，evaluate 失败继续等
            if rows:
                return rows
            await asyncio.sleep(0.5)
        return 0

    async def _read_12306_results_digest(self, page, limit: int = 15) -> str:
        """把 12306 结果表前若干行压成紧凑文本，直接塞进工具输出。

        为什么不交给 agent 再调 extract_content：extract_content 是把**整页** HTML
        转 markdown 后按 `max_content_length`（默认仅 2000 字符）截断再送 LLM，
        而 12306 结果页光导航栏+搜索历史就吃满预算，表格被整段截掉——E2E 实测 agent
        拿到的是"页面仅显示主界面（导航菜单、搜索历史等），未包含结果表格"，于是空转
        重试、白烧步数。结果本来就在 `#queryLeftTable` 里，按 DOM 直接读最可靠。
        """
        js = """
            (limit) => {
                const rows = [...document.querySelectorAll('#queryLeftTable tr[id^="ticket_"]')];
                if (!rows.length) return '';
                const squash = (el) => (el.innerText || '').replace(/\\s+/g, ' ').trim();
                const lines = rows.slice(0, limit).map((tr, i) => `${i + 1}. ${squash(tr)}`);
                // 席别列名来自表头行（含"二等座"的那一行），缺了就只能看到一串"有/无"
                const header = [...document.querySelectorAll('tr')]
                    .map(squash).find(t => t.includes('二等座')) || '';
                const out = [`12306 结果表：共 ${rows.length} 趟车次（下列前 ${lines.length} 趟）`];
                if (header) out.push(`列顺序：${header}`);
                out.push(...lines);
                if (rows.length > lines.length) {
                    out.push(`（其余 ${rows.length - lines.length} 趟未列出）`);
                }
                return out.join('\\n');
            }
        """
        try:
            return await page.evaluate(js, limit)
        except Exception as e:
            logger.warning(f"[click] 读取 12306 结果表失败: {e}")
            return ""

    @staticmethod
    def _is_12306(page) -> bool:
        """当前页面是否 12306。

        12306 的查询表单与 qunar 差异很大（车站候选是 div#citem_N、日期是快选条、
        查询后 URL 不变），城市/日期/查询三处都需要分路处理。
        """
        try:
            return "kyfw.12306.cn" in (page.url or "")
        except Exception:
            return False

    async def _read_12306_station(self, page, is_destination: bool) -> tuple:
        """读取 12306 车站字段，返回 (可见文本框值, 隐藏电码值)。

        电码（#fromStation/#toStation）才是查询真正提交的参数。只看文本框会漏判：
        输入城市后直接回车，文本框显示"北京"而电码为空，点查询静默无反应。
        """
        try:
            got = await page.evaluate(
                """(isDest) => {
                    const t = document.querySelector(isDest ? '#toStationText' : '#fromStationText');
                    const c = document.querySelector(isDest ? '#toStation' : '#fromStation');
                    return [(t && t.value) || '', (c && c.value) || ''];
                }""",
                is_destination,
            )
            return (got[0], got[1]) if got else ("", "")
        except Exception:
            return ("", "")

    async def _read_12306_selected_date(self, page) -> str:
        """读取 12306 日期快选条的当前选中项（返回 MM-DD，读不到返回空串）。

        这是 12306 日期是否真正生效的**唯一可靠信号**：input#train_date 的显示值
        能被 fill() 改掉而组件内部状态不变（实测），只有 li.sel 反映真实选中态。
        """
        try:
            raw = await page.evaluate(
                """() => {
                    const li = document.querySelector('#date_range li.sel');
                    return li ? (li.textContent || '').trim() : '';
                }"""
            )
        except Exception:
            return ""
        m = re.match(r"(\d{2}-\d{2})", raw or "")
        return m.group(1) if m else ""

    @staticmethod
    def _infer_12306_year(t_month: int) -> int:
        """由目标月份推断年份：目标月比当前月早半年以上即为明年的票（跨年）。

        12306 与快选条都只给 MM-DD，年份得自己补——而闸要拿"页面实际值"和任务卡
        的 YYYY-MM-DD 比，两边必须同一口径，否则会把选对的日期报成"选错了"。
        """
        today = datetime.now()
        return today.year + 1 if today.month - t_month >= 6 else today.year

    async def _type_12306_date(self, page, t_month: int, t_day: int) -> bool:
        """回退：往 #train_date 真实键盘输入 YYYY-MM-DD 并回车，仍以 li.sel 校验。

        不能改用 fill()：实测 fill 只改显示值、不同步内部状态（li.sel 仍是旧日期），
        拿显示值当成功信号会造出假 ✓。目标日已过去半年以上时按跨年处理。
        """
        year = self._infer_12306_year(t_month)
        value = f"{year:04d}-{t_month:02d}-{t_day:02d}"
        try:
            loc = page.locator("input#train_date").first
            await loc.click(timeout=3000)
            await page.wait_for_timeout(200)
            await loc.fill("")
            await loc.type(value, delay=100)
            await page.wait_for_timeout(400)
            await page.keyboard.press("Enter")
            await asyncio.sleep(0.6)
            await page.keyboard.press("Escape")
        except Exception as e:
            logger.warning(f"[date-12306] 输入日期回退失败: {e}")
            return False
        return await self._read_12306_selected_date(page) == f"{t_month:02d}-{t_day:02d}"

    async def _select_date_12306(self, page, t_month: int, t_day: int) -> Optional[str]:
        """【12306 日期】点日期快选条选中目标日，以 li.sel 回读验证。

        12306 的 input#train_date 点开不弹日历面板（现有日历 DOM 直选必然失败），
        真正的入口是它下方的快选条 #date_range（约 15 天，li 文本形如 "09-16 09-16 周三"）。
        返回**补全年份后的 YYYY-MM-DD**（页面只给 MM-DD，而闸要拿它和任务卡比），
        失败返回 None（调用方回退视觉路径）。
        """
        mmdd = f"{t_month:02d}-{t_day:02d}"
        full = f"{self._infer_12306_year(t_month):04d}-{mmdd}"
        logger.info(f"[date-12306] 主策略：日期快选条点选 {mmdd}")
        try:
            box = await page.evaluate(
                """(mmdd) => {
                    const hit = [...document.querySelectorAll('#date_range li')]
                        .find(li => (li.textContent || '').trim().startsWith(mmdd));
                    if (!hit) return null;
                    const s = hit.querySelector('span') || hit;
                    const r = s.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return null;
                    return { x: Math.round(r.x + r.width / 2),
                             y: Math.round(r.y + r.height / 2) };
                }""",
                mmdd,
            )
            if box:
                await page.mouse.click(box["x"], box["y"])
                await asyncio.sleep(0.8)
                if await self._read_12306_selected_date(page) == mmdd:
                    return full
                logger.info(f"[date-12306] 快选条点击后 li.sel 未命中 {mmdd}")
            else:
                logger.info(f"[date-12306] 快选条中无 {mmdd}（可能超出 15 天窗口）")
            if await self._type_12306_date(page, t_month, t_day):
                return full
        except Exception as e:
            logger.warning(f"[date-12306] 日期选择异常: {e}")
        return None

    async def _select_12306_station(
        self, page, is_destination: bool, city: str
    ) -> Optional[str]:
        """12306 车站选择：输入城市 → 真实鼠标点候选项 → 校验隐藏电码非空。

        成功信号是**电码非空且文本框等于目标城市**，不是"文本框看起来对了"——
        直接回车会留下空电码（查询静默无反应），点到高亮项会选成别的站
        （实测点"北京"候选得到"北京北"/VAP）。这两种情况都只能靠校验发现，故失败重试。

        候选列表是**两个车站框共享的同一个 `div[id^="citem_"]` 列表**，它绑定在
        "最后一次被点的输入框"上：刚从出发地切到到达地时，列表里往往还是出发地的城市，
        此时按城市名找不到候选（`_click_city_option` 返回 False）。这种"找不到候选"
        **不能当作无事发生继续走**——一旦后续操作使输入框失焦，12306 的 blur 处理器会
        把当前高亮项提交成结果（实测 Blur 提交了错误的 北京北/VAP）。所以这里必须
        显式重绑：Escape 关掉旧列表 → 重新点一次输入框 → 列表按框内文本重渲染后再找。
        """
        label = "到达" if is_destination else "出发"
        input_sel = "#toStationText" if is_destination else "#fromStationText"
        for attempt in range(1, 4):
            try:
                await page.keyboard.press("Escape")
                loc = page.locator(input_sel).first
                await loc.click(timeout=3000)
                await page.wait_for_timeout(300)
                await loc.fill("")
                await loc.type(city, delay=150)
                await page.wait_for_timeout(1800)
                clicked = await self._click_city_option(page, city)
                if not clicked:
                    # 候选列表还绑在另一个车站框上 → Escape 后重新点击本框让它重绑，
                    # 列表会按框内已有的城市文本重新渲染
                    logger.info(f"[type] 12306 {label}站列表未含'{city}'，重绑候选列表")
                    await page.keyboard.press("Escape")
                    await page.wait_for_timeout(200)
                    await loc.click(timeout=3000)
                    await page.wait_for_timeout(1200)
                    clicked = await self._click_city_option(page, city)
                if clicked:
                    await page.wait_for_timeout(800)
                else:
                    # 关掉已"上膛"的高亮项，避免失焦时 blur 把它提交上去
                    await page.keyboard.press("Escape")
                    logger.warning(f"[type] 12306 {label}站未找到'{city}'候选项（第 {attempt} 次）")
                text_val, code = await self._read_12306_station(page, is_destination)
                if code and text_val.strip() == city:
                    logger.info(f"[type] 12306 {label}站已选定: {text_val}（电码 {code}）")
                    return text_val
                logger.warning(
                    f"[type] 12306 {label}站第 {attempt} 次未选定"
                    f"（文本框='{text_val}' 电码='{code}'），重试"
                )
            except Exception as e:
                logger.warning(f"[type] 12306 {label}站选择异常（第 {attempt} 次）: {e}")
        logger.warning(f"[type] 12306 {label}站 3 次均未选定，回退视觉兜底")
        return None

