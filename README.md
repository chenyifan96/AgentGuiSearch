# AgentGuiSearch

基于 [OpenManus](https://github.com/FoundationAgents/OpenManus) 深度定制的 **GUI 搜索自动化 Agent**。在保留 OpenManus 通用 Agent 框架（LLM → 工具调用 → 观察）的基础上，重点强化了浏览器 GUI 自动化能力——通过视觉模型识别屏幕元素、执行精准的点击和输入，适用于机票、酒店等网页查询与表单填写场景。

## 核心特性

- **视觉操作**：`vision_click` / `vision_type` 截取当前页面截图，交由阿里 **GUI-Plus** 视觉模型解析目标元素坐标（JSON），再通过 Playwright 执行点击/输入。适用于日期选择器等 HTML 结构无法定位的复杂控件。
- **智能定位**：`smart_click` / `smart_input` 通过 JS 提取页面可见可交互元素，让 LLM 匹配目标元素索引后精准点击/输入，失败时自动回退到视觉模式。
- **视觉模型自动切换**：Agent 检测到浏览器截图出现在消息历史中时，自动把 LLM 切换为视觉模型（`[llm.vision]`，默认 `qwen-vl-plus`），浏览器活动结束后恢复快速模型。
- **防死循环保护**：相同动作在同一 URL 重复执行、或反复访问同一 URL 会被自动拦截，避免 Agent 陷入无效循环。
- **Web UI**：FastAPI + SSE 流式展示 Agent 的思考与工具调用过程。
- 继承 OpenManus 的多 Agent flow、MCP 工具、Docker 沙箱等能力。

## 安装

需要 Python 3.12。以下任选一种方式：

```bash
# 方式一：uv（推荐，更快）
uv venv --python 3.12
source .venv/bin/activate
uv pip install -r requirements.txt

# 方式二：conda / pip
conda create -n agent_gui_search python=3.12
conda activate agent_gui_search
pip install -r requirements.txt
```

浏览器自动化依赖 Playwright（如尚未安装浏览器内核）：

```bash
playwright install
```

## 配置

1. 复制示例配置：

```bash
cp config/config.example.toml config/config.toml
```

2. 编辑 `config/config.toml`。API key 可在文件里填写，也可省略后通过环境变量 `DASHSCOPE_API_KEY` 提供（推荐，`config.toml` 已被 git 忽略）：

```toml
[llm]
model = "qwen3.7-max"                                  # 主模型（支持 function calling）
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
max_tokens = 8192
temperature = 0.0

[llm.vision]
model = "qwen-vl-plus"                                 # 视觉模型（浏览器截图理解）
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
max_tokens = 8192
temperature = 0.0

[browser]
headless = false
```

其他可配置项：`[browser]`（headless、代理、CDP/wss 连接）、`[search]`（搜索引擎，默认 baidu）、`[mcp]`、`[runflow]`、`[sandbox]`、`[daytona]`。完整示例见 `config/config.example.toml`。

## 快速开始

**命令行 Agent**：

```bash
python main.py [--prompt "帮我查询明天上海到北京的航班"]
```

**Web UI**（自动打开 http://localhost:5172，SSE 实时展示思考/工具调用）：

```bash
python app.py
```

**其他入口**：

| 命令 | 说明 |
|---|---|
| `python run_flow.py` | 多 Agent 规划流程（PlanningFlow） |
| `python run_mcp.py` | 以 MCP 协议运行 Agent |
| `python sandbox_main.py` | Docker 沙箱版 Agent（`app/agent/sandbox_agent.py`） |

## GUI 自动化测试脚本

根目录的 `test_*.py` 是独立的 asyncio 脚本（非 pytest），直接运行，示例了 `BrowserUseTool` 各动作在携程机票页的用法：

```bash
python test_vision_mode.py    # 纯视觉模式（vision_click / vision_type）
python test_smart_mode.py     # 智能模式（smart_input + vision_click 组合）
python test_direct_click.py   # 直接坐标点击
python test_date_picker.py    # 日期选择器专项
```

pytest 测试位于 `tests/`，运行：

```bash
pytest tests/
```

## 架构概览

```
app/agent/       Agent 循环（base/toolcall）+ Manus 视觉切换逻辑
app/tool/        browser_use_tool.py 为核心 GUI 自动化层，其余为通用工具
app/llm.py       LLM 封装（多模态/推理模型识别）
app/config.py    配置单例（config/config.toml）
app/flow/        多 Agent 规划流程
app/prompt/      系统提示词
main.py / app.py / run_flow.py / run_mcp.py / sandbox_main.py   入口
debug_html/      调试截图 / HTML dump（已 git 忽略）
```

浏览器工具层（`app/tool/browser_use_tool.py`）支持三档动作：

- **smart**（`smart_click`/`smart_input`）：HTML 元素提取 + LLM 匹配索引，定位最准；
- **vision**（`vision_click`/`vision_type`）：截图 + GUI-Plus 视觉模型坐标，处理复杂控件；
- **标准浏览器动作**：`go_to_url`、`click_element`、`extract_content`、滚动、下拉选择、标签页管理等。

## 致谢

- [OpenManus](https://github.com/FoundationAgents/OpenManus) —— 本项目的基础框架
- [browser-use](https://github.com/browser-use/browser-use)、[Playwright](https://playwright.dev/) —— 浏览器自动化
- 阿里云百炼 GUI-Plus / Qwen 视觉模型 —— 屏幕理解与坐标识别
