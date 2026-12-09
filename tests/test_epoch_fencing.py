"""Epoch-fencing tests: stale batch conclusions and post-rollback in-flight tickets."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lab_calib_ab.calib_exp_registry import (
    CalibrationExperimentRegistry,
    ConclusionEnvelope,
    DispatchTicket,
    ExperimentRecord,
    TransitionRequest,
)
from lab_calib_ab.calib_wal_db import LabWalStorage


def _record(exp_code: str = "EXP_FENCE_01") -> ExperimentRecord:
    return ExperimentRecord(
        exp_code=exp_code,
        layer_id="layer_slot_ranker",
        mutex_domain="domain_core",
        priority_rank=10,
        traffic_weight=0.5,
        treatment_arm="ranker_v2",
        start_utc="2026-01-01T00:00:00Z",
        end_utc="2027-01-01T00:00:00Z",
        bucket_low=0,
        bucket_high=5000,
        status="ACTIVE",
        version=1,
        updated_at="2026-12-06T00:00:00Z",
    )


class TestEpochFencing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fence_")
        self.storage = LabWalStorage(Path(self._tmp.name) / "fence.sqlite3")
        self.registry = CalibrationExperimentRegistry(storage=self.storage)
        self.registry.register_experiment(_record())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stale_conclusion_rejected_and_current_accepted(self) -> None:
        snap = self.registry.snapshot()
        current = snap.meta_version

        stale = self.registry.admit_conclusion(
            ConclusionEnvelope(
                batch_id="BATCH-OLD",
                exp_code="EXP_FENCE_01",
                generation=current - 1,
                config_hash="old-hash",
                decision="PROMOTE",
            )
        )
        self.assertFalse(stale.accepted)
        self.assertIn("stale", stale.reason)

        fresh = self.registry.admit_conclusion(
            ConclusionEnvelope(
                batch_id="BATCH-NEW",
                exp_code="EXP_FENCE_01",
                generation=current,
                config_hash=snap.config_hash,
                decision="PROMOTE",
            )
        )
        self.assertTrue(fresh.accepted)

        # The rejected conclusion is still recorded for auditability.
        with self.storage.read_session() as conn:
            rows = conn.execute("SELECT batch_id, accepted FROM calib_conclusion_log ORDER BY conclusion_id;").fetchall()
        self.assertEqual([(r["batch_id"], r["accepted"]) for r in rows], [("BATCH-OLD", 0), ("BATCH-NEW", 1)])

    def test_concurrent_rollout_makes_old_batch_conclusion_stale(self) -> None:
        older = self.registry.snapshot().meta_version
        # Concurrent rollout bumps the generation.
        self.registry.apply_transition(
            TransitionRequest(exp_code="EXP_FENCE_01", action="ROLLOUT", expected_version=1)
        )
        self.assertGreater(self.registry.snapshot().meta_version, older)

        receipt = self.registry.admit_conclusion(
            ConclusionEnvelope(
                batch_id="LATE-BATCH",
                exp_code="EXP_FENCE_01",
                generation=older,
                config_hash="pre-rollout",
                decision="ROLLBACK",
            )
        )
        self.assertFalse(receipt.accepted)
        self.assertEqual(receipt.current_generation, self.registry.snapshot().meta_version)

    def test_inflight_ticket_after_rollback_does_not_serve_old_schedule(self) -> None:
        ticket = self.registry.issue_ticket("ORD-1", "EXP_FENCE_01", "ranker_v2", bucket=123)
        # Current ticket is honoured unchanged.
        ok = self.registry.revalidate_ticket(ticket)
        self.assertTrue(ok.still_valid)
        self.assertEqual(ok.active_arm, "ranker_v2")

        # Rollback removes the experiment from ACTIVE.
        self.registry.apply_transition(
            TransitionRequest(exp_code="EXP_FENCE_01", action="ROLLBACK", expected_version=1)
        )
        stale = self.registry.revalidate_ticket(ticket)
        self.assertFalse(stale.still_valid)
        self.assertEqual(stale.active_arm, "control_baseline")
        self.assertIn("ROLLED_BACK", stale.reason)

    def test_inflight_ticket_after_trip_reaims_to_current_arm(self) -> None:
        ticket = self.registry.issue_ticket("ORD-2", "EXP_FENCE_01", "ranker_v2")
        # A rollout with a new traffic weight keeps status ACTIVE but bumps generation.
        self.registry.apply_transition(
            TransitionRequest(
                exp_code="EXP_FENCE_01",
                action="ROLLOUT",
                expected_version=1,
                new_traffic_weight=0.25,
            )
        )
        reval = self.registry.revalidate_ticket(ticket)
        self.assertFalse(reval.still_valid)
        self.assertEqual(reval.active_arm, "ranker_v2")  # current rollout arm, re-aimed
        self.assertGreater(reval.current_generation, ticket.generation)


if __name__ == "__main__":
    unittest.main()
