"""通用表单城市原语（站点无关）。

国内 OTA 的城市选择器是自定义浮层组件：键盘 ArrowDown+Enter 会选中聚合项
"所有地点"触发模糊搜索跳转，Control+A 对 React 受控输入框无效。实测最可靠
的方式是"点开下拉 → 直接点击目标城市"，配合 `_verify_city_value` 回读
验证（如 "北京(BJS)"）。

不含站点专属判断；`_select_city_from_dropdown` 内部经 `self` 分流 12306
车站选择（`_is_12306` / `_select_12306_station`，阶段 3 搬入
sites/kyfw12306.py，当前仍在内核——mixin 经 MRO 解析，无需关心位置）。

以 CityMixin 形式注入 BrowserUseTool：**本模块只提供方法，不声明任何
pydantic 字段或私有属性，类体内除 def 外不得有赋值或注解**——原因见
app/tool/browser/vision.py 文件头。
"""

import asyncio
from typing import Optional

from app.logger import logger

# 城市输入框定位脚本（定位与回读共用同一套规则，避免两处各写一份而漂移）。
# 返回输入框中心坐标、可用的 css 选择器和当前值，找不到返回 null。优先级：
#   ① id/name/placeholder 属性命中（原有规则）；
#   ② 字段标签：输入框所在字段容器里有"出发地 / 目的地"这类短标签。同程机票表单的
#      两个城市框没有 id/name、placeholder 相同，属性规则认不出（2026-12-16 实测）；
#   ③ placeholder 相同的城市类输入框按出现顺序（第一个出发、第二个到达）。
# 日期类输入框一律排除："出发日期"含"出发"，只按属性规则会被误认成出发城市框。
_CITY_INPUT_LOCATOR_JS = r"""(isDest) => {
    const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const cjk = /[一-龥]/;
    const depKw = ['出发城市', '出发地', '始发', '出发'];
    const arrKw = ['到达城市', '到达地', '目的地', '终点', '抵达', '到达'];
    const dateLike = el => {
        const attrs = ((el.placeholder || '') + ' ' + (el.id || '') + ' ' + (el.name || '')).toLowerCase();
        return /日期|时间|date|time/.test(attrs) || /^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$/.test((el.value || '').trim());
    };
    const describe = el => {
        const rect = el.getBoundingClientRect();
        const out = { x: Math.round(rect.x + rect.width / 2), y: Math.round(rect.y + rect.height / 2), value: el.value || '' };
        if (el.id) out.css = '#' + el.id.replace(/[^\w-]/g, '');
        else if (el.name) out.css = 'input[name="' + el.name + '"]';
        return out;
    };
    const inputs = Array.from(document.querySelectorAll('input')).filter(vis);
    for (const el of inputs) {
        if (dateLike(el)) continue;
        const id = (el.id || '').toLowerCase();
        const name = (el.name || '').toLowerCase();
        const ph = (el.placeholder || '').toLowerCase();
        const dest = isDest && (name.includes('tocity') || name.includes('arrcity') ||
            id.includes('arrcity') || id.includes('tostationtext') ||
            ph.includes('到达') || ph.includes('目的'));
        const dep = !isDest && (name.includes('fromcity') || name.includes('depcity') ||
            id.includes('depcity') || id.includes('fromstationtext') ||
            ph.includes('出发'));
        if (dest || dep) return describe(el);
    }
    for (const el of inputs) {
        if (dateLike(el)) continue;
        let p = el.parentElement;
        for (let depth = 0; p && depth < 5; depth++, p = p.parentElement) {
            let label = '';
            for (const leaf of p.querySelectorAll('*')) {
                if (leaf === el || !vis(leaf) || leaf.children.length > 0) continue;
                const t = (leaf.textContent || '').trim();
                if (t.length < 2 || t.length > 8 || !cjk.test(t) || /日期|时间/.test(t)) continue;
                if (depKw.some(k => t.includes(k))) { label = 'dep'; break; }
                if (arrKw.some(k => t.includes(k))) { label = 'arr'; break; }
            }
            if (label) {
                if (label === (isDest ? 'arr' : 'dep')) return describe(el);
                break;  // 最近一层标签属于另一个字段：这个输入框不是目标
            }
        }
    }
    const groups = {};
    for (const el of inputs) {
        if (dateLike(el) || !/城市|机场|地点|city|airport/i.test(el.placeholder || '')) continue;
        const key = (el.placeholder || '').trim();
        (groups[key] = groups[key] || []).push(el);
    }
    for (const key in groups) {
        const group = groups[key];
        if (group.length >= 2) return describe(isDest ? group[1] : group[0]);
    }
    return null;
}"""


