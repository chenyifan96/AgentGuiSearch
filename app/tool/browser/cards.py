"""意图卡 / 进度便签（findings）组。

跨模块共享状态最密集的一块（`_findings` / `_intent_card` /
`_last_card_actual` / `_blocked_sites`，声明全部留在 BrowserUseTool
类体内），单独成模块等于把"谁写谁读"变成架构上的显式声明：

- set_intent_card / get_findings_summary 是对外鸭子类型契约
  （app/agent/manus.py、app/agent/browser.py 以同步调用使用）
- 其余 7 个是记录端：操作后经 _record_finding 把"城市已输入、价格已
  发现、站点被拦"等事实写进 _findings；这些便签每轮注入提示词防止
  Agent 重复劳动，同时驱动业务级拦截（表单已填未搜索禁止跳站等）

以 CardsMixin 形式注入 BrowserUseTool：**本模块只提供方法，不声明
任何 pydantic 字段或私有属性，类体内除 def 外不得有赋值或注解**——
原因与实测证据见 app/tool/browser/vision.py 文件头。
"""

import re

from app.logger import logger
from app.tool.base import ToolResult


class CardsMixin:
    def _maybe_record_city_click(self, element_description: str, result: ToolResult):
        """从 click 操作中检测城市下拉选择，记录到 findings（标记为需验证）。"""
        if not element_description or not result:
            return
        # 检测是否是城市下拉选项的点击
        is_dropdown = any(kw in element_description for kw in ["下拉", "选项", "列表"])
        city_patterns = ["北京", "上海", "广州", "深圳", "成都", "杭州", "南京", "武汉", "西安", "重庆",
                         "昆明", "长沙", "郑州", "青岛", "大连", "厦门", "三亚", "海口", "天津", "苏州"]
        has_city = any(city in element_description for city in city_patterns)
        is_success = result.output and "成功" in str(result.output) and not result.error

        if is_success and (is_dropdown or has_city):
            for city in city_patterns:
                if city in element_description:
                    # ⚠️ 注意：gui-plus 报告点击成功不代表下拉选项真的被选中了
                    # 标记为"尝试"，需要后续 extract 验证
                    if any(kw in element_description for kw in ["出发", "depart"]):
                        self._record_finding(f"尝试选择出发城市={city}（已点击下拉，需 extract 验证是否生效）")
                    elif any(kw in element_description for kw in ["到达", "arriv", "目的"]):
                        self._record_finding(f"尝试选择到达城市={city}（已点击下拉，需 extract 验证是否生效）")
                    else:
                        self._record_finding(f"尝试选择城市={city}（已点击下拉，需验证）")
                    return

    def set_intent_card(self, card) -> None:
        """接收 agent 构建的意图卡（配置驱动结构化意图），后续城市/日期/搜索自动对卡校验。"""
        self._intent_card = card

    def _intent_card_note(self, description: str, actual: str) -> str:
        """输入闸：操作描述绑定到意图卡字段后，用页面回读值对卡校验（城市/日期等输入共用）。"""
        if not self._intent_card:
            return ""
        field = self._intent_card.bind_field(description)
        if not field:
            return ""
        return self._intent_card.check_value(field, actual)

    def _append_card_note(
        self, result: ToolResult, description: str, actual, requested: str = None
    ) -> None:
        """意图卡回执的统一挂载点：type/click 所有策略路径（含视觉兜底）的输出在此追加校验。

        各分支只负责把已知的页面实际值记到 _last_card_actual；没有回读值（actual 为空）
        绝不打印 ✓——拿"想填的值"当实际值去对卡等于用意图验证意图，会把"根本没填上"
        变成"✓ 与任务卡一致"（2026-09-11 火车票实测：日期视觉填写整条失败，闸却报 ✓，
        agent 据此认定填好继续往下走）。无回读值时只能做两件事：报"想填的值本身≠卡"
        （这是另一类真错），或者如实说明"未能确认"。

        requested 仅 type 侧传（要填的值）；click 侧描述不是"值"，不传即静默跳过。
        """
        if result.error:
            return
        if actual:
            note = self._intent_card_note(description, str(actual))
            if note:
                result.output = f"{result.output or ''}{note}"
            return
        if not requested or not self._intent_card:
            return
        field = self._intent_card.bind_field(description)
        if not field:
            return
        note = self._intent_card.check_value(field, str(requested))
        if note.startswith("\n✓"):
            # 无回读值时的 ✓ 不成立：只说明"想填的值"与卡一致，页面未必填上了
            note = ""
        if not note:
            label = self._intent_card.spec.fields[field].label
            note = f"\n⚠️ 未能确认{label}：未取得页面回读值，填写可能未生效"
        result.output = f"{result.output or ''}{note}"

    def _record_finding(self, finding: str):
        """记录一条进度发现，用于注入 prompt 让 agent 看到自己的进度。"""
        if finding and finding not in self._findings:
            self._findings.append(finding)
            if len(self._findings) > 15:
                self._findings.pop(0)
            logger.info(f"[findings] 记录进度: {finding}")

    def _maybe_record_prices(self, text: str, source: str):
        """从提取结果中识别价格信息并记录到进度便签。"""
        if not text:
            return
        # 匹配 "8月1日 ¥500" / "08-01 周六：¥500" 这类 日期+价格 组合
        date_prices = re.findall(r'((?:\d{1,2}[月/-]\d{1,2}日?|\d{4}-\d{2}-\d{2})[^\n¥]{0,20}?¥\s?\d[\d,]*)', text)
        found = False
        for dp in date_prices[:5]:
            self._record_finding(f"发现价格 {dp.strip()}（来源: {source}）")
            found = True
        if not date_prices:
            # 单独的 ¥ 价格也记录（最多3条）
            prices = re.findall(r'¥\s?\d[\d,]*', text)
            for p in prices[:3]:
                self._record_finding(f"发现价格 {p}（来源: {source}）")
                found = True
        # 找到了价格数据 → 该页面取得实质进展，重置循环计数
        if found:
            self._reset_url_counter(source)

    def _is_form_ready(self) -> bool:
        """检测是否两个城市都已处理（表单就绪，应点击搜索）。匹配已成功输入或尝试选择。"""
        departure_done = any(
            ("出发" in f or "depart" in f.lower()) and ("成功" in f or "尝试" in f)
            for f in self._findings
        )
        arrival_done = any(
            ("到达" in f or "arriv" in f.lower()) and ("成功" in f or "尝试" in f)
            for f in self._findings
        )
        return departure_done and arrival_done

    def _has_price_data(self) -> bool:
        """检测是否已经提取到了价格数据。"""
        return any("发现价格" in f or "¥" in f for f in self._findings)

    def get_findings_summary(self) -> str:
        """返回进度便签的文本摘要，供 agent 注入 prompt。"""
        parts = []
        if self._findings:
            parts.append("已完成的操作和已发现的信息：\n" + "\n".join(f"- {f}" for f in self._findings))

        # 表单就绪检测：两个城市都输入了，但没有价格数据 → 必须搜索
        if self._is_form_ready() and not self._has_price_data():
            parts.append("⚠️⚠️【强制指令】出发城市和到达城市均已输入完毕，表单已就绪！"
                         "下一步只能做：1) click 搜索按钮 2) wait 3-5秒 3) extract_content 提取结果。"
                         "在拿到价格数据之前，严禁 go_to_url 换站！")

        if self._blocked_sites:
            parts.append("已被反爬拦截的网站（不要再访问）：" + ", ".join(sorted(self._blocked_sites)))
        return "\n\n".join(parts)

