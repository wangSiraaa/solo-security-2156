"""Command-line entry for the box-swap counter (``python3 -m lottery counter``).

The atomic commands below are the rerunnable counter entry points used by
``scripts/counter_demo.sh`` and the COUNTER.md walkthrough.  ``demo`` runs the
full acceptance suite (canonical exchange, negative controls, month-end split
service and the fresh-pair exchange) into a state root and artifact directory.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from .box_counter import (
    CounterDesk,
    CounterError,
    EvidenceError,
    ExchangeBlocked,
    ExchangeNotReady,
    SlotOccupied,
    mark_hash,
)
from .counter_scenarios import SCENARIOS, run_all_acceptance, setup_canonical, setup_scheduling


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _desk(args: argparse.Namespace) -> CounterDesk:
    return CounterDesk(args.state_dir)


def _fail(exc: Exception) -> int:
    if isinstance(exc, ExchangeBlocked):
        _print({"blocked": True, "error": str(exc), "reasons": exc.reasons})
    elif isinstance(exc, EvidenceError):
        _print({"error": "evidence", "message": str(exc), "errors": exc.errors})
    elif isinstance(exc, ExchangeNotReady):
        _print({"error": "not_ready", "message": str(exc)})
    elif isinstance(exc, SlotOccupied):
        _print({"error": "slot_occupied", "message": str(exc)})
    elif isinstance(exc, CounterError):
        _print({"error": "counter", "message": str(exc)})
    else:
        raise
    return 1


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def cmd_demo(args: argparse.Namespace) -> int:
    report = run_all_acceptance(args.state_root, args.out_dir)
    _print({
        "ok": report["ok"],
        "total_checks": report["total_checks"],
        "passed_checks": report["passed_checks"],
        "scenarios": {
            name: {"ok": r["ok"], "checks": len(r["checks"])}
            for name, r in report["scenarios"].items()
        },
        "report": os.path.join(args.out_dir, "acceptance-report.json"),
        "markdown": os.path.join(args.out_dir, "验收报告.md"),
    })
    return 0 if report["ok"] else 1


def cmd_scenario(args: argparse.Namespace) -> int:
    fn = SCENARIOS[args.name]
    state_dir = args.state_dir or os.path.join("var", "counter-scenario", args.name)
    out_dir = args.out_dir or os.path.join("artifacts", "counter-scenario", args.name)
    result = fn(state_dir, out_dir)
    _print({
        "name": result["name"],
        "ok": result["ok"],
        "checks": result["checks"],
        "ids": result.get("ids", {}),
        "state_dir": result["state_dir"],
        "out_dir": out_dir,
    })
    return 0 if result["ok"] else 1


def cmd_intake(args: argparse.Namespace) -> int:
    desk = _desk(args)
    with open(args.file, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    rec = desk.intake_document(doc)
    _print(rec)
    return 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    """Build the real three-ticket draw + evidence bundle without executing
    the exchange, so the remaining steps can be driven by atomic commands."""
    desk = CounterDesk(args.state_dir)
    if args.kind == "canonical":
        ctx = setup_canonical(desk)
    elif args.kind == "scheduling":
        ctx = setup_scheduling(desk, do_deposits=False)
    else:
        raise CounterError(f"unknown bootstrap kind {args.kind!r}")
    ids = ctx["ids"]
    _print({
        "bootstrapped": args.kind,
        "state_dir": desk.state_dir,
        "ledger": ctx["draw"]["ledger_path"],
        "winners": ctx["draw"]["winners"],
        "case_id": ids["case"],
        "exchange_id": ids["ex"],
        "public_no": ids["public"],
        "parties": [ids.get("party_a", ids.get("party_jia")),
                    ids.get("party_b", ids.get("party_yi"))],
        "next_commands": [
            f"python3 -m lottery counter arrive --state-dir {desk.state_dir} "
            f"--exchange-id {ids['ex']} --party <PARTY> --at 2026-12-04T10:00:00",
            f"python3 -m lottery counter execute --state-dir {desk.state_dir} "
            f"--exchange-id {ids['ex']} --at 2026-12-04T10:15:00",
        ],
    })
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    desk = _desk(args)
    rec = desk.confirm_correction(args.correction_id, args.verifier, at=args.at)
    _print(rec)
    return 0


def cmd_create_case(args: argparse.Namespace) -> int:
    desk = _desk(args)
    with open(args.sides_file, "r", encoding="utf-8") as fh:
        sides = json.load(fh)
    case = desk.create_case(args.case_id, sides, at=args.at)
    _print({"case_id": case["case_id"], "status": case["status"], "verdict": case["verdict"]})
    return 0 if case["status"] == "VERIFIED" else 1


def cmd_recheck(args: argparse.Namespace) -> int:
    desk = _desk(args)
    case = desk.refresh_case(args.case_id)
    _print({"case_id": case["case_id"], "status": case["status"], "verdict": case["verdict"]})
    return 0 if case["status"] == "VERIFIED" else 1


def cmd_arrange(args: argparse.Namespace) -> int:
    desk = _desk(args)
    ex = desk.arrange_exchange(
        args.exchange_id, args.case_id, args.mode, at=args.at, venue=args.venue,
        table_id=args.table, deadline=args.deadline, public_no=args.public_no)
    _print(ex)
    return 0


def cmd_consent(args: argparse.Namespace) -> int:
    desk = _desk(args)
    rec = desk.record_consent(
        args.exchange_id, args.party, not args.withdraw, at=args.at, by=args.by or args.party)
    _print(rec)
    return 0


def cmd_arrive(args: argparse.Namespace) -> int:
    desk = _desk(args)
    rec = desk.register_arrival(args.exchange_id, args.party, at=args.at, venue=args.venue)
    _print(rec)
    return 0


def cmd_deposit(args: argparse.Namespace) -> int:
    desk = _desk(args)
    rec = desk.deposit_box(
        args.exchange_id, args.party, args.box, args.counter,
        at=args.at, receipt_no=args.receipt_no)
    _print(rec)
    return 0


def cmd_refund_deposit(args: argparse.Namespace) -> int:
    desk = _desk(args)
    rec = desk.refund_deposit_to_depositor(args.exchange_id, args.receipt_no, at=args.at)
    _print(rec)
    return 0


def cmd_handover(args: argparse.Namespace) -> int:
    desk = _desk(args)
    rec = desk.handover_item(
        args.exchange_id, args.box, at=args.at, operator=args.operator,
        collection_no=args.collection_no, venue=args.venue)
    _print(rec)
    return 0


def cmd_execute(args: argparse.Namespace) -> int:
    desk = _desk(args)
    collection_ids: dict[str, str] = {}
    for pair in args.collection or []:
        if "=" not in pair:
            print("--collection must look like BOX_NO=COLLECTION_NO", file=sys.stderr)
            return 2
        box, cno = pair.split("=", 1)
        collection_ids[box] = cno
    result = desk.execute_exchange(
        args.exchange_id, at=args.at, operator=args.operator,
        venue=args.venue, collection_ids=collection_ids or None)
    _print({"exchange": result["exchange"], "handovers": result["handovers"]})
    return 0


def cmd_deadline_check(args: argparse.Namespace) -> int:
    desk = _desk(args)
    ex = desk.check_deadline(args.exchange_id, args.now)
    _print({"exchange_id": ex["exchange_id"], "status": ex["status"], "deadline": ex.get("deadline")})
    return 0


def cmd_timeout_return(args: argparse.Namespace) -> int:
    desk = _desk(args)
    result = desk.timeout_return_originals(args.exchange_id, at=args.at)
    _print(result)
    return 0


def cmd_exchange_report(args: argparse.Namespace) -> int:
    desk = _desk(args)
    _print(desk.exchange_report(args.exchange_id))
    return 0


def cmd_whereabouts(args: argparse.Namespace) -> int:
    desk = _desk(args)
    _print(desk.whereabouts(args.exchange_id, now=args.now))
    return 0


def cmd_item_query(args: argparse.Namespace) -> int:
    desk = _desk(args)
    _print(desk.query_collection(args.collection_no))
    return 0


def cmd_public_query(args: argparse.Namespace) -> int:
    desk = _desk(args)
    _print(desk.public_query(args.public_no))
    return 0


def cmd_claim_fact(args: argparse.Namespace) -> int:
    desk = _desk(args)
    _print(desk.claim_fact(args.claim_ref))
    return 0


def cmd_document_tree(args: argparse.Namespace) -> int:
    desk = _desk(args)
    _print(desk.document_tree(args.claim_ref))
    return 0


def cmd_slips(args: argparse.Namespace) -> int:
    desk = _desk(args)
    paths = desk.write_all_slips()
    _print({"slip_files": paths, "dir": desk.slip_dir})
    return 0


def cmd_tamper_mark(args: argparse.Namespace) -> int:
    desk = _desk(args)
    desk.tamper_mark(args.box, args.mark, at=args.at)
    box = desk.box(args.box)
    _print({"tampered": args.box, "current_mark_hash": mark_hash(box["current_mark"]),
            "sealed_mark_hash": box["sealed_mark_hash"], "mark_intact": box["mark_intact"]})
    return 0


def cmd_restore_mark(args: argparse.Namespace) -> int:
    desk = _desk(args)
    desk.restore_sealed_mark(args.box, args.original_mark, at=args.at)
    _print({"restored": args.box})
    return 0


# ---------------------------------------------------------------------------
# Parser configuration (attached to the `counter` subparser of __main__)
# ---------------------------------------------------------------------------

def _add_state_dir(p: argparse.ArgumentParser, default: str = "var/counter") -> None:
    p.add_argument("--state-dir", default=os.environ.get("COUNTER_STATE_DIR", default),
                   help="counter state directory (JSON + hash-chained event log)")


def configure_counter_parser(cp: argparse.ArgumentParser) -> None:
    sub = cp.add_subparsers(dest="counter_command", required=True)

    p = sub.add_parser("demo", help="运行全部验收场景并生成报告/出入单")
    p.add_argument("--state-root", default="var/counter-demo")
    p.add_argument("--out-dir", default="artifacts/counter-demo")
    p.set_defaults(counter_func=cmd_demo)

    p = sub.add_parser("scenario", help="运行单个场景: canonical|negatives|scheduling|scheduling-timeout|fresh")
    p.add_argument("name", choices=sorted(SCENARIOS))
    _add_state_dir(p, default="")
    p.add_argument("--out-dir", default="")
    p.set_defaults(counter_func=cmd_scenario)

    p = sub.add_parser("bootstrap", help="用真实三票抽签建立领件事实+证据包（不执行对换）")
    _add_state_dir(p)
    p.add_argument("--kind", choices=["canonical", "scheduling"], default="canonical")
    p.set_defaults(counter_func=cmd_bootstrap)

    p = sub.add_parser("intake", help="同一入口递交外部老存根或经手人更正联（JSON 文件）")
    _add_state_dir(p)
    p.add_argument("--file", required=True)
    p.set_defaults(counter_func=cmd_intake)

    p = sub.add_parser("confirm", help="核对岗坐实一条更正（比对盒内实体标记）")
    _add_state_dir(p)
    p.add_argument("--correction-id", required=True)
    p.add_argument("--verifier", default="核对岗")
    p.add_argument("--at", default=None)
    p.set_defaults(counter_func=cmd_confirm)

    p = sub.add_parser("create-case", help="开立核对案并立即给出互领认定")
    _add_state_dir(p)
    p.add_argument("--case-id", required=True)
    p.add_argument("--sides-file", required=True, help="JSON 列表: [{party_id,stub_id,correction_id}]")
    p.add_argument("--at", default=None)
    p.set_defaults(counter_func=cmd_create_case)

    p = sub.add_parser("recheck", help="用当前实物/记录重新核验一个核对案")
    _add_state_dir(p)
    p.add_argument("--case-id", required=True)
    p.set_defaults(counter_func=cmd_recheck)

    p = sub.add_parser("arrange", help="安排对换: same_table 或 split_counters")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--case-id", required=True)
    p.add_argument("--mode", required=True, choices=["same_table", "split_counters"])
    p.add_argument("--at", default=None)
    p.add_argument("--venue", default="换领台")
    p.add_argument("--table", default="RT-1")
    p.add_argument("--deadline", default=None)
    p.add_argument("--public-no", default=None)
    p.set_defaults(counter_func=cmd_arrange)

    p = sub.add_parser("consent", help="记录某组对换同意/撤回")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--party", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--agree", action="store_true", help="同意对换")
    g.add_argument("--withdraw", action="store_true", help="撤回对换许可")
    p.add_argument("--at", default=None)
    p.add_argument("--by", default="")
    p.set_defaults(counter_func=cmd_consent)

    p = sub.add_parser("arrive", help="登记某组到桌/到柜")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--party", required=True)
    p.add_argument("--at", required=True)
    p.add_argument("--venue", default=None)
    p.set_defaults(counter_func=cmd_arrive)

    p = sub.add_parser("deposit", help="分柜模式：把承诺归还的盒封入东/西台唯一位置并出回单")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--party", required=True)
    p.add_argument("--box", required=True)
    p.add_argument("--counter", required=True, choices=["EAST", "WEST"])
    p.add_argument("--at", required=True)
    p.add_argument("--receipt-no", default=None)
    p.set_defaults(counter_func=cmd_deposit)

    p = sub.add_parser("refund-deposit", help="凭回单把封存盒原封退回交存人")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--receipt-no", required=True)
    p.add_argument("--at", required=True)
    p.set_defaults(counter_func=cmd_refund_deposit)

    p = sub.add_parser("handover", help="正式入口交还单件并出不重复收领号")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--box", required=True)
    p.add_argument("--at", required=True)
    p.add_argument("--collection-no", default=None)
    p.add_argument("--operator", default="换领台")
    p.add_argument("--venue", default=None)
    p.set_defaults(counter_func=cmd_handover)

    p = sub.add_parser("execute", help="过全部闸门后执行完整两件对换")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--at", required=True)
    p.add_argument("--operator", default="换领台")
    p.add_argument("--venue", default=None)
    p.add_argument("--collection", action="append", default=[],
                   help="可重复：BOX_NO=COLLECTION_NO 固定逐件收领号")
    p.set_defaults(counter_func=cmd_execute)

    p = sub.add_parser("deadline-check", help="按给定时点检查约定时限，超时置 EXPIRED")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--now", required=True)
    p.set_defaults(counter_func=cmd_deadline_check)

    p = sub.add_parser("timeout-return", help="超时后把封存原物按权属退回原领件人")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--at", required=True)
    p.set_defaults(counter_func=cmd_timeout_return)

    p = sub.add_parser("exchange", help="按交换号查两件前后保管人与出入单")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.set_defaults(counter_func=cmd_exchange_report)

    p = sub.add_parser("whereabouts", help="查两件当前位置与谁还需等待")
    _add_state_dir(p)
    p.add_argument("--exchange-id", required=True)
    p.add_argument("--now", default=None)
    p.set_defaults(counter_func=cmd_whereabouts)

    p = sub.add_parser("item", help="按收领号查单件交收")
    _add_state_dir(p)
    p.add_argument("--collection-no", required=True)
    p.set_defaults(counter_func=cmd_item_query)

    p = sub.add_parser("public-query", help="公开查询：只出招领号与受理状态")
    _add_state_dir(p)
    p.add_argument("--public-no", required=True)
    p.set_defaults(counter_func=cmd_public_query)

    p = sub.add_parser("claim-fact", help="查柜台登记的原领奖事实")
    _add_state_dir(p)
    p.add_argument("--claim-ref", required=True)
    p.set_defaults(counter_func=cmd_claim_fact)

    p = sub.add_parser("document-tree", help="回看同一领件的老存根与其更正联使用关系")
    _add_state_dir(p)
    p.add_argument("--claim-ref", required=True)
    p.set_defaults(counter_func=cmd_document_tree)

    p = sub.add_parser("slips", help="重写全部实物出入单文件")
    _add_state_dir(p)
    p.set_defaults(counter_func=cmd_slips)

    p = sub.add_parser("tamper-mark", help="演练控制：换掉某盒内实体标记")
    _add_state_dir(p)
    p.add_argument("--box", required=True)
    p.add_argument("--mark", required=True)
    p.add_argument("--at", default=None)
    p.set_defaults(counter_func=cmd_tamper_mark)

    p = sub.add_parser("restore-mark", help="演练控制：恢复原封存标记")
    _add_state_dir(p)
    p.add_argument("--box", required=True)
    p.add_argument("--original-mark", required=True)
    p.add_argument("--at", default=None)
    p.set_defaults(counter_func=cmd_restore_mark)


def run_counter(args: argparse.Namespace) -> int:
    try:
        return args.counter_func(args)
    except (CounterError, KeyError, FileNotFoundError, json.JSONDecodeError) as exc:
        return _fail(exc if isinstance(exc, CounterError) else CounterError(str(exc)))
