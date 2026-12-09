"""Contracts for optimistic-lock experiment transitions and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from lab_calib_ab.metro_req_router.contracts import ExperimentWindowSpec

ALLOWED_TRANSITION_ACTIONS = {
    "ROLLOUT": "ACTIVE",
    "TRIP": "TRIPPED",
    "ROLLBACK": "ROLLED_BACK",
    "PAUSE": "PAUSED",
}


@dataclass(frozen=True, slots=True)
class ExperimentRecord:
    """Persisted experiment slot record stored in calib_experiments."""

    exp_code: str
    layer_id: str
    mutex_domain: str
    priority_rank: int
    traffic_weight: float
    treatment_arm: str
    start_utc: str
    end_utc: str
    bucket_low: int
    bucket_high: int
    status: str
    version: int
    updated_at: str

    def to_window_spec(self) -> ExperimentWindowSpec:
        return ExperimentWindowSpec(
            exp_code=self.exp_code,
            layer_id=self.layer_id,
            mutex_domain=self.mutex_domain,
            priority_rank=self.priority_rank,
            traffic_weight=self.traffic_weight,
            treatment_arm=self.treatment_arm,
            start_utc=self.start_utc,
            end_utc=self.end_utc,
            bucket_low=self.bucket_low,
            bucket_high=self.bucket_high,
            status=self.status,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_code": self.exp_code,
            "layer_id": self.layer_id,
            "mutex_domain": self.mutex_domain,
            "priority_rank": self.priority_rank,
            "traffic_weight": self.traffic_weight,
            "treatment_arm": self.treatment_arm,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "bucket_low": self.bucket_low,
            "bucket_high": self.bucket_high,
            "status": self.status,
            "version": self.version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class TransitionRequest:
    """Optimistic-lock state transition command targeting a registered experiment."""

    exp_code: str
    action: str
    expected_version: int
    reason: str = ""
    new_traffic_weight: float | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "TransitionRequest":
        if not isinstance(payload, dict):
            raise ValueError("transition payload must be a JSON object")
        exp_code = str(payload.get("exp_code", "")).strip()
        action = str(payload.get("action", "")).strip().upper()
        if not exp_code or action not in ALLOWED_TRANSITION_ACTIONS:
            raise ValueError(f"exp_code and valid action ({sorted(ALLOWED_TRANSITION_ACTIONS)}) are required")
        expected_version = int(payload["expected_version"])
        if expected_version <= 0:
            raise ValueError("expected_version must be >= 1")
        reason = str(payload.get("reason", "")).strip()
        raw_weight = payload.get("new_traffic_weight")
        weight = float(raw_weight) if raw_weight is not None else None
        if weight is not None and (weight <= 0.0 or weight > 1.0):
            raise ValueError("new_traffic_weight must lie in (0, 1]")
        return cls(
            exp_code=exp_code,
            action=action,
            expected_version=expected_version,
            reason=reason,
            new_traffic_weight=weight,
        )


@dataclass(frozen=True, slots=True)
class TransitionReceipt:
    """Audit receipt returned after WAL commit and downstream cache invalidation."""

    exp_code: str
    previous_status: str
    new_status: str
    previous_version: int
    new_version: int
    previous_config_hash: str
    new_config_hash: str
    invalidated_modules: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_code": self.exp_code,
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "previous_config_hash": self.previous_config_hash,
            "new_config_hash": self.new_config_hash,
            "invalidated_modules": dict(self.invalidated_modules),
        }


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    """Full registry state and active config_hash."""

    config_hash: str
    meta_version: int
    experiments: tuple[ExperimentRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "meta_version": self.meta_version,
            "experiments": [item.to_dict() for item in self.experiments],
        }


@dataclass(frozen=True, slots=True)
class DispatchTicket:
    """Epoch-fenced dispatch ticket issued to an in-flight intake order.

    ``generation`` is the registry ``meta_version`` observed when the order was
    dispatched.  A ticket may only be honoured while that generation is still
    current; after any later transition (rollback/trip/rollout) the ticket is
    stale and must be re-validated before its arm is served.
    """

    ticket_id: str
    order_id: str
    exp_code: str
    generation: int
    config_hash: str
    assigned_arm: str
    bucket: int | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "DispatchTicket":
        if not isinstance(payload, dict):
            raise ValueError("dispatch ticket must be a JSON object")
        ticket_id = str(payload.get("ticket_id", "")).strip()
        order_id = str(payload.get("order_id", "")).strip()
        if not ticket_id or not order_id:
            raise ValueError("ticket_id and order_id are required")
        generation = int(payload["generation"])
        if generation < 0:
            raise ValueError("generation must be >= 0")
        bucket_raw = payload.get("bucket")
        bucket = int(bucket_raw) if bucket_raw is not None else None
        return cls(
            ticket_id=ticket_id,
            order_id=order_id,
            exp_code=str(payload.get("exp_code", "")).strip(),
            generation=generation,
            config_hash=str(payload.get("config_hash", "")).strip(),
            assigned_arm=str(payload.get("assigned_arm", "")).strip(),
            bucket=bucket,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "order_id": self.order_id,
            "exp_code": self.exp_code,
            "generation": self.generation,
            "config_hash": self.config_hash,
            "assigned_arm": self.assigned_arm,
            "bucket": self.bucket,
        }


@dataclass(frozen=True, slots=True)
class TicketRevalidation:
    """Result of re-checking an in-flight ticket against the current registry generation."""

    ticket_id: str
    order_id: str
    still_valid: bool
    active_arm: str
    reason: str
    submitted_generation: int
    current_generation: int
    current_config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "order_id": self.order_id,
            "still_valid": self.still_valid,
            "active_arm": self.active_arm,
            "reason": self.reason,
            "submitted_generation": self.submitted_generation,
            "current_generation": self.current_generation,
            "current_config_hash": self.current_config_hash,
        }


@dataclass(frozen=True, slots=True)
class ConclusionEnvelope:
    """Dispatch-batch conclusion tagged with the registry generation it was computed under."""

    batch_id: str
    exp_code: str
    generation: int
    config_hash: str
    decision: str
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "ConclusionEnvelope":
        if not isinstance(payload, dict):
            raise ValueError("conclusion envelope must be a JSON object")
        batch_id = str(payload.get("batch_id", "")).strip()
        if not batch_id:
            raise ValueError("batch_id is required")
        generation = int(payload["generation"])
        if generation < 0:
            raise ValueError("generation must be >= 0")
        return cls(
            batch_id=batch_id,
            exp_code=str(payload.get("exp_code", "")).strip(),
            generation=generation,
            config_hash=str(payload.get("config_hash", "")).strip(),
            decision=str(payload.get("decision", "")).strip(),
            payload=dict(payload.get("payload") or {}),
        )


@dataclass(frozen=True, slots=True)
class ConclusionReceipt:
    """Fenced admission verdict for a late-arriving batch conclusion."""

    batch_id: str
    accepted: bool
    reason: str
    submitted_generation: int
    current_generation: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "accepted": self.accepted,
            "reason": self.reason,
            "submitted_generation": self.submitted_generation,
            "current_generation": self.current_generation,
        }

