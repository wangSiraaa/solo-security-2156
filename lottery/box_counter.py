"""The box-swap counter (教具盒错领对换柜台).

This module is the *new counter* built on top of the public-draw service.  It
models the whole correction-and-exchange chain from the task brief:

1. The three-ticket draw (``lottery`` baseline) produces the real prize-claim
   facts (原领奖事实).  Each winning group is a legal original claimant.
2. A clerk's wrong box number survives as the immutable **original stub**
   (老存根 / 外部存根).  The handler's signed **correction slip** (更正联) is
   submitted through the *same intake entry* and is linked to that one stub and
   that one claim; the original is never rewritten and the original delivery
   is never counted twice.
3. The verification post (核对岗) concludes "the two groups really hold each
   other's boxes" only from ALL of: the two actual hand-overs, the original
   stubs plus original *and still-valid, confirmed* corrections, and the
   sealed inner physical marks (包装内的实体标记).  A matching surface name,
   a one-sided record, or a correction still pending verification can never
   produce an exchangeable order.
4. The exchange desk (换领台) re-checks the live evidence, both parties'
   current consent and the delivery arrangement, then formally hands over
   BOTH items through the same entry, issuing one unique, non-duplicate
   collection number (收领号) per physical item and an in/out slip (出入单).
5. Month-end asymmetric availability is served by two-counter split sealed
   storage with dual return receipts (双回单); a deadline past which the
   exchange cannot finish still lets every sealed original be returned to
   its lawful original claimant (原物可退).  Receiving only one wrong box is
   never a complete exchange.
6. Public lookup exposes only an anonymised lost-and-found number (招领号)
   and the acceptance status (受理状态) -- never a person.

Everything is standard-library only and every record is persisted as JSON +
a hash-chained event log under one state directory, so the counter commands
are rerunnable across processes and worktrees.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime
from typing import Any

from .crypto import digest, sha256_hex
from .models import Event, verify_event_chain

# ---------------------------------------------------------------------------
# Status vocabulary (Chinese labels are what the public query may show).
# ---------------------------------------------------------------------------

CORRECTION_PENDING = "PENDING"        # 更正仍在等核
CORRECTION_CONFIRMED = "CONFIRMED"    # 核对岗坐实
CORRECTION_REJECTED = "REJECTED"

CASE_OPEN = "OPEN"
CASE_VERIFIED = "VERIFIED"            # 确为两组互领
CASE_INSUFFICIENT = "INSUFFICIENT"    # 证据不足，不能组成可交换的单

EX_OPEN = "OPEN"
EX_READY = "READY"
EX_PARTIAL = "PARTIAL"
EX_COMPLETED = "COMPLETED"
EX_EXPIRED = "EXPIRED"
EX_REFUNDED = "EXPIRED_REFUNDED"
EX_BLOCKED = "BLOCKED"

MODE_TABLE = "same_table"             # 一张可约复核桌，同桌核物并对换
MODE_SPLIT = "split_counters"         # 两台分开接存，凭双回单继续交割

STATUS_LABELS = {
    EX_OPEN: "已受理",
    EX_READY: "核对通过·待交收",
    EX_PARTIAL: "部分交收",
    EX_COMPLETED: "已办结",
    EX_EXPIRED: "已超时",
    EX_REFUNDED: "超时已退原物",
    EX_BLOCKED: "不予启动",
}

COUNTERS = {
    "EAST": {"counter_id": "EAST", "name": "东台", "slot_id": "EAST-SEAL-1"},
    "WEST": {"counter_id": "WEST", "name": "西台", "slot_id": "WEST-SEAL-1"},
}


class CounterError(Exception):
    """Base class for counter rule violations."""


class EvidenceError(CounterError):
    """The evidence does not support the requested conclusion."""

    def __init__(self, message: str, errors: list[str] | None = None):
        super().__init__(message)
        self.errors = errors or [message]


class ExchangeBlocked(CounterError):
    """An exchange cannot start/continue because a live gate failed."""

    def __init__(self, message: str, reasons: list[str] | None = None):
        super().__init__(message)
        self.reasons = reasons or [message]


class ExchangeNotReady(CounterError):
    """The arrangement is not yet ready (e.g. only one box received)."""


class DuplicateCollection(CounterError):
    """A collection number is reused or an item is handed over twice."""


class SlotOccupied(CounterError):
    """A counter's single sealing position is already occupied."""


class UnknownRecord(CounterError):
    pass


# ---------------------------------------------------------------------------
# Signing primitive for handler correction slips (deterministic, stdlib).
# ---------------------------------------------------------------------------

CORRECTION_SIGN_DOMAIN = "correction-sign-v1"


def correction_signature(
    *,
    correction_id: str,
    stub_id: str,
    claim_ref: str,
    handler_id: str,
    to_box_no: str,
    signed_at: str,
) -> str:
    """The handler's signature over the correction's binding fields."""
    return digest(
        {
            "domain": CORRECTION_SIGN_DOMAIN,
            "correction_id": correction_id,
            "stub_id": stub_id,
            "claim_ref": claim_ref,
            "handler_id": handler_id,
            "to_box_no": to_box_no,
            "signed_at": signed_at,
        }
    )


def signed_correction_doc(
    *,
    correction_id: str,
    stub_id: str,
    claim_ref: str,
    handler_id: str,
    from_box_no: str,
    to_box_no: str,
    signed_at: str,
    note: str = "",
) -> dict[str, Any]:
    """Build a complete, handler-signed correction document for intake."""
    sig = correction_signature(
        correction_id=correction_id,
        stub_id=stub_id,
        claim_ref=claim_ref,
        handler_id=handler_id,
        to_box_no=to_box_no,
        signed_at=signed_at,
    )
    return {
        "type": "correction",
        "correction_id": correction_id,
        "stub_id": stub_id,
        "claim_ref": claim_ref,
        "handler_id": handler_id,
        "from_box_no": from_box_no,
        "to_box_no": to_box_no,
        "signed_at": signed_at,
        "signature": sig,
        "note": note,
    }


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def mark_hash(mark: str) -> str:
    """SHA-256 of a physical inner-mark token encoded as UTF-8."""
    return sha256_hex(str(mark).encode("utf-8"))


def _safe_name(token: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in str(token))


# ---------------------------------------------------------------------------
# Persistent counter desk
# ---------------------------------------------------------------------------

