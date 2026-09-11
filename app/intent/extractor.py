"""意图提取：按场景配置动态生成 submit_<domain> 工具，模型选哪个工具即完成意图分类。

为每个 IntentSpec 生成一个函数 schema + 一个 submit_generic_task 兜底；
tool_choice=REQUIRED 强制结构化输出。提示词文案集中管理于 Prompt/intent.yaml。
任何失败返回 None（无卡模式，不影响 agent 通用性）。
"""

import json
from datetime import date
from typing import Dict, List, Optional

from app.intent.card import IntentCard
from app.intent.matchers import normalize_date
from app.intent.spec import IntentSpec, load_specs
from app.logger import logger
from app.prompt.loader import load_prompts
from app.schema import Message, ToolChoice

_GENERIC_TOOL_NAME = "submit_generic_task"


def _generic_tool(specs: List[IntentSpec]) -> dict:
    """兜底工具：已配置领域在这里动态列出，避免新增场景后这里残留过期文案。"""
    names = "、".join(s.description for s in specs)
    return {
        "type": "function",
        "function": {
            "name": _GENERIC_TOOL_NAME,
            "description": f"提交任务信息：查询与任何已配置领域（{names}）无关",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }


def _spec_tool(spec: IntentSpec) -> dict:
    """由场景配置动态生成提取工具的 schema（字段即 properties）。"""
    props = {}
    for name, fs in spec.fields.items():
        desc = f"{fs.label}（未知为 null）"
        if fs.ftype == "date":
            desc = f"{fs.label}，绝对日期 YYYY-MM-DD（未知为 null）"
        props[name] = {"type": "string", "description": desc}
    return {
        "type": "function",
        "function": {
            "name": f"submit_{spec.domain}",
            "description": f"提交{spec.description}的任务信息",
            "parameters": {"type": "object", "properties": props, "required": []},
        },
    }


def clean_values(spec: IntentSpec, data: dict) -> Dict[str, Optional[str]]:
    """清洗 LLM 提取值：去空白；date 字段归一化为 YYYY-MM-DD（非法置 None）。"""
    data = data if isinstance(data, dict) else {}
    values: Dict[str, Optional[str]] = {}
    for name, fs in spec.fields.items():
        raw = data.get(name)
        value = (raw.strip() if isinstance(raw, str) else "") or None
        if value and fs.ftype == "date":
            value = normalize_date(value)
        values[name] = value
    return values


async def build_intent_card(query: str, llm, today: Optional[date] = None) -> Optional[IntentCard]:
    """一次结构化 LLM 调用生成意图卡；任何失败返回 None（无卡模式，校验跳过）。"""
    today = today or date.today()
    specs = load_specs()
    if not specs:
        return None  # 没有任何场景配置：直接无卡模式
    tools = [_spec_tool(s) for s in specs] + [_generic_tool(specs)]

    _prompts = load_prompts("intent")
    system = _prompts["extractor_system"].replace("{today}", today.isoformat())
    domains_desc = "；".join(f"{s.domain}={s.description}" for s in specs)
    user = (
        _prompts["extractor_user"]
        .replace("{query}", query)
        .replace("{domains}", domains_desc)
    )
    try:
        response = await llm.ask_tool(
            messages=[Message.user_message(user)],
            system_msgs=[Message.system_message(system)],
            tools=tools,
            tool_choice=ToolChoice.REQUIRED,
        )
        if not response or not response.tool_calls:
            return None
        call = response.tool_calls[0]
        tool_name = call.function.name or ""
        if tool_name == _GENERIC_TOOL_NAME:
            return None  # 模型判定非已配置领域 → 无卡模式
        spec = next((s for s in specs if f"submit_{s.domain}" == tool_name), None)
        if spec is None:
            return None  # 未知工具名（幻觉），保守放弃
        args = json.loads(call.function.arguments or "{}")
        return IntentCard(spec=spec, values=clean_values(spec, args), raw_query=query)
    except Exception as e:
        logger.warning(f"[intent] 构建失败，降级为无卡模式: {e}")
        return None
