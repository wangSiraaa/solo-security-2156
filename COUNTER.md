# 教具盒错领对换柜台（box-swap counter）

社区模型赛散场后，两个正选组互相拿错了对方的教具盒；柜员抄错的盒号已有
原经手人签过更正联，奖品/教具仍归各自原领件人。本目录在既有**三票抽签**
（`python3 -m lottery baseline`，T1/T2/T3、两席、同户至多一席）之上，
新增一条可重跑、可查询、留痕的“核对 → 更正坐实 → 同意 → 交收 → 出入单”
柜台链路。全部只用 Python 标准库。

## 1. 证据模型与硬性闸门

|  Brief 要求 | 实现位置 | 强制规则 |
| --- | --- | --- |
| 两笔实际交手 + 老存根 + 仍有效更正联 + 包装内实体标记，认定同两组互领 | `box_counter.CounterDesk.evaluate_case` | 两边证据全部通过且权属**交叉**对应才判 `VERIFIED` |
| 盒面同名不能成单 | 同上（`surface_name` 不参与任何判定；`test_surface_name_is_never_evidence`） | 盒面名称仅展示 |
| 单边看起来没错不能成单 | `evaluate_case` 的 `two_sides_present` / 双边 `side_ok` / `cross_ownership` | 任一边缺证即 `INSUFFICIENT` |
| 更正仍在等核不能成单 | `confirm_correction` 把 `PENDING → CONFIRMED`；判定要求 `correction_confirmed` | `PENDING/REJECTED` 一律拦截 |
| 更正联必须是原经手人签署、绑定同一存根同一领件 | `signed_correction_doc` / `_intake_correction` | 签名域含 correction/stub/claim/handler/盒号/时间；handler 必须等于原存根经手人；`stub_id`+`stub_hash` 绑定原件 |
| 保留原件及更正的使用关系 | `document_tree`；存根 `correction_ids`、更正 `stub_id/stub_hash` | 原存根内容哈希不含后追加的关系字段，始终可复验 |
| 已交实物只算一次、原交货不增加 | 抽签签领账 `DrawService.claim`（每 `round:ticket` 一次、同户一次）+ 柜台 `ClaimFact.delivery_count=1` | 录入外部存根/更正不产生任何结算；重复交还同盒 `DuplicateCollection` |
| 同户规则、直接查原领奖事实入口继续可用 | `service.py` 持久签领账 + `lottery claim-fact`；原 70 测试不动 | 全量 101 测试通过 |
| 换领台核凭据/同意/交收安排，正式入口交还两件，逐件出不重复收领号 | `arrange_exchange` / `record_consent` / `execute_exchange` / `handover_item` | 执行时**重新**核验活证据与双方最新同意；每件一个 `SL-` 号，同盒二次交还拒绝 |
| 标记被换、原同意照旧也不能启动 | `tamper_mark` + 执行前 `refresh_case` 标记哈希闸门 | `ExchangeBlocked`，零收领号、零移动 |
| 恢复核对记录后只撤一方许可，保留两件去处 | `record_consent(..., False)`；`custody_snapshot` 前后一致 | 同意动作不改保管链；缺一方同意即拦截 |
| 公开查询只出不连个人的招领号 + 受理状态 | `public_query` 返回恰好两个键 `招领号/受理状态` | 测试断言键集合与无 ID/盒号/姓名泄漏 |
| 月末甲白天东台、乙当晚西台；一桌 or 两台分存 | `MODE_TABLE` / `MODE_SPLIT`；`deposit_box` + 东/西台各一个封存位 | 选**两台分开接存 + 双回单继续交割**服务并完整演示 |
| 只到一方时两件在哪、谁等待 | `whereabouts` | 产出 `whereabouts-after-one-arrival.md/json` |
| 双方实际领回 | `execute_exchange` 分柜模式从封存位交付法定原领件人 | 报告 `custody_before/after_exchange` |
| 超时限确保原物可退 | `check_deadline` + `timeout_return_originals` | `EXPIRED → EXPIRED_REFUNDED`，两盒按权属退回并出退回收领号、释放封存位 |
| 只收到一个错领盒不算完整交换 | 分柜就绪闸门要求两件 deposit；单件 handover 仅 `PARTIAL` | `ExchangeNotReady` / `PARTIAL` |
| 定稿干净工作树复验老存根+更正联，再换陌生收据盒号 | Git worktree `worktrees/final` + `counter scenario fresh` | 见 §6 |

## 2. 一键重跑

```bash
bash scripts/counter_demo.sh
# 等价于：
python3 -m unittest discover -s tests          # 101 tests（含旧 70 样例）
python3 -m lottery counter demo \
  --state-root var/counter-demo \
  --out-dir artifacts/counter-demo
```