class CounterDesk:
    """Authoritative counter state; one directory per run/scenario."""

    def __init__(self, state_dir: str, slip_dir: str | None = None):
        self.state_dir = os.path.abspath(state_dir)
        self.slip_dir = slip_dir or os.path.join(self.state_dir, "slips")
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.slip_dir, exist_ok=True)
        self.state_path = os.path.join(self.state_dir, "counter_state.json")
        self.event_path = os.path.join(self.state_dir, "counter_events.jsonl")
        self.events: list[dict[str, Any]] = []
        self.state: dict[str, Any] = self._load_state()
        self._load_events()

    # -- persistence -------------------------------------------------------
    def _fresh_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "seq": 0,
            "parties": {},
            "claims": {},
            "boxes": {},
            "stubs": {},
            "corrections": {},
            "cases": {},
            "exchanges": {},
            "counters": {cid: dict(c, slot_box={c["slot_id"]: None}) for cid, c in COUNTERS.items()},
            "slot_index": {
                c["slot_id"]: {"counter_id": c["counter_id"], "name": c["name"]}
                for c in COUNTERS.values()
            },
            "public_index": {},
            "collection_index": {},
            "receipt_index": {},
        }

    def _load_state(self) -> dict[str, Any]:
        if os.path.exists(self.state_path):
            with open(self.state_path, "r", encoding="utf-8") as fh:
                state = json.load(fh)
            for cid, c in COUNTERS.items():
                state.setdefault("counters", {}).setdefault(
                    cid, dict(c, slot_box={c["slot_id"]: None})
                )
                state["counters"][cid].setdefault("slot_box", {c["slot_id"]: None})
            state.setdefault("slot_index", {})
            return state
        return self._fresh_state()

    def _save_state(self) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, sort_keys=True, indent=2, ensure_ascii=False)
        os.replace(tmp, self.state_path)

    def _load_events(self) -> None:
        if not os.path.exists(self.event_path):
            return
        rows = []
        with open(self.event_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        ok, detail = verify_event_chain(rows)
        if not ok:
            raise CounterError(f"counter event chain broken: {detail}")
        self.events = rows

    def verify_event_chain(self) -> tuple[bool, str | None]:
        return verify_event_chain(self.events)

    def _emit(self, type_: str, data: dict[str, Any]) -> dict[str, Any]:
        prev = self.events[-1]["hash"] if self.events else ""
        ev = Event(seq=len(self.events), type=type_, data=data, prev_hash=prev).finalize()
        row = ev.to_dict()
        self.events.append(row)
        with open(self.event_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    def event_log(self) -> list[dict[str, Any]]:
        return [dict(e) for e in self.events]

    # -- id helpers --------------------------------------------------------
    def new_id(self, prefix: str, explicit: str | None = None) -> str:
        if explicit:
            return explicit
        self.state["seq"] += 1
        return f"{prefix}-{secrets.token_hex(4).upper()}-{self.state['seq']:04d}"

    def _unique_public_no(self, explicit: str | None = None) -> str:
        if explicit:
            if explicit in self.state["public_index"]:
                raise CounterError(f"public number {explicit!r} already used")
            return explicit
        while True:
            no = "JL-" + secrets.token_hex(4).upper()
            if no not in self.state["public_index"]:
                return no

    def _unique_collection_no(self, explicit: str | None = None) -> str:
        if explicit:
            if explicit in self.state["collection_index"]:
                raise DuplicateCollection(f"collection number {explicit!r} already issued")
            return explicit
        while True:
            no = "SL-" + secrets.token_hex(6).upper()
            if no not in self.state["collection_index"]:
                return no

    def _unique_receipt_no(self, explicit: str | None = None) -> str:
        if explicit:
            if explicit in self.state["receipt_index"]:
                raise CounterError(f"return receipt {explicit!r} already used")
            return explicit
        while True:
            no = "RR-" + secrets.token_hex(6).upper()
            if no not in self.state["receipt_index"]:
                return no

    # -- small lookups -----------------------------------------------------
    def claim(self, claim_ref: str) -> dict[str, Any]:
        try:
            return self.state["claims"][claim_ref]
        except KeyError:
            raise UnknownRecord(f"unknown claim fact {claim_ref!r}") from None

    def box(self, box_no: str) -> dict[str, Any]:
        try:
            return self.state["boxes"][box_no]
        except KeyError:
            raise UnknownRecord(f"unknown box {box_no!r}") from None

    def stub(self, stub_id: str) -> dict[str, Any]:
        try:
            return self.state["stubs"][stub_id]
        except KeyError:
            raise UnknownRecord(f"unknown original stub {stub_id!r}") from None

    def correction(self, correction_id: str) -> dict[str, Any]:
        try:
            return self.state["corrections"][correction_id]
        except KeyError:
            raise UnknownRecord(f"unknown correction {correction_id!r}") from None

    def case(self, case_id: str) -> dict[str, Any]:
        try:
            return self.state["cases"][case_id]
        except KeyError:
            raise UnknownRecord(f"unknown case {case_id!r}") from None

    def exchange(self, exchange_id: str) -> dict[str, Any]:
        try:
            return self.state["exchanges"][exchange_id]
        except KeyError:
            raise UnknownRecord(f"unknown exchange {exchange_id!r}") from None

    def current_holder(self, box_no: str) -> dict[str, str]:
        chain = self.box(box_no)["custody"]
        if not chain:
            return {"kind": "UNKNOWN", "id": ""}
        return dict(chain[-1]["to"])

    def holder_label(self, holder: dict[str, str]) -> str:
        kind, hid = holder.get("kind", ""), holder.get("id", "")
        if kind == "PARTY":
            p = self.state["parties"].get(hid)
            return p["name"] if p else f"组:{hid}"
        if kind == "OWNER":
            p = self.state["parties"].get(hid)
            return f"{p['name']}（原领件人）" if p else f"原领件人:{hid}"
        if kind == "COUNTER_SLOT":
            slot = self.state["slot_index"].get(hid)
            return f"{slot['name']}封存位 {hid}" if slot else f"柜台封存位:{hid}"
        if kind == "TABLE":
            return f"复核桌 {hid}"
        if kind == "PACKING":
            return "包装封存（未交付）"
        if kind == "DESK":
            return "换领台"
        return hid or "未知"

    # -- registration of the draw facts and physical boxes ----------------
    def register_party(self, party_id: str, name: str, note: str = "") -> dict[str, Any]:
        if party_id in self.state["parties"]:
            return self.state["parties"][party_id]
        party = {"party_id": party_id, "name": name, "note": note}
        self.state["parties"][party_id] = party
        self._emit("PARTY_REGISTERED", party)
        self._save_state()
        return party

    def register_claim_fact(
        self,
        *,
        claim_ref: str,
        round_id: str,
        ticket_id: str,
        household_id: str,
        party_id: str,
        receipt_id: str,
        receipt_hash: str,
    ) -> dict[str, Any]:
        """Record the *original* prize-claim fact from the draw ledger.

        This is a fact import, not a new delivery: the lottery ledger already
        holds the one settlement per reservation.  Re-importing the same claim
        returns the existing record and never increments a delivery count.
        """
        existing = self.state["claims"].get(claim_ref)
        if existing is not None:
            return existing
        if party_id not in self.state["parties"]:
            raise CounterError(f"party {party_id!r} must be registered before its claim")
        fact = {
            "claim_ref": claim_ref,
            "round_id": round_id,
            "ticket_id": ticket_id,
            "household_id": household_id,
            "party_id": party_id,
            "receipt_id": receipt_id,
            "receipt_hash": receipt_hash,
            "delivery_count": 1,  # 原交货只有一次
        }
        self.state["claims"][claim_ref] = fact
        self._emit("CLAIM_FACT_REGISTERED", fact)
        self._save_state()
        return fact

    def register_box(
        self,
        *,
        box_no: str,
        surface_name: str,
        owner_party: str,
        inner_mark: str,
        at: str | None = None,
    ) -> dict[str, Any]:
        """Register a physical box with its sealed inner mark.

        ``inner_mark`` is the physical marker placed inside the packaging at
        packing time; only its SHA-256 hash is the sealed attestation.  The
        box's live ``current_mark`` starts equal to the sealed one.
        """
        if box_no in self.state["boxes"]:
            return self.state["boxes"][box_no]
        if owner_party not in self.state["parties"]:
            raise CounterError(f"owner party {owner_party!r} unknown")
        sealed_hash = mark_hash(inner_mark)
        box = {
            "box_no": box_no,
            "surface_name": surface_name,  # 盒面同名只是弱信号，不参与权属判定
            "owner_party": owner_party,
            "sealed_mark_hash": sealed_hash,
            "current_mark": inner_mark,
            "mark_intact": True,
            "custody": [],
        }
        self.state["boxes"][box_no] = box
        self._move(
            box_no,
            at=at or now_iso(),
            action="PACKED",
            frm={"kind": "PACKING", "id": "packing"},
            to={"kind": "PACKING", "id": "packing"},
            note="包装内实体标记已封存",
        )
        self._emit(
            "BOX_PACKED",
            {"box_no": box_no, "owner_party": owner_party, "sealed_mark_hash": sealed_hash},
        )
        self._save_state()
        return box

    def record_original_handover(
        self,
        box_no: str,
        party_id: str,
        *,
        at: str,
        stub_id: str = "",
        note: str = "散场原交付：实际被该组领走（错领）",
    ) -> dict[str, Any]:
        """The original 交手: a group physically walked away with this box."""
        if party_id not in self.state["parties"]:
            raise CounterError(f"party {party_id!r} unknown")
        self._move(
            box_no,
            at=at,
            action="ORIGINAL_HANDOVER",
            frm={"kind": "DESK", "id": "原交付台"},
            to={"kind": "PARTY", "id": party_id},
            party=party_id,
            ref=stub_id,
            note=note,
        )
        self._emit(
            "ORIGINAL_HANDOVER_RECORDED",
            {"box_no": box_no, "party_id": party_id, "stub_id": stub_id, "at": at},
        )
        self._save_state()
        return self.box(box_no)

    def tamper_mark(self, box_no: str, new_mark: str, *, at: str | None = None) -> None:
        """Drill control: swap the physical marker inside one box."""
        box = self.box(box_no)
        box["current_mark"] = new_mark
        box["mark_intact"] = mark_hash(new_mark) == box["sealed_mark_hash"]
        self._emit(
            "PHYSICAL_MARK_CHANGED",
            {"box_no": box_no, "new_mark_hash": mark_hash(new_mark), "at": at or now_iso()},
        )
        self._save_state()

    def restore_mark(self, box_no: str, *, at: str | None = None) -> None:
        """Drill control: restore the original sealed inner mark."""
        box = self.box(box_no)
        # The sealed mark token is not stored in plaintext; scenarios restore
        # via the original value supplied here through the dedicated helper.
        raise CounterError("use restore_sealed_mark(box_no, original_mark)")

    def restore_sealed_mark(self, box_no: str, original_mark: str, *, at: str | None = None) -> None:
        box = self.box(box_no)
        if mark_hash(original_mark) != box["sealed_mark_hash"]:
            raise EvidenceError("restored mark does not match the sealed packing hash")
        box["current_mark"] = original_mark
        box["mark_intact"] = True
        self._emit(
            "PHYSICAL_MARK_RESTORED",
            {"box_no": box_no, "at": at or now_iso()},
        )
        self._save_state()

    # -- custody move ledger ----------------------------------------------
    def _move(
        self,
        box_no: str,
        *,
        at: str,
        action: str,
        frm: dict[str, str],
        to: dict[str, str],
        party: str = "",
        ref: str = "",
        note: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        box = self.box(box_no)
        move = {
            "seq": len(box["custody"]),
            "at": at,
            "action": action,
            "from": dict(frm),
            "to": dict(to),
            "party": party,
            "ref": ref,
            "note": note,
        }
        if extra:
            move.update(extra)
        box["custody"].append(move)
        return move

    def custody_snapshot(self) -> dict[str, str]:
        """Hashable snapshot of every box's current custodian (for gates)."""
        return {b: self.holder_label(self.current_holder(b)) for b in self.state["boxes"]}

    # -- the single formal intake entry: stubs AND corrections --------------
    def intake_document(self, doc: dict[str, Any], *, at: str | None = None) -> dict[str, Any]:
        """Submit either an external original stub or a handler correction.

        Both document kinds enter through this one entry (同一入口).  The
        intake only records evidence; it never settles or delivers anything.
        """
        kind = doc.get("type")
        if kind == "external_stub":
            return self._intake_stub(doc, at=at or now_iso())
        if kind == "correction":
            return self._intake_correction(doc, at=at or now_iso())
        raise CounterError(f"unknown document type {kind!r}")

    def _intake_stub(self, doc: dict[str, Any], *, at: str) -> dict[str, Any]:
        stub_id = self.new_id("STUB", doc.get("stub_id"))
        claim_ref = doc["claim_ref"]
        fact = self.claim(claim_ref)
        party_id = doc["party_id"]
        if party_id != fact["party_id"]:
            raise EvidenceError(
                f"stub party {party_id!r} does not match the original claim fact "
                f"party {fact['party_id']!r}"
            )
        recorded_box_no = str(doc["recorded_box_no"])
        stub = {
            "stub_id": stub_id,
            "kind": "external_original",
            "claim_ref": claim_ref,
            "party_id": party_id,
            "clerk": doc.get("clerk", ""),
            "handler_id": doc["handler_id"],
            "recorded_box_no": recorded_box_no,  # 柜员抄错的盒号（原样保留）
            "created_at": doc.get("created_at", at),
            "source": "counter-external-intake",
            "status": "ORIGINAL",
            "correction_ids": [],
            "note": doc.get("note", ""),
        }
        stub["doc_hash"] = digest(
            {k: v for k, v in stub.items() if k not in ("doc_hash", "correction_ids")}
        )
        if stub_id in self.state["stubs"]:
            raise CounterError(f"stub {stub_id!r} already exists")
        self.state["stubs"][stub_id] = stub
        self._emit(
            "EXTERNAL_STUB_INGESTED",
            {
                "stub_id": stub_id,
                "claim_ref": claim_ref,
                "party_id": party_id,
                "recorded_box_no": recorded_box_no,
                "doc_hash": stub["doc_hash"],
            },
        )
        self._save_state()
        return stub

    def _intake_correction(self, doc: dict[str, Any], *, at: str) -> dict[str, Any]:
        correction_id = self.new_id("CORR", doc.get("correction_id"))
        stub_id = doc["stub_id"]
        stub = self.stub(stub_id)
        claim_ref = doc["claim_ref"]
        if claim_ref != stub["claim_ref"]:
            raise EvidenceError(
                "correction must belong to the same claim as its original stub "
                f"(correction {claim_ref!r} vs stub {stub['claim_ref']!r})"
            )
        handler_id = doc["handler_id"]
        if handler_id != stub["handler_id"]:
            raise EvidenceError(
                "correction must be signed by the original handling clerk "
                f"(stub handler {stub['handler_id']!r}, correction signer {handler_id!r})"
            )
        signed_at = doc.get("signed_at", at)
        expected_sig = correction_signature(
            correction_id=correction_id,
            stub_id=stub_id,
            claim_ref=claim_ref,
            handler_id=handler_id,
            to_box_no=str(doc["to_box_no"]),
            signed_at=signed_at,
        )
        if not secrets.compare_digest(str(doc.get("signature", "")), expected_sig):
            raise EvidenceError("correction signature does not verify against its binding fields")
        corr = {
            "correction_id": correction_id,
            "kind": "correction",
            "stub_id": stub_id,
            "stub_hash": stub["doc_hash"],  # 使用关系绑定到这份原件
            "claim_ref": claim_ref,
            "party_id": stub["party_id"],
            "handler_id": handler_id,
            "from_box_no": str(doc.get("from_box_no", stub["recorded_box_no"])),
            "to_box_no": str(doc["to_box_no"]),
            "signed_at": signed_at,
            "signature": doc["signature"],
            "state": CORRECTION_PENDING,  # 入库时仍在等核
            "revoked": False,
            "verified_by": "",
            "verified_at": "",
            "observed_mark": "",
            "observed_mark_hash": "",
            "note": doc.get("note", ""),
        }
        corr["doc_hash"] = digest({k: v for k, v in corr.items() if k != "doc_hash"})
        if correction_id in self.state["corrections"]:
            raise CounterError(f"correction {correction_id!r} already exists")
        self.state["corrections"][correction_id] = corr
        stub.setdefault("correction_ids", []).append(correction_id)
        self._emit(
            "CORRECTION_SUBMITTED",
            {
                "correction_id": correction_id,
                "stub_id": stub_id,
                "claim_ref": claim_ref,
                "to_box_no": corr["to_box_no"],
                "state": CORRECTION_PENDING,
            },
        )
        self._save_state()
        return corr

    def confirm_correction(
        self,
        correction_id: str,
        verifier: str,
        *,
        at: str | None = None,
        observed_mark: str | None = None,
    ) -> dict[str, Any]:
        """核对岗坐实一条更正：比对更正盒号、盒内实体标记与封存哈希。"""
        corr = self.correction(correction_id)
        if corr["state"] != CORRECTION_PENDING:
            raise CounterError(
                f"correction {correction_id!r} is {corr['state']}; only PENDING can be confirmed"
            )
        box = self.box(corr["to_box_no"])
        mark = observed_mark if observed_mark is not None else box["current_mark"]
        mh = mark_hash(mark)
        if mh != box["sealed_mark_hash"]:
            raise EvidenceError(
                f"correction {correction_id!r} cannot be confirmed: inner mark of "
                f"box {box['box_no']} does not match the sealed packing mark"
            )
        corr["state"] = CORRECTION_CONFIRMED
        corr["verified_by"] = verifier
        corr["verified_at"] = at or now_iso()
        corr["observed_mark"] = mark
        corr["observed_mark_hash"] = mh
        self._emit(
            "CORRECTION_CONFIRMED",
            {
                "correction_id": correction_id,
                "box_no": box["box_no"],
                "verifier": verifier,
                "observed_mark_hash": mh,
            },
        )
        self._save_state()
        return corr

    # -- verification post: is this really a mutual swap? ------------------
    def create_case(self, case_id: str, sides: list[dict[str, str]], *, at: str | None = None) -> dict[str, Any]:
        """Register a verification case with two sides.

        Each side is ``{"party_id", "stub_id", "correction_id"}``.  The
        verdict is computed immediately from live evidence.
        """
        cid = self.new_id("CASE", case_id)
        case = {
            "case_id": cid,
            "created_at": at or now_iso(),
            "status": CASE_OPEN,
            "sides": [dict(s) for s in sides],
            "verifier": "",
            "verified_at": "",
            "verdict": {},
        }
        self.state["cases"][cid] = case
        verdict = self.evaluate_case(cid)
        case["status"] = CASE_VERIFIED if verdict["is_mutual_swap"] else CASE_INSUFFICIENT
        case["verified_at"] = at or now_iso()
        self._emit(
            "CASE_EVALUATED",
            {"case_id": cid, "status": case["status"], "errors": verdict["errors"]},
        )
        self._save_state()
        return case

    def evaluate_case(self, case_id: str, *, verifier: str = "核对岗") -> dict[str, Any]:
        """Recompute the mutual-swap verdict from current evidence (no trust)."""
        case = self.case(case_id)
        checks: dict[str, bool] = {}
        errors: list[str] = []
        committed: dict[str, dict[str, str]] = {}

        sides = case["sides"]
        checks["two_sides_present"] = len(sides) == 2
        if len(sides) != 2:
            errors.append(f"需要两笔实际交手（两边），实际 {len(sides)} 边")

        seen_parties: set[str] = set()
        seen_boxes: set[str] = set()
        side_results: list[dict[str, Any]] = []
        for i, side in enumerate(sides):
            tag = f"side{i + 1}"
            pid = side.get("party_id", "")
            sid = side.get("stub_id", "")
            cid_ = side.get("correction_id", "")
            try:
                stub = self.stub(sid)
            except UnknownRecord:
                checks[f"{tag}_stub_present"] = False
                errors.append(f"{tag}: 原存根 {sid!r} 不存在")
                continue
            try:
                corr = self.correction(cid_)
            except UnknownRecord:
                checks[f"{tag}_correction_present"] = False
                errors.append(f"{tag}: 更正联 {cid_!r} 不存在")
                continue

            ok = True
            checks[f"{tag}_stub_integrity"] = (
                stub.get("doc_hash")
                == digest(
                    {k: v for k, v in stub.items() if k not in ("doc_hash", "correction_ids")}
                )
            )
            ok &= checks[f"{tag}_stub_integrity"]
            if not checks[f"{tag}_stub_integrity"]:
                errors.append(f"{tag}: 原存根 {sid} 内容哈希不符（原件被改动）")

            fact = self.state["claims"].get(stub["claim_ref"])
            checks[f"{tag}_claim_fact_present"] = fact is not None
            ok &= checks[f"{tag}_claim_fact_present"]
            if fact is None:
                errors.append(f"{tag}: 存根关联的原领奖事实 {stub['claim_ref']!r} 不存在")
            checks[f"{tag}_party_matches_claim"] = (
                fact is not None and pid == stub["party_id"] == fact["party_id"]
            )
            ok &= checks[f"{tag}_party_matches_claim"]
            if not checks[f"{tag}_party_matches_claim"]:
                errors.append(f"{tag}: 领件人/存根/原领奖事实的组别不一致")

            checks[f"{tag}_correction_links_stub"] = corr["stub_id"] == sid
            checks[f"{tag}_correction_same_claim"] = corr["claim_ref"] == stub["claim_ref"]
            checks[f"{tag}_correction_signed_by_handler"] = (
                corr["handler_id"] == stub["handler_id"]
            )
            sig_ok = False
            try:
                expected = correction_signature(
                    correction_id=corr["correction_id"],
                    stub_id=corr["stub_id"],
                    claim_ref=corr["claim_ref"],
                    handler_id=corr["handler_id"],
                    to_box_no=corr["to_box_no"],
                    signed_at=corr["signed_at"],
                )
                sig_ok = secrets.compare_digest(corr.get("signature", ""), expected)
            except Exception:  # noqa: BLE001
                sig_ok = False
            checks[f"{tag}_correction_signature_valid"] = sig_ok
            checks[f"{tag}_correction_confirmed"] = corr["state"] == CORRECTION_CONFIRMED
            checks[f"{tag}_correction_still_valid"] = (
                corr["state"] == CORRECTION_CONFIRMED and not corr.get("revoked", False)
            )
            for name, detail in (
                ("correction_links_stub", "更正联未绑定原存根"),
                ("correction_same_claim", "更正联与原存根不是同一领件"),
                ("correction_signed_by_handler", "更正联不是原经手人签署"),
                ("correction_signature_valid", "更正联签名校验失败"),
                ("correction_confirmed", "更正仍在等核（PENDING），不能组成可交换的单"),
                ("correction_still_valid", "更正存根已失效"),
            ):
                if not checks[f"{tag}_{name}"]:
                    errors.append(f"{tag}: {detail}")
                    ok = False

            box_no = corr["to_box_no"]
            try:
                box = self.box(box_no)
            except UnknownRecord:
                checks[f"{tag}_physical_box_present"] = False
                errors.append(f"{tag}: 更正盒号 {box_no!r} 没有对应实物")
                continue
            checks[f"{tag}_corrected_box_matches_physical"] = box["box_no"] == box_no
            mark_ok = mark_hash(box["current_mark"]) == box["sealed_mark_hash"]
            checks[f"{tag}_mark_sealed_intact"] = mark_ok
            if not mark_ok:
                errors.append(f"{tag}: 盒 {box_no} 内实体标记与包装封存哈希不一致（标记被换）")
            confirm_mark_ok = (
                corr.get("observed_mark_hash") == box["sealed_mark_hash"]
            )
            checks[f"{tag}_confirmation_mark_matches"] = confirm_mark_ok
            if not confirm_mark_ok:
                errors.append(f"{tag}: 核对岗当时核验的标记与封存记录不符")

            holder = self.current_holder(box_no)
            hk, hid = holder.get("kind", ""), holder.get("id", "")
            # The identity/ownership verdict only needs the box to be on the
            # return chain: still with the committed returning party
            # (same-table), sealed in a counter slot (split storage), or
            # already delivered to its lawful owner.  Exact positioning for
            # execution is enforced by the exchange readiness/hand-over gates.
            if hk == "PARTY":
                custody_ok = hid == pid
                custody_note = "" if custody_ok else f"盒在 {hid} 手中而非承诺归还人 {pid}"
            elif hk == "COUNTER_SLOT":
                custody_ok = True
                custody_note = "盒已进入柜台封存归还链"
            elif hk == "OWNER":
                custody_ok = hid == box["owner_party"]
                custody_note = "" if custody_ok else "盒已交给非法定原领件人"
            else:
                custody_ok = False
                custody_note = "保管位置未知"
            checks[f"{tag}_custody_location_consistent"] = custody_ok
            if not custody_ok:
                errors.append(
                    f"{tag}: 盒 {box_no} 的保管位置不在归还链条上"
                    f"（现保管：{self.holder_label(holder)}；{custody_note}）"
                )
            holds = custody_ok
            cross = box["owner_party"] != pid
            checks[f"{tag}_box_belongs_to_other_party"] = cross
            if not cross:
                errors.append(f"{tag}: 盒 {box_no} 的法定原领件人就是 {pid}，不构成互领")

            if pid:
                seen_parties.add(pid)
            seen_boxes.add(box_no)
            committed[pid] = {
                "box_no": box_no,
                "return_to_owner_party": box["owner_party"],
                "surface_name": box["surface_name"],
            }
            side_results.append(
                {
                    "party_id": pid,
                    "stub_id": sid,
                    "correction_id": cid_,
                    "box_no": box_no,
                    "owner_party": box["owner_party"],
                    "current_custodian": self.holder_label(holder),
                    "side_ok": ok and mark_ok and holds and cross and confirm_mark_ok,
                }
            )

        checks["two_distinct_parties"] = len(seen_parties) == 2
        checks["two_distinct_boxes"] = len(seen_boxes) == 2
        checks["cross_ownership"] = False
        if len(side_results) == 2 and all(s["side_ok"] for s in side_results):
            a, b = side_results
            checks["cross_ownership"] = (
                a["owner_party"] == b["party_id"] and b["owner_party"] == a["party_id"]
            )
            if not checks["cross_ownership"]:
                errors.append("两边盒的法定权属不是交叉对应，不能认定为同两组互领")
        else:
            if len(sides) == 2:
                errors.append("存在单边证据不足或实物/记录不一致（单边看起来没错也不能成单）")

        is_swap = all(checks.values()) and not errors
        verdict = {
            "is_mutual_swap": is_swap,
            "checks": checks,
            "errors": errors,
            "committed_returns": committed,
            "sides": side_results,
            "conclusion": (
                "认定为同两组互领对方教具盒：每个合法领件人当前承诺归还其手中对方原盒"
                if is_swap
                else "证据不足以认定互领，不得开立交换单"
            ),
        }
        case["verdict"] = verdict
        case["verifier"] = verifier
        return verdict

    def refresh_case(self, case_id: str, *, verifier: str = "核对岗") -> dict[str, Any]:
        verdict = self.evaluate_case(case_id, verifier=verifier)
        case = self.case(case_id)
        case["status"] = CASE_VERIFIED if verdict["is_mutual_swap"] else CASE_INSUFFICIENT
        case["verified_at"] = now_iso()
        self._emit(
            "CASE_RECHECKED",
            {"case_id": case_id, "status": case["status"], "errors": verdict["errors"]},
        )
        self._save_state()
        return case

    def require_verified_case(self, case_id: str) -> dict[str, Any]:
        case = self.refresh_case(case_id)
        if case["status"] != CASE_VERIFIED:
            raise EvidenceError(
                f"case {case_id!r} is not a verified mutual swap",
                case["verdict"].get("errors", []),
            )
        return case

    # -- consents ----------------------------------------------------------
    def record_consent(
        self,
        exchange_id: str,
        party_id: str,
        agree: bool,
        *,
        at: str | None = None,
        by: str = "",
    ) -> dict[str, Any]:
        ex = self.exchange(exchange_id)
        if party_id not in self.state["parties"]:
            raise CounterError(f"unknown party {party_id!r}")
        rec = {"agree": bool(agree), "at": at or now_iso(), "by": by or party_id}
        ex.setdefault("consents", {})[party_id] = rec
        self._emit(
            "CONSENT_RECORDED",
            {"exchange_id": exchange_id, "party_id": party_id, "agree": agree, "at": rec["at"]},
        )
        self._save_state()
        return rec

    def _consent_ok(self, ex: dict[str, Any], party_ids: list[str]) -> tuple[bool, list[str]]:
        reasons = []
        for pid in party_ids:
            rec = ex.get("consents", {}).get(pid)
            if rec is None:
                reasons.append(f"组别 {pid} 尚未表达对换同意")
            elif not rec.get("agree"):
                reasons.append(f"组别 {pid} 已撤回/拒绝本次对换许可")
        return not reasons, reasons

    # -- arrangement -------------------------------------------------------
    def arrange_exchange(
        self,
        exchange_id: str,
        case_id: str,
        mode: str,
        *,
        at: str | None = None,
        venue: str = "换领台",
        table_id: str = "RT-1",
        deadline: str | None = None,
        public_no: str | None = None,
    ) -> dict[str, Any]:
        if mode not in (MODE_TABLE, MODE_SPLIT):
            raise CounterError(f"unknown arrangement mode {mode!r}")
        case = self.require_verified_case(case_id)
        ex_id = self.new_id("EX", exchange_id)
        pno = self._unique_public_no(public_no)
        party_ids = [s["party_id"] for s in case["sides"]]
        ex = {
            "exchange_id": ex_id,
            "case_id": case_id,
            "mode": mode,
            "venue": venue,
            "table_id": table_id if mode == MODE_TABLE else "",
            "deadline": deadline,
            "created_at": at or now_iso(),
            "status": EX_OPEN,
            "public_no": pno,
            "party_ids": party_ids,
            "consents": {},
            "arrivals": {},
            "deposits": [],
            "handovers": [],
            "collection_numbers": [],
            "return_receipts": [],
            "completed_at": "",
        }
        self.state["exchanges"][ex_id] = ex
        self.state["public_index"][pno] = ex_id
        self._emit(
            "EXCHANGE_ARRANGED",
            {
                "exchange_id": ex_id,
                "case_id": case_id,
                "mode": mode,
                "public_no": pno,
                "deadline": deadline,
            },
        )
        self._save_state()
        return ex

    def register_arrival(
        self, exchange_id: str, party_id: str, *, at: str, venue: str | None = None
    ) -> dict[str, Any]:
        ex = self.exchange(exchange_id)
        ex.setdefault("arrivals", {})[party_id] = {
            "at": at,
            "venue": venue or ex.get("venue", "换领台"),
        }
        self._emit(
            "PARTY_ARRIVED",
            {"exchange_id": exchange_id, "party_id": party_id, "at": at,
             "venue": venue or ex.get("venue")},
        )
        self._save_state()
        return ex["arrivals"][party_id]

    # -- split-counter sealed storage with dual receipts -------------------
    def deposit_box(
        self,
        exchange_id: str,
        party_id: str,
        box_no: str,
        counter_id: str,
        *,
        at: str,
        receipt_no: str | None = None,
    ) -> dict[str, Any]:
        ex = self.exchange(exchange_id)
        if ex["mode"] != MODE_SPLIT:
            raise CounterError("deposit_box only applies to split_counters arrangements")
        case = self.require_verified_case(ex["case_id"])  # live re-check incl. marks
        committed = case["verdict"]["committed_returns"].get(party_id)
        if not committed or committed["box_no"] != box_no:
            raise EvidenceError(
                f"party {party_id!r} is not committed to return box {box_no!r} in this case"
            )
        holder = self.current_holder(box_no)
        if holder != {"kind": "PARTY", "id": party_id}:
            raise ExchangeNotReady(
                f"box {box_no} is not currently held by {party_id} "
                f"({self.holder_label(holder)}); cannot seal-deposit it"
            )
        if counter_id not in self.state["counters"]:
            raise CounterError(f"unknown counter {counter_id!r}")
        counter = self.state["counters"][counter_id]
        slot_id = counter["slot_id"]
        if counter["slot_box"].get(slot_id):
            raise SlotOccupied(
                f"{counter['name']}封存位 {slot_id} 已封存盒 {counter['slot_box'][slot_id]}；"
                "两处各只有一个可封存位置"
            )
        for d in ex["deposits"]:
            if d["box_no"] == box_no:
                raise CounterError(f"box {box_no} already deposited under this exchange")
        rr = self._unique_receipt_no(receipt_no)
        counter["slot_box"][slot_id] = box_no
        self._move(
            box_no,
            at=at,
            action="SEALED_DEPOSIT",
            frm={"kind": "PARTY", "id": party_id},
            to={"kind": "COUNTER_SLOT", "id": slot_id},
            party=party_id,
            ref=rr,
            note=f"交存{counter['name']}封存（唯一位置），凭回单 {rr} 继续交割",
            extra={"counter_id": counter_id, "receipt_no": rr},
        )
        deposit = {
            "receipt_no": rr,
            "party_id": party_id,
            "box_no": box_no,
            "counter_id": counter_id,
            "slot_id": slot_id,
            "at": at,
            "refunded": False,
        }
        ex["deposits"].append(deposit)
        ex["return_receipts"].append(rr)
        self.state["receipt_index"][rr] = exchange_id
        self._emit(
            "BOX_SEALED_DEPOSITED",
            {"exchange_id": exchange_id, **deposit},
        )
        self._write_slip(box_no)
        self._save_state()
        return deposit

    def refund_deposit_to_depositor(
        self, exchange_id: str, receipt_no: str, *, at: str, operator: str = "柜台"
    ) -> dict[str, Any]:
        """Return a sealed box to the depositing party against its 回单."""
        ex = self.exchange(exchange_id)
        deposit = next((d for d in ex["deposits"] if d["receipt_no"] == receipt_no), None)
        if deposit is None:
            raise UnknownRecord(f"return receipt {receipt_no!r} not found on exchange {exchange_id}")
        if deposit["refunded"]:
            raise DuplicateCollection(f"receipt {receipt_no!r} already refunded")
        box_no = deposit["box_no"]
        slot_id = deposit["slot_id"]
        counter = self.state["counters"][deposit["counter_id"]]
        if counter["slot_box"].get(slot_id) != box_no:
            raise CounterError("slot does not hold the deposited box")
        counter["slot_box"][slot_id] = None
        deposit["refunded"] = True
        self._move(
            box_no,
            at=at,
            action="DEPOSIT_REFUND",
            frm={"kind": "COUNTER_SLOT", "id": slot_id},
            to={"kind": "PARTY", "id": deposit["party_id"]},
            party=deposit["party_id"],
            ref=receipt_no,
            note=f"超过/放弃交割，凭回单 {receipt_no} 原封退回交存人",
            extra={"operator": operator},
        )
        self._emit(
            "DEPOSIT_REFUNDED",
            {"exchange_id": exchange_id, "receipt_no": receipt_no, "box_no": box_no, "at": at},
        )
        self._write_slip(box_no)
        self._save_state()
        return deposit

    # -- formal per-item return (the actual exchange hand-over) ------------
    def handover_item(
        self,
        exchange_id: str,
        box_no: str,
        *,
        at: str,
        operator: str = "换领台",
        collection_no: str | None = None,
        venue: str | None = None,
        gate: bool = True,
    ) -> dict[str, Any]:
        """Formal entry that returns ONE item to its lawful original owner.

        Issues exactly one unique collection number per physical item and
        records the in/out slip move.  Calling twice for the same item is
        refused (已交实物只算一次).
        """
        ex = self.exchange(exchange_id)
        case = self.case(ex["case_id"])
        committed = case["verdict"]["committed_returns"]
        party_id = next((p for p, c in committed.items() if c["box_no"] == box_no), "")
        if not party_id:
            raise EvidenceError(f"box {box_no!r} is not part of exchange {exchange_id}")
        if any(h["box_no"] == box_no for h in ex["handovers"]):
            raise DuplicateCollection(f"box {box_no} already handed over on {exchange_id}")
        if gate:
            verdict = self.evaluate_case(ex["case_id"])
            if not verdict["is_mutual_swap"]:
                raise ExchangeBlocked("live evidence re-check failed at hand-over", verdict["errors"])
            ok_consent, reasons = self._consent_ok(ex, ex["party_ids"])
            if not ok_consent:
                raise ExchangeBlocked("consent gate failed", reasons)

        box = self.box(box_no)
        owner = box["owner_party"]
        holder = self.current_holder(box_no)
        # The item must be at the formal delivery point: the returning party
        # (same-table) or the sealed counter slot (split mode).
        if ex["mode"] == MODE_TABLE:
            if holder != {"kind": "PARTY", "id": party_id}:
                raise ExchangeNotReady(
                    f"same-table hand-over expects {party_id} to hold {box_no}, "
                    f"now {self.holder_label(holder)}"
                )
        else:
            dep = next((d for d in ex["deposits"] if d["box_no"] == box_no and not d["refunded"]), None)
            if dep is None or holder != {"kind": "COUNTER_SLOT", "id": dep["slot_id"]}:
                raise ExchangeNotReady(
                    f"split hand-over expects {box_no} sealed at its counter slot; "
                    f"now {self.holder_label(holder)}"
                )

        cno = self._unique_collection_no(collection_no)
        move = self._move(
            box_no,
            at=at,
            action="EXCHANGE_RETURN",
            frm=dict(holder),
            to={"kind": "OWNER", "id": owner},
            party=owner,
            ref=cno,
            note=f"正式入口交还：{self.state['parties'][party_id]['name']}承诺归还的盒，"
                 f"交付法定原领件人 {self.state['parties'][owner]['name']}",
            extra={
                "collection_no": cno,
                "operator": operator,
                "venue": venue or ex.get("venue", "换领台"),
                "returning_party": party_id,
            },
        )
        handover = {
            "collection_no": cno,
            "box_no": box_no,
            "returning_party": party_id,
            "owner_party": owner,
            "at": at,
            "operator": operator,
            "venue": venue or ex.get("venue", "换领台"),
            "from_custodian": self.holder_label(holder),
            "to_custodian": self.holder_label({"kind": "OWNER", "id": owner}),
            "move_seq": move["seq"],
        }
        ex["handovers"].append(handover)
        ex["collection_numbers"].append(cno)
        self.state["collection_index"][cno] = exchange_id
        if ex["mode"] == MODE_SPLIT:
            dep = next(d for d in ex["deposits"] if d["box_no"] == box_no)
            self.state["counters"][dep["counter_id"]]["slot_box"][dep["slot_id"]] = None
        ex["status"] = EX_COMPLETED if len(ex["handovers"]) == len(ex["party_ids"]) else EX_PARTIAL
        self._emit(
            "ITEM_HANDED_OVER",
            {"exchange_id": exchange_id, **handover},
        )
        self._write_slip(box_no)
        self._save_state()
        return handover

    def execute_exchange(
        self,
        exchange_id: str,
        *,
        at: str,
        operator: str = "换领台",
        venue: str | None = None,
        collection_ids: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Run the complete formal exchange: all live gates then both items.

        Every gate is re-checked at execution time, so a mark swapped after
        verification or a withdrawn consent blocks the start without moving
        any item.  Only when BOTH items are formally handed over is the
        exchange COMPLETED; one item alone stays PARTIAL/not complete.

        ``collection_ids`` optionally pins one collection number per box
        (keyed by box_no) for reproducible walkthroughs; otherwise fresh
        unique numbers are generated.
        """
        ex = self.exchange(exchange_id)
        # Gate 1: live evidence (marks + corrections + links).
        case = self.refresh_case(ex["case_id"])
        if case["status"] != CASE_VERIFIED:
            ex["status"] = EX_BLOCKED
            self._save_state()
            raise ExchangeBlocked(
                "核对证据在执行时不再成立，交换不能启动",
                case["verdict"].get("errors", []),
            )
        # Gate 2: both parties' current consent.
        ok_consent, reasons = self._consent_ok(ex, ex["party_ids"])
        if not ok_consent:
            ex["status"] = EX_BLOCKED
            self._save_state()
            raise ExchangeBlocked("双方对换许可不齐全，交换不能启动", reasons)
        # Gate 3: arrangement readiness (arrivals or dual sealed deposits).
        pending_boxes = [
            c["box_no"]
            for p, c in case["verdict"]["committed_returns"].items()
            if not any(h["box_no"] == c["box_no"] for h in ex["handovers"])
        ]
        if ex["mode"] == MODE_TABLE:
            missing_arrival = [p for p in ex["party_ids"] if p not in ex.get("arrivals", {})]
            if missing_arrival:
                raise ExchangeNotReady(
                    f"同桌对换需要两组都到复核桌；尚未到柜：{missing_arrival}"
                )
        else:
            deposited = {d["box_no"] for d in ex["deposits"] if not d["refunded"]}
            missing = [b for b in pending_boxes if b not in deposited]
            if missing:
                raise ExchangeNotReady(
                    f"分柜交割需要两件都已封存并持有双回单；只收到 "
                    f"{len(deposited & set(pending_boxes))}/{len(pending_boxes)} 件，"
                    f"缺：{missing}。只收到一个错领盒不能算完整交换。"
                )

        handovers = list(ex["handovers"])
        collection_ids = collection_ids or {}
        for box_no in pending_boxes:
            h = self.handover_item(
                exchange_id,
                box_no,
                at=at,
                operator=operator,
                venue=venue,
                gate=False,
                collection_no=collection_ids.get(box_no),
            )
            handovers.append(h)
        ex = self.exchange(exchange_id)
        if len(ex["handovers"]) == len(ex["party_ids"]):
            ex["status"] = EX_COMPLETED
            ex["completed_at"] = at
            self._emit(
                "EXCHANGE_COMPLETED",
                {
                    "exchange_id": exchange_id,
                    "public_no": ex["public_no"],
                    "collection_numbers": list(ex["collection_numbers"]),
                    "at": at,
                },
            )
        self._save_state()
        return {"exchange": ex, "handovers": list(ex["handovers"])}

    # -- deadline and guaranteed return of originals -----------------------
    def check_deadline(self, exchange_id: str, now: str) -> dict[str, Any]:
        """Mark an exchange EXPIRED once the agreed deadline has passed."""
        ex = self.exchange(exchange_id)
        if ex["status"] in (EX_COMPLETED, EX_REFUNDED):
            return ex
        if ex.get("deadline") and datetime.fromisoformat(now) > datetime.fromisoformat(ex["deadline"]):
            ex["status"] = EX_EXPIRED
            self._emit(
                "EXCHANGE_EXPIRED",
                {"exchange_id": exchange_id, "deadline": ex["deadline"], "now": now},
            )
            self._save_state()
        return ex

    def timeout_return_originals(
        self, exchange_id: str, *, at: str, operator: str = "核对岗·超时处置"
    ) -> dict[str, Any]:
        """After expiry, return every still-pending sealed box to its OWNER.

        This is the "超过约定时限时确保原物可退" guarantee: the verified
        ownership map means each group gets its own original box back through
        the formal entry, each with a unique return collection number.
        """
        ex = self.exchange(exchange_id)
        if ex["status"] != EX_EXPIRED:
            raise CounterError(
                f"exchange {exchange_id!r} is {ex['status']}; run check_deadline first"
            )
        returned = []
        case = self.case(ex["case_id"])
        for pid, comm in case["verdict"]["committed_returns"].items():
            box_no = comm["box_no"]
            if any(h["box_no"] == box_no for h in ex["handovers"]):
                continue
            # In split mode the box sits in a counter slot; in table mode it
            # may still be with the returning party.  Either way the formal
            # timeout return moves it to its verified original owner.
            h = self.handover_item(
                exchange_id,
                box_no,
                at=at,
                operator=operator,
                collection_no=f"SL-TO-{secrets.token_hex(3).upper()}",
                gate=False,
            )
            h["timeout_return"] = True
            returned.append(h)
        ex = self.exchange(exchange_id)
        ex["status"] = EX_REFUNDED
        self._emit(
            "TIMEOUT_ORIGINALS_RETURNED",
            {"exchange_id": exchange_id, "returned": [h["collection_no"] for h in returned], "at": at},
        )
        self._save_state()
        return {"exchange": ex, "returned": returned}

    # -- queries ------------------------------------------------------------
    def claim_fact(self, claim_ref: str) -> dict[str, Any]:
        return self.claim(claim_ref)

    def document_tree(self, claim_ref: str) -> dict[str, Any]:
        """Show which stub remains and how corrections attach to it."""
        fact = self.claim(claim_ref)
        stubs = [s for s in self.state["stubs"].values() if s["claim_ref"] == claim_ref]
        corr_ids = {c for s in stubs for c in s.get("correction_ids", [])}
        corrections = [self.state["corrections"][c] for c in corr_ids if c in self.state["corrections"]]
        return {
            "claim_fact": fact,
            "original_stubs": stubs,
            "corrections": corrections,
            "note": "原存根保留不改；更正联通过 stub_id/stub_hash 绑定原件，不新增交货",
        }

    def public_query(self, public_no: str) -> dict[str, str]:
        """Anonymised public lookup: 招领号 + 受理状态 only."""
        ex_id = self.state["public_index"].get(public_no)
        if not ex_id:
            raise UnknownRecord(f"招领号 {public_no!r} 不存在")
        ex = self.exchange(ex_id)
        return {"招领号": public_no, "受理状态": STATUS_LABELS.get(ex["status"], ex["status"])}

    def query_collection(self, collection_no: str) -> dict[str, Any]:
        ex_id = self.state["collection_index"].get(collection_no)
        if not ex_id:
            raise UnknownRecord(f"收领号 {collection_no!r} 不存在")
        ex = self.exchange(ex_id)
        h = next(h for h in ex["handovers"] if h["collection_no"] == collection_no)
        return {"collection": h, "exchange_id": ex_id, "exchange_status": ex["status"]}

    def exchange_report(self, exchange_id: str) -> dict[str, Any]:
        ex = self.exchange(exchange_id)
        case = self.case(ex["case_id"])
        items = []
        for pid, comm in case["verdict"]["committed_returns"].items():
            box_no = comm["box_no"]
            box = self.box(box_no)
            h = next((h for h in ex["handovers"] if h["box_no"] == box_no), None)
            dep = next((d for d in ex["deposits"] if d["box_no"] == box_no), None)
            # The custody move that performs the exchange/return gives the
            # authoritative before/after custodians.
            return_move = None
            if h:
                return_move = box["custody"][h["move_seq"]]
            items.append(
                {
                    "box_no": box_no,
                    "surface_name": box["surface_name"],
                    "legal_owner_party": comm["return_to_owner_party"],
                    "legal_owner_name": self.state["parties"][comm["return_to_owner_party"]]["name"],
                    "returning_party": pid,
                    "returning_party_name": self.state["parties"][pid]["name"],
                    "return_receipt_no": dep["receipt_no"] if dep else "",
                    "sealed_at_counter": (
                        f"{COUNTERS[dep['counter_id']]['name']}/{dep['slot_id']}" if dep else ""
                    ),
                    "collection_no": h["collection_no"] if h else "",
                    "status": "已交还" if h else "待交还",
                    "custody_before_exchange": (
                        self.holder_label(return_move["from"]) if return_move else
                        self.holder_label(self.current_holder(box_no))
                    ),
                    "custody_after_exchange": (
                        self.holder_label(return_move["to"]) if return_move else ""
                    ),
                    "current_custodian": self.holder_label(self.current_holder(box_no)),
                    "custody_chain": box["custody"],
                }
            )
        return {
            "exchange_id": ex["exchange_id"],
            "public_no": ex["public_no"],
            "mode": ex["mode"],
            "status": ex["status"],
            "status_label": STATUS_LABELS.get(ex["status"], ex["status"]),
            "deadline": ex.get("deadline", ""),
            "case_id": ex["case_id"],
            "items": items,
            "consents": ex.get("consents", {}),
            "deposits": ex["deposits"],
        }

    def whereabouts(self, exchange_id: str, now: str | None = None) -> dict[str, Any]:
        """Where the two items are right now and who still has to wait."""
        ex = self.exchange(exchange_id)
        report = self.exchange_report(exchange_id)
        locations = []
        waiting: list[str] = []
        ready_deposits = [d for d in ex["deposits"] if not d["refunded"]]
        dual_ready = len(ready_deposits) == len(ex["party_ids"])
        for item in report["items"]:
            locations.append(
                {
                    "box_no": item["box_no"],
                    "current_custodian": item["current_custodian"],
                    "sealed_at_counter": item["sealed_at_counter"],
                    "collection_no": item["collection_no"],
                }
            )
            if not item["collection_no"]:
                if item["sealed_at_counter"]:
                    if dual_ready:
                        waiting.append(
                            f"{item['returning_party_name']} 已交存且双回单齐备，"
                            "等待次日共同空闲窗口到复核桌继续交割"
                        )
                    else:
                        waiting.append(
                            f"{item['returning_party_name']} 已交存，等待另一组到柜交存、"
                            "双回单齐备后继续交割"
                        )
                else:
                    waiting.append(
                        f"{item['returning_party_name']} 尚未到柜交存 {item['box_no']}"
                    )
        return {
            "exchange_id": exchange_id,
            "as_of": now or now_iso(),
            "mode": ex["mode"],
            "status": ex["status"],
            "locations": locations,
            "deposits_count": len(ready_deposits),
            "dual_receipts_ready": dual_ready,
            "who_still_waits": waiting,
        }

    # -- slips (出入单) -----------------------------------------------------
    def slip_path(self, box_no: str, fmt: str = "txt") -> str:
        return os.path.join(self.slip_dir, f"chudan-{_safe_name(box_no)}.{fmt}")

    def render_slip_text(self, box_no: str) -> str:
        box = self.box(box_no)
        owner = self.state["parties"].get(box["owner_party"], {})
        action_labels = {
            "PACKED": "包装封存",
            "ORIGINAL_HANDOVER": "原交付（错领交手）",
            "SEALED_DEPOSIT": "柜台封存接存（入）",
            "EXCHANGE_RETURN": "对换正式交还（出）",
            "DEPOSIT_REFUND": "凭回单退存（出）",
        }
        lines = [
            "================ 教具盒出入单 ================",
            f"盒号（运输/盒面编号）: {box['box_no']}",
            f"盒面名称（仅弱标识）: {box['surface_name']}",
            f"法定原领件人        : {box['owner_party']} {owner.get('name', '')}",
            f"包装内实体标记哈希  : {box['sealed_mark_hash']}",
            f"当前标记是否完好    : {'是' if box.get('mark_intact') else '否'}",
            "",
            "序号 | 时间 | 出入动作 | 交出方 -> 接收方 | 凭证号 | 备注",
        ]
        for m in box["custody"]:
            frm = self.holder_label(m["from"])
            to = self.holder_label(m["to"])
            lines.append(
                f"{m['seq']:>2} | {m['at']} | {action_labels.get(m['action'], m['action'])} "
                f"| {frm} -> {to} | {m.get('ref', '')} | {m.get('note', '')}"
            )
        lines.append("==============================================")
        return "\n".join(lines) + "\n"

    def _write_slip(self, box_no: str) -> str:
        txt_path = self.slip_path(box_no, "txt")
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write(self.render_slip_text(box_no))
        json_path = self.slip_path(box_no, "json")
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(
                {"box": self.box(box_no), "slip_text": self.render_slip_text(box_no)},
                fh, sort_keys=True, indent=2, ensure_ascii=False,
            )
        return txt_path

    def write_all_slips(self) -> list[str]:
        return [self._write_slip(b) for b in self.state["boxes"]]

    def export_slips(self, dest_dir: str) -> list[str]:
        os.makedirs(dest_dir, exist_ok=True)
        paths = []
        for box_no in self.state["boxes"]:
            for fmt in ("txt", "json"):
                src = self.slip_path(box_no, fmt)
                if not os.path.exists(src):
                    self._write_slip(box_no)
                dst = os.path.join(dest_dir, os.path.basename(src))
                with open(src, "r", encoding="utf-8") as fh:
                    content = fh.read()
                with open(dst, "w", encoding="utf-8") as fh:
                    fh.write(content)
                paths.append(dst)
        return paths
