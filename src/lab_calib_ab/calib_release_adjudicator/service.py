"""Adjudicates which calibration releases survive retest-credential withdrawals.

Business rule: several laboratories can share one control cohort, and a single
retest credential can back many releases.  When a credential is withdrawn, every
release citing it loses that part of its basis.  Fully-orphaned releases must not
be honoured at intake (they fall back to the control baseline arm), while
releases that still cite at least one active credential remain valid so the desk
can keep accepting orders instead of halting all intake.

The adjudication is total over the input set and independent of input order, so
re-running it over a shuffled or re-partitioned feed yields the identical
:class:`ReleaseAdjudicationReport` digest.
"""

from __future__ import annotations

from typing import Iterable, Mapping

from lab_calib_ab.calib_release_adjudicator.contracts import (
    ACTIVE,
    AdjudicatedRelease,
    ReleaseAdjudicationReport,
    ReleaseRecord,
    RetestCredential,
)


class ReleaseAdjudicator:
    """Evaluates releases against credential withdrawals and picks effective arms."""

    def __init__(self, baseline_arm: str = "control_baseline") -> None:
        self.baseline_arm = str(baseline_arm)

    def adjudicate(
        self,
        releases: Iterable[ReleaseRecord],
        credentials: Iterable[RetestCredential],
        withdrawn_ids: Iterable[str] | None = None,
    ) -> ReleaseAdjudicationReport:
        """Adjudicate every release; ``withdrawn_ids`` overrides credential statuses."""
        withdrawn = {str(cid).strip() for cid in (withdrawn_ids or ()) if str(cid).strip()}
        cred_by_id: dict[str, RetestCredential] = {}
        for cred in credentials:
            cred_by_id[cred.credential_id] = cred
            if cred.status != ACTIVE:
                withdrawn.add(cred.credential_id)

        results: list[AdjudicatedRelease] = []
        for rel in releases:
            surviving: list[str] = []
            lost: list[str] = []
            for cid in rel.credential_ids:
                cred = cred_by_id.get(cid)
                # A credential that is unknown to the feed cannot serve as basis.
                if cid in withdrawn or cred is None or cred.status != ACTIVE:
                    lost.append(cid)
                else:
                    surviving.append(cid)

            if surviving:
                valid = True
                effective_arm = rel.granted_arm
                if lost:
                    reason = "partial credential withdrawal; surviving basis retained"
                else:
                    reason = "all cited credentials active"
            else:
                valid = False
                # Do not stop intake: re-aim the order at the control baseline.
                effective_arm = self.baseline_arm
                reason = "all cited credentials withdrawn; release basis lost, fall back to baseline"

            results.append(
                AdjudicatedRelease(
                    release_id=rel.release_id,
                    order_id=rel.order_id,
                    valid=valid,
                    effective_arm=effective_arm,
                    reason=reason,
                    surviving_credential_ids=tuple(sorted(surviving)),
                    withdrawn_credential_ids=tuple(sorted(lost)),
                )
            )

        results.sort(key=lambda r: r.release_id)
        valid_count = sum(1 for r in results if r.valid)
        return ReleaseAdjudicationReport(
            baseline_arm=self.baseline_arm,
            total_releases=len(results),
            valid_releases=valid_count,
            invalid_releases=len(results) - valid_count,
            withdrawn_credential_ids=tuple(sorted(withdrawn)),
            adjudications=tuple(results),
        )

    def adjudicate_payloads(
        self,
        releases: Iterable[Mapping[str, object]],
        credentials: Iterable[Mapping[str, object]],
        withdrawn_ids: Iterable[str] | None = None,
    ) -> ReleaseAdjudicationReport:
        return self.adjudicate(
            [ReleaseRecord.from_payload(dict(r)) for r in releases],
            [RetestCredential.from_payload(dict(c)) for c in credentials],
            withdrawn_ids=withdrawn_ids,
        )
