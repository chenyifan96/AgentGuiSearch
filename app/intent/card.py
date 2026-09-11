"""IntentCard：一次运行的结构化意图（场景配置 spec + 提取值），断言引擎挂在其上。

纯逻辑（bind_field / check_value / verify_url / summary）不碰浏览器与网络，
可离线单测；LLM 提取在 extractor.py，任何失败降级为无卡模式。
"""

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from app.intent.matchers import apply_match
from app.intent.spec import IntentSpec


@dataclass
class IntentCard:
    spec: IntentSpec
    values: Dict[str, Optional[str]] = field(default_factory=dict)  # 字段 -> 已归一化值
    raw_query: str = ""

    # ---------- 字段绑定（操作描述 → 卡字段） ----------

    def bind_field(self, description: str) -> Optional[str]:
        """把工具调用的 element_description 绑定到卡字段。

        规则：bind_pattern 命中直接绑定（"9月28日" 这类日期描述是最强信号）；
        否则按关键词命中数与 bind_priority 选最优（"出发日期" 须绑日期而非出发城市）。
        无命中返回 None（该操作与卡无关，不校验）。
        """
        if not description:
            return None
        for name, fs in self.spec.fields.items():
            if fs.bind_pattern and re.search(fs.bind_pattern, description):
                return name
        candidates = []
        desc_lower = description.lower()
        for name, fs in self.spec.fields.items():
            hits = sum(
                1 for kw in fs.element_keywords if kw and kw.lower() in desc_lower
            )
            if hits:
                candidates.append((fs.bind_priority, -hits, name))
        return min(candidates)[2] if candidates else None

    # ---------- 值断言（输入框回读闸，城市/日期等输入共用） ----------

    def check_value(self, field_name: str, actual: str) -> str:
        """页面回读的实际值对卡校验，返回 ✓/⚠️ 说明行（带换行前缀，便于拼进工具输出）。

        字段无提取值或未配置 input_asserts 时返回空串（跳过，不算失败）。
        """
        expected = self.values.get(field_name)
        match = self.spec.input_asserts.get(field_name)
        if not expected or not match:
            return ""
        label = self.spec.fields[field_name].label
        if apply_match(match, expected, actual):
            return f"\n✓ 与任务卡{label}一致: {expected}"
        return (
            f"\n⚠️ 实际 '{actual}' ≠ 任务卡{label} '{expected}'——选错了，重新选择"
        )

    # ---------- URL 终闸（搜索跳转后） ----------

    def verify_url(self, url: str) -> List[str]:
        """搜索结果页 URL 参数对卡校验：全部声明的参数逐一对卡比对，返回说明行列表。

        这是最后一道闸：日期/城市就算点错了、也带着错值搜出去了，
        URL 参数（如 searchDepartureTime）仍会暴露真相。非本领域结果页返回空。
        """
        if not url or not self.spec.url_asserts:
            return []
        qs = parse_qs(urlparse(url).query)
        notes: List[str] = []
        for field_name, ua in self.spec.url_asserts.items():
            expected = self.values.get(field_name)
            raw_values = qs.get(ua.param)
            if not expected or not raw_values:
                continue
            actual = unquote(raw_values[0] or "")  # parse_qs 已解码一次，这里容忍双重编码
            if apply_match(ua.match, expected, actual):
                notes.append(f"✓ {ua.param} 与任务卡一致: {expected}")
            else:
                notes.append(f"⚠️ URL {ua.param}='{actual}' ≠ 任务卡 '{expected}'")
        return notes

    # ---------- 提示词注入 / 日志 ----------

    def summary_line(self) -> str:
        """单行摘要（日志用）。"""
        parts = [self.spec.domain]
        for name, fs in self.spec.fields.items():
            value = self.values.get(name)
            if value:
                parts.append(f"{fs.label}={value}")
        return " ".join(parts)

    def summary(self) -> str:
        """注入 next_step 提示词的基准块；无任何字段值时返回空串（不注入）。

        配置了 execution_notes 的领域（站点/表单知识）一并注入，保住"新场景=一份 yaml"。
        """
        lines = [
            f"## 任务卡（{self.spec.description}；相关操作必须与之一致，工具会自动对卡校验）"
        ]
        has_value = False
        for name, fs in self.spec.fields.items():
            value = self.values.get(name)
            if value:
                has_value = True
                lines.append(f"- {fs.label}: {value}")
        if not has_value:
            return ""
        if self.spec.execution_notes:
            lines.append(f"\n执行要点（{self.spec.description}）：")
            lines.extend(f"- {note}" for note in self.spec.execution_notes)
        return "\n".join(lines)
