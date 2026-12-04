"""Subprocess CLI tests for the counter commands and the rerunnable demo."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def run(*args, cwd=ROOT):
    return subprocess.run(
        [sys.executable, "-m", "lottery", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


class TestCounterCLI(unittest.TestCase):
    def test_scenario_canonical_cli_end_to_end(self):
        d = tempfile.mkdtemp(prefix="counter-cli-")
        state = os.path.join(d, "state")
        out = os.path.join(d, "out")
        r = run("counter", "scenario", "canonical", "--state-dir", state, "--out-dir", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        self.assertTrue(payload["ok"], payload["checks"])
        checks = load_json(os.path.join(out, "acceptance-checks.json"))
        self.assertTrue(all(c["ok"] for c in checks))
        for slip in ("chudan-BH-2156-01.txt", "chudan-BH-2156-02.txt"):
            self.assertTrue(os.path.exists(os.path.join(out, "slips", slip)), slip)
        report = load_json(os.path.join(out, "exchange-report.json"))
        self.assertEqual(report["exchange_id"], "EX-2156-CANON")
        self.assertEqual(report["status"], "COMPLETED")

    def test_demo_all_scenarios_writes_report(self):
        d = tempfile.mkdtemp(prefix="counter-demo-cli-")
        root = os.path.join(d, "root")
        out = os.path.join(d, "out")
        r = run("counter", "demo", "--state-root", root, "--out-dir", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        report = load_json(os.path.join(out, "acceptance-report.json"))
        self.assertTrue(report["ok"], json.dumps(report, ensure_ascii=False)[:2000])
        self.assertEqual(report["passed_checks"], report["total_checks"])
        self.assertTrue(os.path.exists(os.path.join(out, "验收报告.md")))

    def test_public_query_and_exchange_query_via_cli(self):
        d = tempfile.mkdtemp(prefix="counter-query-cli-")
        state = os.path.join(d, "state")
        out = os.path.join(d, "out")
        r = run("counter", "scenario", "fresh", "--state-dir", state, "--out-dir", out)
        self.assertEqual(r.returncode, 0, r.stderr)

        rq = run("counter", "public-query", "--state-dir", state, "--public-no", "JL-FRESH-77")
        self.assertEqual(rq.returncode, 0, rq.stderr)
        pub = json.loads(rq.stdout)
        self.assertEqual(pub, {"招领号": "JL-FRESH-77", "受理状态": "已办结"})

        re_ = run("counter", "exchange", "--state-dir", state, "--exchange-id", "EX-FRESH-77")
        self.assertEqual(re_.returncode, 0, re_.stderr)
        rep = json.loads(re_.stdout)
        self.assertEqual(rep["status"], "COMPLETED")
        nos = {it["collection_no"] for it in rep["items"]}
        self.assertEqual(nos, {"SL-FRESH-7701", "SL-FRESH-7702"})

        rbad = run("counter", "public-query", "--state-dir", state, "--public-no", "JL-NOPE")
        self.assertEqual(rbad.returncode, 1)

    def test_old_claim_fact_entry_reads_counter_scenario_ledger(self):
        d = tempfile.mkdtemp(prefix="claimfact-cli-")
        state = os.path.join(d, "state")
        out = os.path.join(d, "out")
        r = run("counter", "scenario", "canonical", "--state-dir", state, "--out-dir", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        facts = load_json(os.path.join(out, "ledger-claim-facts.json"))
        ledger = facts["ledger_path"]
        # The old counter's direct original-claim-fact entry works on the
        # ledger produced by the three-ticket draw inside the new scenario.
        rc = run("claim-fact", "--ledger", ledger, "--round", "R1", "--ticket", "T2")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        payload = json.loads(rc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["claim_fact"]["round_id"], "R1")
        self.assertEqual(payload["claim_fact"]["ticket_id"], "T2")

    def test_counter_help_lists_actions(self):
        r = run("counter", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for action in ("demo", "intake", "create-case", "execute", "deposit",
                       "public-query", "timeout-return", "document-tree", "bootstrap"):
            self.assertIn(action, r.stdout)

    def test_atomic_intake_to_exchange_chain_via_cli(self):
        import sys as _sys
        _sys.path.insert(0, ROOT)
        from lottery.box_counter import CounterDesk, signed_correction_doc

        d = tempfile.mkdtemp(prefix="counter-atomic-")
        state = os.path.join(d, "state")
        docs = os.path.join(d, "docs")
        os.makedirs(docs, exist_ok=True)
        desk = CounterDesk(state)
        desk.register_party("G1", "第一组")
        desk.register_party("G2", "第二组")
        desk.register_claim_fact(claim_ref="R:W1", round_id="R", ticket_id="W1",
                                 household_id="H1", party_id="G1",
                                 receipt_id="RC-1", receipt_hash="h1")
        desk.register_claim_fact(claim_ref="R:W2", round_id="R", ticket_id="W2",
                                 household_id="H2", party_id="G2",
                                 receipt_id="RC-2", receipt_hash="h2")
        desk.register_box(box_no="B1", surface_name="一盒面", owner_party="G1",
                          inner_mark="M1")
        desk.register_box(box_no="B2", surface_name="二盒面", owner_party="G2",
                          inner_mark="M2")
        desk.record_original_handover("B2", "G1", at="2026-12-03T18:00:00", stub_id="S1")
        desk.record_original_handover("B1", "G2", at="2026-12-03T18:00:00", stub_id="S2")

        stub1 = {"type": "external_stub", "stub_id": "S1", "claim_ref": "R:W1",
                 "party_id": "G1", "clerk": "clerk", "handler_id": "H",
                 "recorded_box_no": "WRONG1", "created_at": "2026-12-03T18:05:00"}
        stub2 = {"type": "external_stub", "stub_id": "S2", "claim_ref": "R:W2",
                 "party_id": "G2", "clerk": "clerk", "handler_id": "H",
                 "recorded_box_no": "WRONG2", "created_at": "2026-12-03T18:05:00"}
        corr1 = signed_correction_doc(correction_id="C1", stub_id="S1", claim_ref="R:W1",
                                      handler_id="H", from_box_no="WRONG1", to_box_no="B2",
                                      signed_at="2026-12-03T21:00:00")
        corr2 = signed_correction_doc(correction_id="C2", stub_id="S2", claim_ref="R:W2",
                                      handler_id="H", from_box_no="WRONG2", to_box_no="B1",
                                      signed_at="2026-12-03T21:00:00")
        for name, obj in (("stub1.json", stub1), ("stub2.json", stub2),
                          ("corr1.json", corr1), ("corr2.json", corr2)):
            with open(os.path.join(docs, name), "w", encoding="utf-8") as fh:
                json.dump(obj, fh, ensure_ascii=False)
        sides = [{"party_id": "G1", "stub_id": "S1", "correction_id": "C1"},
                 {"party_id": "G2", "stub_id": "S2", "correction_id": "C2"}]
        with open(os.path.join(docs, "sides.json"), "w", encoding="utf-8") as fh:
            json.dump(sides, fh)

        def c(*args):
            r = run("counter", *args, "--state-dir", state)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            return json.loads(r.stdout)

        c("intake", "--file", os.path.join(docs, "stub1.json"))
        c("intake", "--file", os.path.join(docs, "stub2.json"))
        c("intake", "--file", os.path.join(docs, "corr1.json"))
        c("intake", "--file", os.path.join(docs, "corr2.json"))
        c("confirm", "--correction-id", "C1", "--at", "2026-12-04T09:00:00")
        c("confirm", "--correction-id", "C2", "--at", "2026-12-04T09:00:00")
        case = c("create-case", "--case-id", "CASE-ATOM",
                 "--sides-file", os.path.join(docs, "sides.json"), "--at", "2026-12-04T09:05:00")
        self.assertEqual(case["status"], "VERIFIED", case["verdict"]["errors"])
        c("arrange", "--exchange-id", "EX-ATOM", "--case-id", "CASE-ATOM",
          "--mode", "same_table", "--at", "2026-12-04T09:30:00", "--public-no", "JL-ATOM")
        c("consent", "--exchange-id", "EX-ATOM", "--party", "G1", "--agree",
          "--at", "2026-12-04T09:31:00")
        c("consent", "--exchange-id", "EX-ATOM", "--party", "G2", "--agree",
          "--at", "2026-12-04T09:31:00")
        c("arrive", "--exchange-id", "EX-ATOM", "--party", "G1", "--at", "2026-12-04T10:00:00")
        c("arrive", "--exchange-id", "EX-ATOM", "--party", "G2", "--at", "2026-12-04T10:00:00")
        done = c("execute", "--exchange-id", "EX-ATOM", "--at", "2026-12-04T10:15:00",
                 "--collection", "B1=SL-ATOM-1", "--collection", "B2=SL-ATOM-2")
        self.assertEqual(done["exchange"]["status"], "COMPLETED")
        pub = c("public-query", "--public-no", "JL-ATOM")
        self.assertEqual(pub, {"招领号": "JL-ATOM", "受理状态": "已办结"})
        rep = c("exchange", "--exchange-id", "EX-ATOM")
        self.assertEqual({i["collection_no"] for i in rep["items"]},
                         {"SL-ATOM-1", "SL-ATOM-2"})


if __name__ == "__main__":
    unittest.main()
