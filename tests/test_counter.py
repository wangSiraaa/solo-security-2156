"""Tests for the box-swap counter: evidence gates, corrections, consents,
formal exchange, split-counter storage, deadline return and privacy.

The scenario builders in ``lottery.counter_scenarios`` encode the same
acceptance sequence end-to-end; these tests pin every individual rule from
the brief so a regression in any single gate is caught.
"""

import json
import os
import tempfile
import unittest

from lottery.box_counter import (
    CASE_VERIFIED,
    CORRECTION_CONFIRMED,
    CounterDesk,
    DuplicateCollection,
    EvidenceError,
    ExchangeBlocked,
    ExchangeNotReady,
    SlotOccupied,
    UnknownRecord,
    signed_correction_doc,
)
from lottery.counter_scenarios import (
    CANON_IDS,
    setup_canonical,
    setup_scheduling,
)

T = "2026-12-04T10:00:00"
HANDLER = "HANDLER-TEST-1"


class CounterTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="counter-test-")
        self.desk = CounterDesk(self.dir)

    # -- minimal synthetic evidence world ----------------------------------
    def build_world(self, *, confirm=True, good_signature=True, marks_intact=True,
                    cross_ownership=True, sides_count=2, correction_state=None):
        desk = self.desk
        desk.register_party("A", "甲组")
        desk.register_party("B", "乙组")
        desk.register_claim_fact(claim_ref="C:A", round_id="R", ticket_id="TA",
                                 household_id="HA", party_id="A",
                                 receipt_id="RC-A", receipt_hash="hA")
        desk.register_claim_fact(claim_ref="C:B", round_id="R", ticket_id="TB",
                                 household_id="HB", party_id="B",
                                 receipt_id="RC-B", receipt_hash="hB")
        owner_a = "A" if cross_ownership else "B"
        owner_b = "B" if cross_ownership else "A"
        desk.register_box(box_no="BOX-A", surface_name="甲组盒面同名",
                          owner_party=owner_a, inner_mark="MARK-A")
        desk.register_box(box_no="BOX-B", surface_name="乙组盒面同名",
                          owner_party=owner_b, inner_mark="MARK-B")
        # Actual mis-take custody: A holds B's box, B holds A's box.
        desk.record_original_handover("BOX-B", "A", at=T, stub_id="ST-A")
        desk.record_original_handover("BOX-A", "B", at=T, stub_id="ST-B")

        def side(pid, claim, stub, wrong, corr, corrected, box, mark):
            desk.intake_document({
                "type": "external_stub", "stub_id": stub, "claim_ref": claim,
                "party_id": pid, "clerk": "clerk", "handler_id": HANDLER,
                "recorded_box_no": wrong, "created_at": T,
            })
            doc = signed_correction_doc(
                correction_id=corr, stub_id=stub, claim_ref=claim, handler_id=HANDLER,
                from_box_no=wrong, to_box_no=corrected, signed_at=T)
            if not good_signature:
                doc["signature"] = "forged-signature"
            desk.intake_document(doc)
            if confirm:
                desk.confirm_correction(corr, "verifier", at=T)
            if correction_state == "rejected":
                desk.state["corrections"][corr]["state"] = "REJECTED"
                desk._save_state()

        side("A", "C:A", "ST-A", "WRONG-A", "COR-A", "BOX-B", "BOX-B", "MARK-B")
        side("B", "C:B", "ST-B", "WRONG-B", "COR-B", "BOX-A", "BOX-A", "MARK-A")
        if not marks_intact:
            desk.tamper_mark("BOX-B", "FORGED-MARK", at=T)
        sides = [
            {"party_id": "A", "stub_id": "ST-A", "correction_id": "COR-A"},
            {"party_id": "B", "stub_id": "ST-B", "correction_id": "COR-B"},
        ][:sides_count]
        case = desk.create_case("CASE", sides, at=T)
        return desk, case


