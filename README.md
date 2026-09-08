# AgentGuiSearch

基于 [OpenManus](https://github.com/FoundationAgents/OpenManus) 深度定制的 **GUI 搜索自动化 Agent**。在保留 OpenManus 通用 Agent 框架（LLM → 工具调用 → 观察）的基础上，重点强化了浏览器 GUI 自动化能力——通过视觉模型识别屏幕元素、执行精准的点击和输入，适用于机票、酒店等网页查询与表单填写场景。当前针对国内 OTA 平台优化（优先去哪儿，备选同程/飞猪/途牛；携程因反爬已禁用）。

## 核心特性

- **视觉驾驶**：`vision_task` 把整个子任务（如"填写机票搜索表单：出发城市北京，到达城市上海"）交给阿里 **GUI-Plus** 视觉代理循环执行：截图 → 返回动作（`CLICK`/`TYPE`/`SCROLL`/… 含像素坐标）→ 执行 → 看新截图自动纠偏，直到完成。适用于日期选择器、城市选择器等 HTML 结构无法定位的复杂控件。
- **智能点击/输入**：`click` / `type` 只需自然语言描述目标元素，内部自动路由：JS 提取页面可见可交互元素 → LLM 匹配元素索引 → Playwright 点击元素中心；日期类描述与失败场景自动回退视觉模型。
- **双保险防跑偏**：提示词层硬性规则（拿到价格立即 terminate、同一操作 2 次无效必须换策略）+ 代码层硬拦截（循环计数器直接拒绝执行、表单已填未搜索禁止跳站、空页面自动拉黑反爬站点、可疑编造数据不进最终答案）。
- **进度便签**：城市已输入、价格已发现等事实记入 `_findings`，每轮注入提示词（"当前进度（不要重复这些操作）"），防止 Agent 重复劳动。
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
model = "qwen-vl-plus"                                 # 预留（当前未使用，视觉操作由工具层直连 GUI-Plus）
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
| `python eval/run_eval.py` | 端到端评测：真实跑机票查询用例并自动判分出报告（见 `eval/README.md`） |

## GUI 自动化测试脚本

根目录的 `test_*.py` 是独立的 asyncio 调试脚本（非 pytest），直接运行：

```bash
python test_simple_actions.py   # click / go_to_url 基础动作
python test_date_picker.py      # click_element 日期选择流程
```

pytest 测试位于 `tests/`，运行：

```bash
pytest tests/
```

## 架构概览

```
app/agent/       Agent 循环（base/toolcall）+ Manus 浏览器状态注入
app/tool/        browser_use_tool.py 为核心 GUI 自动化层，其余为通用工具
app/llm.py       LLM 封装（多模态/推理模型识别）
app/config.py    配置单例（config/config.toml）
app/flow/        多 Agent 规划流程
app/prompt/      提示词接口层（内容集中在根目录 Prompt/*.yaml，经 loader 加载）
Prompt/          所有提示词 YAML（改提示词不用动代码，重启生效）
main.py / app.py / run_flow.py / run_mcp.py / sandbox_main.py   入口
debug_html/      调试截图 / HTML dump（已 git 忽略）
```

浏览器工具层（`app/tool/browser_use_tool.py`）支持三档动作：

- **`click` / `type`**：自然语言描述目标元素，内部智能路由——JS 提取元素 + LLM 匹配索引点击真实元素，定位最准；日期类描述与失败场景自动回退视觉模型；
- **`vision_task`**：整个子任务交给 GUI-Plus 视觉代理循环驾驶（截图 → 动作 → 再截图纠偏），处理复杂控件/整表单；
- **标准浏览器动作**：`go_to_url`、`click_element`、`extract_content`、滚动、下拉选择、标签页管理等。

## 致谢

- [OpenManus](https://github.com/FoundationAgents/OpenManus) —— 本项目的基础框架
- [browser-use](https://github.com/browser-use/browser-use)、[Playwright](https://playwright.dev/) —— 浏览器自动化
- 阿里云百炼 GUI-Plus / Qwen 视觉模型 —— 屏幕理解与坐标识别
