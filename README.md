# AgentGuiSearch

基于 [OpenManus](https://github.com/FoundationAgents/OpenManus) 深度定制的 **GUI 搜索自动化 Agent**。在保留 OpenManus 通用 Agent 框架（LLM → 工具调用 → 观察）的基础上，重点强化了浏览器 GUI 自动化能力——通过视觉模型识别屏幕元素、执行精准的点击和输入，适用于机票、火车票等网页查询与表单填写场景。当前针对国内平台优化（机票：同程 / 飞猪 / 途牛——去哪儿网页版已于 2026-12 下线机票搜索，`flight.qunar.com` 会重定向到品牌页；火车票：官方 12306；携程因反爬不作为直访平台）。2026-12-16 机票链路改走同程并重采了端到端评测，见下方评测表；"优化历程"与"已知失败模式"两节保留的是去哪儿时期的记录。

## 核心特性

- **意图引擎（配置驱动场景卡）**：一次结构化 LLM 调用把自然语言请求解析成 `IntentCard`（城市 / 日期等基准值）。**领域路由不靠分类器，而靠"模型主动选哪个工具"**——每个场景由 YAML 动态生成 `submit_flight_query` / `submit_train_query`，模型的工具选择本身就是意图分类。新增场景 = 加一份 `app/intent/domains/*.yaml`，不改代码。
- **统一校验闸（回读验证）**：卡片作为"基准"贯穿全程，每次操作后用**页面实际回读值**对卡校验（城市 / 日期 / 搜索 URL 参数），命中即注入 `✓ / ⚠️` 回执。闸统一挂在工具分发层出口，因此视觉兜底、失败路径**也自动被覆盖**。
- **视觉驾驶**（最后手段）：`click` / `type` 搞不定时，`vision_task` 把整个子任务（如"出发城市北京，到达城市上海，出发日期12月25日，然后点击搜索"）交给阿里 **GUI-Plus** 的快照版 `gui-plus-2026-02-26`，按官方电脑端协议循环执行：截图 → 返回动作和坐标 → 执行 → 看新截图自动纠偏；模型报告完成后还要回读表单（或结果页 URL）校验才算完成。2026-12-16 实测在同程表单上 3 次全部填对并搜到结果页，每次 8–9 轮、约 30 秒。
- **智能点击/输入（逐层降级）**：`click` / `type` 只需自然语言描述目标元素。`click` **两层**——① **站点/通用配方**（日期：12306 快选条 / 日历 DOM 直选；搜索按钮：直点 `<input type=submit>`，12306 因原地 AJAX 而轮询结果表、其他站以 URL 是否跳转为判据；其余走 Playwright 文字精确/包含匹配）→ ② **视觉兜底**（GUI-Plus 截图定位像素坐标）。`type` **三层**——站点配方之外，普通文本多一层 **JS 收集可见输入框 → 主 LLM 选索引 → 点中心**，再落到视觉兜底。
- **双保险防跑偏**：提示词层硬性规则（拿到价格立即 terminate、同一操作 2 次无效必须换策略、连续 2 平台进不了表单即止损）+ 代码层硬拦截（循环计数器直接拒绝、表单已填未搜索禁止跳站、空页面自动拉黑、extract 出口拦截可疑编造数据——空页面不进 LLM、异常年份标记不可信）。
- **进度便签**：城市已输入、价格已发现、站点被拦截等事实记入 `_findings`，每轮注入提示词，防止 Agent 重复劳动。
- **Web UI**：FastAPI + SSE 流式展示 Agent 的思考与工具调用过程。
- 继承 OpenManus 的多 Agent flow、MCP 工具、Docker 沙箱等能力。

## 实测数据

### 优化历程：38 步 / 50 万 token（失败）→ 7 步 / 4.3 万 token（成功）

同一条机票查询，早期版本折腾 38 步、烧掉约 50 万 token 仍拿不到结果。定位到四个根因并逐个解决后（日历必须真实鼠标事件、"+1M" 是追加列而非翻页、溢出裁剪格需直点 `td`、工具输出把整个结果页 markdownify 后按 2000 字符截断导致表格被吞），降到 **7 步 / 4.3 万 token**。

关键不在于"提示词写得更好了"，而在于把**不可靠的判据**换成了可靠的：站点只认真实鼠标事件 → 就用真实鼠标；页面回读值比"工具自称成功"可信 → 就用回读值。

### 评测用例现状（`eval/cases.yaml`，2026-12-16 同程链路重采；主 LLM token 不含 GUI-Plus 视觉调用）

| 用例 | 场景 | 最近结果 | 步数 | token | 耗时 |
|---|---|---|---|---|---|
| `near-week` | 机票·一周内（目的地不在热门城市页） | **full** | 6 | 39,701 | 41.7s |
| `next-month` | 机票·跨月 | **full** | 6 | 39,896 | 39.9s |
| `far-future` | 机票·远期（两个月后） | **full** | 6 | 39,905 | 39.9s |
| `cross-year` | 机票·跨年（显式年份） | **full** | 6 | 39,887 | 48.7s |
| `colloquial` | 机票·口语化（"看看…多少钱"） | **full** | 6 | 39,890 | 47.0s |
| `train-near` | 火车票·12306 真实表单 | **full** | 6 | 43,630 | 51.0s |

- `full` = 核心项与质量项全过；`pass` = 核心项通过但有质量项未达标。
- 6/6 full、全部 6 步：机票 5 个用例都稳定落在"进表单 → 两城一日期 → 搜索（返回里直接带价格）→ terminate"，没有一次用到视觉驾驶。对比去哪儿时期同表（最上方的"优化历程"），`near-week` 20 步 / 17.8 万 token、`cross-year` 19 步 / 17.3 万 token 的失败模式已不复现。
- `cross-year` 旧记录是豁免通过（远期未开售）；同程的价格日历长达一年多，2027-04-25 已能报出真实价格，不再依赖豁免（`allow_no_price` 仍保留，供未来日期真正未开售时使用）。
- `colloquial` 当天曾 fail：任务卡把"1月5日"按"未给年份默认今年"算成 2026-01-05（已过去），而日历选中 2027-01-05，agent 据此放弃。规则已改成"取距今最近的一次"并在 `app/intent/extractor.py` 兜底顺延，单例重跑 full。
- `train-near` 走 12306 官方余票口径（`allow_availability`，豁免价格项——官方列表只有余票状态，没有票价）。
- 步数 / token 预算是**判分阈值**，不是 Agent 的运行上限。

### 已知失败模式（如实披露）

**`near-week` 最近的失败不是"没查"，而是"判错了原因"**（qunar 时期，2026-12-16 之前的记录）：qunar 返回"暂无符合条件的机票信息"，模型据此得出"9月15日航班尚未开售"——但那次只提前 5 天，飞机票不可能没开售。真实原因是 **qunar 风控拦截**（已确认：被拦窗口内即使走完整有机路径也会返回同一文案），而其余白名单平台同时被"同程图标误点 / 途牛 WAF / 飞猪登录墙"挡住。

这暴露了一个尚未修复的提示词缺陷：**"暂无符合条件的机票信息 = 未开售"这条判据没有区分"远期"与"被限流"**，近期日期会被误判。这类"看起来合理、实际错误"的结论，比明显的失败更值得警惕。

**持续自动化查询会触发站点限流**（qunar 已确认，12306 同理）——评测用例之间需保持 `gap_seconds` 间隔，失败应先隔几分钟重跑再判定为"改坏了"。

## 设计原则：能失败，但不说谎

GUI 自动化的失败模式大多是**静默**的：点击自称成功但没生效、输入框显示对了但内部状态没变、查询提交了但结果原地加载而 URL 不变。因此本项目有三条硬约束：

1. **回读值为准，工具自述不算数**。日期唯一可靠的信号是组件内部的选中态，不是输入框显示值（`fill()` 只改显示值、不同步内部状态）。
2. **失败路径上打印假 ✓，比没有校验更有害**。因此当拿不到页面回读值时，闸只报"未能确认"，**绝不退回"想填的值"自证通过**——早期版本正是在这里把选对的日期报成"选错了"，把 Agent 推进了 6 步无效重试。
3. **查不到就如实说**。逐个平台列出障碍、零散数据标注来源与日期是否匹配，绝不为了凑答案引用来源或日期不符的数据。一个诚实披露的失败，比一个编造的成功更接近可用。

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
model = "qwen3.7-max"                                  # 主模型（决策 / 选工具 / 选元素）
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

**主循环是纯文本的**：`qwen3.7-max` 不在 `app/llm.py` 的多模态模型名单里，因此它看不到截图，每步只拿 URL / 标题 / 进度便签。像素级的定位全部外包给 `browser_use_tool.py` 内部直连的 **GUI-Plus**（模型名硬编码，走独立的 `AsyncOpenAI` 客户端）。这个划分是有意的：最贵的视觉调用只在 DOM 与文本描述都搞不定时才触发。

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
| `python eval/run_eval.py [--cases id1,id2] [--dry-run]` | 端到端评测：真实跑查询用例并自动判分出报告（见 `eval/README.md`） |
| `python run_flow.py` | 多 Agent 规划流程（PlanningFlow） |
| `python run_mcp.py` | 以 MCP 协议运行 Agent |
| `python sandbox_main.py` | Docker 沙箱版 Agent（`app/agent/sandbox_agent.py`） |

## 评测

```bash
python eval/run_eval.py                      # 全部用例
python eval/run_eval.py --cases train-near   # 指定用例
python eval/run_eval.py --dry-run            # 只打印日期渲染与 prompt，不实际执行
```

- 用例集 `eval/cases.yaml` 用**相对天数**（`date_offset_days`）表达目标日期，运行时换算绝对日期，用例永不过期。
- 判分器 `eval/judge.py` 逐项检查（答案存在 / 日期正确 / 含价格 / 首行直答 / 步数预算 / token 预算），单测在 `tests/eval/`。
- 报告写入 `eval/reports/`（已 git 忽略），JSON + Markdown 双份。

**意图卡 A/B 实验**：置 `AGENTGUI_NO_INTENT_CARD=1` 可关闭意图卡（无卡模式）。配套脚本 `eval/ab_intent.sh`、`eval/ab_aggregate.py`。干净数据下（n=1/格）开卡把 `near-week` 从 10 步 / 62,928 token 降到 7 步 / 41,094 token；`colloquial` 因建卡的固定成本（约 900 token/次）略贵 4.2%——**意图卡是"先付后省"，收益随任务复杂度增长**。

## GUI 自动化测试脚本

根目录的 `test_*.py` 是独立的 asyncio 调试脚本（非 pytest），直接运行、不消耗 LLM token：

```bash
python test_12306_form.py       # 12306 表单配方回归（城市电码 / 日期快选条 / 结果行数）
python test_ly_form.py          # 同程机票表单配方回归（入口 / 城市 / 日期 / 搜索跳转 / 结果摘要）
python test_date_dom.py         # 日历 DOM 直选配方
python test_date_picker.py      # click_element 日期选择流程
python test_simple_actions.py   # click / go_to_url 基础动作
```

`test_12306_form.py` 的定位是**站点漂移探针**：12306 改版时，不花 token 就能第一时间发现"配方失效了"，而不是等 E2E 跑不通再回头 dump DOM。

pytest 测试位于 `tests/`：

```bash
pytest tests/ --ignore=tests/sandbox   # sandbox 测试需要 Docker 环境
```

## 架构概览

```
app/intent/      意图引擎：spec（场景配置加载）· card（断言引擎）
                 extractor（动态生成 submit_<domain> 工具）· matchers（比较策略）
app/intent/domains/*.yaml   场景配置：字段 / 绑定规则 / 断言 / 执行要点
Prompt/          所有提示词与场景配置的 YAML（改提示词不用动代码，重启生效）
app/agent/       Agent 循环（base / toolcall）+ Manus 浏览器状态注入
app/tool/        GUI 自动化层：browser_use_tool.py（内核，1.5k 行）+ browser/（拆分出的
                 vision 视觉组、form_date 日期原语、form_city 城市原语、sites/kyfw12306
                 站点配方、cards 意图卡/进度便签、_common 共享
                 工具）；其余为通用工具
app/llm.py       LLM 封装（多模态 / 推理模型识别）
app/config.py    配置单例（config/config.toml）
app/flow/        多 Agent 规划流程
main.py / app.py / run_flow.py / run_mcp.py / sandbox_main.py   入口
debug_html/      调试截图 / HTML dump（已 git 忽略）
```

### 一次请求的控制流

```
main.py --prompt "…"
  └─ Manus.run()                          OpenManus 原生循环
       └─ think()   app/agent/manus.py    首轮惰性建卡 → 每轮注入浏览器状态与卡基准
            └─ BrowserUseTool.execute()   app/tool/browser_use_tool.py
                 ├─ click / type  → _click() / _type() 逐层降级 → 出口挂闸
                 ├─ vision_task   → GUI-Plus 视觉代理循环
                 └─ 标准动作       → go_to_url / extract_content / scroll / …
```

### 浏览器工具层的三档动作

- **`click`**：自然语言描述目标元素，内部两层降级——**站点/通用配方**（日期走 12306 快选条 / 日历 DOM 直选；搜索按钮直点 `submit` 元素，12306 校验隐藏电码非空后轮询结果行数、其他站验证 URL 跳转；其余元素走 Playwright 文字匹配）→ **视觉兜底**（GUI-Plus 截图 → 像素坐标）；
- **`type`**：**三层降级**——同样先试站点配方（日期、城市下拉：点开下拉直接点目标城市）→ 普通文本走 **JS 收集可见输入框 → 主 LLM 选索引 → 点中心** → **视觉兜底**（点击后回读活动输入框验证）；
- **`vision_task`**：整个子任务交给 GUI-Plus 视觉代理循环驾驶（截图 → 动作 → 再截图纠偏），处理复杂控件 / 整表单。用的是快照版 `gui-plus-2026-02-26` 和官方 computer_use 协议；单步视觉兜底与截图分析仍用基础版 `gui-plus`，两套协议的坐标都要先换算回页面像素再点击；
- **标准浏览器动作**：`go_to_url`、`click_element`、`extract_content`、滚动、下拉选择、标签页管理等。

站点知识分三层存放，各有意图：**提示词层**（`Prompt/manus.yaml` 各网站已知特征，全局风险提示）、**场景配置层**（`domains/*.yaml` 的 `execution_notes`，随卡注入、只在该场景命中时出现）、**代码层**（`app/tool/browser/` 各 mixin 中需精确时序控制的站点配方，如 `sites/kyfw12306.py`）。

## 致谢

- [OpenManus](https://github.com/FoundationAgents/OpenManus) —— 本项目的基础框架
- [browser-use](https://github.com/browser-use/browser-use)、[Playwright](https://playwright.dev/) —— 浏览器自动化
- 阿里云百炼 GUI-Plus / Qwen 视觉模型 —— 屏幕理解与坐标识别