class TestVerificationGates(CounterTestCase):
    def test_canonical_world_is_mutual_swap_with_committed_returns(self):
        _desk, case = self.build_world()
        self.assertEqual(case["status"], CASE_VERIFIED)
        v = case["verdict"]
        self.assertTrue(v["is_mutual_swap"], v["errors"])
        self.assertEqual(v["committed_returns"]["A"]["box_no"], "BOX-B")
        self.assertEqual(v["committed_returns"]["B"]["box_no"], "BOX-A")
        self.assertEqual(v["committed_returns"]["A"]["return_to_owner_party"], "B")

    def test_pending_correction_blocks_exchangeable_order(self):
        _desk, case = self.build_world(confirm=False)
        self.assertNotEqual(case["status"], CASE_VERIFIED)
        self.assertTrue(any("等核" in e for e in case["verdict"]["errors"]))
        self.assertFalse(case["verdict"]["checks"]["side1_correction_confirmed"])

    def test_rejected_correction_blocks(self):
        _desk, case = self.build_world(correction_state="rejected")
        self.assertNotEqual(case["status"], CASE_VERIFIED)
        self.assertFalse(case["verdict"]["checks"]["side1_correction_still_valid"])

    def test_forged_correction_signature_rejected_at_intake(self):
        with self.assertRaises(EvidenceError):
            self.build_world(good_signature=False)

    def test_one_sided_evidence_cannot_form_order(self):
        _desk, case = self.build_world(sides_count=1)
        self.assertNotEqual(case["status"], CASE_VERIFIED)
        self.assertFalse(case["verdict"]["checks"]["two_sides_present"])

    def test_mark_swap_after_confirmation_fails_reverification(self):
        desk, case = self.build_world(marks_intact=False)
        self.assertNotEqual(case["status"], CASE_VERIFIED)
        self.assertTrue(any("标记" in e for e in case["verdict"]["errors"]))
        self.assertFalse(case["verdict"]["checks"]["side1_mark_sealed_intact"])
        # restoring the sealed mark makes the case pass again
        desk.restore_sealed_mark("BOX-B", "MARK-B", at=T)
        refreshed = desk.refresh_case("CASE")
        self.assertEqual(refreshed["status"], CASE_VERIFIED)

    def test_non_cross_ownership_rejected(self):
        _desk, case = self.build_world(cross_ownership=False)
        self.assertNotEqual(case["status"], CASE_VERIFIED)
        self.assertFalse(case["verdict"]["checks"]["cross_ownership"])

    def test_surface_name_is_never_evidence(self):
        desk, case = self.build_world()
        # Misleading surface names do not change the verdict.
        desk.box("BOX-B")["surface_name"] = "甲组盒面同名（表面印着甲）"
        refreshed = desk.refresh_case("CASE")
        self.assertEqual(refreshed["status"], CASE_VERIFIED)
        # And a bundle whose only signal is the printed name (no corrections)
        # cannot produce an order.
        d2 = CounterDesk(tempfile.mkdtemp(prefix="surface-"))
        d2.register_party("A", "甲组")
        d2.register_claim_fact(claim_ref="C:A", round_id="R", ticket_id="TA",
                               household_id="HA", party_id="A", receipt_id="r", receipt_hash="h")
        d2.register_box(box_no="BOX-X", surface_name="甲组", owner_party="A", inner_mark="M")
        d2.record_original_handover("BOX-X", "A", at=T)
        d2.intake_document({"type": "external_stub", "stub_id": "ST-X", "claim_ref": "C:A",
                            "party_id": "A", "handler_id": "H", "recorded_box_no": "BOX-X"})
        case2 = d2.create_case("CASE2", [
            {"party_id": "A", "stub_id": "ST-X", "correction_id": "MISSING-CORR"}])
        self.assertNotEqual(case2["status"], CASE_VERIFIED)

    def test_correction_must_bind_same_stub_and_claim(self):
        desk = self.desk
        desk.register_party("A", "甲组")
        desk.register_claim_fact(claim_ref="C:A", round_id="R", ticket_id="TA",
                                 household_id="HA", party_id="A", receipt_id="r", receipt_hash="h")
        desk.intake_document({"type": "external_stub", "stub_id": "ST-1", "claim_ref": "C:A",
                              "party_id": "A", "handler_id": "H", "recorded_box_no": "X"})
        # correction for a different claim is refused
        doc = signed_correction_doc(correction_id="COR-1", stub_id="ST-1", claim_ref="C:OTHER",
                                    handler_id="H", from_box_no="X", to_box_no="Y", signed_at=T)
        with self.assertRaises(EvidenceError):
            desk.intake_document(doc)
        # a different signer (not the original handler) is refused
        doc2 = signed_correction_doc(correction_id="COR-2", stub_id="ST-1", claim_ref="C:A",
                                     handler_id="OTHER-HANDLER", from_box_no="X",
                                     to_box_no="Y", signed_at=T)
        with self.assertRaises(EvidenceError):
            desk.intake_document(doc2)


