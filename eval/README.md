# 端到端评测（Eval Harness）

对"查机票"核心场景做**可复现的回归评测**：固定用例集（日期 × 航线，`cases.yaml`）→ 真实跑 Manus agent → 自动判分（`judge.py`）→ 输出 JSON + Markdown 报告（`reports/`）。改提示词/工具逻辑后跑一遍，即可量化对比成功率、步数、token 成本。

## 用法

```bash
python eval/run_eval.py --dry-run            # 不联网自检：用例渲染 + 判分样例
python eval/run_eval.py --cases near-week    # 跑指定用例
python eval/run_eval.py                      # 跑全部 6 个用例（默认间隔 180s，约 20 分钟）
python eval/run_eval.py --gap 90             # 缩短用例间隔（2026-12-16 同程链路上实测可用，全程约 12 分钟）
python eval/run_eval.py --gap 300            # 自定义用例间隔（秒）
pytest tests/eval/ -q                        # 判分逻辑单元测试（无网络，可进 CI）
```

退出码：全部核心项通过 = 0，否则 = 1（可直接接 CI）。

## 用例集（cases.yaml）

目标日期用 `date_offset_days`（距运行日偏移）表达，运行时算绝对日期，**用例永不过期**：

| 用例 | 覆盖点 |
|---|---|
| `near-week` | 当月日期，日历无需翻页；目的地杭州不在同程城市面板的热门页（测拼音分页选城市） |
| `next-month` | 跨月（测日历翻页） |
| `far-future` | 两个月后（多次翻页） |
| `cross-year` | 跨年（显式年份；远期通常未开售，`allow_no_price: true`）；目的地三亚同样不在热门页 |
| `colloquial` | 口语化表达（测日期解析鲁棒性） |
| `train-near` | 火车票（12306 真实表单；站点知识在 `app/intent/domains/train.yaml`） |

## 判分标准（judge.py）

**核心三项决定通过与否**：

| 项 | 含义 |
|---|---|
| `has_answer` | terminate 给出实质答案（排除兜底文案/步数拼接） |
| `date_correct` | 目标日期（9月20日 / 09-20 / 2026-09-20 等写法归一化）出现在答案中 |
| `price_present` | 答案含具体价格（¥350 / 350元）。`allow_no_price: true` 的用例：日期正确且明确说明未开售/暂无时豁免（远期未开售，价格客观不存在） |

**质量三项用于分层**（`status: full > pass > fail`）：

| 项 | 含义 |
|---|---|
| `first_line_direct` | 第一行直接给出"目标日期 + 价格" |
| `steps_ok` | 步数 ≤ 12（用例预算可配） |
| `tokens_ok` | token ≤ 10 万 |

## 指标口径

- **步数** = agent 发起的工具调用轮数（从 memory 统计，与日常观测口径一致）
- **token** = 主 LLM 输入+输出累计（`app/llm.py` 计数器前后差值）。GUI-Plus 视觉调用走独立 client 无 usage 统计，暂未计入
- **耗时** = `agent.run()` 墙钟时间

**判分的已知盲区**：`price_present` 只看答案里有没有价格数字。查询失败、但答案里引用了搜索引擎摘要里的价格时，核心三项照样通过（2026-12-16 修复前的 `near-week` 就是这样拿到 pass 的，答案第一行写的是"未能获取精确数据"）。所以通过不等于拿到了数据，看报告时要读每个用例的最终答案全文。

## 注意

- **站点限流**：连续自动化查询会触发限流（去哪儿时期实测 30s 超时，12306 同理），用例间默认间隔 180s；评测前先停掉正在跑的 `app.py`（共享同一 IP）。机票用例 2026-12-16 起走同程，当天用 `--gap 90` 连跑两轮未触发限流
- 每个用例新建 Manus + 浏览器，用例间完全隔离；LLM 为进程级单例（token 按差值隔离）
- 浏览器 headless 等行为跟随 `config/config.toml`
- 报告落盘 `eval/reports/`（已 git 忽略），Markdown 含汇总表 + 每用例最终答案全文，便于人工复核
