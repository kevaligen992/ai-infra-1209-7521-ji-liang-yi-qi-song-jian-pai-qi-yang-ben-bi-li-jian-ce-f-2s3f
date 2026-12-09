"""Contracts for adjudicating which calibration releases remain valid after credential withdrawals."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

ACTIVE = "ACTIVE"
WITHDRAWN = "WITHDRAWN"
_CREDENTIAL_STATUSES = {ACTIVE, WITHDRAWN}


@dataclass(frozen=True, slots=True)
class RetestCredential:
    """A retest credential backing one or more releases; may be withdrawn later.

    Several laboratories may share the same control cohort; a credential is
    identified by ``credential_id`` and bound to a ``control_ref``.
    """

    credential_id: str
    lab_id: str
    control_ref: str
    status: str = ACTIVE

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "RetestCredential":
        if not isinstance(payload, dict):
            raise ValueError("credential payload must be a JSON object")
        credential_id = str(payload.get("credential_id", "")).strip()
        lab_id = str(payload.get("lab_id", "")).strip()
        control_ref = str(payload.get("control_ref", "")).strip()
        if not credential_id or not lab_id or not control_ref:
            raise ValueError("credential_id, lab_id, and control_ref are required")
        status = str(payload.get("status", ACTIVE)).strip().upper() or ACTIVE
        if status not in _CREDENTIAL_STATUSES:
            raise ValueError(f"unsupported credential status: {status}")
        return cls(
            credential_id=credential_id,
            lab_id=lab_id,
            control_ref=control_ref,
            status=status,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "credential_id": self.credential_id,
            "lab_id": self.lab_id,
            "control_ref": self.control_ref,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class ReleaseRecord:
    """A granted intake release resting on one or more retest credentials."""

    release_id: str
    order_id: str
    lab_id: str
    control_ref: str
    granted_arm: str
    credential_ids: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "ReleaseRecord":
        if not isinstance(payload, dict):
            raise ValueError("release payload must be a JSON object")
        release_id = str(payload.get("release_id", "")).strip()
        order_id = str(payload.get("order_id", "")).strip()
        if not release_id or not order_id:
            raise ValueError("release_id and order_id are required")
        raw_ids = payload.get("credential_ids") or ()
        if not isinstance(raw_ids, (list, tuple)):
            raise ValueError("credential_ids must be a list")
        credential_ids = tuple(str(c).strip() for c in raw_ids if str(c).strip())
        if not credential_ids:
            raise ValueError("a release must cite at least one credential")
        return cls(
            release_id=release_id,
            order_id=order_id,
            lab_id=str(payload.get("lab_id", "")).strip(),
            control_ref=str(payload.get("control_ref", "")).strip(),
            granted_arm=str(payload.get("granted_arm", "")).strip(),
            credential_ids=credential_ids,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "order_id": self.order_id,
            "lab_id": self.lab_id,
            "control_ref": self.control_ref,
            "granted_arm": self.granted_arm,
            "credential_ids": list(self.credential_ids),
        }


@dataclass(frozen=True, slots=True)
class AdjudicatedRelease:
    """Verdict for a single release after evaluating withdrawn credentials."""

    release_id: str
    order_id: str
    valid: bool
    effective_arm: str
    reason: str
    surviving_credential_ids: tuple[str, ...] = ()
    withdrawn_credential_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "order_id": self.order_id,
            "valid": self.valid,
            "effective_arm": self.effective_arm,
            "reason": self.reason,
            "surviving_credential_ids": list(self.surviving_credential_ids),
            "withdrawn_credential_ids": list(self.withdrawn_credential_ids),
        }


@dataclass(frozen=True, slots=True)
class ReleaseAdjudicationReport:
    """Aggregate adjudication across releases sharing control cohorts."""

    baseline_arm: str
    total_releases: int
    valid_releases: int
    invalid_releases: int
    withdrawn_credential_ids: tuple[str, ...]
    adjudications: tuple[AdjudicatedRelease, ...] = field(default_factory=tuple)

    def digest(self) -> str:
        canonical = json.dumps(
            {
                "baseline_arm": self.baseline_arm,
                "withdrawn": sorted(self.withdrawn_credential_ids),
                "adjudications": [a.to_dict() for a in sorted(
                    self.adjudications, key=lambda r: r.release_id
                )],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_arm": self.baseline_arm,
            "total_releases": self.total_releases,
            "valid_releases": self.valid_releases,
            "invalid_releases": self.invalid_releases,
            "withdrawn_credential_ids": list(self.withdrawn_credential_ids),
            "adjudications": [a.to_dict() for a in self.adjudications],
            "adjudication_digest": self.digest(),
        }