class TestCanonicalBundleAndExchange(CounterTestCase):
    def setUp(self):
        super().setUp()
        self.ctx = setup_canonical(self.desk)
        self.ids = CANON_IDS

    def test_bundle_links_real_draw_claims_and_two_deliveries(self):
        draw = self.ctx["draw"]
        self.assertEqual(set(draw["winners"]), {"T2", "T3"})
        # the live lottery ledger settled exactly the two winning seats once
        self.assertEqual(len(draw["svc"].settlements), 2)
        fact_a = self.desk.claim_fact(self.ids["claim_a"])
        self.assertEqual(fact_a["party_id"], self.ids["party_a"])
        self.assertTrue(fact_a["receipt_id"])
        tree = self.desk.document_tree(self.ids["claim_a"])
        self.assertEqual(len(tree["original_stubs"]), 1)
        self.assertEqual(tree["original_stubs"][0]["stub_id"], self.ids["stub_a"])
        self.assertEqual(tree["corrections"][0]["state"], CORRECTION_CONFIRMED)
        self.assertEqual(tree["corrections"][0]["stub_hash"],
                         tree["original_stubs"][0]["doc_hash"])

    def test_full_same_table_exchange_and_custody_before_after(self):
        ids = self.ids
        self.desk.register_arrival(ids["ex"], ids["party_a"], at=T)
        self.desk.register_arrival(ids["ex"], ids["party_b"], at=T)
        result = self.desk.execute_exchange(
            ids["ex"], at=T,
            collection_ids={ids["box_a"]: ids["coll_box_a"], ids["box_b"]: ids["coll_box_b"]})
        self.assertEqual(result["exchange"]["status"], "COMPLETED")
        report = self.desk.exchange_report(ids["ex"])
        by = {it["box_no"]: it for it in report["items"]}
        self.assertEqual(by[ids["box_a"]]["collection_no"], ids["coll_box_a"])
        self.assertIn(ids["party_b_name"], by[ids["box_a"]]["custody_before_exchange"])
        self.assertIn(ids["party_a_name"], by[ids["box_a"]]["custody_after_exchange"])
        self.assertIn(ids["party_a_name"], by[ids["box_b"]]["custody_before_exchange"])
        self.assertIn(ids["party_b_name"], by[ids["box_b"]]["custody_after_exchange"])
        # per-item query by collection number
        q = self.desk.query_collection(ids["coll_box_a"])
        self.assertEqual(q["exchange_id"], ids["ex"])
        # the same item cannot be handed over twice
        with self.assertRaises(DuplicateCollection):
            self.desk.handover_item(ids["ex"], ids["box_a"], at=T, collection_no="SL-X")
        # a reused collection number is refused
        with self.assertRaises(DuplicateCollection):
            self.desk.handover_item(ids["ex"], ids["box_b"], at=T,
                                    collection_no=ids["coll_box_a"])

    def test_consent_withdrawal_blocks_and_preserves_locations(self):
        ids = self.ids
        self.desk.register_arrival(ids["ex"], ids["party_a"], at=T)
        self.desk.register_arrival(ids["ex"], ids["party_b"], at=T)
        before = self.desk.custody_snapshot()
        self.desk.record_consent(ids["ex"], ids["party_b"], False, at=T)
        after = self.desk.custody_snapshot()
        self.assertEqual(before, after)  # permission action moves nothing
        with self.assertRaises(ExchangeBlocked) as cm:
            self.desk.execute_exchange(ids["ex"], at=T)
        self.assertTrue(any(ids["party_b"] in r for r in cm.exception.reasons))
        self.assertEqual(len(self.desk.exchange(ids["ex"])["handovers"]), 0)

    def test_missing_arrival_blocks_same_table_execution(self):
        with self.assertRaises(ExchangeNotReady):
            self.desk.execute_exchange(self.ids["ex"], at=T)

    def test_mark_tamper_blocks_even_with_original_consent(self):
        ids = self.ids
        self.desk.register_arrival(ids["ex"], ids["party_a"], at=T)
        self.desk.register_arrival(ids["ex"], ids["party_b"], at=T)
        self.desk.tamper_mark(ids["box_a"], "SWAPPED-MARK", at=T)
        with self.assertRaises(ExchangeBlocked) as cm:
            self.desk.execute_exchange(ids["ex"], at=T)
        self.assertTrue(any("标记" in r for r in cm.exception.reasons))
        self.assertEqual(len(self.desk.state["collection_index"]), 0)

    def test_single_handover_is_partial_not_complete(self):
        ids = self.ids
        h = self.desk.handover_item(ids["ex"], ids["box_a"], at=T,
                                   collection_no="SL-PART-1")
        self.assertEqual(h["box_no"], ids["box_a"])
        self.assertEqual(self.desk.exchange(ids["ex"])["status"], "PARTIAL")
        # the second item can still be delivered through execute
        self.desk.register_arrival(ids["ex"], ids["party_a"], at=T)
        self.desk.register_arrival(ids["ex"], ids["party_b"], at=T)
        result = self.desk.execute_exchange(ids["ex"], at=T,
                                            collection_ids={ids["box_b"]: "SL-PART-2"})
        self.assertEqual(result["exchange"]["status"], "COMPLETED")
        self.assertEqual(len(result["exchange"]["handovers"]), 2)

    def test_public_query_is_anonymized(self):
        ids = self.ids
        pub = self.desk.public_query(ids["public"])
        self.assertEqual(pub, {"招领号": ids["public"], "受理状态": "已受理"})
        with self.assertRaises(UnknownRecord):
            self.desk.public_query("JL-DOES-NOT-EXIST")

    def test_state_and_event_chain_reload_in_new_desk(self):
        ids = self.ids
        self.desk.register_arrival(ids["ex"], ids["party_a"], at=T)
        self.desk.register_arrival(ids["ex"], ids["party_b"], at=T)
        self.desk.execute_exchange(ids["ex"], at=T,
                                   collection_ids={ids["box_a"]: ids["coll_box_a"],
                                                   ids["box_b"]: ids["coll_box_b"]})
        ok, detail = self.desk.verify_event_chain()
        self.assertTrue(ok, detail)
        reloaded = CounterDesk(self.dir)
        self.assertEqual(reloaded.exchange_report(ids["ex"])["status"], "COMPLETED")
        self.assertEqual(reloaded.public_query(ids["public"])["受理状态"], "已办结")
        self.assertEqual(reloaded.query_collection(ids["coll_box_a"])["exchange_id"], ids["ex"])


