"""Runnable acceptance scenarios for the box-swap counter.

Every narrative requirement is encoded here as a scenario with explicit
assertions and artifact output (JSON reports, Markdown summaries, per-item
出入单 slips).  The CLI ``counter demo`` runs :func:`run_all_acceptance`;
individual scenarios can be run with ``counter scenario <name>``.

Scenarios
---------
canonical          两笔更正坐实 + 两组同意且到柜 -> 一次完整同桌交换。
negatives          换掉一方盒内标记 -> 不能启动；恢复后只撤一方许可 ->
                   仍不能启动，且两件当前去处不变；重新许可后办成。
scheduling         月末甲白天到东台、乙当晚到西台：分柜接存 + 双回单，
                   先查只到一方时两件位置/谁等待，再验证双方实际领回。
scheduling-timeout 双柜封存后超过约定时限 -> 原物按权属退回原领件人。
fresh              另一对陌生收据与盒号的完整实物对换（定稿工作树复验用）。
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from typing import Any, Callable

from .box_counter import (
    CASE_VERIFIED,
    CounterDesk,
    CounterError,
    ExchangeBlocked,
    ExchangeNotReady,
    MODE_SPLIT,
    MODE_TABLE,
    SlotOccupied,
    signed_correction_doc,
)
from .scenarios import commit_all, escrow_all, make_participants
from .service import DrawService

# ---------------------------------------------------------------------------
# Fixed clock so the documented walkthrough is reproducible.
# ---------------------------------------------------------------------------

ORIGINAL_AT = "2026-12-03T18:20:00"
SIGNED_AT = "2026-12-03T21:05:00"
CONFIRM_AT = "2026-12-04T09:00:00"
CONSENT_AT = "2026-12-04T09:30:00"
ARRIVE_AT = "2026-12-04T10:00:00"
EXEC_AT = "2026-12-04T10:15:00"

EAST_DEPOSIT_AT = "2026-12-04T12:10:00"
ONE_ARRIVAL_CHECK = "2026-12-04T12:30:00"
EARLY_EXEC_AT = "2026-12-04T12:35:00"
WEST_DEPOSIT_AT = "2026-12-04T20:40:00"
DUAL_CHECK_AT = "2026-12-04T20:45:00"
NEXT_DAY_EXEC_AT = "2026-12-05T09:40:00"
SCHED_DEADLINE = "2026-12-05T12:00:00"
TIMEOUT_NOW = "2026-12-05T13:00:00"
TIMEOUT_RETURN_AT = "2026-12-05T13:10:00"

HANDLER = "HANDLER-LAOCHEN-07"
CLERK = "CLERK-XIAOZHOU"
VERIFIER = "核对岗-侯核验"


@dataclass
class CheckList:
    checks: list[dict[str, Any]] = field(default_factory=list)

    def expect(self, condition: bool, name: str, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(condition), "detail": detail})
        if not condition:
            raise AssertionError(f"check failed: {name} :: {detail}")
        return True

    def soft(self, condition: bool, name: str, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(condition), "detail": detail})
        return bool(condition)

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)


# ---------------------------------------------------------------------------
# Draw / claim fact helper (the repo's existing three-ticket small example)
# ---------------------------------------------------------------------------

def run_three_ticket_draw(
    state_dir: str,
    round_id: str,
    specs: list[tuple[str, str]],
    *,
    tweak_third: bool = False,
) -> dict[str, Any]:
    """Run the existing three-ticket escrow baseline and claim both winners.

    The durable lottery claims ledger (``lottery_claims.json``) records the
    original deliveries exactly once and is the file ``lottery claim-fact``
    queries directly.
    """
    os.makedirs(state_dir, exist_ok=True)
    ledger_path = os.path.join(state_dir, "lottery_claims.json")
    svc = DrawService(package_dir=os.path.join(state_dir, "packages"), ledger_path=ledger_path)
    parts = make_participants(specs, source="escrow")
    if tweak_third:
        # Deterministic reveal values that make T1(JIA) and T2(YI) the two
        # winners under sha256-order-v1 (verified by recomputation).
        parts[2].salt = "salt-T3-BING-1"
        parts[2].value = "value-T3-BING-1"
    svc.create_round(
        round_id,
        [p.as_ticket() for p in parts],
        quota=2,
        mixing_rule="sha256-order-v1",
        witness_shift="escrow",
    )
    commit_all(svc, round_id, parts)
    escrow_all(svc, round_id, parts)
    outcome = svc.open_round(round_id, witness="reviewer-2156")
    receipts = {tid: svc.claim(round_id, tid) for tid in outcome.winners}
    tickets = {t["ticket_id"]: t for t in svc.rounds[round_id].tickets}
    return {
        "svc": svc,
        "round_id": round_id,
        "parts": parts,
        "outcome": outcome,
        "winners": list(outcome.winners),
        "receipts": receipts,
        "tickets": tickets,
        "ledger_path": ledger_path,
    }


def register_claim_for_party(
    desk: CounterDesk,
    draw: dict[str, Any],
    ticket_id: str,
    party_id: str,
    party_name: str,
    note: str = "",
) -> dict[str, Any]:
    ticket = draw["tickets"][ticket_id]
    receipt = draw["receipts"][ticket_id]
    desk.register_party(party_id, party_name, note)
    return desk.register_claim_fact(
        claim_ref=f"{draw['round_id']}:{ticket_id}",
        round_id=draw["round_id"],
        ticket_id=ticket_id,
        household_id=ticket["household_id"],
        party_id=party_id,
        receipt_id=receipt.receipt_id,
        receipt_hash=receipt.receipt_hash,
    )


def ingest_stub_and_correction(
    desk: CounterDesk,
    *,
    stub_id: str,
    claim_ref: str,
    party_id: str,
    wrong_box_no: str,
    correction_id: str,
    corrected_box_no: str,
    handler_id: str = HANDLER,
    clerk: str = CLERK,
    created_at: str = ORIGINAL_AT,
    signed_at: str = SIGNED_AT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Submit the original external stub and its signed correction through
    the ONE formal intake entry."""
    stub_doc = {
        "type": "external_stub",
        "stub_id": stub_id,
        "claim_ref": claim_ref,
        "party_id": party_id,
        "clerk": clerk,
        "handler_id": handler_id,
        "recorded_box_no": wrong_box_no,
        "created_at": created_at,
        "note": "柜员抄错盒号；老存根原件保留",
    }
    stub = desk.intake_document(stub_doc)
    corr_doc = signed_correction_doc(
        correction_id=correction_id,
        stub_id=stub_id,
        claim_ref=claim_ref,
        handler_id=handler_id,
        from_box_no=wrong_box_no,
        to_box_no=corrected_box_no,
        signed_at=signed_at,
        note="原经手人签署的盒号更正联",
    )
    corr = desk.intake_document(corr_doc)
    desk.confirm_correction(correction_id, VERIFIER, at=CONFIRM_AT)
    return stub, corr


