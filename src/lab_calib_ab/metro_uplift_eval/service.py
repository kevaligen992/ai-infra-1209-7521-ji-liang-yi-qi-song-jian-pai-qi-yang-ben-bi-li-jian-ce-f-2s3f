"""Uplift evaluator with Welch Z, Brier/ECE calibration, and empty/all-negative guards.

All metrics are computed through a single-pass ``UpliftAccumulator``.  The same
accumulator powers :meth:`MetrologyUpliftEvaluator.evaluate` (materialised lists)
and :meth:`MetrologyUpliftEvaluator.evaluate_streaming` (arbitrarily chunked /
out-of-order iterables).  Because the accumulators only retain *aggregates*
(integer counters, compensated float sums and per-ECE-bucket tallies) the
verdict is invariant to how a batch is split and peak memory is O(ece_bins),
independent of cohort size.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from lab_calib_ab.metro_uplift_eval.contracts import (
    CohortObservation,
    UpliftReport,
)

TREATMENT = "treatment"
CONTROL = "control"


class _CompensatedSum:
    """Neumaier compensated summation: keeps chunked sums close to the exact total.

    Plain left-to-right float addition accumulates order-dependent error.  Using a
    compensated accumulator makes the reported means effectively independent of
    how observations are grouped into chunks (differences fall far below the
    rounding applied when the report is produced).
    """

    __slots__ = ("_total", "_compensation")

    def __init__(self) -> None:
        self._total = 0.0
        self._compensation = 0.0

    def add(self, value: float) -> None:
        total = self._total + value
        if abs(self._total) >= abs(value):
            self._compensation += (self._total - total) + value
        else:
            self._compensation += (value - total) + self._total
        self._total = total

    def value(self) -> float:
        # ``+ 0.0`` normalises ``-0.0`` to ``0.0`` for stable serialisation.
        return self._total + self._compensation + 0.0


@dataclass(slots=True)
class _ArmAggregate:
    """Constant-memory aggregate for one evaluation arm."""

    count: int = 0
    on_time: int = 0
    retest_failed: int = 0
    hours: _CompensatedSum = field(default_factory=_CompensatedSum)

    def add(self, record: CohortObservation) -> None:
        self.count += 1
        self.on_time += record.on_time
        self.retest_failed += record.retest_failed
        self.hours.add(float(record.turnaround_hours))


class UpliftAccumulator:
    """Single-pass, chunk-order-invariant accumulator producing :class:`UpliftReport`.

    Feed observations in any order through :meth:`update` / :meth:`update_many`;
    the final report depends only on the *set* of observations, never on
    partitioning, interleaving or arrival order.  Memory stays bounded by
    ``ece_bins`` regardless of sample count.
    """

    def __init__(
        self,
        cohort_name: str,
        retest_rate_ceiling: float = 0.085,
        ece_bins: int = 5,
        min_cohort_size: int = 2,
    ) -> None:
        if not (0.0 <= retest_rate_ceiling <= 1.0):
            raise ValueError("retest_rate_ceiling must be in [0, 1]")
        if ece_bins <= 0:
            raise ValueError("ece_bins must be positive")
        self.cohort_name = str(cohort_name)
        self.retest_rate_ceiling = float(retest_rate_ceiling)
        self.ece_bins = int(ece_bins)
        self.min_cohort_size = int(min_cohort_size)

        self._treatment = _ArmAggregate()
        self._control = _ArmAggregate()
        self._brier = _CompensatedSum()
        self._ece_count = [0] * self.ece_bins
        self._ece_conf_sum = [_CompensatedSum() for _ in range(self.ece_bins)]
        self._ece_acc_sum = [0] * self.ece_bins

    # -- ingestion ---------------------------------------------------------
    def _add_treatment_bits(self, record: CohortObservation) -> None:
        self._brier.add((record.predicted_prob - record.on_time) ** 2)
        idx = min(self.ece_bins - 1, int(record.predicted_prob * self.ece_bins))
        self._ece_count[idx] += 1
        self._ece_conf_sum[idx].add(record.predicted_prob)
        self._ece_acc_sum[idx] += int(record.on_time)

    def update(self, record: CohortObservation, arm: str = TREATMENT) -> None:
        if arm == TREATMENT:
            self._treatment.add(record)
            self._add_treatment_bits(record)
        elif arm == CONTROL:
            self._control.add(record)
        else:
            raise ValueError(f"unsupported arm: {arm!r}")

    def update_many(
        self,
        records: Iterable[CohortObservation],
        arm: str = TREATMENT,
    ) -> "UpliftAccumulator":
        for record in records:
            self.update(record, arm)
        return self

    # -- reporting ---------------------------------------------------------
    def _brier_and_ece(self) -> tuple[float, float]:
        if self._treatment.count == 0:
            return 0.0, 0.0
        n = self._treatment.count
        brier = self._brier.value() / n
        ece = 0.0
        for idx in range(self.ece_bins):
            count = self._ece_count[idx]
            if count == 0:
                continue
            avg_conf = self._ece_conf_sum[idx].value() / count
            avg_acc = self._ece_acc_sum[idx] / count
            ece += (count / n) * abs(avg_acc - avg_conf)
        return round(brier, 6), round(ece, 6)

    def _welch_z(self, p_t: float, n_t: int, p_c: float, n_c: int) -> float:
        if n_t <= 0 or n_c <= 0:
            return 0.0
        var_t = (p_t * (1.0 - p_t)) / n_t
        var_c = (p_c * (1.0 - p_c)) / n_c
        denom = math.sqrt(var_t + var_c + 1e-12)
        return round((p_t - p_c) / denom, 6)

    def finalize(self) -> UpliftReport:
        n_t = self._treatment.count
        n_c = self._control.count
        if n_t == 0 or n_c == 0:
            return UpliftReport(
                cohort_name=self.cohort_name,
                status_code="EMPTY_COHORT",
                decision="HOLD_INSUFFICIENT_DATA",
                treatment_count=n_t,
                control_count=n_c,
                treatment_on_time_rate=0.0,
                control_on_time_rate=0.0,
                on_time_uplift=0.0,
                treatment_retest_rate=0.0,
                control_retest_rate=0.0,
                retest_rate_delta=0.0,
                turnaround_hours_saved=0.0,
                welch_z_score=0.0,
                brier_score=0.0,
                ece_score=0.0,
                guardrail_breached=False,
                notes=("one or both cohorts contain zero records",),
            )

        t_on_time = self._treatment.on_time / n_t
        c_on_time = self._control.on_time / n_c
        t_retest = self._treatment.retest_failed / n_t
        c_retest = self._control.retest_failed / n_c
        t_hours = self._treatment.hours.value() / n_t
        c_hours = self._control.hours.value() / n_c

        uplift = round(t_on_time - c_on_time, 6)
        retest_delta = round(t_retest - c_retest, 6)
        hours_saved = round(c_hours - t_hours, 4)
        z_score = self._welch_z(t_on_time, n_t, c_on_time, n_c)
        brier, ece = self._brier_and_ece()

        # All-negative detection is by *counters*, so a chunk that happens to
        # contain only failures can never change the whole-batch verdict.
        all_negative_retest = self._treatment.retest_failed == n_t
        all_zero_ontime = self._treatment.on_time == 0
        if all_negative_retest or all_zero_ontime:
            return UpliftReport(
                cohort_name=self.cohort_name,
                status_code="ALL_NEGATIVE_BUCKET",
                decision="BLOCK_ROLLOUT",
                treatment_count=n_t,
                control_count=n_c,
                treatment_on_time_rate=round(t_on_time, 6),
                control_on_time_rate=round(c_on_time, 6),
                on_time_uplift=uplift,
                treatment_retest_rate=round(t_retest, 6),
                control_retest_rate=round(c_retest, 6),
                retest_rate_delta=retest_delta,
                turnaround_hours_saved=hours_saved,
                welch_z_score=z_score,
                brier_score=brier,
                ece_score=ece,
                guardrail_breached=True,
                notes=("all treatment records failed retest or missed on-time target",),
            )

        breached = t_retest > self.retest_rate_ceiling
        notes: list[str] = []
        if breached:
            decision = "ROLLBACK_GUARDRAIL_BREACH"
            status_code = "GUARDRAIL_BREACH"
            notes.append(f"treatment retest rate {t_retest:.4f} exceeds ceiling {self.retest_rate_ceiling:.4f}")
        elif n_t < self.min_cohort_size or n_c < self.min_cohort_size:
            decision = "HOLD_SMALL_SAMPLE"
            status_code = "LOW_SAMPLE_SIZE"
            notes.append("sample count below min_cohort_size")
        elif uplift > 0.0 and z_score >= 1.28:
            decision = "PROMOTE_TREATMENT"
            status_code = "OK"
            notes.append("positive on-time uplift within retest guardrail")
        else:
            decision = "KEEP_OBSERVING"
            status_code = "OK"
            notes.append("no statistically significant uplift yet")

        return UpliftReport(
            cohort_name=self.cohort_name,
            status_code=status_code,
            decision=decision,
            treatment_count=n_t,
            control_count=n_c,
            treatment_on_time_rate=round(t_on_time, 6),
            control_on_time_rate=round(c_on_time, 6),
            on_time_uplift=uplift,
            treatment_retest_rate=round(t_retest, 6),
            control_retest_rate=round(c_retest, 6),
            retest_rate_delta=retest_delta,
            turnaround_hours_saved=hours_saved,
            welch_z_score=z_score,
            brier_score=brier,
            ece_score=ece,
            guardrail_breached=breached,
            notes=tuple(notes),
        )


class MetrologyUpliftEvaluator:
    """Computes treatment vs control calibration uplift and enforces retest guardrails."""

    def __init__(
        self,
        retest_rate_ceiling: float = 0.085,
        ece_bins: int = 5,
        min_cohort_size: int = 2,
    ) -> None:
        if not (0.0 <= retest_rate_ceiling <= 1.0):
            raise ValueError("retest_rate_ceiling must be in [0, 1]")
        if ece_bins <= 0:
            raise ValueError("ece_bins must be positive")
        self.retest_rate_ceiling = float(retest_rate_ceiling)
        self.ece_bins = int(ece_bins)
        self.min_cohort_size = int(min_cohort_size)

    def create_accumulator(self, cohort_name: str) -> UpliftAccumulator:
        return UpliftAccumulator(
            cohort_name=cohort_name,
            retest_rate_ceiling=self.retest_rate_ceiling,
            ece_bins=self.ece_bins,
            min_cohort_size=self.min_cohort_size,
        )

    def evaluate(
        self,
        cohort_name: str,
        treatment_records: Sequence[CohortObservation],
        control_records: Sequence[CohortObservation],
    ) -> UpliftReport:
        """Evaluate treatment vs control uplift safely handling empty or all-negative cohorts."""
        acc = self.create_accumulator(cohort_name)
        acc.update_many(treatment_records, TREATMENT)
        acc.update_many(control_records, CONTROL)
        return acc.finalize()

    def evaluate_streaming(
        self,
        cohort_name: str,
        treatment_records: Iterable[CohortObservation],
        control_records: Iterable[CohortObservation],
    ) -> UpliftReport:
        """Memory-bounded evaluation over any iterables (lists, generators, chunk streams).

        The verdict is identical to :meth:`evaluate` on the concatenated cohorts,
        regardless of chunk boundaries or observation order.
        """
        acc = self.create_accumulator(cohort_name)
        acc.update_many(treatment_records, TREATMENT)
        acc.update_many(control_records, CONTROL)
        return acc.finalize()

    def evaluate_chunks(
        self,
        cohort_name: str,
        treatment_chunks: Iterable[Iterable[CohortObservation]],
        control_chunks: Iterable[Iterable[CohortObservation]],
    ) -> UpliftReport:
        """Evaluate arbitrarily partitioned / out-of-order batch chunks."""
        acc = self.create_accumulator(cohort_name)
        for chunk in treatment_chunks:
            acc.update_many(chunk, TREATMENT)
        for chunk in control_chunks:
            acc.update_many(chunk, CONTROL)
        return acc.finalize()
