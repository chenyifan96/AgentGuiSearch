"""A/B 汇总：读取 ab_intent.sh 产出的映射 TSV + 各 run_*.json，按 模式×用例 聚合步数/token。

用法：
    python eval/ab_aggregate.py eval/reports/ab_mapping_<时间戳>.tsv [更多tsv...]
    # 支持多份 TSV（分多次跑的轮次追加合并，表头自动跳过）
"""

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_rows(tsvs):
    rows = []
    for tsv in tsvs:
        with open(tsv, encoding="utf-8") as f:
            next(f)  # 表头
            for line in f:
                mode, case, rnd, report = line.rstrip("\n").split("\t")
                data = json.loads((REPO_ROOT / report).read_text(encoding="utf-8"))
                rec = data["records"][0]
                rows.append(
                    {
                        "mode": mode,
                        "case": case,
                        "round": rnd,
                        "status": rec["verdict"]["status"],
                        "steps": rec["steps"],
                        "tokens": rec["tokens"],
                        "duration_s": rec["duration_s"],
                    }
                )
    return rows


def fmt(xs, key):
    vals = [r[key] for r in xs if r[key] is not None]
    if not vals:
        return "–"
    med = statistics.median(vals)
    return f"均值{statistics.mean(vals):.0f} / 中位{med:.0f} / 范围{min(vals)}-{max(vals)}"


def main():
    rows = load_rows([Path(p) for p in sys.argv[1:]])

    by = defaultdict(list)
    for r in rows:
        by[(r["case"], r["mode"])].append(r)

    cases = sorted({r["case"] for r in rows})
    print(f"\n# 意图卡 A/B 汇总（{len(rows)} 次运行）\n")
    print("| 用例 | 模式 | n | 状态分布 | 步数 | token |")
    print("|---|---|---|---|---|---|")
    for c in cases:
        for mode in ("off", "on"):
            xs = by.get((c, mode), [])
            if not xs:
                continue
            stat = ",".join(f"{s}:{sum(1 for r in xs if r['status'] == s)}" for s in ("full", "pass", "fail"))
            print(f"| {c} | {'开卡' if mode == 'on' else '关卡'} | {len(xs)} | {stat} | {fmt(xs, 'steps')} | {fmt(xs, 'tokens')} |")

    # 总体对比（所有用例合并）
    print("\n## 总体（全部用例合并）\n")
    for key in ("steps", "tokens", "duration_s"):
        line = []
        for mode in ("off", "on"):
            xs = [r for r in rows if r["mode"] == mode and r[key] is not None]
            if xs:
                vals = [r[key] for r in xs]
                line.append(f"{'开卡' if mode == 'on' else '关卡'}: 均值{statistics.mean(vals):.0f} 中位{statistics.median(vals):.0f}")
        if len(line) == 2:
            print(f"- {key}: " + "；".join(line))


if __name__ == "__main__":
    main()
