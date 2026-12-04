#!/usr/bin/env bash
# 教具盒错领对换柜台 —— 一键可重跑入口。
#
# 做三件事：
#   1. 跑全部单元/CLI 测试（含旧抽签柜的 70 个老样例，确保同户规则、
#      一次性结算、claim-fact 原领奖事实入口继续可用）；
#   2. 跑柜台验收五场景（正常完整交换 / 标记被换 / 单方撤许可 /
#      月末分柜双回单 / 超时退原物 / 陌生收据盒号新对换）；
#   3. 打印关键产物位置与按交换号查询命令。
#
# 用法:
#   bash scripts/counter_demo.sh                 # 默认 var/counter-demo, artifacts/counter-demo
#   STATE_ROOT=/tmp/state OUT_DIR=/tmp/out bash scripts/counter_demo.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${PYTHON:-python3}"
STATE_ROOT="${STATE_ROOT:-var/counter-demo}"
OUT_DIR="${OUT_DIR:-artifacts/counter-demo}"

echo "== [1/3] 全量测试（旧抽签柜样例 + 柜台规则） =="
"$PY" -m unittest discover -s tests

echo
echo "== [2/3] 柜台验收五场景 =="
"$PY" -m lottery counter demo --state-root "$STATE_ROOT" --out-dir "$OUT_DIR"

echo
echo "== [3/3] 关键产物 =="
echo "验收总报告 : $ROOT/$OUT_DIR/验收报告.md"
echo "机器报告   : $ROOT/$OUT_DIR/acceptance-report.json"
echo "出入单目录 : $ROOT/$OUT_DIR/canonical/slips/"
echo "分柜时序   : $ROOT/$OUT_DIR/scheduling/whereabouts-after-one-arrival.md"
echo "超时退原物 : $ROOT/$OUT_DIR/scheduling-timeout/timeout-return.md"
echo "陌生新对换 : $ROOT/$OUT_DIR/fresh/exchange-report.md"
echo
echo "按交换号查两件前后保管人（示例）:"
echo "  $PY -m lottery counter exchange --state-dir \"$STATE_ROOT/canonical\" --exchange EX-2156-CANON"
echo "公开查询（只出招领号+受理状态）:"
echo "  $PY -m lottery counter public-query --state-dir \"$STATE_ROOT/canonical\" --public-no JL-2156-CANON"
