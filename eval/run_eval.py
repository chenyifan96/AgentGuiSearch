"""端到端评测运行器：逐用例启动 Manus agent 跑真实查询，自动判分并输出报告。

用法：
    python eval/run_eval.py                          # 跑全部用例（用例间隔防限流）
    python eval/run_eval.py --cases near-week,cross-year
    python eval/run_eval.py --gap 300                # 自定义用例间隔（秒）
    python eval/run_eval.py --dry-run                # 不联网：校验用例渲染 + 判分自检

输出：eval/reports/run_<时间戳>.{json,md}。判分标准见 judge.py。

注意：
- 单用例约 1-3 分钟；qunar 对连续自动化查询限流，全量跑完约 20 分钟；
- 每个用例新建 Manus + 浏览器（用例间完全隔离），LLM 为进程级单例，
  token 用计数器前后差值计量（主 LLM 输入+输出；GUI-Plus 视觉调用走独立
  client 无 usage 统计，暂未计入）；
- 浏览器 headless 等行为跟随 config/config.toml。
"""

import argparse
import asyncio
import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parent
for _p in (str(REPO_ROOT), str(EVAL_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import yaml  # noqa: E402

from judge import judge_case  # noqa: E402

CASES_FILE = EVAL_DIR / "cases.yaml"
REPORTS_DIR = EVAL_DIR / "reports"


def load_cases(path: Path = CASES_FILE) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def render_prompt(case: dict, target: date, today: date) -> str:
    """渲染用例 prompt：默认模板 + explicit_year 规则，或用例自带 prompt_template。"""
    # 跨年日期必须显式给年份（agent 对无年份日期默认按当年推断，会得到过去日期）
    explicit = case.get("explicit_year", target.year != today.year)
    date_cn = f"{target.month}月{target.day}日"
    date_full = f"{target.year}年{target.month}月{target.day}日"
    tpl = case.get("prompt_template") or "查询{date}{dep}到{arr}的机票"
    return tpl.format(
        date=date_full if explicit else date_cn,
        date_cn=date_cn,
        date_full=date_full,
        dep=case["dep"],
        arr=case["arr"],
    )


async def run_case(case: dict, defaults: dict) -> dict:
    """跑单个用例：新建 agent → 真实查询 → 采集指标 → 判分。"""
    from app.agent.manus import Manus
    from app.llm import LLM

    today = date.today()
    target = today + timedelta(days=int(case["date_offset_days"]))
    prompt = render_prompt(case, target, today)

    record = {
        "id": case["id"],
        "description": case.get("description", ""),
        "prompt": prompt,
        "target_date": target.isoformat(),
        "target_month": target.month,
        "target_day": target.day,
        "answer": "",
        "steps": None,
        "tokens": None,
        "duration_s": None,
        "terminated": False,
        "error": "",
    }

    try:
        agent = await Manus.create()
    except Exception as e:  # noqa: BLE001 评测需记录任何失败而不是中断
        record["error"] = f"create failed: {type(e).__name__}: {e}"
        record["verdict"] = judge_case(target.month, target.day, "")
        return record

    llm = LLM()  # 进程级单例：取前后差值得到本用例增量
    tokens_before = llm.total_input_tokens + llm.total_completion_tokens

    t0 = time.monotonic()
    try:
        answer = await agent.run(prompt)
        record["answer"] = (answer or "").strip()
    except Exception as e:  # noqa: BLE001
        record["error"] = f"{type(e).__name__}: {e}"
    finally:
        record["duration_s"] = round(time.monotonic() - t0, 1)
        # 步数 = agent 发起的工具调用轮数（与日常观测口径一致）
        record["steps"] = sum(
            1 for m in agent.memory.messages if m.role == "assistant" and m.tool_calls
        )
        record["terminated"] = any(
            tc.function and tc.function.name == "terminate"
            for m in agent.memory.messages
            if m.tool_calls
            for tc in m.tool_calls
        )
        record["tokens"] = (
            llm.total_input_tokens + llm.total_completion_tokens - tokens_before
        )
        try:
            await agent.cleanup()
        except Exception as e:
            print(f"[eval] agent cleanup 失败: {e}")

    record["verdict"] = judge_case(
        target.month,
        target.day,
        record["answer"],
        steps=record["steps"],
        tokens=record["tokens"],
        max_steps=int(case.get("max_steps", defaults.get("max_steps", 12))),
        max_tokens=int(case.get("max_tokens", defaults.get("max_tokens", 100000))),
        allow_no_price=bool(case.get("allow_no_price", False)),
        allow_availability=bool(case.get("allow_availability", False)),
    )
    return record


def _mark(v) -> str:
    return "✓" if v else ("✗" if v is False else "–")


def render_report(records: list, meta: dict) -> str:
    passed = sum(1 for r in records if r["verdict"]["passed"])
    full = sum(1 for r in records if r["verdict"]["status"] == "full")
    lines = [
        "# AgentGuiSearch 端到端评测报告",
        "",
        f"- 时间：{meta.get('timestamp', '')}　模型：{meta.get('model', '')}",
        f"- 结果：通过 {passed}/{len(records)}，其中 full（核心+质量项全过）{full} 个",
        "",
        "| 用例 | 状态 | 目标日期 | 日期 | 价格 | 首行直答 | 步数 | token | 耗时s |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in records:
        c = r["verdict"]["checks"]
        lines.append(
            f"| {r['id']} | {r['verdict']['status']} | {r['target_date']} "
            f"| {_mark(c['date_correct'])} | {_mark(c['price_present'])} "
            f"| {_mark(c['first_line_direct'])} "
            f"| {r['steps']}{_mark(c['steps_ok'])} "
            f"| {r['tokens']}{_mark(c['tokens_ok'])} | {r['duration_s']} |"
        )
    lines.append("")
    for r in records:
        v = r["verdict"]
        lines += [
            f"## {r['id']} — {v['status']}",
            "",
            f"- prompt：{r['prompt']}",
            f"- 步数 {r['steps']}　token {r['tokens']}"
            "（主 LLM 输入+输出，不含 GUI-Plus 视觉调用）"
            f"　耗时 {r['duration_s']}s",
        ]
        if v["fail_reasons"]:
            lines.append(f"- 失败项：{', '.join(v['fail_reasons'])}")
        if v.get("no_data"):
            lines.append("- 判定说明：目标日期未开售，按 allow_no_price 规则豁免价格项")
        if v.get("avail"):
            lines.append(
                "- 判定说明：火车票按 12306 余票口径判分（allow_availability 豁免价格项）"
            )
        if r["error"]:
            lines.append(f"- 异常：{r['error']}")
        lines += ["", "最终答案：", "", "```", r["answer"] or "（空）", "```", ""]
    return "\n".join(lines)


def write_reports(records: list, meta: dict) -> None:
    REPORTS_DIR.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    json_path = REPORTS_DIR / f"run_{stamp}.json"
    md_path = REPORTS_DIR / f"run_{stamp}.md"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "records": records}, f, ensure_ascii=False, indent=2)
    md_path.write_text(render_report(records, meta), encoding="utf-8")
    print(f"\n报告已写入: {md_path}\n          {json_path}")


def dry_run(cases: list) -> int:
    """不联网自检：渲染 prompt、校验日期计算，并用样例答案跑一遍判分。"""
    today = date.today()
    print(f"今天: {today}，共 {len(cases)} 个用例：")
    for c in cases:
        target = today + timedelta(days=int(c["date_offset_days"]))
        print(f"  - {c['id']}: 目标 {target.isoformat()} →「{render_prompt(c, target, today)}」")

    good = (
        "9月20日（周日）北京→杭州 最低价 ¥350（来源：去哪儿网价格日历）。\n"
        "前后参考：9月19日 ¥380，9月21日 ¥360。"
    )
    v1 = judge_case(9, 20, good, steps=8, tokens=45805)
    v2 = judge_case(10, 1, good, steps=8, tokens=45805)  # 目标日期在答案中不存在
    v3 = judge_case(9, 20, "页面有价格信息，请自行查看。", steps=20, tokens=200000)
    print(f"判分自检: 好答案={v1['status']} 日期错误={v2['status']} 空话超支={v3['status']}")
    ok = v1["status"] == "full" and v2["status"] == "fail" and v3["status"] == "fail"
    print(f"dry-run 校验{'通过' if ok else '失败'}")
    return 0 if ok else 1


async def amain(args) -> int:
    data = load_cases()
    defaults = data.get("defaults", {})
    cases = data["cases"]

    if args.cases:
        wanted = {c.strip() for c in args.cases.split(",") if c.strip()}
        unknown = wanted - {c["id"] for c in cases}
        if unknown:
            print(f"未知用例: {sorted(unknown)}，可选: {[c['id'] for c in cases]}")
            return 2
        cases = [c for c in cases if c["id"] in wanted]

    if args.dry_run:
        return dry_run(cases)

    from app.llm import LLM  # 真实运行才加载 app（dry-run 无需 config）

    meta = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "model": LLM().model,
    }
    records = []
    try:
        gap = args.gap if args.gap is not None else int(defaults.get("gap_seconds", 180))
        for i, case in enumerate(cases):
            print(
                f"\n===== [{i + 1}/{len(cases)}] {case['id']}: "
                f"{case.get('description', '')} ====="
            )
            rec = await run_case(case, defaults)
            records.append(rec)
            v = rec["verdict"]
            print(
                f"→ {case['id']}: {v['status']}  步数={rec['steps']} "
                f"token={rec['tokens']} 耗时={rec['duration_s']}s"
            )
            if v["fail_reasons"]:
                print(f"  失败项: {v['fail_reasons']}")
            if rec["error"]:
                print(f"  异常: {rec['error']}")
            if i < len(cases) - 1 and gap > 0:
                print(f"（等待 {gap}s 防限流，Ctrl-C 可中断并输出已完成部分的报告）")
                await asyncio.sleep(gap)
    except KeyboardInterrupt:
        print("\n[eval] 已中断，输出已完成用例的报告")
    finally:
        if records:
            write_reports(records, meta)

    if not records:
        return 1
    return 0 if all(r["verdict"]["passed"] for r in records) else 1


def main():
    parser = argparse.ArgumentParser(description="AgentGuiSearch 端到端评测")
    parser.add_argument("--cases", type=str, help="逗号分隔的用例 id，默认全部")
    parser.add_argument("--gap", type=int, help="用例间隔秒数（默认取 cases.yaml）")
    parser.add_argument(
        "--dry-run", action="store_true", help="不联网：校验用例渲染与判分自检"
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(amain(args)))


if __name__ == "__main__":
    main()
