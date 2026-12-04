"""Contracts for automated SRM circuit-breaker state transitions and rollbacks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError

RECEIPT_STATUS_COMMITTED = "COMMITTED"
RECEIPT_STATUS_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
RECEIPT_STATUS_ALREADY_TRIPPED = "ALREADY_TRIPPED"


@dataclass(frozen=True)
class AtomicRollbackCommand:
    """Single-window circuit rollback command with a stable idempotency key.

    The key is scoped to one monitoring window retry (typically
    ``window-rollback:<layer_id>:<window_id>``). The whole rollback — layer
    version swap, circuit-state upsert, hash-chained audit append and receipt
    record — is committed in one SQLite WAL transaction.
    """

    idempotency_key: str
    layer_id: str
    window_id: str = ""
    reason: str = ""
    trigger_reason: str = ""
    adjudication_digest: str = ""
    chi2_stat: float = 0.0
    p_value: float = 1.0
    evaluated_ts: int = 0
    fallback_arm_id: str | None = None
    cooldown_seconds: int = 300
    target_version: int | None = None
    context: dict[str, Any] = field(default_factory=dict)
    failure_hook: Callable[[Any], None] | None = None

    def validate(self) -> None:
        if not self.idempotency_key or not str(self.idempotency_key).strip():
            raise InvalidTrafficPayloadError("idempotency_key must be a non-empty string")
        if not self.layer_id or not self.layer_id.strip():
            raise InvalidTrafficPayloadError("layer_id must be a non-empty string")
        if self.cooldown_seconds < 0:
            raise InvalidTrafficPayloadError("cooldown_seconds cannot be negative")


@dataclass(frozen=True)
class CircuitRollbackReceipt:
    """Evidence-backed receipt returned by an atomic cross-table rollback."""

    receipt_id: str
    idempotency_key: str
    window_id: str
    layer_id: str
    status: str
    committed: bool
    replayed: bool
    trip_id: str
    previous_version: int
    new_version: int
    new_config_hash: str
    fallback_arm_id: str
    audit_entry_digest: str
    chi2_stat: float
    p_value: float
    adjudication_digest: str
    tripped_ts: int
    cooldown_until: int
    committed_ts: int
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "idempotency_key": self.idempotency_key,
            "window_id": self.window_id,
            "layer_id": self.layer_id,
            "status": self.status,
            "committed": self.committed,
            "replayed": self.replayed,
            "trip_id": self.trip_id,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "new_config_hash": self.new_config_hash,
            "fallback_arm_id": self.fallback_arm_id,
            "audit_entry_digest": self.audit_entry_digest,
            "chi2_stat": round(self.chi2_stat, 6),
            "p_value": self.p_value,
            "adjudication_digest": self.adjudication_digest,
            "tripped_ts": self.tripped_ts,
            "cooldown_until": self.cooldown_until,
            "committed_ts": self.committed_ts,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class CircuitBreakerPolicy:
    """Configuration controlling SRM circuit tripping and cooldown recovery."""

    consecutive_breaches_to_trip: int = 1
    cooldown_seconds: int = 300
    zero_exposure_instant_trip: bool = True

    def validate(self) -> None:
        if self.consecutive_breaches_to_trip < 1:
            raise InvalidTrafficPayloadError("consecutive_breaches_to_trip must be >= 1")
        if self.cooldown_seconds < 0:
            raise InvalidTrafficPayloadError("cooldown_seconds cannot be negative")


@dataclass(frozen=True)
class CircuitStateSnapshot:
    """Persisted SQLite WAL state of one experiment layer's circuit breaker."""

    layer_id: str
    state: str
    consecutive_breaches: int
    last_chi2: float
    last_p_value: float
    tripped_ts: int
    cooldown_until: int
    active_fallback_arm: str
    trip_reason: str
    trip_count: int
    updated_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "state": self.state,
            "consecutive_breaches": self.consecutive_breaches,
            "last_chi2": round(self.last_chi2, 6),
            "last_p_value": self.last_p_value,
            "tripped_ts": self.tripped_ts,
            "cooldown_until": self.cooldown_until,
            "active_fallback_arm": self.active_fallback_arm,
            "trip_reason": self.trip_reason,
            "trip_count": self.trip_count,
            "updated_ts": self.updated_ts,
        }


@dataclass(frozen=True)
class CircuitTripOutcome:
    """Result of evaluating an SRM report against a layer's circuit breaker."""

    layer_id: str
    tripped_now: bool
    already_tripped: bool
    state_snapshot: CircuitStateSnapshot
    previous_version: int | None
    new_version: int | None
    new_config_hash: str | None
    trip_id: str | None
    action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "tripped_now": self.tripped_now,
            "already_tripped": self.already_tripped,
            "action": self.action,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "new_config_hash": self.new_config_hash,
            "trip_id": self.trip_id,
            "state_snapshot": self.state_snapshot.to_dict(),
        }


@dataclass(frozen=True)
class CircuitResetCommand:
    """Command to reset a tripped layer back to a prior clean experiment version."""

    layer_id: str
    restore_version: int
    now_ts: int = 0
    force: bool = False
    reason: str = "manual_verified_recovery"