class TestSplitCounters(CounterTestCase):
    def setUp(self):
        super().setUp()
        self.ctx = setup_scheduling(self.desk)
        self.ids = self.ctx["ids"]

    def test_only_one_arrival_locations_and_waiting(self):
        ids = self.ids
        self.desk.deposit_box(ids["ex"], ids["party_jia"], ids["box_yi"], "EAST",
                              at="2026-12-04T12:10:00", receipt_no=ids["rr_east"])
        w = self.desk.whereabouts(ids["ex"], now="2026-12-04T12:30:00")
        self.assertEqual(w["deposits_count"], 1)
        self.assertFalse(w["dual_receipts_ready"])
        loc = {l["box_no"]: l for l in w["locations"]}
        self.assertIn("东台", loc[ids["box_yi"]]["current_custodian"])
        self.assertIn("乙组", loc[ids["box_jia"]]["current_custodian"])
        with self.assertRaises(ExchangeNotReady):
            self.desk.execute_exchange(ids["ex"], at="2026-12-04T12:35:00")

    def test_each_counter_has_one_seal_slot(self):
        ids = self.ids
        self.desk.deposit_box(ids["ex"], ids["party_jia"], ids["box_yi"], "EAST", at=T)
        # East's only slot is occupied; the other box cannot be sealed there.
        with self.assertRaises(SlotOccupied):
            self.desk.deposit_box(ids["ex"], ids["party_yi"], ids["box_jia"], "EAST", at=T)

    def test_dual_deposits_then_both_parties_reclaim(self):
        ids = self.ids
        self.desk.deposit_box(ids["ex"], ids["party_jia"], ids["box_yi"], "EAST",
                              at="2026-12-04T12:10:00", receipt_no=ids["rr_east"])
        self.desk.deposit_box(ids["ex"], ids["party_yi"], ids["box_jia"], "WEST",
                              at="2026-12-04T20:40:00", receipt_no=ids["rr_west"])
        result = self.desk.execute_exchange(
            ids["ex"], at="2026-12-05T09:40:00",
            collection_ids={ids["box_jia"]: ids["coll_dong"], ids["box_yi"]: ids["coll_xi"]})
        self.assertEqual(result["exchange"]["status"], "COMPLETED")
        report = self.desk.exchange_report(ids["ex"])
        by = {it["box_no"]: it for it in report["items"]}
        self.assertIn("西台", by[ids["box_jia"]]["custody_before_exchange"])
        self.assertIn("东台", by[ids["box_yi"]]["custody_before_exchange"])
        self.assertIn("甲组", by[ids["box_jia"]]["custody_after_exchange"])
        self.assertIn("乙组", by[ids["box_yi"]]["custody_after_exchange"])

    def test_timeout_returns_originals_to_owners_and_frees_slots(self):
        ids = self.ids
        self.desk.deposit_box(ids["ex"], ids["party_jia"], ids["box_yi"], "EAST",
                              at="2026-12-04T12:10:00", receipt_no=ids["rr_east"])
        self.desk.deposit_box(ids["ex"], ids["party_yi"], ids["box_jia"], "WEST",
                              at="2026-12-04T20:40:00", receipt_no=ids["rr_west"])
        self.desk.check_deadline(ids["ex"], "2026-12-05T13:00:00")
        self.assertEqual(self.desk.exchange(ids["ex"])["status"], "EXPIRED")
        out = self.desk.timeout_return_originals(ids["ex"], at="2026-12-05T13:10:00")
        self.assertEqual(self.desk.exchange(ids["ex"])["status"], "EXPIRED_REFUNDED")
        self.assertEqual(len(out["returned"]), 2)
        report = self.desk.exchange_report(ids["ex"])
        by = {it["box_no"]: it for it in report["items"]}
        self.assertIn("甲组", by[ids["box_jia"]]["current_custodian"])
        self.assertIn("乙组", by[ids["box_yi"]]["current_custodian"])
        self.assertFalse(self.desk.state["counters"]["EAST"]["slot_box"]["EAST-SEAL-1"])
        self.assertFalse(self.desk.state["counters"]["WEST"]["slot_box"]["WEST-SEAL-1"])

    def test_refund_against_return_receipt_gives_box_back_to_depositor(self):
        ids = self.ids
        dep = self.desk.deposit_box(ids["ex"], ids["party_jia"], ids["box_yi"], "EAST",
                                    at="2026-12-04T12:10:00", receipt_no=ids["rr_east"])
        self.assertEqual(
            self.desk.current_holder(ids["box_yi"]),
            {"kind": "COUNTER_SLOT", "id": "EAST-SEAL-1"})
        self.desk.refund_deposit_to_depositor(ids["ex"], dep["receipt_no"], at="2026-12-04T15:00:00")
        self.assertEqual(
            self.desk.current_holder(ids["box_yi"]),
            {"kind": "PARTY", "id": ids["party_jia"]})
        self.assertFalse(self.desk.state["counters"]["EAST"]["slot_box"]["EAST-SEAL-1"])
        # the same receipt cannot refund twice
        with self.assertRaises(DuplicateCollection):
            self.desk.refund_deposit_to_depositor(ids["ex"], dep["receipt_no"], at=T)


if __name__ == "__main__":
    unittest.main()