`counter demo` 顺序运行五个隔离场景，全部断言通过时退出码 0，并写出：

- `artifacts/counter-demo/acceptance-report.json`、`验收报告.md`（63 条场景断言）
- `<场景>/exchange-report.json|.md`：按交换号的两件前后保管人
- `<场景>/slips/chudan-<盒号>.txt|.json`：两件实物出入单
- `scheduling/whereabouts-after-one-arrival.(md|json)`：只到一方时的位置与等待方
- `scheduling-timeout/timeout-return.md`：超时退原物
- `fresh/fresh-ids.json`：陌生一对收据与盒号

分步、带真实命令回显的实跑日志：

```bash
bash scripts/counter_walkthrough.sh \
  var/counter-walkthrough artifacts/counter-walkthrough/commands.log
```

## 3. 普通小例（两笔更正坐实 → 两组同意到柜 → 一次完整交换）

固定编号（场景构建器中写死，保证文档与日志可复现）：

- 三票抽签 `R1`：`T1/H1`、`T2/H2`、`T3/H3`，escrow 基线，开奖 `['T2','T3']`
  （与 `python3 -m lottery baseline` 同一小例）。两位真实正选：
  甲 `P-ZHENG-A` ← `R1:T2`（H2，领件收据见签领账），乙 `P-ZHENG-B` ← `R1:T3`（H3）。
- 原盒与实体标记：`BH-2156-01`（甲的原盒，标记 `MK-2156-A-INNER-ALPHA`）、
  `BH-2156-02`（乙的原盒，标记 `MK-2156-B-INNER-BETA`）。
- 错领事实：甲实际拿走 `BH-2156-02`，乙实际拿走 `BH-2156-01`。
- 老存根（柜员抄错，原件保留）：`STUB-2156-A` 误写 `BH-2156-09`；
  `STUB-2156-B` 误写 `BH-2156-00`；经手人 `HANDLER-LAOCHEN-07`。
- 更正联（同一 intake 入口递交、原经手人签名、核对岗坐实）：
  `CORR-2156-A` → `BH-2156-02`；`CORR-2156-B` → `BH-2156-01`。
- 核对案 `CASE-2156-CANON` → `VERIFIED`；交换号 `EX-2156-CANON`；
  公开招领号 `JL-2156-CANON`。

实跑结果（`artifacts/counter-demo/canonical/exchange-report.json`）：

| 盒号 | 承诺归还人（现持有错盒） | 法定原领件人（交换后保管） | 收领号 | 交换前 → 交换后 |
| --- | --- | --- | --- | --- |
| `BH-2156-01` | 正选乙组（乙） | 正选甲组（甲） | `SL-2156-BOX-01` | 正选乙组（乙） → 正选甲组（甲）（原领件人） |
| `BH-2156-02` | 正选甲组（甲） | 正选乙组（乙） | `SL-2156-BOX-02` | 正选甲组（甲） → 正选乙组（乙）（原领件人） |

分步命令（完整回显见 `artifacts/counter-walkthrough/commands.log`）：

```bash
# 引导：跑三票抽签、签发两位正选的原领件收据、登记盒/标记/交手、
# 经同一入口录入两份老存根与两份签名更正联并由核对岗坐实、立案、安排、登记同意
python3 -m lottery counter bootstrap --state-dir var/counter-walkthrough --kind canonical

# 两组到复核桌 RT-1
python3 -m lottery counter arrive --state-dir var/counter-walkthrough \
  --exchange-id EX-2156-CANON --party P-ZHENG-A --at 2026-12-04T10:00:00 --venue 复核桌 RT-1
python3 -m lottery counter arrive --state-dir var/counter-walkthrough \
  --exchange-id EX-2156-CANON --party P-ZHENG-B --at 2026-12-04T10:00:00 --venue 复核桌 RT-1

# 执行完整对换（执行时重验标记/更正/同意/到桌；逐件出号）
python3 -m lottery counter execute --state-dir var/counter-walkthrough \
  --exchange-id EX-2156-CANON --at 2026-12-04T10:15:00 --venue 复核桌 RT-1 \
  --collection BH-2156-01=SL-WALK-BOX01 --collection BH-2156-02=SL-WALK-BOX02

# 按交换号查前后保管人；公开查询只出招领号+状态
python3 -m lottery counter exchange      --state-dir var/counter-walkthrough --exchange-id EX-2156-CANON
python3 -m lottery counter public-query --state-dir var/counter-walkthrough --public-no JL-2156-CANON

# 回看同一领件 R1:T2 的老存根与更正联使用关系；两种入口查原领奖事实
python3 -m lottery counter document-tree --state-dir var/counter-walkthrough --claim-ref R1:T2
python3 -m lottery counter claim-fact   --state-dir var/counter-walkthrough --claim-ref R1:T2
python3 -m lottery claim-fact --ledger var/counter-walkthrough/lottery_claims.json --round R1 --ticket T2
```