# ---------------------------------------------------------------------------
# Artifact writers
# ---------------------------------------------------------------------------

def write_json(path: str, obj: Any) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, sort_keys=True, indent=2, ensure_ascii=False)
    return path


def export_exchange_artifacts(desk: CounterDesk, exchange_id: str, out_dir: str, title: str) -> dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    report = desk.exchange_report(exchange_id)
    report_path = write_json(os.path.join(out_dir, "exchange-report.json"), report)
    public = desk.public_query(report["public_no"])
    public_path = write_json(os.path.join(out_dir, "public-query.json"), public)
    slip_paths = desk.export_slips(os.path.join(out_dir, "slips"))

    lines = [
        f"# {title}",
        "",
        f"- 交换号（EX）: `{report['exchange_id']}`",
        f"- 公开招领号（不连个人）: `{report['public_no']}` → 受理状态：**{report['status_label']}**",
        f"- 服务方式: `{report['mode']}`",
        f"- 核对案号: `{report['case_id']}`",
        "",
        "## 两件实物的出入与保管（按交换号查询前后保管人）",
        "",
        "| 盒号 | 法定原领件人 | 承诺归还人 | 回单 | 收领号 | 交换前保管 | 交换后保管 | 当前保管 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for it in report["items"]:
        lines.append(
            f"| {it['box_no']} | {it['legal_owner_name']} | {it['returning_party_name']} "
            f"| {it['return_receipt_no'] or '—'} | {it['collection_no'] or '待出'} "
            f"| {it['custody_before_exchange']} | {it['custody_after_exchange'] or '—'} "
            f"| {it['current_custodian']} |"
        )
    lines += ["", "## 可重跑查询命令", "", "```bash",
              f"python3 -m lottery counter exchange --state-dir <STATE_DIR> --exchange {report['exchange_id']}",
              f"python3 -m lottery counter public-query --state-dir <STATE_DIR> --public-no {report['public_no']}",
              "```",
              "", "## 出入单文件", ""]
    for p in slip_paths:
        if p.endswith(".txt"):
            lines.append(f"- `{os.path.relpath(p, out_dir)}`")
    md_path = os.path.join(out_dir, "exchange-report.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return {"report": report_path, "public": public_path, "md": md_path, "slips": slip_paths}


# ---------------------------------------------------------------------------
# Canonical bundle shared by canonical + negatives
# ---------------------------------------------------------------------------

CANON_IDS = {
    "round": "R1",
    "specs": [("T1", "H1"), ("T2", "H2"), ("T3", "H3")],
    "party_a": "P-ZHENG-A",
    "party_a_name": "正选甲组（甲）",
    "claim_a": "R1:T2",   # default baseline winners are T2(H2), T3(H3)
    "ticket_a": "T2",
    "party_b": "P-ZHENG-B",
    "party_b_name": "正选乙组（乙）",
    "claim_b": "R1:T3",
    "ticket_b": "T3",
    "box_a": "BH-2156-01",   # 甲的原盒，被乙领走
    "box_a_name": "正选甲组教具盒",
    "mark_a": "MK-2156-A-INNER-ALPHA",
    "box_b": "BH-2156-02",   # 乙的原盒，被甲领走
    "box_b_name": "正选乙组教具盒",
    "mark_b": "MK-2156-B-INNER-BETA",
    "stub_a": "STUB-2156-A", "wrong_a": "BH-2156-09", "corr_a": "CORR-2156-A",
    "stub_b": "STUB-2156-B", "wrong_b": "BH-2156-00", "corr_b": "CORR-2156-B",
    "case": "CASE-2156-CANON",
    "ex": "EX-2156-CANON",
    "public": "JL-2156-CANON",
    "coll_box_a": "SL-2156-BOX-01",  # BH-2156-01 -> 甲 (owner A)
    "coll_box_b": "SL-2156-BOX-02",  # BH-2156-02 -> 乙 (owner B)
}


def setup_canonical(desk: CounterDesk, *, mode: str = MODE_TABLE, deadline: str | None = None) -> dict[str, Any]:
    ids = CANON_IDS
    draw = run_three_ticket_draw(desk.state_dir, ids["round"], ids["specs"])
    assert set(draw["winners"]) == {"T2", "T3"}, draw["winners"]
    register_claim_for_party(desk, draw, ids["ticket_a"], ids["party_a"], ids["party_a_name"],
                             note="三票抽签 R1 的真实中奖正选（T2/H2）")
    register_claim_for_party(desk, draw, ids["ticket_b"], ids["party_b"], ids["party_b_name"],
                             note="三票抽签 R1 的真实中奖正选（T3/H3）")
    desk.register_box(box_no=ids["box_a"], surface_name=ids["box_a_name"],
                      owner_party=ids["party_a"], inner_mark=ids["mark_a"], at=ORIGINAL_AT)
    desk.register_box(box_no=ids["box_b"], surface_name=ids["box_b_name"],
                      owner_party=ids["party_b"], inner_mark=ids["mark_b"], at=ORIGINAL_AT)
    # The mutual mis-take: A walked away with B's box and vice versa.
    desk.record_original_handover(ids["box_b"], ids["party_a"], at=ORIGINAL_AT, stub_id=ids["stub_a"])
    desk.record_original_handover(ids["box_a"], ids["party_b"], at=ORIGINAL_AT, stub_id=ids["stub_b"])
    ingest_stub_and_correction(
        desk, stub_id=ids["stub_a"], claim_ref=ids["claim_a"], party_id=ids["party_a"],
        wrong_box_no=ids["wrong_a"], correction_id=ids["corr_a"], corrected_box_no=ids["box_b"])
    ingest_stub_and_correction(
        desk, stub_id=ids["stub_b"], claim_ref=ids["claim_b"], party_id=ids["party_b"],
        wrong_box_no=ids["wrong_b"], correction_id=ids["corr_b"], corrected_box_no=ids["box_a"])
    case = desk.create_case(ids["case"], [
        {"party_id": ids["party_a"], "stub_id": ids["stub_a"], "correction_id": ids["corr_a"]},
        {"party_id": ids["party_b"], "stub_id": ids["stub_b"], "correction_id": ids["corr_b"]},
    ], at=CONFIRM_AT)
    ex = desk.arrange_exchange(
        ids["ex"], ids["case"], mode, at=CONSENT_AT, venue="换领台·复核桌",
        table_id="RT-1", deadline=deadline, public_no=ids["public"])
    desk.record_consent(ids["ex"], ids["party_a"], True, at=CONSENT_AT, by="正选甲组代表")
    desk.record_consent(ids["ex"], ids["party_b"], True, at=CONSENT_AT, by="正选乙组代表")
    return {"desk": desk, "draw": draw, "case": case, "exchange": ex, "ids": ids}


def run_canonical(state_dir: str, out_dir: str) -> dict[str, Any]:
    checks = CheckList()
    desk = CounterDesk(state_dir)
    ctx = setup_canonical(desk)
    ids = ctx["ids"]

    # The case must be a verified mutual swap with the exact committed returns.
    verdict = ctx["case"]["verdict"]
    checks.expect(ctx["case"]["status"] == CASE_VERIFIED, "canonical_case_verified",
                  json.dumps(verdict["errors"], ensure_ascii=False))
    checks.expect(
        verdict["committed_returns"][ids["party_a"]]["box_no"] == ids["box_b"]
        and verdict["committed_returns"][ids["party_b"]]["box_no"] == ids["box_a"],
        "canonical_committed_returns_cross",
        json.dumps(verdict["committed_returns"], ensure_ascii=False))

    # Look back: the original stub remains and the correction is linked to it;
    # the draw ledger still has exactly the two original deliveries.
    tree_a = desk.document_tree(ids["claim_a"])
    checks.expect(len(tree_a["original_stubs"]) == 1, "original_stub_retained")
    checks.expect(len(tree_a["corrections"]) == 1, "correction_linked_to_stub")
    checks.expect(tree_a["corrections"][0]["stub_id"] == ids["stub_a"], "correction_usage_relation")
    ledger_count = len(ctx["draw"]["svc"].settlements)
    checks.expect(ledger_count == 2, "original_delivery_count_unchanged", f"settlements={ledger_count}")
    checks.expect(len(desk.state["claims"]) == 2, "counter_claim_facts_two")

    # Both groups arrive at the one review table and complete the exchange.
    desk.register_arrival(ids["ex"], ids["party_a"], at=ARRIVE_AT, venue="复核桌 RT-1")
    desk.register_arrival(ids["ex"], ids["party_b"], at=ARRIVE_AT, venue="复核桌 RT-1")
    result = desk.execute_exchange(
        ids["ex"], at=EXEC_AT, venue="复核桌 RT-1",
        collection_ids={ids["box_a"]: ids["coll_box_a"], ids["box_b"]: ids["coll_box_b"]})
    ex = result["exchange"]
    checks.expect(ex["status"] == "COMPLETED", "canonical_exchange_completed", ex["status"])
    checks.expect(len(ex["handovers"]) == 2, "two_items_formally_handed")
    checks.expect(len(set(ex["collection_numbers"])) == 2, "collection_numbers_unique")
    # Each item now sits with its lawful original owner.
    report = desk.exchange_report(ids["ex"])
    by_box = {it["box_no"]: it for it in report["items"]}
    checks.expect(by_box[ids["box_a"]]["current_custodian"].startswith(ids["party_a_name"]),
                  "box_a_back_to_owner_a", by_box[ids["box_a"]]["current_custodian"])
    checks.expect(by_box[ids["box_b"]]["current_custodian"].startswith(ids["party_b_name"]),
                  "box_b_back_to_owner_b", by_box[ids["box_b"]]["current_custodian"])
    # Re-handing the same item is refused (already delivered counts once).
    try:
        desk.handover_item(ids["ex"], ids["box_a"], at=EXEC_AT, collection_no="SL-DUP-1")
        checks.expect(False, "duplicate_handover_refused")
    except CounterError:
        checks.expect(True, "duplicate_handover_refused")
    # Public query leaks no person data.
    pub = desk.public_query(ids["public"])
    checks.expect(set(pub.keys()) == {"招领号", "受理状态"}, "public_query_minimal", json.dumps(pub, ensure_ascii=False))
    leaked = json.dumps(pub, ensure_ascii=False)
    for secret in (ids["party_a"], ids["party_b"], ids["box_a"], ids["box_b"], HANDLER):
        checks.soft(secret not in leaked, f"public_no_leak_{secret}")

    artifacts = export_exchange_artifacts(desk, ids["ex"], out_dir, "普通小例：两笔更正坐实、两组同意到柜，完整交换")
    write_json(os.path.join(out_dir, "acceptance-checks.json"), checks.checks)
    write_json(os.path.join(out_dir, "ledger-claim-facts.json"),
               {"ledger_path": ctx["draw"]["ledger_path"],
                "claims": list(desk.state["claims"].values())})
    return {"name": "canonical", "ok": checks.ok, "checks": checks.checks,
            "ids": ids, "artifacts": artifacts, "state_dir": state_dir}


def run_negatives(state_dir: str, out_dir: str) -> dict[str, Any]:
    checks = CheckList()
    desk = CounterDesk(state_dir)
    ctx = setup_canonical(desk)
    ids = ctx["ids"]
    desk.register_arrival(ids["ex"], ids["party_a"], at=ARRIVE_AT, venue="复核桌 RT-1")
    desk.register_arrival(ids["ex"], ids["party_b"], at=ARRIVE_AT, venue="复核桌 RT-1")

    # --- Negative 1: swap the inner mark of one box; consent stays as before.
    desk.tamper_mark(ids["box_b"], "MK-FORGED-9999-X", at="2026-12-04T10:05:00")
    snap_tampered = desk.custody_snapshot()
    blocked_mark: dict[str, Any] = {"blocked": False, "reasons": []}
    try:
        desk.execute_exchange(ids["ex"], at="2026-12-04T10:06:00", venue="复核桌 RT-1")
    except ExchangeBlocked as exc:
        blocked_mark = {"blocked": True, "reasons": exc.reasons}
    checks.expect(blocked_mark["blocked"], "mark_tamper_blocks_start",
                  json.dumps(blocked_mark["reasons"], ensure_ascii=False))
    checks.expect(any("标记" in r for r in blocked_mark["reasons"]), "mark_block_reason_visible")
    checks.expect(len(desk.exchange(ids["ex"])["handovers"]) == 0, "no_handover_after_tamper")
    checks.expect(len(desk.state["collection_index"]) == 0, "no_collection_after_tamper")
    checks.expect(desk.custody_snapshot() == snap_tampered, "custody_unchanged_by_block")

    # --- Restore the original verification records/marks.
    desk.restore_sealed_mark(ids["box_b"], ids["mark_b"], at="2026-12-04T10:12:00")
    case = desk.refresh_case(ids["case"])
    checks.expect(case["status"] == CASE_VERIFIED, "records_restored_verified",
                  json.dumps(case["verdict"]["errors"], ensure_ascii=False))

    # --- Negative 2: withdraw only one party's consent; both locations kept.
    snap_before = desk.custody_snapshot()
    desk.record_consent(ids["ex"], ids["party_b"], False, at="2026-12-04T10:20:00", by="正选乙组代表")
    snap_after = desk.custody_snapshot()
    checks.expect(snap_before == snap_after, "withdraw_consent_preserves_both_locations",
                  json.dumps({"before": snap_before, "after": snap_after}, ensure_ascii=False))
    blocked_consent: dict[str, Any] = {"blocked": False, "reasons": []}
    try:
        desk.execute_exchange(ids["ex"], at="2026-12-04T10:21:00", venue="复核桌 RT-1")
    except ExchangeBlocked as exc:
        blocked_consent = {"blocked": True, "reasons": exc.reasons}
    checks.expect(blocked_consent["blocked"], "single_consent_withdrawal_blocks")
    checks.expect(any(ids["party_b"] in r or "乙" in r for r in blocked_consent["reasons"]),
                  "consent_block_names_withdrawn_party",
                  json.dumps(blocked_consent["reasons"], ensure_ascii=False))
    ex = desk.exchange(ids["ex"])
    checks.expect(len(ex["handovers"]) == 0, "no_handover_after_consent_withdraw")
    checks.expect(
        desk.holder_label(desk.current_holder(ids["box_a"])).startswith(ids["party_b_name"])
        and desk.holder_label(desk.current_holder(ids["box_b"])).startswith(ids["party_a_name"]),
        "both_items_still_at_original_wrong_holders",
        json.dumps({
            "box_a": desk.holder_label(desk.current_holder(ids["box_a"])),
            "box_b": desk.holder_label(desk.current_holder(ids["box_b"])),
        }, ensure_ascii=False))

    # --- Recovery: the withdrawn party re-consents; the exchange then closes.
    desk.record_consent(ids["ex"], ids["party_b"], True, at="2026-12-04T10:25:00", by="正选乙组代表")
    result = desk.execute_exchange(
        ids["ex"], at="2026-12-04T10:30:00", venue="复核桌 RT-1",
        collection_ids={ids["box_a"]: ids["coll_box_a"], ids["box_b"]: ids["coll_box_b"]})
    checks.expect(result["exchange"]["status"] == "COMPLETED", "reconsent_then_completes")

    report = {
        "mark_tamper_block": blocked_mark,
        "consent_withdraw_block": blocked_consent,
        "custody_snapshot_before_withdraw": snap_before,
        "custody_snapshot_after_withdraw": snap_after,
        "final_status": result["exchange"]["status"],
        "checks": checks.checks,
    }
    write_json(os.path.join(out_dir, "negatives-report.json"), report)
    export_exchange_artifacts(desk, ids["ex"], out_dir, "反向控制：标记被换/单方撤许可均不能启动；恢复后办结")
    md = [
        "# 反向控制验收",
        "",
        "## 1. 一方盒内标记被换掉（原同意照旧）",
        f"- 启动被拒: `{blocked_mark['blocked']}`",
        f"- 原因: {json.dumps(blocked_mark['reasons'], ensure_ascii=False)}",
        "- 未产生任何收领号，两件保管位置不变。",
        "",
        "## 2. 恢复原核对记录后，只撤乙组对换许可",
        f"- 启动被拒: `{blocked_consent['blocked']}`",
        f"- 原因: {json.dumps(blocked_consent['reasons'], ensure_ascii=False)}",
        "- 撤许可前后两件当前去处快照完全一致：",
        "```json", json.dumps(snap_after, ensure_ascii=False, indent=2), "```",
        "",
        "## 3. 乙组重新许可后",
        f"- 交换状态: **{result['exchange']['status']}**",
    ]
    with open(os.path.join(out_dir, "negatives-report.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    write_json(os.path.join(out_dir, "acceptance-checks.json"), checks.checks)
    return {"name": "negatives", "ok": checks.ok, "checks": checks.checks,
            "report": report, "state_dir": state_dir}


# ---------------------------------------------------------------------------
# Month-end scheduling: split counters, dual receipts, deadline return
# ---------------------------------------------------------------------------

SCHED_IDS = {
    "round": "R-SCH",
    "specs": [("T1", "JIA"), ("T2", "YI"), ("T3", "BING")],
    "party_jia": "P-JIA", "jia_name": "甲组（甲：白天只到东台）",
    "ticket_jia": "T1", "claim_jia": "R-SCH:T1",
    "party_yi": "P-YI", "yi_name": "乙组（乙：当晚才能到西台）",
    "ticket_yi": "T2", "claim_yi": "R-SCH:T2",
    "box_jia": "BX-DONG-01", "box_jia_name": "甲的教具盒·东台线", "mark_jia": "MK-SCH-DONG-JIA",
    "box_yi": "BX-XI-02", "box_yi_name": "乙的教具盒·西台线", "mark_yi": "MK-SCH-XI-YI",
    "stub_jia": "STUB-SCH-JIA", "wrong_jia": "BX-XI-09", "corr_jia": "CORR-SCH-JIA",
    "stub_yi": "STUB-SCH-YI", "wrong_yi": "BX-DONG-00", "corr_yi": "CORR-SCH-YI",
    "case": "CASE-SCH", "ex": "EX-SCH", "public": "JL-SCH-2156",
    "rr_east": "RR-SCH-EAST-1", "rr_west": "RR-SCH-WEST-1",
    "coll_dong": "SL-SCH-DONG-01",  # BX-DONG-01 -> 甲
    "coll_xi": "SL-SCH-XI-02",      # BX-XI-02 -> 乙
}


def setup_scheduling(desk: CounterDesk, *, do_deposits: bool = False) -> dict[str, Any]:
    ids = SCHED_IDS
    draw = run_three_ticket_draw(desk.state_dir, ids["round"], ids["specs"], tweak_third=True)
    assert set(draw["winners"]) == {"T1", "T2"}, draw["winners"]
    register_claim_for_party(desk, draw, ids["ticket_jia"], ids["party_jia"], ids["jia_name"],
                             note="月末排班：甲白天到东台")
    register_claim_for_party(desk, draw, ids["ticket_yi"], ids["party_yi"], ids["yi_name"],
                             note="月末排班：乙当晚到西台")
    desk.register_box(box_no=ids["box_jia"], surface_name=ids["box_jia_name"],
                      owner_party=ids["party_jia"], inner_mark=ids["mark_jia"], at=ORIGINAL_AT)
    desk.register_box(box_no=ids["box_yi"], surface_name=ids["box_yi_name"],
                    owner_party=ids["party_yi"], inner_mark=ids["mark_yi"], at=ORIGINAL_AT)
    # 甲手里是乙的盒（BX-XI-02）；乙手里是甲的盒（BX-DONG-01）。
    desk.record_original_handover(ids["box_yi"], ids["party_jia"], at=ORIGINAL_AT, stub_id=ids["stub_jia"])
    desk.record_original_handover(ids["box_jia"], ids["party_yi"], at=ORIGINAL_AT, stub_id=ids["stub_yi"])
    ingest_stub_and_correction(
        desk, stub_id=ids["stub_jia"], claim_ref=ids["claim_jia"], party_id=ids["party_jia"],
        wrong_box_no=ids["wrong_jia"], correction_id=ids["corr_jia"], corrected_box_no=ids["box_yi"])
    ingest_stub_and_correction(
        desk, stub_id=ids["stub_yi"], claim_ref=ids["claim_yi"], party_id=ids["party_yi"],
        wrong_box_no=ids["wrong_yi"], correction_id=ids["corr_yi"], corrected_box_no=ids["box_jia"])
    desk.create_case(ids["case"], [
        {"party_id": ids["party_jia"], "stub_id": ids["stub_jia"], "correction_id": ids["corr_jia"]},
        {"party_id": ids["party_yi"], "stub_id": ids["stub_yi"], "correction_id": ids["corr_yi"]},
    ], at=CONFIRM_AT)
    desk.arrange_exchange(ids["ex"], ids["case"], MODE_SPLIT, at=CONSENT_AT,
                          venue="两台分柜接存", table_id="RT-1", deadline=SCHED_DEADLINE,
                          public_no=ids["public"])
    desk.record_consent(ids["ex"], ids["party_jia"], True, at=CONSENT_AT, by="甲组代表")
    desk.record_consent(ids["ex"], ids["party_yi"], True, at=CONSENT_AT, by="乙组代表")
    ctx = {"desk": desk, "draw": draw, "ids": ids}
    if do_deposits:
        desk.deposit_box(ids["ex"], ids["party_jia"], ids["box_yi"], "EAST",
                         at=EAST_DEPOSIT_AT, receipt_no=ids["rr_east"])
        desk.deposit_box(ids["ex"], ids["party_yi"], ids["box_jia"], "WEST",
                         at=WEST_DEPOSIT_AT, receipt_no=ids["rr_west"])
    return ctx


def _write_whereabouts_md(path: str, w: dict[str, Any], title: str) -> None:
    lines = [f"# {title}", "", f"- 查询时点: `{w['as_of']}`",
             f"- 交换状态: `{w['status']}`",
             f"- 已封存件数: {w['deposits_count']}/2；双回单齐备: **{w['dual_receipts_ready']}**",
             "", "## 两件在哪里", ""]
    for loc in w["locations"]:
        lines.append(f"- `{loc['box_no']}` → 现保管：**{loc['current_custodian']}**"
                     + (f"（{loc['sealed_at_counter']}）" if loc["sealed_at_counter"] else ""))
    lines += ["", "## 谁还需等待", ""]
    for t in w["who_still_waits"]:
        lines.append(f"- {t}")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def run_scheduling(state_dir: str, out_dir: str) -> dict[str, Any]:
    checks = CheckList()
    desk = CounterDesk(state_dir)
    ctx = setup_scheduling(desk, do_deposits=False)
    ids = ctx["ids"]

    # Step 1: only 甲 has arrived (East daytime) and sealed the one box she holds.
    dep_east = desk.deposit_box(ids["ex"], ids["party_jia"], ids["box_yi"], "EAST",
                                at=EAST_DEPOSIT_AT, receipt_no=ids["rr_east"])
    checks.expect(dep_east["slot_id"] == "EAST-SEAL-1", "east_single_slot_used")
    w_one = desk.whereabouts(ids["ex"], now=ONE_ARRIVAL_CHECK)
    write_json(os.path.join(out_dir, "whereabouts-after-one-arrival.json"), w_one)
    _write_whereabouts_md(os.path.join(out_dir, "whereabouts-after-one-arrival.md"), w_one,
                          "月末排班：只到甲方（白天·东台）时的两件位置")
    loc = {l["box_no"]: l for l in w_one["locations"]}
    checks.expect("东台" in loc[ids["box_yi"]]["current_custodian"],
                  "box_yi_sealed_at_east", loc[ids["box_yi"]]["current_custodian"])
    checks.expect("乙组" in loc[ids["box_jia"]]["current_custodian"],
                  "box_jia_still_with_yi", loc[ids["box_jia"]]["current_custodian"])
    checks.expect(w_one["deposits_count"] == 1 and not w_one["dual_receipts_ready"],
                  "only_one_deposit_dual_not_ready")
    checks.expect(any("乙" in t for t in w_one["who_still_waits"]), "yi_still_waits_west")

    # The East slot has capacity one: a second seal at East is refused.
    slot_blocked = False
    try:
        desk.deposit_box(ids["ex"], ids["party_yi"], ids["box_jia"], "EAST", at=ONE_ARRIVAL_CHECK)
    except SlotOccupied:
        slot_blocked = True
    checks.expect(slot_blocked, "east_slot_capacity_one_enforced")

    # Completing with only one wrong box received is impossible.
    early_blocked = False
    early_detail = ""
    try:
        desk.execute_exchange(ids["ex"], at=EARLY_EXEC_AT)
    except ExchangeNotReady as exc:
        early_blocked = True
        early_detail = str(exc)
    checks.expect(early_blocked, "partial_one_box_cannot_complete", early_detail)
    checks.expect(desk.exchange(ids["ex"])["status"] != "COMPLETED", "exchange_not_completed_partial")

    # Step 2: 乙 arrives West that evening and seals the other box.
    dep_west = desk.deposit_box(ids["ex"], ids["party_yi"], ids["box_jia"], "WEST",
                                 at=WEST_DEPOSIT_AT, receipt_no=ids["rr_west"])
    checks.expect(dep_west["slot_id"] == "WEST-SEAL-1", "west_single_slot_used")
    w_dual = desk.whereabouts(ids["ex"], now=DUAL_CHECK_AT)
    write_json(os.path.join(out_dir, "whereabouts-dual-receipts.json"), w_dual)
    _write_whereabouts_md(os.path.join(out_dir, "whereabouts-dual-receipts.md"), w_dual,
                           "当晚乙到西台：双回单齐备")
    checks.expect(w_dual["dual_receipts_ready"], "dual_receipts_ready")
    checks.expect(len(desk.exchange(ids["ex"])["return_receipts"]) == 2, "two_return_receipts")

    # Step 3: next day's short common window at the one review table -> deliver.
    result = desk.execute_exchange(
        ids["ex"], at=NEXT_DAY_EXEC_AT, venue="复核桌 RT-1（共同空闲小段）",
        collection_ids={ids["box_jia"]: ids["coll_dong"], ids["box_yi"]: ids["coll_xi"]})
    checks.expect(result["exchange"]["status"] == "COMPLETED", "scheduling_completed",
                  result["exchange"]["status"])
    report = desk.exchange_report(ids["ex"])
    by_box = {it["box_no"]: it for it in report["items"]}
    checks.expect(by_box[ids["box_jia"]]["collection_no"] == ids["coll_dong"], "dong_collection_no")
    checks.expect(by_box[ids["box_yi"]]["collection_no"] == ids["coll_xi"], "xi_collection_no")
    checks.expect(by_box[ids["box_jia"]]["custody_after_exchange"].startswith(ids["jia_name"][:2])
                  or "甲组" in by_box[ids["box_jia"]]["custody_after_exchange"],
                  "jia_actually_reclaims_dong", by_box[ids["box_jia"]]["custody_after_exchange"])
    checks.expect("乙组" in by_box[ids["box_yi"]]["custody_after_exchange"],
                  "yi_actually_reclaims_xi", by_box[ids["box_yi"]]["custody_after_exchange"])
    checks.expect(by_box[ids["box_jia"]]["custody_before_exchange"].find("西台") >= 0,
                  "dong_before_at_west", by_box[ids["box_jia"]]["custody_before_exchange"])
    checks.expect(by_box[ids["box_yi"]]["custody_before_exchange"].find("东台") >= 0,
                  "xi_before_at_east", by_box[ids["box_yi"]]["custody_before_exchange"])

    artifacts = export_exchange_artifacts(desk, ids["ex"], out_dir,
                                          "月末排班（选定服务：两台分开接存 + 双回单继续交割）")
    write_json(os.path.join(out_dir, "acceptance-checks.json"), checks.checks)
    return {"name": "scheduling", "ok": checks.ok, "checks": checks.checks,
            "ids": ids, "artifacts": artifacts, "state_dir": state_dir}


def run_scheduling_timeout(state_dir: str, out_dir: str) -> dict[str, Any]:
    checks = CheckList()
    desk = CounterDesk(state_dir)
    ctx = setup_scheduling(desk, do_deposits=True)
    ids = ctx["ids"]
    ex_id = ids["ex"]

    desk.check_deadline(ex_id, TIMEOUT_NOW)
    ex = desk.exchange(ex_id)
    checks.expect(ex["status"] == "EXPIRED", "deadline_passed_marks_expired", ex["status"])

    result = desk.timeout_return_originals(ex_id, at=TIMEOUT_RETURN_AT)
    checks.expect(result["exchange"]["status"] == "EXPIRED_REFUNDED", "timeout_refunded_status")
    checks.expect(len(result["returned"]) == 2, "both_originals_returned")
    report = desk.exchange_report(ex_id)
    by_box = {it["box_no"]: it for it in report["items"]}
    checks.expect("甲组" in by_box[ids["box_jia"]]["current_custodian"],
                  "dong_returned_to_jia", by_box[ids["box_jia"]]["current_custodian"])
    checks.expect("乙组" in by_box[ids["box_yi"]]["current_custodian"],
                  "xi_returned_to_yi", by_box[ids["box_yi"]]["current_custodian"])
    checks.expect(all(it["collection_no"] for it in report["items"]), "timeout_returns_have_numbers")
    # Slots are freed after return.
    checks.expect(
        not desk.state["counters"]["EAST"]["slot_box"]["EAST-SEAL-1"]
        and not desk.state["counters"]["WEST"]["slot_box"]["WEST-SEAL-1"],
        "seal_slots_freed_after_timeout_return")

    write_json(os.path.join(out_dir, "timeout-return-report.json"), report)
    artifacts = export_exchange_artifacts(desk, ex_id, out_dir,
                                          "超约定时限：封存原物按权属退回各自原领件人")
    md = ["# 超时原物可退验收", "",
          f"- 约定时限: `{SCHED_DEADLINE}`；检查时点: `{TIMEOUT_NOW}` → 状态 `EXPIRED`",
          f"- 处置时点: `{TIMEOUT_RETURN_AT}` → `EXPIRED_REFUNDED`",
          "- 两件封存盒均凭正式入口退回法定原领件人，各出退回收领号；封存位释放。",
          "", "## 退回后保管", ""]
    for it in report["items"]:
        md.append(f"- `{it['box_no']}` → **{it['current_custodian']}**（收领号 `{it['collection_no']}`）")
    with open(os.path.join(out_dir, "timeout-return.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    write_json(os.path.join(out_dir, "acceptance-checks.json"), checks.checks)
    return {"name": "scheduling-timeout", "ok": checks.ok, "checks": checks.checks,
            "ids": ids, "artifacts": artifacts, "state_dir": state_dir}


# ---------------------------------------------------------------------------
# Fresh unfamiliar receipts + box numbers (final clean worktree)
# ---------------------------------------------------------------------------

def run_fresh(state_dir: str, out_dir: str) -> dict[str, Any]:
    checks = CheckList()
    desk = CounterDesk(state_dir)
    round_id = "R-FRESH"
    specs = [("F1", "PF1"), ("F2", "PF2"), ("F3", "PF3")]
    draw = run_three_ticket_draw(state_dir, round_id, specs)
    w = draw["winners"]
    pid_a, pid_b = "P-FRESH-A", "P-FRESH-B"
    name_a, name_b = "陌生正选组甲（新收据）", "陌生正选组乙（新收据）"
    ticket_a, ticket_b = w[0], w[1]
    claim_a, claim_b = f"{round_id}:{ticket_a}", f"{round_id}:{ticket_b}"
    register_claim_for_party(desk, draw, ticket_a, pid_a, name_a, note="定稿复验后的陌生一对")
    register_claim_for_party(desk, draw, ticket_b, pid_b, name_b)

    box_a = "BH-FRESH-7701"   # 甲的新盒号
    box_b = "BH-FRESH-7702"   # 乙的新盒号
    mark_a = "MK-FRESH-AAAA-7701"
    mark_b = "MK-FRESH-BBBB-7702"
    desk.register_box(box_no=box_a, surface_name="陌生组甲盒面", owner_party=pid_a,
                      inner_mark=mark_a, at=ORIGINAL_AT)
    desk.register_box(box_no=box_b, surface_name="陌生组乙盒面", owner_party=pid_b,
                      inner_mark=mark_b, at=ORIGINAL_AT)
    desk.record_original_handover(box_b, pid_a, at=ORIGINAL_AT, stub_id="STUB-FRESH-9001")
    desk.record_original_handover(box_a, pid_b, at=ORIGINAL_AT, stub_id="STUB-FRESH-9002")
    ingest_stub_and_correction(
        desk, stub_id="STUB-FRESH-9001", claim_ref=claim_a, party_id=pid_a,
        wrong_box_no="BH-FRESH-7799", correction_id="CORR-FRESH-9001", corrected_box_no=box_b,
        handler_id="HANDLER-FRESH-9", clerk="CLERK-FRESH-1",
        signed_at="2026-12-04T11:00:00")
    ingest_stub_and_correction(
        desk, stub_id="STUB-FRESH-9002", claim_ref=claim_b, party_id=pid_b,
        wrong_box_no="BH-FRESH-7700", correction_id="CORR-FRESH-9002", corrected_box_no=box_a,
        handler_id="HANDLER-FRESH-9", clerk="CLERK-FRESH-1",
        signed_at="2026-12-04T11:05:00")
    case_id = "CASE-FRESH-77"
    desk.create_case(case_id, [
        {"party_id": pid_a, "stub_id": "STUB-FRESH-9001", "correction_id": "CORR-FRESH-9001"},
        {"party_id": pid_b, "stub_id": "STUB-FRESH-9002", "correction_id": "CORR-FRESH-9002"},
    ], at=CONFIRM_AT)
    ex_id = "EX-FRESH-77"
    desk.arrange_exchange(ex_id, case_id, MODE_TABLE, at=CONSENT_AT, venue="换领台",
                         table_id="RT-2", public_no="JL-FRESH-77")
    desk.record_consent(ex_id, pid_a, True, at=CONSENT_AT)
    desk.record_consent(ex_id, pid_b, True, at=CONSENT_AT)
    desk.register_arrival(ex_id, pid_a, at=ARRIVE_AT, venue="换领台")
    desk.register_arrival(ex_id, pid_b, at=ARRIVE_AT, venue="换领台")
    result = desk.execute_exchange(
        ex_id, at=EXEC_AT, venue="换领台",
        collection_ids={box_a: "SL-FRESH-7701", box_b: "SL-FRESH-7702"})
    checks.expect(result["exchange"]["status"] == "COMPLETED", "fresh_exchange_completed")
    report = desk.exchange_report(ex_id)
    by_box = {it["box_no"]: it for it in report["items"]}
    checks.expect(by_box[box_a]["collection_no"] == "SL-FRESH-7701", "fresh_coll_a")
    checks.expect(by_box[box_b]["collection_no"] == "SL-FRESH-7702", "fresh_coll_b")
    checks.expect("陌生正选组甲" in by_box[box_a]["current_custodian"], "fresh_a_owns_box_a")
    checks.expect("陌生正选组乙" in by_box[box_b]["current_custodian"], "fresh_b_owns_box_b")
    pub = desk.public_query("JL-FRESH-77")
    checks.expect(pub == {"招领号": "JL-FRESH-77", "受理状态": "已办结"}, "fresh_public_anonymized",
                  json.dumps(pub, ensure_ascii=False))
    receipt_ids = [r.receipt_id for r in draw["receipts"].values()]
    checks.expect(len(set(receipt_ids)) == 2, "fresh_receipts_unique", json.dumps(receipt_ids))

    artifacts = export_exchange_artifacts(desk, ex_id, out_dir,
                                          "定稿复验：一对陌生收据与盒号的实物对换")
    write_json(os.path.join(out_dir, "fresh-ids.json"), {
        "round_id": round_id, "receipt_ids": receipt_ids,
        "claim_facts": list(desk.state["claims"].values()),
        "box_numbers": [box_a, box_b], "exchange_id": ex_id, "public_no": "JL-FRESH-77",
        "collection_numbers": ["SL-FRESH-7701", "SL-FRESH-7702"],
        "ledger_path": draw["ledger_path"],
    })
    write_json(os.path.join(out_dir, "acceptance-checks.json"), checks.checks)
    return {"name": "fresh", "ok": checks.ok, "checks": checks.checks,
            "ids": {"exchange": ex_id, "public": "JL-FRESH-77", "boxes": [box_a, box_b],
                    "receipts": receipt_ids, "collections": ["SL-FRESH-7701", "SL-FRESH-7702"]},
            "artifacts": artifacts, "state_dir": state_dir}


SCENARIOS: dict[str, Callable[[str, str], dict[str, Any]]] = {
    "canonical": run_canonical,
    "negatives": run_negatives,
    "scheduling": run_scheduling,
    "scheduling-timeout": run_scheduling_timeout,
    "fresh": run_fresh,
}


def run_all_acceptance(state_root: str, out_root: str) -> dict[str, Any]:
    os.makedirs(state_root, exist_ok=True)
    os.makedirs(out_root, exist_ok=True)
    results: dict[str, Any] = {}
    for name, fn in SCENARIOS.items():
        sdir = os.path.join(state_root, name)
        odir = os.path.join(out_root, name)
        if os.path.exists(sdir):
            shutil.rmtree(sdir)
        if os.path.exists(odir):
            shutil.rmtree(odir)
        try:
            results[name] = fn(sdir, odir)
        except Exception as exc:  # noqa: BLE001 - record and keep running
            import traceback

            results[name] = {
                "name": name,
                "ok": False,
                "checks": [{"name": "scenario_exception", "ok": False,
                             "detail": f"{type(exc).__name__}: {exc}"}],
                "traceback": traceback.format_exc(),
                "state_dir": sdir,
            }
            os.makedirs(odir, exist_ok=True)
            write_json(os.path.join(odir, "scenario-error.json"),
                       {"error": f"{type(exc).__name__}: {exc}",
                        "traceback": results[name]["traceback"]})
    all_checks = [c for r in results.values() for c in r["checks"]]
    report = {
        "ok": all(r["ok"] for r in results.values()),
        "total_checks": len(all_checks),
        "passed_checks": sum(1 for c in all_checks if c["ok"]),
        "scenarios": {
            name: {"ok": r["ok"], "checks": r["checks"], "ids": r.get("ids", {})}
            for name, r in results.items()
        },
    }
    write_json(os.path.join(out_root, "acceptance-report.json"), report)

    md = ["# 教具盒错领对换柜台 — 验收总报告", "",
          f"- 场景数: {len(results)}；断言: {report['passed_checks']}/{report['total_checks']} 通过",
          f"- 总体: **{'全部通过' if report['ok'] else '存在失败'}**", ""]
    for name, r in results.items():
        md.append(f"## {name} — {'PASS' if r['ok'] else 'FAIL'}")
        for c in r["checks"]:
            md.append(f"- [{'x' if c['ok'] else ' '}] {c['name']}" + (f" — {c['detail']}" if (not c['ok'] and c['detail']) else ""))
        md.append("")
    with open(os.path.join(out_root, "验收报告.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    return report
