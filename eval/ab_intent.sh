#!/bin/bash
# 意图卡 A/B 对比测试：同一用例交替 开/关 意图卡（AGENTGUI_NO_INTENT_CARD）各跑 ROUNDS 轮，
# run_eval 自动采集步数/token，本脚本把每份报告映射到所属模式写入 TSV，跑完用 aggregate 汇总。
#
# 用法：
#   bash eval/ab_intent.sh              # 3 用例 × 2 模式 × 3 轮（约 1.5 小时）
#   ROUNDS=2 CASES="near-week" bash eval/ab_intent.sh
#
# 起飞前检查：qunar 被风控时对有效日期返回空结果，整批测试全是废数据（实测踩坑），
# 本脚本开头先探测，被拦则拒绝启动。建议配合 caffeinate 防止 Mac 中途睡眠拉长测试：
#   caffeinate -is bash eval/ab_intent.sh
#
# 汇总：
#   python eval/ab_aggregate.py <TSV文件>
set -u
cd "$(dirname "$0")/.."

ROUNDS="${ROUNDS:-3}"
CASES="${CASES:-near-week colloquial next-month}"
GAP="${GAP:-180}"

STAMP=$(date +%Y%m%d_%H%M%S)
TSV="eval/reports/ab_mapping_${STAMP}.tsv"
LOG="eval/reports/ab_intent_${STAMP}.log"
echo -e "mode\tcase\tround\treport_json" > "$TSV"
echo "[ab] 开始：cases=$CASES rounds=$ROUNDS gap=$GAP  映射: $TSV  日志: $LOG"

if [ "${SKIP_PREFLIGHT:-0}" = "1" ]; then
  echo "[ab] 跳过起飞前检查（SKIP_PREFLIGHT=1，注意深链探测对风控期会误报拦截）"
else
  echo "[ab] 起飞前检查：探测 qunar 是否放行..."
  if ! python eval/preflight_qunar.py; then
    echo "[ab] qunar 当前不可用，中止（稍后再试，或换网络后重跑）"
    exit 2
  fi
fi

total=0
for r in $(seq 1 "$ROUNDS"); do
  # 奇数轮先开卡、偶数轮先关卡：交替顺序抵消时段/限流偏差
  if [ $((r % 2)) -eq 1 ]; then ORDER="on off"; else ORDER="off on"; fi
  for c in $CASES; do
    for mode in $ORDER; do
      total=$((total + 1))
      if [ "$mode" = "off" ]; then
        export AGENTGUI_NO_INTENT_CARD=1
      else
        unset AGENTGUI_NO_INTENT_CARD
      fi
      echo "=== run $total  round $r  case $c  intent=$mode  $(date +%H:%M:%S) ==="
      python eval/run_eval.py --cases "$c" --gap 0 >> "$LOG" 2>&1 \
        || echo "[ab] 注意: run_eval 退出码非 0（用例未通过也会如此），继续"
      # 回显本运行的结果行（→ case: status 步数/token/耗时），供实时监控
      grep "^→ " "$LOG" | tail -1
      newest=$(ls -t eval/reports/run_*.json | head -1)
      echo -e "$mode\t$c\t$r\t$newest" >> "$TSV"
      sleep "$GAP"
    done
  done
done
echo "[ab] 全部完成：$total 次运行。汇总命令：python eval/ab_aggregate.py $TSV"