`document-tree` 显示：原存根 `STUB-2156-A` 原样保留（`doc_hash` 可复算），
其 `correction_ids=["CORR-2156-A"]`；更正联带 `stub_id=STUB-2156-A` 与
`stub_hash=<原件哈希>`，状态 `CONFIRMED`。抽签签领账中 `R1:T2`、`R1:T3`
各只有一条结算（`settlements == 2`），录入存根/更正后仍是 2 —— **原交货没有
增加，已交实物只算一次**。

## 4. 三类反向控制（均有测试与产物）

1. **换掉一方盒内标记，原同意照旧**：`counter scenario negatives`
   （`artifacts/counter-demo/negatives/negatives-report.json`）中对
   `BH-2156-02` 调 `tamper-mark` 后执行，被拒原因：
   `盒 BH-2156-02 内实体标记与包装封存哈希不一致（标记被换）`；
   未产生任何收领号、保管链零移动。
2. **恢复原核对记录，只撤一方许可**：恢复标记并 `recheck` 回到 `VERIFIED`；
   `consent --party P-ZHENG-B --withdraw` 后执行被拒：
   `组别 P-ZHENG-B 已撤回/拒绝本次对换许可`；撤许可前后
   `custody_snapshot` 完全一致（`BH-2156-01→正选乙组`、`BH-2156-02→正选甲组`）。
3. 乙组重新 `--agree` 后执行成功 → `COMPLETED`，证明闸门可逆且记录完整。

更细的矩阵（PENDING 更正、伪造签名、单边、非交叉权属、盒面同名、重复收领号、
事件链篡改）见 `tests/test_counter.py`（22 个用例）与
`tests/test_counter_cli.py`（6 个 subprocess 用例，含从零 JSON 单据走完整
原子命令链）。

手工演练控制命令：

```bash
python3 -m lottery counter tamper-mark  --state-dir D --box BH-2156-02 --mark FORGED
python3 -m lottery counter recheck      --state-dir D --case-id CASE-2156-CANON
python3 -m lottery counter restore-mark --state-dir D --box BH-2156-02 --original-mark MK-2156-B-INNER-BETA
python3 -m lottery counter consent      --state-dir D --exchange-id EX-2156-CANON --party P-ZHENG-B --withdraw --at 2026-12-04T10:20:00
```

## 5. 月末排班：选定“两台分开接存 + 双回单继续交割”

时间线（固定时钟，`counter scenario scheduling`）：

| 时刻 | 事件 | 两件位置 / 等待 |
| --- | --- | --- |
| `12-04 12:10` | 甲白天到**东台**，把她手中乙的原盒 `BX-XI-02` 封入 `EAST-SEAL-1`（东台唯一封存位），回单 `RR-SCH-EAST-1` | `BX-XI-02`→东台封存位；`BX-DONG-01` 仍在乙手中 |
| `12:30` 查询 | `whereabouts` | 仅 1/2 封存、双回单未齐；**乙还需当晚到西台交存 `BX-DONG-01`**；此时 `execute` 被 `ExchangeNotReady`（只收到一个错领盒不算完整交换）；向东台第二件封存触发 `SlotOccupied`（每处仅一个位置） |
| `12-04 20:40` | 乙当晚到**西台**，把甲的原盒 `BX-DONG-01` 封入 `WEST-SEAL-1`，回单 `RR-SCH-WEST-1` | 双回单齐备 |
| `12-05 09:40` | 次日共同空闲小段、唯一复核桌 `RT-1`，凭双回单继续交割 | `BX-DONG-01` 西台→甲（`SL-SCH-DONG-01`）；`BX-XI-02` 东台→乙（`SL-SCH-XI-02`）；双方实际领回，`COMPLETED` |

产物：`artifacts/counter-demo/scheduling/whereabouts-after-one-arrival.md`、
`whereabouts-dual-receipts.md`、`exchange-report.md` 与两份出入单。

**超时限原物可退**（`counter scenario scheduling-timeout`）：约定时限
`2026-12-05T12:00`，`13:00` `deadline-check` → `EXPIRED`；
`timeout-return` 把两盒按核对确认的权属分别退回甲（`BX-DONG-01`）、乙
（`BX-XI-02`），各出退回收领号、释放两个封存位 → `EXPIRED_REFUNDED`
（见 `scheduling-timeout/timeout-return.md`）。另可用
`counter refund-deposit --receipt-no RR-...` 凭回单把封存盒原封退回交存人。

## 6. Git 工作树与定稿复验

仓库按任务要求组织（`git worktree list`）：

