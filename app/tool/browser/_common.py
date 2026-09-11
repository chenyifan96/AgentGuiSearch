"""浏览器工具层的共享低层工具。

`_repair_json_object` 同时被两处使用：
  - `browser_use_tool.py` 的 `execute()`（extract_content 分支，L715 附近）
  - `app/tool/browser/vision.py` 的 `_parse_vision_response`

放在这里是为了打断"视觉模块 import 主模块"的环。本模块**只依赖标准库**，
不得 import 任何 app.tool 下的模块，否则会把环重新引入。
"""

import json
import re
from typing import Optional


def _repair_json_object(raw: str) -> Optional[dict]:
    """尝试修复 LLM 返回的畸形 JSON 对象（针对 extract_content 的 tool_call 参数结构）。

    返回解析后的 dict；无法修复时返回 None，由调用方决定回退策略。
    """
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass

    # 修复1: 相邻字符串之间缺逗号 → "text": "..." "metadata" → "text": "...", "metadata"
    s = re.sub(r'"\s+"', '", "', s)
    # 修复2: 值后紧跟对象/数组缺逗号 → "text": "..." {"x":1} → "text": "...", {"x":1}
    s = re.sub(r'"\s*([\[{])', '",\\1', s)
    # 修复3: 数字/括号值后紧跟字符串缺逗号 → ...:1 "key" → ...:1, "key"
    s = re.sub(r'([0-9}\]])\s*(")', r"\1,\2", s)

    try:
        return json.loads(s)
    except json.JSONDecodeError:
        # 补全缺失的右花括号
        open_b = s.count("{")
        close_b = s.count("}")
        if open_b > close_b:
            s = s + "}" * (open_b - close_b)
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return None
        return None
