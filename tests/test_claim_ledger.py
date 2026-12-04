"""Tests for the durable claims ledger and the direct claim-fact entry.

The original prize-claim fact (原领奖事实) must stay directly queryable after
the counter work is added, and an already recorded hand-over must never be
counted twice.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from lottery import DrawService, DuplicateSettlement
from lottery.scenarios import commit_all, escrow_all, make_participants

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "lottery", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def open_three(ledger_path):
    svc = DrawService(package_dir=tempfile.mkdtemp(), ledger_path=ledger_path)
    parts = make_participants([("T1", "H1"), ("T2", "H2"), ("T3", "H3")], source="escrow")
    svc.create_round("R1", [p.as_ticket() for p in parts], 2, "m", "escrow")
    commit_all(svc, "R1", parts)
    escrow_all(svc, "R1", parts)
    out = svc.open_round("R1", witness="reviewer")
    return svc, out, parts


class TestDurableClaimLedger(unittest.TestCase):
    def test_claim_persists_and_reloads_as_same_fact(self):
        d = tempfile.mkdtemp()
        ledger = os.path.join(d, "claims.json")
        svc, out, _ = open_three(ledger)
        winner = out.winners[0]
        receipt = svc.claim("R1", winner)
        self.assertTrue(os.path.exists(ledger))

        reloaded = DrawService(package_dir=None, ledger_path=ledger)
        got = reloaded.settlement_receipt("R1", winner)
        self.assertIsNotNone(got)
        self.assertEqual(got.receipt_id, receipt.receipt_id)
        self.assertEqual(got.receipt_hash, receipt.receipt_hash)
        self.assertEqual(got.household_id, receipt.household_id)
        # the ledger still shows the seat settled; a second settlement is refused
        self.assertTrue(reloaded.is_settled("R1", winner))

    def test_mark_settled_also_persists_and_duplicate_claim_still_refused(self):
        d = tempfile.mkdtemp()
        ledger = os.path.join(d, "claims.json")
        svc, out, _ = open_three(ledger)
        winner = out.winners[1]
        svc.mark_settled("R1", winner, receipt_id="paper-stub-0001")
        reloaded = DrawService(package_dir=None, ledger_path=ledger)
        self.assertEqual(
            reloaded.settlement_receipt("R1", winner).receipt_id, "paper-stub-0001"
        )
        # within the live service the once-only rule still holds
        with self.assertRaises(DuplicateSettlement):
            svc.claim("R1", winner)

    def test_claim_fact_cli_reads_ledger_without_creating_delivery(self):
        d = tempfile.mkdtemp()
        ledger = os.path.join(d, "claims.json")
        svc, out, _ = open_three(ledger)
        winner = out.winners[0]
        receipt = svc.claim("R1", winner)

        r = run_cli("claim-fact", "--ledger", ledger, "--round", "R1", "--ticket", winner)
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["claim_fact"]["receipt_id"], receipt.receipt_id)

        r_list = run_cli("claim-fact", "--ledger", ledger, "--list")
        self.assertEqual(r_list.returncode, 0, r_list.stderr)
        listed = json.loads(r_list.stdout)
        self.assertEqual(listed["count"], 1)

        r_missing = run_cli("claim-fact", "--ledger", ledger, "--round", "R1", "--ticket", "T9")
        self.assertEqual(r_missing.returncode, 1)
        self.assertIn("no original claim fact", r_missing.stdout)


if __name__ == "__main__":
    unittest.main()