- `worktrees/old-counter`（分支 `old-counter`，检出初始提交 `8ea38f1`）：
  **专为旧柜台检出的对照工作树**；在其中跑原 70 测试与 baseline/duplicate-claim，
  日志 `artifacts/old-counter-control.log`（70 OK，开奖 `['T2','T3']`，
  重复领取 `refused`）。
- 本机待交分支 `pending-delivery`：先合入 `draw-counter-fix`
  （持久签领账 + `claim-fact` 直接查原领奖事实入口，提交 `27f0f39`，合并 `f67e02a`），
  再合入 `feature/box-swap`（本柜台全部实现）。
- `worktrees/final`（分支 `pending-delivery` 的**干净定稿工作树**）：
  在其中复跑全量测试、对同一领件复验老存根+更正联，并用一对**陌生收据与盒号**
  （`R-FRESH` 新抽签收据、`BH-FRESH-7701/7702`、`STUB-FRESH-9001/9002`、
  `CORR-FRESH-9001/9002`、`EX-FRESH-77`、`JL-FRESH-77`、
  `SL-FRESH-7701/7702`）完成实物对换；产物在
  `artifacts/final-recheck/` 与 `artifacts/final-fresh/`，运行日志
  `artifacts/final-worktree-run.log`。

## 7. 命令速查

```bash
python3 -m lottery counter demo                     # 全场景验收（退出码即结果）
python3 -m lottery counter scenario <name> \
  --state-dir D --out-dir O                         # canonical|negatives|scheduling|scheduling-timeout|fresh
python3 -m lottery counter bootstrap --state-dir D --kind canonical|scheduling
python3 -m lottery counter intake   --state-dir D --file doc.json   # 老存根/更正联同一入口
python3 -m lottery counter confirm   --state-dir D --correction-id C
python3 -m lottery counter create-case --state-dir D --case-id K --sides-file sides.json
python3 -m lottery counter recheck   --state-dir D --case-id K
python3 -m lottery counter arrange  --state-dir D --exchange-id E --case-id K \
  --mode same_table|split_counters [--deadline ISO] [--public-no JL-...]
python3 -m lottery counter consent  --state-dir D --exchange-id E --party P --agree|--withdraw
python3 -m lottery counter arrive   --state-dir D --exchange-id E --party P --at ISO
python3 -m lottery counter deposit  --state-dir D --exchange-id E --party P --box B \
  --counter EAST|WEST --at ISO [--receipt-no RR-...]
python3 -m lottery counter execute  --state-dir D --exchange-id E --at ISO \
  [--collection BOX=SL ...]
python3 -m lottery counter handover --state-dir D --exchange-id E --box B --at ISO
python3 -m lottery counter deadline-check --state-dir D --exchange-id E --now ISO
python3 -m lottery counter timeout-return --state-dir D --exchange-id E --at ISO
python3 -m lottery counter refund-deposit --state-dir D --exchange-id E --receipt-no RR --at ISO
python3 -m lottery counter exchange      --state-dir D --exchange-id E   # 按交换号查前后保管
python3 -m lottery counter whereabouts     --state-dir D --exchange-id E [--now ISO]
python3 -m lottery counter item           --state-dir D --collection-no SL
python3 -m lottery counter public-query    --state-dir D --public-no JL   # 仅招领号+状态
python3 -m lottery counter document-tree --state-dir D --claim-ref R:T
python3 -m lottery counter claim-fact     --state-dir D --claim-ref R:T
python3 -m lottery counter slips           --state-dir D
python3 -m lottery claim-fact --ledger var/.../lottery_claims.json --round R1 --ticket T2
```

状态目录含 `counter_state.json`（物化记录）与 `counter_events.jsonl`
（哈希链事件日志，加载时校验链完整性），因此所有命令跨进程、跨工作树可重跑；
每个场景使用独立状态目录，互不污染。

## 8. 布局

```
lottery/
  box_counter.py         柜台领域引擎：证据闸门/更正签名关系/同意/对换/分柜/超时/出入单/匿名查询/持久化
  counter_scenarios.py   五个验收场景 + 三票抽签接线 + 产物生成（63 条断言）
  counter_cli.py          `python -m lottery counter ...` 全部子命令
  __main__.py            接入 counter 与 claim-fact
  service.py             DrawService 增加可选持久签领账 ledger_path（默认行为不变）
tests/
  test_counter.py        柜台规则矩阵（22）
  test_counter_cli.py    子进程 CLI / 原子命令链 / demo（6）
  test_claim_ledger.py   持久签领账与 claim-fact 入口（3）
  （原有 70 测试全部保留通过）
scripts/
  counter_demo.sh         测试 + 全场景一键重跑
  counter_walkthrough.sh  分步原子命令实跑并打印出入单
COUNTER.md                本手册
```
