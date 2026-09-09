"""任务卡：把用户自然语言查询结构化为可校验的意图基准。

设计：一次 LLM 结构化调用（function calling 强制输出）生成任务卡，
注入每轮提示词作为"操作必须与之一致"的基准，并在工具层三处对卡校验：
1. 城市下拉回读 vs 任务卡城市（agent 填错城市立即警告）
2. 日期回读 vs 任务卡日期（日历点错格立即警告）
3. 搜索结果页 URL 参数 vs 任务卡（日期/城市带着错值搜出去直接拦下）

纯逻辑（from_llm_json / verify_search_url / summary）与 LLM 调用
（build_task_card）分离：前者可离线单测；后者任何失败一律返回 None
（降级为无卡模式，不影响 agent 的通用性——非出行查询 task_type=generic）。
"""

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from app.logger import logger
from app.schema import Message, ToolChoice


@dataclass
class TaskCard:
    """结构化用户意图。所有字段可为 None（未知/不适用），校验时跳过。"""

    task_type: str = "generic"  # flight_query | generic
    departure: Optional[str] = None
    arrival: Optional[str] = None
    departure_date: Optional[str] = None  # 已归一化为 YYYY-MM-DD
    raw_query: str = ""

    # ---------- 纯逻辑（可离线单测） ----------

    @staticmethod
    def _normalize_date(value: Any) -> Optional[str]:
        """容忍多种写法（2027-1-16 / 2027年1月16日 / 2027/1/16），归一化为 YYYY-MM-DD；非法返回 None。"""
        if not value or not isinstance(value, str):
            return None
        s = (
            value.strip()
            .replace("年", "-")
            .replace("月", "-")
            .replace("日", "")
            .replace("/", "-")
            .replace(".", "-")
        )
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
        if not m:
            return None
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:  # 如 2027-13-40
            return None

    @classmethod
    def from_llm_json(cls, data: dict, raw_query: str = "") -> "TaskCard":
        """从 LLM 结构化输出构建任务卡（只做归一化与清洗，不做推断）。"""
        data = data if isinstance(data, dict) else {}
        task_type = data.get("task_type")
        return cls(
            task_type=task_type if task_type in ("flight_query", "generic") else "generic",
            departure=(data.get("departure") or "").strip() or None,
            arrival=(data.get("arrival") or "").strip() or None,
            departure_date=cls._normalize_date(data.get("departure_date")),
            raw_query=raw_query,
        )

    @property
    def is_flight_query(self) -> bool:
        return self.task_type == "flight_query"

    def summary_line(self) -> str:
        """单行摘要（日志用）。"""
        if not self.is_flight_query:
            return "generic（非出行查询，无卡校验）"
        route = f"{self.departure or '?'}→{self.arrival or '?'}"
        return f"{route} {self.departure_date or '（日期未知）'}"

    def summary(self) -> str:
        """注入 next_step 提示词的基准块；非机票查询返回空串（不注入）。"""
        if not self.is_flight_query:
            return ""
        lines = ["## 任务卡（城市/日期操作必须与之一致，工具会自动对卡校验）"]
        if self.departure or self.arrival:
            lines.append(f"- 航线: {self.departure or '?'} → {self.arrival or '?'}")
        if self.departure_date:
            lines.append(f"- 出发日期: {self.departure_date}")
        return "\n".join(lines)

    def verify_search_url(self, url: str) -> List[str]:
        """机票结果页 URL 参数对卡校验，返回 ✓/⚠️ 说明行；非机票结果页返回空。

        这是最后一道闸：日期/城市就算点错了、也带着错值搜出去了，
        URL 参数（searchDepartureTime / searchDepartureAirport）仍会暴露真相。
        """
        if not url:
            return []
        qs = parse_qs(urlparse(url).query)
        dep_time = (qs.get("searchDepartureTime") or [None])[0]
        dep_city = unquote((qs.get("searchDepartureAirport") or [""])[0])
        arr_city = unquote((qs.get("searchArrivalAirport") or [""])[0])
        if not (dep_time or dep_city or arr_city):
            return []  # 非机票结果页，无从校验

        notes: List[str] = []
        if self.departure_date:
            if dep_time:
                if dep_time[:10] == self.departure_date:
                    notes.append(f"✓ 搜索日期与任务卡一致: {dep_time[:10]}")
                else:
                    notes.append(
                        f"⚠️ 搜索日期 {dep_time[:10]} ≠ 任务卡 {self.departure_date}"
                        "——日期选错了，回搜索页重选后再搜索"
                    )
        if self.departure and dep_city:
            if self.departure in dep_city:
                notes.append(f"✓ 出发城市与任务卡一致: {self.departure}")
            else:
                notes.append(f"⚠️ URL 出发城市 '{dep_city}' ≠ 任务卡 '{self.departure}'")
        if self.arrival and arr_city:
            if self.arrival in arr_city:
                notes.append(f"✓ 到达城市与任务卡一致: {self.arrival}")
            else:
                notes.append(f"⚠️ URL 到达城市 '{arr_city}' ≠ 任务卡 '{self.arrival}'")
        return notes


# ---------- LLM 构建（联网路径，失败自动降级） ----------

_CARD_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_task_card",
        "description": "提交从用户查询中提取的结构化任务信息",
        "parameters": {
            "type": "object",
            "properties": {
                "task_type": {
                    "type": "string",
                    "enum": ["flight_query", "generic"],
                    "description": "是否机票/航班查询",
                },
                "departure": {"type": "string", "description": "出发城市（如'北京'），未知为 null"},
                "arrival": {"type": "string", "description": "到达城市，未知为 null"},
                "departure_date": {
                    "type": "string",
                    "description": "出发日期（绝对日期 YYYY-MM-DD）；查询未给日期或非出行任务为 null",
                },
            },
            "required": ["task_type"],
        },
    },
}


async def build_task_card(query: str, llm, today: Optional[date] = None) -> Optional[TaskCard]:
    """一次结构化 LLM 调用生成任务卡；任何失败返回 None（无卡模式，校验跳过）。"""
    today = today or date.today()
    system = (
        f"你是查询意图提取器。今天是 {today.isoformat()}。只做提取，不回答查询内容。"
    )
    user = (
        f"用户查询：{query}\n\n"
        "调用 submit_task_card 提交提取结果。规则：\n"
        "- 相对日期（明天/后天/下周三/X月X日未给年份）一律换算成绝对日期 YYYY-MM-DD，未给年份默认今年\n"
        "- 城市只写城市名（'北京'，不带'市'）；查询未提及的字段填 null\n"
        "- 与机票/出行无关的查询 task_type=generic 且其余字段全 null"
    )
    try:
        response = await llm.ask_tool(
            messages=[Message.user_message(user)],
            system_msgs=[Message.system_message(system)],
            tools=[_CARD_TOOL],
            tool_choice=ToolChoice.REQUIRED,
        )
        if not response or not response.tool_calls:
            return None
        args = json.loads(response.tool_calls[0].function.arguments or "{}")
        return TaskCard.from_llm_json(args, raw_query=query)
    except Exception as e:
        logger.warning(f"[task-card] 构建失败，降级为无卡模式: {e}")
        return None
