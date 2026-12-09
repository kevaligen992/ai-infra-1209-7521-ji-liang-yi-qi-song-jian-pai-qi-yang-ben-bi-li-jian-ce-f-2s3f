"""Release adjudication tests: shared control cohorts, credential withdrawal, and ledger audit."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lab_calib_ab.calib_release_adjudicator import (
    ReleaseAdjudicator,
    ReleaseRecord,
    RetestCredential,
)
from lab_calib_ab.metro_ab_ledger import MetrologyAbLedger
from lab_calib_ab.calib_wal_db import LabWalStorage


def _credentials() -> list[RetestCredential]:
    # Two laboratories share the same control cohort CNAS-SHARED-02.
    return [
        RetestCredential("CRED-A", "LAB-A", "CNAS-SHARED-02", "ACTIVE"),
        RetestCredential("CRED-B", "LAB-B", "CNAS-SHARED-02", "ACTIVE"),
        RetestCredential("CRED-C", "LAB-C", "CNAS-SOLO-07", "ACTIVE"),
    ]


def _releases() -> list[ReleaseRecord]:
    return [
        # Resting only on CRED-A.
        ReleaseRecord("REL-1", "ORD-1", "LAB-A", "CNAS-SHARED-02", "ranker_v2", ("CRED-A",)),
        # Resting on both shared labs' credentials.
        ReleaseRecord("REL-2", "ORD-2", "LAB-B", "CNAS-SHARED-02", "ranker_v2", ("CRED-A", "CRED-B")),
        # Independent lab.
        ReleaseRecord("REL-3", "ORD-3", "LAB-C", "CNAS-SOLO-07", "ranker_v3", ("CRED-C",)),
    ]


class TestReleaseAdjudicator(unittest.TestCase):
    def setUp(self) -> None:
        self.adj = ReleaseAdjudicator(baseline_arm="control_baseline")

    def test_no_withdrawal_keeps_all_releases_valid(self) -> None:
        report = self.adj.adjudicate(_releases(), _credentials())
        self.assertEqual(report.valid_releases, 3)
        self.assertEqual(report.invalid_releases, 0)
        for a in report.adjudications:
            self.assertTrue(a.valid)
            self.assertEqual(a.effective_arm, "ranker_v2" if a.release_id != "REL-3" else "ranker_v3")

    def test_single_withdrawal_only_orphans_releases_lacking_other_basis(self) -> None:
        # Withdraw CRED-A: REL-1 loses its only basis, but REL-2 survives on CRED-B.
        report = self.adj.adjudicate(_releases(), _credentials(), withdrawn_ids=["CRED-A"])
        by_id = {a.release_id: a for a in report.adjudications}

        self.assertFalse(by_id["REL-1"].valid)
        self.assertEqual(by_id["REL-1"].effective_arm, "control_baseline")
        self.assertEqual(by_id["REL-1"].withdrawn_credential_ids, ("CRED-A",))

        self.assertTrue(by_id["REL-2"].valid)
        self.assertEqual(by_id["REL-2"].effective_arm, "ranker_v2")
        self.assertEqual(by_id["REL-2"].surviving_credential_ids, ("CRED-B",))
        self.assertIn("partial", by_id["REL-2"].reason)

        self.assertTrue(by_id["REL-3"].valid)
        self.assertEqual(report.valid_releases, 2)
        self.assertEqual(report.invalid_releases, 1)

    def test_all_releases_withdrawn_falls_back_to_baseline_without_full_stop(self) -> None:
        # Even if every cited credential is withdrawn, adjudication still returns
        # an effective arm for every release (baseline) so intake can continue.
        report = self.adj.adjudicate(_releases(), _credentials(), withdrawn_ids=["CRED-A", "CRED-B", "CRED-C"])
        self.assertEqual(report.invalid_releases, 3)
        for a in report.adjudications:
            self.assertEqual(a.effective_arm, "control_baseline")
            self.assertFalse(a.valid)

    def test_adjudication_is_order_independent(self) -> None:
        creds = _credentials()
        rels = _releases()
        r1 = self.adj.adjudicate(rels, creds, withdrawn_ids=["CRED-A"])
        r2 = self.adj.adjudicate(list(reversed(rels)), list(reversed(creds)), withdrawn_ids=["CRED-A"])
        self.assertEqual(r1.digest(), r2.digest())

    def test_unknown_credential_cannot_serve_as_basis(self) -> None:
        rel = ReleaseRecord("REL-X", "ORD-X", "LAB-X", "CNAS-SHARED-02", "ranker_v2", ("CRED-C", "CRED-MISSING"))
        report = self.adj.adjudicate([rel], _credentials())
        a = report.adjudications[0]
        self.assertTrue(a.valid)  # CRED-C still survives
        self.assertIn("CRED-MISSING", a.withdrawn_credential_ids)


class TestLedgerReleaseReconciliation(unittest.TestCase):
    def test_reconcile_flags_orphaned_release_entries(self) -> None:
        with tempfile.TemporaryDirectory(prefix="recon_") as tmp:
            storage = LabWalStorage(Path(tmp) / "recon.sqlite3")
            ledger = MetrologyAbLedger(storage=storage, initial_config_hash="cfg-r")
            ledger.append_event(
                "RELEASE", "ORD-1", "REL-1", "control_baseline", "cfg-r",
                {"release_id": "REL-1", "credential_ids": ["CRED-A"]},
            )
            ledger.append_event(
                "RELEASE", "ORD-2", "REL-2", "ranker_v2", "cfg-r",
                {"release_id": "REL-2", "credential_ids": ["CRED-A", "CRED-B"]},
            )
            report = ledger.reconcile_release_basis(
                withdrawn_credential_ids={"CRED-A"},
                invalid_release_ids={"REL-1"},
            )
            self.assertTrue(report.chain_intact)
            self.assertEqual(report.total_release_entries, 2)
            self.assertEqual(report.intact_entries, 1)
            self.assertEqual(report.orphaned_release_ids, ("REL-1",))
            self.assertFalse(report.reconciled)

            # Withdrawing only CRED-A leaves REL-2 intact on CRED-B.
            report2 = ledger.reconcile_release_basis(withdrawn_credential_ids={"CRED-A"})
            self.assertEqual(report2.orphaned_release_ids, ("REL-1",))
            self.assertEqual(report2.intact_entries, 1)


if __name__ == "__main__":
    unittest.main()