class CityMixin:
    def _is_city_like(self, description: str) -> bool:
        """检测是否为城市选择器类输入（需要下拉列表渲染时间）。"""
        return any(kw in description for kw in [
            "出发城市", "到达城市", "城市", "出发地", "目的地",
            "depart", "arriv", "city", "departure", "destination",
            "出发", "到达", "城市输入"
        ])

    async def _readback_active_input(self, page) -> str:
        """回读当前焦点输入框的值，用于 type 操作后的零成本验证。"""
        try:
            return await page.evaluate("""
                () => {
                    const el = document.activeElement;
                    if (!el) return '';
                    if (el.value !== undefined) return el.value || '';
                    if (el.isContentEditable) return el.textContent || '';
                    return '';
                }
            """)
        except Exception:
            return ""

    async def _click_city_option(self, page, text: str, near: Optional[dict] = None) -> bool:
        """在可见的城市下拉选项中，点击文本精确匹配的选项（qunar qcbox / 12306 车站列表）。

        near 为输入框中心坐标 {x, y}：常规选择器找不到候选时，用它挑离输入框最近的同名元素。

        注意：qunar 下拉第一项常为聚合的"所有地点"，ArrowDown+Enter 会选错，
        必须点击具体城市选项。使用 Playwright 真实鼠标点击（比 el.click() 可靠）。
        返回是否成功点击。
        """
        try:
            if self._is_12306(page):
                # 12306 车站候选：div#citem_N，首个子 span 是站名、第二个是拼音
                # （div 的 textContent 是"北京beijing"，qunar 那套按"（"切分的匹配不适用）
                target = await page.evaluate(
                    """(city) => {
                        const cands = document.querySelectorAll('div[id^="citem_"]');
                        for (const el of cands) {
                            const s = el.querySelector('span');
                            const name = s ? (s.textContent || '').trim() : '';
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0 && name === city) {
                                return { x: Math.round(r.x + r.width / 2),
                                         y: Math.round(r.y + r.height / 2) };
                            }
                        }
                        return null;
                    }""",
                    text,
                )
                if not target:
                    return False
                # 必须用真实鼠标点击：实测在 12306 上用 JS el.click() 提交的是列表的
                # "高亮项"而不是被点项（点"北京"的候选却选中了高亮的"北京北"）
                await page.mouse.click(target["x"], target["y"])
                await asyncio.sleep(0.8)
                return True
            if self._is_ly(page):
                # 同程：城市面板分"热门 + 拼音分页"，非热门城市要切分页才看得见（配方在 sites/ly.py）；
                # 点不到就继续走下面的通用逻辑
                if await self._click_ly_panel_city(page, text):
                    return True
            target = await page.evaluate(
                """(city) => {
                    const cands = document.querySelectorAll(
                        '[role="option"], .qcbox-panel li, [class*="city"] li, [class*="suggest"] li, [class*="autocomplete"] li, li, a'
                    );
                    let best = null;
                    for (const el of cands) {
                        const t = (el.textContent || '').trim();
                        const main = t.split(/[（(]/)[0].trim();
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0 && r.y > 0 && r.y < window.innerHeight &&
                            (main === city || t === city)) {
                            best = { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
                            break;
                        }
                    }
                    return best;
                }""",
                text,
            )
            # 上面的选择器找不到时（如同程的热门城市面板是 span[title]）：找离输入框最近的
            # 同名叶子元素。页面其他位置常有同名文字（如页脚的"北京"），所以必须按距离取舍。
            if not target and near:
                target = await page.evaluate(
                    r"""(args) => {
                        const { city, near } = args;
                        const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                        let best = null, bestDist = Infinity;
                        for (const el of document.querySelectorAll('span, div, li, a, td, p, dd, em, b')) {
                            if (!vis(el) || el.children.length > 0) continue;
                            const t = (el.textContent || '').trim();
                            const main = t.split(/[（(]/)[0].trim();
                            if (!(main === city || t === city)) continue;
                            const r = el.getBoundingClientRect();
                            if (r.width > 400 || r.height > 60) continue;
                            const dist = Math.hypot(r.x + r.width / 2 - near.x, r.y + r.height / 2 - near.y);
                            if (dist < bestDist) { bestDist = dist; best = el; }
                        }
                        if (!best) return null;
                        const r = best.getBoundingClientRect();
                        return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
                    }""",
                    {"city": text, "near": near},
                )
            if not target:
                return False
            await page.mouse.click(target["x"], target["y"])
            await asyncio.sleep(0.8)
            return True
        except Exception as e:
            logger.warning(f"[type] 点击城市选项失败: {e}")
            return False

    async def _find_city_input_selector(self, page, is_destination: bool):
        """定位城市输入框，返回 {x, y, css?, value}（无 id/name 时只有坐标），找不到返回 None。

        定位规则见 _CITY_INPUT_LOCATOR_JS；回读验证（_verify_city_value）走同一脚本，
        保证"点的是哪个框"和"读的是哪个框"一定是同一个。
        """
        # 刚跳转到表单页时输入框可能还没渲染出来：最多等 3 次（2026-12-16 同程实测，
        # 入口点击后立刻定位会扑空，两秒后才有）
        for attempt in range(3):
            try:
                selector = await page.evaluate(_CITY_INPUT_LOCATOR_JS, is_destination)
            except Exception:
                return None
            if selector:
                return selector
            if attempt < 2:
                await asyncio.sleep(0.6)
        return None

    async def _verify_city_value(self, page, is_destination: bool, city: str) -> str:
        """读取城市输入框当前值，用于回读验证。"""
        selector = await self._find_city_input_selector(page, is_destination)
        return (selector or {}).get("value", "") or ""

    async def _select_city_from_dropdown(
        self, page, is_destination: bool, city: str
    ) -> Optional[str]:
        """【已验证有效】点开城市下拉，直接点下拉里的目标城市（不清空、不输入）。

        对预填值和空值城市框都有效（qunar/同程均实测通过）。热门城市直接可选；
        若目标不在热门列表则输入过滤后再点。返回回读值（成功时含目标城市），失败返回 None。
        """
        if self._is_12306(page):
            return await self._select_12306_station(page, is_destination, city)

        sel = await self._find_city_input_selector(page, is_destination)
        if not sel:
            logger.info(f"[type] 未定位到{'到达' if is_destination else '出发'}城市输入框")
            return None

        # 1. force-click 打开下拉（force=True 绕过 placeholder 浮层遮挡）
        try:
            if sel.get("css"):
                await page.locator(sel["css"]).first.click(force=True, timeout=3000)
            else:
                await page.mouse.click(sel["x"], sel["y"])
            await asyncio.sleep(1.2)
        except Exception as e:
            logger.warning(f"[type] 打开城市下拉失败: {e}")
            return None

        # 2. 直接点下拉里的目标城市（热门城市直接可选，最可靠）
        if await self._click_city_option(page, city, near=sel):
            await asyncio.sleep(0.6)
            readback = await self._verify_city_value(page, is_destination, city)
            if city in readback:
                return readback
            logger.info(f"[type] 热门城市点击后回读='{readback}'，尝试输入过滤")

        # 3. 目标不在热门列表 → 输入过滤 → 点过滤后的选项
        try:
            await page.keyboard.type(city)
            await asyncio.sleep(1.0)
        except Exception:
            pass
        if await self._click_city_option(page, city, near=sel):
            await asyncio.sleep(0.6)
            readback = await self._verify_city_value(page, is_destination, city)
            if city in readback:
                return readback
        return None

