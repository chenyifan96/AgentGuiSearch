# Prompt 管理

本项目所有提示词集中存放在本目录，用 **YAML** 文件按模块管理。代码通过 `app/prompt/loader.py` 加载。

## 文件说明

| 文件 | 对应模块 | 说明 |
|---|---|---|
| `manus.yaml` | `app/prompt/manus.py` | Manus agent（主 agent）的 system/next_step |
| `browser.yaml` | `app/prompt/browser.py` | 浏览器专用 agent |
| `browser_use.yaml` | `app/tool/browser_use_tool.py` + `app/tool/browser/vision.py` | GUI 自动化工具的提示词（元素匹配 / GUI-Plus 操作·驾驶·分析 / 提取） |
| `intent.yaml` | `app/intent/extractor.py` | 意图识别：自然语言 → `IntentCard` 的抽取提示词 |
| `mcp.yaml` | `app/prompt/mcp.py` | MCP agent |
| `planning.yaml` | `app/prompt/planning.py` | 多 agent 规划 flow |
| `swe.yaml` | `app/prompt/swe.py` | SWE agent |
| `toolcall.yaml` | `app/prompt/toolcall.py` | 通用工具调用 agent |
| `visualization.yaml` | `app/prompt/visualization.py` | 数据分析 agent |
| `agent_base.yaml` | `app/agent/base.py` | 临时提示词（fallback 总结/防卡死） |

## 修改提示词

直接编辑对应 YAML 文件即可，无需改代码。改完重启服务生效（`app/prompt/loader.py` 带缓存，进程内不热更新）。

## YAML 格式约定

- 多行文本用 `|`（block scalar），保留换行；`|-` 去掉末尾换行
- 占位符 `{xxx}` 保持原样，由代码 `.format()` 注入：
  - `{directory}` → 工作区目录（agent 创建时注入）
  - `{current_date_str}` / `{current_year}` → manus system_prompt 的当前时间（加载时注入）
  - `{url_placeholder}` 等 → browser next_step 的浏览器状态
- **双花括号 `{{...}}`（如 browser.yaml / swe.yaml）是字面量，代码不 format，保持原样发送给 LLM，不要改**
- 引号、冒号、JSON 花括号在 block scalar 内无需转义
