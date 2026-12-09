"""Partition/order invariance and bounded-memory tests for batch uplift & breaker evaluation."""

from __future__ import annotations

import random
import resource
import tracemalloc
import unittest

from lab_calib_ab.metro_uplift_eval import (
    CONTROL,
    TREATMENT,
    CohortObservation,
    MetrologyUpliftEvaluator,
)
from lab_calib_ab.retest_breaker_gate import RetestBatchAggregator


def _make_records(prefix: str, n: int, seed: int) -> list[CohortObservation]:
    rng = random.Random(seed)
    return [
        CohortObservation(
            order_id=f"{prefix}-{i}",
            on_time=rng.randint(0, 1),
            retest_failed=rng.randint(0, 1),
            predicted_prob=rng.random(),
            turnaround_hours=rng.uniform(10.0, 40.0),
        )
        for i in range(n)
    ]


class TestUpliftBatchInvariance(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = MetrologyUpliftEvaluator(retest_rate_ceiling=0.085, ece_bins=5, min_cohort_size=3)

    def _assert_identical(self, base: dict, other: dict) -> None:
        for key in (
            "status_code",
            "decision",
            "treatment_count",
            "control_count",
            "on_time_uplift",
            "retest_rate_delta",
            "welch_z_score",
            "brier_score",
            "ece_score",
            "guardrail_breached",
        ):
            self.assertEqual(base[key], other[key], msg=f"mismatch on {key}")

    def test_split_and_shuffled_batches_match_whole_batch(self) -> None:
        treatment = _make_records("T", 40_000, seed=1)
        control = _make_records("C", 40_000, seed=2)
        base = self.evaluator.evaluate("PARTITION", treatment, control).to_dict()

        # Randomly shuffle, then split each cohort into uneven chunks, interleaved.
        rng = random.Random(99)
        t_idx = list(range(len(treatment)))
        c_idx = list(range(len(control)))
        rng.shuffle(t_idx)
        rng.shuffle(c_idx)

        acc = self.evaluator.create_accumulator("PARTITION")
        pos_t = pos_c = 0
        while pos_t < len(treatment) or pos_c < len(control):
            t_size = rng.randint(1, 5000)
            c_size = rng.randint(1, 5000)
            acc.update_many((treatment[j] for j in t_idx[pos_t:pos_t + t_size]), TREATMENT)
            acc.update_many((control[j] for j in c_idx[pos_c:pos_c + c_size]), CONTROL)
            pos_t += t_size
            pos_c += c_size
        streamed = acc.finalize().to_dict()

        self._assert_identical(base, streamed)

    def test_evaluate_chunks_matches_evaluate(self) -> None:
        treatment = _make_records("T", 5000, seed=3)
        control = _make_records("C", 5000, seed=4)
        expected = self.evaluator.evaluate("CHUNKS", treatment, control).to_dict()

        def chunked(records, size):
            for i in range(0, len(records), size):
                yield records[i:i + size]

        res = self.evaluator.evaluate_chunks(
            "CHUNKS",
            chunked(treatment, 137),
            chunked(control, 211),
        ).to_dict()
        self._assert_identical(expected, res)

    def test_whole_batch_all_negative_not_hidden_by_partition(self) -> None:
        # A chunk containing only failures must not make the whole batch look
        # all-negative when other chunks contain successes.
        treatment = _make_records("T", 200, seed=5)
        control = _make_records("C", 200, seed=6)
        whole = self.evaluator.evaluate("WHOLE", treatment, control)
        self.assertNotEqual(whole.status_code, "ALL_NEGATIVE_BUCKET")

        acc = self.evaluator.create_accumulator("WHOLE")
        # Prime with an all-negative chunk first.
        for i in range(5):
            acc.update(CohortObservation(f"NEG-{i}", 0, 1, 0.1, 30.0), TREATMENT)
        acc.update_many(treatment, TREATMENT)
        acc.update_many(control, CONTROL)
        self.assertNotEqual(acc.finalize().status_code, "ALL_NEGATIVE_BUCKET")

    def test_million_samples_stay_bounded_memory(self) -> None:
        tracemalloc.start()
        acc = MetrologyUpliftEvaluator().create_accumulator("MILLION")
        baseline = tracemalloc.get_traced_memory()[0]
        n = 1_000_000
        for i in range(n):
            acc.update(
                CohortObservation(f"T{i}", i & 1, (i >> 1) & 1, ((i * 2654435761) % 1000) / 1000.0, 10.0 + i % 30),
                TREATMENT,
            )
            if i % 2 == 0:
                acc.update(
                    CohortObservation(f"C{i}", i & 1, (i >> 2) & 1, ((i * 40503) % 1000) / 1000.0, 20.0 + i % 25),
                    CONTROL,
                )
        peak_delta = tracemalloc.get_traced_memory()[1] - baseline
        tracemalloc.stop()
        self.assertEqual(acc.finalize().treatment_count, n)
        # O(1) accumulator: well below the 128 MiB ceiling even at one million records.
        self.assertLess(peak_delta, 128 * 1024 * 1024)

    def test_retest_batch_aggregator_is_partition_invariant(self) -> None:
        samples = [(i & 1, 1) for i in range(10_000)]
        agg = RetestBatchAggregator("EXP_X")
        for failed, total in samples:
            agg.add_sample(failed, total)
        self.assertAlmostEqual(agg.observed_rate(), 0.5)

        # Split into two aggregators then merge == whole batch.
        a = RetestBatchAggregator("EXP_X")
        b = RetestBatchAggregator("EXP_X")
        for failed, total in samples[:4321]:
            a.add_sample(failed, total)
        for failed, total in samples[4321:]:
            b.add_sample(failed, total)
        a.merge(b)
        self.assertEqual(a.observed_rate(), agg.observed_rate())


if __name__ == "__main__":
    unittest.main()
