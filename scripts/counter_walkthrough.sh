#!/usr/bin/env bash
# 分步柜台命令实跑：bootstrap（真实三票抽签+证据包）-> 两组到桌 ->
# 正式入口执行两件对换 -> 按交换号/招领号/存根关系/原领奖事实查询 -> 打印出入单。
#
# 用法: bash scripts/counter_walkthrough.sh [STATE_DIR] [LOG_PATH]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${PYTHON:-python3}"
STATE="${1:-var/counter-walkthrough}"
LOG="${2:-artifacts/counter-walkthrough/commands.log}"
EX="EX-2156-CANON"
PUB="JL-2156-CANON"

rm -rf "$STATE"
mkdir -p "$(dirname "$LOG")"

{
  echo "# 柜台分步命令实跑日志  $(date -Iseconds)"
  echo "# cwd=$ROOT state=$STATE"
  echo

  echo '### 1) 引导：仓库已有的三票抽签（R1，三票两席）+ 两位真实正选的原领奖事实'
  echo "\$ python3 -m lottery counter bootstrap --state-dir $STATE --kind canonical"
  "$PY" -m lottery counter bootstrap --state-dir "$STATE" --kind canonical
  echo

  echo '### 2) 两组同意（bootstrap 已登记双方同意）并在约定时间到复核桌 RT-1'
  echo "\$ counter arrive P-ZHENG-A (正选甲组/甲)"
  "$PY" -m lottery counter arrive --state-dir "$STATE" --exchange-id "$EX" \
    --party P-ZHENG-A --at 2026-12-04T10:00:00 --venue "复核桌 RT-1"
  echo "\$ counter arrive P-ZHENG-B (正选乙组/乙)"
  "$PY" -m lottery counter arrive --state-dir "$STATE" --exchange-id "$EX" \
    --party P-ZHENG-B --at 2026-12-04T10:00:00 --venue "复核桌 RT-1"
  echo

  echo '### 3) 正式入口执行完整对换：逐件出不重复收领号'
  echo "\$ counter execute $EX"
  "$PY" -m lottery counter execute --state-dir "$STATE" --exchange-id "$EX" \
    --at 2026-12-04T10:15:00 --venue "复核桌 RT-1" \
    --collection BH-2156-01=SL-WALK-BOX01 \
    --collection BH-2156-02=SL-WALK-BOX02
  echo

  echo '### 4) 按交换号查两件前后分别由谁保管'
  echo "\$ counter exchange --exchange-id $EX"
  "$PY" -m lottery counter exchange --state-dir "$STATE" --exchange-id "$EX"
  echo

  echo '### 5) 公开查询：只出不连个人的招领号与受理状态'
  echo "\$ counter public-query --public-no $PUB"
  "$PY" -m lottery counter public-query --state-dir "$STATE" --public-no "$PUB"
  echo

  echo '### 6) 回看同一领件 R1:T2 的老存根与原经手人更正联（使用关系保留）'
  echo "\$ counter document-tree --claim-ref R1:T2"
  "$PY" -m lottery counter document-tree --state-dir "$STATE" --claim-ref R1:T2
  echo

  echo '### 7) 柜台登记的原领奖事实 + 旧抽签柜直接查原领奖事实入口（同一签领账）'
  echo "\$ counter claim-fact --claim-ref R1:T2"
  "$PY" -m lottery counter claim-fact --state-dir "$STATE" --claim-ref R1:T2
  echo "\$ python3 -m lottery claim-fact --ledger $STATE/lottery_claims.json --round R1 --ticket T2"
  "$PY" -m lottery claim-fact --ledger "$STATE/lottery_claims.json" --round R1 --ticket T2
  echo

  echo '### 8) 重写并打印两件实物的出入单'
  "$PY" -m lottery counter slips --state-dir "$STATE" >/dev/null
  echo "----- chudan-BH-2156-01.txt -----"
  cat "$STATE/slips/chudan-BH-2156-01.txt"
  echo "----- chudan-BH-2156-02.txt -----"
  cat "$STATE/slips/chudan-BH-2156-02.txt"
  echo
  echo "DONE"
} 2>&1 | tee "$LOG"
